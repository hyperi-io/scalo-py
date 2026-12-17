#  Project:   scalo
#  File:      src/scalo/logger/scrub/chain.py
#  Purpose:   LayeredScrubber, grippo configured from a ScrubConfig, and NoOpScrubber
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The scrubber the logger runs, and a pass-through for tests.

:class:`LayeredScrubber` runs grippo with the layers a :class:`ScrubConfig`
turns on and the credential terms the process holds, rebuilt when
:meth:`~scalo.logger.filters.SensitiveDataFilter.add_sensitive_fields` adds a
term. :class:`NoOpScrubber` returns its input unchanged.
"""

import secrets
import threading
import time
import warnings
from collections.abc import Callable
from typing import Any

import grippo

from ..._env_compat import control_var
from ..filters import SensitiveDataFilter, credential_scrubber, credential_terms
from .config import ScrubConfig
from .metrics import ScrubMetrics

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


class NoOpScrubber:
    """Scrubber that returns its input unchanged, for tests and dependency injection."""

    def scrub(self, text: str) -> str:
        """Return ``text`` unchanged."""
        return text

    def __repr__(self) -> str:
        return "NoOpScrubber()"


def _rules_unknown(ids: frozenset[str]) -> list[str]:
    """Return the ids among ``ids`` that grippo's gitleaks rule set has no rule for."""
    known = {rule for rule, layer in grippo.known_rules() if layer == "secret"}
    return sorted(ids - known)


class LayeredScrubber:
    """grippo, configured from a :class:`ScrubConfig`: gitleaks secrets, credential names and pairs, and PII.

    The value under a credential field name is masked whatever the config's
    layer toggles and log-level gate say. ``secrets``, ``fields`` and ``pii``
    turn grippo's secret, text and PII layers on and off. grippo itself builds
    on the first scrub, and again when a credential term is added.

    Args:
        config: The configuration. Defaults to :class:`ScrubConfig`'s.
        metrics: Where matches, redactions, failures and durations are counted.
            Defaults to a no-op.

    Raises:
        ValueError: For a ``secrets.patterns`` selector that was removed, or a
            ``pii.regions`` entry grippo has no checks for.
    """

    def __init__(self, config: ScrubConfig | None = None, metrics: ScrubMetrics | None = None) -> None:
        self._config = config if config is not None else ScrubConfig()
        self._metrics = metrics if metrics is not None else ScrubMetrics.noop()
        secrets_config = self._config.secrets
        if secrets_config.patterns in _REMOVED_SELECTORS:
            raise ValueError(f"secrets patterns={secrets_config.patterns!r} was removed; use 'gitleaks' or 'minimal'.")
        unknown_regions = sorted(set(self._config.pii.regions) - set(grippo.PII_REGIONS))
        if unknown_regions:
            raise ValueError(f"pii regions {unknown_regions} are not grippo's; it has {list(grippo.PII_REGIONS)}")
        self._secrets_on = secrets_config.enabled and secrets_config.patterns != "off"
        # The excluded rules grippo knows. It refuses an unknown id, which warns here instead.
        self._excluded: list[str] = []
        if self._secrets_on and secrets_config.exclude_rules:
            unknown = _rules_unknown(secrets_config.exclude_rules)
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
        self._lock = threading.Lock()
        # The config's rules compiled once, so a new credential term builds a policy and compiles no regex.
        self._rules: grippo.ScrubRules | None = None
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
        return {"layers": layers, "only_rules": only, "without_rules": without or None, "regions": regions}

    def _policy(self, terms: frozenset[str]) -> grippo.Scrubber:
        """Return a scrubber over the compiled rules, masking under ``terms`` as credential names."""
        if self._config.observe_only:
            redaction = "observe"
        elif self._hash_key is not None:
            redaction = "hash"
        else:
            redaction = "mask"
        if self._rules is None:
            self._rules = grippo.ScrubRules(**self._rule_options())
        return self._rules.policy(
            redaction=redaction,
            hash_key=self._hash_key if redaction == "hash" else None,
            credential_terms=sorted(terms),
        )

    def _scrubbers(self) -> tuple[grippo.Scrubber, grippo.Scrubber]:
        """Return the configured scrubber and the field-name one, built for the credential terms held now."""
        generation = SensitiveDataFilter._generation
        built = self._built
        if built is None or built[0] != generation:
            with self._lock:
                built = self._built
                if built is None or built[0] != generation:
                    terms = credential_terms()
                    full = self._policy(terms)
                    built = (generation, full, credential_scrubber(terms, ("field",)))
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

    def _count(self, report: grippo.Report) -> None:
        """Add one scrub's report to the match and redaction counters."""
        for rule, layer, kind, count in report.counts():
            if kind in ("redacted", "observed"):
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

    def scrub(self, text: str) -> str:
        """Return ``text`` with every finding replaced, or unchanged when the config turns scrubbing off.

        ``observe_only`` counts what it finds and leaves the text as it is.

        Raises:
            Exception: Whatever grippo raises. The logger withholds the text then.
        """
        if not self._config.enabled or not text:
            return text
        scrubber = self._scrubbers()[0]
        if not self._metrics.enabled:
            return self._timed(lambda: scrubber.scrub_text_or_none(text)) or text
        out, report = self._timed(lambda: scrubber.scrub_text(text))
        self._count(report)
        return out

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
            Exception: Whatever grippo raises.
        """
        full, names = self._scrubbers()
        keys_only = names_only or not self._config.enabled or self._config.observe_only
        scrubber = names if keys_only else full
        out, report = self._timed(
            lambda: scrubber.scrub_value(value, default=str, max_depth=max_depth, max_strings=max_strings)
        )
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
