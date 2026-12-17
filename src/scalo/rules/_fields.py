# Project:   scalo
# File:      rules/_fields.py
# Purpose:   How a rule set reads the fields of a record
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""A record is a parsed JSON object. A dotted path reaches into objects, not arrays.

``grippo.PathSet.read_mapping`` reads a field's text, or one of three markers for a
field with none: missing, null, or an object or array.
"""

from grippo import COMPOSITE, MISSING, NULL, Found, NumberText, normalised_number

__all__ = [
    "COMPOSITE",
    "MISSING",
    "NULL",
    "Found",
    "NumberText",
    "normalised_number",
    "parse_path",
    "present_text",
]


def parse_path(text: str) -> tuple[str, ...] | None:
    """Split a dotted path, or return ``None`` when it is empty or has an empty segment."""
    segments = tuple(text.split("."))
    if not text or "" in segments:
        return None
    return segments


def present_text(found: Found) -> str | None:
    """The text, when it is non-empty: what ``exists`` accepts and an action copies."""
    if isinstance(found, str) and found:
        return found
    return None
