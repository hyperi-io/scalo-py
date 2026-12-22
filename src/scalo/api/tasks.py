# Project:   scalo
# File:      api/tasks.py
# Purpose:   An in-memory async runner behind api.Operation: submit, poll, cancel, progress
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""Run a long operation in the background and answer polls for it as an :class:`Operation`.

Tasks live in memory and are lost on restart: a control plane re-submits rather than
schedules. A task can be held to a set of orgs, and a reader held to its own orgs sees only
the tasks held to a subset of them. Pending plus running tasks are capped, and the cap
answers 429. Finished tasks are bounded, oldest evicted first.

Example:
    >>> runner = TaskRunner()
    >>> async def rebuild(*, task: TaskHandle) -> dict:
    ...     task.set_progress(50, "Halfway")
    ...     return {"rebuilt": 3}
    >>> info = runner.submit("index:rebuild", rebuild)  # doctest: +SKIP
"""

import asyncio
import builtins
import json
import uuid
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, date, datetime
from enum import Enum, StrEnum
from typing import Any

from fastapi import Response
from pydantic import BaseModel, Field

from scalo.api.operations import Operation, accept
from scalo.api.problems import ProblemError
from scalo.logger import logger

__all__ = [
    "MAX_ACTIVE_TASKS",
    "MAX_FINISHED_TASKS",
    "TASK_FAILED_MESSAGE",
    "TaskCapacityError",
    "TaskHandle",
    "TaskInfo",
    "TaskOperation",
    "TaskRunner",
    "TaskStatus",
    "accept_task",
    "task_operation",
]

TASK_FAILED_MESSAGE = "The task failed; the service log has the reason"
"""What a reader sees for a failure whose exception type is not ``reportable``."""

MAX_ACTIVE_TASKS = 64
"""Pending plus running tasks one runner holds, unless the service sets its own."""

MAX_FINISHED_TASKS = 1000
"""Finished tasks one runner keeps for polling, unless the service sets its own."""


def _json_safe(value: Any) -> Any:
    """Return ``value`` as JSON can carry it, so a task's result always serialises."""
    if value is None or isinstance(value, str | int | bool):
        return value
    if isinstance(value, float):
        return value if value == value and value not in (float("inf"), float("-inf")) else str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, bytes | bytearray):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, BaseModel):
        try:
            return _json_safe(value.model_dump(mode="json", by_alias=True))
        except ValueError:
            return str(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_safe(item) for item in value]
    try:
        json.dumps(value)
    except TypeError:
        return str(value)
    return value


def _held(org_ids: Iterable[str] | None) -> frozenset[str] | None:
    """The orgs as a set, keeping None, which means every org."""
    return None if org_ids is None else frozenset(org_ids)


class TaskStatus(StrEnum):
    """A task's lifecycle state."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        """True once the task can no longer change state."""
        return self in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED)


class TaskInfo(BaseModel):
    """A task as a reader sees it."""

    id: str = Field(description="Task id (UUID)")
    kind: str = Field(description="Task kind, such as 'hunt:execute'")
    status: TaskStatus
    created_at: str = Field(description="ISO 8601 creation time")
    started_at: str | None = None
    completed_at: str | None = None
    progress: int = Field(default=0, ge=0, le=100, description="Progress percentage")
    message: str = Field(default="", description="Human-readable status message")
    result: Any | None = Field(default=None, description="Task result, once completed")
    error: str | None = Field(default=None, description="Error message, once failed")


TaskOperation = Operation[TaskInfo, Any]


def task_operation(info: TaskInfo) -> TaskOperation:
    """Return the task as a long-running operation, with its :class:`TaskInfo` as the metadata."""
    error = None
    if info.status == TaskStatus.FAILED:
        error = ProblemError(500, info.error or TASK_FAILED_MESSAGE, code="task_failed").problem
    elif info.status == TaskStatus.CANCELLED:
        error = ProblemError(409, "The operation was cancelled", code="cancelled").problem
    done = info.status.is_terminal
    response = ({} if info.result is None else info.result) if done and error is None else None
    return TaskOperation(name=f"operations/{info.id}", done=done, metadata=info, error=error, response=response)


def accept_task(response: Response, info: TaskInfo, *, location: str) -> TaskOperation:
    """Answer 202 with the task's operation and the URL to poll it at, such as ``/api/v1/operations/<id>``."""
    return accept(response, task_operation(info), location=location)


