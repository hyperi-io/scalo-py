#  Project:   scalo
#  File:      tests/unit/test_concurrency.py
#  Purpose:   Unit tests for scalo.concurrency
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Tests for the four async primitives."""

import asyncio
import threading
import time

import anyio
import pytest

from scalo.concurrency import (
    Bulkhead,
    gather_with_timeouts,
    make_async,
    run_blocking,
)

# ---------------------------------------------------------------------------
# run_blocking
# ---------------------------------------------------------------------------


class TestRunBlocking:
    async def test_returns_value(self):
        def sync_compute() -> int:
            return 42

        result = await run_blocking(sync_compute)
        assert result == 42

    async def test_passes_positional_args(self):
        def add(a: int, b: int) -> int:
            return a + b

        result = await run_blocking(add, 2, 3)
        assert result == 5

    async def test_passes_keyword_args(self):
        def greet(name: str, greeting: str = "hi") -> str:
            return f"{greeting} {name}"

        result = await run_blocking(greet, "alice", greeting="hello")
        assert result == "hello alice"

    async def test_runs_on_worker_thread(self):
        main_thread = threading.get_ident()

        def get_thread_id() -> int:
            return threading.get_ident()

        worker_thread = await run_blocking(get_thread_id)
        assert worker_thread != main_thread

    async def test_propagates_exception(self):
        def boom() -> None:
            raise ValueError("kaboom")

        with pytest.raises(ValueError, match="kaboom"):
            await run_blocking(boom)

    async def test_event_loop_not_blocked(self):
        """The event loop keeps spinning while a sync fn sleeps in a thread."""
        # Start a 100ms sync sleep on a worker thread
        # During that time, an asyncio.sleep(50ms) on the event loop should complete
        ticks = []

        async def ticker() -> None:
            for _ in range(3):
                ticks.append(time.monotonic())
                await asyncio.sleep(0.03)

        async def slow_blocking() -> str:
            await run_blocking(time.sleep, 0.1)
            return "done"

        ticker_task = asyncio.create_task(ticker())
        result = await slow_blocking()
        await ticker_task

        assert result == "done"
        # Event loop kept making progress -- at least 2 ticks fired during the blocking sleep
        assert len(ticks) == 3


async def _until(event: threading.Event) -> None:
    """Wait for a thread event without blocking the loop, bounded at 5s."""
    assert await asyncio.wait_for(asyncio.to_thread(event.wait, 5), timeout=6)


class TestRunBlockingNativeCancel:
    async def test_waits_for_thread_then_raises(self):
        started, release, ended = (threading.Event() for _ in range(3))

        def work() -> str:
            started.set()
            release.wait(5)
            ended.set()
            return "x"

        task = asyncio.create_task(run_blocking(work))
        await _until(started)
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=0.2)
        assert not done
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert ended.is_set()
        assert task.cancelled()

    async def test_repeated_cancel_still_waits(self):
        started, release = threading.Event(), threading.Event()

        def work() -> None:
            started.set()
            release.wait(5)

        task = asyncio.create_task(run_blocking(work))
        await _until(started)
        for _ in range(3):
            task.cancel()
            done, _ = await asyncio.wait({task}, timeout=0.05)
            assert not done
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)

    async def test_abandon_on_cancel_returns_at_once(self):
        started, release = threading.Event(), threading.Event()

        def work() -> None:
            started.set()
            release.wait(5)

        task = asyncio.create_task(run_blocking(work, abandon_on_cancel=True))
        await _until(started)
        task.cancel()
        try:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2)
        finally:
            release.set()

    async def test_error_in_cancelled_call_is_not_left_unretrieved(self):
        started, release = threading.Event(), threading.Event()

        def work() -> None:
            started.set()
            release.wait(5)
            raise ValueError("late failure")

        task = asyncio.create_task(run_blocking(work))
        await _until(started)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)

    async def test_bulkhead_keeps_permit_until_thread_ends(self):
        bulkhead = Bulkhead("native-cancel", limit=1)
        started, release = threading.Event(), threading.Event()

        def work() -> None:
            started.set()
            release.wait(5)

        async def guarded() -> None:
            async with bulkhead:
                await run_blocking(work)

        first = asyncio.create_task(guarded())
        await _until(started)
        first.cancel()
        second_entered = asyncio.Event()

        async def second() -> None:
            async with bulkhead:
                second_entered.set()

        second_task = asyncio.create_task(second())
        await asyncio.sleep(0.1)
        assert not second_entered.is_set()
        release.set()
        await asyncio.wait_for(second_task, timeout=5)
        assert second_entered.is_set()
        with pytest.raises(asyncio.CancelledError):
            await first


class TestCancelScope:
    async def test_waiting_out_the_thread_does_not_spin(self):
        cpu = time.process_time()
        with anyio.move_on_after(0.05) as scope:
            await run_blocking(time.sleep, 0.8)
        assert scope.cancelled_caught
        assert time.process_time() - cpu < 0.3

    async def test_a_cancelled_scope_still_waits_for_the_thread(self):
        ended = threading.Event()

        def work() -> None:
            time.sleep(0.2)
            ended.set()

        with anyio.move_on_after(0.02) as scope:
            await run_blocking(work)
        assert scope.cancelled_caught
        assert ended.is_set()


# ---------------------------------------------------------------------------
# make_async
# ---------------------------------------------------------------------------


class _Provider:
    """Sample dual-API provider used by make_async tests."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def get_sync(self, path: str) -> str:
        self.calls.append(path)
        return f"value@{path}"

    def fail_sync(self, msg: str) -> None:
        raise RuntimeError(msg)


