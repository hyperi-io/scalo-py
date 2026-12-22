#  Project:   scalo
#  File:      tests/unit/test_health_async_timeout.py
#  Purpose:   Verify async probes apply per-check timeout + offload sync checks
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Async health probes must:
- run sync checks via ``run_blocking`` so they don't stall the event loop;
- enforce per-check timeouts so a hung check can't stall the kubelet probe;
- support async checks natively;
- serialise concurrent registration safely.
"""

import asyncio
import threading
import time
from contextlib import suppress

import pytest

from scalo.health.manager import HealthManager


@pytest.mark.asyncio
async def test_per_check_timeout_marks_slow_check_as_failed():
    mgr = HealthManager(default_check_timeout=0.05)
    release = threading.Event()
    finished = threading.Event()

    def hung():
        # Held until the test lets go. The 5 s wait only keeps a missing timeout from hanging the suite.
        release.wait(5)
        finished.set()
        return True

    mgr.register_ready_check("slow_db", hung)
    mgr.set_ready()

    try:
        resp = await mgr.readiness_response_async()
        answered_while_hung = not finished.is_set()
    finally:
        release.set()

    assert answered_while_hung, "the response waited for the check instead of timing it out"
    assert resp == {"status": "not_ready"}


async def _answer(healthy: bool) -> bool:
    await asyncio.sleep(0.01)
    if healthy is None:
        raise ConnectionError("broker down")
    return healthy


class _AsyncCallable:
    def __init__(self, healthy):
        self.healthy = healthy

    async def __call__(self):
        return await _answer(self.healthy)


def _async_def(healthy):
    async def ping():
        return await _answer(healthy)

    return ping


def _sync(healthy):
    def ping():
        if healthy is None:
            raise ConnectionError("broker down")
        return healthy

    return ping


SHAPES = [
    pytest.param(_async_def, id="async-def"),
    pytest.param(lambda healthy: lambda: _answer(healthy), id="lambda-returning-a-coroutine"),
    pytest.param(_AsyncCallable, id="async-callable-object"),
    pytest.param(_sync, id="sync"),
]


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    ("healthy", "status"),
    [
        pytest.param(True, "ready", id="healthy"),
        pytest.param(False, "not_ready", id="unhealthy"),
        pytest.param(None, "not_ready", id="raises"),
    ],
)
@pytest.mark.parametrize("path", ["async", "sync"])
async def test_every_check_shape_reports_what_it_returns(shape, healthy, status, path):
    mgr = HealthManager()
    mgr.register_ready_check("dep", shape(healthy))
    mgr.set_ready()

    if path == "async":
        resp = await mgr.readiness_response_async()
    else:
        resp = await asyncio.to_thread(mgr.readiness_response)
    assert resp == {"status": status}


@pytest.mark.asyncio
async def test_one_slow_check_does_not_block_others():
    """Checks run concurrently: each one waits for the other two, which only passes when all three are running at once."""
    mgr = HealthManager(default_check_timeout=5)
    meeting = asyncio.Barrier(3)

    async def meets_the_others():
        await meeting.wait()
        return True

    mgr.register_ready_check("a", meets_the_others)
    mgr.register_ready_check("b", meets_the_others)
    mgr.register_ready_check("c", meets_the_others)
    mgr.set_ready()

    resp = await mgr.readiness_response_async()

    assert resp == {"status": "ready"}


@pytest.mark.asyncio
async def test_raising_check_is_treated_as_failure():
    mgr = HealthManager()

    def boom():
        raise RuntimeError("downstream exploded")

    mgr.register_ready_check("flaky", boom)
    mgr.set_ready()

    resp = await mgr.readiness_response_async()
    assert resp == {"status": "not_ready"}


def test_concurrent_registration_is_safe():
    """Registering checks from multiple threads doesn't corrupt the list."""
    mgr = HealthManager()

    def register_many(prefix: str):
        for i in range(50):
            mgr.register_ready_check(f"{prefix}_{i}", lambda: True)

    threads = [threading.Thread(target=register_many, args=(f"t{i}",)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # 4 threads x 50 checks = 200 entries, no duplicates corrupting the list
    assert len(mgr._ready_checks) == 200
    names = {check.name for check in mgr._ready_checks}
    assert len(names) == 200  # all unique


@pytest.mark.parametrize("shape", ["sync", "async-that-ignores-its-cancel"])
async def test_a_hung_check_is_not_started_again_until_it_ends(shape):
    release, calls = threading.Event(), []

    def hung() -> bool:
        calls.append(1)
        release.wait(5)
        return True

    async def stubborn() -> bool:
        calls.append(1)
        # Bounded, so a probe that waits for the check fails the test rather than hanging it.
        deadline = time.monotonic() + 3
        while not release.is_set() and time.monotonic() < deadline:
            with suppress(asyncio.CancelledError):
                await asyncio.sleep(0.01)
        return True

    mgr = HealthManager()
    mgr.register_ready_check("db", hung if shape == "sync" else stubborn, per_check_timeout=0.05)
    mgr.set_ready()

    try:
        answers = [await asyncio.wait_for(mgr.is_ready_async(), timeout=2) for _ in range(5)]
        started_while_hung = len(calls)
    finally:
        release.set()
    await asyncio.sleep(0.2)

    assert answers == [False] * 5
    assert started_while_hung == 1
    assert await mgr.is_ready_async() is True
    assert len(calls) == 2


async def test_concurrent_probes_of_a_healthy_slow_check_all_pass():
    mgr = HealthManager()

    def slow() -> bool:
        time.sleep(0.05)
        return True

    mgr.register_ready_check("db", slow)
    mgr.set_ready()

    assert await asyncio.gather(*(mgr.is_ready_async() for _ in range(5))) == [True] * 5
