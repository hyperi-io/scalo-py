#  Project:   scalo
#  File:      tests/unit/test_grippo_panic.py
#  Purpose:   A grippo panic reaches the caller as grippo.PanicError, an Exception
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""A Rust panic inside grippo raises ``grippo.PanicError``, which an ``except Exception`` guard catches."""

import grippo
import pytest
from common.grippo_panics import PanicError, PanicsOnBuild, RulesPanicOnScrub, clear_credential_caches

from scalo.logger.filters import credential_scrubber
from scalo.logger.logger import span
from scalo.logger.scrub import ScrubConfig, SecretsConfig
from scalo.logger.scrub.chain import LayeredScrubber
from scalo.rules import RuleSet, _compiler
from scalo.rules._fields import MISSING


def test_a_panic_is_an_exception():
    assert issubclass(grippo.PanicError, Exception)
    assert issubclass(grippo.PanicError, grippo.GrippoError)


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


def _scrub_value(scrubber: LayeredScrubber) -> object:
    return scrubber.scrub_value({"a": "b"}, max_depth=4, max_strings=8)


def _open_span() -> None:
    pytest.importorskip("opentelemetry")
    with span("batch", rows=1):
        pass


@pytest.mark.parametrize(
    ("name", "stand_in", "call"),
    [
        pytest.param("ScrubRules", PanicsOnBuild, lambda: LayeredScrubber().scrub("text"), id="layered-scrub-build"),
        pytest.param(
            "ScrubRules", PanicsOnBuild, lambda: _scrub_value(LayeredScrubber()), id="layered-scrub-value-build"
        ),
        pytest.param(
            "known_rules",
            PanicsOnBuild,
            lambda: LayeredScrubber(ScrubConfig(secrets=SecretsConfig(exclude_rules=frozenset({"aws-access-token"})))),
            id="exclude-rules-check",
        ),
        pytest.param(
            "ScrubRules", PanicsOnBuild, lambda: credential_scrubber(frozenset({"pin"})), id="credential-scrubber-build"
        ),
        pytest.param("ScrubRules", RulesPanicOnScrub, _open_span, id="otel-span-scrub"),
    ],
)
def test_a_grippo_panic_outside_a_logged_scrub_reaches_the_caller(monkeypatch, name, stand_in, call):
    monkeypatch.setattr(grippo, name, stand_in)
    clear_credential_caches()
    try:
        with pytest.raises(PanicError):
            call()
    finally:
        clear_credential_caches()


def test_a_rules_regex_test_passes_a_panic_on():
    class _PanickingMatcher:
        def is_match(self, text: str) -> bool:
            raise PanicError("regex")

    test = _compiler._regex_test(_PanickingMatcher())  # ty: ignore[invalid-argument-type]  # stands in for a grippo.StrMatcher
    assert test(MISSING) is False
    with pytest.raises(PanicError):
        test("text")


@pytest.mark.parametrize(("row_panics", "fired"), [(True, None), (False, "hit")], ids=["row-panics", "row-holds"])
def test_a_panic_in_a_when_set_reruns_its_rows_one_at_a_time(row_panics, fired):
    class _PanickingSet:
        def matching(self, record: str) -> list[int]:
            raise PanicError("eval")

    class _PanickingProgram:
        def matches(self, record: str) -> bool:
            raise PanicError("eval")

    config = {"targets": ["_source"], "rules": [{"id": "r", "when": 'x == "a"', "set": {"_source": {"value": "hit"}}}]}
    rules = RuleSet.compile(config)
    object.__setattr__(rules._set.lowered[0].groups[0], "programs", _PanickingSet())
    if row_panics:
        object.__setattr__(rules._set.rules[0].condition, "program", _PanickingProgram())

    assert rules.evaluate({"x": "a"}).value("_source") == fired
