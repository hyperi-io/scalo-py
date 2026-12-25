#  Project:      scalo
#  File:         src/scalo/resilience/reconnecting.py
#  Purpose:      Reconnect-and-retry resilience for pooled connections
#  Language:     Python
#
#  License:      Apache-2.0
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Reconnect-and-retry resilience for a POOLED connection you can rebuild.

The sibling shape to :class:`~scalo.resilience.CircuitBreaker`. Where the circuit
breaker trip-and-rejects a one-shot outbound call, this reconnects and retries a
pooled connection through a transient outage: a transient error backs off and
recovers on the next success, a CONNECTION outage additionally rebuilds the pool
between attempts and may fire a warm-up hook (extending the budget to a
cold-start window). Generic over the dependency - the caller injects the error
classifiers + a name, so it serves any pooled backend, a ClickHouse client
among them. Tracks an :class:`OutageState` a
readiness surface can read.

Callers of one instance share an outage: the warm-up hook is asked once, its
longer budget covers every caller waiting it out, and one reconnect serves every
caller that failed on the same connection.

An outage is logged when it starts, when a budget first runs out on each cause, and
when it ends. Its other lines are at debug, so a caller that retries for hours adds none.
"""

import itertools
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, TypeVar

from scalo.backoff import jitter
from scalo.logger import logger

T = TypeVar("T")


class OutageState(StrEnum):
    """A reconnecting layer's view of a dependency's availability."""

    HEALTHY = "healthy"
    TRANSIENT = "transient"
    WAKING = "waking"
    DEAD = "dead"


class ServiceUnavailable(Exception):
    """A dependency was unreachable after the resilience budget was exhausted.

    A surface maps this to 503 (retryable), never a 500/crash. ``waking`` is True
    when the outage was a known warm-up so the surface can say "warming up".
    """

    def __init__(self, message: str, *, waking: bool = False) -> None:
        super().__init__(message)
        self.waking = waking


@dataclass(slots=True)
class ResilienceConfig:
    """Back-off + budget knobs (config-cascade; NEVER hardcoded at the call site).

    Sourced from the consumer's settings so an operator can widen the budget for a
    slow cold start without a code change.
    """

    enabled: bool = True
    wait_initial: float = 0.5  # first back-off (seconds)
    wait_max: float = 10.0  # back-off cap per attempt (poll cadence once ramped)
    wait_multiplier: float = 2.0  # exponential factor
    budget_seconds: float = 60.0  # GENEROUS backstop for a transient outage
    waking_budget_seconds: float = 300.0  # extended budget once WAKING (cold start)


@dataclass(slots=True)
class _Outage:
    """One connection outage, shared by every caller waiting it out."""

    since: int
    callers: int = 0
    asker: int | None = None  # the thread running the warm-up hook
    waking: bool | None = None  # the hook's answer, None until it gives one
    ask_again: bool = False  # set when a caller gives up with others still waiting


def _cause(exc: Exception) -> tuple[type[BaseException], ...]:
    """Return the types of ``exc`` and what raised it, as its text can differ on every try."""
    types: list[type[BaseException]] = []
    seen: set[int] = set()
    link: BaseException | None = exc
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        types.append(type(link))
        link = link.__cause__
    return tuple(types)


class ReconnectingResilience:
    """Run an operation with reconnecting back-off + outage-state tracking.

    Generic over the dependency: the caller injects the classifiers and a name so
    the same engine serves any pooled backend, ClickHouse among them.

    Args:
        config: the back-off + budget knobs (config-cascade).
        name: the dependency's name, for log lines ("ClickHouse", ...).
        is_transient: True when an error is worth retrying at all (a connection
            outage OR a rate-limit); False for a genuine query/logic error, which
            surfaces immediately un-retried.
        is_reconnectable: True when an error is a CONNECTION outage (rebuild the
            pool between attempts); False for a transient-but-connected error (e.g.
            a rate-limit) where a reconnect would be wrong.
        reconnect: tears down the pooled client so the next op rebuilds a fresh one.
            Called once for the callers that failed on the same connection.
        on_connect_failure: OPTIONAL warm-up hook. Called once when a CONNECTION
            outage begins, however many callers meet it; returns True if it
            initiated a wake (extends their budgets to the cold-start window and
            flips the state to WAKING). Default None.
        unavailable_exc: the exception TYPE raised when the budget is exhausted
            (a :class:`ServiceUnavailable` subclass, so a backend keeps its own
            typed exception that its surface already catches).
        sleep / now: injectable clock (tests pass fakes so they never really sleep
            and never race a wall clock).
    """

    def __init__(
        self,
        config: ResilienceConfig,
        *,
        name: str,
        is_transient: Callable[[Exception], bool],
        is_reconnectable: Callable[[Exception], bool],
        reconnect: Callable[[], None],
        on_connect_failure: Callable[[], bool] | None = None,
        unavailable_exc: type[ServiceUnavailable] = ServiceUnavailable,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._name = name
        self._is_transient = is_transient
        self._is_reconnectable = is_reconnectable
        self._reconnect = reconnect
        self._on_connect_failure = on_connect_failure
        self._unavailable_exc = unavailable_exc
        self._sleep = sleep
        self._now = now
        # Guards everything below, and is never held across a hook or the op.
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._state = OutageState.HEALTHY
        self._sequence = itertools.count(1)
        self._outage: _Outage | None = None
        self._recovered_at = 0
        self._healthy_at = 0  # the last success, outage or not
        self._generation = 0  # which connection the pool holds, counted by finished reconnects
        self._rebuilder: int | None = None  # the thread running reconnect
        self._logged: set[object] = set()  # what this outage has logged above debug
        self._logged_since = 0
        self._logged_apart: set[object] = set()  # errors of calls that gave up while others succeed

    @property
    def state(self) -> OutageState:
        """The current outage state (read by the health/readiness surface)."""
        with self._lock:
            return self._state

    @property
    def healthy(self) -> bool:
        """True when the last operation succeeded (readiness = this)."""
        return self.state == OutageState.HEALTHY

    def _mark_dead(self, call: tuple[int, int]) -> None:
        with self._lock:
            # A peer that succeeded after this call began has shown the dependency is back.
            if call[1] > self._healthy_at:
                self._state = OutageState.DEAD

    def run(self, op: Callable[[], T]) -> T:
        """Execute *op*, retrying a TRANSIENT error with exponential back-off.

        Returns op()'s result on the first success (state -> HEALTHY). A
        non-transient error (syntax, memory, auth, exec timeout) re-raises
        immediately. A CONNECTION outage reconnects + backs off; a transient-but-
        connected error (e.g. a rate-limit) backs off WITHOUT reconnecting; either
        retries until the budget is exhausted, then raises the configured
        unavailable exception (state -> DEAD).
        """
        if not self._config.enabled:
            return op()
        call = self._start_call()
        try:
            result = op()
        except Exception as exc:
            if not self._is_transient(exc):
                raise
            return self._recover(op, exc, call)
        else:
            self._mark_healthy(call, attempts=1, was_waking=False)
            return result

    def _recover(self, op: Callable[[], T], first_exc: Exception, call: tuple[int, int]) -> T:
        """Back-off loop after the first transient failure.

        Every failure is classified. A CONNECTION outage rebuilds the pooled
        client before the next attempt (and may fire the warm-up hook); a
        transient-but-connected error just backs off - the connection is fine, so
        a reconnect/wake would be wrong.
        """
        outage: _Outage | None = None
        gave_up = False
        try:
            outage, stale = self._note_failure(first_exc, call, outage)
            if stale is not None:
                self._wake(outage, call)
            start = self._now()
            waking = outage is not None and outage.waking is True
            if not waking:
                self._log_once("WARNING", "down", f"{self._name} unavailable - backing off to retry", call)
            wait = self._config.wait_initial
            last_exc: Exception = first_exc
            # The call that raised first_exc is attempt one, so the count is calls made, not retries.
            attempts = 1

            while True:
                waking = waking or (outage is not None and outage.waking is True)
                budget = self._config.waking_budget_seconds if waking else self._config.budget_seconds
                remaining = start + budget - self._now()
                if remaining <= 0:
                    # A wake hook still running may yet grant the longer budget.
                    if not waking and self._await_wake(outage, start + self._config.waking_budget_seconds):
                        waking = True
                        continue
                    gave_up = True
                    break
                # Spread so a fleet that lost the dependency together doesn't retry in step.
                self._sleep(min(jitter(wait), remaining))
                try:
                    if stale is not None:
                        if not self._rebuild(stale, start + budget):
                            continue
                        stale = None
                    call = self._start_call()
                    attempts += 1
                    result = op()
                except Exception as exc:
                    if not self._is_transient(exc):
                        # A real (non-transient) error while probing: surface it.
                        raise
                    last_exc = exc
                    outage, failed = self._note_failure(exc, call, outage)
                    if failed is not None:
                        stale = failed
                        self._wake(outage, call)
                    wait = min(wait * self._config.wait_multiplier, self._config.wait_max)
                    continue
                else:
                    self._mark_healthy(call, attempts=attempts, was_waking=waking)
                    return result
        finally:
            self._leave(outage, gave_up=gave_up)

        self._mark_dead(call)
        self._log_once(
            "ERROR",
            _cause(last_exc),
            f"{self._name} unavailable after resilience budget exhausted",
            call,
            error=str(last_exc),
            budget_seconds=budget,
            attempts=attempts,
            was_waking=waking,
        )
        noun = "attempt" if attempts == 1 else "attempts"
        raise self._unavailable_exc(
            f"{self._name} unreachable after {budget:.0f}s ({attempts} {noun}): {last_exc}",
            waking=waking,
        ) from last_exc

    def _start_call(self) -> tuple[int, int]:
        """Return the connection a call starts on and its place in the order of events."""
        with self._lock:
            return self._generation, next(self._sequence)

    def _note_failure(
        self, exc: Exception, call: tuple[int, int], outage: _Outage | None
    ) -> tuple[_Outage | None, int | None]:
        """Classify one failed call, and return the caller's outage and the connection to rebuild, if any."""
        generation = None
        if self._is_reconnectable(exc):
            generation, started = call
            with self._lock:
                # A call that started before the last recovery failed in that outage, so it opens no new one.
                if started >= self._recovered_at:
                    if self._outage is None:
                        self._outage = _Outage(since=next(self._sequence))
                    if outage is not self._outage:
                        self._outage.callers += 1
                        outage = self._outage
        self._show_outage(call)
        return outage, generation

    def _wake(self, outage: _Outage | None, call: tuple[int, int]) -> None:
        """Ask the warm-up hook about ``outage``, unless it has answered or another caller is asking."""
        hook = self._on_connect_failure
        if hook is None:
            return
        with self._lock:
            if outage is None or outage is not self._outage or outage.asker is not None:
                return
            if outage.waking is not None and not outage.ask_again:
                return
            outage.asker = threading.get_ident()
        answer: bool | None = None
        try:
            try:
                answer = bool(hook())
            except Exception as exc:
                self._log_once(
                    "WARNING", ("hook", _cause(exc)), f"{self._name} warm-up hook failed", call, error=str(exc)
                )
                answer = False
        finally:
            # A hook that dies on a BaseException leaves no answer, so the next caller to fail asks again.
            with self._changed:
                outage.asker = None
                if answer is not None:
                    # A wake once confirmed stands, so a later "already starting" takes no budget back.
                    outage.waking, outage.ask_again = answer or outage.waking is True, False
                # Another caller may have recovered while the hook ran, and that state stands.
                if outage is self._outage:
                    self._state = OutageState.WAKING if outage.waking else OutageState.TRANSIENT
                self._changed.notify_all()
        if answer:
            self._log_once("INFO", "waking", f"{self._name} warming up (auto-wake fired) - waiting, not dead", call)

    def _await_wake(self, outage: _Outage | None, deadline: float) -> bool:
        """Wait for a running hook's answer, and return True when a wake is on or still being asked for."""
        if outage is None:
            return False
        with self._changed:
            if outage.waking:
                return True
            # A hook that calls run() must not wait for its own answer.
            if outage.asker is None or outage.asker == threading.get_ident():
                return False
            self._changed.wait_for(lambda: outage.asker is None, timeout=self._left(deadline))
            return outage.asker is not None or outage.waking is True

    def _rebuild(self, stale: int, deadline: float) -> bool:
        """Reconnect once for every caller that failed on connection ``stale``.

        Returns False when ``deadline`` passed while another caller was still reconnecting.
        """
        with self._changed:
            # A reconnect hook that calls run() must not wait for itself.
            if self._rebuilder == threading.get_ident():
                return True
            free = self._changed.wait_for(
                lambda: self._generation != stale or self._rebuilder is None, timeout=self._left(deadline)
            )
            if not free:
                return False
            if self._generation != stale:
                return True
            self._rebuilder = threading.get_ident()
        rebuilt = False
        try:
            self._reconnect()
            rebuilt = True
        finally:
            # On a failure the generation stands, so one of the waiters reconnects in its place.
            with self._changed:
                self._rebuilder = None
                self._generation += rebuilt
                self._changed.notify_all()
        return True

    def _left(self, deadline: float) -> float:
        """Return the seconds until ``deadline``, as a timeout a condition variable takes."""
        return min(max(0.0, deadline - self._now()), threading.TIMEOUT_MAX)

    def _leave(self, outage: _Outage | None, *, gave_up: bool) -> None:
        """Drop a caller from ``outage``, closing it when no caller is left waiting."""
        with self._lock:
            if outage is not None and outage is self._outage:
                outage.callers -= 1
                outage.ask_again = outage.ask_again or gave_up
                if outage.callers == 0:
                    self._outage = None

    def _show_outage(self, call: tuple[int, int]) -> None:
        with self._lock:
            if call[1] < self._healthy_at:
                return
            waking = self._outage is not None and self._outage.waking is True
            self._state = OutageState.WAKING if waking else OutageState.TRANSIENT

    def _log_once(self, level: str, key: object, message: str, call: tuple[int, int], **fields: Any) -> None:
        """Log ``message`` at ``level`` the first time this outage has ``key``, and at debug after that.

        A ``call`` a peer has succeeded since tells of an outage that may be over, so it opens none. Its
        error is still logged, once until the next success, and all else it says is at debug.
        """
        with self._lock:
            if call[1] < self._healthy_at:
                quiet = level != "ERROR" or key in self._logged_apart
                self._logged_apart.add(key)
            elif not (quiet := key in self._logged):
                if not self._logged:
                    self._logged_since = next(self._sequence)
                self._logged.add(key)
        logger.opt(depth=1).log("DEBUG" if quiet else level, message, **fields)

    def _mark_healthy(self, call: tuple[int, int], *, attempts: int, was_waking: bool) -> None:
        with self._lock:
            self._healthy_at = next(self._sequence)
            self._logged_apart.clear()
            # Only a call that started during the outage shows it has ended.
            if self._outage is not None and call[1] > self._outage.since:
                self._outage = None
                self._recovered_at = next(self._sequence)
            self._state = OutageState.HEALTHY
            recovered = bool(self._logged) and call[1] > self._logged_since
            if recovered:
                self._logged.clear()
        if recovered:
            logger.info(f"{self._name} recovered", attempts=attempts, was_waking=was_waking)
