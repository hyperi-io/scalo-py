#  Project:   scalo
#  File:      tests/unit/test_health_observability.py
#  Purpose:   Tests for the dedicated observability listener
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Tests for the observability port (scalo-py#5).

The address --metrics-addr or METRICS_ADDR names is bound, and answers a
Prometheus scrape and the kubelet's probes.
"""

import asyncio
import http.client
import json
import socket
import struct
import threading
import time
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from scalo.health import (
    HealthManager,
    ObservabilityServer,
    parse_addr,
    serve_observability,
)
from scalo.health.observability import _ProbeHTTPServer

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


def _probe_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("scalo-observability-")]


class TestProbeLoops:
    def test_a_probe_that_closes_early_prints_no_traceback(self, server, capfd):
        observability, _, port = server
        # stop() then waits for each request's thread.
        observability._httpd.daemon_threads = False
        reset_on_close = struct.pack("ii", 1, 0)
        for _ in range(20):
            with socket.create_connection(("127.0.0.1", port)) as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, reset_on_close)
                probe.sendall(b"GET /livez HTTP/1.0\r\n\r\n")
        assert _get(port, "/livez")[0] == 200
        observability.stop()

        assert capfd.readouterr().err == ""

    def test_an_error_in_a_request_prints_its_traceback(self, capfd):
        class _Broken(BaseHTTPRequestHandler):
            def handle(self):
                raise ValueError("broken handler")

        with _ProbeHTTPServer(("127.0.0.1", 0), _Broken) as listener:
            listener.daemon_threads = False
            with socket.create_connection(("127.0.0.1", listener.server_port)):
                listener.handle_request()

        assert "ValueError: broken handler" in capfd.readouterr().err

    def test_a_pooled_async_client_survives_from_probe_to_probe(self):
        httpx = pytest.importorskip("httpx")

        class _Dependency(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        dependency = ThreadingHTTPServer(("127.0.0.1", 0), _Dependency)
        dependency.daemon_threads = True
        threading.Thread(target=dependency.serve_forever, daemon=True).start()
        client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{dependency.server_port}", trust_env=False)

        async def reachable() -> bool:
            return (await client.get("/")).status_code == 200

        health = HealthManager()
        health.register_ready_check("dependency", reachable)
        health.set_ready()
        try:
            with ObservabilityServer(health, None, LOCAL) as srv:
                statuses = [_get(_port(srv), "/readyz")[0] for _ in range(4)]
        finally:
            dependency.shutdown()
            dependency.server_close()
        assert statuses == [200, 200, 200, 200]

    def test_an_async_check_that_ignores_its_cancel_does_not_hold_the_next_probe(self):
        release = threading.Event()

        async def stubborn() -> bool:
            # Bounded, so a probe that waits for the check fails the test rather than hanging it.
            deadline = time.monotonic() + 3
            while not release.is_set() and time.monotonic() < deadline:
                with suppress(asyncio.CancelledError):
                    await asyncio.sleep(0.01)
            return True

        health = HealthManager()
        health.register_ready_check("stubborn", stubborn, per_check_timeout=0.1)
        health.set_ready()
        with ObservabilityServer(health, None, LOCAL) as srv:
            try:
                statuses = [_get(_port(srv), "/readyz")[0] for _ in range(3)]
            finally:
                release.set()
            time.sleep(0.2)
            recovered = _get(_port(srv), "/readyz")[0]
        assert statuses == [503, 503, 503]
        assert recovered == 200

    def test_a_readiness_check_that_blocks_its_loop_leaves_liveness_answering(self):
        blocking, finished = threading.Event(), threading.Event()

        async def blocks() -> bool:
            blocking.set()
            time.sleep(2)  # no await, so its loop runs nothing else until it returns
            finished.set()
            return True

        health = HealthManager()
        health.register_ready_check("blocks", blocks, per_check_timeout=5)
        health.set_ready()
        with ObservabilityServer(health, None, LOCAL) as srv:
            readiness = threading.Thread(target=_get, args=(_port(srv), "/readyz"))
            readiness.start()
            assert blocking.wait(5)
            began = time.monotonic()
            status = _get(_port(srv), "/livez")[0]
            took = time.monotonic() - began
            answered_while_blocked = not finished.is_set()
            readiness.join(10)

        assert status == 200
        assert answered_while_blocked, "liveness waited for the readiness check"
        assert took < 1.0

    def test_stop_ends_both_probe_threads(self):
        before = set(_probe_threads())
        srv = serve_observability(HealthManager(), None, LOCAL)
        started = sorted(t.name for t in set(_probe_threads()) - before)
        assert started == ["scalo-observability-liveness", "scalo-observability-readiness"]
        assert _get(_port(srv), "/livez")[0] == 200
        srv.stop()
        assert set(_probe_threads()) <= before

    def test_two_stuck_loops_share_the_one_stop_timeout(self):
        release = threading.Event()
        blocking = [threading.Event(), threading.Event()]

        def blocks(entered: threading.Event):
            async def check() -> bool:
                entered.set()
                release.wait(10)  # blocks the loop, so it cannot be told to stop
                return True

            return check

        health = HealthManager()
        health.register_live_check("live", blocks(blocking[0]))
        health.register_ready_check("ready", blocks(blocking[1]))
        health.set_ready()
        before = set(_probe_threads())
        srv = serve_observability(health, None, LOCAL)
        port = _port(srv)

        def ask(path: str) -> None:
            # stop() closes the connection with no answer.
            with suppress(OSError, http.client.HTTPException):
                _raw_get(port, path)

        probes = [threading.Thread(target=ask, args=(path,), daemon=True) for path in ("/livez", "/readyz")]
        try:
            for probe in probes:
                probe.start()
            assert all(entered.wait(5) for entered in blocking)
            began = time.monotonic()
            srv.stop(timeout=2.0)
            took = time.monotonic() - began
        finally:
            release.set()
            for thread in (*probes, *(set(_probe_threads()) - before)):
                thread.join(10)
        # One timeout plus the accept loop's 0.5 s poll, where a timeout each would take 4 s.
        assert 1.5 < took < 3.5

    def test_a_bind_failure_leaves_no_probe_thread_behind(self):
        with ObservabilityServer(HealthManager(), None, LOCAL) as first:
            before = threading.enumerate()
            with pytest.raises(OSError):
                serve_observability(HealthManager(), None, f"127.0.0.1:{_port(first)}")
            assert [left for left in threading.enumerate() if left not in before] == []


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
        from scalo.health.observability import REQUEST_TIMEOUT_SECONDS, _make_handler, _ProbeLoop

        handler = _make_handler(HealthManager(), None, _ProbeLoop("liveness"), _ProbeLoop("readiness"))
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
        if addr.startswith("[") and not _ipv6_loopback_available():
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
