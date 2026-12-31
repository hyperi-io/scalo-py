#  Project:      scalo
#  File:         src/scalo/resilience/circuit_breaker.py
#  Purpose:      Circuit breaker matching scalo-rs Closed/Open/HalfOpen state machine
#  Language:     Python
#
#  License:      Apache-2.0
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Circuit breaker on the state machine of scalo-rs ``crates/scalo/src/sub/tiered_sink/circuit.rs``.

State machine:
    CLOSED -> OPEN:      consecutive_failures >= failure_threshold
    OPEN -> HALF_OPEN:   reset_timeout elapsed since last failure
    HALF_OPEN -> CLOSED: record_success() called
    HALF_OPEN -> OPEN:   record_failure() called

Thread-safe via ``threading.Lock`` -- safe for concurrent access from
multiple threads or async tasks.
"""

import threading
import time
from collections import deque
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum


class CircuitState(StrEnum):
    """Circuit breaker states matching scalo-rs."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass(slots=True)
class CircuitBreakerConfig:
    """Configuration for circuit breaker thresholds and timeouts."""

    failure_threshold: int = 5
    """Consecutive failures before opening the circuit."""

    reset_timeout: float = 30.0
    """Seconds to wait in OPEN before trying HALF_OPEN."""

    half_open_max_calls: int = 1
    """Number of probe calls allowed in HALF_OPEN state."""

    failure_window: float | None = None
    """Seconds a failure counts toward ``failure_threshold``. None counts every failure since the last success."""

    is_failure: Callable[[Exception], bool] | None = None
    """Whether an exception from the call means the downstream failed. False counts it as a success, such as a 404
    the downstream answered. None counts every exception. A cancel or other non-``Exception`` is always a failure."""


class CircuitBreakerError(Exception):
    """Raised when a call is rejected by an open circuit."""


