#  Project:   scalo
#  File:      src/scalo/config/env_value.py
#  Purpose:   Type an env var's text as scalo-rs does
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Type an env var's text by scalo-rs's rule, figment's ``Value::from_str``.

``true`` and ``false`` are booleans, whole numbers are ints, a number with a dot
is a float, ``[a, b]`` is a list, ``{a=b}`` a table and ``"x"`` a string with JSON
escapes. Anything else, or text that only starts like one of those, stays the
text as written, and so does text that opens more than 128 arrays or tables at
once. ``tests/fixtures/env_typing_parity.json`` is the shared table.
"""

import re
from typing import Any

__all__ = ["env_value"]

# Rust's is_ascii_whitespace, which leaves out the vertical tab.
_ASCII_SPACE = " \t\n\f\r"
# Rust's char::is_whitespace, the Unicode White_Space set.
_SPACE = "\t\n\v\f\r \x85\xa0\u1680" + "".join(map(chr, range(0x2000, 0x200B))) + "\u2028\u2029\u202f\u205f\u3000"
_SEPARATORS = ",{}[]"
_INT = re.compile(r"[+-]?[0-9]+")
_FLOAT = re.compile(r"[+-]?(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_KEY = re.compile(r"[A-Za-z0-9_-]+")
_ESCAPES = {'"': '"', "\\": "\\", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_U64_MAX = 2**64 - 1
_I64_MIN = -(2**63)
# serde_json's nesting limit, which scalo-rs applies to env values.
_MAX_NESTING = 128


class _NoParse(Exception):
    """The text is not a figment value, so it stays text."""


def env_value(text: str) -> Any:
    """Return ``text`` typed as scalo-rs types an env var's value."""
    if _nests_deeper_than(text, _MAX_NESTING):
        return text
    try:
        value, end = _value(text, 0)
    except _NoParse, RecursionError:
        return text
    return value if end == len(text) else text


def _nests_deeper_than(text: str, limit: int) -> bool:
    # Brackets inside quotes count too, as scalo-rs counts them.
    depth = 0
    for char in text:
        if char in "[{":
            depth += 1
            if depth > limit:
                return True
        elif char in "]}":
            depth = max(depth - 1, 0)
    return False


def _skip(text: str, pos: int) -> int:
    while pos < len(text) and text[pos] in _ASCII_SPACE:
        pos += 1
    return pos


def _value(text: str, pos: int) -> tuple[Any, int]:
    pos = _skip(text, pos)
    if text.startswith("true", pos):
        value, pos = True, pos + 4
    elif text.startswith("false", pos):
        value, pos = False, pos + 5
    elif text.startswith("{", pos):
        value, pos = _table(text, pos)
    elif text.startswith("[", pos):
        value, pos = _list(text, pos)
    elif text.startswith('"', pos):
        value, pos = _string(text, pos)
    elif text.startswith("'", pos):
        if pos + 2 >= len(text) or text[pos + 2] != "'":
            raise _NoParse
        value, pos = text[pos + 1], pos + 3
    else:
        end = pos
        while end < len(text) and text[end] not in _SEPARATORS:
            end += 1
        value, pos = _scalar(text[pos:end].strip(_SPACE)), end
    return value, _skip(text, pos)


def _scalar(word: str) -> Any:
    if "." in word and _FLOAT.fullmatch(word):
        return float(word)
    # Past 20 significant digits the word is out of i64 and u64 range, and int() refuses
    # 4,300 digits counting leading zeros, so only the significant ones go to int().
    digits = word.lstrip("+-").lstrip("0") or "0"
    if len(digits) <= 20 and _INT.fullmatch(word):
        number = -int(digits) if word.startswith("-") else int(digits)
        if (word.startswith("-") and number >= _I64_MIN) or (not word.startswith("-") and number <= _U64_MAX):
            return number
    return word


def _string(text: str, pos: int) -> tuple[str, int]:
    end = pos + 1
    while end < len(text) and text[end] != '"':
        end += 2 if text[end] == "\\" else 1
    if end >= len(text):
        raise _NoParse
    return _unescape(text[pos + 1 : end]), end + 1


def _unescape(inner: str) -> str:
    out: list[str] = []
    chars = iter(inner)
    for char in chars:
        if char == "\\":
            code = next(chars, None)
            if code in _ESCAPES:
                out.append(_ESCAPES[code])
            elif code in ("u", "U"):
                digits = "".join(next(chars, "") for _ in range(4 if code == "u" else 8))
                if len(digits) != (4 if code == "u" else 8) or not all(d in "0123456789abcdefABCDEF" for d in digits):
                    raise _NoParse
                point = int(digits, 16)
                if point > 0x10FFFF or 0xD800 <= point <= 0xDFFF:
                    raise _NoParse
                out.append(chr(point))
            else:
                raise _NoParse
        elif char == "\t" or (char >= " " and char != "\x7f"):
            out.append(char)
        else:
            raise _NoParse
    return "".join(out)


def _list(text: str, pos: int) -> tuple[list[Any], int]:
    items: list[Any] = []
    pos += 1
    while True:
        if text.startswith("]", pos):
            return items, pos + 1
        item, pos = _value(text, pos)
        items.append(item)
        if text.startswith(",", pos):
            pos += 1
        elif text.startswith("]", pos):
            return items, pos + 1
        else:
            raise _NoParse


def _table(text: str, pos: int) -> tuple[dict[str, Any], int]:
    table: dict[str, Any] = {}
    pos += 1
    while True:
        if text.startswith("}", pos):
            return table, pos + 1
        key, pos = _key(text, pos)
        value, pos = _value(text, pos)
        table[key] = value
        if text.startswith(",", pos):
            pos += 1
        elif text.startswith("}", pos):
            return table, pos + 1
        else:
            raise _NoParse


def _key(text: str, pos: int) -> tuple[str, int]:
    pos = _skip(text, pos)
    if text.startswith('"', pos):
        key, pos = _string(text, pos)
    else:
        match = _KEY.match(text, pos)
        if match is None:
            raise _NoParse
        key, pos = match.group(), match.end()
    pos = _skip(text, pos)
    if not text.startswith("=", pos):
        raise _NoParse
    return key, pos + 1
