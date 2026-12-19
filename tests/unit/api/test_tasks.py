# Project:   scalo
# File:      tests/unit/api/test_tasks.py
# Purpose:   TaskRunner runs, reports, caps, hides and cancels background tasks
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""The task runner: outcomes, the active cap, org visibility, eviction, progress and the Operation view."""

import asyncio

import pytest
from fastapi import FastAPI, Response
from starlette.testclient import TestClient

from scalo.api import (
    TASK_FAILED_MESSAGE,
    TaskCapacityError,
    TaskHandle,
    TaskRunner,
    TaskStatus,
    accept_task,
    install_problem_handlers,
    task_operation,
)


class _ShownError(Exception):
    """An error the service wrote for the reader."""


async def _returns(*, task: TaskHandle, value=None):
    task.set_progress(50, "Halfway")
    return value


async def _raises(exc: Exception, *, task: TaskHandle):
    raise exc


async def _blocks(gate: asyncio.Event, *, task: TaskHandle):
    await gate.wait()
    return "done"


@pytest.mark.parametrize(
    ("coro", "args", "status", "error", "result"),
    [
        pytest.param(_returns, (), TaskStatus.COMPLETED, None, {"n": 1}, id="completed"),
        pytest.param(_raises, (_ShownError("bad input"),), TaskStatus.FAILED, "bad input", None, id="reportable"),
        pytest.param(
            _raises, (RuntimeError("password=hunter2"),), TaskStatus.FAILED, TASK_FAILED_MESSAGE, None, id="hidden"
        ),
    ],
)
async def test_a_task_settles_with_its_outcome(coro, args, status, error, result):
    runner = TaskRunner()
    kwargs = {"value": {"n": 1}} if coro is _returns else {}
    submitted = runner.submit("job", coro, *args, reportable=(_ShownError,), **kwargs)
    info = await runner.await_terminal(submitted.id, wait=5)
    assert info is not None
    assert (info.status, info.error, info.result) == (status, error, result)


async def test_the_active_cap_answers_429():
    runner = TaskRunner(max_active=1)
    gate = asyncio.Event()
    runner.submit("job", _blocks, gate)
    with pytest.raises(TaskCapacityError) as raised:
        runner.submit("job", _blocks, gate)
    assert (raised.value.status, raised.value.problem.code) == (429, "too_many_tasks")
    gate.set()


@pytest.mark.parametrize(
    ("held_to", "reader", "visible"),
    [
        pytest.param(None, None, True, id="unheld-all-reader"),
        pytest.param(None, {"a"}, False, id="unheld-held-reader"),
        pytest.param({"a"}, {"a", "b"}, True, id="subset"),
        pytest.param({"a", "c"}, {"a", "b"}, False, id="not-subset"),
        pytest.param({"a"}, None, True, id="all-reader"),
    ],
)
async def test_a_held_reader_sees_only_tasks_held_to_its_orgs(held_to, reader, visible):
    runner = TaskRunner()
    gate = asyncio.Event()
    info = runner.submit("job", _blocks, gate, held_to=held_to)
    assert (runner.get(info.id, reader_orgs=reader) is not None) is visible
    assert (len(runner.list(reader_orgs=reader)) == 1) is visible
    assert runner.cancel(info.id, reader_orgs=reader) is visible
    gate.set()


async def test_cancel_settles_cancelled_and_the_operation_says_so():
    runner = TaskRunner()
    info = runner.submit("job", _blocks, asyncio.Event())
    await asyncio.sleep(0)
    assert runner.cancel(info.id)
    settled = await runner.await_terminal(info.id, wait=5)
    assert settled is not None
    assert settled.status == TaskStatus.CANCELLED
    operation = task_operation(settled)
    assert operation.done
    assert operation.error is not None
    assert operation.error.code == "cancelled"
    assert runner.cancel(info.id) is False


async def test_finished_tasks_are_bounded_oldest_first():
    runner = TaskRunner(max_finished=2)
    ids = []
    for value in range(4):
        info = runner.submit("job", _returns, value=value)
        await runner.await_terminal(info.id, wait=5)
        ids.append(info.id)
    assert [runner.get(task_id) is not None for task_id in ids] == [False, False, True, True]


async def test_a_progress_report_wakes_a_waiting_reader():
    runner = TaskRunner()
    gate = asyncio.Event()

    async def reports(*, task: TaskHandle):
        await gate.wait()
        task.set_progress(140, "Nearly")
        await asyncio.Event().wait()

    info = runner.submit("job", reports)
    waiting = asyncio.create_task(runner.wait_for_progress(info.id, timeout=5))
    await asyncio.sleep(0)
    gate.set()
    seen = await waiting
    assert seen is not None
    assert (seen.progress, seen.message) == (100, "Nearly")
    runner.cancel(info.id)


async def test_await_terminal_returns_the_snapshot_when_the_wait_runs_out():
    runner = TaskRunner()
    info = runner.submit("job", _blocks, asyncio.Event())
    snapshot = await runner.await_terminal(info.id, wait=0.05)
    assert snapshot is not None
    assert snapshot.status == TaskStatus.RUNNING
    assert await runner.await_terminal("no-such-task", wait=1) is None
    runner.cancel(info.id)


@pytest.mark.parametrize(("max_active", "max_finished"), [(0, 10), (1, -1)])
def test_a_runner_needs_room_for_one_task(max_active, max_finished):
    with pytest.raises(ValueError, match="max_active"):
        TaskRunner(max_active=max_active, max_finished=max_finished)


def test_a_route_accepts_with_202_and_a_full_cap_answers_429():
    app = FastAPI()
    install_problem_handlers(app)
    runner = TaskRunner(max_active=1)
    gate = asyncio.Event()

    @app.post("/jobs")
    async def start(response: Response):
        info = runner.submit("job", _blocks, gate)
        return accept_task(response, info, location=f"/operations/{info.id}").model_dump(mode="json")

    # One client for both requests keeps one event loop, which the first task runs on.
    with TestClient(app) as client:
        first = client.post("/jobs")
        assert first.status_code == 202
        assert first.headers["location"].startswith("/operations/")
        assert first.json()["done"] is False
        second = client.post("/jobs")
        assert (second.status_code, second.json()["code"]) == (429, "too_many_tasks")