class TestMakeAsync:
    async def test_wraps_sync_method(self):
        provider = _Provider()
        get_async = make_async(provider.get_sync)

        result = await get_async("foo")
        assert result == "value@foo"
        assert provider.calls == ["foo"]

    async def test_runs_on_worker_thread(self):
        main_thread = threading.get_ident()

        def get_thread() -> int:
            return threading.get_ident()

        get_thread_async = make_async(get_thread)
        worker_thread = await get_thread_async()
        assert worker_thread != main_thread

    async def test_propagates_exception(self):
        provider = _Provider()
        fail_async = make_async(provider.fail_sync)

        with pytest.raises(RuntimeError, match="boom"):
            await fail_async("boom")

    async def test_class_level_binding(self):
        """The intended pattern: bind X_async = make_async(X_sync) at class level."""

        class MyProvider:
            def get_sync(self, path: str) -> str:
                return f"got {path}"

            get_async = make_async(get_sync)

        p = MyProvider()
        # ty types a Callable class attribute as unbound, but the async def wrapper binds `self` at runtime.
        result = await p.get_async("x")  # ty: ignore[missing-argument, invalid-argument-type]
        assert result == "got x"

    async def test_a_native_cancel_waits_for_the_thread(self):
        started, release, ended = (threading.Event() for _ in range(3))

        def work() -> None:
            started.set()
            release.wait(5)
            ended.set()

        task = asyncio.create_task(make_async(work)())
        await _until(started)
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=0.2)
        assert not done
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert ended.is_set()

    async def test_the_wrapped_functions_own_keywords_reach_it(self):
        def call(limiter: str, abandon_on_cancel: int = 0) -> tuple[str, int]:
            return limiter, abandon_on_cancel

        assert await make_async(call)(limiter="x", abandon_on_cancel=2) == ("x", 2)


# ---------------------------------------------------------------------------
# Bulkhead
# ---------------------------------------------------------------------------


