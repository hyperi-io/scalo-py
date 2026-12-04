#  Project:   scalo
#  File:      src/scalo/logger/scrub/config.py
#  Purpose:   Configuration dataclasses matching spec Section 6
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Scrubber configuration schema.

Mirrors the canonical YAML in spec Section 6. Each language maps these keys
identically -- the config is part of the cross-language contract.
"""

from dataclasses import dataclass, field


@dataclass(slots=True)
class FieldsConfig:
    """Credential pairs in text (``password=...``, ``"token":...``), grippo's text layer.

    The value under a credential name in a record's fields is masked whether
    this is on or off.
    """

    enabled: bool = True


@dataclass(slots=True)
class SecretsConfig:
    """Secret artefacts by gitleaks' rules, grippo's secret layer.

    Args:
        enabled: master toggle for the layer.
        patterns: rule-set selector -- ``"gitleaks"`` (full),
            ``"minimal"`` (the high-signal rules in
            :data:`~scalo.logger.scrub.chain.MINIMAL_RULES`), or ``"off"``.
        entropy_filter: NOT IMPLEMENTED. Reserved for an opt-in
            pure-entropy scan. Nothing reads this field, so setting it True
            does NOT turn on entropy detection. ``build_scrubber`` warns if
            you enable it, because a silently-inert security control is worse
            than an absent one.
        token_efficiency: NOT IMPLEMENTED. Reserved for a repeated-token
            match cache. Nothing reads this field, so setting it True has
            no effect on hot-path cost.
        exclude_rules: gitleaks rule ids to drop from the selected set,
            e.g. ``frozenset({"generic-api-key"})``, whose match on the word
            ``keys`` eats ordinary log prose. Every other rule still runs,
            so narrow one false positive here rather than switching to
            ``"minimal"``. Honoured by ``"gitleaks"`` and ``"minimal"``.
    """

    enabled: bool = True
    patterns: str = "gitleaks"
    entropy_filter: bool = False
    token_efficiency: bool = False
    # Last, so a positional constructor call keeps its meaning.
    exclude_rules: frozenset[str] = frozenset()


@dataclass(slots=True)
class NationalIdsConfig:
    """National-ID checks, by ISO 3166-1 alpha-2 country code.

    grippo checks AU numbers only: ABN, ACN, TFN and Medicare. ``["au"]``, the
    default, runs them, and a list without ``"au"`` turns them off. Any other
    country code checks nothing.
    """

    enabled: list[str] = field(default_factory=lambda: ["au"])


@dataclass(slots=True)
class PiiValidatorsConfig:
    """PII check toggles, each one of grippo's PII rules.

    - ``credit_card`` -- a card number that passes the Luhn check
    - ``iban`` -- an IBAN that passes mod-97
    - ``email`` -- an email address, literal or percent-encoded
    - ``phone`` -- an international phone number
    - ``national_ids`` -- the AU numbers, see :class:`NationalIdsConfig`
    """

    credit_card: bool = True
    iban: bool = True
    email: bool = True
    phone: bool = True
    national_ids: NationalIdsConfig = field(default_factory=NationalIdsConfig)


@dataclass(slots=True)
class PiiConfig:
    """PII values, each confirmed by its own check, grippo's PII layer.

    Args:
        enabled: master toggle for the layer.
        validators: per-validator toggles (see :class:`PiiValidatorsConfig`).
        token_efficiency: NOT IMPLEMENTED. Reserved for a repeated-match
            result cache. Nothing reads this field, so setting it True has no
            effect.

    There is no NLP or NER layer: its false-positive rate on log content is
    too high and its cost per call too large for a logger.
    """

    enabled: bool = True
    validators: PiiValidatorsConfig = field(default_factory=PiiValidatorsConfig)
    token_efficiency: bool = False


@dataclass(slots=True)
class LogLevelsConfig:
    """Per-log-level scrubbing gate.

    Every level is scrubbed by default, as scalo-rs scrubs every level. Setting
    a level to False bypasses the scrubber for records at that level, so their
    message and traceback reach the sinks unscrubbed.
    """

    error: bool = True
    warn: bool = True
    info: bool = True
    debug: bool = True
    trace: bool = True


@dataclass(slots=True)
class ScrubConfig:
    """Top-level scrubber configuration. Mirrors spec Section 6 verbatim.

    Args:
        enabled: master switch. False leaves text unscrubbed, and a
            credential field's value is still masked.
        observe_only: detect-only mode. Emit metrics, leave output
            unchanged. For tuning in staging (spec Section 5.5).
        hash_redaction: deterministic short-hash labels. When True,
            redactions look like ``[EMAIL_a3f5b2c4d6e8f0019c27e4b1d05a6f38]`` so operators can
            correlate the same value across log lines without
            revealing it (spec Section 4.4).
        metrics_enabled: emit per-layer scrub metrics (spec Section 8). True
            by default. Operator kill-switch -- set False to skip every
            metric call on ultra-hot paths where the ~1-2µs/layer
            histogram observation is unacceptable. Independent of
            ``observe_only`` (which is about whether to redact, not
            whether to measure).
        metrics_type_cardinality_cap: soft cap on distinct values for
            the ``type`` label of ``log_scrub_matches_total`` and
            ``log_scrub_redactions_total`` within a single scrubber
            instance. Once the cap is reached, further new ``type``
            labels are recorded under ``"OVER_CAP"`` and a one-shot
            warning is emitted. Defaults to 64 -- bounded by the
            gitleaks rule labels plus the PII types. Set to 0 to disable
            the cap.
        fields: credential pairs in text.
        secrets: gitleaks secrets.
        pii: PII values.
        log_levels: per-log-level gate.
    """

    enabled: bool = True
    observe_only: bool = False
    hash_redaction: bool = False
    metrics_enabled: bool = True
    metrics_type_cardinality_cap: int = 64
    fields: FieldsConfig = field(default_factory=FieldsConfig)
    secrets: SecretsConfig = field(default_factory=SecretsConfig)
    pii: PiiConfig = field(default_factory=PiiConfig)
    log_levels: LogLevelsConfig = field(default_factory=LogLevelsConfig)
