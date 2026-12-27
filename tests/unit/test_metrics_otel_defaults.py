#  Project:   scalo
#  File:      tests/unit/test_metrics_otel_defaults.py
#  Purpose:   OTLP push on by default, with the documented ways to switch it off
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED
"""OTLP metric-push resolution.

The contract is shared with scalo-rs: push is ON by default and aimed at a local
collector, the master switch and a blank endpoint are the two ways off, and the
standard ``OTEL_*`` env vars outrank config. These assert the resolution rather
than standing up a MeterProvider, so they say what they mean.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys

import pytest

from scalo.metrics.opentelemetry_backend import (
    DEFAULT_OTLP_ENDPOINTS,
    resolve_otel_config,
)
from scalo.otel_backoff import append_signal_path


@pytest.fixture(autouse=True)
def _clear_otel_env(monkeypatch):
    """Start from no OTel env, including the suite-wide off switch in conftest."""
    for name in (
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_PROTOCOL",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL",
        "OTEL_RESOURCE_ATTRIBUTES",
        "POD_NAME",
        "OTEL_METRIC_EXPORT_INTERVAL",
        "OTEL_METRIC_EXPORT_TIMEOUT",
        "OTEL_SERVICE_NAME",
        "APP_ENV",
        "ENVIRONMENT",
        "ENV",
    ):
        monkeypatch.delenv(name, raising=False)


def _otel_available() -> bool:
    return importlib.util.find_spec("opentelemetry") is not None


class TestDefaults:
    def test_push_is_on_and_aimed_at_a_local_collector(self):
        resolved = resolve_otel_config({})
        assert resolved.enabled
        assert resolved.endpoint == DEFAULT_OTLP_ENDPOINTS["grpc"] == "http://localhost:4317"
        assert resolved.protocol == "grpc"
        assert resolved.push_active, "OTLP push must be on out of the box"

    def test_http_protocol_defaults_to_the_http_port(self):
        resolved = resolve_otel_config({"protocol": "http"})
        assert resolved.endpoint == "http://localhost:4318"

    def test_export_deadline_is_bounded(self):
        """A collector that accepts and never answers must not hold the exporter."""
        resolved = resolve_otel_config({})
        assert 0 < resolved.export_timeout_millis <= resolved.export_interval_millis

    def test_deployment_environment_defaults_to_development(self):
        assert resolve_otel_config({}).deployment_environment == "development"

    def test_deployment_environment_comes_from_app_env(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "production")
        assert resolve_otel_config({}).deployment_environment == "production"


class TestSwitchingItOff:
    def test_master_switch(self):
        resolved = resolve_otel_config({"enabled": False})
        assert not resolved.push_active

    def test_blank_endpoint_in_config(self):
        assert not resolve_otel_config({"endpoint": ""}).push_active

    def test_blank_endpoint_in_env(self, monkeypatch):
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
        assert not resolve_otel_config({"endpoint": "http://collector:4317"}).push_active

    def test_whitespace_endpoint_reads_as_off_not_as_a_uri(self, monkeypatch):
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "   ")
        assert not resolve_otel_config({}).push_active


class TestEnvOutranksConfig:
    def test_endpoint(self, monkeypatch):
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://from-env:4317")
        assert resolve_otel_config({"endpoint": "http://from-config:4317"}).endpoint == "http://from-env:4317"

    @pytest.mark.parametrize("value", ["http", "http/protobuf"])
    def test_protocol(self, monkeypatch, value):
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", value)
        assert resolve_otel_config({"protocol": "grpc"}).protocol == "http"

    def test_unknown_protocol_falls_back_rather_than_failing(self, monkeypatch):
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "carrier-pigeon")
        assert resolve_otel_config({"protocol": "http"}).protocol == "http"

    def test_interval_and_timeout(self, monkeypatch):
        monkeypatch.setenv("OTEL_METRIC_EXPORT_INTERVAL", "15000")
        monkeypatch.setenv("OTEL_METRIC_EXPORT_TIMEOUT", "3000")
        resolved = resolve_otel_config({"export_interval_millis": 60000, "export_timeout_millis": 10000})
        assert resolved.export_interval_millis == 15000
        assert resolved.export_timeout_millis == 3000

    def test_a_non_numeric_interval_does_not_take_the_process_down(self, monkeypatch):
        monkeypatch.setenv("OTEL_METRIC_EXPORT_INTERVAL", "soon")
        assert resolve_otel_config({"export_interval_millis": 60000}).export_interval_millis == 60000


class TestPerSignalEnv:
    """OTEL_EXPORTER_OTLP_METRICS_* outranks the generic form, which outranks config."""

    @pytest.mark.parametrize(
        ("env", "config", "endpoint", "protocol", "verbatim"),
        [
            ({"OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "http://m:4318/custom"}, {}, "http://m:4318/custom", "grpc", True),
            ({"OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "http/protobuf"}, {}, "http://localhost:4318", "http", False),
            (
                {
                    "OTEL_EXPORTER_OTLP_ENDPOINT": "http://generic:4317",
                    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "http://metrics:4317",
                },
                {},
                "http://metrics:4317",
                "grpc",
                True,
            ),
            (
                {"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc", "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "http"},
                {},
                "http://localhost:4318",
                "http",
                False,
            ),
            (
                {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://generic:4317"},
                {"endpoint": "http://cfg:4317"},
                "http://generic:4317",
                "grpc",
                False,
            ),
            ({"OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "carrier-pigeon"}, {}, "http://localhost:4317", "grpc", False),
            (
                {"OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": " ", "OTEL_EXPORTER_OTLP_ENDPOINT": "http://g:4317"},
                {},
                "",
                "grpc",
                True,
            ),
        ],
    )
    def test_resolution(self, monkeypatch, env, config, endpoint, protocol, verbatim):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        resolved = resolve_otel_config(config)
        assert (resolved.endpoint, resolved.protocol, resolved.endpoint_verbatim) == (endpoint, protocol, verbatim)

    @pytest.mark.skipif(not _otel_available(), reason="opentelemetry not installed")
    @pytest.mark.parametrize(
        ("verbatim", "expected"),
        [(False, "http://collector:4318/v1/metrics"), (True, "http://collector:4318")],
    )
    def test_only_a_base_endpoint_gets_the_metrics_path(self, verbatim, expected):
        from scalo.metrics.opentelemetry_backend import _create_otlp_exporter

        exporter = _create_otlp_exporter("http", "http://collector:4318", 10_000, {}, verbatim)
        try:
            assert exporter._endpoint == expected
        finally:
            exporter.shutdown()


class TestPassThrough:
    def test_headers_survive_resolution(self):
        resolved = resolve_otel_config({"headers": {"x-api-key": "s3cret"}})
        assert resolved.headers == {"x-api-key": "s3cret"}

    def test_resource_attributes_survive_resolution(self):
        resolved = resolve_otel_config({"resource_attributes": {"team": "control-plane"}})
        assert resolved.resource_attributes == {"team": "control-plane"}


class TestSignalPath:
    """The HTTP protocol needs the signal path; the SDK only appends it to the
    endpoint IT reads from the environment, and scalo passes one in."""

    @pytest.mark.parametrize("signal", ["v1/traces", "v1/metrics"])
    @pytest.mark.parametrize(
        ("endpoint", "want"),
        [
            pytest.param("http://c:4318", "http://c:4318/v1/traces", id="base"),
            pytest.param("http://c:4318/", "http://c:4318/v1/traces", id="trailing_slash"),
            pytest.param("https://c/otlp/", "https://c/otlp/v1/traces", id="path_prefix"),
            pytest.param("http://c:4318/v1/traces", "http://c:4318/v1/traces", id="names_the_signal"),
            pytest.param("http://c:4318/v1/traces/", "http://c:4318/v1/traces", id="names_the_signal_slash"),
            pytest.param("http://c:4318/xv1/traces", "http://c:4318/xv1/traces/v1/traces", id="lookalike"),
            pytest.param("https://c/otlp?tenant=a", "https://c/otlp/v1/traces?tenant=a", id="query"),
            pytest.param("https://c/otlp/?p=a/b/", "https://c/otlp/v1/traces?p=a/b/", id="query_with_slashes"),
            pytest.param("https://c/otlp?p=a?b", "https://c/otlp/v1/traces?p=a?b", id="query_with_question_mark"),
            pytest.param(
                "https://c/f?u=http://d/v1/traces", "https://c/f?u=http://d/v1/traces", id="query_ends_in_path"
            ),
            pytest.param(
                "https://c/f?u=http://d/v1/traces/", "https://c/f?u=http://d/v1/traces/", id="query_ends_in_path_slash"
            ),
            pytest.param(
                "https://c/f/?u=http://d/v1/traces",
                "https://c/f/?u=http://d/v1/traces",
                id="query_ends_in_path_base_slash",
            ),
            pytest.param(
                "https://c/v1/traces/?u=http://d/v1/traces",
                "https://c/v1/traces?u=http://d/v1/traces",
                id="path_and_query_both_end_in_it",
            ),
            pytest.param("https://c/f?v1/traces", "https://c/f/v1/traces?v1/traces", id="query_lookalike"),
            pytest.param("https://c?u=/v1/traces&t=a", "https://c/v1/traces?u=/v1/traces&t=a", id="path_inside_query"),
            pytest.param("https://c/v1/traces?tenant=a", "https://c/v1/traces?tenant=a", id="names_the_signal_query"),
        ],
    )
    def test_the_path_goes_on_a_base_endpoint_once_and_before_a_query(self, endpoint, want, signal):
        endpoint, want = (url.replace("v1/traces", signal) for url in (endpoint, want))
        assert append_signal_path(endpoint, signal) == want


@pytest.fixture
def otel_backend():
    """Build backends and shut them down.

    A backend with a real OTLP reader keeps a thread exporting to a collector
    that is not there long after the test returns, which surfaces at session end
    as a loguru write to a stream pytest has already closed.
    """
    from scalo.metrics.opentelemetry_backend import OpenTelemetryBackend

    built = []

    def _build(app_name: str, config: dict | None = None):
        backend = OpenTelemetryBackend(app_name=app_name, config=config)
        built.append(backend)
        return backend

    yield _build

    for backend in built:
        try:
            backend.stop_auto_update()
        except Exception:
            pass


@pytest.mark.skipif(not _otel_available(), reason="opentelemetry not installed")
class TestBackendComposition:
    @pytest.mark.parametrize("endpoint", ["", "http://127.0.0.1:9"])
    def test_stop_leaves_the_provider_serving_meters(self, otel_backend, caplog, endpoint):
        """A stopped backend's provider is still the process global, so lookups and exit stay quiet."""
        backend = otel_backend("stopped", {"opentelemetry": {"endpoint": endpoint}})
        backend.stop_auto_update()
        backend.stop_auto_update()

        with caplog.at_level("WARNING", logger="opentelemetry"):
            meter = backend._provider.get_meter("fastapi")
            meter.create_counter("requests").add(1)
            backend._graceful_shutdown()

        assert meter is not None
        assert [r.getMessage() for r in caplog.records if r.name.startswith("opentelemetry")] == []
        assert not backend._provider._shutdown

    @pytest.mark.parametrize("endpoint", ["", "http://127.0.0.1:9"])
    def test_exit_shuts_each_reader_once(self, otel_backend, caplog, endpoint):
        """Exit with the readers still running shuts the provider, and no reader twice."""
        backend = otel_backend("exiting", {"opentelemetry": {"endpoint": endpoint}})

        with caplog.at_level("WARNING", logger="opentelemetry"):
            backend._graceful_shutdown()
            backend._graceful_shutdown()

        assert [r.getMessage() for r in caplog.records if r.name.startswith("opentelemetry")] == []
        assert backend._provider._shutdown

    def test_prometheus_scrape_survives_a_broken_otlp_endpoint(self, otel_backend):
        """Losing the push path must never cost the scrape endpoint."""
        backend = otel_backend(
            "degraded",
            {"opentelemetry": {"endpoint": "not a url at all", "protocol": "grpc"}},
        )
        assert backend.enabled, "the Prometheus reader must still be installed"

    def test_configured_resource_attributes_win_over_the_auto_set_ones(self, otel_backend):
        backend = otel_backend(
            "attrs",
            {
                "opentelemetry": {
                    "endpoint": "",
                    "resource_attributes": {"deployment.environment.name": "canary"},
                }
            },
        )
        attributes = backend._provider._sdk_config.resource.attributes
        assert attributes["deployment.environment.name"] == "canary"

    @pytest.mark.parametrize(
        ("configured", "env", "expected"),
        [
            pytest.param("2.4.1", {"SERVICE_VERSION": "9.9.9"}, "2.4.1", id="config-wins"),
            pytest.param(None, {"SERVICE_VERSION": "3.0.0"}, "3.0.0", id="env"),
            pytest.param(None, {"SERVICE_VERSION": "  "}, None, id="blank-env-is-none"),
            pytest.param(None, {}, None, id="none-not-a-made-up-1.0.0"),
        ],
    )
    def test_service_version_is_config_then_env_else_absent(self, monkeypatch, otel_backend, configured, env, expected):
        monkeypatch.delenv("SERVICE_VERSION", raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        otel = {"endpoint": ""} | ({"service_version": configured} if configured else {})
        backend = otel_backend("versioned", {"opentelemetry": otel})
        attributes = backend._provider._sdk_config.resource.attributes
        assert attributes.get("service.version") == expected

    def test_service_name_keeps_its_dashes(self, monkeypatch, otel_backend):
        monkeypatch.delenv("OTEL_SERVICE_NAME", raising=False)
        backend = otel_backend("orders-api", {"opentelemetry": {"endpoint": ""}})
        assert backend._provider._sdk_config.resource.attributes["service.name"] == "orders-api"

    @pytest.mark.parametrize(
        ("env", "expected"),
        [
            ({}, "host"),
            ({"POD_NAME": "orders-7d9f"}, "orders-7d9f"),
            ({"OTEL_RESOURCE_ATTRIBUTES": "service.instance.id=from-env"}, "from-env"),
            (
                {"OTEL_RESOURCE_ATTRIBUTES": "service.instance.id=from-env", "POD_NAME": "orders-7d9f"},
                "from-env",
            ),
            ({"OTEL_RESOURCE_ATTRIBUTES": "team=control-plane", "POD_NAME": "orders-7d9f"}, "orders-7d9f"),
        ],
    )
    def test_instance_id_is_env_attributes_then_pod_name_then_hostname(self, monkeypatch, otel_backend, env, expected):
        monkeypatch.setattr("socket.gethostname", lambda: "host")
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        backend = otel_backend("identity", {"opentelemetry": {"endpoint": ""}})
        attributes = backend._provider._sdk_config.resource.attributes
        assert attributes["service.instance.id"] == expected

    def test_a_process_with_an_otel_backend_exits_without_a_second_shutdown(self, tmp_path):
        """The SDK exit hook used to shut the provider down after scalo had, and it said so on stderr."""
        code = (
            "from scalo.metrics.opentelemetry_backend import OpenTelemetryBackend\n"
            "b = OpenTelemetryBackend('exit-hook', {'opentelemetry': {'endpoint': ''}})\n"
            "assert b.enabled\n"
        )
        # An empty cwd, so the child's config cascade cannot load a stray .env.
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert "shutdown can only be called once" not in result.stderr

    def test_the_push_exporter_is_actually_gated(self, monkeypatch, otel_backend):
        """The backoff is worth nothing if the wiring silently comes undone."""
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

        from scalo.otel_backoff import GatedMetricExporter

        backend = otel_backend("gated", {"opentelemetry": {"endpoint": "http://localhost:4317"}})
        readers = backend._provider._metric_readers
        periodic = [r for r in readers if isinstance(r, PeriodicExportingMetricReader)]
        assert periodic, "no OTLP push reader was installed"
        assert isinstance(periodic[0]._exporter, GatedMetricExporter), (
            "the OTLP exporter is not behind the backoff gate, so a dead collector is dialled every tick again"
        )

    def test_the_export_deadline_reaches_the_exporter(self, otel_backend):
        backend = otel_backend(
            "deadline",
            {"opentelemetry": {"endpoint": "http://localhost:4317", "export_timeout_millis": 3000}},
        )
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

        periodic = [r for r in backend._provider._metric_readers if isinstance(r, PeriodicExportingMetricReader)]
        # The SDK exporter takes seconds; scalo configures milliseconds.
        assert periodic[0]._exporter._inner._timeout == 3.0

    def test_deployment_environment_is_tagged_on_the_resource(self, monkeypatch, otel_backend):
        monkeypatch.setenv("APP_ENV", "staging")
        backend = otel_backend("tagged", {"opentelemetry": {"endpoint": ""}})
        attributes = backend._provider._sdk_config.resource.attributes
        assert attributes["deployment.environment.name"] == "staging"
