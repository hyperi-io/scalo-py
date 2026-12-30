#  Project:   scalo
#  File:      src/scalo/logger/scrub_resolver.py
#  Purpose:   Resolve a Scrubber instance from setup() args + config dict
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Build a :class:`Scrubber` from logger setup arguments and the ``logging.*`` config dict.

Resolution priority (highest wins):

1. Explicit ``scrubber=`` kwarg to :func:`setup` -- operator chose
   exactly which scrubber object to use.
2. Explicit ``scrub_config=`` kwarg -- operator built a
   :class:`ScrubConfig` and wants the factory to materialise it.
3. ``logger.scrub.*`` keys in the config dict -- new hierarchical
   schema per spec Section 6.
4. ``logging.mask_sensitive_data`` / ``logging.masking_level``
   legacy keys -- emit a deprecation warning, map to ScrubConfig.
5. Defaults -- :class:`ScrubConfig` with all layers enabled.

Returns a :class:`LayeredScrubber` (or whatever the explicit
``scrubber=`` was), never ``None``. A disabled scrubber is still a
scrubber that returns input unchanged.
"""

import warnings
from typing import TYPE_CHECKING, Any, Literal

from scalo._env_compat import lower_keys
from scalo._ignored import number_or_default

from .._bools import read_bool
from .scrub import (
    FieldsConfig,
    LogLevelsConfig,
    PiiConfig,
    PiiValidatorsConfig,
    Scrubber,
    ScrubConfig,
    SecretsConfig,
    build_scrubber,
)

if TYPE_CHECKING:
    from scalo.plugins import Plugins


def resolve_scrubber(
    *,
    scrubber: Scrubber | None = None,
    scrub_config: ScrubConfig | None = None,
    mask_sensitive: bool | None = None,
    masking_level: str | None = None,
    config_dict: dict[str, Any] | None = None,
    metrics: Any | None = None,
    plugins: Plugins | None = None,
) -> Scrubber:
    """Resolve a :class:`Scrubber` from setup args + config dict.

    See module docstring for resolution priority.

    ``metrics`` is a ``MetricsManager`` (or any backend ``ScrubMetrics``
    accepts). Pass it and the scrub layers emit the metrics the parity
    manifest publishes; omit it and they stay no-op. Without this parameter
    there was no path at all from ``setup()`` to ``ScrubMetrics``, so
    ``scrub.metrics_enabled`` was a knob that could not do anything.

    ``plugins`` holds the app's own scrubbers, one of which the config's
    ``type`` may name.

    Raises:
        ValueError: ``type`` names no scrubber in ``plugins``.
    """
    scrub_metrics = _build_scrub_metrics(metrics)

    # 1. Explicit scrubber instance
    if scrubber is not None:
        return scrubber

    # 2. Explicit ScrubConfig
    if scrub_config is not None:
        return build_scrubber(scrub_config, metrics=scrub_metrics, then=_own_scrubber(scrub_config, plugins))

    # 3. Explicit legacy kwargs override config_dict
    if mask_sensitive is not None or masking_level is not None:
        return build_scrubber(
            _legacy_to_scrub_config(mask_sensitive, masking_level),
            metrics=scrub_metrics,
        )

    config = config_dict or {}

    # 4. New schema in config -- `logger.scrub.*`
    if "scrub" in config:
        parsed = parse_scrub_config(config["scrub"])
        return build_scrubber(parsed, metrics=scrub_metrics, then=_own_scrubber(parsed, plugins))

    # 5. Legacy schema in config
    if "mask_sensitive_data" in config or "masking_level" in config:
        warnings.warn(
            "logging.mask_sensitive_data and logging.masking_level are "
            "deprecated. Migrate to logger.scrub.* per the spec -- old "
            "keys will be removed in a future release.",
            DeprecationWarning,
            stacklevel=3,
        )
        return build_scrubber(
            _legacy_to_scrub_config(
                config.get("mask_sensitive_data"),
                config.get("masking_level"),
            ),
            metrics=scrub_metrics,
        )

    # 6. Defaults
    return build_scrubber(metrics=scrub_metrics)


class UnregisteredScrubberError(ValueError):
    """``logger.scrub.type`` names a scrubber no one registered."""


class Withheld:
    """Stands in for an app's scrubber that isn't there: the logger withholds what a scrubber raises on."""

    def __init__(self, _section: Any = None) -> None:
        """Take the section the real one would be built from."""

    def scrub(self, text: str) -> str:
        """Raise on any text, because none of it can be shown."""
        if not text:
            return text
        raise RuntimeError("the app's scrubber isn't there")


def _own_scrubber(config: ScrubConfig, plugins: Plugins | None) -> Scrubber | None:
    """Build the scrubber ``config.type`` names, or return None when it names none."""
    if config.type is None:
        return None
    registered = plugins.scrubber if plugins else {}
    if config.type not in registered:
        # Falling back to scalo's rules alone would log what the app's own would have masked.
        raise UnregisteredScrubberError(
            f"logger.scrub.type is {config.type!r}, and no scrubber is registered under that name: "
            f"{', '.join(sorted(registered)) or 'there are none'}"
        )
    return registered[config.type](config.settings)


def _build_scrub_metrics(metrics: Any | None) -> Any | None:
    """Wrap a metrics manager in :class:`ScrubMetrics`, or pass through.

    Accepts either a raw ``MetricsManager`` (the common case -- the caller
    should not have to know about ``ScrubMetrics``) or an already-built
    ``ScrubMetrics``. Returns None when no metrics were supplied, which
    leaves ``build_scrubber`` on its no-op path.
    """
    if metrics is None:
        return None
    from .scrub.metrics import ScrubMetrics

    if isinstance(metrics, ScrubMetrics):
        return metrics
    return ScrubMetrics.from_manager(metrics)


def _legacy_to_scrub_config(
    mask_sensitive: bool | None,
    masking_level: str | None,
) -> ScrubConfig:
    """Map legacy ``mask_sensitive`` / ``masking_level`` to ScrubConfig.

    Legacy semantics:

    - ``mask_sensitive=False`` -> entire scrubber disabled
    - ``masking_level="simple"`` -> field-name regex only (no L3 PII layer)
    - ``masking_level="advanced"`` -> enables L3 algorithmic PII
      validators (credit card / IBAN / email / phone)
    - ``masking_level="advanced-ner"`` / ``"presidio"`` -> deprecated.
      NLP/NER scrubbing was dropped from scope. Both emit deprecation
      warnings and map to ``"advanced"``.
    """
    if mask_sensitive is False:
        return ScrubConfig(enabled=False)

    level = (masking_level or "advanced").lower()

    if level == "simple":
        # Field-name only -- no PII layer
        return ScrubConfig(
            pii=PiiConfig(enabled=False),
        )
    if level == "advanced":
        # Structured PII validators on -- default ScrubConfig
        return ScrubConfig()
    if level in ("advanced-ner", "presidio"):
        warnings.warn(
            f"masking_level={level!r} is deprecated: NLP/NER scrubbing has "
            "been dropped from scalo (false-positive rate on log "
            "content was unacceptable). Mapping to 'advanced' "
            "(algorithmic PII validators).",
            DeprecationWarning,
            stacklevel=4,
        )
        return ScrubConfig()

    # Unknown level -> default scrubber
    warnings.warn(
        f"masking_level={level!r} not recognised -- using defaults. Valid: 'simple', 'advanced'.",
        UserWarning,
        stacklevel=4,
    )
    return ScrubConfig()


def parse_scrub_config(d: dict[str, Any]) -> ScrubConfig:
    """Parse a ``logger.scrub.*`` config dict into a ScrubConfig.

    Missing keys and blank booleans take defaults and unknown keys are dropped.
    A boolean reads as true/false, 1/0, yes/no or on/off in any case.

    Args:
        d: The ``logger.scrub`` section of a loaded config.

    Returns:
        The scrub configuration those keys describe.

    Raises:
        TypeError: If ``d``, the section ``type`` names, or an entry of ``allow``
            or ``allow_rules``, is not a mapping, as when ``logger.scrub`` is set
            to a bare value.
        ValueError: A boolean key holds something else, or ``allow_marker`` is
            neither ``ignore`` nor ``honour``.
    """
    if not isinstance(d, dict):
        raise TypeError(f"logger.scrub must be a mapping of settings, not {type(d).__name__}")

    def _bool(value: Any, key: str, default: bool) -> bool:
        # Read as off, a typo would stop the scrubbing without saying so.
        if isinstance(value, str) and not value.strip():
            return default
        return read_bool(value, f"logger.scrub.{key}", default=default)

    def _list_str(value: Any, default: list[str]) -> list[str]:
        if value is None:
            return list(default)
        if isinstance(value, (list, tuple)):
            return [str(v) for v in value]
        if isinstance(value, str):
            # Allow comma-separated string for env-var convenience
            return [s.strip() for s in value.split(",") if s.strip()]
        return list(default)

    # Subsection helpers
    def _fields(sub: dict | None) -> FieldsConfig:
        sub = sub or {}
        return FieldsConfig(enabled=_bool(sub.get("enabled"), "fields.enabled", True))

    def _secrets(sub: dict | None) -> SecretsConfig:
        sub = sub or {}
        return SecretsConfig(
            enabled=_bool(sub.get("enabled"), "secrets.enabled", True),
            patterns=str(sub.get("patterns", "gitleaks")),
            entropy_filter=_bool(sub.get("entropy_filter"), "secrets.entropy_filter", False),
            token_efficiency=_bool(sub.get("token_efficiency"), "secrets.token_efficiency", False),
            exclude_rules=frozenset(_list_str(sub.get("exclude_rules"), [])),
            config_file=str(sub["config_file"]) if sub.get("config_file") else None,
        )

    def _validators(sub: dict | None) -> PiiValidatorsConfig:
        sub = sub or {}
        return PiiValidatorsConfig(
            credit_card=_bool(sub.get("credit_card"), "pii.validators.credit_card", True),
            iban=_bool(sub.get("iban"), "pii.validators.iban", True),
            email=_bool(sub.get("email"), "pii.validators.email", True),
            phone=_bool(sub.get("phone"), "pii.validators.phone", True),
        )

    def _pii(sub: dict | None) -> PiiConfig:
        sub = sub or {}
        # `nlp` is silently ignored if present in legacy configs -- see
        # the PiiConfig docstring for why NLP was dropped.
        return PiiConfig(
            enabled=_bool(sub.get("enabled"), "pii.enabled", True),
            validators=_validators(sub.get("validators")),
            token_efficiency=_bool(sub.get("token_efficiency"), "pii.token_efficiency", False),
            regions=tuple(_list_str(sub.get("regions"), [])),
        )

    def _log_levels(sub: dict | None) -> LogLevelsConfig:
        sub = sub or {}
        return LogLevelsConfig(
            error=_bool(sub.get("error"), "log_levels.error", True),
            warn=_bool(sub.get("warn"), "log_levels.warn", True),
            info=_bool(sub.get("info"), "log_levels.info", True),
            debug=_bool(sub.get("debug"), "log_levels.debug", True),
            trace=_bool(sub.get("trace"), "log_levels.trace", True),
        )

    def _mappings(key: str) -> tuple[dict[str, Any], ...]:
        value = d.get(key)
        if value is None:
            return ()
        if not isinstance(value, (list, tuple)) or not all(isinstance(item, dict) for item in value):
            raise TypeError(f"logger.scrub.{key} must be a list of mappings, not {type(value).__name__}")
        return tuple(value)

    def _allow_marker() -> Literal["ignore", "honour"]:
        marker = str(d.get("allow_marker", "ignore")).strip()
        if marker not in ("ignore", "honour"):
            raise ValueError(f"logger.scrub.allow_marker is 'ignore' or 'honour', not {marker!r}")
        return "honour" if marker == "honour" else "ignore"

    def _log_fp(key: str) -> tuple[str, ...] | Literal["all"]:
        value = d.get(key)
        if isinstance(value, str) and value.strip() == "all":
            return "all"
        return tuple(_list_str(value, []))

    own = str(d.get("type") or "").strip() or None
    settings = d.get(own) if own else None
    if not isinstance(settings, dict | None):
        raise TypeError(f"logger.scrub.{own} must be a mapping of settings, not {type(settings).__name__}")

    return ScrubConfig(
        enabled=_bool(d.get("enabled"), "enabled", True),
        observe_only=_bool(d.get("observe_only"), "observe_only", False),
        hash_redaction=_bool(d.get("hash_redaction"), "hash_redaction", False),
        metrics_enabled=_bool(d.get("metrics_enabled"), "metrics_enabled", True),
        metrics_type_cardinality_cap=number_or_default(
            "logger.scrub.metrics_type_cardinality_cap", d.get("metrics_type_cardinality_cap"), 64, int
        ),
        fields=_fields(d.get("fields")),
        secrets=_secrets(d.get("secrets")),
        pii=_pii(d.get("pii")),
        log_levels=_log_levels(d.get("log_levels")),
        allow=_mappings("allow"),
        allow_rules=_mappings("allow_rules"),
        allow_marker=_allow_marker(),
        observe_rules=tuple(_list_str(d.get("observe_rules"), [])),
        log_fp=_log_fp("log_fp"),
        skip_log_fp=_log_fp("skip_log_fp"),
        except_fields=tuple(_list_str(d.get("except_fields"), [])),
        type=own,
        settings=lower_keys(settings),
    )
