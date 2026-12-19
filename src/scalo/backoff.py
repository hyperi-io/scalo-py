# Project:   scalo
# File:      backoff.py
# Purpose:   Exponential backoff with jitter and Retry-After hints
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""Exponential backoff with jitter, and a destination's ``Retry-After`` hint as the next wait.

The wait doubles with each consecutive failure up to a ceiling and is spread by +/-20% so a
fleet that lost the same dependency does not retry in lockstep. Callers keep their own
failure count and reset it on success. A destination that names its own wait gets that
wait, capped at the ceiling, because a throttled downstream can legally ask for a day.

Mirrors ``scalo::backoff`` in scalo-rs. Waits are seconds as floats.

Example:
    >>> from scalo.backoff import Backoff
    >>> schedule = Backoff(0.1, 5.0)
    >>> 0.32 <= schedule.delay(3) <= 0.48
    True
    >>> schedule.next_delay(3, retry_after=60.0)
    5.0
"""

import itertools
import random
from collections.abc import Iterator
from dataclasses import dataclass
from typing import ClassVar

from scalo._retry_after import retry_after_seconds

__all__ = ["JITTER_PCT", "MAX_DOUBLINGS", "Backoff", "hinted_delay", "jitter", "parse_retry_after"]

JITTER_PCT = 20
"""Jitter applied either side of a computed wait, as a percentage."""

MAX_DOUBLINGS = 16
"""Consecutive failures after which the wait stops doubling."""


def jitter(base: float) -> float:
    """Spread a wait by +/-``JITTER_PCT``, never below zero.

    ``random`` rather than ``secrets``: this schedules a retry, it does not protect anything.
    """
    span = base * JITTER_PCT / 100
    if span <= 0:
        return base
    return max(base + random.uniform(-span, span), 0.0)


@dataclass(frozen=True, slots=True)
class Backoff:
    """A doubling wait schedule from ``base`` to ``max`` seconds.

    Attributes:
        base: The first wait.
        max: The ceiling no wait passes, a destination's hint included.

    Raises:
        ValueError: ``base`` is negative or ``max`` is below ``base``.
    """

    base: float
    max: float

    TRANSIENT: ClassVar[Backoff]
    """A dependency expected back within seconds, such as a broker or a sink: 0.1 s doubling to 2 s."""

    def __post_init__(self) -> None:
        if self.base < 0 or self.max < self.base:
            raise ValueError(f"Backoff needs 0 <= base <= max, got base={self.base}, max={self.max}")

    def delay(self, failures: int) -> float:
        """Return the jittered wait after the ``failures``-th consecutive failure (1-based), at most ``max``."""
        doublings = min(max(failures - 1, 0), MAX_DOUBLINGS)
        wait = min(self.base * 2**doublings, self.max)
        # Jitter widens either side, so a wait at the ceiling could pass it.
        return min(jitter(wait), self.max)

    def next_delay(self, failures: int, retry_after: float | None = None) -> float:
        """Return the destination's ``retry_after`` hint, unjittered and capped at ``max``, else :meth:`delay`."""
        if retry_after is not None:
            return min(max(retry_after, 0.0), self.max)
        return self.delay(failures)

    def delays(self) -> Iterator[float]:
        """Yield the waits after the first, second and later failures, without end. Slice it to bound retries."""
        return (self.delay(failures) for failures in itertools.count(1))


Backoff.TRANSIENT = Backoff(0.1, 2.0)


def hinted_delay(advertised: float | None, candidate: float | None, ceiling: float) -> float | None:
    """Return the destination's ``advertised`` wait capped at ``ceiling`` when the schedule granted ``candidate``.

    A ``candidate`` of None means the retry budget is spent, and that stands whatever the
    destination advertised: a hint paces an attempt the schedule granted and never grants another.
    """
    if advertised is not None and candidate is not None:
        return min(max(advertised, 0.0), ceiling)
    return candidate


def parse_retry_after(value: str) -> float | None:
    """Return the wait an HTTP ``Retry-After`` value asks for, 0 for a past date, None when it is neither form."""
    return retry_after_seconds(value)
