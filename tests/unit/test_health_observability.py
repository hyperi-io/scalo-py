#  Project:   scalo
#  File:      tests/unit/test_health_observability.py
#  Purpose:   Tests for the dedicated observability listener
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Tests for the observability port (scalo-py#5).

The defect these guard: ServiceApp advertised --metrics-addr / METRICS_ADDR
and logged the address, but nothing ever bound it, so Prometheus scrapes and
kubelet probes aimed at that port got connection-refused.
"""

import http.client
import json
import socket
import threading
import time
from pathlib import Path

import pytest

from scalo.health import (
    HealthManager,
    ObservabilityServer,
    parse_addr,
    serve_observability,
)

LOCAL = "127.0.0.1:0"


def _ipv6_loopback_available() -> bool:
    """Return True when this host can bind the IPv6 loopback."""
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(("::1", 0))
    except OSError:
        return False
    return True


def _get(port: int, path: str, host: str = "127.0.0.1") -> tuple[int, dict | bytes, str]:
    """GET a path, returning (status, parsed-or-raw body, content type).

    http.client rather than urllib.request: the host and scheme are fixed,
    so there is no URL to parse and no scheme to get wrong, and a 4xx/5xx
    comes back as an ordinary response instead of an exception -- which is
    the whole point here, since most of these assertions are ABOUT the
    non-200 statuses.
    """
    conn = http.client.HTTPConnection(host, port, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        status, raw = resp.status, resp.read()
        ctype = resp.getheader("Content-Type") or ""
    finally:
        conn.close()
    if ctype.startswith("application/json"):
        return status, json.loads(raw), ctype
    return status, raw, ctype


def _get_json(port: int, path: str) -> tuple[int, dict, str]:
    """GET a path that must answer JSON, returning (status, parsed body, content type)."""
    status, body, ctype = _get(port, path)
    assert isinstance(body, dict), f"{path} answered {ctype!r}, not JSON"
    return status, body, ctype


def _port(srv: ObservabilityServer) -> int:
    """Return the port a started server is bound to."""
    addr = srv.bound_address
    assert addr is not None, "server is not running"
    return addr[1]


@pytest.fixture
def server():
    """A started observability server on an ephemeral port."""
    health = HealthManager()
    srv = serve_observability(health, None, LOCAL)
    yield srv, health, _port(srv)
    srv.stop()


class TestParseAddr:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("0.0.0.0:9090", ("0.0.0.0", 9090)),
            ("127.0.0.1:8080", ("127.0.0.1", 8080)),
            (":9090", ("0.0.0.0", 9090)),
            ("0.0.0.0:0", ("0.0.0.0", 0)),
            ("localhost", ("localhost", 9090)),
            ("[::]:9090", ("::", 9090)),
            ("[::1]:8080", ("::1", 8080)),
            ("", ("0.0.0.0", 9090)),
        ],
    )
    def test_parses(self, raw: str, expected: tuple[str, int]):
        assert parse_addr(raw) == expected

    def test_rejects_non_numeric_port(self):
        with pytest.raises(ValueError, match="invalid port"):
            parse_addr("0.0.0.0:http")

    def test_rejects_malformed_ipv6(self):
        with pytest.raises(ValueError, match="malformed IPv6"):
            parse_addr("[::9090")


class TestProbeSemantics:
    def test_liveness_alive_before_ready(self, server):
        _, _, port = server
        status, body, ctype = _get_json(port, "/livez")
        assert status == 200
        assert body["status"] == "alive"
        assert ctype.startswith("application/json")

    def test_readiness_503_until_set_ready(self, server):
        _, health, port = server
        assert _get_json(port, "/readyz")[:2] == (503, {"status": "starting"})
        health.set_started()
        assert _get_json(port, "/readyz")[:2] == (503, {"status": "not_ready"})
        health.set_ready()
        assert _get_json(port, "/readyz")[:2] == (200, {"status": "ready"})

    def test_startup_state_is_not_served_as_a_route(self, server):
        """Startup state still exists on the manager; it has no endpoint.

        A startupProbe targets /livez -- Kubernetes suspends liveness until it
        passes, so one path covers both without the two drifting apart.
        """
        _, health, port = server
        health.set_started()
        assert _get(port, "/livez")[0] == 200

    def test_failing_ready_check_keeps_503(self, server):
        _, health, port = server
        health.set_ready()
        health.register_ready_check("db", lambda: False)
        status, body, _ = _get_json(port, "/readyz")
        assert status == 503
        assert body == {"status": "not_ready"}

    def test_raising_check_is_treated_as_failure(self, server):
        _, health, port = server
        health.set_ready()

        def boom() -> bool:
            raise RuntimeError("db down")

        health.register_ready_check("db", boom)
        assert _get(port, "/readyz")[0] == 503

    def test_hung_check_times_out_rather_than_pinning_the_handler(self, server):
        # The probe must answer within the per-check budget. Serving these
        # off the SYNC response path would not enforce the timeout at all,
        # and a hung check would hold the handler thread indefinitely while
        # the kubelet kept retrying.
        _, health, port = server
        health.set_ready()
        release = threading.Event()
        finished = threading.Event()

        def hung() -> bool:
            # Held until the test lets go. Without a timeout the probe waits on it and _get gives up after 5 s.
            release.wait(30)
            finished.set()
            return True

        health.register_ready_check("hung", hung, per_check_timeout=0.5)

        try:
            status, body, _ = _get_json(port, "/readyz")
            answered_while_hung = not finished.is_set()
        finally:
            release.set()

        assert status == 503
        assert body == {"status": "not_ready"}
        assert answered_while_hung, "the probe waited for the check -- timeout not enforced"

    def test_server_still_answers_after_a_hung_check(self, server):
        _, health, port = server
        # Readiness runs its checks only once the flag is set.
        health.set_ready()
        health.register_ready_check("hung", lambda: time.sleep(30) or True, per_check_timeout=0.5)
        _get(port, "/readyz")
        # Liveness is unaffected by a stuck readiness check.
        assert _get(port, "/livez")[0] == 200


class TestCanonicalPaths:
    def test_liveness_path(self, server):
        _, _, port = server
        assert _get(port, "/livez")[0] == 200

    def test_readiness_path(self, server):
        _, health, port = server
        health.set_ready()
        assert _get(port, "/readyz")[0] == 200

    @pytest.mark.parametrize(
        "path",
        ["/healthz", "/health/live", "/health/ready", "/health/startup", "/startupz"],
    )
    def test_retired_paths_404(self, server, path: str):
        """Retired paths are GONE, not quietly still answering.

        An alias that keeps returning 200 hides a probe still aimed at the old
        name, which is how a chart/app mismatch survives unnoticed.
        """
        _, health, port = server
        health.set_ready()
        health.set_started()
        assert _get(port, path)[0] == 404

    def test_trailing_slash_and_query_tolerated(self, server):
        _, _, port = server
        assert _get(port, "/livez/")[0] == 200
        assert _get(port, "/livez?verbose=1")[0] == 200

    def test_unknown_path_404s(self, server):
        _, _, port = server
        assert _get(port, "/nope")[0] == 404


class TestMetricsEndpoint:
    def test_404_when_no_metrics_manager(self, server):
        _, _, port = server
        assert _get(port, "/metrics")[0] == 404

    def test_serves_the_managers_body_and_content_type(self):
        # The server's job is to pass the manager's output through
        # unaltered. A stub keeps that contract testable without the
        # optional [metrics] extra, and with no conditional guard on this
        # test at all -- the REAL prometheus path runs end-to-end against a
        # live ServiceApp in test_cli_scrub_metrics_wiring.py.
        class _Manager:
            def get_metrics(self):
                return b"obs_widgets_total 1.0\n"

            def get_content_type(self):
                return "text/plain; version=0.0.4"

        srv = serve_observability(HealthManager(), _Manager(), LOCAL)
        try:
            status, raw, ctype = _get(_port(srv), "/metrics")
            assert status == 200
            assert "text/plain" in ctype
            assert b"obs_widgets_total 1.0" in raw
        finally:
            srv.stop()

    def test_accepts_a_str_body_from_the_manager(self):
        # Backends differ: one returns bytes, another str. Both must serve.
        class _StrManager:
            def get_metrics(self):
                return "obs_str_total 2.0\n"

            def get_content_type(self):
                return "text/plain"

        srv = serve_observability(HealthManager(), _StrManager(), LOCAL)
        try:
            status, raw, _ = _get(_port(srv), "/metrics")
            assert status == 200
            assert b"obs_str_total 2.0" in raw
        finally:
            srv.stop()


class TestDoesNotLeakInternals:
    """The port is unauthenticated -- errors must not describe the inside."""

    def test_metrics_failure_returns_generic_body(self):
        secret = "/etc/private/db.conf password=hunter2"

        class _Exploding:
            def get_metrics(self):
                raise RuntimeError(secret)

            def get_content_type(self):
                return "text/plain"

        srv = serve_observability(HealthManager(), _Exploding(), LOCAL)
        try:
            status, body, _ = _get(_port(srv), "/metrics")
            assert status == 500
            assert secret not in json.dumps(body)
            assert "hunter2" not in json.dumps(body)
        finally:
            srv.stop()

    def test_content_type_cannot_inject_a_header(self):
        class _Injecting:
            def get_metrics(self):
                return b"scalo_ok 1\n"

            def get_content_type(self):
                return "text/plain\r\nX-Injected: yes"

        srv = serve_observability(HealthManager(), _Injecting(), LOCAL)
        try:
            conn = http.client.HTTPConnection("127.0.0.1", _port(srv), timeout=5)
            try:
                conn.request("GET", "/metrics")
                resp = conn.getresponse()
                resp.read()
                assert resp.getheader("X-Injected") is None
            finally:
                conn.close()
        finally:
            srv.stop()

    def test_handler_has_a_socket_timeout(self):
        # Without it a stalled client pins a thread for good.
        from scalo.health.observability import REQUEST_TIMEOUT_SECONDS, _make_handler

        handler = _make_handler(HealthManager(), None)
        assert handler.timeout == REQUEST_TIMEOUT_SECONDS
        assert REQUEST_TIMEOUT_SECONDS > 0


class TestLifecycle:
    def test_start_is_idempotent(self):
        srv = ObservabilityServer(HealthManager(), None, LOCAL)
        try:
            srv.start()
            first = srv.bound_address
            srv.start()
            assert srv.bound_address == first
        finally:
            srv.stop()

    def test_stop_is_idempotent(self):
        srv = serve_observability(HealthManager(), None, LOCAL)
        srv.stop()
        srv.stop()
        assert not srv.is_running
        assert srv.bound_address is None

    def test_context_manager_releases_port(self):
        with ObservabilityServer(HealthManager(), None, LOCAL) as srv:
            port = _port(srv)
            assert _get(port, "/livez")[0] == 200
        assert not srv.is_running
        # Port is free again -- rebinding it explicitly must succeed.
        again = ObservabilityServer(HealthManager(), None, f"127.0.0.1:{port}")
        again.start()
        again.stop()

    @pytest.mark.parametrize(
        ("addr", "probe_hosts"),
        [
            pytest.param("127.0.0.1:0", ["127.0.0.1"], id="ipv4"),
            pytest.param("[::1]:0", ["::1"], id="ipv6-loopback"),
            pytest.param("[::]:0", ["::1", "127.0.0.1"], id="ipv6-any-dual-stack"),
        ],
    )
    def test_answers_on_every_bind_address_form(self, addr, probe_hosts):
        if ":" in addr.split("]")[0] and not _ipv6_loopback_available():
            pytest.skip("this host has no IPv6 loopback to bind")
        with ObservabilityServer(HealthManager(), None, addr) as srv:
            for host in probe_hosts:
                assert _get(_port(srv), "/livez", host=host)[0] == 200, f"no answer on {host}"

    def test_bind_failure_raises_rather_than_going_quiet(self):
        # A service that cannot open its observability port must say so.
        # Swallowing this is precisely the defect scalo-py#5 is about.
        first = serve_observability(HealthManager(), None, LOCAL)
        port = _port(first)
        try:
            with pytest.raises(OSError):
                serve_observability(HealthManager(), None, f"127.0.0.1:{port}")
        finally:
            first.stop()


_PROBE_PARITY = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "probe_bodies_parity.json").read_text(encoding="utf-8")
)["bodies"]


def _health_saying(status: str) -> HealthManager:
    """Return a HealthManager whose probe answers ``status``."""
    health = HealthManager()
    if status in ("ready", "not_ready"):
        health.set_started()
    if status == "ready":
        health.set_ready()
    return health


def _raw_get(port: int, path: str) -> tuple[int, bytes, str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.read(), resp.getheader("Content-Type") or ""
    finally:
        conn.close()


@pytest.mark.parametrize(
    "row", _PROBE_PARITY, ids=lambda r: f"{r['path']}-{r['status']}-{json.loads(r['body'])['status']}"
)
@pytest.mark.parametrize("listener", ["observability-port", "fastapi-router"])
def test_probe_bodies_are_scalo_rs_bytes(row, listener):
    health = _health_saying(json.loads(row["body"])["status"])
    if listener == "observability-port":
        srv = serve_observability(health, None, LOCAL)
        try:
            status, body, ctype = _raw_get(_port(srv), row["path"])
        finally:
            srv.stop()
    else:
        fastapi = pytest.importorskip("fastapi")
        from fastapi.testclient import TestClient

        from scalo.health import create_health_router

        app = fastapi.FastAPI()
        app.include_router(create_health_router(health))
        resp = TestClient(app).get(row["path"])
        status, body, ctype = resp.status_code, resp.content, resp.headers["content-type"]
    assert (status, body) == (row["status"], row["body"].encode("utf-8"))
    assert ctype.startswith(row["content_type"])
