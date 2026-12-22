# Project:   scalo
# File:      tests/unit/test_metrics_db.py
# Purpose:   Unit tests for scalo.metrics.db module
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Database query metrics, read back from a real Prometheus manager."""

import asyncio
import functools
import gc
import weakref

import pytest

from scalo.metrics import MetricsManager
from scalo.metrics.db import db_query, track_db_query, track_db_query_async


def _manager(name: str = "db_test") -> MetricsManager:
    return MetricsManager(name, backend="prometheus", enable_auto_update=False)


def _recorded(manager: MetricsManager) -> dict[str, float]:
    """Return each query count and duration count sample, by its series."""
    return {
        series: float(value)
        for line in manager.get_metrics_text().splitlines()
        if line.startswith(("db_query_total{", "db_query_duration_seconds_count{"))
        for series, _, value in [line.rpartition(" ")]
    }


def _one(db_type: str, operation: str, status: str) -> dict[str, float]:
    labels = f'{{db_type="{db_type}",operation="{operation}",status="{status}"}}'
    return {f"db_query_total{labels}": 1.0, f"db_query_duration_seconds_count{labels}": 1.0}


@pytest.mark.parametrize(
    ("raised", "status"),
    [
        pytest.param(None, "success", id="returns"),
        pytest.param(ValueError("bad sql"), "error", id="raises"),
        pytest.param(asyncio.CancelledError(), "error", id="cancelled"),
        pytest.param(KeyboardInterrupt(), "error", id="interrupted"),
    ],
)
def test_the_context_manager_records_how_the_query_ended(raised, status):
    manager = _manager()

    def run() -> None:
        with db_query(manager, "clickhouse", "insert"):
            if raised is not None:
                raise raised

    if raised is None:
        run()
    else:
        with pytest.raises(type(raised)) as caught:
            run()
        assert caught.value is raised

    assert _recorded(manager) == _one("clickhouse", "insert", status)


def _lookup(table: str, key: int = 0) -> str:
    return f"{table}:{key}"


@pytest.mark.parametrize(
    ("func", "operation", "label"),
    [
        pytest.param(_lookup, None, "_lookup", id="its-name"),
        pytest.param(_lookup, "analytics", "analytics", id="given"),
        pytest.param(functools.partial(_lookup, key=7), None, "partial", id="no-name-so-its-type"),
    ],
)
def test_the_decorator_labels_the_operation_and_keeps_the_function(func, operation, label):
    manager = _manager()
    tracked = track_db_query(manager, db_type="postgres", operation=operation)(func)

    assert tracked("users") == func("users")
    if hasattr(func, "__name__"):
        assert getattr(tracked, "__name__", None) == func.__name__
    assert _recorded(manager) == _one("postgres", label, "success")


async def test_the_async_decorator_records_success_and_error():
    manager = _manager()

    @track_db_query_async(manager, db_type="mysql")
    async def fetch(fail: bool) -> str:
        if fail:
            raise ConnectionError("lost")
        return "row"

    assert await fetch(False) == "row"
    with pytest.raises(ConnectionError, match="lost"):
        await fetch(True)

    assert _recorded(manager) == _one("mysql", "fetch", "success") | _one("mysql", "fetch", "error")


async def test_a_cancelled_async_query_is_not_a_success():
    manager = _manager()
    started = asyncio.Event()

    @track_db_query_async(manager, db_type="postgres")
    async def slow() -> None:
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(slow())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _recorded(manager) == _one("postgres", "slow", "error")


def test_each_manager_records_its_own_queries_after_others_are_freed():
    # CPython hands a freed object's address, its id(), to the next one of that size.
    for number in range(20):
        manager = _manager(f"app{number}")
        with db_query(manager, "postgres", "select"):
            pass
        assert _recorded(manager) == _one("postgres", "select", "success"), number
        freed = weakref.ref(manager)
        del manager
        gc.collect()
        assert freed() is None
