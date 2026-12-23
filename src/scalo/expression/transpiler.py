# Project:   scalo
# File:      expression/transpiler.py
# Purpose:   CEL-to-ClickHouse SQL transpilation
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""CEL-to-ClickHouse SQL transpiler.

Converts expression profile CEL expressions into ClickHouse-compatible SQL
WHERE clauses for query pushdown. The expression is first validated
via :func:`validate` (CEL syntax + expression profile), then read into
cel's syntax tree by :func:`grippo.expr.parse` and emitted as ClickHouse SQL.

Safety layers:
    1. CEL validation gate (syntax + expression profile)
    2. String literal escaping (backslash escapes, control characters as hex escapes)
    3. Identifier validation (each path segment alphanumeric)

Usage::

    from scalo.expression import transpile_to_clickhouse

    sql = transpile_to_clickhouse('severity == "critical" && amount > 10000')
    # => "severity = 'critical' AND amount > 10000"
"""

import re
from collections.abc import Collection
from dataclasses import dataclass

import grippo
from grippo.expr import Node, parse

from scalo.expression.cel import ExpressionError, validate
from scalo.expression.profile import ProfileConfig

__all__ = ["TranspileError", "transpile_to_clickhouse"]


class TranspileError(Exception):
    """Raised when a valid CEL expression cannot be transpiled to SQL."""


_IDENT_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_.]*")
_SEGMENT_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")

# Binary operator mapping: CEL -> ClickHouse SQL.
_OP_MAP: dict[str, str] = {
    "==": "=",
    "!=": "!=",
    "<": "<",
    "<=": "<=",
    ">": ">",
    ">=": ">=",
    "&&": "AND",
    "||": "OR",
    "+": "+",
    "-": "-",
    "*": "*",
    "/": "/",
    "%": "%",
    "in": "IN",
}

# Function call mapping: CEL function -> ClickHouse function name.
_FUNC_MAP: dict[str, str] = {
    "int": "toInt64",
    "uint": "toUInt64",
    "double": "toFloat64",
    "string": "toString",
    "bool": "toBool",
}

# CEL size() of a column of any type: a string's code points, an array's or map's entries.
# ClickHouse type-checks every branch, so each goes through a function every type accepts.
_SIZE = (
    "if(JSONType(toJSONString({x})) IN ('Array', 'Object'), JSONLength(toJSONString({x})), lengthUTF8(toString({x})))"
)

# Precedence for parenthesization in output.
_SQL_PREC: dict[str, int] = {
    "OR": 1,
    "AND": 2,
    "=": 3,
    "!=": 3,
    "<": 3,
    "<=": 3,
    ">": 3,
    ">=": 3,
    "IN": 3,
    "+": 4,
    "-": 4,
    "*": 5,
    "/": 5,
    "%": 5,
}

# An operand of NOT or unary minus binds tighter than any binary operator.
_UNARY_PREC = 6


# ClickHouse reads \xHH in a string literal as that byte, so a control character never reaches the query text raw.
_SQL_CONTROL_ESCAPES = {code: f"\\x{code:02x}" for code in (*range(0x20), 0x7F)}


def _escape_string(s: str) -> str:
    """Escape a string for ClickHouse SQL (single-quoted)."""
    return "'" + s.replace("\\", "\\\\").replace("'", "\\'").translate(_SQL_CONTROL_ESCAPES) + "'"


def _is_function(node: Node, *names: str) -> bool:
    """Return True for a free function call ``name(...)`` to one of ``names``."""
    return node.kind == "call" and not node.method and node.name in names


def _static_type(node: Node) -> str | None:
    """Return ``"int"`` or ``"double"`` when the expression alone fixes ``node``'s numeric type, else None.

    CEL never mixes the two in one operation, so a typed literal or conversion on
    either side fixes the type of the whole arithmetic around it.
    """
    if node.kind == "literal":
        return {"int": "int", "double": "double"}.get(node.literal_type or "")
    if node.kind == "unary" and node.op == "-":
        return _static_type(node.children[0])
    if node.kind == "binary" and node.op == "%":
        return "int"
    if node.kind == "binary" and node.op in ("+", "-", "*", "/"):
        return _static_type(node.children[0]) or _static_type(node.children[1])
    if _is_function(node, "int", "size"):
        return "int"
    if _is_function(node, "double"):
        return "double"
    return None


# ClickHouse infers a JSON number as Int64, as UInt64 past Int64's range, or as Float64.
_JSON_TYPES: dict[str, tuple[str, ...]] = {
    "number": ("Int64", "UInt64", "Float64"),
    "string": ("String",),
    "bool": ("Bool",),
}

# A comparison read with its operands swapped.
_FLIPPED: dict[str, str] = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "==", "!=": "!="}

# CEL conversions of a JSON path, built from the typed sub-columns the conversion accepts.
_JSON_CONVERSIONS: dict[str, str] = {
    "size": "coalesce(lengthUTF8({p}.:String), JSONArrayLength(toJSONString({p})))",
    "int": "coalesce({p}.:Int64, accurateCastOrNull(trunc({p}.:Float64), 'Int64'), toInt64OrNull({p}.:String))",
    "uint": (
        "coalesce({p}.:UInt64, accurateCastOrNull({p}.:Int64, 'UInt64'),"
        " accurateCastOrNull(trunc({p}.:Float64), 'UInt64'), toUInt64OrNull({p}.:String))"
    ),
    "double": "coalesce({p}.:Float64, toFloat64({p}.:Int64), toFloat64({p}.:UInt64), toFloat64OrNull({p}.:String))",
    "string": "if({p} IS NULL, NULL, toString({p}))",
}

# CEL string methods as ClickHouse functions of the target and the argument.
_STRING_METHODS: dict[str, str] = {
    "contains": "position({0}, {1}) > 0",
    "startsWith": "startsWith({0}, {1})",
    "endsWith": "endsWith({0}, {1})",
    "matches": "match({0}, {1})",
}

# The CEL type of each literal type, for a JSON path's comparison.
_LITERAL_KINDS: dict[str, str] = {
    "bool": "bool",
    "string": "string",
    "int": "number",
    "uint": "number",
    "double": "number",
}


def _value_kind(node: Node) -> str | None:
    """Return ``"number"``, ``"string"`` or ``"bool"`` when ``node`` has that CEL type whatever the data, else None."""
    if node.kind == "literal":
        return _LITERAL_KINDS.get(node.literal_type or "")
    if _is_function(node, "string", "bool"):
        return node.name
    if _is_function(node, "uint"):
        return "number"
    return "number" if _static_type(node) is not None else None


def _column_name(node: Node) -> str | None:
    """Return the dotted name an ident or a chain of selects spells, else None.

    Raises:
        TranspileError: A segment is not a plain identifier, such as a backtick-quoted ``a-b`` or ``b.c``.
    """
    if node.kind not in ("ident", "select") or node.path_segments is None:
        return None
    for segment in node.path_segments:
        if not _SEGMENT_RE.fullmatch(segment):
            raise TranspileError(f"Invalid identifier: {segment!r}")
    return ".".join(node.path_segments)


@dataclass(frozen=True, slots=True)
class _Emitter:
    """Emit ClickHouse SQL for a CEL syntax tree, reading each path under a JSON column through its typed sub-columns.

    A dynamic JSON path holds whatever type each row sent, and comparing it as one type
    fails the query once another type lands there. The typed sub-column ``path.:T`` is
    NULL in every row holding another type, so a test on it is CEL's answer for that
    type and NULL, which no row matches, for the rest.
    """

    json_columns: frozenset[str] = frozenset()
    columns: frozenset[str] = frozenset()
    json_fallback: str | None = None

    def column_path(self, name: str) -> str:
        """Return ``name`` as a column path, under the fallback JSON column when its root is no column."""
        root = name.partition(".")[0]
        if self.json_fallback is None or root in self.columns or root in self.json_columns:
            return name
        return f"{self.json_fallback}.{name}"

    def json_path(self, node: Node) -> str | None:
        """Return ``node``'s SQL when it is a path under a JSON column, else None."""
        name = _column_name(node)
        if name is None:
            return None
        path = self.column_path(name)
        root, dot, _ = path.partition(".")
        if not dot or root not in self.json_columns:
            return None
        return path

    def boolean(self, node: Node, parent_prec: int = 0) -> str:
        """Emit ``node`` where CEL needs a bool."""
        path = self.json_path(node)
        return f"{path}.:Bool" if path is not None else self.emit(node, parent_prec)

    def string(self, node: Node) -> str:
        """Emit ``node`` where CEL needs a string."""
        path = self.json_path(node)
        return f"{path}.:String" if path is not None else self.emit(node)

    def arithmetic(self, node: Node, kind: str | None, parent_prec: int) -> str:
        """Emit an operand of arithmetic whose type is ``kind`` (``"int"``, ``"double"`` or None).

        Raises:
            TranspileError: The operand is a JSON path and nothing in the arithmetic fixes its type.
        """
        path = self.json_path(node)
        if path is None:
            return self.emit(node, parent_prec)
        if kind is None:
            raise TranspileError(
                f"arithmetic on `{path}` has no fixed type, so it is not pushed down: "
                "give it one with int() or double(), or a typed literal"
            )
        return f"{path}.:{'Int64' if kind == 'int' else 'Float64'}"

    def division(self, node: Node) -> str:
        """Emit ``/`` as CEL means it: integer division truncating toward zero, or double division.

        Raises:
            TranspileError: Neither operand fixes the type, so only the data decides which division CEL does.
        """
        kind = _static_type(node)
        if kind is None:
            raise TranspileError(
                "`/` between operands with no fixed type divides as int or as double depending on the data, "
                "so it is not pushed down: evaluate it in process, or give an operand a type with int() or double()"
            )
        left, right = node.children
        my_prec = _SQL_PREC["/"]
        if kind == "int":
            # ClickHouse's intDiv truncates toward zero, as CEL does. Its `/` always returns a double.
            return f"intDiv({self.arithmetic(left, kind, 0)}, {self.arithmetic(right, kind, 0)})"
        return f"{self.arithmetic(left, kind, my_prec)} / {self.arithmetic(right, kind, my_prec + 1)}"

    def json_comparison(self, node: Node, parent_prec: int) -> str | None:
        """Emit a comparison or ``in`` on a JSON path, or return None when it has none to type.

        Raises:
            TranspileError: The path is compared with a value whose type depends on the data.
        """
        op = node.op or ""
        if op not in _FLIPPED and op != "in":
            return None
        left, right = node.children
        left_path = self.json_path(left)
        right_path = self.json_path(right)
        if op == "in":
            if left_path is None or right.kind != "list":
                return None
            return self._json_in(left_path, right.children)
        if left_path is not None and right_path is not None:
            raise TranspileError(
                f"`{left_path}` and `{right_path}` are both JSON paths, so their types depend on the data "
                "and the comparison is not pushed down: compare one with a literal or a converted value"
            )
        if left_path is not None:
            path, other = left_path, right
        elif right_path is not None:
            path, other, op = right_path, left, _FLIPPED[op]
        else:
            return None
        if other.kind == "literal" and other.literal_type == "null":
            return None
        kind = _value_kind(other)
        if kind is None:
            raise TranspileError(
                f"`{path}` is compared with a value of no fixed type, so the comparison is not pushed down: "
                "compare it with a literal, or convert the other side with int(), double() or string()"
            )
        other_sql = self.emit(other, _SQL_PREC["="] + 1)
        tests = [f"{path}.:{typed} {_OP_MAP[op]} {other_sql}" for typed in _JSON_TYPES[kind]]
        if op in ("==", "!="):
            tests.append(_when_present(path, op == "!="))
        if len(tests) > 1:
            return f"coalesce({', '.join(tests)})"
        return f"({tests[0]})" if _SQL_PREC["="] < parent_prec else tests[0]

    def _json_in(self, path: str, elements: tuple[Node, ...]) -> str:
        """Emit ``path in [...]``, testing each element against the sub-columns of its own type."""
        by_kind: dict[str, list[str]] = {}
        for element in elements:
            kind = _value_kind(element)
            if kind is None:
                raise TranspileError(f"`{path} in [...]` lists a value of no fixed type, so it is not pushed down")
            by_kind.setdefault(kind, []).append(self.emit(element))
        tests: list[str] = []
        for kind, values in by_kind.items():
            listed = ", ".join(values)
            tests.extend(f"{path}.:{typed} IN ({listed})" for typed in _JSON_TYPES[kind])
        tests.append(_when_present(path, False))
        return f"coalesce({', '.join(tests)})"

    def emit(self, node: Node, parent_prec: int = 0) -> str:
        """Emit a ClickHouse SQL string from a syntax tree node.

        Raises:
            TranspileError: For a form with no ClickHouse counterpart here, such as an index, a map or a comprehension.
        """
        kind = node.kind
        if kind == "literal":
            return _literal(node)

        name = _column_name(node)
        if name is not None:
            return self.column_path(name)

        if kind == "unary":
            (operand,) = node.children
            if node.op == "!":
                return f"NOT {self.boolean(operand, _UNARY_PREC)}"
            negated = self.arithmetic(operand, _static_type(node), _UNARY_PREC)
            # `--` opens a comment in ClickHouse SQL.
            return f"-({negated})" if negated.startswith("-") else f"-{negated}"

        if kind == "binary":
            return self._binary(node, parent_prec)

        if kind == "has":
            (field,) = node.children
            result = f"{self.emit(field)} IS NOT NULL"
            return f"({result})" if parent_prec > _SQL_PREC["="] else result

        if kind == "call" and node.method:
            template = _STRING_METHODS.get(node.name or "")
            if template is None:
                raise TranspileError(f"Unsupported method: {node.name!r}")
            target, *args = node.children
            if len(args) != 1:
                raise TranspileError(f"{node.name}() requires exactly 1 argument")
            return template.format(self.string(target), self.string(args[0]))

        if kind == "call":
            return self._function(node)

        if kind == "ternary":
            condition, true_expr, false_expr = node.children
            return f"if({self.boolean(condition)}, {self.emit(true_expr)}, {self.emit(false_expr)})"

        if kind == "list":
            # Standalone list (not part of 'in') -- emit as tuple
            return f"({', '.join(self.emit(e) for e in node.children)})"

        raise TranspileError(f"Unsupported CEL form: {kind}")

    def _binary(self, node: Node, parent_prec: int) -> str:
        op = node.op or ""
        sql_op = _OP_MAP.get(op)
        if sql_op is None:
            raise TranspileError(f"Unsupported operator: {op!r}")

        my_prec = _SQL_PREC[sql_op]
        if op == "/":
            divided = self.division(node)
            return f"({divided})" if my_prec < parent_prec else divided
        json_sql = self.json_comparison(node, parent_prec)
        if json_sql is not None:
            return json_sql
        left, right = node.children
        # SQL groups equal-precedence operators from the left, so a right operand at
        # this precedence keeps its parentheses: a - (b - c) is not a - b - c. A
        # comparison does not chain, so its left operand keeps them as well.
        comparison = my_prec == _SQL_PREC["="]
        left_prec = my_prec + 1 if comparison else my_prec
        if op in ("&&", "||"):
            left_sql = self.boolean(left, left_prec)
            right_sql = self.boolean(right, my_prec + 1)
        elif op in ("+", "-", "*", "%"):
            kind = _static_type(node)
            left_sql = self.arithmetic(left, kind, left_prec)
            right_sql = self.arithmetic(right, kind, my_prec + 1)
        else:
            left_sql = self.emit(left, left_prec)
            right_sql = self.emit(right, my_prec + 1)

        # ClickHouse's `x = NULL` is NULL, never true, so CEL's null test is IS [NOT] NULL.
        if op in ("==", "!=") and "NULL" in (left_sql, right_sql):
            target = right_sql if left_sql == "NULL" else left_sql
            result = f"{target} IS {'NOT ' if op == '!=' else ''}NULL"
        elif op == "in" and right.kind == "list":
            result = f"{left_sql} IN ({', '.join(self.emit(e) for e in right.children)})"
        else:
            result = f"{left_sql} {sql_op} {right_sql}"

        return f"({result})" if my_prec < parent_prec else result

    def _function(self, node: Node) -> str:
        args = node.children
        path = self.json_path(args[0]) if len(args) == 1 else None
        if path is not None and node.name in _JSON_CONVERSIONS:
            return _JSON_CONVERSIONS[node.name].format(p=path)

        if node.name == "size" and len(args) == 1:
            return _SIZE.format(x=self.emit(args[0]))

        ch_name = _FUNC_MAP.get(node.name or "")
        if ch_name is not None:
            return f"{ch_name}({', '.join(self.emit(a) for a in args)})"

        raise TranspileError(f"Unsupported function: {node.name!r}")


