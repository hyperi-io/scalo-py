# Project:   scalo
# File:      expression/cel.py
# Purpose:   CEL expression evaluation wrapper
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""CEL expression evaluation -- compile, evaluate, validate, diagnose.

Runs on grippo's CEL: grippo's own checks where they cover an expression, and
cel-rust 0.16.1, the crate scalo-rs compiles against, everywhere else.

Every entry point enforces the expression profile. ``profile=None`` means the
profile the config cascade sets under ``expression``.

Usage::

    from scalo.expression import compile_expression, diagnose, evaluate, validate

    # Validate before storing (UI pre-submit)
    errors = validate('severity == "critical" && amount > 10000')
    assert errors == []

    # The same check, each finding with the byte span it covers
    found = diagnose('name.matches("^x")')
    assert found[0].span.start == 5

    # One-shot evaluation
    result = evaluate('severity == "critical"', {"severity": "critical"})
    assert result is True

    # Compile once, evaluate many (hot path)
    program = compile_expression("amount > threshold")
    program.execute({"amount": 15000, "threshold": 10000})  # True
    program.execute({"amount": 500, "threshold": 10000})     # False

    # Boolean condition evaluation (missing fields -> False)
    result = evaluate_condition('severity == "critical"', {})
    assert result is False
"""

import datetime
import decimal
import functools
import ipaddress
import json
import uuid
from collections.abc import Mapping
from typing import Any

import grippo

from scalo.expression.diagnostic import Diagnostic, Span
from scalo.expression.profile import ProfileConfig, cascade_profile, scan_profile

__all__ = [
    "EVALUATION_ERRORS",
    "ExpressionError",
    "Program",
    "compile_expression",
    "diagnose",
    "evaluate",
    "evaluate_condition",
    "record_json",
    "validate",
]

# What Program.execute raises: ValueError names the CEL error, TypeError a value with no JSON form.
EVALUATION_ERRORS: tuple[type[Exception], ...] = (ValueError, TypeError, grippo.PanicError)

# Distinct conditions evaluate_condition keeps compiled, least recently used dropped first.
_CONDITION_CACHE_SIZE = 1024

_STRING_VALUES = (decimal.Decimal, uuid.UUID, ipaddress.IPv4Address, ipaddress.IPv6Address)
_NETWORKS = (ipaddress.IPv4Network, ipaddress.IPv6Network)


def _duration_text(value: datetime.timedelta) -> str:
    """Return ``value`` as CEL's duration text, whole microseconds and no exponent, such as ``-1.5s``."""
    micros = (value.days * 86_400 + value.seconds) * 1_000_000 + value.microseconds
    whole, fraction = divmod(abs(micros), 1_000_000)
    sign = "-" if micros < 0 else ""
    return f"{sign}{whole}.{fraction:06d}".rstrip("0").rstrip(".") + "s"


def _json_value(value: object) -> object:
    """Return ``value`` in a form JSON holds, by the value policy scalo-rs and dfe-engine share.

    A timestamp becomes RFC 3339 in UTC for ``timestamp()``, a naive one taken as UTC.
    A duration becomes CEL's seconds form for ``duration()``.

    Raises:
        TypeError: For a value with no JSON form, bytes included.
    """
    if isinstance(value, datetime.datetime):
        utc = value.replace(tzinfo=datetime.UTC) if value.tzinfo is None else value.astimezone(datetime.UTC)
        return utc.isoformat().replace("+00:00", "Z")
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, datetime.timedelta):
        return _duration_text(value)
    if isinstance(value, _STRING_VALUES + _NETWORKS):
        return str(value)
    if isinstance(value, set | frozenset):
        return list(value)
    if isinstance(value, Mapping):
        return dict(value)
    raise TypeError(f"a {type(value).__name__} has no CEL value")


def record_json(context: Mapping[str, Any] | None) -> str:
    """Return ``context`` as the JSON record grippo reads.

    Raises:
        TypeError: For a value with no JSON form.
        ValueError: For a NaN or an infinity, which JSON has no number for.
    """
    try:
        return json.dumps(dict(context or {}), default=_json_value, allow_nan=False)
    except ValueError:
        raise ValueError("a NaN or an infinity has no JSON number, so pass it as a string") from None


class ExpressionError(Exception):
    """Raised when an expression fails compilation or profile validation."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


class Program:
    """A compiled CEL program, evaluated against a mapping of names to values.

    The mapping reaches CEL as JSON. A timestamp reads as an RFC 3339 string in
    UTC, a Decimal, UUID or IP address as its string, and bytes are refused.

    Attributes:
        source: The expression as compiled.
    """

    __slots__ = ("_functions", "_program", "_variables", "source")

    def __init__(self, source: str, program: grippo.ValueProgram, names: grippo.Names) -> None:
        self.source = source
        self._program = program
        self._variables = tuple(dict.fromkeys(path.split(".", 1)[0] for path in names.fields))
        self._functions = tuple(dict.fromkeys(call.function for call in names.calls))

    @property
    def engine(self) -> str:
        """Return ``lowered`` when grippo's own checks run the program, ``cel`` for cel-rust."""
        return self._program.engine

    def variables(self) -> list[str]:
        """Return each top-level name the program reads, in the order first read."""
        return list(self._variables)

    def functions(self) -> list[str]:
        """Return each function the program calls, in the order first called."""
        return list(self._functions)

    def execute(self, context: Mapping[str, Any] | None = None) -> Any:
        """Evaluate the program against ``context``.

        Raises:
            ValueError: Naming the CEL error evaluation hit, such as ``missing_root``.
            TypeError: For a value in ``context`` with no JSON form.
        """
        record = record_json(context)
        return self._program.eval(record)


