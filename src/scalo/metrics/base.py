"""Base abstractions for metrics backends.

This module provides abstract base classes for metrics backends,
enabling backend-agnostic instrumentation.
"""

from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any


class MetricsBackend(ABC):
    """Abstract base for metrics backends (Prometheus, OpenTelemetry, etc.).

    Provides unified API for creating and managing metrics regardless
    of underlying implementation.
    """

    def __init__(self, app_name: str, config: dict[str, Any] | None = None):
        """Initialize metrics backend.

        Args:
            app_name: Application name for metric labels
            config: Backend-specific configuration
        """
        self.app_name = app_name
        self.config = config or {}
        self.enabled = True
        # The owning manager's namespace, set after construction. Backends that
        # map names need it to find the unprefixed name.
        self.metric_prefix = ""

    @abstractmethod
    def counter(self, name: str, description: str, labels: list[str] | None = None) -> Any:
        """Create or get a Counter metric.

        Counter is for values that only increase (requests, errors, etc.).

        Args:
            name: Metric name
            description: Human-readable description
            labels: Optional label names

        Returns:
            Counter instance (backend-specific)
        """

    @abstractmethod
    def gauge(self, name: str, description: str, labels: list[str] | None = None) -> Any:
        """Create or get a Gauge metric.

        Gauge is for values that can go up and down (queue size, etc.).

        Args:
            name: Metric name
            description: Human-readable description
            labels: Optional label names

        Returns:
            Gauge instance (backend-specific)
        """

    def observable_gauge(self, name: str, description: str, callback: Callable[[], float | None]) -> bool:
        """Register a gauge whose value *callback* reads at every collection.

        The callback returns None to report nothing for that collection.

        Args:
            name: Metric name
            description: Human-readable description
            callback: Reads the current value

        Returns:
            False here: this backend has no per-collection read, so nothing is
            registered. Backends that support it override this and return True.
        """
        return False

    @abstractmethod
    def histogram(
        self,
        name: str,
        description: str,
        labels: list[str] | None = None,
        buckets: tuple[float, ...] | None = None,
    ) -> Any:
        """Create or get a Histogram metric.

        Histogram tracks distribution of values (latency, size, etc.).

        Args:
            name: Metric name
            description: Human-readable description
            labels: Optional label names
            buckets: Optional bucket boundaries

        Returns:
            Histogram instance (backend-specific)
        """

    @abstractmethod
    def get_metrics(self) -> bytes:
        """Get metrics in backend's native format.

        Returns:
            Metrics as bytes (ready for HTTP response)
        """

    @abstractmethod
    def get_content_type(self) -> str:
        """Get HTTP content type for metrics endpoint.

        Returns:
            Content-Type string
        """

    @abstractmethod
    def start_auto_update(self) -> None:
        """Start background metric collection (if applicable)."""

    @abstractmethod
    def stop_auto_update(self) -> None:
        """Stop background metric collection (if applicable)."""

    @abstractmethod
    def update(self) -> None:
        """Update metrics immediately (if applicable)."""


class NoOpMetric:
    """No-op metric for when backend is disabled or unavailable."""

    def inc(self, *args, **kwargs):
        """No-op increment."""

    def dec(self, *args, **kwargs):
        """No-op decrement."""

    def set(self, *args, **kwargs):
        """No-op set."""

    def observe(self, *args, **kwargs):
        """No-op observe."""

    def info(self, *args, **kwargs):
        """No-op info."""

    def labels(self, *args, **kwargs):
        """No-op labels."""
        return self

    def time(self, *args, **kwargs):
        """No-op timer context manager."""
        return self

    count_exceptions = track_inprogress = time

    def set_to_current_time(self, *args, **kwargs):
        """No-op set to the current time."""

    def set_function(self, *args, **kwargs):
        """No-op set_function."""

    def remove(self, *args, **kwargs):
        """No-op remove."""

    remove_by_labels = clear = remove

    def __call__(self, function):
        """Return ``function`` as it is, where ``time()`` or its like is a decorator."""
        return function

    def __enter__(self):
        """No-op context manager entry."""
        return self

    def __exit__(self, *args):
        """No-op context manager exit."""


class NullBackend(MetricsBackend):
    """A backend that records nothing: every instrument is a :class:`NoOpMetric`."""

    def __init__(self, app_name: str = "") -> None:
        super().__init__(app_name)
        self.enabled = False

    def counter(self, name: str, description: str, labels: list[str] | None = None) -> Any:
        """Return a :class:`NoOpMetric`."""
        return NoOpMetric()

    def gauge(self, name: str, description: str, labels: list[str] | None = None) -> Any:
        """Return a :class:`NoOpMetric`."""
        return NoOpMetric()

    def histogram(
        self,
        name: str,
        description: str,
        labels: list[str] | None = None,
        buckets: tuple[float, ...] | None = None,
    ) -> Any:
        """Return a :class:`NoOpMetric`."""
        return NoOpMetric()

    def get_metrics(self) -> bytes:
        """Return no metrics."""
        return b""

    def get_content_type(self) -> str:
        """Return the Prometheus text content type."""
        return "text/plain; version=0.0.4; charset=utf-8"

    def start_auto_update(self) -> None:
        """Do nothing."""

    def stop_auto_update(self) -> None:
        """Do nothing."""

    def update(self) -> None:
        """Do nothing."""
