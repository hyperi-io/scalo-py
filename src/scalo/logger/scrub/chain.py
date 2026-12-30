#  Project:   scalo
#  File:      src/scalo/logger/scrub/chain.py
#  Purpose:   LayeredScrubber, grippo configured from a ScrubConfig, and NoOpScrubber
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The scrubber the logger runs, and a pass-through for tests.

:class:`LayeredScrubber` compiles one grippo ``ScrubRules`` from a
:class:`ScrubConfig`, and every scrub it runs is a ``policy()`` over it, rebuilt
without a compile when
:meth:`~scalo.logger.filters.SensitiveDataFilter.add_sensitive_fields` adds a
term. :class:`NoOpScrubber` returns its input unchanged.
"""

import secrets
import threading
import time
import warnings
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

import grippo

from scalo._env_compat import control_var
from scalo.logger.filters import SensitiveDataFilter, credential_terms
from scalo.logger.scrub.config import ScrubConfig
from scalo.logger.scrub.metrics import ScrubMetrics
from scalo.logger.scrub.types import Scrubber

# The gitleaks rules `patterns="minimal"` keeps, each a high-signal credential format.
MINIMAL_RULES: tuple[str, ...] = (
    "aws-access-token",
    "github-pat",
    "github-fine-grained-pat",
    "github-app-token",
    "github-oauth",
    "gitlab-pat",
    "gitlab-pat-routable",
    "stripe-access-token",
    "jwt",
    "private-key",
    "openai-api-key",
    "slack-bot-token",
    "slack-user-token",
)

# Selectors removed with the detect-secrets backend, refused rather than read as the default.
_REMOVED_SELECTORS = frozenset({"detect-secrets", "detect-secrets-minimal"})

# grippo's id for each PII validator toggle.
_PII_RULES = {"credit_card": "credit-card", "iban": "iban", "email": "email", "phone": "phone"}


# grippo rejects a shorter hash key unless told short_hash_key=True.
_MIN_HASH_KEY_BYTES = 16

# The metric label for a scrub's own failures and duration, which cover every layer at once.
_ALL_LAYERS = "all"


def scrub_strings(value: Any, scrub: Callable[[str], str]) -> Any:
    """Return JSON-native ``value`` with every key, string and number passed through ``scrub``.

    A number ``scrub`` changes becomes the text it returned. Keys it makes alike are numbered, as grippo's are.
    """
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            name = masked = scrub(key)
            repeat = 1
            while name in out:
                repeat += 1
                name = f"{masked}_{repeat}"
            out[name] = scrub_strings(item, scrub)
        return out
    if isinstance(value, list):
        return [scrub_strings(item, scrub) for item in value]
    if isinstance(value, int | float) and not isinstance(value, bool):
        text = str(value)
        masked = scrub(text)
        return value if masked == text else masked
    return value


class NoOpScrubber:
    """Scrubber that returns its input unchanged, for tests and dependency injection."""

    def scrub(self, text: str) -> str:
        """Return ``text`` unchanged."""
        return text

    def __repr__(self) -> str:
        return "NoOpScrubber()"


def _rules_unknown(ids: frozenset[str], config: str | None) -> list[str]:
    """Return the ids among ``ids`` that the gitleaks rule set ``config`` (grippo's when None) has no rule for."""
    known = {rule for rule, layer in grippo.known_rules(config) if layer == "secret"}
    return sorted(ids - known)


def _allow_rules(entries: Sequence[Mapping[str, Any]]) -> list[tuple[list[str], dict[str, Any]]]:
    """Return ``allow_rules`` entries as grippo takes them: (rule ids, allowlist).

    Raises:
        ValueError: An entry names no ``rules``.
    """
    out = []
    for entry in entries:
        rules = entry.get("rules")
        if not rules:
            raise ValueError(f"an allow_rules entry names no rules: {dict(entry)!r}")
        allowlist = {key: value for key, value in entry.items() if key != "rules"}
        out.append(([rules] if isinstance(rules, str) else list(rules), allowlist))
    return out


def _log_fp(names: Sequence[str] | str) -> list[str] | str | None:
    """Return a LogFP selection as grippo takes it: ``"all"``, the names, or None for grippo's default."""
    if isinstance(names, str):
        return names
    return list(names) or None


class LayeredScrubber:
    """grippo, configured from a :class:`ScrubConfig`: gitleaks secrets, credential names and pairs, and PII.

    The value under a credential field name is masked whatever the config's
    layer toggles and log-level gate say, unless ``except_fields`` names its
    path. ``secrets``, ``fields`` and ``pii`` turn grippo's secret, text and PII
    layers on and off. The config is checked when the scrubber is built. The
    rules compile on the first scrub, and a credential term added later builds
    a policy over them.

    Args:
        config: The configuration. Defaults to :class:`ScrubConfig`'s.
        metrics: Where matches, redactions, failures and durations are counted.
            Defaults to a no-op.
        then: A scrubber run on the text this one leaves. It runs only when the
            config masks text, so not under ``observe_only``.

    Raises:
        ValueError: For a ``secrets.patterns`` selector that was removed, a
            ``pii.regions`` entry grippo has no checks for, or any setting
            grippo rejects: an unknown rule id, allowlist key, LogFP member or
            ``allow_marker``, or a malformed field path.
        OSError: ``secrets.config_file`` can't be read.
    """

    def __init__(
        self, config: ScrubConfig | None = None, metrics: ScrubMetrics | None = None, then: Scrubber | None = None
    ) -> None:
        self._config = config if config is not None else ScrubConfig()
        self._then = None if self._config.observe_only else then
        self._metrics = metrics if metrics is not None else ScrubMetrics.noop()
        secrets_config = self._config.secrets
        if secrets_config.patterns in _REMOVED_SELECTORS:
            raise ValueError(f"secrets patterns={secrets_config.patterns!r} was removed; use 'gitleaks' or 'minimal'.")
        unknown_regions = sorted(set(self._config.pii.regions) - set(grippo.PII_REGIONS))
        if unknown_regions:
            raise ValueError(f"pii regions {unknown_regions} are not grippo's; it has {list(grippo.PII_REGIONS)}")
        config_file = secrets_config.config_file
        self._rules_config = Path(config_file).read_text(encoding="utf-8") if config_file else None
        self._secrets_on = secrets_config.enabled and secrets_config.patterns != "off"
        # The excluded rules grippo knows. It refuses an unknown id, which warns here instead.
        self._excluded: list[str] = []
        if self._secrets_on and secrets_config.exclude_rules:
            unknown = _rules_unknown(secrets_config.exclude_rules, self._rules_config)
            self._excluded = sorted(set(secrets_config.exclude_rules) - set(unknown))
            if unknown:
                warnings.warn(
                    f"exclude_rules names rule(s) the gitleaks rule set does not carry: {', '.join(unknown)}. "
                    "Nothing was excluded for them -- check the rule ids.",
                    RuntimeWarning,
                    stacklevel=3,
                )
        # One key for the process, so a rebuild hashes a value as before it.
        self._hash_key = self._key() if self._config.hash_redaction else None
        self._policy_options = self._options()
        # The field layer alone compiles in about 2 ms and checks every policy setting, rule ids included.
        grippo.ScrubRules(self._rules_config, layers=["field"]).policy(**self._policy_options)
        self._lock = threading.Lock()
        # The config's rules, compiled on the first scrub. An operator's gitleaks file compiles now,
        # so a rule that can't run stops startup rather than withholding every log line.
        self._rules: grippo.ScrubRules | None = None
        if self._rules_config is not None:
            self._rules = grippo.ScrubRules(**self._rule_options())
        # (term generation, the configured scrubber, the field-name scrubber), built on first use.
        self._built: tuple[int, grippo.Scrubber, grippo.Scrubber] | None = None

    @property
    def config(self) -> ScrubConfig:
        """The scrubber's configuration. Read-only."""
        return self._config

    @staticmethod
    def _key() -> bytes:
        """Return ``LOG_SCRUB_HASH_KEY`` as the hash key, or a random one for this process when it is unset.

        Raises:
            ValueError: If ``LOG_SCRUB_HASH_KEY`` is set to under 16 bytes, grippo's minimum.
        """
        configured = (control_var("LOG_SCRUB_HASH_KEY") or "").encode("utf-8")
        if not configured:
            return secrets.token_bytes(32)
        if len(configured) < _MIN_HASH_KEY_BYTES:
            raise ValueError(
                f"LOG_SCRUB_HASH_KEY is {len(configured)} bytes, and hash redaction needs "
                f"at least {_MIN_HASH_KEY_BYTES}"
            )
        return configured

    def _rule_options(self) -> dict[str, Any]:
        """Return the grippo ``ScrubRules`` arguments the config gives."""
        config = self._config
        layers = ["field"]
        without: list[str] = []
        only: list[str] | None = None
        regions: list[str] | None = None
        if self._secrets_on:
            layers.append("secret")
            without.extend(self._excluded)
            if config.secrets.patterns == "minimal":
                only = list(MINIMAL_RULES)
        if config.fields.enabled:
            layers.append("text")
        if config.pii.enabled:
            layers.append("pii")
            validators = config.pii.validators
            without.extend(rule for toggle, rule in _PII_RULES.items() if not getattr(validators, toggle))
            regions = list(config.pii.regions) or None
        return {
            "config": self._rules_config,
            "layers": layers,
            "only_rules": only,
            "without_rules": without or None,
            "regions": regions,
        }

    def _options(self) -> dict[str, Any]:
        """Return the grippo ``policy()`` arguments the config gives, credential terms aside."""
        config = self._config
        if config.observe_only:
            redaction = "observe"
        elif self._hash_key is not None:
            redaction = "hash"
        else:
            redaction = "mask"
        return {
            "redaction": redaction,
            "hash_key": self._hash_key if redaction == "hash" else None,
            "except_fields": list(config.except_fields) or None,
            "observe_rules": list(config.observe_rules) or None,
            "allow": [dict(allowlist) for allowlist in config.allow] or None,
            "allow_rules": _allow_rules(config.allow_rules) or None,
            "allow_marker": config.allow_marker,
            "log_fp": _log_fp(config.log_fp),
            "skip_log_fp": _log_fp(config.skip_log_fp),
        }

    def _scrubbers(self) -> tuple[grippo.Scrubber, grippo.Scrubber]:
        """Return the configured scrubber and the field-name one, policies for the credential terms held now."""
        generation = SensitiveDataFilter._generation
        built = self._built
        if built is None or built[0] != generation:
            with self._lock:
                built = self._built
                if built is None or built[0] != generation:
                    if self._rules is None:
                        self._rules = grippo.ScrubRules(**self._rule_options())
                    terms = sorted(credential_terms())
                    full = self._rules.policy(**self._policy_options, credential_terms=terms)
                    names = self._rules.policy(
                        layers=["field"],
                        credential_terms=terms,
                        except_fields=self._policy_options["except_fields"],
                    )
                    built = (generation, full, names)
                    self._built = built
                    self._built_once(full)
        return built[1], built[2]

    def _built_once(self, scrubber: grippo.Scrubber) -> None:
        """Report the build to the metrics: each rule grippo left out, and grippo's version."""
        if not self._metrics.enabled:
            return
        # Imported here because importlib.metadata costs more than the rest of this module's import.
        from importlib.metadata import version

        for name, kind, _reason in scrubber.skipped():
            if kind == "rule":
                self._metrics.set_skipped("secret", name)
        self._metrics.set_pattern_version("grippo", version("grippo"))

    def _count(self, report: grippo.Report, kinds: Collection[str] = ("redacted", "observed")) -> None:
        """Add one scrub's report to the match and redaction counters."""
        for rule, layer, kind, count in report.counts():
            if kind in kinds:
                label = grippo.rule_token(rule)
                self._metrics.inc_match(layer, label, count)
                if kind == "redacted":
                    self._metrics.inc_redaction(layer, label, count)

    def _timed[T](self, run: Callable[[], T]) -> T:
        """Return ``run()``, its duration observed and a failure counted before it propagates."""
        start = time.perf_counter()
        try:
            out = run()
        except Exception as exc:
            self._metrics.inc_error(_ALL_LAYERS, type(exc).__name__)
            raise
        self._metrics.observe_duration(_ALL_LAYERS, time.perf_counter() - start)
        return out

    def _finish(self, text: str) -> str:
        """Return ``text`` through the scrubber that runs after this one, or as it is when it is blank.

        The logger files a message under a blank key, which that scrubber could change.

        Raises:
            TypeError: That scrubber returned something other than text.
        """
        if self._then is None or not text.strip():
            return text
        out = self._then.scrub(text)
        if not isinstance(out, str):
            raise TypeError(f"{type(self._then).__name__}.scrub returned a {type(out).__name__}")
        return out

    def _scrub_text(self, text: str) -> tuple[str, grippo.Report]:
        out, report = self._scrubbers()[0].scrub_text(text)
        return self._finish(out), report

    def scrub(self, text: str) -> str:
        """Return ``text`` with every finding replaced, or unchanged when the config turns scrubbing off.

        ``observe_only`` counts what it finds and leaves the text as it is.

        Raises:
            Exception: Whatever grippo or the scrubber after it raises. The logger withholds the text then.
        """
        if not self._config.enabled or not text:
            return text
        if not self._metrics.enabled:
            return self._scrub_uncounted(text)
        out, report = self._timed(lambda: self._scrub_text(text))
        self._count(report)
        return out

    def _scrub_before_cut(self, text: str) -> str:
        """Return what :meth:`scrub` returns, counting what it masks and not what it leaves for the next scrub to find."""
        if not self._config.enabled or not text or not self._metrics.enabled:
            return self._scrub_uncounted(text)
        out, report = self._timed(lambda: self._scrub_text(text))
        self._count(report, kinds=("redacted",))
        return out

    def _scrub_uncounted(self, text: str) -> str:
        """Return what :meth:`scrub` returns, adding nothing to the match and redaction counters."""
        if not self._config.enabled or not text:
            return text
        return self._timed(lambda: self._finish(self._scrubbers()[0].scrub_text_or_none(text) or text))

    def scrub_value(self, value: object, *, names_only: bool = False, max_depth: int, max_strings: int) -> Any:
        """Return a copy of ``value`` as JSON-native data, scrubbed as a log record's fields are.

        The value under a credential name is masked always. Every other key and
        string is scrubbed too, unless ``names_only`` is set or the config turns
        scrubbing off, and under ``observe_only``, which leaves them as they are.

        Args:
            value: The record's fields, or any value.
            names_only: Mask credential values and nothing else, for a level the gate leaves unscrubbed.
            max_depth: A container this deep reads ``<depth limit>``.
            max_strings: Keys and strings read inside containers. A container this cuts partway reads ``<elided>`` whole.

        Returns:
            The scrubbed copy, a value JSON can hold.

        Raises:
            Exception: Whatever grippo or the scrubber after it raises.
        """
        full, names = self._scrubbers()
        keys_only = names_only or not self._config.enabled or self._config.observe_only
        scrubber = names if keys_only else full

        def run() -> tuple[Any, grippo.Report]:
            out, report = scrubber.scrub_value(value, default=str, max_depth=max_depth, max_strings=max_strings)
            return (out if keys_only or self._then is None else scrub_strings(out, self._finish)), report

        out, report = self._timed(run)
        if self._metrics.enabled:
            self._count(report)
            for kind, count in report.stand_ins():
                self._metrics.inc_dropped(kind, count)
        return out

    def __repr__(self) -> str:
        layers = self._rule_options()["layers"]
        return (
            f"LayeredScrubber(layers={layers}, enabled={self._config.enabled}, "
            f"observe_only={self._config.observe_only})"
        )
