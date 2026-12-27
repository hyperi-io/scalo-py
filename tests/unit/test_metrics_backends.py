"""
Tests for metrics backend abstraction.

Tests both Prometheus and OpenTelemetry backends with unified API.
"""

import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from scalo.logger import logger
from scalo.metrics import create_metrics
from scalo.metrics.base import NoOpMetric
from scalo.metrics.opentelemetry_backend import OpenTelemetryBackend
from scalo.metrics.prometheus import PrometheusMetrics
from scalo.metrics.prometheus_backend import PrometheusBackend


@pytest.fixture
def caplog_loguru():
    """The lines logged while the test runs."""
    lines: list[str] = []
    sink = logger.add(lines.append, format="{message}")
    yield lines
    logger.remove(sink)


class TestPrometheusBackend:
    """Test Prometheus backend implementation."""

    def test_create_with_prometheus_backend(self):
        """Test creating metrics with explicit Prometheus backend."""
        metrics = create_metrics("test-app", backend="prometheus")

        assert metrics.enabled
        assert metrics.backend_name == "prometheus"

    def test_counter_creation(self):
        """Test counter creation with Prometheus backend."""
        metrics = create_metrics("test-app", backend="prometheus")

        counter = metrics.counter("test_requests", "Test requests")
        assert counter is not None

        # Test increment
        counter.inc()
        counter.inc(5)

    def test_a_label_value_with_a_lone_surrogate_does_not_break_the_scrape(self):
        metrics = PrometheusMetrics(enable_auto_update=False)
        counter = metrics.counter("tenant_total", "Records per tenant", ["tenant"])
        counter.labels("a\udc80").inc()
        counter.labels("a\udc81").inc(3)
        counter.labels("ok").inc(2)

        lines = metrics.get_metrics_text().splitlines()

        assert 'tenant_total{tenant="a\\\\udc80"} 1.0' in lines
        assert 'tenant_total{tenant="a\\\\udc81"} 3.0' in lines
        assert 'tenant_total{tenant="ok"} 2.0' in lines
        assert any(line.startswith("process_") for line in lines)

    @pytest.mark.parametrize(
        ("first_kind", "first", "second_kind", "second"),
        [
            ("counter", "queue.depth", "gauge", "queue_depth_total"),
            ("gauge", "queue_depth_total", "counter", "queue.depth"),
            ("histogram", "latency.seconds", "gauge", "latency_seconds_bucket"),
            ("info", "build", "gauge", "build.info"),
        ],
    )
    def test_a_suffixed_series_name_counts_as_a_collision(self, first_kind, first, second_kind, second):
        metrics = PrometheusMetrics(enable_auto_update=False)
        getattr(metrics, first_kind)(first, "first")

        with pytest.raises(ValueError, match="is exposed as"):
            getattr(metrics, second_kind)(second, "second")
        assert second not in metrics._custom_metrics

    def test_a_name_a_built_in_group_writes_is_refused(self):
        metrics = PrometheusMetrics(enable_auto_update=False)

        with pytest.raises(ValueError, match="is exposed as 'http_requests"):
            metrics.counter("http.requests", "clashes with the HTTP group")

    def test_a_metric_that_fails_to_build_leaves_its_name_free(self):
        metrics = PrometheusMetrics(enable_auto_update=False)

        with pytest.raises(ValueError, match="Reserved label"):
            metrics.counter("jobs.total", "bad label", ["__reserved"])
        assert metrics.counter("jobs_total", "good", ["kind"]) is metrics._custom_metrics["jobs_total"]

    @pytest.mark.parametrize(
        ("first", "second"),
        [
            ("temp\u00e9rature_total", "temp_rature_total"),
            ("temp_rature_total", "temp\u00e9rature_total"),
            ("queue.depth", "queue_depth"),
        ],
    )
    @pytest.mark.parametrize("kind", ["counter", "gauge", "histogram", "summary"])
    def test_two_names_exposed_as_one_are_refused(self, first, second, kind):
        metrics = PrometheusMetrics(enable_auto_update=False)
        getattr(metrics, kind)(first, "first")

        with pytest.raises(ValueError, match="is exposed as"):
            getattr(metrics, kind)(second, "second")
        assert getattr(metrics, kind)(first, "first again") is metrics._custom_metrics[first]

    def test_gauge_creation(self):
        """Test gauge creation with Prometheus backend."""
        metrics = create_metrics("test-app", backend="prometheus")

        gauge = metrics.gauge("test_queue_size", "Test queue size")
        assert gauge is not None

        # Test set/inc/dec
        gauge.set(42)
        gauge.inc()
        gauge.dec(2)

    def test_histogram_creation(self):
        """Test histogram creation with Prometheus backend."""
        metrics = create_metrics("test-app", backend="prometheus")

        histogram = metrics.histogram("test_latency", "Test latency")
        assert histogram is not None

        # Test observe
        histogram.observe(0.123)
        histogram.observe(0.456)

    def test_get_metrics_prometheus(self):
        """Test getting metrics in Prometheus format."""
        metrics = create_metrics("test-app", backend="prometheus")

        # Create some metrics
        counter = metrics.counter("test_total", "Test total")
        counter.inc()

        # Get metrics
        metrics_bytes = metrics.get_metrics()
        assert isinstance(metrics_bytes, bytes)
        assert b"test_total" in metrics_bytes or b"Prometheus" in metrics_bytes

    def test_content_type_prometheus(self):
        """Test Prometheus content type."""
        metrics = create_metrics("test-app", backend="prometheus")

        content_type = metrics.get_content_type()
        assert "text" in content_type.lower() or "prometheus" in content_type.lower()

    def test_backward_compatibility_prometheus_metrics(self):
        """Test backward compatibility with PrometheusMetrics."""
        from scalo.metrics import PrometheusMetrics

        # Old API should still work
        metrics = PrometheusMetrics("test-app", enable_auto_update=False)

        assert metrics.enabled
        counter = metrics.counter("old_style_counter", "Old style")
        counter.inc()