def _resolve(profile: ProfileConfig | None) -> ProfileConfig:
    return profile if profile is not None else cascade_profile()


def compile_diagnosed(expr: str, profile: ProfileConfig | None = None) -> tuple[Program | None, list[Diagnostic]]:
    """Compile ``expr``, or return every located problem that stops it.

    Args:
        expr: CEL expression string.
        profile: The profile to enforce. ``None`` means the cascade's.

    Returns:
        ``(program, [])`` when it compiles, else ``(None, diagnostics)``.
    """
    if not expr.strip():
        return None, [Diagnostic("Expression is empty")]
    resolved = _resolve(profile)
    found = scan_profile(expr, resolved)
    if found:
        return None, found
    try:
        program = grippo.ValueProgram.compile(expr, allow_regex=resolved.allow_regex, root_presence=True, fallback=True)
        names = grippo.names(expr)
    except grippo.Refusal as e:
        return None, [Diagnostic(f"Invalid expression: {e.why}", Span.from_char_offsets(expr, *e.span))]
    except (ValueError, grippo.PanicError) as e:
        return None, [Diagnostic(f"Invalid expression: {e}")]
    return Program(expr, program, names), []


def validate(expr: str, profile: ProfileConfig | None = None) -> list[str]:
    """Validate an expression for syntax and expression profile compliance.

    Returns a list of error strings (empty if valid).
    Designed for UI pre-submit validation -- call this before storing expressions.

    Args:
        expr: CEL expression string.
        profile: The profile to enforce. ``None`` means the cascade's.

    Returns:
        Empty list if valid, list of error messages otherwise.
    """
    return [diagnostic.message for diagnostic in compile_diagnosed(expr, profile)[1]]


def diagnose(expr: str, profile: ProfileConfig | None = None) -> list[Diagnostic]:
    """Return :func:`validate`'s findings, each with the byte span it covers.

    A profile finding spans the function name. A syntax error spans the form the
    parser stopped at.

    Args:
        expr: CEL expression string.
        profile: The profile to enforce. ``None`` means the cascade's.

    Returns:
        Empty list if valid, one :class:`~scalo.expression.Diagnostic` per problem otherwise.
    """
    return compile_diagnosed(expr, profile)[1]


def compile_expression(expr: str, profile: ProfileConfig | None = None) -> Program:
    """Compile a CEL expression, enforcing the expression profile.

    Use this for hot paths where the same expression is evaluated
    against many records. Compile once, call ``program.execute(data)``
    for each record.

    Args:
        expr: CEL expression string.
        profile: The profile to enforce. ``None`` means the cascade's.

    Returns:
        Compiled CEL program.

    Raises:
        ExpressionError: If expression is invalid or violates expression profile.
    """
    program, found = compile_diagnosed(expr, profile)
    if program is None:
        raise ExpressionError([diagnostic.message for diagnostic in found])
    return program


def evaluate(expr: str, data: Mapping[str, Any] | None = None) -> Any:
    """Compile and evaluate a CEL expression in one step.

    For repeated evaluation of the same expression, use
    :func:`compile_expression` instead.

    Args:
        expr: CEL expression string.
        data: Variable context (field name -> value).

    Returns:
        The expression result (bool, int, float, string, list, etc.)

    Raises:
        ExpressionError: If expression is invalid or violates expression profile.
        ValueError: If evaluation fails (missing fields, type mismatch), naming the CEL error.
        TypeError: For a value in ``data`` with no JSON form.
    """
    return compile_expression(expr).execute(data)


@functools.lru_cache(maxsize=_CONDITION_CACHE_SIZE)
def _condition_program(expr: str, profile: ProfileConfig) -> Program | None:
    return compile_diagnosed(expr, profile)[0]


def evaluate_condition(expr: str, data: Mapping[str, Any]) -> bool:
    """Evaluate a boolean condition, returning False on missing fields.

    This is the safe evaluation mode for scoring ``when`` conditions,
    alert triggers, and routing rules. If a field referenced in the
    expression is missing from ``data``, returns ``False`` instead of
    raising an error. Each distinct expression is compiled once and kept.

    Args:
        expr: CEL expression that should evaluate to a boolean.
        data: Variable context (field name -> value).

    Returns:
        True if the condition matches, False otherwise (including on
        an invalid expression and on every evaluation error).
    """
    program = _condition_program(expr, cascade_profile())
    if program is None:
        return False
    try:
        return bool(program.execute(data))
    except EVALUATION_ERRORS:
        return False
