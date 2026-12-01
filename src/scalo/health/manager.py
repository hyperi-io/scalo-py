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
import threading
from enum import StrEnum
from typing import Awaitable, Callable

# Per-check soft cap. Kubelet timeoutSeconds typically 3s; we default
# the per-check budget to 2s so that even the slowest registered check
# leaves headroom for HTTP serialisation + network roundtrip.
DEFAULT_CHECK_TIMEOUT = 2.0

CheckResult = bool
SyncCheck = Callable[[], CheckResult]
AsyncCheck = Callable[[], Awaitable[CheckResult]]
AnyCheck = SyncCheck | AsyncCheck


class HealthStatus(StrEnum):
    """Health probe status values matching scalo-rs conventions."""

    ALIVE = "alive"
    READY = "ready"
    NOT_READY = "not_ready"
    STARTING = "starting"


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
    out, or returns falsy is treated as failing.
    """

    def __init__(self, default_check_timeout: float = DEFAULT_CHECK_TIMEOUT) -> None:
        self._default_timeout = default_check_timeout
        self._ready: bool = False
        self._started: bool = False
        self._live_checks: list[tuple[str, AnyCheck, float]] = []
        self._ready_checks: list[tuple[str, AnyCheck, float]] = []
        self._lock = threading.Lock()

    def register_live_check(
        self,
        name: str,
        check: AnyCheck,
        per_check_timeout: float | None = None,
    ) -> None:
        """Register a named liveness check (sync or async)."""
        with self._lock:
            self._live_checks.append((name, check, per_check_timeout or self._default_timeout))

    def register_ready_check(
        self,
        name: str,
        check: AnyCheck,
        per_check_timeout: float | None = None,
    ) -> None:
        """Register a named readiness check (sync or async)."""
        with self._lock:
            self._ready_checks.append((name, check, per_check_timeout or self._default_timeout))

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
        return all(self._run_check_sync(c, t) for _, c, t in checks) if checks else True

    def is_ready(self) -> bool:
        """True if ready flag set AND all readiness checks pass. Sync-only callers."""
        with self._lock:
            ready_flag = self._ready
            checks = list(self._ready_checks)
        if not ready_flag:
            return False
        return all(self._run_check_sync(c, t) for _, c, t in checks) if checks else True

    def liveness_response(self) -> dict:
        """Sync probe response. Prefer ``liveness_response_async`` from async code."""
        with self._lock:
            checks = list(self._live_checks)
        alive = all(self._run_check_sync(check, timeout) for _, check, timeout in checks)
        return {"status": "alive" if alive else "not_alive"}

    def readiness_response(self) -> dict:
        """Sync probe response. Prefer ``readiness_response_async`` from async code."""
        with self._lock:
            ready_flag = self._ready
            started = self._started
            checks = list(self._ready_checks)
        passed = ready_flag and all(self._run_check_sync(check, timeout) for _, check, timeout in checks)
        return {"status": _readiness_status(ready_flag, passed, started)}

    def startup_response(self) -> dict:
        """Return the startup probe response, ``started`` once :meth:`set_started` has run."""
        with self._lock:
            started = self._started
        return {"status": "started" if started else "starting"}

    # --- async probe responses (preferred for FastAPI endpoints) ---

    async def liveness_response_async(self) -> dict:
        """Run all liveness checks concurrently with per-check timeouts."""
        with self._lock:
            checks = list(self._live_checks)
        results = await self._run_checks_async(checks)
        return {"status": "alive" if all(results.values()) else "not_alive"}

    async def readiness_response_async(self) -> dict:
        """Run all readiness checks concurrently with per-check timeouts."""
        with self._lock:
            ready_flag = self._ready
            started = self._started
            checks = list(self._ready_checks)
        passed = ready_flag and all((await self._run_checks_async(checks)).values())
        return {"status": _readiness_status(ready_flag, passed, started)}

    async def is_live_async(self) -> bool:
        """Return True if every liveness check passes, running them concurrently."""
        with self._lock:
            checks = list(self._live_checks)
        results = await self._run_checks_async(checks)
        return all(results.values()) if results else True

    async def is_ready_async(self) -> bool:
        """Return True if the ready flag is set and every readiness check passes."""
        with self._lock:
            ready_flag = self._ready
            checks = list(self._ready_checks)
        if not ready_flag:
            return False
        results = await self._run_checks_async(checks)
        return all(results.values()) if results else True

    # --- internals ---

    async def _run_checks_async(self, checks: list[tuple[str, AnyCheck, float]]) -> dict[str, bool]:
        """Run checks concurrently. Each check has its own timeout budget."""
        if not checks:
            return {}
        tasks = [asyncio.create_task(self._run_check_async(check, timeout)) for _, check, timeout in checks]
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        return {
            name: (outcome if isinstance(outcome, bool) else False)
            for (name, _, _), outcome in zip(checks, outcomes, strict=True)
        }

    @staticmethod
    async def _run_check_async(check: AnyCheck, timeout: float) -> bool:
        """Execute one check with timeout. Sync checks go via run_blocking."""
        try:
            async with asyncio.timeout(timeout):
                if inspect.iscoroutinefunction(check):
                    return bool(await check())
                from scalo.concurrency import run_blocking

                result = await run_blocking(check)
                # A lambda or an object with an async __call__ hands back its coroutine unrun.
                if inspect.isawaitable(result):
                    result = await result
                return bool(result)
        except TimeoutError:
            return False
        except Exception:
            return False

    @staticmethod
    def _run_check_sync(check: AnyCheck, _timeout: float) -> bool:
        """Sync execution path. Timeout NOT enforced -- sync callers accept blocking."""
        try:
            result = check()
            if inspect.isawaitable(result):
                # Caller registered an async check but invoked the sync path.
                # Run it on a fresh loop with timeout.
                return bool(asyncio.run(asyncio.wait_for(result, _timeout)))
            return bool(result)
        except Exception:
            return False


def _readiness_status(ready_flag: bool, checks_passed: bool, started: bool) -> HealthStatus:
    """Return the readiness status: ``starting`` until the app is started or marks itself ready."""
    if ready_flag and checks_passed:
        return HealthStatus.READY
    if ready_flag or started:
        return HealthStatus.NOT_READY
    return HealthStatus.STARTING