try:
    import opentelemetry  # noqa: F401

    OTEL_INSTALLED = True
except ImportError:
    OTEL_INSTALLED = False

otel_required = pytest.mark.skipif(not OTEL_INSTALLED, reason="OpenTelemetry not installed")

# Runs in its own interpreter because OTel lets a process set the global
# MeterProvider once, so a backend built earlier in this run would own the meter.
_GAUGE_EXPORT_SCRIPT = """
from scalo.metrics import create_metrics

metrics = create_metrics("gauge-export", backend="opentelemetry")
depth = metrics.gauge("queue_depth", "Queue depth", labels=["shard"])
depth.labels(shard="a").set(7)
depth.labels(shard="a").inc(3)
depth.labels(shard="a").dec(1)
depth.set(5)
metrics.counter("jobs_total", "Jobs").inc()
metrics.histogram("batch_rows", "Rows in a batch").observe(3)
metrics.observable_gauge("open_files", "Open files", lambda: 4.0)
metrics.update()
metrics.update()
print(metrics.get_metrics().decode())
"""


class _OtlpServer(ThreadingHTTPServer):
    """Local OTLP/HTTP endpoint that keeps every export body posted to it."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _OtlpHandler)
        self.bodies: list[bytes] = []


class _OtlpHandler(BaseHTTPRequestHandler):
    """Records an OTLP/HTTP export body and acknowledges it."""

    server: _OtlpServer  # ty: ignore[incompatible-mutable-override]  # the handler reads server, never writes it

    def do_POST(self) -> None:
        length = int(self.headers["Content-Length"])
        self.server.bodies.append(self.rfile.read(length))
        self.send_response(200)
        self.end_headers()


def _run_export_script(script: str) -> tuple[subprocess.CompletedProcess, list[bytes]]:
    """Run *script* in a fresh interpreter pushing OTLP/HTTP to a local receiver."""
    server = _OtlpServer()
    threading.Thread(daemon=True, target=server.serve_forever).start()
    env = {
        **{key: value for key, value in os.environ.items() if not key.startswith("OTEL_")},
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
    }
    try:
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            check=False,
            encoding="utf-8",
            env=env,
            errors="replace",
            text=True,
            timeout=60,
        )
    finally:
        server.shutdown()
        server.server_close()
    return result, server.bodies


_HISTOGRAM_EXPORT_SCRIPT = """
from scalo.metrics import create_metrics

