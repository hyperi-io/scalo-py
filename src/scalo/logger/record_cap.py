#  Project:   scalo
#  File:      src/scalo/logger/record_cap.py
#  Purpose:   Cap the text one log record sends to the scrubber
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Cap the text of one log record before it is scrubbed.

This bounds the scrub's work per log line. Sizes are what a JSON line holds, escapes and
punctuation included.

Over the cap, the longest string is cut first, down to ``_FLOOR`` bytes, then
the next longest. If that isn't enough, whole fields read ``<elided>``, the
largest first, and then they are left out from the last.

A mask can depend on text past the cut, such as the end of a list or the name
after a value. So a cut string is scrubbed with and without the ``_WINDOW``
characters that follow it, and keeps the start both agree on. Fields can depend on
each other too: the ``value`` goes with a ``name`` that was cut, and a number
with a ``type``.
"""

import itertools
import math
import re
import string
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from scalo.logger.buffer import cut_written, escape_surrogates, json_text, utf8_length, written_length

ELIDED = "<elided>"

# The scrubber reads a multi-line list this far, its longest wait for the text that ends a mask.
_WINDOW = 4096
# The first and last line of a private key.
_KEY_LINE = re.compile(r"(?=(-{4,5} ?(BEGIN|END)[ A-Z0-9_-]{0,100}PRIVATE KEY))")
# The strings of one record that get a window. Any other string to cut is elided.
_WINDOWS = 16
# No string is cut below this many bytes.
_FLOOR = 128
# Keys and strings the scrubber reads inside all of a record's containers, on the caller's thread. It elides the rest.
MAX_FIELD_STRINGS = 64
# The scrubber writes a container nested deeper than this as a placeholder.
MAX_FIELD_DEPTH = 32

# The most bytes a character takes in a JSON line, a lone surrogate's.
_WIDEST = 7
# The quotes and colon of a key, the quotes and comma of a string, or a container's brackets and comma.
_PUNCTUATION = 3
# The fewest bytes a field takes, `"":"",`.
_SMALLEST_FIELD = 6
# `"name":""`, a pair of brackets and a comma.
_SPAN_PUNCTUATION = 13

# The keys the scrubber pairs, `name` with `value` and CEF's `cs1Label` with `cs1`, and every key ending like them.
# One of the first group saying it is a card masks a card number anywhere beside it.
_TYPE_ENDS = ("type", "kind", "scheme", "category", "method", "brand", "object", "class")
_NAME_ENDS = ("name", "key", "field", "header", "label", *_TYPE_ENDS)
_VALUE_ENDS = ("val", "value", "values")
# Fewer digits than any card number has, or a part of one worth hiding, in a number or in JSON.
_CARD_DIGITS = 6
# In other text a run is at least as long as ``<elided>``, so no text grows.
_RUN = len(ELIDED) - 1
# A whole card number in any spacing the scrubber reads, or part of one.
_DIGIT_RUN = re.compile(rf"\d(?:[\s._\-\u2010-\u2015]{{0,3}}\d){{12,}}|\d(?:[\s\-\u2010-\u2015]?\d){{{_RUN},}}")
# What no digit run starts in or crosses: an IPv4 address, and a token `hash_redaction` wrote.
_OCTET = r"(?:25[0-5]|2[0-4]\d|1?\d?\d)"
_NOT_A_CARD = re.compile(
    rf"((?<!\d)(?<!\d\.)(?:{_OCTET}\.){{3}}{_OCTET}(?!\.?\d)|\[(?:[A-Z]+_)+(?![0-9]{{32}})[0-9a-f]{{32}}\])"
)

_NOT_TEXT = (dict, list, tuple, int, float, type(None))

type _Scrub = Callable[[str], str]


class _TooManyStringsError(Exception):
    """The containers up to this one hold more keys and strings than the scrubber reads."""


class _TooLongError(Exception):
    """A field's keys, numbers and containers pass the record's cap by themselves."""


@dataclass(frozen=True, slots=True)
class CappedRecord:
    """The parts of a record that fit the cap, still to be scrubbed.

    Attributes:
        message: The message, or ``<elided>``.
        exception: The formatted traceback, empty without one.
        fields: The fields that fit, in the order logged.
        spans: Each open span's name and the fields of it that fit.
        truncated: True when anything was cut or left out.
        containers_elided: How many lists and dicts read as a placeholder for passing ``MAX_FIELD_STRINGS``.
    """

    message: str
    exception: str
    fields: Mapping[Any, Any]
    spans: Sequence[tuple[str, Mapping[Any, Any]]]
    truncated: bool
    containers_elided: int = 0


class Cutter:
    """Cuts the strings of one record, up to ``_WINDOWS`` of them."""

    __slots__ = ("_left", "_probe", "scrub")

    def __init__(self, scrub: _Scrub, probe: _Scrub | None = None) -> None:
        self.scrub = scrub
        self._probe = probe or scrub
        self._left = _WINDOWS

    def cut(self, text: str, room: int) -> str:
        """Return the start of ``text``, scrubbed, up to anything whose mask needs the text cut off.

        Args:
            text: The string to cut.
            room: The bytes of it to keep, as a JSON line writes them.

        Returns:
            The text up to a white space, or ``<elided>`` when there is none or the record has no
            window left. ``text`` itself, not scrubbed, when it fits.
        """
        if written_size(text, room) <= room:
            return text
        if self._left == 0:
            return ELIDED
        self._left -= 1
        text = escape_surrogates(text[: room + _WINDOW])
        start = _before_open_key(cut_written(text, room))
        # A mask can be longer than what it hides.
        kept = cut_written(_agreed(self.scrub(start), self._probe(text[: len(start) + _WINDOW])), room)
        end = max(kept.rfind(space) for space in " \t\n\r")
        return kept[: max(end, 0)].rstrip() or ELIDED


def _before_open_key(text: str) -> str:
    """Return ``text`` up to a private key with no END line, which the scrubber masks however far on that line is."""
    lines = list(_KEY_LINE.finditer(text))
    last_end = max((line.start() for line in lines if line[2] == "END"), default=0)
    opened = (line.start() for line in lines if line[2] == "BEGIN" and line.end(1) > last_end)
    return text[: next(opened, None)]


def _agreed(one: str, other: str) -> str:
    """Return the start that both strings share."""
    low, high = 0, min(len(one), len(other))
    while low < high:
        middle = (low + high + 1) // 2
        if one[:middle] == other[:middle]:
            low = middle
        else:
            high = middle - 1
    return one[:low]


class _Strings:
    """Counts the keys and strings in a record's containers as the scrubber does, and stops where it stops."""

    __slots__ = ("left",)

    def __init__(self, left: int = MAX_FIELD_STRINGS) -> None:
        self.left = left

    def check(self) -> None:
        """Raise when none is left, which the scrubber checks before every item."""
        if self.left == 0:
            raise _TooManyStringsError

    def take(self) -> None:
        self.check()
        self.left -= 1


