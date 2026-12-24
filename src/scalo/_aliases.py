#  Project:   scalo
#  File:      src/scalo/_aliases.py
#  Purpose:   Read a renamed config section or key under its old name for one release
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Old config names still read for one release, each with one warning a process.

The names follow scalo-rs's. docs/migrations.md lists every rename.
"""

import logging
import threading
from collections.abc import Mapping
from typing import Any

__all__ = ["renamed_key", "renamed_section"]

_log = logging.getLogger(__name__)
_warned: set[str] = set()
_lock = threading.Lock()


def _warn_once(old: str, new: str) -> None:
    with _lock:
        if old in _warned:
            return
        _warned.add(old)
    _log.warning("config `%s` is renamed `%s`; the old name stops being read in the next release", old, new)


def renamed_section(new: Mapping[str, Any] | None, old: Mapping[str, Any] | None, new_name: str, old_name: str) -> Any:
    """Return section ``new`` with ``old``'s keys beneath it, warning once when ``old`` sets anything.

    ``new`` comes back unchanged, case-insensitive lookups included, when ``old`` is empty.
    """
    if not old:
        return new if new is not None else {}
    _warn_once(old_name, new_name)
    return _deep_merge(old, new or {})


def _deep_merge(under: Mapping[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``under`` with ``over`` on top, key by key at every depth, keys lower-cased."""
    merged: dict[str, Any] = {str(key).lower(): value for key, value in under.items()}
    for key, value in over.items():
        name = str(key).lower()
        if isinstance(value, Mapping) and isinstance(merged.get(name), Mapping):
            merged[name] = _deep_merge(merged[name], value)
        else:
            merged[name] = value
    return merged


def renamed_key(section: Mapping[str, Any], new: str, old: str, where: str) -> Any:
    """Return ``section[new]``, else ``section[old]`` with one warning, else None."""
    value = section.get(new)
    if value is not None:
        return value
    value = section.get(old)
    if value is not None:
        _warn_once(f"{where}.{old}", f"{where}.{new}")
    return value
