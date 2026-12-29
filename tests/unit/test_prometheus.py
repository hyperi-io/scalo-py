"""Unit tests for scalo.prometheus module."""

import threading
import time
from pathlib import Path

import psutil
import pytest

# Check if prometheus_client is available
try:
    from prometheus_client import CollectorRegistry

    PROMETHEUS_AVAILABLE = True
except ImportError:
    PROMETHEUS_AVAILABLE = False

SERVICE = "app.slice/my.service"


def _mount(root: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str], *, in_container: bool = False) -> None:
    """Lay out a cgroup v2 mount under ``root`` with this process in ``SERVICE``."""
    (root / "own").write_text(f"0::/{SERVICE}\n", encoding="utf-8")
    (root / SERVICE).mkdir(parents=True)
    for name, text in files.items():
        (root / name).write_text(f"{text}\n", encoding="utf-8")
    monkeypatch.setattr("scalo.metrics._cgroup.CGROUP_ROOT", root)
    monkeypatch.setattr("scalo.metrics._cgroup.OWN_CGROUP", root / "own")
    monkeypatch.setattr("scalo.runtime.RuntimeEnvironment._is_container", lambda _self: (in_container, "test"))


@pytest.mark.skipif(not PROMETHEUS_AVAILABLE, reason="prometheus_client not installed")
class TestProcessMetrics:
    """Test ProcessMetrics class."""

    def test_init(self):
        """Test ProcessMetrics initialization."""
        from scalo.metrics.prometheus import ProcessMetrics

        metrics = ProcessMetrics(app_name="test-app")

        assert metrics.enabled is True
        assert metrics.app_name == "test-app"
        assert metrics.registry is not None

    def test_update(self):
        """Test metric updates."""
        from scalo.metrics.prometheus import ProcessMetrics

        metrics = ProcessMetrics(app_name="test-app")
        metrics.update()

        # Verify metrics were updated (values should be > 0)
        assert metrics.cpu_percent._value.get() >= 0
        assert metrics.memory_rss_bytes._value.get() > 0
        assert metrics.threads_total._value.get() > 0

    def test_uptime_tracking(self):
        """Test uptime metric increases over time."""
        from scalo.metrics.prometheus import ProcessMetrics

        metrics = ProcessMetrics(app_name="test-app")

        # Initial update
        metrics.update()
        uptime1 = metrics.uptime_seconds._value.get()

        # Wait and update again
        time.sleep(0.1)
        metrics.update()
        uptime2 = metrics.uptime_seconds._value.get()

        assert uptime2 > uptime1

    def test_without_prometheus_client(self):
        """Test ProcessMetrics gracefully handles missing prometheus_client."""
        # This is more of a documentation test since we skip if not available
        # In real scenarios without prometheus_client, enabled should be False