metrics = create_metrics("histogram-export", backend="opentelemetry")
metrics.histogram("chosen_duration_seconds", "Chosen buckets", buckets=(0.1, 0.5, 2.0)).observe(0.3)
metrics.histogram("default_duration_seconds", "Default buckets").observe(0.3)
metrics.update()
"""


def _exported_metrics(bodies: list[bytes], name: str) -> list:
    """Every metric called *name* across the OTLP export requests in *bodies*."""
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

    found = []
    for body in bodies:
        request = ExportMetricsServiceRequest()
        request.ParseFromString(body)
        for resource_metrics in request.resource_metrics:
            for scope_metrics in resource_metrics.scope_metrics:
                found.extend(metric for metric in scope_metrics.metrics if metric.name == name)
    return found


class TestOpenTelemetryBackend:
    """Test OpenTelemetry backend implementation."""

    def test_create_with_otel_backend(self):
        """Test creating metrics with OpenTelemetry backend."""
        try:
            metrics = create_metrics("test-app", backend="opentelemetry")
            assert metrics.backend_name == "opentelemetry"
        except ImportError:
            pytest.skip("OpenTelemetry not installed")

    @otel_required
    def test_counter_prometheus_style_api(self):
        """OTel counter supports .labels().inc() (prometheus-client style)."""
        metrics = create_metrics("otel-prom-api-1", backend="opentelemetry")
        if not metrics.enabled:
            pytest.skip("OpenTelemetry backend not enabled")

        counter = metrics.counter("otel_http_requests_total", "Requests", labels=["method", "status"])
        assert counter is not None

        # prometheus-client style -- must not raise
        counter.labels(method="GET", status="200").inc()
        counter.labels(method="POST", status="201").inc(3)

        # Unlabelled shorthand
        counter.inc()

        # Native OTel add() passthrough still works
        counter.add(1)

    @otel_required
    def test_gauge_prometheus_style_api(self):
        """OTel gauge supports .labels().set()/.inc()/.dec()."""
        metrics = create_metrics("otel-prom-api-2", backend="opentelemetry")
        if not metrics.enabled:
            pytest.skip("OpenTelemetry backend not enabled")

        gauge = metrics.gauge("otel_queue_size", "Queue depth", labels=["queue"])
        assert gauge is not None

        # Labelled
        gauge.labels(queue="default").set(42)
        gauge.labels(queue="default").inc(5)
        gauge.labels(queue="default").dec(2)

        # Unlabelled
        gauge.set(10)
        gauge.inc()
        gauge.dec()

    @otel_required
    def test_gauge_set_is_absolute(self):
        """Gauge .set() is absolute, not a delta -- subsequent reads reflect the set value."""
        from scalo.metrics.opentelemetry_backend import OtelGaugeAdapter

        metrics = create_metrics("otel-prom-api-3", backend="opentelemetry")
        if not metrics.enabled:
            pytest.skip("OpenTelemetry backend not enabled")

        gauge = metrics.gauge("otel_abs_gauge", "Absolute gauge")

        # Internal state tracking must reflect absolute values
        assert isinstance(gauge, OtelGaugeAdapter)
        gauge.set(100)
        key = ()  # no attributes
        assert gauge._current[key]._value == 100.0
        gauge.set(50)
        assert gauge._current[key]._value == 50.0

    @otel_required
    def test_gauge_exports_as_otlp_gauge(self):
        """A gauge reaches the collector as an OTLP Gauge holding its current value, on every export."""
        result, bodies = _run_export_script(script=_GAUGE_EXPORT_SCRIPT)

        assert result.returncode == 0, result.stderr
        exported = _exported_metrics(bodies=bodies, name="queue_depth")
        # A value set once, like a service's info or start time, must survive the
        # exports after the one it was set in, or liveness sees the service vanish.
        assert len(exported) >= 2, f"queue_depth in {len(exported)} export(s): {result.stderr!r}"

        for metric in exported:
            assert metric.WhichOneof("data") == "gauge"
            values = {}
            for point in metric.gauge.data_points:
                labels = tuple((attribute.key, attribute.value.string_value) for attribute in point.attributes)
                values[labels] = point.as_double
            assert values == {(("shard", "a"),): 9.0, (): 5.0}

        # Prometheus stores a pushed gauge with the unit "1" as `<name>_ratio`.
        for name in ("queue_depth", "open_files", "jobs_total", "batch_rows"):
            assert {metric.unit for metric in _exported_metrics(bodies=bodies, name=name)} == {""}, name
        for name in ("queue_depth", "open_files", "jobs_total", "batch_rows_count"):
            assert re.search(rf"^{name}[{{ ]", result.stdout, re.MULTILINE), f"{name} not on /metrics"

    @otel_required
    def test_histogram_exports_its_buckets_in_seconds(self):
        """Histogram buckets reach the collector as given, and default to seconds, not milliseconds."""
        from prometheus_client.metrics import Histogram

        result, bodies = _run_export_script(script=_HISTOGRAM_EXPORT_SCRIPT)

        assert result.returncode == 0, result.stderr
        chosen = _exported_metrics(bodies=bodies, name="chosen_duration_seconds")
        default = _exported_metrics(bodies=bodies, name="default_duration_seconds")
        assert chosen, f"no chosen_duration_seconds export: {result.stderr!r}"
        assert default, f"no default_duration_seconds export: {result.stderr!r}"

        assert list(chosen[0].histogram.data_points[0].explicit_bounds) == [0.1, 0.5, 2.0]
        assert chosen[0].unit == "s"
        prometheus_bounds = [bound for bound in Histogram.DEFAULT_BUCKETS if bound != float("inf")]
        assert list(default[0].histogram.data_points[0].explicit_bounds) == prometheus_bounds

    @otel_required
    def test_histogram_prometheus_style_api(self):
        """OTel histogram supports .labels().observe()."""
        metrics = create_metrics("otel-prom-api-4", backend="opentelemetry")
        if not metrics.enabled:
            pytest.skip("OpenTelemetry backend not enabled")

        hist = metrics.histogram("otel_request_duration_seconds", "Latency", labels=["method"])
        assert hist is not None

        # prometheus-client style -- must not raise
        hist.labels(method="GET").observe(0.123)
        hist.labels(method="POST").observe(0.456)

        # Unlabelled shorthand
        hist.observe(0.789)

        # Native OTel record() passthrough still works
        hist.record(0.001)

    @otel_required
    def test_label_name_conversion(self):
        """Labels are converted to OTel attribute names when auto_convert_names is on."""
        from scalo.metrics.opentelemetry_backend import OtelCounterAdapter

        metrics = create_metrics("otel-prom-api-5", backend="opentelemetry")
        if not metrics.enabled:
            pytest.skip("OpenTelemetry backend not enabled")

        counter = metrics.counter("http_requests_total", "Requests", labels=["method", "status"])
        assert isinstance(counter, OtelCounterAdapter)

        # .labels() with prometheus names should produce OTel attribute names internally
        bound = counter.labels(method="GET", status="200")
        # http.method and http.status_code are the expected OTel names
        assert bound._attributes.get("http.method") == "GET"

    def test_fallback_to_prometheus(self):
        """Test fallback to Prometheus if OpenTelemetry not available."""
        # This test assumes opentelemetry is NOT installed
        # If installed, it will use OTel (which is fine)
        metrics = create_metrics("test-app", backend="opentelemetry")

        # Should always have a working backend (Prometheus fallback)
        assert metrics.backend_name in ["opentelemetry", "prometheus"]
        assert metrics.counter is not None


class TestBackendAbstraction:
    """Test backend abstraction and switching."""

    @otel_required
    def test_default_backend_is_opentelemetry(self, monkeypatch):
        monkeypatch.delenv("METRICS_BACKEND", raising=False)

        assert create_metrics("test-app").backend_name == "opentelemetry"

    @otel_required
    def test_a_blank_backend_variable_is_no_choice(self, monkeypatch):
        monkeypatch.setenv("METRICS_BACKEND", "")

        assert create_metrics("test-app").backend_name == "opentelemetry"

    def test_backend_switching(self):
        """Test switching backends via parameter."""
        # Prometheus
        prom_metrics = create_metrics("test-app", backend="prometheus")
        assert prom_metrics.backend_name == "prometheus"

        # OpenTelemetry (may fall back to Prometheus)
        otel_metrics = create_metrics("test-app", backend="opentelemetry")
        assert otel_metrics.backend_name in ["opentelemetry", "prometheus"]

    def test_unknown_backend_falls_back(self):
        """Test that unknown backend falls back to Prometheus."""
        metrics = create_metrics("test-app", backend="invalid_backend")

        assert metrics.backend_name == "prometheus"
        assert metrics.enabled

    def test_unified_api_counter(self):
        """Test that counter API works the same across backends."""
        # Prometheus
        prom_metrics = create_metrics("test-app-1", backend="prometheus")
        prom_counter = prom_metrics.counter("unified_counter", "Unified counter")
        assert prom_counter is not None

        # OpenTelemetry (may fall back)
        otel_metrics = create_metrics("test-app-2", backend="opentelemetry")
        otel_counter = otel_metrics.counter("unified_counter", "Unified counter")
        assert otel_counter is not None

    def test_unified_api_gauge(self):
        """Test that gauge API works the same across backends."""
        # Prometheus
        prom_metrics = create_metrics("test-app-3", backend="prometheus")
        prom_gauge = prom_metrics.gauge("unified_gauge", "Unified gauge")
        assert prom_gauge is not None

        # OpenTelemetry
        otel_metrics = create_metrics("test-app-4", backend="opentelemetry")
        otel_gauge = otel_metrics.gauge("unified_gauge", "Unified gauge")
        assert otel_gauge is not None

    def test_unified_api_histogram(self):
        """Test that histogram API works the same across backends."""
        # Prometheus
        prom_metrics = create_metrics("test-app-5", backend="prometheus")
        prom_hist = prom_metrics.histogram("unified_hist", "Unified histogram")
        assert prom_hist is not None

        # OpenTelemetry
        otel_metrics = create_metrics("test-app-6", backend="opentelemetry")
        otel_hist = otel_metrics.histogram("unified_hist", "Unified histogram")
        assert otel_hist is not None

    def test_get_metrics_returns_bytes(self):
        """Test that get_metrics() returns bytes for all backends."""
        for backend in ["prometheus", "opentelemetry"]:
            metrics = create_metrics(f"test-app-{backend}", backend=backend)
            metrics_bytes = metrics.get_metrics()

            assert isinstance(metrics_bytes, bytes)
            assert len(metrics_bytes) > 0

    def test_lifecycle_methods(self):
        """Test that lifecycle methods work for all backends."""
        for backend in ["prometheus", "opentelemetry"]:
            metrics = create_metrics(f"test-app-{backend}", backend=backend)

            # Should not raise
            metrics.update()
            metrics.stop_auto_update()
            metrics.start_auto_update()


def test_auto_update_runs_again_after_a_stop():
    metrics = PrometheusMetrics(update_interval=0.01)
    metrics.stop_auto_update()

    metrics.start_auto_update()
    try:
        thread = metrics.update_thread
        assert thread is not None
        thread.join(timeout=0.3)
        assert thread.is_alive()
    finally:
        metrics.stop_auto_update()


@pytest.mark.parametrize("backend", ["prometheus", "opentelemetry"])
def test_two_threads_creating_one_gauge_get_the_same_one(monkeypatch, backend):
    metrics = create_metrics(
        "create-race", backend=backend, enable_auto_update=False, backend_config={"otel": {"enabled": False}}
    )
    # Hold the first create open long enough for the second thread to reach the same look-up.
    impl = metrics._backend
    if isinstance(impl, PrometheusBackend):
        target, name = impl._metrics, "_claim"
    else:
        assert isinstance(impl, OpenTelemetryBackend)
        target, name = impl._meter, "create_observable_gauge"
    real = getattr(target, name)

    def slow(*args, **kwargs):
        threading.Event().wait(0.1)
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, slow)
    handles: list[object] = []
    errors: list[BaseException] = []

    def create() -> None:
        try:
            handles.append(metrics.gauge("create_race_depth", "Depth"))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=create) for _ in range(2)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        assert errors == []
        assert len(handles) == 2
        assert handles[0] is handles[1]
    finally:
        metrics.stop_auto_update()


def _samples(metrics, prefix):
    """Return each scraped sample named ``prefix...`` as {(name, its declared labels): value}."""
    from prometheus_client.parser import text_string_to_metric_families

    return {
        (
            sample.name,
            tuple(sorted((k, v) for k, v in sample.labels.items() if not k.startswith("otel_"))),
        ): sample.value
        for family in text_string_to_metric_families(metrics.metrics_text)
        for sample in family.samples
        if sample.name.startswith(prefix) and not sample.name.endswith("_created")
    }


@otel_required
@pytest.mark.parametrize("backend", ["prometheus", "opentelemetry"])
def test_the_same_metric_code_gives_the_same_series_on_both_backends(backend):
    prefix = f"both_{backend}"
    metrics = create_metrics(f"both-{backend}", backend=backend)
    counter = metrics.counter(f"{prefix}_errors_total", "Errors", labels=["area", "kind"])
    gauge = metrics.gauge(f"{prefix}_level", "Level", labels=["area"])
    plain = metrics.gauge(f"{prefix}_plain", "Plain")
    histogram = metrics.histogram(f"{prefix}_took_seconds", "Took", labels=["area"])

    counter.labels("db", "timeout").inc(2)
    with pytest.raises(KeyError), counter.labels(area="db", kind="timeout").count_exceptions(KeyError):
        raise KeyError("x")
    with pytest.raises(ValueError, match="x"), counter.labels("db", "timeout").count_exceptions(KeyError):
        raise ValueError("x")
    with histogram.labels("db").time():
        pass

    @histogram.labels("db").time()
    def work():
        return "done"

    assert work() == "done"
    with gauge.labels("busy").track_inprogress():
        assert _samples(metrics, f"{prefix}_level")[(f"{prefix}_level", (("area", "busy"),))] == 1
    gauge.labels("read").set_function(lambda: 7)
    with gauge.labels("timed").time():
        pass
    for area in ("gone", "matched"):
        gauge.labels(area).set(1)
    gauge.remove("gone")
    gauge.remove_by_labels({"area": "matched"})
    gauge.remove_by_labels({})
    plain.set(1)
    plain.clear()
    assert _samples(metrics, f"{prefix}_plain") == {(f"{prefix}_plain", ()): 1}
    for call in (gauge.remove, plain.remove, lambda: gauge.remove_by_labels({"zone": "x"})):
        with pytest.raises(ValueError):
            call()
    before = time.time()
    plain.set_to_current_time()

    found = _samples(metrics, prefix)
    assert found[(f"{prefix}_errors_total", (("area", "db"), ("kind", "timeout")))] == 3
    assert found[(f"{prefix}_took_seconds_count", (("area", "db"),))] == 2
    assert found[(f"{prefix}_plain", ())] >= before
    levels = {labels[0][1]: value for (name, labels), value in found.items() if name == f"{prefix}_level"}
    assert levels.keys() == {"busy", "read", "timed"}
    assert (levels["busy"], levels["read"]) == (0, 7)

    gauge.clear()
    assert not _samples(metrics, f"{prefix}_level")
    with pytest.raises(ValueError):
        counter.labels("db")
    with pytest.raises(ValueError):
        counter.labels("db", kind="timeout")


@otel_required
def test_an_opentelemetry_counter_or_histogram_keeps_its_series_and_warns_once(caplog_loguru):
    metrics = create_metrics("otel-keeps-series", backend="opentelemetry")
    counter = metrics.counter("otel_kept_total", "Kept", labels=["area"])
    counter.labels("db").inc()

    histogram = metrics.histogram("otel_kept_seconds", "Kept", labels=["area"])
    histogram.labels("db").observe(1)

    for metric in (counter, histogram):
        metric.remove("db")
        metric.remove_by_labels({"area": "db"})
        metric.clear()

    assert _samples(metrics, "otel_kept_total") == {("otel_kept_total", (("area", "db"),)): 1}
    assert ("otel_kept_seconds_count", (("area", "db"),)) in _samples(metrics, "otel_kept_seconds")
    assert sum("can't remove" in line for line in caplog_loguru) == 2


@pytest.mark.parametrize("backend", ["prometheus", pytest.param("opentelemetry", marks=otel_required)])
def test_a_held_gauge_series_stays_gone_once_removed(backend):
    metrics = create_metrics(f"held-{backend}", backend=backend)
    gauge = metrics.gauge(f"held_level_{backend}", "Level", labels=["area"])
    drops = {
        "removed": lambda: gauge.remove("removed"),
        "by_labels": lambda: gauge.remove_by_labels({"area": "by_labels"}),
        "cleared": gauge.clear,
    }
    for area, drop in drops.items():
        held = gauge.labels(area)
        with held.track_inprogress():
            drop()
        held.set(7)
        assert not _samples(metrics, f"held_level_{backend}"), area

    gauge.labels("removed").set(3)
    assert list(_samples(metrics, f"held_level_{backend}").values()) == [3]


@otel_required
def test_a_gauge_function_that_fails_leaves_the_other_series_and_warns_once(caplog_loguru):
    metrics = create_metrics("otel-gauge-function", backend="opentelemetry")
    gauge = metrics.gauge("otel_function_level", "Level", labels=["area"])
    divisor = [0]
    gauge.labels("bad").set_function(lambda: 1 / divisor[0])
    gauge.labels("good").set(4)

    def warnings() -> int:
        return sum("function failed" in line for line in caplog_loguru)

    for _ in range(3):
        assert _samples(metrics, "otel_function_level") == {("otel_function_level", (("area", "good"),)): 4}
    assert warnings() == 1

    divisor[0] = 1
    assert len(_samples(metrics, "otel_function_level")) == 2
    divisor[0] = 0
    _samples(metrics, "otel_function_level")
    assert warnings() == 2


def test_metrics_that_are_off_take_every_call():
    metric = NoOpMetric()

    @metric.time()
    def work():
        return "done"

    with metric.labels("a").count_exceptions(), metric.track_inprogress():
        metric.set_to_current_time()
        metric.set_function(lambda: 1)
        metric.remove("a")
        metric.remove_by_labels({"a": "b"})
        metric.clear()
    assert work() == "done"