class _Field:
    """One field as plain data, with the size of each string in it and of everything else.

    ``copies`` is how often a JSON line writes it, twice for the innermost span's.
    """

    __slots__ = ("copies", "cut", "fixed", "key", "limit", "over_strings", "rooms", "sizes", "span", "strings", "value")

    def __init__(self, span: int | None, key: Any, value: Any, limit: int, strings: _Strings, copies: int = 1) -> None:
        self.span = span
        self.copies = copies
        self.key = key
        self.limit = limit
        self.strings = strings
        self.cut = False
        self.over_strings = False
        self.sizes: list[int] = []
        # The bytes each string to cut may keep, by its position in `sizes`.
        self.rooms: dict[int, int] = {}
        self.fixed = _key_size(key)
        left = strings.left
        try:
            self.value = self._plain(value, ())
        except _TooManyStringsError:
            # The scrubber elides every later container too.
            strings.left = 0
            self.over_strings = True
            self._replace(_elided_container(value))
        except _TooLongError:
            strings.left = left
            self._replace(ELIDED)
            self.cut = True

    @property
    def size(self) -> int:
        return self.copies * (self.fixed + sum(self.rooms.get(at, size) for at, size in enumerate(self.sizes)))

    def elide(self) -> int:
        """Replace the value with ``<elided>`` if that is shorter, and return the bytes saved."""
        saved = self.size - self.copies * (_key_size(self.key) + len(ELIDED) + _PUNCTUATION)
        if saved <= 0:
            return 0
        self._replace(ELIDED)
        return saved

    def capped(self, cutter: Cutter) -> Any:
        """Return the value with each string in ``rooms`` cut."""
        return _cut_strings(self.value, itertools.count(), self.rooms, cutter) if self.rooms else self.value

    def _replace(self, value: Any) -> None:
        self.value = value
        self.sizes = []
        self.rooms = {}
        self.fixed = _key_size(self.key) + utf8_length(json_text(value)) + 1

    def _plain(self, value: Any, inside: tuple[int, ...]) -> Any:
        """Return a copy of ``value``, with any object the scrubber would write as text written as text."""
        if isinstance(value, (dict, list, tuple)):
            return self._plain_container(value, inside)
        if value is None or isinstance(value, (bool, int, float)):
            self._add_fixed(_number_size(value))
            return value
        if inside:
            self.strings.take()
        return self._add_string(_as_text(value))

    def _plain_container(self, value: Any, inside: tuple[int, ...]) -> Any:
        if id(value) in inside:
            return self._add_string("<cycle>")
        if len(inside) > MAX_FIELD_DEPTH:
            return self._add_string("<depth limit>")
        self._add_fixed(_PUNCTUATION)
        inside = (*inside, id(value))
        if isinstance(value, dict):
            copy = {}
            for key, item in _entries(value, self.limit):
                self.strings.take()
                self._add_fixed(_key_size(key))
                copy[key] = self._plain(item, inside)
            return copy
        items = []
        for item in value:
            self.strings.check()
            items.append(self._plain(item, inside))
        return items if isinstance(value, list) else tuple(items)

    def _add_string(self, text: str) -> str:
        self._add_fixed(_PUNCTUATION)
        self.sizes.append(written_size(text, self.limit))
        return text

    def _add_fixed(self, size: int) -> None:
        self.fixed += size
        if self.fixed > self.limit:
            raise _TooLongError


