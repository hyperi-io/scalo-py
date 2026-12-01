#  Project:   scalo
#  File:      tests/unit/test_grippo_panic.py
#  Purpose:   A grippo panic becomes an Exception, and nothing else is caught
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Tests for :mod:`scalo._grippo`."""

import pytest

from scalo._grippo import GrippoPanic, is_panic, panics_as_errors
from scalo.rules._fields import MISSING

_PanicException = type("PanicException", (BaseException,), {"__module__": "pyo3_runtime"})
_Lookalike = type("PanicException", (BaseException,), {"__module__": "elsewhere"})


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        pytest.param(_PanicException("x"), True, id="pyo3-panic"),
        pytest.param(_Lookalike("x"), False, id="same-name-other-module"),
        pytest.param(ValueError("x"), False, id="exception"),
        pytest.param(KeyboardInterrupt(), False, id="keyboard-interrupt"),
    ],
)
def test_is_panic(exc, expected):
    assert is_panic(exc) is expected


def test_a_panic_becomes_grippo_panic_chained_to_it():
    panic = _PanicException("index out of bounds")
    with pytest.raises(GrippoPanic, match="index out of bounds") as caught, panics_as_errors():
        raise panic
    assert caught.value.__cause__ is panic
    assert isinstance(caught.value, Exception)


@pytest.mark.parametrize("exc", [KeyboardInterrupt(), SystemExit(1), ValueError("x"), _Lookalike("x")])
def test_everything_else_passes_through_unchanged(exc):
    with pytest.raises(type(exc)) as caught, panics_as_errors():
        raise exc
    assert caught.value is exc


def test_a_rules_regex_test_turns_a_panic_into_grippo_panic():
    from scalo.rules import _compiler

    class _PanickingMatcher:
        def is_match(self, text: str) -> bool:
            raise _PanicException("regex")

    test = _compiler._regex_test(_PanickingMatcher())  # ty: ignore[invalid-argument-type]  # stands in for a grippo.StrMatcher
    assert test(MISSING) is False
    with pytest.raises(GrippoPanic):
        test("text")