@pytest.mark.skipif(not PROMETHEUS_AVAILABLE, reason="prometheus_client not installed")
class TestContainerMetrics:
    """Test ContainerMetrics class."""

    @pytest.mark.parametrize(
        ("in_container", "files", "want"),
        [
            pytest.param(
                True,
                {"memory.max": "1024", "memory.current": "256", "cpu.max": "200000 100000"},
                (1024, 256, 2),
                id="container",
            ),
            pytest.param(
                True,
                {"memory.max": "max", "memory.current": "256", "cpu.max": "max 100000"},
                ("host", 256, "host"),
                id="container-without-limits",
            ),
            pytest.param(
                True,
                {"memory.max": "bad", "memory.current": "256", "cpu.max": "bad"},
                (0, 256, 0),
                id="container-with-limits-it-cannot-read",
            ),
            pytest.param(
                True,
                {"memory.max": str(1 << 63), "memory.current": "256"},
                ("host", 256, 0),
                id="container-with-a-limit-past-any-host",
            ),
            pytest.param(False, {}, (None, None, None), id="host"),
            pytest.param(
                False,
                {f"{SERVICE}/memory.max": "max", f"{SERVICE}/cpu.max": "max 100000"},
                (None, None, None),
                id="service-without-limits",
            ),
            pytest.param(
                False,
                {f"{SERVICE}/memory.max": "2048", f"{SERVICE}/memory.current": "512", "app.slice/memory.max": "max"},
                (2048, 512, None),
                id="service-memory-limit",
            ),
            pytest.param(
                False,
                {f"{SERVICE}/cpu.max": "150000 100000", f"{SERVICE}/memory.current": "512"},
                (None, None, 1.5),
                id="service-cpu-quota",
            ),
            pytest.param(
                False,
                {
                    f"{SERVICE}/memory.max": "2048",
                    f"{SERVICE}/memory.current": "512",
                    "app.slice/memory.max": "1024",
                    "app.slice/memory.current": "768",
                    f"{SERVICE}/cpu.max": "300000 100000",
                    "app.slice/cpu.max": "50000 100000",
                },
                (1024, 768, 0.5),
                id="lowest-of-service-and-slice",
            ),
        ],
    )
    def test_reports_the_limits_that_hold_the_process(self, tmp_path, monkeypatch, in_container, files, want):
        """A resource with no limit outside a container has no series, where an unset gauge would export 0."""
        from scalo.metrics.prometheus import ContainerMetrics

        _mount(tmp_path, monkeypatch, files, in_container=in_container)
        registry = CollectorRegistry()
        metrics = ContainerMetrics(registry=registry, app_name="test-app")
        metrics.update()
        assert metrics.enabled is (want != (None, None, None))
        limit, usage, cores = want
        limit = psutil.virtual_memory().total if limit == "host" else limit
        assert registry.get_sample_value("container_memory_limit_bytes") == limit
        assert registry.get_sample_value("container_memory_usage_bytes") == usage
        available, pressure = (limit - usage, usage / limit * 100) if limit else (limit, limit)
        assert registry.get_sample_value("container_memory_available_bytes") == available
        assert registry.get_sample_value("container_memory_pressure_percent") == pressure
        assert registry.get_sample_value("container_cpu_quota") == (psutil.cpu_count() if cores == "host" else cores)
        assert (registry.get_sample_value("container_oom_kills_total") is None) == (limit is None)
        assert (registry.get_sample_value("container_cpu_throttled_seconds_total") is None) == (cores is None)

    def test_a_limit_changed_on_a_running_service_is_followed(self, tmp_path, monkeypatch):
        """Kills and throttling come from the cgroup with the limit, and one taken up later adds only what is new."""
        from scalo.metrics.prometheus import ContainerMetrics

        def write(files: dict[str, str]) -> None:
            for name, text in files.items():
                (tmp_path / name).write_text(f"{text}\n", encoding="utf-8")

        def read() -> tuple[float | None, ...]:
            metrics.update()
            names = (
                "memory_limit_bytes",
                "memory_usage_bytes",
                "oom_kills_total",
                "cpu_quota",
                "cpu_throttled_seconds_total",
            )
            return tuple(registry.get_sample_value(f"container_{name}") for name in names)

        _mount(tmp_path, monkeypatch, {})
        write(
            {
                f"{SERVICE}/memory.max": "2048",
                f"{SERVICE}/memory.current": "512",
                f"{SERVICE}/memory.events": "oom 9\noom_kill 1",
                f"{SERVICE}/cpu.max": "50000 100000",
                f"{SERVICE}/cpu.stat": "usage_usec 5\nthrottled_usec 2000000",
                "app.slice/memory.current": "768",
                "app.slice/memory.events": "oom 9\noom_kill 3",
                "app.slice/cpu.stat": "usage_usec 5\nthrottled_usec 7000000",
            }
        )
        registry = CollectorRegistry()
        metrics = ContainerMetrics(registry=registry, app_name="test-app")
        assert read() == (2048, 512, 1, 0.5, 2)
        write({f"{SERVICE}/memory.max": "4096"})
        assert read() == (4096, 512, 1, 0.5, 2)
        assert registry.get_sample_value("container_memory_available_bytes") == 4096 - 512
        write({"app.slice/memory.max": "1024"})
        assert read() == (1024, 768, 1, 0.5, 2)
        write({"app.slice/cpu.max": "25000 100000"})
        assert read() == (1024, 768, 1, 0.25, 2)
        write({"app.slice/memory.events": "oom_kill 4", "app.slice/cpu.stat": "throttled_usec 8000000"})
        assert read() == (1024, 768, 2, 0.25, 3)

    def test_two_updates_at_once_count_a_kill_once(self, tmp_path, monkeypatch):
        from scalo.metrics.prometheus import ContainerMetrics

        _mount(tmp_path, monkeypatch, {"memory.max": "2048", "memory.events": "oom_kill 1"}, in_container=True)
        registry = CollectorRegistry()
        metrics = ContainerMetrics(registry=registry, app_name="test-app")
        count = metrics.oom_kills_total.inc

        def slow(kills: float) -> None:
            time.sleep(0.1)
            count(kills)

        monkeypatch.setattr(metrics.oom_kills_total, "inc", slow)
        updates = [threading.Thread(target=metrics.update) for _ in range(2)]
        for update in updates:
            update.start()
        for update in updates:
            update.join(30)
        assert registry.get_sample_value("container_oom_kills_total") == 1


