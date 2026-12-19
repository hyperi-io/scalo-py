# Project:   scalo
# File:      api/merge_patch.py
# Purpose:   Apply an RFC 7396 JSON merge patch
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""Apply an RFC 7396 JSON merge patch, the body ``application/merge-patch+json`` carries."""

from typing import Any

__all__ = ["merge_patch"]


def merge_patch(target: Any, patch: Any) -> Any:
    """Return ``target`` with ``patch`` applied, leaving both unchanged.

    An object merges key by key, a ``null`` member deletes its key, and anything else,
    arrays included, replaces the value whole.
    """
    if not isinstance(patch, dict):
        return patch
    result = dict(target) if isinstance(target, dict) else {}
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = merge_patch(result.get(key), value)
    return result
