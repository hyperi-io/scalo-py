#  Project:   scalo
#  File:      src/scalo/health/manager.py
#  Purpose:   Health state manager for liveness, readiness, and startup probes
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Health state manager for Kubernetes-style probes.

Pure Python, no external dependencies. Tracks liveness, readiness, and
startup state with optional registered checks. A probe body is
``{"status": ...}`` alone, the body scalo-rs's health endpoints send.

Sync checks run via ``run_blocking`` with a per-check timeout to avoid
stalling the event loop when called from async probe endpoints.

Usage::

    from scalo.health import HealthManager

    mgr = HealthManager()
    mgr.register_ready_check("database", db.is_connected)        # sync
    mgr.register_ready_check("kafka", kafka.is_ready_async)      # async
    mgr.set_started()
    mgr.set_ready()

    # Async probe responses (use these from FastAPI endpoints)
    await mgr.liveness_response_async()
    await mgr.readiness_response_async()
"""

import asyncio
import inspect
import logging
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum

from .transitions import HealthLog

# Per-check soft cap. Kubelet timeoutSeconds typically 3s; we default
# the per-check budget to 2s so that even the slowest registered check
# leaves headroom for HTTP serialisation + network roundtrip.
DEFAULT_CHECK_TIMEOUT = 2.0

CheckResult = bool
SyncCheck = Callable[[], CheckResult]
AsyncCheck = Callable[[], Awaitable[CheckResult]]
AnyCheck = SyncCheck | AsyncCheck

# A check's failure: the reason as text, what it raised, or None when it passed.
Failure = str | BaseException | None

_LOG = logging.getLogger(__name__)


class HealthStatus(StrEnum):
    """Health probe status values matching scalo-rs conventions."""

    ALIVE = "alive"
    READY = "ready"
    NOT_READY = "not_ready"
    STARTING = "starting"


@dataclass(slots=True)
class _Check:
    """A registered check, and the log of its transitions."""

    name: str
    fn: AnyCheck
    timeout: float
    log: HealthLog
    # Set when a run times out, and returns True until that run ends.
    overdue: Callable[[], bool] | None = None


class HealthManager:
    """Track application health state for K8s probes.

    Manages three independent probe states:

    - **Liveness:** Is the process alive? Registered checks must all pass.
      No registered checks means alive (default).
    - **Readiness:** Can the service handle traffic? Requires explicit
      ``set_ready()`` AND all registered readiness checks passing. Before
      ``set_started()`` or ``set_ready()`` the status is ``starting``, as
      scalo-rs reports a service not yet handed control, and ``not_ready``
      after.
    - **Startup:** Has initialisation completed? Requires explicit
      ``set_started()``.

    Checks may be sync (``Callable[[], bool]``) or async
    (``Callable[[], Awaitable[bool]]``). A check that raises, times
    out, or returns falsy is treated as failing. While a run that outlived its
    timeout is still going, the check fails without starting another. A check's first failure
    logs one warning naming the check and the reason, with credentials
    masked, and its next pass logs one INFO line. A check gives its
    reason by raising with it.
    """

    def __init__(self, default_check_timeout: float = DEFAULT_CHECK_TIMEOUT) -> None:
        self._default_timeout = default_check_timeout
        self._ready: bool = False
        self._started: bool = False
        self._live_checks: list[_Check] = []
        self._ready_checks: list[_Check] = []
        self._lock = threading.Lock()

    def _entry(self, kind: str, name: str, check: AnyCheck, timeout: float | None) -> _Check:
        return _Check(name, check, timeout or self._default_timeout, HealthLog(_LOG, name, kind=kind))

    def register_live_check(
        self,
        name: str,
        check: AnyCheck,
        per_check_timeout: float | None = None,
    ) -> None:
        """Register a named liveness check (sync or async)."""
        entry = self._entry("liveness check", name, check, per_check_timeout)
        with self._lock:
            self._live_checks.append(entry)

    def register_ready_check(
        self,
        name: str,
        check: AnyCheck,
        per_check_timeout: float | None = None,
    ) -> None:
        """Register a named readiness check (sync or async)."""
        entry = self._entry("readiness check", name, check, per_check_timeout)
        with self._lock:
            self._ready_checks.append(entry)

    def set_ready(self, ready: bool = True) -> None:
        """Set the readiness flag, which readiness also gates on its checks."""
        with self._lock:
            self._ready = ready

    def set_started(self, started: bool = True) -> None:
        """Set the startup flag."""
        with self._lock:
            self._started = started

    def is_started(self) -> bool:
        """Return the startup flag."""
        with self._lock:
            return self._started

    # --- sync probe responses (legacy / non-async callers) ---

    def is_live(self) -> bool:
        """True if all registered liveness checks pass. Sync-only callers.

        Async-context callers should use :meth:`liveness_response_async`
        which runs sync checks via ``run_blocking`` and applies timeouts.
        """
        with self._lock:
            checks = list(self._live_checks)
        return all(self._run_check_sync(check) for check in checks)

    def is_ready(self) -> bool:
        """True if ready flag set AND all readiness checks pass. Sync-only callers."""
        with self._lock:
            ready_flag = self._ready
            checks = list(self._ready_checks)
        return ready_flag and all(self._run_check_sync(check) for check in checks)

    def liveness_response(self) -> dict:
        """Sync probe response. Prefer ``liveness_response_async`` from async code."""
        return {"status": "alive" if self.is_live() else "not_alive"}

    def readiness_response(self) -> dict:
        """Sync probe response. Prefer ``readiness_response_async`` from async code."""
        with self._lock:
            ready_flag = self._ready
            started = self._started
            checks = list(self._ready_checks)
        passed = ready_flag and all(self._run_check_sync(check) for check in checks)
        return {"status": _readiness_status(ready_flag, passed, started)}

    def startup_response(self) -> dict:
        """Return the startup probe response, ``started`` once :meth:`set_started` has run."""
        with self._lock:
            started = self._started
        return {"status": "started" if started else "starting"}

    # --- async probe responses (preferred for FastAPI endpoints) ---

    async def liveness_response_async(self) -> dict:
        """Run all liveness checks concurrently with per-check timeouts."""
        return {"status": "alive" if await self.is_live_async() else "not_alive"}

    async def readiness_response_async(self) -> dict:
        """Run all readiness checks concurrently with per-check timeouts."""
        with self._lock:
            ready_flag = self._ready
            started = self._started
            checks = list(self._ready_checks)
        passed = ready_flag and all(await self._run_checks_async(checks))
        return {"status": _readiness_status(ready_flag, passed, started)}

    async def is_live_async(self) -> bool:
        """Return True if every liveness check passes, running them concurrently."""
        with self._lock:
            checks = list(self._live_checks)
        return all(await self._run_checks_async(checks))

    async def is_ready_async(self) -> bool:
        """Return True if the ready flag is set and every readiness check passes."""
        with self._lock:
            ready_flag = self._ready
            checks = list(self._ready_checks)
        return ready_flag and all(await self._run_checks_async(checks))

    # --- internals ---

    async def _run_checks_async(self, checks: list[_Check]) -> list[bool]:
        """Run checks concurrently. Each check has its own timeout budget."""
        if not checks:
            return []
        tasks = [asyncio.create_task(self._run_check_async(check)) for check in checks]
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        return [outcome is True for outcome in outcomes]

    @staticmethod
    async def _run_check_async(check: _Check) -> bool:
        """Run one check within its timeout and log what changed. Sync checks go via run_blocking."""
        if check.overdue is not None and check.overdue():
            return await check.log.arecord("previous run still running after its timeout")
        check.overdue = None
        started, returned = threading.Event(), threading.Event()

        def work() -> object:
            started.set()
            try:
                return check.fn()
            finally:
                returned.set()

        async def call() -> object:
            if inspect.iscoroutinefunction(check.fn):
                return await check.fn()
            from scalo.concurrency import run_blocking

            result = await run_blocking(work, abandon_on_cancel=True)
            # A lambda or an object with an async __call__ hands back its coroutine unrun.
            return await result if inspect.isawaitable(result) else result

        run = asyncio.create_task(call())
        # A run left behind by its timeout has no other reader for what it raises later.
        run.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        try:
            finished, _ = await asyncio.wait({run}, timeout=check.timeout)
        except asyncio.CancelledError:
            run.cancel()
            raise
        failure: Failure
        if not finished:
            run.cancel()
            # Not awaited: a check that ignores the cancel must not hold the probe past its timeout.
            check.overdue = lambda: not run.done() or (started.is_set() and not returned.is_set())
            failure = f"timed out after {check.timeout:g}s"
        else:
            try:
                failure = _verdict(run.result())
            except Exception as fault:
                failure = fault
        return await check.log.arecord(failure)

    @staticmethod
    def _run_check_sync(check: _Check) -> bool:
        """Sync execution path. Timeout NOT enforced -- sync callers accept blocking."""
        failure: Failure
        try:
            result = check.fn()
            if inspect.isawaitable(result):
                # Caller registered an async check but invoked the sync path.
                # Run it on a fresh loop with timeout.
                failure = asyncio.run(_within(result, check.timeout))
            else:
                failure = _verdict(result)
        except Exception as fault:
            failure = fault
        return check.log.record(failure)


async def _within(awaitable: Awaitable[object], timeout: float) -> Failure:
    """Await a check's result within ``timeout`` seconds, and return its failure or None."""
    scope = asyncio.timeout(timeout)
    try:
        async with scope:
            return _verdict(await awaitable)
    except TimeoutError as fault:
        return f"timed out after {timeout:g}s" if scope.expired() else fault
    except Exception as fault:
        return fault


def _verdict(result: object) -> Failure:
    """Return None for a truthy check result, else the result as the reason."""
    return None if result else f"returned {result!r}"


def _readiness_status(ready_flag: bool, checks_passed: bool, started: bool) -> HealthStatus:
    """Return the readiness status: ``starting`` until the app is started or marks itself ready."""
    if ready_flag and checks_passed:
        return HealthStatus.READY
    if ready_flag or started:
        return HealthStatus.NOT_READY
    return HealthStatus.STARTING
