#  Project:   scalo
#  File:      tests/unit/test_cli_observability.py
#  Purpose:   ServiceApp actually serves the observability port it advertises
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""ServiceApp observability-port wiring (scalo-py#5).

These assert against a RUNNING service rather than against the wiring code:
the defect was that everything looked wired -- flag, env var, default, log
line -- while nothing listened. So each test drives ``run`` and makes a real
HTTP request to the advertised address from inside the service.
"""

import http.client
import json
import re
import socket
from typing import Any

import pytest

from scalo.cli import ServiceApp, VersionInfo


def _get(port: int, path: str) -> tuple[int, dict]:
    """GET a JSON probe, returning (status, body).

    http.client keeps the fixed host/port explicit and returns 4xx/5xx as
    ordinary responses -- these tests assert on 503 as much as on 200.
    """
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read())
    finally:
        conn.close()


class _ProbeApp(ServiceApp):
    """Service that probes its own observability port while running."""

    name = "obs-probe-app"
    env_prefix = "OBS_PROBE"

    def version_info(self) -> VersionInfo:
        return VersionInfo(self.name, "0.1.0")

    def run_service(self, config) -> None:
        # Mixed values: ports, (status, body) pairs and a startup response.
        self.observed: dict[str, Any] = {}
        port = self._observability.bound_address[1]
        self.observed["port"] = port
        self.observed["livez"] = _get(port, "/livez")
        self.observed["started_flag"] = self.health().startup_response()
        self.observed["readyz_before"] = _get(port, "/readyz")
        self.health().set_ready()
        self.observed["readyz_after"] = _get(port, "/readyz")


class _ManualProbeApp(_ProbeApp):
    """The same probe, on a service that marks itself ready."""

    name = "obs-manual-probe-app"
    manual_readiness = True


def _run(app: ServiceApp, addr: str = "127.0.0.1:0") -> None:
    with pytest.raises(SystemExit) as exc:
        app.cli(["run", "--metrics-addr", addr])
    assert exc.value.code in (0, None), f"service exited {exc.value.code}"


class TestServiceAppServesTheAdvertisedPort:
    def test_livez_answers_during_run(self):
        app = _ProbeApp()
        _run(app)
        status, body = app.observed["livez"]
        assert status == 200
        assert body["status"] == "alive"

    @pytest.mark.parametrize(
        ("app_class", "before"),
        [
            # Ready once run_service has control, as scalo-rs's runtime hands over.
            (_ProbeApp, (200, {"status": "ready"})),
            # The app and scalo share ONE HealthManager, so the app's set_ready reaches /readyz.
            (_ManualProbeApp, (503, {"status": "not_ready"})),
        ],
    )
    def test_readiness_at_handoff(self, app_class: type[_ProbeApp], before: tuple[int, dict]):
        app = app_class()
        _run(app)
        assert app.observed["readyz_before"] == before
        assert app.observed["readyz_after"] == (200, {"status": "ready"})

    def test_startup_marked_before_service_runs(self):
        # ServiceApp calls health().set_started() before handing control to
        # run_service, so a startupProbe arriving during startup gets 200
        # rather than a 503 that would restart the pod. There is no startup
        # ROUTE -- the probe targets /livez -- so assert the flag itself plus
        # the endpoint that probe actually hits.
        app = _ProbeApp()
        _run(app)
        assert app.observed["started_flag"]["status"] == "started"
        assert app.observed["livez"][0] == 200

    def test_port_is_closed_after_run(self):
        app = _ProbeApp()
        _run(app)
        port = app.observed["port"]
        # Re-probing must now fail to connect -- the listener is gone.
        with pytest.raises(OSError):
            _get(port, "/livez")

    def test_server_handle_released_after_run(self):
        app = _ProbeApp()
        _run(app)
        assert app._observability is None


class TestAsyncService:
    def test_async_service_also_gets_the_port(self):
        class _AsyncApp(ServiceApp):
            name = "obs-async-app"
            env_prefix = "OBS_ASYNC"

            def version_info(self) -> VersionInfo:
                return VersionInfo(self.name, "0.1.0")

            def run_service(self, config) -> None:  # pragma: no cover
                raise AssertionError("async path should be used")

            async def run_service_async(self, config) -> None:
                port = self._observability.bound_address[1]
                self.observed = _get(port, "/livez")

        app = _AsyncApp()
        _run(app)
        assert app.observed[0] == 200


class TestOptOut:
    def test_disabled_binds_nothing(self):
        class _NoObsApp(ServiceApp):
            name = "obs-off-app"
            env_prefix = "OBS_OFF"
            serve_observability = False

            def version_info(self) -> VersionInfo:
                return VersionInfo(self.name, "0.1.0")

            def run_service(self, config) -> None:
                self.observed = self._observability

        app = _NoObsApp()
        _run(app)
        assert app.observed is None


class TestBindFailureNamesTheAddressAndTheKnob:
    def test_occupied_port_fails_with_the_address_and_the_flag(self, capsys):
        # The bind stays fatal; what is asserted here is that the operator is
        # told which address failed and what moves it.
        with socket.socket() as held:
            held.bind(("127.0.0.1", 0))
            held.listen(1)
            addr = f"127.0.0.1:{held.getsockname()[1]}"

            app = _ProbeApp()
            with pytest.raises(SystemExit) as exc:
                app.cli(["run", "--metrics-addr", addr])

        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert addr in err
        assert "--metrics-addr" in err
        assert "METRICS_ADDR" in err
        assert "serve_observability" in err


class TestMetricsAccessor:
    def test_a_counter_from_it_is_served(self):
        class _CountingApp(_ProbeApp):
            name = "obs-counting-app"

            def run_service(self, config) -> None:
                assert self.metrics() is self._observability.metrics
                self.metrics().counter("greetings_total", "Greetings sent").inc()
                conn = http.client.HTTPConnection("127.0.0.1", self._observability.bound_address[1], timeout=5)
                conn.request("GET", "/metrics")
                self.scraped = conn.getresponse().read().decode()
                conn.close()

        app = _CountingApp()
        _run(app)

        assert re.search(r"^greetings_total(\{.*\})? 1\.0$", app.scraped, re.MULTILINE)

    def test_there_is_none_before_run(self):
        with pytest.raises(RuntimeError, match="the run command makes it"):
            _ProbeApp().metrics()

    def test_a_service_counts_into_nothing_when_metrics_fail_to_start(self, monkeypatch, capfd):
        class _CountingApp(_ProbeApp):
            def run_service(self, config) -> None:
                self.metrics().counter("greetings_total", "Greetings sent").inc()
                self.scraped = _get(self._observability.bound_address[1], "/metrics")

        monkeypatch.delenv("OBS_PROBE_METRICS_BACKEND", raising=False)
        monkeypatch.setenv("OBS_PROBE_METRICS__OTEL__ENABLED", "maybe")
        app = _CountingApp()
        _run(app)

        assert app.scraped == (404, {"error": "metrics not configured"})
        assert "metrics initialisation failed" in capfd.readouterr().err


class TestHealthAccessor:
    def test_health_is_stable_across_calls(self):
        app = _ProbeApp()
        assert app.health() is app.health()

    def test_health_available_before_run(self):
        # Apps register readiness checks during construction/startup, so the
        # manager must exist without having run the service.
        app = _ProbeApp()
        app.health().register_ready_check("noop", lambda: True)
        assert app.health().is_ready() is False
