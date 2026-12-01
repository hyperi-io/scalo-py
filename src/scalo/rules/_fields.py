# Project:   scalo
# File:      rules/_fields.py
# Purpose:   How a rule set reads the fields of a record
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""A record is a parsed JSON object. A dotted path reaches into objects, not arrays.

A read gives the field's text, or one of three markers for a field with none: missing,
null, or an object or array.
"""

import math
import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Final

__all__ = [
    "COMPOSITE",
    "MISSING",
    "NULL",
    "Found",
    "NumberText",
    "normalised_number",
    "parse_path",
    "present_text",
    "read_path",
]

_JSON_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?")
_I64_MIN = -(2**63)
_U64_MAX = 2**64 - 1


class NumberText(str):
    """A JSON number's text as scalo-rs prints it, so ``equals`` can compare it as a number."""

    __slots__ = ()


def _float_text(value: float) -> str:
    """Return ``value`` as serde_json prints an f64: shortest digits, fixed from 1e-5 to below 1e16."""
    if value == 0:
        return "-0.0" if math.copysign(1.0, value) < 0 else "0.0"
    sign = "-" if value < 0 else ""
    _, digit_tuple, exponent = Decimal(repr(abs(value))).normalize().as_tuple()
    digits = "".join(map(str, digit_tuple))
    dec_exp = len(digits) - 1 + int(exponent)
    if -5 <= dec_exp <= 15:
        if len(digits) - 1 <= dec_exp:
            return f"{sign}{digits}{'0' * (dec_exp - len(digits) + 1)}.0"
        if dec_exp >= 0:
            return f"{sign}{digits[: dec_exp + 1]}.{digits[dec_exp + 1 :]}"
        return f"{sign}0.{'0' * (-dec_exp - 1)}{digits}"
    mantissa = digits[0] + (f".{digits[1:]}" if len(digits) > 1 else "")
    return f"{sign}{mantissa}e{'+' if dec_exp >= 0 else '-'}{abs(dec_exp)}"


def _number_text(value: int | float) -> NumberText:
    """Return a parsed JSON number's text: an integer in i64 or u64 range as written, the rest as an f64."""
    if isinstance(value, int) and _I64_MIN <= value <= _U64_MAX:
        return NumberText(str(value))
    # serde_json rejects these, so scalo-rs never reads one: keep Python's own text.
    try:
        as_float = float(value)
    except OverflowError:
        return NumberText(str(value))
    if not math.isfinite(as_float):
        return NumberText(repr(as_float))
    return NumberText(_float_text(as_float))


def normalised_number(text: str) -> str:
    """Return JSON number text as scalo-rs prints it, so ``1.50`` reads ``1.5`` and ``1e2`` ``100.0``.

    Text that is no JSON number, or overflows an f64, comes back unchanged.
    """
    match = _JSON_NUMBER.fullmatch(text)
    if match is None:
        return text
    if match.group(1) is None and match.group(2) is None and text != "-0":
        return _number_text(int(text))
    value = float(text)
    if math.isinf(value):
        return text
    return NumberText(_float_text(value))


class _Marker:
    """A field that holds no text."""

    __slots__ = ("_name",)

    def __init__(self, name: str) -> None:
        self._name = name

    def __repr__(self) -> str:
        return self._name


MISSING: Final = _Marker("MISSING")
NULL: Final = _Marker("NULL")
COMPOSITE: Final = _Marker("COMPOSITE")

type Found = str | _Marker
"""What a record holds at a path: its text, or a marker."""


def parse_path(text: str) -> tuple[str, ...] | None:
    """Split a dotted path, or return ``None`` when it is empty or has an empty segment."""
    segments = tuple(text.split("."))
    if not text or "" in segments:
        return None
    return segments


def _text(value: object) -> Found:
    """The text a JSON value reads as: a string as written, a number or boolean as JSON text."""
    if value is None:
        return NULL
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return _number_text(value)
    return COMPOSITE


def read_path(record: object, segments: tuple[str, ...]) -> Found:
    """Return what ``record`` holds at the path ``segments``."""
    node = record
    for segment in segments:
        if not isinstance(node, Mapping):
            return MISSING
        node = node.get(segment, MISSING)
        if node is MISSING:
            return MISSING
    if isinstance(node, Mapping) or (isinstance(node, Sequence) and not isinstance(node, str)):
        return COMPOSITE
    return _text(node)


def present_text(found: Found) -> str | None:
    """The text, when it is non-empty: what ``exists`` accepts and an action copies."""
    if isinstance(found, str) and found:
        return found
    return None
