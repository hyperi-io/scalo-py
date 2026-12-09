# Project:   scalo
# File:      src/scalo/crypto/iana.py
# Purpose:   IANA's TLS registry names, read from the registry's own CSVs
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Code point to IANA name for cipher suites, groups and signature schemes.

The CSVs in ``scalo/crypto/data/`` are IANA's, unedited, vendored from scalo-rs:

- https://www.iana.org/assignments/tls-parameters/tls-parameters-4.csv
- https://www.iana.org/assignments/tls-parameters/tls-parameters-8.csv
- https://www.iana.org/assignments/tls-parameters/tls-signaturescheme.csv
"""

import csv
import enum
import functools
import importlib.resources
import io


class Registry(enum.Enum):
    """One of the three registries, by the file that holds it."""

    CIPHERS = "tls-parameters-4.csv"
    GROUPS = "tls-parameters-8.csv"
    SIGNATURES = "tls-signaturescheme.csv"


def data_text(file: str) -> str:
    """Return the text of ``file`` in ``scalo/crypto/data/``."""
    return importlib.resources.files("scalo.crypto").joinpath("data", file).read_text(encoding="utf-8")


@functools.cache
def table(registry: Registry) -> dict[int, str]:
    """Return every single-code-point row of ``registry`` whose description is a name, in code order.

    A range, an unassigned or a reserved value has no entry, and the first row for a code point wins.
    """
    names: dict[int, str] = {}
    rows = csv.reader(io.StringIO(data_text(registry.value)))
    next(rows, None)
    for row in rows:
        if len(row) < 2:
            continue
        value, description = row[0], row[1]
        code = _code(registry, value)
        is_name = (
            description.replace("_", "").isalnum()
            and description.isascii()
            and description not in ("Unassigned", "Reserved")
        )
        if code is not None and is_name:
            names.setdefault(code, description)
    return dict(sorted(names.items()))


@functools.cache
def recommended(registry: Registry) -> tuple[str, ...]:
    """Return the descriptions of the rows ``registry`` marks ``Y`` in its Recommended column, in registry order."""
    rows = csv.reader(io.StringIO(data_text(registry.value)))
    header = next(rows, [])
    if "Recommended" not in header:
        return ()
    column = header.index("Recommended")
    return tuple(row[1] for row in rows if len(row) > column and row[column].strip() == "Y")


def _code(registry: Registry, value: str) -> int | None:
    """Return the code point a registry row's value names, None for a range."""
    match registry:
        case Registry.CIPHERS:
            high, _, low = value.partition(",")
            first, second = parse_code(high), parse_code(low)
            if first is None or second is None or first > 0xFF or second > 0xFF:
                return None
            return first << 8 | second
        case Registry.GROUPS:
            return int(value) if value.isdecimal() and int(value) <= 0xFFFF else None
        case Registry.SIGNATURES:
            return parse_code(value)


def name(registry: Registry, code: int) -> str | None:
    """Return the IANA name of ``code`` in ``registry``, None where it has none."""
    return table(registry).get(code)


def fold(text: str) -> str:
    """Return ``text`` as names compare: case ignored, and ``-`` matching ``_``."""
    return text.lower().replace("-", "_")


def same_name(a: str, b: str) -> bool:
    """Return whether two names match, case ignored and ``-`` matching ``_``."""
    return fold(a) == fold(b)


def parse_code(text: str) -> int | None:
    """Return the code point ``text`` writes as ``0x1301``, any case, or None."""
    if not text.lower().startswith("0x"):
        return None
    digits = text[2:]
    if not digits or len(digits) > 4 or any(c not in "0123456789abcdefABCDEF" for c in digits):
        return None
    return int(digits, 16)


def format_code(code: int) -> str:
    """Return ``code`` written as ``0x1301``."""
    return f"0x{code:04X}"


__all__ = ["Registry", "data_text", "format_code", "name", "parse_code", "recommended", "same_name", "table"]