@pytest.mark.skipif(not PROMETHEUS_AVAILABLE, reason="prometheus_client not installed")
class TestHTTPMetrics:
    """Test HTTPMetrics class."""

    def test_init(self):
        """Test HTTPMetrics initialization."""
        from scalo.metrics.prometheus import HTTPMetrics

        metrics = HTTPMetrics(app_name="test-app")

        assert metrics.enabled is True
        assert metrics.app_name == "test-app"
        assert metrics.registry is not None

    def test_track_request(self):
        """Test tracking HTTP request."""
        from scalo.metrics.prometheus import HTTPMetrics

        metrics = HTTPMetrics(app_name="test-app")

        # Track a request
        metrics.track_request(
            method="GET",
            endpoint="/api/users",
            status=200,
            duration=0.123,
        )

        # Verify counter was incremented
        counter_value = metrics.requests_total.labels(
            method="GET",
            endpoint="/api/users",
            status="200",
        )._value.get()

        assert counter_value == 1

    def test_track_request_size(self):
        """Test tracking request size."""
        from scalo.metrics.prometheus import HTTPMetrics

        metrics = HTTPMetrics(app_name="test-app")

        metrics.track_request_size(1024)
        metrics.track_request_size(2048)

        # Histogram should have observations
        assert metrics.request_size_bytes._sum.get() == 3072

    def test_track_response_size(self):
        """Test tracking response size."""
        from scalo.metrics.prometheus import HTTPMetrics

        metrics = HTTPMetrics(app_name="test-app")

        metrics.track_response_size(512)
        metrics.track_response_size(1024)

        # Histogram should have observations
        assert metrics.response_size_bytes._sum.get() == 1536


@pytest.mark.skipif(not PROMETHEUS_AVAILABLE, reason="prometheus_client not installed")
class TestPrometheusMetrics:
    """Test PrometheusMetrics unified manager."""

    def test_init(self):
        """Test PrometheusMetrics initialization."""
        from scalo.metrics.prometheus import PrometheusMetrics

        metrics = PrometheusMetrics(app_name="test-app", enable_auto_update=False)

        assert metrics.enabled is True
        assert metrics.app_name == "test-app"
        assert metrics.registry is not None
        assert metrics.process is not None
        assert metrics.container is not None
        assert metrics.http is not None

    def test_update(self):
        """Test manual metric update."""
        from scalo.metrics.prometheus import PrometheusMetrics

        metrics = PrometheusMetrics(app_name="test-app", enable_auto_update=False)

        # Should not raise
        metrics.update()

    def test_get_metrics(self):
        """Test metrics output generation."""
        from scalo.metrics.prometheus import PrometheusMetrics

        metrics = PrometheusMetrics(app_name="test-app", enable_auto_update=False)
        metrics.update()

        output = metrics.get_metrics()

        assert isinstance(output, bytes)
        assert b"process_cpu_percent" in output
        assert b"process_memory_rss_bytes" in output
        assert b"process_threads_total" in output

    def test_get_metrics_text(self):
        """Test metrics text output."""
        from scalo.metrics.prometheus import PrometheusMetrics

        metrics = PrometheusMetrics(app_name="test-app", enable_auto_update=False)
        metrics.update()

        output = metrics.get_metrics_text()

        assert isinstance(output, str)
        assert "process_cpu_percent" in output
        assert "process_memory_rss_bytes" in output

    def test_auto_update(self):
        """Test automatic metric updates."""
        from scalo.metrics.prometheus import PrometheusMetrics

        metrics = PrometheusMetrics(
            app_name="test-app",
            enable_auto_update=True,
            update_interval=0.1,
        )

        try:
            deadline = time.monotonic() + 30
            while not metrics.process.uptime_seconds._value.get():
                assert time.monotonic() < deadline, "no update in 30 s"
                time.sleep(0.01)

        finally:
            metrics.stop_auto_update()

    def test_stop_auto_update(self):
        """Test stopping automatic updates."""
        from scalo.metrics.prometheus import PrometheusMetrics

        metrics = PrometheusMetrics(
            app_name="test-app",
            enable_auto_update=True,
            update_interval=0.1,
        )

        assert metrics.update_thread is not None
        assert metrics.update_thread.is_alive()

        metrics.stop_auto_update()

        # Thread should have stopped
        assert metrics.shutdown_event.is_set()

    def test_get_content_type(self):
        """Test content type for HTTP responses."""
        from scalo.metrics.prometheus import PrometheusMetrics

        metrics = PrometheusMetrics(app_name="test-app", enable_auto_update=False)

        content_type = metrics.get_content_type()

        assert "text/plain" in content_type


