"""Unified metrics manager with backend abstraction.

Provides backend-agnostic API for application metrics.
Default backend is OpenTelemetry with dual export (OTLP push + Prometheus scrape).
Falls back to Prometheus-only if OTel packages are not installed.
"""

import atexit
import copy
import functools
import re
import sys
from collections.abc import Callable, Collection, Mapping
from typing import TYPE_CHECKING, Any

from .._aliases import renamed_section
from .._env_compat import control_var, lower_keys
from .._env_compat import metric_prefix as _resolve_metric_prefix
from ..logger import logger
from .base import MetricsBackend, NullBackend

if TYPE_CHECKING:
    from ..plugins import Plugins

BUILT_IN_BACKENDS = ("opentelemetry", "prometheus")

_PREFIX_RE = re.compile(r"[a-z][a-z0-9_]*[a-z0-9]|[a-z]")


class MetricsManager:
    """Unified metrics manager that wraps backend implementations.

    Provides consistent API regardless of backend (Prometheus, OpenTelemetry, etc.).

    **Lifecycle Management:**

    Each backend handles its own lifecycle:
    - **Prometheus**: Runs background thread for process/container metrics collection
    - **OpenTelemetry**: Runs periodic exporter for pushing metrics to collector

    Both automatically start/stop services as needed.

    Example:
        >>> from scalo.metrics import create_metrics
        >>>
        >>> # Default backend (Prometheus)
        >>> metrics = create_metrics("myapp")
        >>>
        >>> # Or specify backend
        >>> metrics = create_metrics("myapp", backend="opentelemetry")
        >>>
        >>> # Same API regardless of backend
        >>> metrics.counter("requests", "Total requests").inc()
        >>> metrics.gauge("queue_size", "Queue depth").set(42)
        >>> metrics.histogram("latency", "Request latency").observe(0.123)
    """

    _exit_hook: Callable[[], None] | None = None
    """Stops a backend of the app's own as the process ends."""

    def __init__(
        self,
        app_name: str,
        backend: str | None = None,
        enable_auto_update: bool = True,
        update_interval: float = 5,
        backend_config: dict[str, Any] | None = None,
        metric_prefix: str | None = None,
        plugins: Plugins | None = None,
    ):
        """Initialize metrics manager.

        Args:
            app_name: Application name
            backend: "prometheus", "opentelemetry" or a name in ``plugins`` (defaults to config)
            enable_auto_update: Start background metric updates (Prometheus only)
            update_interval: Seconds between updates (Prometheus only)
            backend_config: Backend-specific configuration
            metric_prefix: Platform prefix for scalo's built-in metric groups
                (e.g. "myapp"). Defaults to the process-wide ``metric_prefix()``
                (bare "" unless set via ``set_metric_prefix`` / ``METRIC_PREFIX``).
            plugins: The app's own backends.
        """
        self.app_name = app_name
        self.update_interval = update_interval
        self.backend_config = backend_config or {}
        # The metric namespace: a single value (bare "" by default) applied to
        # every metric this manager creates. Mirrors the env-prefix rule.
        # Resolution: explicit arg > set_metric_prefix/METRIC_PREFIX > config
        # metrics.namespace > bare.
        self.metric_prefix = self._resolve_namespace(metric_prefix).rstrip("_")

        # Determine backend: explicit param > env var > backend_config > config file > default (opentelemetry)
        if backend is None:
            backend = chosen_backend(lower_keys(self.backend_config))
        if backend is None:
            try:
                backend = chosen_backend(_settings_metrics())
            except Exception:
                backend = None
        self._backend_chosen = backend is not None
        if backend is None:
            backend = "opentelemetry"

        self._actual_backend = backend  # Will be updated if fallback occurs
        self._backend = self._create_backend(backend, app_name, enable_auto_update, update_interval, plugins)
        self._backend.metric_prefix = self.metric_prefix

        # Expose backend-specific attributes (for backward compatibility)
        if hasattr(self._backend, "process"):
            self.process = self._backend.process
        if hasattr(self._backend, "container"):
            self.container = self._backend.container
        if hasattr(self._backend, "http"):
            self.http = self._backend.http

        if self.enabled:
            logger.info(f"Metrics initialized: backend={self._actual_backend}, app={app_name}")

    @staticmethod
    def _resolve_namespace(explicit: str | None) -> str:
        """Resolve the metric namespace.

        Priority: explicit arg > set_metric_prefix / METRIC_PREFIX env >
        config ``metrics.namespace`` > bare "".
        """
        if explicit is not None:
            return explicit
        from_override = _resolve_metric_prefix()
        if from_override:
            return from_override
        try:
            ns = _settings_metrics().get("namespace", "")
            if isinstance(ns, str) and ns:
                return ns
        except Exception:
            pass
        return ""

    def _create_backend(
        self,
        backend: str,
        app_name: str,
        enable_auto_update: bool,
        update_interval: float,
        plugins: Plugins | None,
    ) -> MetricsBackend:
        """Build the backend, or Prometheus when the one asked for can't be.

        Args:
            backend: The backend's name.
            app_name: Application name.
            enable_auto_update: Collect on a timer (Prometheus only).
            update_interval: Seconds between collections (Prometheus only).
            plugins: The app's own backends.

        Returns:
            The backend.
        """
        registered = plugins.metrics if plugins else {}
        runs_on = running_backend(backend, registered)

        def build_own(name: str) -> MetricsBackend:
            built = registered[name](app_name, backend_section(name, self.backend_config))
            # It may hold values that only its stop sends.
            self._exit_hook = functools.partial(_stop_at_exit, built)
            atexit.register(self._exit_hook)
            self._actual_backend = name
            return built

        if runs_on != backend and (backend != "opentelemetry" or self._backend_chosen):
            if backend == "opentelemetry":
                logger.error("OpenTelemetry backend not available. Install with: pip install scalo[metrics]")
            else:
                supported = ", ".join(sorted({*BUILT_IN_BACKENDS, *registered}))
                logger.error(f"Unknown metrics backend: {backend}. Supported: {supported}")
            logger.warning("Falling back to Prometheus backend")
        if runs_on in registered:
            return build_own(runs_on)
        if runs_on == "opentelemetry":
            from .opentelemetry_backend import OpenTelemetryBackend

            return OpenTelemetryBackend(app_name=app_name, config=self.backend_config)
        from .prometheus_backend import PrometheusBackend

        self._actual_backend = "prometheus"
        return PrometheusBackend(
            app_name=app_name,
            enable_auto_update=enable_auto_update,
            update_interval=update_interval,
            config=self.backend_config,
        )

    @property
    def backend_name(self) -> str:
        """Get actual backend name (after any fallbacks)."""
        return self._actual_backend

    @property
    def enabled(self) -> bool:
        """Check if metrics backend is enabled."""
        return self._backend.enabled

    def _ns(self, name: str) -> str:
        """Apply the configured metric namespace to ``name``.

        ``"records_received_total"`` -> ``"myapp_records_received_total"`` when
        the namespace is "myapp"; unchanged when the namespace is bare (""). The
        single namespace is applied uniformly to every metric created through
        this manager -- built-in groups and the app's own metrics alike --
        mirroring the env-prefix rule (see scalo-rs metrics parity).
        """
        return f"{self.metric_prefix}_{name}" if self.metric_prefix else name

    def scoped(self, prefix: str) -> MetricsManager:
        """Return a view of this manager that puts ``prefix_`` after the namespace on every metric it creates.

        The view shares the backend, so its metrics export with the rest. An empty
        ``prefix`` returns this manager.

        Args:
            prefix: Lowercase letters, digits and underscores, starting with a letter.

        Raises:
            ValueError: ``prefix`` is not a valid metric name part.
        """
        if not prefix:
            return self
        if not _PREFIX_RE.fullmatch(prefix):
            raise ValueError(f"metric prefix {prefix!r} must match {_PREFIX_RE.pattern}")
        view = copy.copy(self)
        view.metric_prefix = f"{self.metric_prefix}_{prefix}" if self.metric_prefix else prefix
        return view

    def counter(self, name: str, description: str, labels: list[str] | None = None) -> Any:
        """Create or get a Counter metric.

        Counter is for values that only increase (requests, errors, etc.).

        Args:
            name: Metric name
            description: Human-readable description
            labels: Optional label names

        Returns:
            Counter instance

        Example:
            >>> requests = metrics.counter("api_requests", "Total requests", ["method", "status"])
            >>> requests.labels(method="GET", status="200").inc()
        """
        return self._backend.counter(self._ns(name), description, labels)

    def gauge(self, name: str, description: str, labels: list[str] | None = None) -> Any:
        """Create or get a Gauge metric.

        Gauge is for values that can go up and down (queue size, etc.).

        Args:
            name: Metric name
            description: Human-readable description
            labels: Optional label names

        Returns:
            Gauge instance

        Example:
            >>> queue_size = metrics.gauge("queue_size", "Items in queue")
            >>> queue_size.set(42)
            >>> queue_size.inc()
            >>> queue_size.dec(5)
        """
        return self._backend.gauge(self._ns(name), description, labels)

    def observable_gauge(self, name: str, description: str, callback: Callable[[], float | None]) -> bool:
        """Register a gauge whose value *callback* reads at every collection.

        Args:
            name: Metric name (prefixed like every other metric)
            description: Human-readable description
            callback: Reads the current value; None reports nothing that collection

        Returns:
            Whether the backend registered it. Only the OpenTelemetry backend does.
        """
        return self._backend.observable_gauge(self._ns(name), description, callback)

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
            Histogram instance

        Example:
            >>> latency = metrics.histogram("request_latency", "Request latency in seconds")
            >>> latency.observe(0.123)
        """
        return self._backend.histogram(self._ns(name), description, labels, buckets)

    @property
    def metrics(self) -> bytes:
        """Get metrics in backend's native format (bytes for HTTP response).

        Example:
            >>> from fastapi import Response
            >>> @app.get("/metrics")
            >>> def metrics_endpoint():
            >>>     return Response(
            >>>         content=metrics.metrics,
            >>>         media_type=metrics.content_type
            >>>     )
        """
        if not self.enabled:
            return b"# Metrics not available\n"
        return self._backend.get_metrics()

    @property
    def metrics_text(self) -> str:
        """Get metrics as text string (decoded from bytes)."""
        return self.metrics.decode("utf-8")

    @property
    def content_type(self) -> str:
        """HTTP content type for metrics endpoint."""
        if not self.enabled:
            return "text/plain"
        return self._backend.get_content_type()

    # Backward compatibility - keep old method names
    def get_metrics(self) -> bytes:
        """Deprecated: Use .metrics property instead."""
        return self.metrics

    def get_metrics_text(self) -> str:
        """Deprecated: Use .metrics_text property instead."""
        return self.metrics_text

    def get_content_type(self) -> str:
        """Deprecated: Use .content_type property instead."""
        return self.content_type

    def start_auto_update(self) -> None:
        """Start background metric updates (Prometheus only)."""
        if self.enabled:
            if self._exit_hook is not None:
                atexit.unregister(self._exit_hook)
                atexit.register(self._exit_hook)
            self._backend.start_auto_update()

    def stop_auto_update(self) -> None:
        """Stop background metric updates. On OTel this flushes and stops the readers."""
        if self._exit_hook is not None:
            atexit.unregister(self._exit_hook)
        # One that turned itself off can still have a thread to end.
        self._backend.stop_auto_update()

    def update(self) -> None:
        """Update metrics immediately (Prometheus only)."""
        if self.enabled:
            self._backend.update()


class NullMetricsManager(MetricsManager):
    """A manager whose every instrument is a :class:`~scalo.metrics.base.NoOpMetric`, for when metrics are off.

    Code that takes a manager registers on this one the same way, so it needs no
    ``if manager is None`` check. It exports nothing and starts no thread.
    """

    def __init__(self, app_name: str = "", metric_prefix: str | None = None) -> None:
        """Build a manager on :class:`~scalo.metrics.base.NullBackend`.

        Args:
            app_name: Application name.
            metric_prefix: The namespace, used only by :meth:`scoped` views. Bare by default.
        """
        self.app_name = app_name
        self.update_interval = 0
        self.backend_config = {}
        self.metric_prefix = (metric_prefix or "").rstrip("_")
        self._actual_backend = "none"
        self._backend = NullBackend(app_name)


def create_metrics(
    app_name: str = "app",
    backend: str | None = None,
    enable_auto_update: bool = True,
    update_interval: float = 5,
    backend_config: dict[str, Any] | None = None,
    metric_prefix: str | None = None,
    plugins: Plugins | None = None,
) -> MetricsManager:
    """Create metrics manager with sensible defaults.

    Args:
        app_name: Application name
        backend: "prometheus", "opentelemetry" or a name in ``plugins`` (defaults to config)
        enable_auto_update: Start background updates (Prometheus only)
        update_interval: Seconds between updates (Prometheus only)
        backend_config: Backend-specific configuration
        metric_prefix: Platform prefix for scalo's built-in metric groups, as
            for :class:`MetricsManager`
        plugins: The app's own backends, from :class:`scalo.plugins.Plugins`

    Returns:
        MetricsManager instance

    Example:
        >>> # Default backend (Prometheus)
        >>> metrics = create_metrics("myapp")
        >>>
        >>> # OpenTelemetry backend
        >>> metrics = create_metrics("myapp", backend="opentelemetry")
        >>>
        >>> # With custom config
        >>> metrics = create_metrics(
        ...     "myapp",
        ...     backend="opentelemetry",
        ...     backend_config={"endpoint": "http://otel-collector:4318"}
        ... )
    """
    return MetricsManager(
        app_name=app_name,
        backend=backend,
        enable_auto_update=enable_auto_update,
        update_interval=update_interval,
        backend_config=backend_config,
        metric_prefix=metric_prefix,
        plugins=plugins,
    )


def chosen_backend(metrics_config: Mapping[str, Any]) -> str | None:
    """Return the backend ``METRICS_BACKEND`` names, else ``metrics.backend``, or None when neither is set."""
    named = control_var("METRICS_BACKEND") or metrics_config.get("backend")
    if not named:
        return None
    # By its type alone, because the name is logged and a section can hold a login.
    return named if isinstance(named, str) else f"<{type(named).__name__}>"


def running_backend(chosen: str | None, registered: Collection[str]) -> str:
    """Return the backend that runs when ``chosen`` is asked for.

    Args:
        chosen: The backend's name, or None for the default.
        registered: The names of the app's own backends.

    Returns:
        ``chosen``, or ``prometheus`` when it is unknown or is OpenTelemetry without its SDK.
    """
    name = "opentelemetry" if chosen is None else chosen
    if name in registered:
        return name
    if name != "opentelemetry":
        return "prometheus"
    # Only here, because this loads the OpenTelemetry SDK.
    from .opentelemetry_backend import OTEL_AVAILABLE

    return name if OTEL_AVAILABLE else "prometheus"


def _stop_at_exit(backend: MetricsBackend) -> None:
    """Stop a backend as the process ends, naming only the type of an error, which Python would print whole."""
    try:
        backend.stop_auto_update()
    except Exception as error:
        print(f"the metrics backend failed to stop: {type(error).__name__}", file=sys.stderr)


def section_key(name: str) -> str:
    """Return the key under ``metrics`` that holds the settings of the backend called ``name``."""
    return "otel" if name == "opentelemetry" else name


def backend_section(name: str, metrics_config: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return the settings a backend of the app's own is built from, its keys in lower case.

    Args:
        name: The name it is registered under.
        metrics_config: The ``metrics`` section.

    Returns:
        ``metrics.<name>``, or ``metrics.otel`` over the older ``metrics.opentelemetry`` for a backend that
        replaces ``opentelemetry``.

    Raises:
        ValueError: The section holds something other than settings.
    """
    sections = {key: lower_keys(metrics_config).get(key) for key in dict.fromkeys((section_key(name), name))}
    for key, section in sections.items():
        if section is not None and not isinstance(section, Mapping):
            raise ValueError(f"metrics.{key} must be a section of settings, not a {type(section).__name__}")
    if name == "opentelemetry":
        return lower_keys(renamed_section(sections["otel"], sections[name], "metrics.otel", "metrics.opentelemetry"))
    return lower_keys(sections[name])


def _settings_metrics() -> Any:
    """Return the ``metrics`` section of the module-level settings.

    A ServiceApp adopts its config there, prefix and config file included, so a
    fresh get_config() would read a different cascade.
    """
    from ..config import settings

    return settings.get("metrics", {}) or {}
