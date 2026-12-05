#  Project:   scalo
#  File:      tests/unit/test_grippo_panic.py
#  Purpose:   A grippo panic becomes an Exception, and nothing else is caught
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Tests for :mod:`scalo._grippo`."""

import grippo
import pytest
from common.grippo_panics import PanicError, PanicsOnBuild, PanicsOnScrub

from scalo._grippo import GrippoPanic, is_panic, panics_as_errors
from scalo.logger.filters import credential_scrubber
from scalo.logger.logger import span
from scalo.logger.scrub import ScrubConfig, SecretsConfig
from scalo.logger.scrub.chain import LayeredScrubber
from scalo.rules import _compiler
from scalo.rules._fields import MISSING

_Lookalike = type("PanicError", (Exception,), {"__module__": "elsewhere"})


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        pytest.param(PanicError("x"), True, id="grippo-panic"),
        pytest.param(_Lookalike("x"), False, id="same-name-other-module"),
        pytest.param(grippo.Refusal("x", (0, 1), "refused"), False, id="refusal"),
        pytest.param(ValueError("x"), False, id="exception"),
        pytest.param(KeyboardInterrupt(), False, id="keyboard-interrupt"),
    ],
)
def test_is_panic(exc, expected):
    assert is_panic(exc) is expected


@pytest.mark.parametrize(
    ("text", "lowered"),
    [
        pytest.param('a == "b"', True, id="lowers"),
        pytest.param("a.exists(x, x > 1)", False, id="refused-macro"),
        pytest.param("a ==", False, id="malformed"),
    ],
)
def test_lowered_returns_a_program_or_none_on_refusal(text, lowered):
    assert (_compiler._lowered(text, allow_regex=False) is not None) is lowered


def test_a_panic_becomes_grippo_panic_chained_to_it():
    panic = PanicError("index out of bounds")
    with pytest.raises(GrippoPanic, match="index out of bounds") as caught, panics_as_errors():
        raise panic
    assert caught.value.__cause__ is panic
    assert isinstance(caught.value, Exception)


@pytest.mark.parametrize("exc", [KeyboardInterrupt(), SystemExit(1), ValueError("x"), _Lookalike("x")])
def test_everything_else_passes_through_unchanged(exc):
    with pytest.raises(type(exc)) as caught, panics_as_errors():
        raise exc
    assert caught.value is exc


def _scrub_value(scrubber: LayeredScrubber) -> object:
    return scrubber.scrub_value({"a": "b"}, max_depth=4, max_strings=8)


def _open_span() -> None:
    pytest.importorskip("opentelemetry")
    with span("batch", rows=1):
        pass


@pytest.mark.parametrize(
    ("stand_in", "call"),
    [
        pytest.param(PanicsOnBuild, lambda: LayeredScrubber().scrub("text"), id="layered-scrub-build"),
        pytest.param(PanicsOnBuild, lambda: _scrub_value(LayeredScrubber()), id="layered-scrub-value-build"),
        pytest.param(
            PanicsOnBuild,
            lambda: LayeredScrubber(ScrubConfig(secrets=SecretsConfig(exclude_rules=frozenset({"aws-access-token"})))),
            id="exclude-rules-check-build",
        ),
        pytest.param(PanicsOnBuild, lambda: credential_scrubber(frozenset({"pin"})), id="credential-scrubber-build"),
        pytest.param(PanicsOnScrub, _open_span, id="otel-span-scrub"),
    ],
)
def test_a_grippo_panic_outside_a_logged_scrub_becomes_grippo_panic(monkeypatch, stand_in, call):
    monkeypatch.setattr(grippo, "Scrubber", stand_in)
    credential_scrubber.cache_clear()
    try:
        with pytest.raises(GrippoPanic):
            call()
    finally:
        credential_scrubber.cache_clear()


def test_a_rules_regex_test_turns_a_panic_into_grippo_panic():
    class _PanickingMatcher:
        def is_match(self, text: str) -> bool:
            raise PanicError("regex")

    test = _compiler._regex_test(_PanickingMatcher())  # ty: ignore[invalid-argument-type]  # stands in for a grippo.StrMatcher
    assert test(MISSING) is False
    with pytest.raises(GrippoPanic):
        test("text")