@pytest.mark.skipif(not PROMETHEUS_AVAILABLE, reason="prometheus_client not installed")
class TestConvenienceFunction:
    """Test create_metrics convenience function."""

    def test_create_metrics(self):
        """Test create_metrics function."""
        from scalo.metrics.prometheus import create_metrics

        metrics = create_metrics("test-app", enable_auto_update=False)

        assert metrics.enabled is True
        assert metrics.app_name == "test-app"

    def test_create_metrics_with_auto_update(self):
        """Test create_metrics with auto-update."""
        from scalo.metrics.prometheus import create_metrics

        metrics = create_metrics(
            "test-app",
            enable_auto_update=True,
            update_interval=0.1,
        )

        try:
            assert metrics.update_thread is not None
        finally:
            metrics.stop_auto_update()


class TestWithoutPrometheusClient:
    """Test behavior when prometheus_client is not available."""

    def test_prometheus_not_available(self):
        """Test that module handles missing prometheus_client."""
        from scalo.metrics import prometheus

        # If prometheus_client is not available, PROMETHEUS_AVAILABLE should be False
        if not PROMETHEUS_AVAILABLE:
            assert prometheus.PROMETHEUS_AVAILABLE is False


@pytest.mark.skipif(not PROMETHEUS_AVAILABLE, reason="prometheus_client not installed")
class TestCustomMetrics:
    """Test custom metrics API."""

    def test_counter(self):
        """Test creating and using custom counter."""
        from scalo.metrics.prometheus import PrometheusMetrics

        metrics = PrometheusMetrics(app_name="test", enable_auto_update=False)

        # Create counter
        requests = metrics.counter(
            "my_requests_total",
            "Total requests",
            labels=["method"],
        )

        # Increment
        requests.labels(method="GET").inc()
        requests.labels(method="POST").inc(5)

        # Verify in output
        output = metrics.get_metrics_text()
        assert "my_requests_total" in output
        assert 'method="GET"' in output
        assert 'method="POST"' in output

    def test_gauge(self):
        """Test creating and using custom gauge."""
        from scalo.metrics.prometheus import PrometheusMetrics

        metrics = PrometheusMetrics(app_name="test", enable_auto_update=False)

        # Create gauge
        queue_size = metrics.gauge("queue_size", "Number of items in queue")

        # Set value
        queue_size.set(42)

        # Verify in output
        output = metrics.get_metrics_text()
        assert "queue_size" in output
        assert "42" in output

    def test_histogram(self):
        """Test creating and using custom histogram."""
        from scalo.metrics.prometheus import PrometheusMetrics

        metrics = PrometheusMetrics(app_name="test", enable_auto_update=False)

        # Create histogram
        duration = metrics.histogram(
            "processing_seconds",
            "Processing time",
        )

        # Observe values
        duration.observe(0.123)
        duration.observe(0.456)

        # Verify in output
        output = metrics.get_metrics_text()
        assert "processing_seconds" in output

    def test_histogram_custom_buckets(self):
        """Test histogram with custom buckets."""
        from scalo.metrics.prometheus import PrometheusMetrics

        metrics = PrometheusMetrics(app_name="test", enable_auto_update=False)

        # Create histogram with custom buckets
        latency = metrics.histogram(
            "api_latency_seconds",
            "API latency",
            buckets=(0.01, 0.1, 1.0, 10.0),
        )

        latency.observe(0.05)

        output = metrics.get_metrics_text()
        assert "api_latency_seconds" in output

    def test_summary(self):
        """Test creating and using custom summary."""
        from scalo.metrics.prometheus import PrometheusMetrics

        metrics = PrometheusMetrics(app_name="test", enable_auto_update=False)

        # Create summary
        response_time = metrics.summary(
            "response_time_seconds",
            "Response time distribution",
        )

        # Observe values
        response_time.observe(0.123)

        # Verify in output
        output = metrics.get_metrics_text()
        assert "response_time_seconds" in output

    def test_info(self):
        """Test creating and using custom info."""
        from scalo.metrics.prometheus import PrometheusMetrics

        metrics = PrometheusMetrics(app_name="test", enable_auto_update=False)

        # Create info
        app_info = metrics.info("custom_app", "Application info")

        # Set info
        app_info.info(
            {
                "version": "1.2.3",
                "environment": "test",
            }
        )

        # Verify in output
        output = metrics.get_metrics_text()
        assert "custom_app_info" in output
        assert "version" in output
        assert "1.2.3" in output

    def test_get_custom_metric(self):
        """Test retrieving custom metric by name."""
        from scalo.metrics.prometheus import PrometheusMetrics

        metrics = PrometheusMetrics(app_name="test", enable_auto_update=False)

        # Create metric
        counter = metrics.counter("my_counter", "Test counter")

        # Retrieve it
        retrieved = metrics.get_custom_metric("my_counter")

        assert retrieved is counter

    def test_metric_reuse(self):
        """Test that creating same metric twice returns same instance."""
        from scalo.metrics.prometheus import PrometheusMetrics

        metrics = PrometheusMetrics(app_name="test", enable_auto_update=False)

        # Create metric
        counter1 = metrics.counter("reused_counter", "Test counter")

        # Create again with same name
        counter2 = metrics.counter("reused_counter", "Test counter")

        # Should be same instance
        assert counter1 is counter2


