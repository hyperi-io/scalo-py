# Project:   scalo
# File:      _env_compat.py
# Purpose:   Configurable-prefix environment variables (bare by default)
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""Environment-variable layer for scalo control knobs and config keys.

scalo does NOT hard-code any brand into its environment variables. There is a
single env-var prefix that is **bare ("") by default**; a consuming
application supplies its own (e.g. ``MYAPP``) and then *everything* -- scalo's
own control knobs and the app's config-cascade keys alike -- is read as
``<PREFIX>_<KEY>``. With no prefix, names are bare (``DEBUG``,
``DATABASE_HOST``).

Prefix resolution (highest wins):

1. Explicit value via :func:`set_env_prefix` (e.g. from ``ServiceApp``).
2. Bare ``ENV_PREFIX`` environment variable.
3. ``""`` -- bare, unprefixed names.

There is no legacy/deprecated alias handling: consumers migrating onto scalo
set their prefix (or use bare names) directly.
"""

import logging
import os
from collections.abc import Mapping
from typing import Any

from scalo._bools import FALSE_WORDS, TRUE_WORDS
from scalo._ignored import warn_ignored

# Programmatic prefix override (None = resolve from env / bare).
_prefix_override: str | None = None

_log = logging.getLogger(__name__)
_warned_not_utf8: set[str] = set()


def is_utf8(name: str, value: str) -> bool:
    """Return whether env var ``name``'s ``value`` is UTF-8 text, warning once per name when it isn't.

    Python hands a non-UTF-8 byte over as a lone surrogate (surrogateescape).
    The warning names the variable and never logs its value.
    """
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        if name not in _warned_not_utf8:
            _warned_not_utf8.add(name)
            _log.warning("environment variable %s is not UTF-8, so it is ignored", name)
        return False
    return True


def env_var(name: str, default: str | None = None) -> str | None:
    """Return env var ``name``, or ``default`` when it is unset or not UTF-8, as scalo-rs reads one."""
    value = os.environ.get(name)
    if value is None or not is_utf8(name, value):
        return default
    return value


def set_env_prefix(prefix: str) -> None:
    """Set the env-var prefix the app uses (e.g. ``"MYAPP"``). ``""`` = bare."""
    global _prefix_override
    _prefix_override = prefix.rstrip("_")


def env_prefix() -> str:
    """Resolve the active env-var prefix (without trailing underscore).

    Returns ``""`` (bare) by default.
    """
    if _prefix_override is not None:
        return _prefix_override
    bare = env_var("ENV_PREFIX")
    if bare is not None:
        return bare.rstrip("_")
    return ""


def _standard_name(suffix: str) -> str:
    prefix = env_prefix()
    return f"{prefix}_{suffix}" if prefix else suffix


def lower_keys(section: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return ``section`` with its own keys in lower case, because one set by an env var arrives in upper case.

    A key already in lower case wins over another spelling of it.
    """
    given = section or {}
    # By key, because Dynaconf's ``items()`` gives an interpolated value unresolved.
    read = {str(key): given[key] for key in given}
    return {key.lower(): value for key, value in read.items()} | {k: v for k, v in read.items() if k == k.lower()}


def control_var(suffix: str, *, default: str | None = None) -> str | None:
    """Read a scalo control/config variable.

    Resolves ``<PREFIX>_<suffix>`` (bare ``<suffix>`` when no prefix is set),
    else ``default``. A value that is not UTF-8 reads as unset.
    """
    return env_var(_standard_name(suffix), default)


def control_flag(suffix: str, *, default: bool = False) -> bool:
    """Read a boolean control variable via :func:`control_var`.

    Truthy values are ``_bools.TRUE_WORDS`` in any case: ``1``, ``true``, ``yes`` and ``on``.
    Any other value is False, with a warning when it isn't one of ``_bools.FALSE_WORDS`` or blank.
    """
    raw = control_var(suffix)
    if raw is None:
        return default
    word = raw.strip().lower()
    if word and word not in TRUE_WORDS and word not in FALSE_WORDS:
        warn_ignored(_standard_name(suffix), raw, "a boolean", False)
    return word in TRUE_WORDS


def set_control_var(suffix: str, value: str) -> None:
    """Set the standard (prefix-aware) environment variable for ``suffix``."""
    os.environ[_standard_name(suffix)] = value


# ---------------------------------------------------------------------------
# Metric-name prefix -- the platform prefix on scalo's own built-in metrics.
# ---------------------------------------------------------------------------
#
# This mirrors the env-var prefix model exactly: configurable, single source of
# truth, and **bare ("") by default**. scalo's built-in metric groups emit
# unprefixed names out of the box (``records_received_total``); a consuming
# application opts into a platform prefix once -- ``set_metric_prefix("myapp")``
# -> ``myapp_records_received_total`` -- just as it sets its env prefix. Because
# the default is bare, default behaviour matches the historical unprefixed
# names; the prefix only appears when explicitly set.
#
# CROSS-LANGUAGE DECISION (settle with scalo-rs): whether the default stays
# bare or becomes "scalo" is a parity contract -- the group metric names must
# match between scalo-py and scalo-rs. Flip ``_DEFAULT_METRIC_PREFIX`` if the
# branded default is chosen; the mechanism is otherwise identical.

_DEFAULT_METRIC_PREFIX = ""
_metric_prefix_override: str | None = None


def set_metric_prefix(prefix: str) -> None:
    """Set the platform prefix for scalo's built-in metrics (e.g. ``"myapp"``).

    Bare ("") by default until set, mirroring the env prefix.
    """
    global _metric_prefix_override
    _metric_prefix_override = prefix.rstrip("_")


def metric_prefix() -> str:
    """Resolve the active metric-name prefix (without trailing underscore).

    Resolution (highest wins): explicit :func:`set_metric_prefix`, the
    ``METRIC_PREFIX`` control variable, then the default (bare ``""``).
    """
    if _metric_prefix_override is not None:
        return _metric_prefix_override
    configured = control_var("METRIC_PREFIX")
    if configured is not None:
        return configured.rstrip("_")
    return _DEFAULT_METRIC_PREFIX