class TaskCapacityError(ProblemError):
    """The runner holds as many pending and running tasks as it admits. Answered as 429 ``too_many_tasks``."""

    def __init__(self, active: int, cap: int) -> None:
        super().__init__(
            429, f"{active} tasks are pending or running (cap {cap}), retry once one finishes", code="too_many_tasks"
        )


class TaskHandle:
    """A running task's state, passed to its coroutine as ``task`` so it can report progress."""

    def __init__(self, task_id: str, kind: str, held_to: frozenset[str] | None) -> None:
        self.id = task_id
        self.kind = kind
        self.held_to = held_to
        self.status = TaskStatus.PENDING
        self.created_at = datetime.now(UTC).isoformat()
        self.started_at: str | None = None
        self.completed_at: str | None = None
        self.progress = 0
        self.message = ""
        self.result: Any = None
        self.error: str | None = None
        self.asyncio_task: asyncio.Task[None] | None = None
        self._changed = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    def set_progress(self, progress: int, message: str = "") -> None:
        """Report progress, 0 to 100, waking every reader waiting on it. Safe to call from a worker thread."""
        self.progress = max(0, min(int(progress), 100))
        if message:
            self.message = message
        # An asyncio.Event set off its loop does not wake the loop, so a thread hands the signal over.
        if self._loop is None or self._loop.is_closed() or self._loop is asyncio._get_running_loop():
            self._signal()
        else:
            self._loop.call_soon_threadsafe(self._signal)

    def _signal(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    def visible_to(self, reader_orgs: frozenset[str] | None) -> bool:
        """Whether a reader held to ``reader_orgs`` may see this task. None sees every task."""
        if reader_orgs is None:
            return True
        return self.held_to is not None and self.held_to <= reader_orgs

    def info(self) -> TaskInfo:
        """Return the task as a reader sees it."""
        return TaskInfo(
            id=self.id,
            kind=self.kind,
            status=self.status,
            created_at=self.created_at,
            started_at=self.started_at,
            completed_at=self.completed_at,
            progress=self.progress,
            message=self.message,
            result=_json_safe(self.result),
            error=self.error,
        )


class TaskRunner:
    """Run async callables in the background and answer for them by id."""

    def __init__(self, *, max_active: int = MAX_ACTIVE_TASKS, max_finished: int = MAX_FINISHED_TASKS) -> None:
        """Bound the runner.

        Args:
            max_active: Pending plus running tasks admitted at once.
            max_finished: Finished tasks kept for polling, oldest evicted first.

        Raises:
            ValueError: ``max_active`` is below 1 or ``max_finished`` below 0.
        """
        if max_active < 1 or max_finished < 0:
            raise ValueError(
                f"max_active must be at least 1 and max_finished at least 0, not {max_active}, {max_finished}"
            )
        self._tasks: dict[str, TaskHandle] = {}
        self._max_active = max_active
        self._max_finished = max_finished

    def submit(
        self,
        kind: str,
        coro_fn: Callable[..., Awaitable[Any]],
        *args: Any,
        held_to: Iterable[str] | None = None,
        reportable: tuple[type[Exception], ...] = (),
        **kwargs: Any,
    ) -> TaskInfo:
        """Start ``coro_fn(*args, task=<TaskHandle>, **kwargs)`` in the background.

        Every failure is logged. Its message reaches readers only for an exception in
        ``reportable``, because a backend's own error text can carry data no reader should see.

        Args:
            kind: The task kind, for :meth:`list`.
            coro_fn: The coroutine function to run.
            *args: Positional arguments for ``coro_fn``.
            held_to: The orgs the result is held to. None means only a reader of every org sees it.
            reportable: Exception types whose message a reader may see.
            **kwargs: Keyword arguments for ``coro_fn``.

        Returns:
            The task as submitted.

        Raises:
            TaskCapacityError: ``max_active`` tasks are pending or running.
        """
        active = sum(1 for task in self._tasks.values() if not task.status.is_terminal)
        if active >= self._max_active:
            raise TaskCapacityError(active, self._max_active)
        task = TaskHandle(str(uuid.uuid4()), kind, _held(held_to))
        self._tasks[task.id] = task

        async def run() -> None:
            task.status = TaskStatus.RUNNING
            task.started_at = datetime.now(UTC).isoformat()
            task.message = "Running"
            try:
                task.result = await coro_fn(*args, task=task, **kwargs)
                task.status, task.progress, task.message = TaskStatus.COMPLETED, 100, "Completed"
            except asyncio.CancelledError:
                task.status, task.message = TaskStatus.CANCELLED, "Cancelled"
            except Exception as exc:
                logger.warning("Background task failed", task_id=task.id, kind=kind, error=str(exc))
                task.status = TaskStatus.FAILED
                task.error = str(exc) if isinstance(exc, reportable) else TASK_FAILED_MESSAGE
                task.message = f"Failed: {task.error}"
            except BaseException:
                task.status, task.error = TaskStatus.FAILED, TASK_FAILED_MESSAGE
                task.message = f"Failed: {task.error}"
                raise
            finally:
                task.completed_at = datetime.now(UTC).isoformat()
                task._signal()
                self._evict_finished()

        def settle_unstarted(_done: asyncio.Task[None]) -> None:
            # A task cancelled before its first step never enters run(), so nothing else settles it.
            if task.status == TaskStatus.PENDING:
                task.status, task.message = TaskStatus.CANCELLED, "Cancelled"
                task.completed_at = datetime.now(UTC).isoformat()
                task._signal()
                self._evict_finished()

        task._loop = asyncio.get_running_loop()
        task.asyncio_task = task._loop.create_task(run())
        task.asyncio_task.add_done_callback(settle_unstarted)
        return task.info()

    def get(self, task_id: str, *, reader_orgs: Iterable[str] | None = None) -> TaskInfo | None:
        """Return the task, or None when it is unknown or not visible to a reader held to ``reader_orgs``."""
        task = self._tasks.get(task_id)
        if task is None or not task.visible_to(_held(reader_orgs)):
            return None
        return task.info()

    def list(self, kind: str | None = None, *, reader_orgs: Iterable[str] | None = None) -> builtins.list[TaskInfo]:
        """Return the tasks visible to the reader, newest first, of ``kind`` when given."""
        held = _held(reader_orgs)
        tasks = [t for t in self._tasks.values() if (not kind or t.kind == kind) and t.visible_to(held)]
        return [t.info() for t in sorted(tasks, key=lambda t: t.created_at, reverse=True)]

    def cancel(self, task_id: str, *, reader_orgs: Iterable[str] | None = None) -> bool:
        """Request cancellation of a running task the reader can see. Returns whether one was requested."""
        task = self._tasks.get(task_id)
        if task is None or not task.visible_to(_held(reader_orgs)):
            return False
        if task.asyncio_task is not None and not task.asyncio_task.done():
            task.asyncio_task.cancel()
            return True
        return False

    async def wait_for_progress(self, task_id: str, timeout: float = 30.0) -> TaskInfo | None:
        """Return the task once it reports progress or settles, or after ``timeout`` seconds, for an SSE stream."""
        task = self._tasks.get(task_id)
        if task is None:
            return None
        if not task.status.is_terminal:
            try:
                await asyncio.wait_for(task._changed.wait(), timeout=timeout)
            except TimeoutError:
                pass
        return task.info()

    async def await_terminal(self, task_id: str, wait: float) -> TaskInfo | None:
        """Return the task once it settles or ``wait`` seconds pass, whichever is first. None for an unknown id."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while True:
            info = self.get(task_id)
            if info is None or info.status.is_terminal:
                return info
            remaining = deadline - loop.time()
            if remaining <= 0:
                return info
            await self.wait_for_progress(task_id, timeout=remaining)

    def _evict_finished(self) -> None:
        """Drop the oldest finished tasks beyond ``max_finished``."""
        finished = sorted((t for t in self._tasks.values() if t.status.is_terminal), key=lambda t: t.completed_at or "")
        for task in finished[: max(len(finished) - self._max_finished, 0)]:
            self._tasks.pop(task.id, None)