@pytest.mark.skipif(not PROMETHEUS_AVAILABLE, reason="prometheus_client not installed")
class TestIntegration:
    """Integration tests for prometheus metrics."""

    def test_full_workflow(self):
        """Test complete metrics workflow."""
        from scalo.metrics.prometheus import create_metrics

        # Create metrics manager
        metrics = create_metrics("integration-test", enable_auto_update=False)

        # Update process metrics
        metrics.update()

        # Track HTTP requests
        metrics.http.track_request("GET", "/api/users", 200, 0.123)
        metrics.http.track_request("POST", "/api/users", 201, 0.456)
        metrics.http.track_request_size(1024)
        metrics.http.track_response_size(2048)

        # Generate metrics output
        output = metrics.get_metrics_text()

        # Verify all metric types are present
        assert "process_cpu_percent" in output
        assert "process_memory_rss_bytes" in output
        assert "process_threads_total" in output
        assert "http_requests_total" in output
        assert "http_request_duration_seconds" in output

    def test_full_workflow_with_custom_metrics(self):
        """Test workflow including custom metrics."""
        from scalo.metrics.prometheus import create_metrics

        metrics = create_metrics("integration-test", enable_auto_update=False)

        # Add custom metrics
        api_calls = metrics.counter("api_calls_total", "Total API calls", labels=["service"])
        cache_size = metrics.gauge("cache_entries", "Number of cache entries")
        processing_time = metrics.histogram("processing_seconds", "Processing time")

        # Use metrics
        api_calls.labels(service="database").inc()
        cache_size.set(1000)
        processing_time.observe(0.5)

        # Update built-in metrics
        metrics.update()

        # Generate output
        output = metrics.get_metrics_text()

        # Verify all are present
        assert "process_cpu_percent" in output
        assert "api_calls_total" in output
        assert "cache_entries" in output
        assert "processing_seconds" in output

    def test_shared_registry(self):
        """Test that all metrics use same registry."""
        from scalo.metrics.prometheus import HTTPMetrics, ProcessMetrics

        registry = CollectorRegistry()

        process_metrics = ProcessMetrics(registry=registry, app_name="test")
        http_metrics = HTTPMetrics(registry=registry, app_name="test")

        process_metrics.update()
        http_metrics.track_request("GET", "/test", 200, 0.1)

        # Both should be in same output
        from prometheus_client import generate_latest

        output = generate_latest(registry).decode()

        assert "process_cpu_percent" in output
        assert "http_requests_total" in output
