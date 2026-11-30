#  Project:   scalo
#  File:      src/scalo/logger/scrub/secrets.py
#  Purpose:   Layer 1 -- gitleaks-style secret-artefact scrubber
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Layer 1 -- secret-artefact scrubber.

Detects gitleaks-style secrets (AWS keys, GitHub tokens, JWTs,
private keys, third-party SaaS API keys) and exposes them via the
:class:`Scrubber` Protocol.

Delegates to :class:`GitleaksTomlScrubber`, loaded from the bundled gitleaks rules.
"""

import warnings

from .gitleaks_toml import GitleaksTomlScrubber, load_gitleaks_rules
from .labeler import LabelFn
from .metrics import ScrubMetrics

# Minimal subset of high-signal rule IDs from upstream gitleaks.toml --
# used when patterns="minimal". Matches the historical SECRETS_PLUGINS_LITE
# list using the upstream rule IDs.
_MINIMAL_RULES: frozenset[str] = frozenset(
    {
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
    }
)


class SecretsScrubber:
    """L1 -- secret artefacts.

    Two rule sets selectable via ``patterns``, both TOML-driven:

    - ``"gitleaks"`` (default) -- loads the bundled ``gitleaks.toml``
      (vendored from ``hyperi-ai/standards/patterns/gitleaks.toml``).
      Cross-language parity contract per spec Section 3.2.
    - ``"minimal"`` -- restricted to a high-signal subset
      (the 13 rules in ``_MINIMAL_RULES``) for hot-ish paths.
    - ``"off"`` -- no-op.

    The ``"detect-secrets"`` and ``"detect-secrets-minimal"`` selectors
    were removed and raise ``ValueError``.

    Args:
        patterns: rule-set selector (see above).
        labeler: redaction-label producer. Defaults to static
            ``[LABEL_REDACTED]``; pass the result of
            :func:`make_hash_labeler` for deterministic-hash mode.
        metrics: :class:`ScrubMetrics` instance. Defaults to no-op.
        exclude_rules: gitleaks rule ids to leave out of the selected
            set. Honoured by the ``"gitleaks"`` and ``"minimal"`` paths;
            ``"off"`` warns and ignores it.
    """

    # Removed with the detect-secrets backend. Raise rather than let them
    # fall through to the gitleaks default.
    _REMOVED_SELECTORS = frozenset({"detect-secrets", "detect-secrets-minimal"})

    def __init__(
        self,
        patterns: str = "gitleaks",
        labeler: LabelFn | None = None,
        metrics: ScrubMetrics | None = None,
        exclude_rules: frozenset[str] = frozenset(),
    ) -> None:
        self._metrics = metrics if metrics is not None else ScrubMetrics.noop()
        self.patterns = patterns

        if patterns in self._REMOVED_SELECTORS:
            raise ValueError(f"secrets patterns={patterns!r} was removed; use 'gitleaks' or 'minimal'.")
        if patterns == "off":
            if exclude_rules:
                warnings.warn(
                    f"exclude_rules names gitleaks rule ids; it is IGNORED for patterns={patterns!r}, "
                    "which runs no rules.",
                    RuntimeWarning,
                    stacklevel=2,
                )
            # An empty rule set: scrub() returns its input unchanged.
            self._inner = GitleaksTomlScrubber(
                labeler=labeler,
                metrics=self._metrics,
                rule_ids=frozenset(),
            )
        elif patterns in ("gitleaks", "minimal"):
            rule_ids = _MINIMAL_RULES if patterns == "minimal" else None
            self._inner = GitleaksTomlScrubber(
                labeler=labeler,
                metrics=self._metrics,
                rule_ids=rule_ids,
                exclude_rule_ids=exclude_rules,
            )
        else:
            # Unknown selector -- default to the canonical TOML path.
            self._inner = GitleaksTomlScrubber(
                labeler=labeler,
                metrics=self._metrics,
                exclude_rule_ids=exclude_rules,
            )

    def scrub(self, text: str) -> str:
        """Return ``text`` with secret artefacts redacted by the selected implementation."""
        return self._inner.scrub(text)

    def __repr__(self) -> str:
        return f"SecretsScrubber(patterns={self.patterns!r})"


# Re-export for callers wanting to interrogate the bundled rule set.
__all__ = ["SecretsScrubber", "load_gitleaks_rules"]
