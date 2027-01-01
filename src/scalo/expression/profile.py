# Project:   scalo
# File:      expression/profile.py
# Purpose:   expression profile -- allowed subset of CEL
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Expression Profile -- the allowed subset of CEL.

The profile restricts CEL to operations with a bounded cost per record. Regex,
per-element iteration and time functions are restricted by default, and each
category is unlocked by a :class:`ProfileConfig` flag, which apps set under the
``expression`` key of the config cascade.

See: docs/api/expression.md
"""

from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any

import grippo

from scalo.expression.diagnostic import Diagnostic, Span

__all__ = [
    "ALLOWED_FUNCTIONS",
    "DISALLOWED_FUNCTIONS",
    "KNOWN_FUNCTIONS",
    "RESTRICTED_ITERATION",
    "RESTRICTED_REGEX",
    "RESTRICTED_TIME",
    "ProfileConfig",
    "cascade_profile",
    "check_profile",
    "scan_profile",
]

# Functions allowed in the expression profile.
#
# This is an ALLOWLIST and is enforced as one: a function that appears in neither
# this set nor DISALLOWED_FUNCTIONS is rejected. Adding a function here is what
# permits it, so anything CEL supports and the profile should accept has to be
# listed -- the cost of omission is a valid expression refused.
ALLOWED_FUNCTIONS: frozenset[str] = frozenset(
    {
        # String methods
        "contains",
        "startsWith",
        "endsWith",
        # Size / existence
        "size",
        "has",
        # Type casts
        "int",
        "uint",
        "double",
        "string",
        "bool",
        "bytes",
        # Type introspection. Constant-time, and `dyn()` only relaxes static
        # type-checking; neither iterates.
        "type",
        "dyn",
        # Timestamp and duration accessors. Cheap field reads on a value that is
        # already a timestamp -- and since `timestamp()` and `duration()` are
        # denied, these are only reachable when the datastore hands the
        # expression a typed value rather than a JSON scalar. Listed so that case
        # is not refused.
        "getDate",
        "getDayOfMonth",
        "getDayOfWeek",
        "getDayOfYear",
        "getFullYear",
        "getHours",
        "getMilliseconds",
        "getMinutes",
        "getMonth",
        "getSeconds",
    }
)

# Restricted categories, each blocked until its ProfileConfig flag is set.
RESTRICTED_REGEX: frozenset[str] = frozenset({"matches"})
# cel expands existsOne as the exists_one macro, so both spellings are listed.
RESTRICTED_ITERATION: frozenset[str] = frozenset({"map", "filter", "exists", "all", "exists_one", "existsOne"})
RESTRICTED_TIME: frozenset[str] = frozenset({"timestamp", "duration"})

# Every restricted function, whatever unlocks it.
DISALLOWED_FUNCTIONS: frozenset[str] = RESTRICTED_REGEX | RESTRICTED_ITERATION | RESTRICTED_TIME

# Known function names (union of allowed + disallowed) for error messages.
KNOWN_FUNCTIONS: frozenset[str] = ALLOWED_FUNCTIONS | DISALLOWED_FUNCTIONS

_REASONS: dict[str, str] = {
    **dict.fromkeys(
        RESTRICTED_REGEX,
        "Regex has unbounded cost per record. Use contains()/startsWith()/endsWith() instead, "
        "or set allow_regex: true in expression config.",
    ),
    **dict.fromkeys(
        RESTRICTED_ITERATION,
        "Per-element iteration has O(n) cost proportional to collection size. "
        "Set allow_iteration: true in expression config to permit.",
    ),
    **dict.fromkeys(
        RESTRICTED_TIME,
        "Time functions excluded -- ClickHouse handles time natively. "
        "Set allow_time: true in expression config to permit.",
    ),
}

# Keywords and built-ins that read like a call but are never refused.
_SKIP_NAMES: frozenset[str] = frozenset(
    {"true", "false", "null", "in", "has", "int", "uint", "double", "string", "bool"}
)


@dataclass(frozen=True, slots=True)
class ProfileConfig:
    """Which restricted categories an expression may use. Every flag defaults off.

    Attributes:
        allow_regex: Permit ``matches()``, whose cost per record is unbounded.
        allow_iteration: Permit ``map()``, ``filter()``, ``exists()``, ``all()``,
            ``exists_one()`` and ``existsOne()``, whose cost grows with the collection.
        allow_time: Permit ``timestamp()`` and ``duration()``.
    """

    allow_regex: bool = False
    allow_iteration: bool = False
    allow_time: bool = False

    def blocked_functions(self) -> frozenset[str]:
        """Return the functions this profile refuses beyond the unknown ones."""
        blocked: set[str] = set()
        if not self.allow_regex:
            blocked |= RESTRICTED_REGEX
        if not self.allow_iteration:
            blocked |= RESTRICTED_ITERATION
        if not self.allow_time:
            blocked |= RESTRICTED_TIME
        return frozenset(blocked)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> ProfileConfig:
        """Build a profile from the ``expression`` config section.

        Args:
            raw: The section, or ``None`` for an absent one. Keys other than the three
                flags are ignored.

        Returns:
            The profile the section describes.

        Raises:
            ValueError: A flag is set to something other than a boolean.
        """
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping):
            raise ValueError(f"the expression config is not a mapping: {raw!r}")
        flags: dict[str, bool] = {}
        for flag in fields(cls):
            value = raw.get(flag.name, False)
            value = {"true": True, "false": False}.get(value, value) if isinstance(value, str) else value
            if not isinstance(value, bool):
                raise ValueError(f"expression.{flag.name} is {value!r}, not true or false")
            flags[flag.name] = value
        return cls(**flags)


@dataclass(slots=True)
class _Latch:
    """The profile the cascade supplied, once it has supplied one."""

    profile: ProfileConfig | None = None


_LATCH = _Latch()


def cascade_profile() -> ProfileConfig:
    """Return the profile the config cascade sets under ``expression``.

    Once the cascade has an ``expression`` section that reads cleanly, that profile is
    kept for the life of the process. Until then the default profile is returned and not
    kept, so a read before config loads never pins the defaults.

    Returns:
        The cascade's profile, or :class:`ProfileConfig` with every restriction on.
    """
    if _LATCH.profile is not None:
        return _LATCH.profile
    try:
        from scalo.config import settings

        raw = settings.get("expression", None)
        if raw is None:
            return ProfileConfig()
        profile = ProfileConfig.from_mapping(raw)
    except Exception:
        # An unreadable cascade keeps every restriction on rather than failing the caller.
        return ProfileConfig()
    _LATCH.profile = profile
    return profile


def _unreadable(expr: str, refusal: grippo.Refusal) -> Diagnostic:
    """Return the finding for text cel's lexer can't read, its span given in bytes as scalo-rs gives it."""
    span = Span.from_char_offsets(expr, *refusal.span)
    return Diagnostic(f"The expression profile can't read this expression: {refusal.why} at bytes {span}")


def scan_profile(expr: str, profile: ProfileConfig | None = None) -> list[Diagnostic]:
    """Find each call the profile refuses, with the byte span of its function name.

    Calls are read with ``grippo.names``, from cel's own parse tree where it parses, so a
    name inside a literal or a comment is never reported. Text cel's lexer can't read is
    refused whole, so no call in it slips past.

    Args:
        expr: CEL expression text.
        profile: The profile to scan under. ``None`` means the cascade's.

    Returns:
        One diagnostic per refused call, in the order they appear. Empty when the
        expression stays inside the profile. One diagnostic when the text holds a
        lone surrogate, which no CEL source can, or can't be read.
    """
    blocked = (profile if profile is not None else cascade_profile()).blocked_functions()
    try:
        expr.encode("utf-8")
    except UnicodeEncodeError as exc:
        return [Diagnostic(f"Expression is not valid text: a lone surrogate at character {exc.start}")]
    try:
        read = grippo.names(expr)
    except grippo.Refusal as exc:
        return [_unreadable(expr, exc)]
    except grippo.PanicError as exc:
        return [Diagnostic(f"The expression profile can't read this expression: {exc}")]
    found: list[Diagnostic] = []
    for call in read.calls:
        name = call.function
        if name in _SKIP_NAMES:
            continue
        span = Span.from_char_offsets(expr, *call.span)
        if name in blocked:
            message = f"Function '{name}()' is not allowed in the expression profile. {_REASONS[name]}"
            found.append(Diagnostic(message, span))
        elif name not in KNOWN_FUNCTIONS:
            message = (
                f"Function '{name}()' is not in the expression profile. Check the spelling, "
                "or add it to ALLOWED_FUNCTIONS if it belongs in the profile."
            )
            found.append(Diagnostic(message, span))
    return found


def check_profile(expr: str, profile: ProfileConfig | None = None) -> list[str]:
    """Return :func:`scan_profile`'s messages without their spans.

    Args:
        expr: CEL expression text.
        profile: The profile to check under. ``None`` means the cascade's.

    Returns:
        One message per refused call. Empty when the expression stays inside the profile.
    """
    return [diagnostic.message for diagnostic in scan_profile(expr, profile)]
