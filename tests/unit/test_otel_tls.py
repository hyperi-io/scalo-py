#  Project:   scalo
#  File:      tests/unit/test_otel_tls.py
#  Purpose:   OTLP export over TLS on scalo's profiles, to real collectors on a private CA
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED
"""Each OTLP exporter sends to an HTTPS or gRPC listener on loopback, so every handshake is a real one."""

import datetime
import http.server
import select
import socket
import ssl
import threading
from concurrent import futures
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("opentelemetry.exporter.otlp.proto.http")

from common.pki import Pki, encrypted_key
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from scalo import otel_tls
from scalo._loguru import logger
from scalo.crypto import server_ssl_context
from scalo.metrics import create_metrics
from scalo.metrics.opentelemetry_backend import _create_otlp_exporter
from scalo.otel_backoff import GatedMetricExporter, GatedSpanExporter
from scalo.otel_tls import grpc_credentials, http_session
from scalo.otel_tracing import OtelTracingConfig, _build_span_exporter, config_from_cascade, resolve

SIGNALS = ("TRACES", "METRICS")
PUBLIC_CA = {"name": "hosted", "reason": "the collector holds an RSA certificate", "signatures": "public_pki"}


@pytest.fixture(autouse=True)
def _clear_otlp_env(monkeypatch):
    for signal in ("", "TRACES_", "METRICS_"):
        for name in ("ENDPOINT", "PROTOCOL", "CERTIFICATE", "CLIENT_CERTIFICATE", "CLIENT_KEY"):
            monkeypatch.delenv(f"OTEL_EXPORTER_OTLP_{signal}{name}", raising=False)
        for transport in ("HTTP", "GRPC"):
            monkeypatch.delenv(f"OTEL_PYTHON_EXPORTER_OTLP_{transport}_{signal}CREDENTIAL_PROVIDER", raising=False)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture
def logged():
    """Every line logged during the test."""
    lines: list[str] = []
    sink = logger.add(lines.append, format="{message}", level="DEBUG")
    yield lines
    logger.remove(sink)


@pytest.fixture(scope="module")
def pki(tmp_path_factory) -> Pki:
    return Pki(tmp_path_factory.mktemp("pki"), "scalo test CA")


@pytest.fixture(scope="module")
def other_ca(tmp_path_factory) -> str:
    return Pki(tmp_path_factory.mktemp("other"), "another CA").ca


