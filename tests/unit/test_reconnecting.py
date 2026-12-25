"""Unit tests for scalo.resilience.ReconnectingResilience.

Uses an injectable fake clock so back-off never really sleeps and never races a
wall clock.
"""

from collections.abc import Callable, Mapping
from contextlib import suppress
from typing import Any

import pytest

from scalo.logger import logger
from scalo.resilience import (
    OutageState,
    ReconnectingResilience,
    ResilienceConfig,
    ServiceUnavailable,
)


class FakeClock:
    """Injectable clock: sleep advances a virtual monotonic clock."""

    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


def _build(clock, *, config=None, reconnect=None, on_connect_failure=None):
    return ReconnectingResilience(
        config or ResilienceConfig(wait_initial=0.5, wait_max=2.0, budget_seconds=10.0),
        name="Test",
        is_transient=lambda e: isinstance(e, ConnectionError),
        is_reconnectable=lambda e: isinstance(e, ConnectionError),
        reconnect=reconnect or (lambda: None),
        on_connect_failure=on_connect_failure,
        sleep=clock.sleep,
        now=clock.now,
    )


@pytest.fixture
def records():
    """Every record logged while the test runs."""
    seen: list[Mapping[str, Any]] = []
    sink_id = logger.add(lambda message: seen.append(message.record), level="DEBUG")
    yield seen
    logger.remove(sink_id)


def _logged(records: list[Mapping[str, Any]], message: str) -> Mapping[str, Any]:
    return next(record for record in records if record["message"] == message)


def _always_down(calls: list[int]):
    def op():
        calls.append(1)
        raise ConnectionError("down")

    return op


def test_a_zero_budget_reports_the_one_attempt_it_made(records):
    """No budget still makes the first call: the message and the log say one, not zero."""
    calls: list[int] = []
    r = _build(FakeClock(), config=ResilienceConfig(budget_seconds=0.0))

    with pytest.raises(ServiceUnavailable) as ei:
        r.run(_always_down(calls))

    assert len(calls) == 1
    assert str(ei.value) == "Test unreachable after 0s (1 attempt): down"
    logged = _logged(records, "Test unavailable after resilience budget exhausted")["extra"]
    assert (logged["attempts"], logged["error"]) == (1, "down")


def test_an_exhausted_budget_reports_every_attempt_it_made(records):
    """The first call and each retry inside the budget all count."""
    calls: list[int] = []
    r = _build(
        FakeClock(),
        config=ResilienceConfig(wait_initial=1.0, wait_max=1.0, budget_seconds=3.0),
    )

    with pytest.raises(ServiceUnavailable) as ei:
        r.run(_always_down(calls))

    # Waits of 1s +/-20% fit three or four retries into the 3s budget.
    attempts = len(calls)
    assert attempts in {4, 5}
    assert str(ei.value) == f"Test unreachable after 3s ({attempts} attempts): down"
    assert _logged(records, "Test unavailable after resilience budget exhausted")["extra"]["attempts"] == attempts


def test_a_recovery_reports_every_attempt_it_took(records):
    """Two failures then a success is three attempts."""
    calls: list[int] = []

    def op():
        calls.append(1)
        if len(calls) < 3:
            raise ConnectionError("down")
        return "ok"

    assert _build(FakeClock()).run(op) == "ok"
    assert len(calls) == 3
    assert _logged(records, "Test recovered")["extra"]["attempts"] == 3


DOWN = ("WARNING", "Test unavailable - backing off to retry")
GAVE_UP = ("ERROR", "Test unavailable after resilience budget exhausted")
RECOVERED = ("INFO", "Test recovered")


def _above_debug(records: list[Mapping[str, Any]]) -> list[tuple[str, str]]:
    return [(r["level"].name, r["message"]) for r in records if r["level"].name != "DEBUG"]


def _works() -> str:
    return "ok"


def _fails(text: str = "down", cause: Exception | None = None) -> Callable[[], str]:
    def op() -> str:
        raise ConnectionError(text) from cause

    return op


@pytest.mark.parametrize(
    ("ops", "expected"),
    [
        pytest.param([_works], [], id="never-down"),
        pytest.param(
            [*(_fails(f"port {n}") for n in range(20)), _works, _works], [DOWN, GAVE_UP, RECOVERED], id="text-differs"
        ),
        pytest.param(
            [_fails(cause=OSError()), _fails(cause=TimeoutError()), _fails(cause=OSError()), _works],
            [DOWN, GAVE_UP, GAVE_UP, RECOVERED],
            id="a-new-cause-then-the-first-again",
        ),
        pytest.param([_fails(), _works] * 2, [DOWN, GAVE_UP, RECOVERED] * 2, id="two-outages"),
    ],
)
def test_an_outage_is_logged_once_however_many_calls_give_up(records, ops, expected):
    r = _build(FakeClock(), config=ResilienceConfig(budget_seconds=0.0))
    for op in ops:
        with suppress(ServiceUnavailable):
            r.run(op)

    assert _above_debug(records) == expected
    # Every call that gave up still has a line, at debug once the outage has been logged.
    assert sum(record["message"] == GAVE_UP[1] for record in records) == len([op for op in ops if op is not _works])


def _hook_raises() -> bool:
    raise RuntimeError("the control plane is down")