def _literal(node: Node) -> str:
    """Emit a literal.

    Raises:
        TranspileError: For a bytes literal, which has no ClickHouse counterpart here.
    """
    value = node.value
    if node.literal_type == "bytes":
        raise TranspileError("bytes literals are not pushed down")
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, str):
        return _escape_string(value)
    if isinstance(value, float):
        return repr(value)
    return str(value)


def _when_present(path: str, value: bool) -> str:
    """Return ``value`` where ``path`` holds anything, else NULL, as CEL errors on a missing field."""
    return f"if({path} IS NULL, NULL, {'true' if value else 'false'})"


# -- Public API ----------------------------------------------------


def transpile_to_clickhouse(
    expr: str,
    profile: ProfileConfig | None = None,
    *,
    json_columns: Collection[str] = (),
    columns: Collection[str] | None = None,
    json_fallback: str | None = None,
) -> str:
    """Transpile a CEL expression to a ClickHouse SQL WHERE clause.

    The expression is first validated against the expression profile (syntax +
    allowed functions), then parsed and emitted as ClickHouse SQL.

    Args:
        expr: CEL expression string.
        profile: The profile to enforce. ``None`` means the cascade's, which refuses
            ``matches()`` unless ``expression.allow_regex`` is set.
        json_columns: Names of ClickHouse ``JSON`` columns. A dotted identifier under
            one of them is a dynamic path, read through the typed sub-column the
            other operand's type picks, so a path holding numbers in some rows and
            strings in others compares as CEL compares it.
        columns: The table's column names. Needed with ``json_fallback``.
        json_fallback: A JSON column that holds every field the table has no column
            for. An identifier whose root is not in ``columns`` reads as a path under
            it, typed as a ``json_columns`` path is.

    Returns:
        ClickHouse SQL WHERE clause fragment.

    Raises:
        ExpressionError: If expression is invalid or violates expression profile.
        TranspileError: If a valid CEL construct cannot be transpiled to SQL, or
            nests deeper than the interpreter's recursion limit allows.
        ValueError: ``json_fallback`` is given without ``columns``, or is not a column name.

    Examples::

        >>> transpile_to_clickhouse('severity == "critical"')
        "severity = 'critical'"
        >>> transpile_to_clickhouse('amount > 10000 && !is_test')
        'amount > 10000 AND NOT is_test'
        >>> transpile_to_clickhouse('status in ["active", "pending"]')
        "status IN ('active', 'pending')"
        >>> transpile_to_clickhouse('doc.port > 1024', json_columns=["doc"])
        'coalesce(doc.port.:Int64 > 1024, doc.port.:UInt64 > 1024, doc.port.:Float64 > 1024)'
        >>> transpile_to_clickhouse('host == "a"', columns=["ts", "doc"], json_fallback="doc")
        "coalesce(doc.host.:String = 'a', if(doc.host IS NULL, NULL, false))"
    """
    if json_fallback is not None:
        if columns is None:
            raise ValueError("json_fallback needs columns, to tell which identifiers have no column")
        if "." in json_fallback or not _IDENT_RE.fullmatch(json_fallback):
            raise ValueError(f"json_fallback is not a column name: {json_fallback!r}")

    # Gate: validate CEL syntax + expression profile.
    errors = validate(expr, profile)
    if errors:
        raise ExpressionError(errors)

    json_set = frozenset(json_columns) | ({json_fallback} if json_fallback is not None else frozenset())
    emitter = _Emitter(json_set, frozenset(columns or ()), json_fallback)
    try:
        # The profile gate has ruled on matches(), so parse takes it whatever the profile says.
        return emitter.boolean(parse(expr, allow_regex=True))
    except grippo.Refusal as exc:
        raise TranspileError(f"the expression cannot be read: {exc}") from None
    except RecursionError:
        raise TranspileError("the expression nests too deeply to transpile") from None
