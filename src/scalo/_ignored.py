#  Project:   scalo
#  File:      src/scalo/_ignored.py
#  Purpose:   Warn about a setting whose value can't be read, and note its name
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""A setting whose value can't be read warns and falls back under ``run``, and fails ``config-check``."""

import logging
from typing import Any

__all__ = ["forget_ignored", "ignored_settings", "note_ignored", "number_or_default", "warn_ignored"]

_log = logging.getLogger(__name__)
_ignored: dict[str, None] = {}
_warned: set[tuple[str, str]] = set()


def note_ignored(setting: str) -> None:
    """Note ``setting`` for :func:`ignored_settings`, for a caller that logs its own warning."""
    _ignored[setting] = None


def warn_ignored(setting: str, value: object, wanted: str, used: object) -> None:
    """Note ``setting``, and warn once per value that it isn't ``wanted``, so ``used`` applies.

    The warning shows ``value``, so never pass one that may be a secret.
    """
    note_ignored(setting)
    seen = (setting, repr(value))
    if seen in _warned:
        return
    _warned.add(seen)
    _log.warning("%s: %r is not %s, using %s", setting, value, wanted, used)


def ignored_settings() -> list[str]:
    """Return the name of every setting noted since :func:`forget_ignored`, in the order they were read."""
    return list(_ignored)


def forget_ignored() -> None:
    """Drop the noted names. A value already warned about stays quiet."""
    _ignored.clear()


def number_or_default[N: (int, float)](setting: str, value: Any, default: N, kind: type[N]) -> N:
    """Return ``value`` as a ``kind``, or ``default`` when it is None or, with a warning, not a number."""
    if value is None:
        return default
    try:
        return kind(value)
    except TypeError, ValueError, OverflowError:
        warn_ignored(setting, value, "a whole number" if kind is int else "a number", default)
        return default