class _Collector:
    """An OTLP http receiver that keeps each request's path, TLS version, group and client certificate."""

    def __init__(self, context: ssl.SSLContext) -> None:
        self.requests: list[tuple[str, str | None, str | None, bool]] = []
        self.clients: list[int] = []
        requests, clients = self.requests, self.clients

        class Receiver(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                tls = self.connection
                client = tls.getpeercert()
                requests.append((self.path, tls.version(), tls.group(), bool(client)))
                clients.append(int(client["serialNumber"], 16) if client else 0)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                pass

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                """A refused handshake is the client's to report."""

        self._server = Server(("127.0.0.1", 0), Receiver)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
        self.endpoint = f"https://localhost:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def collector(pki):
    """A collector on scalo's own cnsa2 listener."""
    cert, key = pki.issue("collector")
    collector = _Collector(server_ssl_context(cert_file=cert, key_file=key))
    yield collector
    collector.stop()


@pytest.fixture
def rsa_collector(pki):
    """A collector cnsa2 refuses, because its certificate is RSA."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*pki.issue("rsa", rsa.generate_private_key(public_exponent=65537, key_size=2048)))
    collector = _Collector(context)
    yield collector
    collector.stop()


def _exporter(signal: str, endpoint: str, tls: Any = None, protocol: str = "http", timeout: int = 30_000) -> Any:
    """Build one signal's exporter as setup does, inside its backoff gate."""
    if signal == "TRACES":
        config = resolve(
            OtelTracingConfig(endpoint=endpoint, protocol=protocol, export_timeout_millis=timeout, tls=tls)
        )
        return GatedSpanExporter(_build_span_exporter(config), 60, endpoint)
    return GatedMetricExporter(_create_otlp_exporter(protocol, endpoint, timeout, {}, tls=tls), 60, endpoint)


def _export(signal: str, exporter: Any) -> bool:
    """Send one span or one counter, returning whether the collector took it."""
    if signal == "TRACES":
        memory = InMemorySpanExporter()
        provider = TracerProvider(shutdown_on_exit=False)
        provider.add_span_processor(SimpleSpanProcessor(memory))
        provider.get_tracer("t").start_span("one").end()
        exporter.export(memory.get_finished_spans())
    else:
        reader = InMemoryMetricReader()
        provider = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
        provider.get_meter("t").create_counter("one").add(1)
        exporter.export(reader.get_metrics_data())
    exporter.shutdown()
    return exporter.gate.consecutive_failures == 0


@pytest.fixture
def connect_proxy():
    """A loopback CONNECT proxy: its URL, and the targets it was asked for."""
    listener = socket.create_server(("127.0.0.1", 0))
    targets: list[str] = []

    def tunnel() -> None:
        client, _address = listener.accept()
        target = client.recv(65536).split()[1].decode("ascii")
        targets.append(target)
        host, port = target.rsplit(":", 1)
        with client, socket.create_connection((host, int(port))) as upstream:
            client.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            other = {client: upstream, upstream: client}
            while True:
                for end in select.select(list(other), [], [], 5)[0]:
                    data = end.recv(65536)
                    if not data:
                        return
                    other[end].sendall(data)

    thread = threading.Thread(target=tunnel, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{listener.getsockname()[1]}", targets
    listener.close()
    thread.join(5)


def test_a_collector_behind_a_proxy_is_reached_on_cnsa2(monkeypatch, collector, pki, connect_proxy):
    url, targets = connect_proxy
    monkeypatch.setenv("HTTPS_PROXY", url)
    for name in ("https_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)

    assert _export("TRACES", _exporter("TRACES", collector.endpoint, {"trust": "bundle", "ca_paths": pki.ca}))

    assert targets == [collector.endpoint.removeprefix("https://")]
    assert collector.requests == [("/v1/traces", "TLSv1.3", "MLKEM1024", False)]


@pytest.mark.parametrize("source", ["section", "variable"])
def test_a_bundle_leaves_the_os_store_out(monkeypatch, collector, pki, other_ca, source):
    """``SSL_CERT_FILE`` is what OpenSSL loads as the OS store."""
    monkeypatch.setenv("SSL_CERT_FILE", pki.ca)
    assert _export("TRACES", _exporter("TRACES", collector.endpoint, {"ca_paths": other_ca}))

    if source == "variable":
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_CERTIFICATE", other_ca)
    tls = {"trust": "bundle", "ca_paths": other_ca} if source == "section" else None
    assert not _export("TRACES", _exporter("TRACES", collector.endpoint, tls, timeout=2_000))


@pytest.mark.parametrize("signal", SIGNALS)
@pytest.mark.parametrize("source", ["section", "variable", "signal variable"])
def test_an_https_collector_on_a_private_ca_is_reached_on_cnsa2(monkeypatch, collector, pki, signal, source):
    tls = {"trust": "bundle", "ca_paths": pki.ca} if source == "section" else None
    if source != "section":
        infix = f"{signal}_" if source == "signal variable" else ""
        monkeypatch.setenv(f"OTEL_EXPORTER_OTLP_{infix}CERTIFICATE", pki.ca)

    assert _export(signal, _exporter(signal, collector.endpoint, tls))

    assert collector.requests == [(f"/v1/{signal.lower()}", "TLSv1.3", "MLKEM1024", False)]


@pytest.mark.parametrize("signal", SIGNALS)
@pytest.mark.parametrize("trusted", ["another CA", "the OS store", "requests' bundle"])
def test_a_collector_on_an_untrusted_ca_fails_naming_the_endpoint(
    monkeypatch, collector, pki, other_ca, logged, signal, trusted
):
    """The CA ``requests`` is given on its own is no trust anchor here."""
    if trusted == "requests' bundle":
        monkeypatch.setenv("REQUESTS_CA_BUNDLE", pki.ca)
    tls = {"trust": "bundle", "ca_paths": [other_ca]} if trusted == "another CA" else None

    assert not _export(signal, _exporter(signal, collector.endpoint, tls, timeout=2_000))

    assert collector.requests == []
    assert f"exporter reported failure to {collector.endpoint}" in "".join(logged)


@pytest.mark.parametrize("signal", SIGNALS)
def test_a_collector_cnsa2_refuses_needs_an_exception(rsa_collector, pki, signal):
    trust = {"ca_paths": pki.ca}

    assert not _export(signal, _exporter(signal, rsa_collector.endpoint, trust, timeout=2_000))
    assert _export(signal, _exporter(signal, rsa_collector.endpoint, {**trust, "exception": PUBLIC_CA}))

    assert [path for path, *_ in rsa_collector.requests] == [f"/v1/{signal.lower()}"]


def test_an_exception_reaches_the_collector_alone(collector, rsa_collector, pki):
    """A session widened for one origin holds another host to the plain profile."""
    import requests

    session = http_session(collector.endpoint, {"ca_paths": pki.ca, "exception": PUBLIC_CA}, "TRACES", "otel_tracing")
    assert session is not None

    assert session.post(f"{collector.endpoint}/v1/traces", data=b"x").ok
    with pytest.raises(requests.exceptions.SSLError):
        session.post(f"{rsa_collector.endpoint}/v1/traces", data=b"x")


@pytest.mark.parametrize("source", ["section", "variables", "one file"])
def test_a_client_certificate_reaches_the_collector(monkeypatch, tmp_path, pki, source):
    cert, key = pki.issue("mtls-collector")
    client_cert, client_key = pki.issue("client")
    collector = _Collector(server_ssl_context(cert_file=cert, key_file=key, ca_files=pki.ca, client_auth="required"))
    tls: dict[str, Any] = {"ca_paths": pki.ca}
    if source == "section":
        tls |= {"client_cert_path": client_cert, "client_key_path": client_key}
    elif source == "one file":
        both = tmp_path / "both.pem"
        both.write_bytes(Path(client_cert).read_bytes() + Path(client_key).read_bytes())
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE", str(both))
    else:
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE", client_cert)
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_CLIENT_KEY", client_key)
    try:
        assert _export("TRACES", _exporter("TRACES", collector.endpoint, tls))
        assert collector.requests == [("/v1/traces", "TLSv1.3", "MLKEM1024", True)]
    finally:
        collector.stop()


@pytest.mark.parametrize("signal", SIGNALS)
def test_a_renewed_client_certificate_is_presented_at_the_next_export(tmp_path, monkeypatch, pki, logged, signal):
    cert, key = pki.issue("renewal-collector")
    collector = _Collector(server_ssl_context(cert_file=cert, key_file=key, ca_files=pki.ca, client_auth="required"))
    served = tmp_path / "client.pem"
    tls = {"trust": "bundle", "ca_paths": pki.ca, "client_cert_path": served.name, "client_key_path": served.name}
    pairs = ["".join(Path(path).read_text(encoding="ascii") for path in pki.issue(name)) for name in ("first", "next")]
    served.write_text(pairs[0], encoding="ascii")
    monkeypatch.chdir(tmp_path)
    session = http_session(collector.endpoint, tls, signal, "otel")
    assert session is not None
    monkeypatch.chdir(tmp_path.parent)

    def presented() -> int:
        assert session.post(f"{collector.endpoint}/v1/x", data=b"x").ok
        return collector.clients[-1]

    try:
        first = presented()
        served.write_text("half a file", encoding="ascii")
        assert [presented(), presented()] == [first, first]
        served.write_text(pairs[1], encoding="ascii")
        assert presented() != first
    finally:
        collector.stop()
    (warning,) = [line for line in logged if "keeping the ones in use" in line]
    assert str(served) in warning


@pytest.mark.parametrize("trust", ["native", "bundle", "variable"])
def test_a_grpc_collector_is_reached_with_a_warning(monkeypatch, pki, logged, trust):
    import grpc
    from opentelemetry.proto.collector.trace.v1 import trace_service_pb2, trace_service_pb2_grpc

    received = []

    class Receiver(trace_service_pb2_grpc.TraceServiceServicer):
        def Export(self, request, context):  # noqa: N802 - name fixed by the generated servicer
            received.append(request)
            return trace_service_pb2.ExportTraceServiceResponse()

    cert, key = (Path(path).read_bytes() for path in pki.issue("grpc"))
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=1))
    trace_service_pb2_grpc.add_TraceServiceServicer_to_server(Receiver(), server)
    port = server.add_secure_port("127.0.0.1:0", grpc.ssl_server_credentials([(key, cert)]))
    server.start()
    tls = None if trust == "variable" else {"trust": trust, "ca_paths": [pki.ca]}
    if trust == "variable":
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_CERTIFICATE", pki.ca)
    try:
        assert _export("TRACES", _exporter("TRACES", f"https://localhost:{port}", tls, protocol="grpc"))
    finally:
        server.stop(grace=None)

    assert len(received) == 1
    assert "set protocol: http" in "".join(logged)


@pytest.mark.parametrize("build", [http_session, grpc_credentials], ids=["http", "grpc"])
@pytest.mark.parametrize(
    ("endpoint", "tls", "refusal"),
    [
        ("http://c:4318", {"trust": "native"}, "otel_tracing: a tls section needs an https:// endpoint"),
        ("https://c:4318", "yes", "otel_tracing: tls is not a mapping"),
        ("https://c:4318", {"skip_verify": True}, "otel_tracing: tls: unknown field `skip_verify`"),
        ("https://c:4318", {"profile": "standard"}, "otel_tracing: tls.profile: TLS profile `standard` is retired"),
        ("https://c:4318", {"pin_sha256": ["a"]}, "otel_tracing: tls.pin_sha256 is not taken: the exporter checks"),
        ("https://c:4318", {"trust": "bundle"}, "otel_tracing: tls.trust bundle needs a CA file in ca_paths"),
    ],
)
def test_a_section_an_exporter_cant_honour_is_refused(build, endpoint, tls, refusal):
    with pytest.raises(ValueError) as raised:
        build(endpoint, tls, "TRACES", "otel_tracing")
    assert str(raised.value).startswith(refusal)


@pytest.mark.parametrize("tls", [{"profile": "cnsa2-strict"}, {"exception": "public-rest"}])
def test_grpc_refuses_what_only_http_can_apply(tls):
    with pytest.raises(ValueError, match=r"^metrics\.otel: tls\.profile and tls\.exception need protocol: http"):
        grpc_credentials("https://c:4317", tls, "METRICS", "metrics.otel")


def test_a_plaintext_endpoint_ignores_the_certificate_variables(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_CERTIFICATE", "/missing.pem")

    assert http_session("http://localhost:4318", None, "TRACES", "otel_tracing") is None
    assert grpc_credentials("http://localhost:4317", None, "TRACES", "otel_tracing") is None


@pytest.mark.parametrize("build", [http_session, grpc_credentials], ids=["http", "grpc"])
@pytest.mark.parametrize("source", ["bundle", "native", "variable"])
def test_a_ca_file_that_cant_be_read_fails_the_build_naming_it(monkeypatch, tmp_path, build, source):
    missing = str(tmp_path / "none.pem")
    tls = {"trust": source, "ca_paths": missing}
    if source == "variable":
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_CERTIFICATE", missing)
        tls = None

    with pytest.raises(OSError, match="none.pem"):
        build("https://c:4318", tls, "TRACES", "otel_tracing")


@pytest.mark.parametrize("content", [None, "not PEM"], ids=["missing", "malformed"])
def test_a_client_certificate_that_cant_be_loaded_fails_the_build_naming_it(tmp_path, content):
    pair = tmp_path / "client.pem"
    if content:
        pair.write_text(content, encoding="ascii")
    tls = {"client_cert_path": str(pair), "client_key_path": str(pair)}

    with pytest.raises(OSError, match="client.pem"):
        http_session("https://c:4318", tls, "TRACES", "otel_tracing")


def test_an_encrypted_client_key_fails_the_build_without_a_prompt(tmp_path, pki):
    cert, key = pki.issue("client")
    locked = tmp_path / "locked.pem"
    locked.write_bytes(encrypted_key(Path(key).read_bytes()))
    tls = {"client_cert_path": cert, "client_key_path": str(locked)}

    with pytest.raises(OSError, match=r"locked\.pem can't be loaded: the private key is encrypted"):
        http_session("https://c:4318", tls, "TRACES", "otel_tracing")


def test_a_credential_providers_session_is_kept(monkeypatch, collector, pki):
    import requests

    class Provided(requests.Session):
        pass

    class EntryPoint:
        def load(self):
            return Provided

    monkeypatch.setenv("OTEL_PYTHON_EXPORTER_OTLP_HTTP_TRACES_CREDENTIAL_PROVIDER", "ours")
    monkeypatch.setattr(
        otel_tls.importlib.metadata, "entry_points", lambda **query: [EntryPoint()] if query["name"] == "ours" else []
    )

    session = http_session(collector.endpoint, {"ca_paths": pki.ca}, "TRACES", "otel_tracing")
    assert isinstance(session, Provided)
    assert session.post(f"{collector.endpoint}/v1/traces", data=b"x").ok

    monkeypatch.setenv("OTEL_PYTHON_EXPORTER_OTLP_HTTP_TRACES_CREDENTIAL_PROVIDER", "absent")
    with pytest.raises(ValueError, match="`absent` is not installed"):
        http_session(collector.endpoint, None, "TRACES", "otel_tracing")


def test_the_cascade_section_reaches_the_span_exporter(collector, pki):
    section = {"endpoint": collector.endpoint, "protocol": "http", "tls": {"ca_paths": pki.ca}}
    config = resolve(config_from_cascade({"otel_tracing": section}))

    assert _export("TRACES", GatedSpanExporter(_build_span_exporter(config), 60, collector.endpoint))
    assert [path for path, *_ in collector.requests] == ["/v1/traces"]


def test_the_cascade_section_reaches_the_metric_exporter(collector, pki):
    section = {"endpoint": collector.endpoint, "protocol": "http", "tls": {"ca_paths": pki.ca}}
    metrics = create_metrics("otlp-tls", backend="opentelemetry", backend_config={"otel": section})
    metrics.counter("sent", "Sent").inc()

    # Bounded by the export timeout, where a stop waits 2 seconds.
    metrics.update()
    metrics.stop_auto_update()

    assert {path for path, *_ in collector.requests} == {"/v1/metrics"}


def test_a_blank_signal_certificate_falls_to_the_generic_one(monkeypatch, collector, pki):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_CERTIFICATE", "")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_CERTIFICATE", pki.ca)

    assert _export("TRACES", _exporter("TRACES", collector.endpoint))