class TestBulkhead:
    def test_rejects_zero_limit(self):
        with pytest.raises(ValueError, match=">= 1"):
            Bulkhead("test", limit=0)

    def test_rejects_negative_limit(self):
        with pytest.raises(ValueError, match=">= 1"):
            Bulkhead("test", limit=-5)

    def test_repr(self):
        b = Bulkhead("aws-secrets", limit=10)
        assert repr(b) == "Bulkhead(name='aws-secrets', limit=10)"
        assert b.name == "aws-secrets"
        assert b.limit == 10

    async def test_single_use(self):
        bulkhead = Bulkhead("test", limit=1)
        async with bulkhead:
            assert True  # acquired

    async def test_enforces_limit(self):
        """With limit=2, three concurrent tasks: at most 2 run at once."""
        bulkhead = Bulkhead("test", limit=2)
        in_flight = 0
        max_in_flight = 0
        lock = asyncio.Lock()

        async def worker() -> None:
            nonlocal in_flight, max_in_flight
            async with bulkhead:
                async with lock:
                    in_flight += 1
                    max_in_flight = max(max_in_flight, in_flight)
                await asyncio.sleep(0.02)
                async with lock:
                    in_flight -= 1

        await asyncio.gather(*(worker() for _ in range(5)))
        assert max_in_flight == 2

    async def test_releases_on_exception(self):
        """If the protected code raises, the slot is still released."""
        bulkhead = Bulkhead("test", limit=1)

        with pytest.raises(RuntimeError):
            async with bulkhead:
                raise RuntimeError("oops")

        # Slot should be free -- second acquire returns immediately
        async with asyncio.timeout(0.05):
            async with bulkhead:
                pass


# ---------------------------------------------------------------------------
# gather_with_timeouts
# ---------------------------------------------------------------------------


class TestGatherWithTimeouts:
    async def test_returns_results_in_dict(self):
        async def make(value):
            async def fn():
                return value

            return fn

        results = await gather_with_timeouts(
            {
                "a": await make(1),
                "b": await make(2),
                "c": await make(3),
            },
            per_task_timeout=1.0,
        )

        assert results == {"a": 1, "b": 2, "c": 3}

    async def test_runs_in_parallel(self):
        """All three tasks are in flight at once, whatever the runner's speed."""
        in_flight = 0
        peak = 0

        async def sleeper():
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.05)
            in_flight -= 1
            return "done"

        results = await gather_with_timeouts(
            {"a": sleeper, "b": sleeper, "c": sleeper},
            per_task_timeout=1.0,
        )

        assert all(v == "done" for v in results.values())
        assert peak == 3

    async def test_per_task_timeout(self):
        async def quick():
            return "fast"

        async def slow():
            await asyncio.sleep(0.2)
            return "slow"

        results = await gather_with_timeouts(
            {"quick": quick, "slow": slow},
            per_task_timeout=0.05,
        )

        assert results["quick"] == "fast"
        assert isinstance(results["slow"], TimeoutError)

    async def test_captures_exceptions_per_task(self):
        async def fail():
            raise ValueError("kaboom")

        async def succeed():
            return "ok"

        results = await gather_with_timeouts(
            {"good": succeed, "bad": fail},
            per_task_timeout=1.0,
        )

        assert results["good"] == "ok"
        assert isinstance(results["bad"], ValueError)
        assert str(results["bad"]) == "kaboom"

    async def test_empty_tasks(self):
        results = await gather_with_timeouts({}, per_task_timeout=1.0)
        assert results == {}

    async def test_a_task_ending_cancelled_does_not_sink_the_others(self):
        async def awaits_a_cancelled_future() -> str:
            future = asyncio.get_running_loop().create_future()
            future.cancel()
            return await future

        async def ok() -> str:
            await asyncio.sleep(0.05)
            return "ok"

        results = await gather_with_timeouts({"gone": awaits_a_cancelled_future, "ok": ok}, per_task_timeout=1.0)

        assert results["ok"] == "ok"
        assert isinstance(results["gone"], RuntimeError)
        assert isinstance(results["gone"].__cause__, asyncio.CancelledError)

    async def test_a_cancel_of_the_whole_call_still_raises(self):
        started = asyncio.Event()

        async def slow() -> None:
            started.set()
            await asyncio.sleep(5)

        task = asyncio.create_task(gather_with_timeouts({"slow": slow}, per_task_timeout=10))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
