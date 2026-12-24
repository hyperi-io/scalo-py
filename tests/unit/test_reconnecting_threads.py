#  Project:   scalo
#  File:      tests/unit/test_reconnecting_threads.py
#  Purpose:   Threads sharing one ReconnectingResilience against a server that drops connections
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""One ReconnectingResilience shared by threads, over one pooled connection to a real socket server."""

import socket
import threading
import time
from collections.abc import Callable, Iterator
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

CALLERS = 5


class _RateLimited(Exception):
    """The server answered, and asked the caller to wait."""


class _Died(BaseException):
    """Derives as a cancel or an exit does, past every ``except Exception``."""


class _Dependency:
    """A line server that answers ``ok``, and can drop every connection as a stopped service does."""

    def __init__(self) -> None:
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self._up = True
        self._lock = threading.Lock()
        self._accepted: list[socket.socket] = []
        self.rate_limit_then_drop = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            with self._lock:
                if not self._up:
                    conn.close()
                    continue
                self._accepted.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        with suppress(OSError):
            while conn.recv(64):
                with self._lock:
                    limited, self.rate_limit_then_drop = self.rate_limit_then_drop, False
                conn.sendall(b"slow down\n" if limited else b"ok\n")
                if limited:
                    conn.shutdown(socket.SHUT_RDWR)
                    return

    def stop_service(self) -> None:
        with self._lock:
            self._up = False
            dropped, self._accepted = self._accepted, []
        for conn in dropped:
            with suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
            conn.close()

    def start_service(self) -> None:
        with self._lock:
            self._up = True

    def start_service_after(self, seconds: float) -> None:
        timer = threading.Timer(seconds, self.start_service)
        timer.daemon = True
        timer.start()

    def close(self) -> None:
        self.stop_service()
        self._listener.close()


class _Pooled:
    """The one connection every caller shares, kept until :meth:`reconnect` drops it."""

    def __init__(self, port: int) -> None:
        self._port = port
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self.reconnects = 0

    def query(self) -> str:
        with self._lock:
            try:
                if self._sock is None:
                    self._sock = socket.create_connection(("127.0.0.1", self._port), timeout=5)
                self._sock.sendall(b"q\n")
                answer = self._sock.recv(64)
            except OSError as e:
                raise ConnectionError("dropped") from e
        if not answer:
            raise ConnectionError("dropped")
        if answer == b"slow down\n":
            raise _RateLimited
        return answer.decode().strip()

    def reconnect(self) -> None:
        with self._lock:
            self.reconnects += 1
            if self._sock is not None:
                self._sock.close()
            self._sock = None


@pytest.fixture
def dependency() -> Iterator[_Dependency]:
    server = _Dependency()
    yield server
    server.close()


@pytest.fixture
def pool(dependency) -> Iterator[_Pooled]:
    """A pooled client that has already connected."""
    pooled = _Pooled(dependency.port)
    assert pooled.query() == "ok"
    yield pooled
    pooled.reconnect()


def _engine(
    pool: _Pooled,
    *,
    budget: float = 5.0,
    waking_budget: float = 10.0,
    wait: float = 0.2,
    reconnect: Callable[[], None] | None = None,
    on_connect_failure: Callable[[], bool] | None = None,
    is_reconnectable: Callable[[Exception], bool] = lambda e: isinstance(e, ConnectionError),
) -> ReconnectingResilience:
    return ReconnectingResilience(
        ResilienceConfig(wait_initial=wait, wait_max=wait, budget_seconds=budget, waking_budget_seconds=waking_budget),
        name="Test",
        is_transient=lambda e: isinstance(e, ConnectionError | _RateLimited),
        is_reconnectable=is_reconnectable,
        reconnect=reconnect or pool.reconnect,
        on_connect_failure=on_connect_failure,
    )


class _Callers:
    """Threads calling at once, each keeping what its call returned or raised."""

    def __init__(self, call: Callable[[], Any], count: int = CALLERS) -> None:
        self.outcomes: list[Any] = []
        barrier = threading.Barrier(count)

        def work() -> None:
            barrier.wait(5)
            try:
                self.outcomes.append(call())
            except BaseException as e:
                self.outcomes.append(e)

        self.threads = [threading.Thread(target=work, daemon=True) for _ in range(count)]
        for thread in self.threads:
            thread.start()

    def join(self, timeout: float = 15.0) -> list[Any]:
        deadline = time.monotonic() + timeout
        for thread in self.threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        assert not [t for t in self.threads if t.is_alive()], f"callers left waiting, answered: {self.outcomes}"
        return self.outcomes


def _kinds(outcomes: list[Any]) -> list[str]:
    return sorted(o if isinstance(o, str) else type(o).__name__ for o in outcomes)


def _until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "the condition never held"
        time.sleep(0.005)


def test_one_wake_and_one_reconnect_serve_every_caller_of_an_outage(dependency, pool):
    wakes: list[int] = []

    def wake() -> bool:
        wakes.append(1)
        time.sleep(0.02)
        dependency.start_service()
        return True

    engine = _engine(pool, on_connect_failure=wake)
    for outage in (1, 2):
        dependency.stop_service()

        outcomes = _Callers(lambda: engine.run(pool.query)).join()

        assert outcomes == ["ok"] * CALLERS
        assert (len(wakes), pool.reconnects) == (outage, outage)
        assert engine.state is OutageState.HEALTHY


def test_callers_sharing_an_outage_log_it_once(dependency, pool):
    seen: list[str] = []
    sink = logger.add(lambda message: seen.append(message.record["message"]), level="INFO")
    engine = _engine(pool)
    dependency.stop_service()
    dependency.start_service_after(0.05)
    try:
        assert _Callers(lambda: engine.run(pool.query)).join() == ["ok"] * CALLERS
    finally:
        logger.remove(sink)

    assert seen == ["Test unavailable - backing off to retry", "Test recovered"]


@pytest.mark.parametrize("hook_takes", [0.0, 0.8], ids=["answers-at-once", "slower-than-the-plain-budget"])
def test_every_caller_waiting_on_a_cold_start_gets_its_budget(dependency, pool, hook_takes):
    wakes: list[int] = []

    def wake() -> bool:
        """Answer as a cloud hook does: True for the call that starts the service, False once it is starting."""
        wakes.append(1)
        if len(wakes) > 1:
            return False
        dependency.start_service_after(1.2)
        time.sleep(hook_takes)
        return True

    engine = _engine(pool, budget=0.4, wait=0.1, on_connect_failure=wake)
    dependency.stop_service()

    early = _Callers(lambda: engine.run(pool.query))
    _until(lambda: len(wakes) == 1)
    time.sleep(0.1)
    late = _Callers(lambda: engine.run(pool.query), count=1)

    assert early.join() == ["ok"] * CALLERS
    assert late.join() == ["ok"]
    assert len(wakes) == 1


@pytest.mark.parametrize(
    ("error", "outcomes", "wakes_expected"),
    [(RuntimeError, ["ok"] * 5, 1), (_Died, ["_Died", "ok", "ok", "ok", "ok"], 2)],
    ids=["raises", "dies"],
)
def test_a_failing_wake_hook_leaves_nobody_waiting(dependency, pool, error, outcomes, wakes_expected):
    wakes: list[int] = []

    def wake() -> bool:
        wakes.append(1)
        time.sleep(0.3)
        if len(wakes) == 1:
            raise error("the control plane is down")
        return False

    engine = _engine(pool, budget=8.0, on_connect_failure=wake)
    dependency.stop_service()
    dependency.start_service_after(1.0)

    assert _kinds(_Callers(lambda: engine.run(pool.query)).join()) == sorted(outcomes)
    assert len(wakes) == wakes_expected


@pytest.mark.parametrize(
    ("error", "outcomes"),
    [
        (ConnectionError, ["ok"] * 5),
        (ValueError, ["ValueError", "ok", "ok", "ok", "ok"]),
        (_Died, ["_Died", "ok", "ok", "ok", "ok"]),
    ],
    ids=["transient", "not-transient", "base-exception"],
)
def test_a_waiter_reconnects_when_the_caller_reconnecting_fails(dependency, pool, error, outcomes):
    attempts: list[int] = []

    def reconnect() -> None:
        attempts.append(1)
        if len(attempts) == 1:
            time.sleep(0.3)  # long enough for the other callers to be waiting on this one
            raise error("reconnect failed")
        pool.reconnect()

    engine = _engine(pool, reconnect=reconnect)
    dependency.stop_service()
    dependency.start_service_after(0.05)

    assert _kinds(_Callers(lambda: engine.run(pool.query)).join()) == sorted(outcomes)
    assert (len(attempts), pool.reconnects) == (2, 1)


def test_a_waiter_ends_at_its_own_budget_while_another_caller_reconnects(dependency, pool):
    release = threading.Event()
    attempts: list[int] = []

    def reconnect() -> None:
        attempts.append(1)
        release.wait(10)
        pool.reconnect()

    engine = _engine(pool, budget=0.6, reconnect=reconnect)
    dependency.stop_service()
    dependency.start_service_after(0.05)

    callers = _Callers(lambda: engine.run(pool.query))
    try:
        _until(lambda: len(callers.outcomes) == CALLERS - 1)
        ended_while_held = _kinds(callers.outcomes)
    finally:
        release.set()

    assert ended_while_held == ["ServiceUnavailable"] * (CALLERS - 1)
    assert len(attempts) == 1
    assert "ok" in callers.join()


def test_a_rate_limit_then_a_dropped_connection_reconnects(dependency, pool):
    engine = _engine(pool, budget=3.0, wait=0.05)
    dependency.rate_limit_then_drop = True

    assert engine.run(pool.query) == "ok"
    assert pool.reconnects == 1


def test_a_classifier_that_never_reconnects_is_never_overruled(dependency, pool):
    wakes: list[int] = []
    engine = _engine(
        pool,
        budget=0.5,
        wait=0.05,
        is_reconnectable=lambda _e: False,
        on_connect_failure=lambda: wakes.append(1) is None,
    )
    dependency.stop_service()

    outcomes = _Callers(lambda: engine.run(pool.query)).join()

    assert _kinds(outcomes) == ["ServiceUnavailable"] * CALLERS
    assert (wakes, pool.reconnects) == ([], 0)


def test_the_hook_is_asked_again_once_a_caller_gives_up_with_others_waiting(dependency, pool):
    wakes: list[int] = []

    def wake() -> bool:
        wakes.append(1)
        if len(wakes) == 1:
            return False  # not stopped yet, so there is nothing to start
        dependency.start_service()
        return True

    engine = _engine(pool, budget=1.0, wait=0.1, on_connect_failure=wake)
    dependency.stop_service()

    first = _Callers(lambda: engine.run(pool.query), count=1)
    time.sleep(0.6)
    second = _Callers(lambda: engine.run(pool.query), count=1)

    assert _kinds(first.join()) == ["ServiceUnavailable"]
    assert second.join() == ["ok"]
    assert len(wakes) == 2


@pytest.mark.parametrize("held", ["reconnect", "wake"])
def test_a_running_hook_holds_up_no_healthy_call(dependency, pool, held):
    entered, release = threading.Event(), threading.Event()

    def hold() -> None:
        entered.set()
        release.wait(10)

    def reconnect() -> None:
        if held == "reconnect":
            hold()
        pool.reconnect()

    def wake() -> bool:
        if held == "wake":
            hold()
        return False

    engine = _engine(pool, reconnect=reconnect, on_connect_failure=wake)
    dependency.stop_service()
    dependency.start_service_after(0.05)
    caller = _Callers(lambda: engine.run(pool.query), count=1)
    try:
        assert entered.wait(5)
        healthy = _Callers(lambda: (engine.run(lambda: "ok"), engine.healthy), count=1).join(timeout=2)
    finally:
        release.set()

    assert healthy == [("ok", True)]
    assert caller.join() == ["ok"]


def test_a_hook_answering_after_another_caller_recovered_leaves_the_state_healthy(dependency, pool):
    entered, release = threading.Event(), threading.Event()
    calls: list[int] = []

    def wake() -> bool:
        entered.set()
        release.wait(10)
        return True

    def drops_then_rejects() -> str:
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("dropped")
        raise ValueError("a bad query")

    engine = _engine(pool, on_connect_failure=wake)
    dependency.stop_service()
    dependency.start_service_after(0.05)
    waker = _Callers(lambda: engine.run(drops_then_rejects), count=1)
    try:
        assert entered.wait(5)
        other = _Callers(lambda: engine.run(pool.query), count=1).join()
    finally:
        release.set()

    assert other == ["ok"]
    assert _kinds(waker.join()) == ["ValueError"]
    assert engine.state is OutageState.HEALTHY


@pytest.mark.parametrize("hook", ["reconnect", "wake"])
def test_a_hook_that_calls_run_does_not_wait_for_itself(dependency, pool, hook):
    inner: list[str] = []
    engine: ReconnectingResilience

    def flaky() -> str:
        inner.append("call")
        if len(inner) == 1:
            raise ConnectionError("dropped")
        return "ok"

    def reconnect() -> None:
        if hook == "reconnect" and not inner:
            assert engine.run(flaky) == "ok"
        pool.reconnect()

    def wake() -> bool:
        if hook == "wake" and not inner:
            assert engine.run(flaky) == "ok"
        return False

    engine = _engine(pool, budget=3.0, reconnect=reconnect, on_connect_failure=wake)
    dependency.stop_service()
    dependency.start_service_after(0.05)

    assert _Callers(lambda: engine.run(pool.query), count=1).join(timeout=5) == ["ok"]
    assert len(inner) == 2
