#  Project:   scalo
#  File:      src/scalo/concurrency.py
#  Purpose:   Generic async primitives -- the small set every capability uses
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Generic async primitives for at-scale Python services.

Four building blocks that every scalo capability composes:

- :func:`run_blocking` -- sync-to-async bridge (offload to worker thread).
- :func:`make_async` -- generate the async sibling of a sync method.
- :class:`Bulkhead` -- bounded concurrency limit per downstream dependency.
- :func:`gather_with_timeouts` -- parallel exec with per-task timeout.

Resilience (retry, circuit breaker, reconnect-and-retry) lives in
:mod:`scalo.resilience`; compose it with this module's primitives
explicitly -- there is no ``with_resilience()`` decorator.

Discipline
----------
- Never call ``loop.run_in_executor`` directly. Use :func:`run_blocking`.
- Never write ``async def foo_async(...): return self.foo_sync(...)``.
  That blocks the event loop. Use :func:`make_async` or the audit will
  catch you.
- Never share a global ``ThreadPoolExecutor`` for many downstream deps.
  Use one :class:`Bulkhead` per dep -- that's what bulkhead means.
"""

import asyncio
import functools
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from contextlib import suppress
from typing import Any, ParamSpec, TypeVar, overload

import anyio

__all__ = [
    "Bulkhead",
    "gather_with_timeouts",
    "make_async",
    "run_blocking",
]


T = TypeVar("T")
P = ParamSpec("P")


# PEP 612 allows nothing between `*args: P.args` and `**kwargs: P.kwargs`, so
# the call is checked against `fn` only when neither run option is passed.
@overload
async def run_blocking[**P, T](fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T: ...
@overload
async def run_blocking[T](
    fn: Callable[..., T],
    *args: object,
    abandon_on_cancel: bool,
    limiter: anyio.CapacityLimiter | None = None,
    **kwargs: object,
) -> T: ...
@overload
async def run_blocking[T](
    fn: Callable[..., T],
    *args: object,
    abandon_on_cancel: bool = False,
    limiter: anyio.CapacityLimiter | None,
    **kwargs: object,
) -> T: ...
async def run_blocking[T](
    fn: Callable[..., T],
    *args: object,
    abandon_on_cancel: bool = False,
    limiter: anyio.CapacityLimiter | None = None,
    **kwargs: object,
) -> T:
    """Run a sync function on a worker thread; never block the event loop.

    Replaces every ad-hoc ``await loop.run_in_executor(None, fn, *args)``.
    Built on ``anyio.to_thread.run_sync`` for portable cancellation
    semantics across asyncio and trio.

    Args:
        fn: The blocking function to execute on a worker thread.
        *args: Positional arguments passed to ``fn``.
        abandon_on_cancel: If False (default), the task waits for the
            worker thread to finish even if the calling task is
            cancelled -- Python cannot interrupt a running thread, so
            ignoring the outcome is the safest option. Set True to
            abandon and ignore the result.
        limiter: Optional ``anyio.CapacityLimiter`` to bound concurrency
            for this specific call. By default the AnyIO global limiter
            (40 threads) applies. For per-dependency bounds use a
            :class:`Bulkhead` instead.
        **kwargs: Keyword arguments passed to ``fn``.

    Returns:
        Whatever ``fn`` returned.

    Example:
        >>> async def read_config(path: Path) -> bytes:
        ...     return await run_blocking(path.read_bytes)
    """
    call = functools.partial(fn, *args, **kwargs) if kwargs else functools.partial(fn, *args)
    if abandon_on_cancel or _current_asyncio_task() is None:
        return await anyio.to_thread.run_sync(call, abandon_on_cancel=abandon_on_cancel, limiter=limiter)
    return await _hold_through_cancel(call, limiter)


def _current_asyncio_task() -> asyncio.Task[Any] | None:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


async def _hold_through_cancel[T](call: Callable[[], T], limiter: anyio.CapacityLimiter | None) -> T:
    """Wait out the worker thread on asyncio, then re-raise any cancel.

    anyio only defers its own scope cancels, so a native ``Task.cancel()``
    would otherwise return while the thread still runs.
    """
    worker = asyncio.ensure_future(anyio.to_thread.run_sync(call, abandon_on_cancel=False, limiter=limiter))
    try:
        await asyncio.wait({worker})
    except asyncio.CancelledError as cancel:
        # anyio redelivers a cancelled scope's cancel on every loop turn, so the rest of the wait is shielded from it.
        with anyio.CancelScope(shield=True):
            while not worker.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.wait({worker})
        if not worker.cancelled():
            worker.exception()
        raise cancel
    return worker.result()


def make_async[**P, T](
    sync_fn: Callable[P, T],
    *,
    abandon_on_cancel: bool = False,
    limiter: anyio.CapacityLimiter | None = None,
) -> Callable[P, Coroutine[Any, Any, T]]:
    """Generate the async sibling of a sync function.

    Use the dual-API pattern: implement ``X_sync()`` only, then bind
    ``X_async = make_async(X_sync)`` at class level. The async version
    offloads to a worker thread, so it's safe to ``await`` from any
    async caller -- no blocking the event loop.

    Each call goes through :func:`run_blocking`, so a cancel is handled the
    same way, a native ``Task.cancel()`` included.

    Args:
        sync_fn: The sync function to wrap.
        abandon_on_cancel: If True, async cancellation discards the
            wrapped call's outcome. The thread itself keeps running --
            Python cannot interrupt threads. With the default False the
            caller waits for the thread to finish, then gets the cancel.
        limiter: Optional ``anyio.CapacityLimiter`` for per-function
            concurrency bounds.

    Returns:
        An async function with the same signature as ``sync_fn``.

    Example:
        >>> class FileProvider:
        ...     def get_sync(self, path: str) -> bytes: ...
        ...     get_async = make_async(get_sync)
    """

    @functools.wraps(sync_fn)
    async def offload(*args: P.args, **kwargs: P.kwargs) -> T:
        # Bound first, so a wrapped function's own `limiter` or `abandon_on_cancel` argument reaches it.
        call = functools.partial(sync_fn, *args, **kwargs)
        return await run_blocking(call, abandon_on_cancel=abandon_on_cancel, limiter=limiter)

    return offload


class Bulkhead:
    """Bounded concurrency limit for a single downstream dependency.

    Pattern: one ``Bulkhead`` instance per (service, endpoint). When
    ``limit`` tasks are already in flight, the next one waits. Prevents
    a single slow downstream from starving every other coroutine in the
    process.

    Use as an async context manager around the call to the dependency.

    Args:
        name: Human-readable label (used in observability hooks later).
        limit: Maximum concurrent calls. Must be >= 1.

    Example:
        >>> aws_secrets_bulkhead = Bulkhead("aws-secrets", limit=32)
        >>> async with aws_secrets_bulkhead:
        ...     value = await secrets_client.get(path)
    """

    def __init__(self, name: str, limit: int) -> None:
        if limit < 1:
            raise ValueError(f"Bulkhead limit must be >= 1, got {limit}")
        self.name = name
        self.limit = limit
        self._sem = anyio.Semaphore(limit)

    async def __aenter__(self) -> Bulkhead:
        await self._sem.acquire()
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._sem.release()

    def __repr__(self) -> str:
        return f"Bulkhead(name={self.name!r}, limit={self.limit})"


async def gather_with_timeouts[T](
    tasks: Mapping[str, Callable[[], Awaitable[T]]],
    *,
    per_task_timeout: float,
) -> dict[str, T | Exception]:
    """Run async tasks in parallel with a per-task timeout.

    Each task gets its own ``asyncio.timeout(per_task_timeout)`` budget.
    Exceptions (including ``TimeoutError``) are captured per task -- one
    slow check does not fail the others.

    Args:
        tasks: Mapping of task name -> zero-arg coroutine factory.
            Each value is a callable that returns a fresh coroutine.
            Passing ``Coroutine`` objects directly would couple their
            lifetimes; factories let each task be cancelled cleanly.
        per_task_timeout: Per-task timeout in seconds.

    Returns:
        Dict mapping the original task names to either the task's
        result or the exception it raised. A task that ends in a cancel of its
        own, not one of this call, is reported as a ``RuntimeError``.

    Example:
        >>> results = await gather_with_timeouts(
        ...     {
        ...         "db": lambda: db.ping(),
        ...         "cache": lambda: cache.ping(),
        ...     },
        ...     per_task_timeout=1.0,
        ... )
        >>> failed = {k: v for k, v in results.items() if isinstance(v, Exception)}
    """

    async def _run_one(name: str, fn: Callable[[], Awaitable[T]]) -> tuple[str, T | Exception]:
        try:
            async with asyncio.timeout(per_task_timeout):
                return (name, await fn())
        except asyncio.CancelledError as e:
            task = asyncio.current_task()
            if task is None or task.cancelling():
                raise
            failure = RuntimeError(f"task {name!r} was cancelled")
            failure.__cause__ = e
            return (name, failure)
        except Exception as e:
            return (name, e)

    results = await asyncio.gather(*(_run_one(name, fn) for name, fn in tasks.items()))
    return dict(results)
