# Project:   scalo
# File:      metrics/db.py
# Purpose:   Database query metrics helpers (context manager and decorator)
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Database query metrics helpers for explicit instrumentation.

Provides context manager and decorator for tracking DB query metrics
with any database client (ClickHouse, Postgres, MySQL, etc.).

Quick Start:
    >>> from scalo.metrics import create_metrics
    >>> from scalo.metrics.db import db_query, track_db_query
    >>>
    >>> metrics = create_metrics("myapp")
    >>>
    >>> # Context manager
    >>> with db_query(metrics, "postgres", "select"):
    ...     result = cursor.execute("SELECT * FROM users")
    >>>
    >>> # Decorator
    >>> @track_db_query(metrics, db_type="clickhouse")
    ... def run_analytics_query(query: str):
    ...     return ch_client.execute(query)

Metrics Exposed:
    - db_query_duration_seconds: Histogram with labels [db_type, operation, status]
    - db_query_total: Counter with labels [db_type, operation, status]
"""

import time
from contextlib import contextmanager
from functools import wraps
from typing import TYPE_CHECKING, Any, Callable, Generator, TypeVar
from weakref import WeakKeyDictionary

if TYPE_CHECKING:
    from .manager import MetricsManager

T = TypeVar("T")

# Each manager's duration and count metrics. Weak, because a freed manager's id() can come back as another's.
_metrics_cache: WeakKeyDictionary[MetricsManager, tuple[Any, Any]] = WeakKeyDictionary()


def _get_db_metrics(metrics: MetricsManager) -> tuple[Any, Any]:
    """Get or create DB metrics for a MetricsManager instance.

    Args:
        metrics: MetricsManager instance

    Returns:
        Tuple of (duration_histogram, query_counter)
    """
    cached = _metrics_cache.get(metrics)
    if cached is None:
        duration = metrics.histogram(
            "db_query_duration_seconds",
            "Database query duration in seconds",
            labels=["db_type", "operation", "status"],
        )
        counter = metrics.counter(
            "db_query_total",
            "Total database queries",
            labels=["db_type", "operation", "status"],
        )
        cached = _metrics_cache[metrics] = (duration, counter)
    return cached


def _operation_name(func: Callable[..., object]) -> str:
    """Return ``func.__name__``, or its type's name for a callable without one such as a ``functools.partial``."""
    return getattr(func, "__name__", None) or type(func).__name__


@contextmanager
def db_query(
    metrics: MetricsManager,
    db_type: str,
    operation: str,
) -> Generator[None]:
    """Context manager for tracking DB query metrics.

    Args:
        metrics: MetricsManager instance
        db_type: Database type (e.g., "postgres", "clickhouse", "mysql")
        operation: Operation type (e.g., "select", "insert", "update", "delete")

    Yields:
        None

    Raises:
        Exception: Re-raises any exception from the wrapped code

    Usage:
        >>> with db_query(metrics, "clickhouse", "select"):
        ...     result = ch_client.execute(query)

        >>> with db_query(metrics, "postgres", "insert"):
        ...     cursor.execute("INSERT INTO users VALUES (%s)", (data,))

    Metrics recorded:
        - db_query_duration_seconds: Query execution time
        - db_query_total: Query count, a cancelled query as an error
    """
    duration_metric, counter_metric = _get_db_metrics(metrics)

    start = time.perf_counter()
    status = "success"
    try:
        yield
    except BaseException:
        status = "error"
        raise
    finally:
        elapsed = time.perf_counter() - start
        duration_metric.labels(db_type=db_type, operation=operation, status=status).observe(elapsed)
        counter_metric.labels(db_type=db_type, operation=operation, status=status).inc()


def track_db_query(
    metrics: MetricsManager,
    db_type: str,
    operation: str | None = None,
) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """Decorator for tracking DB query methods.

    Args:
        metrics: MetricsManager instance
        db_type: Database type (e.g., "postgres", "clickhouse", "mysql")
        operation: Operation type (defaults to the function's name, or its
            type's name for a callable without one)

    Returns:
        Decorated function

    Usage:
        >>> @track_db_query(metrics, db_type="postgres")
        ... def get_user(user_id: int):
        ...     return cursor.execute("SELECT * FROM users WHERE id = %s", (user_id,))

        >>> @track_db_query(metrics, db_type="clickhouse", operation="analytics")
        ... def run_report(date_range: tuple):
        ...     return ch_client.execute(report_query, date_range)

    Metrics recorded:
        - db_query_duration_seconds: Query execution time
        - db_query_total: Query count, a cancelled query as an error
    """

    def decorator(func: Callable[..., T]) -> Callable[..., T]:
        op = operation or _operation_name(func)

        @wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> T:
            with db_query(metrics, db_type, op):
                return func(*args, **kwargs)

        return wrapper

    return decorator


def track_db_query_async(
    metrics: MetricsManager,
    db_type: str,
    operation: str | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Async decorator for tracking DB query methods.

    Args:
        metrics: MetricsManager instance
        db_type: Database type (e.g., "postgres", "clickhouse", "mysql")
        operation: Operation type (defaults to the function's name, or its
            type's name for a callable without one)

    Returns:
        Decorated async function

    Usage:
        >>> @track_db_query_async(metrics, db_type="postgres")
        ... async def get_user(user_id: int):
        ...     return await conn.fetch("SELECT * FROM users WHERE id = $1", user_id)

    Metrics recorded:
        - db_query_duration_seconds: Query execution time
        - db_query_total: Query count, a cancelled query as an error
    """

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        op = operation or _operation_name(func)

        @wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            duration_metric, counter_metric = _get_db_metrics(metrics)

            start = time.perf_counter()
            status = "success"
            try:
                return await func(*args, **kwargs)
            except BaseException:
                status = "error"
                raise
            finally:
                elapsed = time.perf_counter() - start
                duration_metric.labels(db_type=db_type, operation=op, status=status).observe(elapsed)
                counter_metric.labels(db_type=db_type, operation=op, status=status).inc()

        return wrapper

    return decorator
