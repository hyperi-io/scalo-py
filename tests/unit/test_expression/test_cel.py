# Project:   scalo
# File:      tests/unit/test_expression/test_cel.py
# Purpose:   Tests for CEL expression module
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Tests for the CEL expression evaluation module."""

import datetime
import decimal
import ipaddress
import math
import types
import uuid

import pytest

from scalo.expression import (
    ALLOWED_FUNCTIONS,
    DISALLOWED_FUNCTIONS,
    ExpressionError,
    ProfileConfig,
    compile_expression,
    evaluate,
    evaluate_condition,
    validate,
)
from scalo.expression.cel import EVALUATION_ERRORS

# ── validate() ────────────────────────────────────────────────


class TestValidate:
    """Validate expression syntax + DFE profile compliance."""

    def test_valid_comparison(self):
        assert validate('severity == "critical"') == []

    def test_valid_numeric(self):
        assert validate("amount > 10000") == []

    def test_valid_logical(self):
        assert validate("a > 1 && b < 10") == []

    def test_valid_membership(self):
        assert validate('status in ["active", "pending"]') == []

    def test_valid_negated_membership(self):
        assert validate('!(status in ["blocked"])') == []

    def test_valid_string_function(self):
        assert validate('msg.contains("error")') == []

    def test_valid_starts_with(self):
        assert validate('path.startsWith("/api/")') == []

    def test_valid_ends_with(self):
        assert validate('file.endsWith(".log")') == []

    def test_matches_needs_allow_regex(self):
        assert validate('name.matches("^web-[0-9]+$")') != []
        assert validate('name.matches("^web-[0-9]+$")', profile=ProfileConfig(allow_regex=True)) == []

    def test_valid_has(self):
        assert validate("has(user.name)") == []

    def test_valid_size(self):
        assert validate("size(tags) > 0") == []

    @pytest.mark.parametrize(
        ("expr", "at"),
        [('x == "\ud800"', 6), ("\udcff", 0), ('x == "a" && y == "\ud83d"', 18)],
    )
    def test_a_lone_surrogate_is_reported_not_raised(self, expr, at):
        assert validate(expr) == [f"Expression is not valid text: a lone surrogate at character {at}"]
        with pytest.raises(ExpressionError, match="lone surrogate"):
            compile_expression(expr)

    def test_valid_ternary(self):
        assert validate("is_admin ? 95 : 50") == []

    def test_valid_type_cast(self):
        assert validate("int(x) > 10") == []

    def test_valid_arithmetic(self):
        assert validate("price * quantity > threshold") == []

    def test_valid_boolean_literal(self):
        assert validate("enabled == true") == []

    def test_valid_null_check(self):
        assert validate("x == null") == []

    def test_valid_compound(self):
        assert validate('severity == "critical" && amount > 10000 && !is_test') == []

    def test_empty_expression(self):
        errors = validate("")
        assert len(errors) == 1
        assert "empty" in errors[0].lower()

    def test_whitespace_only(self):
        errors = validate("   ")
        assert len(errors) == 1
        assert "empty" in errors[0].lower()

    def test_invalid_syntax(self):
        errors = validate("== broken")
        assert len(errors) == 1

    def test_invalid_expression(self):
        errors = validate("not valid stuff here")
        assert len(errors) >= 1

    def test_disallowed_map(self):
        errors = validate("[1,2,3].map(x, x * 2)")
        assert len(errors) == 1
        assert "map()" in errors[0]
        assert "not allowed" in errors[0]

    def test_disallowed_filter(self):
        errors = validate("[1,2,3].filter(x, x > 1)")
        assert len(errors) == 1
        assert "filter()" in errors[0]

    def test_disallowed_exists(self):
        errors = validate("[1,2,3].exists(x, x > 2)")
        assert len(errors) == 1
        assert "exists()" in errors[0]

    def test_disallowed_all(self):
        errors = validate("[1,2,3].all(x, x > 0)")
        assert len(errors) == 1
        assert "all()" in errors[0]

    def test_disallowed_timestamp(self):
        errors = validate('timestamp("2024-01-01T00:00:00Z")')
        assert len(errors) == 1
        assert "timestamp()" in errors[0]

    def test_disallowed_duration(self):
        errors = validate('duration("1h")')
        assert len(errors) == 1
        assert "duration()" in errors[0]

    @pytest.mark.parametrize(
        "expr",
        [
            "nosuchfunc(x)",
            'severity == "critical" && bogus(z)',
            "startWith(host)",  # startsWith, mistyped
            "sizeof(tags) > 3",
        ],
    )
    def test_unknown_function_is_not_silently_accepted(self, expr):
        """A function in neither ALLOWED nor DISALLOWED must not validate clean.

        The profile check used to decline to judge an unknown function on the
        grounds that CEL would reject it at compile time. It does not -- the cel
        package defers function resolution to evaluation, so the caller was told a
        typo was fine. dfe-engine's UI live validation
        (``dfe_engine.cel.check_syntax``) sits directly on this, so the typo
        reported valid in the UI and failed in the data pipeline.
        """
        assert validate(expr) != [], f"{expr!r} validated clean despite an unknown function"

    @pytest.mark.parametrize(
        "expr",
        [
            'has(user.id) && host.startsWith("web-")',
            "size(tags) > 3",
            'int(count) > 100 && message.contains("error")',
            'double(score) >= 0.5 && string(id).endsWith("-x")',
            "bytes(payload).size() > 0",
            "type(value) == string",
            'dyn(meta).contains("k")',
            "created.getFullYear() == 2026",
        ],
    )
    def test_profile_functions_still_validate(self, expr):
        """The allowlist must not reject legitimate profile expressions.

        Enforcing an allowlist trades one failure mode for another: an omission
        here refuses a valid expression, which in the UI reads as the operator's
        filter being wrong. These cover every shape the DFE services actually use
        plus the builtins added when the allowlist was enforced.
        """
        assert validate(expr) == [], f"{expr!r} was rejected by the profile"


# ── evaluate() ────────────────────────────────────────────────


class TestEvaluate:
    """One-shot CEL expression evaluation."""

    def test_arithmetic(self):
        assert evaluate("1 + 2") == 3

    def test_string_concat(self):
        assert evaluate('"hello" + " world"') == "hello world"

    def test_comparison_true(self):
        assert evaluate('severity == "critical"', {"severity": "critical"}) is True

    def test_comparison_false(self):
        assert evaluate('severity == "critical"', {"severity": "low"}) is False

    def test_numeric_gt(self):
        assert evaluate("amount > 10000", {"amount": 15000}) is True

    def test_numeric_gt_false(self):
        assert evaluate("amount > 10000", {"amount": 5000}) is False

    def test_numeric_ge(self):
        assert evaluate("count >= 100", {"count": 100}) is True

    def test_numeric_lt(self):
        assert evaluate("risk < 5", {"risk": 3}) is True

    def test_numeric_le(self):
        assert evaluate("risk <= 5", {"risk": 5}) is True

    def test_numeric_eq(self):
        assert evaluate("port == 443", {"port": 443}) is True

    def test_numeric_ne(self):
        assert evaluate("port != 80", {"port": 443}) is True

    def test_logical_and(self):
        assert evaluate("a > 1 && b < 10", {"a": 5, "b": 3}) is True

    def test_logical_or(self):
        assert evaluate("a > 100 || b < 10", {"a": 5, "b": 3}) is True

    def test_logical_not(self):
        assert evaluate("!is_test", {"is_test": False}) is True

    def test_membership_in(self):
        assert evaluate('status in ["active", "pending"]', {"status": "active"}) is True

    def test_membership_in_false(self):
        assert evaluate('status in ["active", "pending"]', {"status": "blocked"}) is False

    def test_negated_in(self):
        assert evaluate('!(status in ["blocked"])', {"status": "active"}) is True

    def test_string_contains(self):
        assert evaluate('msg.contains("error")', {"msg": "an error occurred"}) is True

    def test_string_starts_with(self):
        assert evaluate('path.startsWith("/api/")', {"path": "/api/v1/users"}) is True

    def test_string_ends_with(self):
        assert evaluate('file.endsWith(".log")', {"file": "app.log"}) is True

    def test_string_matches_regex(self):
        program = compile_expression('name.matches("^web-[0-9]+$")', profile=ProfileConfig(allow_regex=True))
        assert program.execute({"name": "web-42"}) is True

    def test_string_matches_regex_false(self):
        program = compile_expression('name.matches("^web-[0-9]+$")', profile=ProfileConfig(allow_regex=True))
        assert program.execute({"name": "db-01"}) is False

    def test_regex_is_refused_without_allow_regex(self):
        with pytest.raises(ExpressionError, match="allow_regex"):
            evaluate('name.matches("^web-[0-9]+$")', {"name": "web-42"})

    def test_has_present(self):
        assert evaluate("has(user.name)", {"user": {"name": "derek"}}) is True

    def test_has_missing(self):
        assert evaluate("has(user.name)", {"user": {}}) is False

    @pytest.mark.parametrize(
        ("expr", "data", "expected"),
        [
            pytest.param("size(v)", {"v": "\u00e9t\u00e9"}, 3, id="string-counts-code-points"),
            pytest.param("v.size()", {"v": "\u00e9t\u00e9"}, 3, id="method-form"),
            pytest.param("size (v)", {"v": "\u2603"}, 1, id="space-before-the-call"),
            pytest.param("size(v)", {"v": ""}, 0, id="empty-string"),
            pytest.param("size(b'\\xc3\\xa9')", {}, 2, id="bytes-count-bytes"),
            pytest.param("size(v)", {"v": ["a", "b"]}, 2, id="list"),
            pytest.param("size(v)", {"v": []}, 0, id="empty-list"),
            pytest.param("size(v)", {"v": {"a": 1}}, 1, id="map"),
            pytest.param("size('\u00e9t\u00e9')", {}, 3, id="literal-argument"),
            pytest.param("v == 'size(x)'", {"v": "size(x)"}, True, id="call-text-in-a-string-stays"),
            pytest.param('v == """size(x)"""', {"v": "size(x)"}, True, id="call-text-in-a-triple-quoted-string"),
            pytest.param("v == r'\\' + 'size(x)'", {"v": "\\size(x)"}, True, id="raw-string-ending-in-a-backslash"),
            pytest.param("size == 2", {"size": 2}, True, id="variable-named-size"),
            pytest.param("m.size == 2", {"m": {"size": 2}}, True, id="field-named-size"),
            pytest.param("size(v) // size(x) in a comment\n", {"v": "ab"}, 2, id="comment"),
        ],
    )
    def test_size_counts_as_the_cel_spec_does(self, expr, data, expected):
        assert evaluate(expr, data) == expected

    def test_size_of_a_number_is_an_error(self):
        with pytest.raises(EVALUATION_ERRORS):
            evaluate("size(v)", {"v": 5})

    def test_ternary_true(self):
        assert evaluate("is_admin ? 95 : 50", {"is_admin": True}) == 95

    def test_ternary_false(self):
        assert evaluate("is_admin ? 95 : 50", {"is_admin": False}) == 50

    def test_int_cast(self):
        assert evaluate("int(x) > 10", {"x": "15"}) is True

    def test_nested_field_access(self):
        assert evaluate('user.role == "admin"', {"user": {"role": "admin"}}) is True

    def test_boolean_true(self):
        assert evaluate("enabled == true", {"enabled": True}) is True

    def test_boolean_false(self):
        assert evaluate("enabled == false", {"enabled": False}) is True

    def test_null_check(self):
        assert evaluate("x == null", {"x": None}) is True

    def test_negative_number(self):
        assert evaluate("score > -10", {"score": 5}) is True

    def test_single_quoted_string(self):
        assert evaluate("severity == 'critical'", {"severity": "critical"}) is True

    def test_float_comparison(self):
        assert evaluate("score > 0.5", {"score": 0.8}) is True

    def test_compound_condition(self):
        result = evaluate(
            'severity == "critical" && amount > 10000',
            {"severity": "critical", "amount": 15000},
        )
        assert result is True

    def test_missing_field_raises_naming_the_cel_error(self):
        with pytest.raises(ValueError, match="missing_root"):
            evaluate('severity == "critical"', {})

    def test_invalid_expression_raises(self):
        with pytest.raises(ExpressionError):
            evaluate("== broken", {})

    def test_disallowed_function_raises(self):
        with pytest.raises(ExpressionError):
            evaluate("[1,2].map(x, x * 2)", {})

    def test_numeric_in_list(self):
        assert evaluate("port in [80, 443, 8080]", {"port": 443}) is True


# ── evaluate_condition() ──────────────────────────────────────


class TestEvaluateCondition:
    """Boolean condition evaluation -- missing fields -> False."""

    def test_match(self):
        assert evaluate_condition('severity == "critical"', {"severity": "critical"}) is True

    def test_no_match(self):
        assert evaluate_condition('severity == "critical"', {"severity": "low"}) is False

    def test_missing_field_returns_false(self):
        assert evaluate_condition('severity == "critical"', {}) is False

    def test_missing_nested_field_returns_false(self):
        assert evaluate_condition('user.role == "admin"', {}) is False

    def test_type_mismatch_returns_false(self):
        assert evaluate_condition("amount > 10", {"amount": "not_a_number"}) is False

    def test_invalid_expression_returns_false(self):
        assert evaluate_condition("== broken", {}) is False

    def test_empty_expression_returns_false(self):
        assert evaluate_condition("", {}) is False

    def test_compound_condition(self):
        assert (
            evaluate_condition(
                'severity == "critical" && amount > 10000',
                {"severity": "critical", "amount": 15000},
            )
            is True
        )

    def test_compound_partial_match(self):
        assert (
            evaluate_condition(
                'severity == "critical" && amount > 10000',
                {"severity": "critical", "amount": 5000},
            )
            is False
        )

    def test_in_membership(self):
        assert (
            evaluate_condition(
                'status in ["active", "pending"]',
                {"status": "active"},
            )
            is True
        )

    def test_negated_in(self):
        assert (
            evaluate_condition(
                '!(status in ["blocked", "banned"])',
                {"status": "active"},
            )
            is True
        )

    def test_string_function(self):
        assert (
            evaluate_condition(
                'msg.contains("error")',
                {"msg": "an error occurred"},
            )
            is True
        )

    def test_numeric_comparison(self):
        assert evaluate_condition("amount > 10000", {"amount": 15000}) is True

    def test_boolean_literal(self):
        assert evaluate_condition("enabled == true", {"enabled": True}) is True

    def test_ternary_as_bool(self):
        # Ternary returning int -- coerced to bool (non-zero = True)
        assert evaluate_condition("is_admin ? 95 : 0", {"is_admin": True}) is True
        assert evaluate_condition("is_admin ? 0 : 50", {"is_admin": True}) is False


# ── compile_expression() ──────────────────────────────────────


class TestCompileExpression:
    """Pre-compilation for hot-path evaluation."""

    def test_compile_and_execute(self):
        program = compile_expression("price * quantity > threshold")
        assert program.execute({"price": 10, "quantity": 5, "threshold": 40}) is True
        assert program.execute({"price": 3, "quantity": 2, "threshold": 10}) is False

    def test_compile_reuse(self):
        program = compile_expression('severity == "critical"')
        assert program.execute({"severity": "critical"}) is True
        assert program.execute({"severity": "low"}) is False
        assert program.execute({"severity": "critical"}) is True

    def test_compile_invalid_raises(self):
        with pytest.raises(ExpressionError):
            compile_expression("== broken")

    def test_compile_disallowed_raises(self):
        with pytest.raises(ExpressionError):
            compile_expression("[1,2].map(x, x*2)")

    def test_compile_empty_raises(self):
        with pytest.raises(ExpressionError):
            compile_expression("")


# ── Profile ───────────────────────────────────────────────────


class TestProfile:
    """DFE expression profile constants."""

    def test_allowed_functions_contains_core(self):
        for fn in ("contains", "startsWith", "endsWith", "size", "has"):
            assert fn in ALLOWED_FUNCTIONS

    def test_allowed_functions_contains_casts(self):
        for fn in ("int", "uint", "double", "string", "bool"):
            assert fn in ALLOWED_FUNCTIONS

    def test_disallowed_functions(self):
        for fn in ("matches", "map", "filter", "exists", "all", "exists_one", "existsOne", "timestamp", "duration"):
            assert fn in DISALLOWED_FUNCTIONS

    def test_no_overlap(self):
        assert frozenset() == ALLOWED_FUNCTIONS & DISALLOWED_FUNCTIONS


# ── ExpressionError ───────────────────────────────────────────


class TestExpressionError:
    """Error type for expression failures."""

    def test_errors_list(self):
        err = ExpressionError(["error one", "error two"])
        assert err.errors == ["error one", "error two"]
        assert "error one" in str(err)
        assert "error two" in str(err)

    def test_single_error(self):
        err = ExpressionError(["bad syntax"])
        assert str(err) == "bad syntax"


# ── bool() ────────────────────────────────────────────────────

# (expression, variables, the result, or None when evaluation raises). The CEL spec gives bool(bool)
# as identity and bool(string) as a conversion over these ten spellings, and anything else errors.
BOOL_CASES = [
    pytest.param("bool(x)", {"x": True}, True, id="bool-identity-true"),
    pytest.param("bool(x)", {"x": False}, False, id="bool-identity-false"),
    *(pytest.param("bool(x)", {"x": s}, True, id=f"string-{s}") for s in ("1", "t", "true", "TRUE", "True")),
    *(pytest.param("bool(x)", {"x": s}, False, id=f"string-{s}") for s in ("0", "f", "false", "FALSE", "False")),
    pytest.param('bool("true") && x > 1', {"x": 2}, True, id="literal-in-a-conjunction"),
    pytest.param("bool(x)", {"x": "yes"}, None, id="unknown-spelling-errors"),
    pytest.param("bool(x)", {"x": "tRuE"}, None, id="mixed-case-errors"),
    pytest.param("bool(x)", {"x": ""}, None, id="empty-string-errors"),
    pytest.param("bool(x)", {"x": 1}, None, id="int-has-no-overload"),
    pytest.param("bool(x)", {}, None, id="missing-field-errors"),
]


def _execute_compiled(expr: str, data: dict):
    return compile_expression(expr).execute(data)


class TestBool:
    """bool() validates, so every evaluation path runs it."""

    @pytest.mark.parametrize("evaluator", [evaluate, _execute_compiled], ids=["evaluate", "compiled"])
    @pytest.mark.parametrize(("expr", "data", "expected"), BOOL_CASES)
    def test_evaluates(self, evaluator, expr, data, expected):
        assert validate(expr) == []
        if expected is None:
            with pytest.raises(EVALUATION_ERRORS):
                evaluator(expr, data)
        else:
            assert evaluator(expr, data) is expected

    @pytest.mark.parametrize(("expr", "data", "expected"), BOOL_CASES)
    def test_condition_is_false_on_an_error(self, expr, data, expected):
        assert evaluate_condition(expr, data) is bool(expected)

    def test_the_program_names_what_it_reads_and_calls(self):
        program = compile_expression("bool(x) && y.z")

        assert program.source == "bool(x) && y.z"
        assert program.variables() == ["x", "y"]
        assert program.functions() == ["bool"]


_TIME = ProfileConfig(allow_time=True)


class TestValuePolicy:
    """A context reaches CEL as JSON, each Python value in the form scalo-rs and dfe-engine share."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            pytest.param(datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC), "2026-01-02T03:04:05Z", id="utc"),
            pytest.param(datetime.datetime(2026, 1, 2, 3, 4, 5), "2026-01-02T03:04:05Z", id="naive-is-utc"),
            pytest.param(
                datetime.datetime(2026, 1, 2, 13, 4, 5, tzinfo=datetime.timezone(datetime.timedelta(hours=10))),
                "2026-01-02T03:04:05Z",
                id="offset-to-utc",
            ),
            pytest.param(datetime.date(2026, 1, 2), "2026-01-02", id="date"),
            pytest.param(datetime.timedelta(hours=1, milliseconds=500), "3600.5s", id="duration"),
            pytest.param(datetime.timedelta(days=365), "31536000s", id="duration-with-no-exponent"),
            pytest.param(datetime.timedelta(seconds=-1.5), "-1.5s", id="negative-duration"),
            pytest.param(datetime.timedelta(microseconds=1), "0.000001s", id="one-microsecond"),
            pytest.param(decimal.Decimal("10.10"), "10.10", id="decimal"),
            pytest.param(uuid.UUID(int=1), "00000000-0000-0000-0000-000000000001", id="uuid"),
            pytest.param(ipaddress.ip_address("2001:DB8::1"), "2001:db8::1", id="ip"),
            pytest.param(ipaddress.ip_network("10.0.0.0/8"), "10.0.0.0/8", id="network"),
        ],
    )
    def test_a_value_reads_as_its_string(self, value, expected):
        assert evaluate("v", {"v": value}) == expected

    def test_any_mapping_is_a_context_and_a_value(self):
        context = types.MappingProxyType({"m": types.MappingProxyType({"k": 1})})
        assert evaluate("m.k == 1", context) is True

    def test_a_set_reads_as_a_list(self):
        assert evaluate("size(v)", {"v": {"a", "b"}}) == 2

    @pytest.mark.parametrize("value", [b"x", bytearray(b"x"), object()], ids=["bytes", "bytearray", "object"])
    def test_a_value_with_no_json_form_is_a_type_error(self, value):
        with pytest.raises(TypeError, match="has no CEL value"):
            evaluate("v == v", {"v": value})
        assert evaluate_condition("v == v", {"v": value}) is False

    @pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf], ids=["nan", "inf", "-inf"])
    def test_a_float_json_has_no_number_for_is_refused(self, value):
        with pytest.raises(ValueError, match="pass it as a string"):
            evaluate("v == v", {"v": value})

    def test_a_timestamp_compares_through_timestamp(self):
        stamp = datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC)
        program = compile_expression('timestamp(v) > timestamp("2026-01-01T00:00:00Z")', _TIME)
        assert program.execute({"v": stamp}) is True

    def test_a_duration_compares_through_duration(self):
        program = compile_expression('duration(v) > duration("1h")', _TIME)
        assert program.execute({"v": datetime.timedelta(hours=2)}) is True


class TestScaloRsParity:
    """Expressions scalo-rs's cel 0.16.1 evaluates, which grippo's fallback runs the same way."""

    def test_an_ordering_with_nan_is_false(self):
        assert evaluate("double('NaN') < 1.0") is False

    @pytest.mark.parametrize(("data", "expected"), [({"_table": "t"}, True), ({}, False)], ids=["present", "absent"])
    def test_has_on_a_bare_name_tests_the_root_field(self, data, expected):
        assert evaluate("has(_table)", data) is expected

    def test_a_two_variable_comprehension_evaluates(self):
        profile = ProfileConfig(allow_iteration=True)
        assert compile_expression("{'a': 1}.all(k, v, v > 0)", profile).execute({}) is True

    def test_a_type_name_compares(self):
        assert evaluate("type(1) == int") is True