@pytest.mark.parametrize(
    ("hook", "expected"),
    [
        pytest.param(
            lambda: True, [("INFO", "Test warming up (auto-wake fired) - waiting, not dead"), GAVE_UP], id="wakes"
        ),
        pytest.param(_hook_raises, [("WARNING", "Test warm-up hook failed"), DOWN, GAVE_UP], id="raises"),
    ],
)
def test_a_warm_up_hook_is_logged_once_an_outage(records, hook, expected):
    config = ResilienceConfig(budget_seconds=0.0, waking_budget_seconds=0.0)
    r = _build(FakeClock(), config=config, on_connect_failure=hook)
    for _ in range(5):
        with pytest.raises(ServiceUnavailable):
            r.run(_fails())

    assert _above_debug(records) == expected


def test_a_call_begun_before_the_outage_does_not_log_its_end(records):
    r = _build(FakeClock(), config=ResilienceConfig(budget_seconds=0.0))

    def outlives_a_failure() -> str:
        with pytest.raises(ServiceUnavailable):
            r.run(_fails())
        return "ok"

    r.run(outlives_a_failure)
    assert _above_debug(records) == [DOWN, GAVE_UP]

    r.run(_works)
    assert _above_debug(records) == [DOWN, GAVE_UP, RECOVERED]


def test_a_call_that_outlives_a_peers_recovery_reopens_no_outage(records):
    r = _build(FakeClock(), config=ResilienceConfig(budget_seconds=0.0))

    def fails_after_a_peer_succeeds() -> str:
        r.run(_works)
        return _fails()()

    for _ in range(2):
        with pytest.raises(ServiceUnavailable):
            r.run(fails_after_a_peer_succeeds)
    r.run(_works)
    # Each caller got an error, so the log has it. No outage opened, so none is reported as over.
    assert _above_debug(records) == [GAVE_UP, GAVE_UP]


def test_success_first_try_is_healthy():
    r = _build(FakeClock())
    assert r.run(lambda: 42) == 42
    assert r.state is OutageState.HEALTHY
    assert r.healthy


def test_non_transient_error_reraises_immediately():
    r = _build(FakeClock())

    def op():
        raise ValueError("logic error, not a connection outage")

    with pytest.raises(ValueError):
        r.run(op)
    assert r.state is OutageState.HEALTHY  # untouched by a non-transient error


def test_transient_outage_reconnects_and_recovers():
    clock = FakeClock()
    counts = {"op": 0, "reconnect": 0}

    def op():
        counts["op"] += 1
        if counts["op"] < 3:
            raise ConnectionError("down")
        return "ok"

    def reconnect():
        counts["reconnect"] += 1

    r = _build(clock, reconnect=reconnect)
    assert r.run(op) == "ok"
    assert counts["op"] == 3
    assert counts["reconnect"] == 2  # pool rebuilt before each retry
    assert r.state is OutageState.HEALTHY


def test_budget_exhausted_raises_unavailable_and_marks_dead():
    r = _build(
        FakeClock(),
        config=ResilienceConfig(wait_initial=1.0, wait_max=1.0, budget_seconds=3.0),
    )

    def always_down():
        raise ConnectionError("down")

    with pytest.raises(ServiceUnavailable) as ei:
        r.run(always_down)
    assert ei.value.waking is False
    assert r.state is OutageState.DEAD


def test_warm_up_hook_flags_waking_and_extends_budget():
    clock = FakeClock()
    cfg = ResilienceConfig(wait_initial=1.0, wait_max=1.0, budget_seconds=2.0, waking_budget_seconds=6.0)

    def op():
        # keeps failing until t >= 4.0: past the 2s plain budget, inside the 6s
        # waking budget - so it only survives BECAUSE the wake extended the budget.
        if clock.now() < 4.0:
            raise ConnectionError("cold start")
        return "warm"

    r = _build(clock, config=cfg, on_connect_failure=lambda: True)
    assert r.run(op) == "warm"


def test_disabled_config_passes_through_raw():
    r = _build(FakeClock(), config=ResilienceConfig(enabled=False))

    def op():
        raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        r.run(op)  # disabled: no retry, the raw error surfaces


def test_retry_waits_are_spread_around_the_nominal_delay():
    clock = FakeClock()
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock.sleep(seconds)

    r = _build(clock, config=ResilienceConfig(wait_initial=1.0, wait_max=1.0, budget_seconds=60.0))
    r._sleep = sleep
    with pytest.raises(ServiceUnavailable):
        r.run(_always_down([]))
    assert all(0.8 <= wait <= 1.2 for wait in slept[:-1])
    assert len({round(wait, 6) for wait in slept}) > 1


@pytest.mark.parametrize(("peer_recovers", "state"), [(False, OutageState.DEAD), (True, OutageState.HEALTHY)])
def test_giving_up_leaves_a_peers_later_recovery_standing(peer_recovers, state):
    """The caller's last attempt starts, a peer's call succeeds, and then the attempt fails."""
    r = _build(FakeClock(), config=ResilienceConfig(wait_initial=1.0, wait_max=1.0, budget_seconds=3.0))

    def op():
        if peer_recovers:
            r.run(lambda: "ok")
        raise ConnectionError("down")

    with pytest.raises(ServiceUnavailable):
        r.run(op)

    assert r.state == state
