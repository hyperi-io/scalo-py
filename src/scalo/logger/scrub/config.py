#  Project:   scalo
#  File:      src/scalo/logger/scrub/config.py
#  Purpose:   Configuration dataclasses matching spec Section 6
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Scrubber configuration schema, the ``logger.scrub`` keys.

Each key resolves into an argument of grippo's ``ScrubRules`` or its
``policy()``, under grippo's own name where scalo adds nothing to it.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

# A gitleaks allowlist as grippo takes it: ``regexes``, ``stopwords``, ``regexTarget``, ``condition``.
type Allowlist = Mapping[str, str | Sequence[str]]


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
        config_file: A gitleaks TOML file whose rules replace grippo's
            bundled set, read when the scrubber is built.
    """

    enabled: bool = True
    patterns: str = "gitleaks"
    entropy_filter: bool = False
    token_efficiency: bool = False
    # Last, so a positional constructor call keeps its meaning.
    exclude_rules: frozenset[str] = frozenset()
    config_file: str | None = None


@dataclass(slots=True)
class PiiValidatorsConfig:
    """PII check toggles, each one of grippo's PII rules.

    - ``credit_card`` -- a card number that passes the Luhn check
    - ``iban`` -- an IBAN that passes mod-97
    - ``email`` -- an email address, literal or percent-encoded
    - ``phone`` -- an international phone number
    """

    credit_card: bool = True
    iban: bool = True
    email: bool = True
    phone: bool = True


@dataclass(slots=True)
class PiiConfig:
    """PII values, each confirmed by its own check, grippo's PII layer.

    Args:
        enabled: master toggle for the layer.
        validators: per-validator toggles (see :class:`PiiValidatorsConfig`).
        regions: region codes from ``grippo.PII_REGIONS`` whose PII checks
            grippo adds. None by default.
        token_efficiency: NOT IMPLEMENTED. Reserved for a repeated-match
            result cache. Nothing reads this field, so setting it True has no
            effect.

    There is no NLP or NER layer: its false-positive rate on log content is
    too high and its cost per call too large for a logger.
    """

    enabled: bool = True
    validators: PiiValidatorsConfig = field(default_factory=PiiValidatorsConfig)
    token_efficiency: bool = False
    regions: tuple[str, ...] = ()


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
    """Top-level scrubber configuration, the ``logger.scrub`` section.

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
        allow: gitleaks allowlists every check honours. A find one matches is
            left as written.
        allow_rules: allowlists for named rules, each a mapping of ``rules``
            (the rule ids) and the allowlist's own keys.
        allow_marker: ``"honour"`` lets ``gitleaks:allow`` on a line keep its
            secrets. ``"ignore"``, the default, masks them.
        observe_rules: rule ids whose finds are counted and left as written.
        log_fp: grippo's LogFP members to check like any other value, or
            ``"all"``. A member is a log value a check would take for PII or a
            secret, such as ``epoch_ms``. Empty keeps grippo's default.
        skip_log_fp: LogFP members to leave alone after ``log_fp``, or ``"all"``.
        except_fields: record field paths left as written, ``"audit.*"`` for
            everything below ``audit``. An exception wins over a credential
            name, and what it hides is still counted.
        type: the scrubber of the app's own that runs on what this one leaves,
            by the name it has in ``scalo.plugins.Plugins``. None runs scalo's alone.
        settings: that scrubber's ``logger.scrub.<type>`` section.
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
    allow: tuple[Allowlist, ...] = ()
    allow_rules: tuple[Mapping[str, str | Sequence[str]], ...] = ()
    allow_marker: Literal["ignore", "honour"] = "ignore"
    observe_rules: tuple[str, ...] = ()
    log_fp: tuple[str, ...] | Literal["all"] = ()
    skip_log_fp: tuple[str, ...] | Literal["all"] = ()
    except_fields: tuple[str, ...] = ()
    type: str | None = None
    settings: Mapping[str, Any] = field(default_factory=dict)