class CircuitBreaker:
    """Circuit breaker with Closed/Open/HalfOpen state machine.

    Usage as context manager::

        cb = CircuitBreaker("payments", CircuitBreakerConfig(failure_threshold=3))

        with cb:
            response = call_downstream()

        # or async
        async with cb:
            response = await call_downstream()
    """

    def __init__(self, name: str, config: CircuitBreakerConfig | None = None) -> None:
        self._name = name
        self._config = config or CircuitBreakerConfig()
        self._lock = threading.Lock()
        self._state = CircuitState.CLOSED
        self._consecutive_failures = 0
        self._failure_times: deque[float] = deque()
        self._last_failure_time: float = 0.0
        self._half_open_calls = 0
        # When the newest HALF_OPEN probe was admitted.
        self._probe_admitted_at: float = 0.0

    @property
    def name(self) -> str:
        """Name identifying this circuit breaker instance."""
        return self._name

    @property
    def state(self) -> CircuitState:
        """Current circuit state.

        Auto-transitions OPEN -> HALF_OPEN when reset_timeout has elapsed.
        """
        with self._lock:
            return self._evaluate_state()

    def is_call_permitted(self) -> bool:
        """Advisory check; does NOT reserve a slot.

        TOCTOU-prone in HALF_OPEN under concurrency. Use ``with breaker:``
        or :meth:`try_acquire_probe` for atomic admission.
        """
        with self._lock:
            current = self._evaluate_state()
            if current == CircuitState.CLOSED:
                return True
            if current == CircuitState.HALF_OPEN:
                return self._half_open_calls < self._config.half_open_max_calls
            return False

    def try_acquire_probe(self) -> bool:
        """Atomically reserve a HALF_OPEN probe slot.

        On True the caller MUST eventually call :meth:`record_success` or
        :meth:`record_failure`. A slot never reported is lost once
        ``reset_timeout`` has passed since the newest probe was admitted,
        and the next caller probes again. CLOSED returns True, with no slot
        accounting, and OPEN returns False.

        Prefer :meth:`probe` (context manager) which releases the slot
        on exit regardless of whether the body raised.
        """
        with self._lock:
            current = self._evaluate_state()
            if current == CircuitState.CLOSED:
                return True
            if current == CircuitState.OPEN:
                return False
            # HALF_OPEN
            if self._half_open_calls >= self._config.half_open_max_calls:
                return False
            self._admit_probe()
            return True

    @contextmanager
    def probe(self) -> Generator[bool]:
        """Context manager wrapping :meth:`try_acquire_probe`.

        Always records success/failure on exit, even if the body raises
        before the caller could record manually. Any exception counts as a
        failure, ``asyncio.CancelledError`` and other ``BaseException``
        subclasses included, so a cancelled probe reopens the circuit and it
        probes again after ``reset_timeout``. The exception is re-raised.
        Yields the acquired flag so the caller can branch::

            with breaker.probe() as acquired:
                if not acquired:
                    return  # backoff
                response = call_downstream()
        """
        acquired = self.try_acquire_probe()
        if not acquired:
            yield False
            return
        try:
            yield True
        except BaseException as exc:
            self._record(exc)
            raise
        else:
            self.record_success()

    def record_success(self) -> None:
        """Record a successful call.

        CLOSED: resets consecutive failure count.
        HALF_OPEN: transitions to CLOSED, resets failure count.
        """
        with self._lock:
            current = self._evaluate_state()
            if current == CircuitState.CLOSED:
                self._consecutive_failures = 0
                self._failure_times.clear()
            elif current == CircuitState.HALF_OPEN:
                self._state = CircuitState.CLOSED
                self._consecutive_failures = 0
                self._failure_times.clear()
                self._half_open_calls = 0

    def record_failure(self) -> None:
        """Record a failed call.

        CLOSED: increments failure count; opens circuit at threshold.
        HALF_OPEN: transitions to OPEN immediately.
        """
        with self._lock:
            current = self._evaluate_state()
            if current == CircuitState.CLOSED:
                self._count_failure(time.monotonic())
                if self._consecutive_failures >= self._config.failure_threshold:
                    self._state = CircuitState.OPEN
                    self._last_failure_time = time.monotonic()
            elif current == CircuitState.HALF_OPEN:
                self._state = CircuitState.OPEN
                self._last_failure_time = time.monotonic()
                self._half_open_calls = 0

    def _count_failure(self, now: float) -> None:
        """Add a failure, dropping those older than ``failure_window`` when one is set."""
        window = self._config.failure_window
        if window is None:
            self._consecutive_failures += 1
            return
        self._failure_times.append(now)
        while self._failure_times and now - self._failure_times[0] > window:
            self._failure_times.popleft()
        self._consecutive_failures = len(self._failure_times)

    def reset(self) -> None:
        """Force the circuit back to CLOSED, clearing all counters."""
        with self._lock:
            self._state = CircuitState.CLOSED
            self._consecutive_failures = 0
            self._failure_times.clear()
            self._half_open_calls = 0

    # -- Sync context manager --

    def __enter__(self) -> CircuitBreaker:
        with self._lock:
            current = self._evaluate_state()
            if current == CircuitState.OPEN:
                raise CircuitBreakerError(f"Circuit breaker '{self._name}' is OPEN -- call rejected")
            if current == CircuitState.HALF_OPEN:
                if self._half_open_calls >= self._config.half_open_max_calls:
                    raise CircuitBreakerError(f"Circuit breaker '{self._name}' is HALF_OPEN -- max probe calls reached")
                self._admit_probe()
        return self

    def __exit__(self, exc_type: type | None, exc_val: BaseException | None, exc_tb: object) -> bool:
        self._record(exc_val)
        # Never swallow the exception
        return False

    # -- Async context manager --

    async def __aenter__(self) -> CircuitBreaker:
        # Delegate to sync -- lock acquisition is fast, no I/O
        return self.__enter__()

    async def __aexit__(self, exc_type: type | None, exc_val: BaseException | None, exc_tb: object) -> bool:
        return self.__exit__(exc_type, exc_val, exc_tb)

    # -- Internal --

    def _record(self, exc: BaseException | None) -> None:
        """Record the call's outcome: success with no exception or one ``is_failure`` clears, else failure."""
        classify = self._config.is_failure
        if exc is None or (isinstance(exc, Exception) and classify is not None and not classify(exc)):
            self.record_success()
        else:
            self.record_failure()

    def _evaluate_state(self) -> CircuitState:
        """Evaluate and potentially transition state.

        Must be called with ``self._lock`` held.
        """
        now = time.monotonic()
        if self._state == CircuitState.OPEN:
            if now - self._last_failure_time >= self._config.reset_timeout:
                self._state = CircuitState.HALF_OPEN
                self._half_open_calls = 0
        elif self._state == CircuitState.HALF_OPEN and self._half_open_calls:
            # Any outcome ends HALF_OPEN, so none has come for any probe once the newest is overdue.
            if now - self._probe_admitted_at >= self._config.reset_timeout:
                self._half_open_calls = 0
        return self._state

    def _admit_probe(self) -> None:
        """Take a HALF_OPEN probe slot. Must be called with ``self._lock`` held."""
        self._half_open_calls += 1
        self._probe_admitted_at = time.monotonic()