def cap_record(
    limit: int,
    scrub: _Scrub,
    *,
    probe: _Scrub | None = None,
    message: str,
    exception: Sequence[str] = (),
    fields: Mapping[Any, Any],
    spans: Sequence[tuple[str, Mapping[Any, Any]]] = (),
    reserved: int = 0,
    indent: int = 0,
) -> CappedRecord:
    """Return the record with at most ``limit`` bytes of text to scrub.

    The message and the last part of ``exception`` are cut, never left out.

    Args:
        limit: The cap in bytes, over the message, traceback, fields and spans together.
        scrub: Masks the part of a string that a cut keeps.
        probe: Masks one string as ``scrub`` does without counting its matches, for text past a cut.
        message: The message.
        exception: The traceback as ``traceback.format_exception`` returns it, one string a part.
        fields: The record's fields.
        spans: The name and fields of each open span, the innermost last.
        reserved: The bytes of the line that hold none of the arguments above.
        indent: The bytes a text line puts before each line of the traceback.

    Returns:
        The parts to scrub and log.
    """
    cutter = Cutter(scrub, probe)
    innermost = len(spans) - 1
    # Together the names take a quarter of the line at most, the innermost written twice.
    room = max(limit // (4 * (len(spans) + 1)), _FLOOR)
    names = [cutter.cut(name, room) for name, _fields in spans]
    renamed = any(kept != name for kept, (name, _fields) in zip(names, spans, strict=True))
    spans = [(kept, span_fields) for kept, (_name, span_fields) in zip(names, spans, strict=True)]
    for index, name in enumerate(names):
        reserved += (1 + (index == innermost)) * (written_length(name) + _SPAN_PUNCTUATION)
    # A cap too small for the line's own keys still leaves half of it to the text.
    limit -= min(reserved, limit // 2)
    if _fits(limit, message, exception, fields, spans):
        return CappedRecord(message, "".join(exception), fields, spans, truncated=renamed)
    # More fields than this pass the cap whatever they hold, so the rest would be left out anyway.
    most = limit // _SMALLEST_FIELD
    strings = _Strings()
    entries = [_Field(None, key, value, limit, strings) for key, value in _entries(fields, most)]
    for index, (_name, span_fields) in enumerate(spans):
        copies = 1 + (index == innermost)
        strings = _Strings()
        entries.extend(_Field(index, key, value, limit, strings, copies) for key, value in _entries(span_fields, most))
    # The message and the traceback come first, then each field's strings in order.
    sizes = [written_size(message, limit), sum(_part_size(part, limit, indent) for part in exception)]
    copies_of = [1, 1]
    for entry in entries:
        sizes.extend(entry.sizes)
        copies_of.extend([entry.copies] * len(entry.sizes))
    over = sum(sizes[:2]) + sum(entry.size for entry in entries) - limit
    truncated = renamed or over > 0 or any(entry.cut for entry in entries)
    rooms: dict[int, int] = {}
    if over > 0:
        rooms, over = _rooms(sizes, copies_of, over)
        start = 2
        for entry in entries:
            count = len(entry.sizes)
            entry.rooms = {at: rooms[start + at] for at in range(count) if start + at in rooms}
            start += count
        # Before any cut, so no text that is then left out gets scrubbed.
        _drop(entries, over)
    # Cut first, so a record of many long fields leaves them a window.
    if 0 in rooms:
        message = ELIDED if _looks_json(message) else cutter.cut(message, rooms[0])
    traceback = _cut_traceback(exception, rooms[1], indent, cutter) if 1 in rooms else "".join(exception)
    kept_fields: dict[Any, Any] = {}
    kept_spans: tuple[tuple[str, dict[Any, Any]], ...] = tuple((name, {}) for name, _fields in spans)
    for entry in entries:
        kept = kept_fields if entry.span is None else kept_spans[entry.span][1]
        kept[entry.key] = entry.capped(cutter)
    if truncated:
        kept_fields = _without_unnamed_values(fields, kept_fields, scrub)
        if _has_card_digits(message) and _lost_names(fields, kept_fields, _TYPE_ENDS):
            message = _without_digits(message, scrub)
        kept_spans = tuple(
            (name, _without_unnamed_values(span_fields, kept, scrub))
            for (name, span_fields), (_name, kept) in zip(spans, kept_spans, strict=True)
        )
        used = written_size(message, limit) + _part_size(traceback, limit, indent)
        _shorten(
            [(kept_fields, 1), *((kept, 1 + (at == innermost)) for at, (_name, kept) in enumerate(kept_spans))],
            limit - used,
            limit,
        )
    return CappedRecord(
        message=message,
        exception=traceback,
        fields=kept_fields,
        spans=kept_spans,
        truncated=truncated,
        containers_elided=sum(entry.over_strings for entry in entries),
    )


def written_size(text: str, limit: int) -> int:
    """Return the bytes ``text`` takes inside its quotes in a JSON line, or its length when that is over ``limit``."""
    return len(text) if len(text) > limit else written_length(text)


def _fits(
    limit: int,
    message: str,
    exception: Sequence[str],
    fields: Mapping[Any, Any],
    spans: Sequence[tuple[str, Mapping[Any, Any]]],
) -> bool:
    """Return True when the record is under the cap, False when it is over or only a full read can tell."""
    left = limit - len(message) * _WIDEST - sum(map(len, exception)) * _WIDEST
    # A JSON line writes the innermost span's fields twice.
    for values in (fields, *(span_fields for _name, span_fields in (*spans, *spans[-1:]))):
        left = _left_after(values, left, 0)
    return left >= 0


def _left_after(value: Any, left: int, depth: int) -> int:
    """Return ``left`` less the most bytes ``value`` can take, or a negative number for one this can't size."""
    if isinstance(value, str):
        return left - len(value) * _WIDEST - _PUNCTUATION
    if value is None or isinstance(value, (bool, int, float)):
        return left - _number_size(value)
    if depth > MAX_FIELD_DEPTH or not isinstance(value, (dict, list, tuple)):
        return -1
    left -= _PUNCTUATION
    if isinstance(value, dict):
        for key, item in _entries(value, left):
            left -= len(key) * _WIDEST + _PUNCTUATION if isinstance(key, str) else _key_size(key)
            if left < 0:
                return left
            left = _left_after(item, left, depth + 1)
        return left
    for item in value:
        if left < 0:
            return left
        left = _left_after(item, left, depth + 1)
    return left


def _entries(value: Mapping[Any, Any], room: int) -> list[tuple[Any, Any]]:
    """Return the entries of ``value`` that ``room`` bytes can hold, and one more."""
    count = max(room, 0) + 1
    try:
        return list(itertools.islice(value.items(), count))
    except RuntimeError:
        # Another thread added a key. This reads them all in one step, so it can't happen again.
        return list(value.items())[:count]


def _as_text(value: Any) -> str:
    """Return ``value`` as the scrubber writes it when it is neither a container nor a JSON value."""
    if isinstance(value, str):
        return value
    try:
        return str(value)
    except Exception:
        return f"<unprintable {type(value).__name__}>"


def _key_size(key: Any) -> int:
    if key is None or isinstance(key, (bool, int, float)):
        return _PUNCTUATION + _number_size(key)
    return _PUNCTUATION + written_length(_as_text(key))


def _number_size(value: Any) -> int:
    """Return the bytes a number, bool or None takes with its comma, or the most a long integer can."""
    if value is None or isinstance(value, bool):
        return 6 if value is False else 5
    if isinstance(value, float):
        if math.isnan(value):
            return len('"NaN",')
        return len('"-Infinity",') if math.isinf(value) else len(float.__repr__(value)) + 1
    if value.bit_length() > 64:
        # Written as a string. A decimal digit holds more than three bits.
        return value.bit_length() // 3 + 6
    return len(int.__repr__(value)) + 1


def _elided_container(value: Any) -> Any:
    """Return what the scrubber writes for a container it has no budget for."""
    if isinstance(value, dict):
        return {ELIDED: f"{len(value)} more entries"}
    return [f"<elided: {len(value)} more items>"]


def _rooms(sizes: Sequence[int], copies_of: Sequence[int], over: int) -> tuple[dict[int, int], int]:
    """Return the bytes each string to cut may keep, by position, and how far over the record still is."""
    rooms = {}
    for at in sorted(range(len(sizes)), key=lambda at: -sizes[at]):
        if over <= 0 or sizes[at] <= _FLOOR:
            break
        rooms[at] = max(sizes[at] - math.ceil(over / copies_of[at]), _FLOOR)
        over -= copies_of[at] * (sizes[at] - rooms[at])
    return rooms, over


def _drop(entries: list[_Field], over: int) -> None:
    """Elide the largest fields, the last of a tie first, then remove from the last, until ``over`` bytes are gone.

    A field with a name over ``_FLOOR`` bytes is removed instead of elided.
    """
    # A long list or name a client sent must not push out the fields that say who sent it.
    removed = set()
    for at in sorted(range(len(entries)), key=lambda at: (-entries[at].size, -at)):
        if over <= 0:
            break
        if _key_size(entries[at].key) > _FLOOR:
            removed.add(at)
            over -= entries[at].size
        else:
            over -= entries[at].elide()
    entries[:] = [entry for at, entry in enumerate(entries) if at not in removed]
    while over > 0 and entries:
        over -= entries.pop().size


def _shorten(records: Sequence[tuple[dict[Any, Any], int]], room: int, limit: int) -> None:
    """Take out ``<elided>`` fields, and elide containers, from the last until the rest take ``room`` bytes.

    ``limit`` is the whole record's. A placeholder can be longer than the value it replaced, which can take a container past it.
    """
    fields = []
    for kept, copies in records:
        # Every string counts here, read by the scrubber or not.
        strings = _Strings(sys.maxsize)
        fields.extend((kept, _Field(None, key, item, limit, strings, copies)) for key, item in kept.items())
    for kept, field in fields:
        if field.cut:
            kept[field.key] = field.value
    over = sum(field.size for _kept, field in fields) - room
    for kept, field in reversed(fields):
        if over <= 0:
            return
        if kept[field.key] == ELIDED:
            del kept[field.key]
            over -= field.size
        elif isinstance(kept[field.key], (dict, list, tuple)):
            over -= field.elide()
            kept[field.key] = field.value


def _cut_strings(value: Any, positions: Iterator[int], rooms: Mapping[int, int], cutter: Cutter) -> Any:
    """Return ``value`` with the strings at the positions in ``rooms`` cut."""
    if isinstance(value, str):
        at = next(positions, -1)
        if at not in rooms:
            return value
        return ELIDED if _looks_json(value) else cutter.cut(value, rooms[at])
    if isinstance(value, dict):
        kept = {key: _cut_strings(item, positions, rooms, cutter) for key, item in value.items()}
        return _without_unnamed_values(value, kept, cutter.scrub)
    if isinstance(value, (list, tuple)):
        items = [_cut_strings(item, positions, rooms, cutter) for item in value]
        # The scrubber reads two items as a name and its value.
        if len(items) == 2 and isinstance(value[0], str) and items[0] != value[0]:
            items[1] = ELIDED
        return items if isinstance(value, list) else tuple(items)
    return value


def _looks_json(text: str) -> bool:
    """Return whether ``text`` may be a JSON object or array, which the scrubber reads by its structure."""
    text = text.strip()
    return text[:1] in ("{", "[") and text[-1:] in ("}", "]")


def _without_unnamed_values(whole: Mapping[Any, Any], kept: dict[Any, Any], scrub: _Scrub) -> dict[Any, Any]:
    """Return ``kept`` without what a name in ``whole`` masks, for each name that was cut or left out.

    A value reads ``<elided>``. Beside a lost type, so do the digits that may be a card number.
    """
    lost = _lost_names(whole, kept, _NAME_ENDS)
    labelled: set[str] = set()
    typed = False
    while lost:
        labelled |= {_folded(_folded(key).removesuffix("label")) for key in lost if _ends_in(key, ("label",))}
        typed = typed or any(_ends_in(key, _TYPE_ENDS) for key in lost)
        changed: dict[Any, Any] = {}
        for key, item in kept.items():
            named = _ends_in(key, _VALUE_ENDS) or _folded(key) in labelled
            safe = ELIDED if named else _without_digits(item, scrub) if typed else item
            if safe is not item and safe != item:
                changed[key] = safe
        kept = kept | changed
        # A value just elided can be the name of another.
        lost = {key for key in changed if _ends_in(key, _NAME_ENDS) and not isinstance(whole[key], _NOT_TEXT)}
    return kept


def _lost_names(whole: Mapping[Any, Any], kept: Mapping[Any, Any], ends: tuple[str, ...]) -> set[Any]:
    """Return the keys in ``whole`` ending in one of ``ends``, with text ``kept`` has cut or left out."""
    names = {key: item for key, item in whole.items() if _ends_in(key, ends) and not isinstance(item, _NOT_TEXT)}
    return {key for key, item in names.items() if key not in kept or kept[key] != _as_text(item)}


def _without_digits(item: Any, scrub: _Scrub) -> Any:
    """Return ``item`` with ``<elided>`` for each run of digits that may be a card number.

    Anything but plain text reads ``<elided>`` whole.
    """
    if isinstance(item, str) and not _looks_json(item):
        # Scrubbed first, because a token with its digits gone matches no rule.
        return item if _elide_digits(item) == item else _elide_digits(scrub(item))
    return ELIDED if _has_card_digits(item) else item


def _has_card_digits(item: Any) -> bool:
    return sum(map(str.isdigit, _as_text(item))) >= _CARD_DIGITS


def _elide_digits(text: str) -> str:
    parts = _NOT_A_CARD.split(text)
    return "".join(part if at % 2 else _DIGIT_RUN.sub(ELIDED, part) for at, part in enumerate(parts))


def _folded(key: Any) -> str:
    """Return ``key`` in one case, without the punctuation at its end."""
    return _as_text(key).rstrip(string.punctuation).casefold()


def _ends_in(key: Any, ends: tuple[str, ...]) -> bool:
    """Return whether ``key`` ends in one of ``ends``, in any case, whatever punctuation follows."""
    return _folded(key).endswith(ends)


def _part_size(part: str, limit: int, indent: int) -> int:
    """Return the bytes a part of a traceback takes, each of its lines after ``indent`` bytes."""
    size = written_size(part, limit)
    return size if size > limit else size + indent * part.count("\n")


def _cut_traceback(parts: Sequence[str], room: int, indent: int, cutter: Cutter) -> str:
    """Return the last part and as many before it as fit, with ``<elided>`` in place of the rest.

    A part over half of ``room``, such as the message of one error in a group, is cut to an equal
    share of it, and the last part alone may take all of it.
    """
    room -= indent
    long = [at for at, part in enumerate(parts) if _part_size(part, room, indent) > room // 2]
    share = room if long in ([], [len(parts) - 1]) else max(room // (len(long) + 1), _FLOOR)
    kept: list[str] = []
    for at in range(len(parts) - 1, -1, -1):
        part = parts[at]
        if at in long:
            part = _cut_part(part, share, indent, cutter)
        room -= _part_size(part, room, indent)
        if room < 0 and kept:
            kept.append(f"{ELIDED}\n")
            break
        kept.append(part)
    return "".join(reversed(kept))


def _cut_part(part: str, room: int, indent: int, cutter: Cutter) -> str:
    """Return ``part`` cut to ``room`` bytes, ending in a newline when it did."""
    if _part_size(part, room, indent) <= room:
        return part
    # Counted over more text than is kept, so the cut lands short rather than long.
    lines = part.count("\n", 0, room)
    room = max(room - indent * lines, room // (indent + 1))
    return cutter.cut(part, room) + ("\n" if part.endswith("\n") else "")
