#  Project:   scalo
#  File:      tests/unit/test_server_tls.py
#  Purpose:   A server context serves a renewed certificate, key and client CA without a restart
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Each test shakes hands with a real listener and reads the serial number the client was served."""

import asyncio
import contextlib
import http.client
import os
import socket
import ssl
import sys
import threading
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

import pytest
from common.pki import Pki, encrypted_key
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from scalo.crypto import TlsException, server_ssl_context, ssl_context
from scalo.crypto.server_tls import ReloadingServerContext
from scalo.metrics import create_metrics

# Short enough that every connection looks at the files.
EACH_TIME = 1e-9


class Mount:
    """A Secret volume as Kubernetes mounts one: links through ``..data``, which each update swaps."""

    def __init__(self, directory: Path) -> None:
        self._dir = directory
        self._version = 0
        self.cert, self.key, self.ca = (str(directory / name) for name in ("tls.crt", "tls.key", "ca.crt"))
        for name in ("tls.crt", "tls.key", "ca.crt"):
            (directory / name).symlink_to(f"..data/{name}")

    def write(self, cert: bytes, key: bytes, ca: bytes) -> None:
        """Swap in a new version of the three files."""
        self._version += 1
        version = self._dir / f"..v{self._version}"
        version.mkdir()
        for name, content in (("tls.crt", cert), ("tls.key", key), ("ca.crt", ca)):
            (version / name).write_bytes(content)
        link = self._dir / "..data_tmp"
        link.symlink_to(version.name)
        os.replace(link, self._dir / "..data")


class Leaf:
    """A certificate the CA issued, and the serial number a client reads from it."""

    def __init__(self, pki: Pki, name: str) -> None:
        self.paths = pki.issue(name)
        self.cert, self.key = (Path(path).read_bytes() for path in self.paths)
        self.serial = x509.load_pem_x509_certificate(self.cert).serial_number


@dataclass(frozen=True, slots=True)
class Handshake:
    """What the client saw: the serial number served, and the session it can resume."""

    serial: int
    session: ssl.SSLSession | None
    resumed: bool | None


@pytest.fixture(scope="module")
def pki(tmp_path_factory) -> Pki:
    return Pki(tmp_path_factory.mktemp("pki"), "server CA")


@pytest.fixture(scope="module")
def ca(pki) -> bytes:
    return Path(pki.ca).read_bytes()


@pytest.fixture(scope="module")
def old(pki) -> Leaf:
    return Leaf(pki, "old")


@pytest.fixture(scope="module")
def new(pki) -> Leaf:
    return Leaf(pki, "new")


@pytest.fixture
def mount(tmp_path, old, ca) -> Mount:
    mounted = Mount(tmp_path)
    mounted.write(old.cert, old.key, ca)
    return mounted


def _scalo_client(ca_file: str) -> ssl.SSLContext:
    context = ssl_context(cafile=ca_file)
    # The profile's floor again, where CodeQL can see it.
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    return context


@pytest.fixture
def client(pki) -> ssl.SSLContext:
    return _scalo_client(pki.ca)


def _serial(tls: ssl.SSLSocket) -> int:
    der = tls.getpeercert(binary_form=True)
    assert der is not None
    return x509.load_der_x509_certificate(der).serial_number


def _shake(client: ssl.SSLContext, server: ssl.SSLContext, session: ssl.SSLSession | None = None) -> Handshake:
    """Shake hands over a socket pair, and read the byte a server sends once it takes the client.

    Raises:
        OSError: Either end rejected the other.
    """
    near, far = socket.socketpair()
    near.settimeout(10)
    far.settimeout(10)

    def serve() -> None:
        try:
            with server.wrap_socket(far, server_side=True) as tls:
                tls.sendall(b"k")
        except OSError:
            far.close()

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        with client.wrap_socket(near, server_hostname="localhost", session=session) as tls:
            if tls.recv(1) != b"k":
                raise ConnectionError("the server closed the connection without a byte")
            return Handshake(_serial(tls), tls.session, tls.session_reused)
    finally:
        near.close()
        thread.join(10)


def _agreed(client: ssl.SSLContext, server: ssl.SSLContext) -> tuple[str | None, int]:
    """Shake hands in memory, as asyncio does, and return the ALPN protocol and the serial number served."""
    to_client, to_server = ssl.MemoryBIO(), ssl.MemoryBIO()
    near = client.wrap_bio(to_client, to_server, server_hostname="localhost")
    far = server.wrap_bio(to_server, to_client, server_side=True)
    for end in (near, far, near, far):
        try:
            end.do_handshake()
        except ssl.SSLWantReadError:
            pass
    der = near.getpeercert(binary_form=True)
    assert der is not None
    return near.selected_alpn_protocol(), x509.load_der_x509_certificate(der).serial_number


def _reloads(metrics) -> dict[str, float]:
    lines = metrics.get_metrics_text().splitlines()
    counts = [line for line in lines if "tls_certificate_reloads_total{" in line]
    return {line.split('"')[1]: float(line.rsplit(" ", 1)[1]) for line in counts}


def test_a_renewed_pair_is_served_to_the_next_connection(mount, client, old, new, ca):
    metrics = create_metrics("servertls", backend="prometheus")
    server = server_ssl_context(
        cert_file=mount.cert, key_file=mount.key, reload_interval_secs=EACH_TIME, metrics=metrics
    )
    assert _shake(client, server).serial == old.serial
    assert _reloads(metrics) == {"success": 0, "failure": 0}

    mount.write(new.cert, new.key, ca)

    assert _shake(client, server).serial == new.serial
    assert _shake(client, server).serial == new.serial
    assert _reloads(metrics) == {"success": 1, "failure": 0}


@pytest.mark.parametrize(
    "broken",
    [
        lambda old, new: (new.cert, old.key),
        lambda _old, new: (new.cert[: len(new.cert) // 2], new.key),
        lambda _old, new: (new.cert, b""),
        lambda _old, new: (new.cert, encrypted_key(new.key)),
        None,
    ],
    ids=["mismatched", "half-written", "empty-key", "encrypted-key", "missing"],
)
def test_a_pair_that_does_not_load_keeps_the_old_one_and_is_tried_again(mount, client, old, new, ca, caplog, broken):
    metrics = create_metrics("servertls", backend="prometheus")
    server = server_ssl_context(
        cert_file=mount.cert, key_file=mount.key, reload_interval_secs=EACH_TIME, metrics=metrics
    )
    if broken is None:
        os.unlink(mount.cert)
    else:
        mount.write(*broken(old, new), ca)

    assert _shake(client, server).serial == old.serial
    assert _shake(client, server).serial == old.serial
    errors = [r.getMessage() for r in caplog.records if r.name == "scalo.crypto.server_tls" and r.levelname == "ERROR"]
    assert len(errors) == 1
    assert mount.cert in errors[0]
    assert _reloads(metrics) == {"success": 0, "failure": 2}

    if broken is None:
        os.symlink("..data/tls.crt", mount.cert)
    mount.write(new.cert, new.key, ca)
    assert _shake(client, server).serial == new.serial


def test_a_fault_that_comes_back_is_logged_again(mount, client, old, new, ca, caplog):
    server = server_ssl_context(cert_file=mount.cert, key_file=mount.key, reload_interval_secs=EACH_TIME)
    for _ in range(2):
        mount.write(new.cert, old.key, ca)
        _shake(client, server)
        mount.write(new.cert, new.key, ca)
        assert _shake(client, server).serial == new.serial
    assert len([record for record in caplog.records if "reload failed" in record.getMessage()]) == 2


def test_a_removed_client_ca_stops_a_client_that_resumes_its_session(mount, client, old, tmp_path_factory):
    other = Pki(tmp_path_factory.mktemp("other"), "next client CA")
    # Its own file, so nothing but the client CA changes.
    client_ca = tmp_path_factory.mktemp("clients") / "ca.crt"
    client_ca.write_bytes(Path(mount.ca).read_bytes())
    server = server_ssl_context(
        cert_file=mount.cert,
        key_file=mount.key,
        ca_files=client_ca,
        client_auth="required",
        reload_interval_secs=EACH_TIME,
    )
    client.load_cert_chain(*old.paths)
    session = _shake(client, server).session
    assert _shake(client, server, session).resumed

    os.replace(other.ca, client_ca)

    with pytest.raises(OSError):
        _shake(client, server, session)
    client.load_cert_chain(*other.issue("next"))
    assert _shake(client, server).serial == old.serial


@pytest.mark.parametrize("interval", [3600, 0])
def test_files_are_not_read_again_inside_the_interval_or_with_reload_off(mount, client, old, new, ca, interval):
    server = server_ssl_context(cert_file=mount.cert, key_file=mount.key, reload_interval_secs=interval)
    mount.write(new.cert, new.key, ca)
    assert _shake(client, server).serial == old.serial


def test_the_interval_holds_after_each_look(mount, client, old, new, ca):
    server = server_ssl_context(cert_file=mount.cert, key_file=mount.key, reload_interval_secs=3600)
    assert isinstance(server, ReloadingServerContext)
    server._due = 0.0
    mount.write(new.cert, new.key, ca)
    assert _shake(client, server).serial == new.serial
    mount.write(old.cert, old.key, ca)
    assert _shake(client, server).serial == new.serial


def test_a_slow_reload_does_not_hold_other_connections(mount, client, old, new, ca):
    server = server_ssl_context(cert_file=mount.cert, key_file=mount.key, reload_interval_secs=EACH_TIME)
    assert isinstance(server, ReloadingServerContext)
    load, loading, finish = server._load, threading.Event(), threading.Event()

    def slow_load(*args, **kwargs) -> None:
        loading.set()
        finish.wait(10)
        load(*args, **kwargs)

    server._load = slow_load
    mount.write(new.cert, new.key, ca)
    first = threading.Thread(target=_shake, args=(_scalo_client(mount.ca), server))
    first.start()
    try:
        assert loading.wait(10)
        assert _shake(client, server).serial == old.serial
        assert not finish.is_set()
    finally:
        finish.set()
        first.join(10)
    assert _shake(client, server).serial == new.serial


@pytest.mark.parametrize("interval", [-1, float("nan")])
def test_an_interval_below_zero_is_rejected(mount, interval):
    with pytest.raises(ValueError, match="reload_interval_secs"):
        server_ssl_context(cert_file=mount.cert, key_file=mount.key, reload_interval_secs=interval)


def test_alpn_protocols_survive_a_reload(mount, client, old, new, ca):
    server = server_ssl_context(cert_file=mount.cert, key_file=mount.key, reload_interval_secs=EACH_TIME)
    client.set_alpn_protocols(["h2", "http/1.1"])
    for protocol, leaf in (("http/1.1", new), ("h2", old)):
        server.set_alpn_protocols(iter([protocol]))
        assert _agreed(client, server)[0] == protocol
        mount.write(leaf.cert, leaf.key, ca)
        assert _agreed(client, server) == (protocol, leaf.serial)


def test_relative_paths_reload_after_a_change_of_directory(monkeypatch, tmp_path_factory, mount, client, old, new, ca):
    monkeypatch.chdir(Path(mount.cert).parent)
    server = server_ssl_context(cert_file="tls.crt", key_file="tls.key", reload_interval_secs=EACH_TIME)
    monkeypatch.chdir(tmp_path_factory.mktemp("elsewhere"))
    assert _shake(client, server).serial == old.serial
    mount.write(new.cert, new.key, ca)
    assert _shake(client, server).serial == new.serial


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_client_check_set_on_the_context_survives_a_reload(mount, client, old, new, ca, when):
    """A renewal must not open a listener whose app asked for a client certificate itself."""
    server = server_ssl_context(cert_file=mount.cert, key_file=mount.key, reload_interval_secs=EACH_TIME)
    if when == "before":
        server.load_verify_locations(cafile=mount.ca)
        server.verify_mode = ssl.CERT_REQUIRED
    mount.write(new.cert, new.key, ca)
    if when == "after":
        assert _shake(client, server).serial == new.serial
        server.load_verify_locations(cafile=mount.ca)
        server.verify_mode = ssl.CERT_REQUIRED

    with pytest.raises(OSError):
        _shake(client, server)
    client.load_cert_chain(*old.paths)
    assert _shake(client, server).serial == new.serial


def test_what_the_app_loads_or_sets_survives_a_reload(mount, client, pki, old, new, ca):
    """A pair of its own, a CRL and a server name callback."""
    server = server_ssl_context(cert_file=mount.cert, key_file=mount.key, reload_interval_secs=EACH_TIME)
    own, revoked = Leaf(pki, "own"), Leaf(pki, "revoked")
    names: list[str] = []
    # The last loaded is the one served.
    for pair in (own, Leaf(pki, "other"), own):
        server.load_cert_chain(*pair.paths)
    crl = Path(mount.cert).with_name("clients.pem")
    crl.write_bytes(ca + pki.crl(revoked.serial))
    server.load_verify_locations(cafile=crl)
    server.verify_flags |= ssl.VerifyFlags.VERIFY_CRL_CHECK_LEAF
    server.verify_mode = ssl.CERT_REQUIRED
    server.sni_callback = lambda _connection, name, _context: names.append(name)
    # post_handshake_auth is left out, because it moves the client check past the handshake.
    pinned = ssl.TLSVersion.TLSv1_3
    kept: dict[str, Any] = {"minimum_version": pinned, "maximum_version": pinned, "num_tickets": 1}
    for name, value in kept.items():
        setattr(server, name, value)
    mount.write(new.cert, new.key, ca)

    client.load_cert_chain(*old.paths)
    assert _shake(client, server).serial == own.serial
    assert names == ["localhost"]
    assert isinstance(server, ReloadingServerContext)
    assert server._current is not server
    assert {name: getattr(server._current, name) for name in kept} == kept
    refused = _scalo_client(mount.ca)
    refused.load_cert_chain(*revoked.paths)
    with pytest.raises(OSError):
        _shake(refused, server)

    # A new CRL is picked up although the server's own files stay as they are.
    crl.write_bytes(ca + pki.crl(revoked.serial, old.serial))
    with pytest.raises(OSError):
        _shake(client, server)


def test_the_os_store_an_app_trusts_is_trusted_after_a_reload(mount, client, old, new, ca, monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", mount.ca)
    server = server_ssl_context(cert_file=mount.cert, key_file=mount.key, reload_interval_secs=EACH_TIME)
    server.set_default_verify_paths()
    server.verify_mode = ssl.CERT_REQUIRED
    mount.write(new.cert, new.key, ca)

    client.load_cert_chain(*old.paths)
    assert _shake(client, server).serial == new.serial


def test_a_file_the_app_loaded_that_goes_missing_is_named_and_keeps_the_old_context(
    mount, client, pki, new, ca, caplog
):
    server = server_ssl_context(cert_file=mount.cert, key_file=mount.key, reload_interval_secs=EACH_TIME)
    own = Leaf(pki, "deleted")
    server.load_cert_chain(*own.paths)
    os.unlink(own.paths[0])
    mount.write(new.cert, new.key, ca)

    assert _shake(client, server).serial == own.serial
    (error,) = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert own.paths[0] in error


def _standard_client(ca_file: str) -> ssl.SSLContext:
    """Return the standard library's own client, so scalo isn't at both ends."""
    context = ssl.create_default_context(cafile=ca_file)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


@pytest.mark.parametrize("excepted", [False, True], ids=["profile", "tls12-exception"])
def test_a_reload_keeps_the_profile_and_its_exception(mount, old, new, ca, excepted):
    exception = TlsException(name="old-agent", reason="it has no TLS 1.3", versions="tls12") if excepted else None
    server = server_ssl_context(
        cert_file=mount.cert, key_file=mount.key, exception=exception, reload_interval_secs=EACH_TIME
    )
    tls12, tls13, x25519 = (_standard_client(mount.ca) for _ in range(3))
    tls12.maximum_version = ssl.TLSVersion.TLSv1_2
    x25519.set_groups("X25519")

    for leaf in (old, new):
        mount.write(leaf.cert, leaf.key, ca)
        assert _shake(tls13, server).serial == leaf.serial
        with pytest.raises(OSError):
            _shake(x25519, server)
        if excepted:
            assert _shake(tls12, server).serial == leaf.serial
        else:
            with pytest.raises(OSError):
                _shake(tls12, server)


def test_a_listening_socket_wrapped_after_a_reload_reloads_again(mount, client, pki, new, ca):
    """``http.server`` wraps its listening socket, which then wraps each connection it accepts."""
    server = server_ssl_context(cert_file=mount.cert, key_file=mount.key, reload_interval_secs=EACH_TIME)
    mount.write(new.cert, new.key, ca)
    assert _shake(client, server).serial == new.serial
    # The profile's floor again, where CodeQL can see it.
    server.minimum_version = ssl.TLSVersion.TLSv1_3
    with server.wrap_socket(socket.create_server(("127.0.0.1", 0)), server_side=True) as listener:
        listener.settimeout(10)
        latest = Leaf(pki, "latest")
        mount.write(latest.cert, latest.key, ca)
        accepted: list[ssl.SSLSocket] = []
        thread = threading.Thread(target=lambda: accepted.append(listener.accept()[0]))
        thread.start()
        with (
            socket.create_connection(listener.getsockname(), 10) as sock,
            client.wrap_socket(sock, server_hostname="localhost") as tls,
        ):
            assert _serial(tls) == latest.serial
        thread.join(10)
        for connection in accepted:
            connection.close()


@contextlib.contextmanager
def _uvicorn(loop: str, context: Callable[[], ssl.SSLContext]) -> Generator[tuple[str, int]]:
    """Serve on ``loop`` and yield the address. On exit the server stops, with no thread of its left."""
    import uvicorn

    async def app(scope, receive, send):
        body = type(asyncio.get_running_loop()).__module__.partition(".")[0].encode()
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"%d" % len(body))]})
        await send({"type": "http.response.body", "body": body})

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=0,
        loop=loop,
        # No log config or level, so uvicorn leaves the process's logging as the other tests expect it.
        log_config=None,
        lifespan="off",
        ssl_context_factory=lambda _config, _default: context(),
    )
    server = uvicorn.Server(config)
    before = threading.enumerate()
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "uvicorn did not start"
        time.sleep(0.01)
    try:
        yield server.servers[0].sockets[0].getsockname()[:2]
    finally:
        server.should_exit = True
        thread.join(10)
    assert not thread.is_alive()
    assert [left for left in threading.enumerate() if left not in before] == []


class Visitor:
    """An HTTP/1.1 client on one connection, which can resume an earlier one's session."""

    def __init__(self, client: ssl.SSLContext, address: tuple[str, int], session: ssl.SSLSession | None = None) -> None:
        self.tls = client.wrap_socket(
            socket.create_connection(address, 10), server_hostname="localhost", session=session
        )

    def get(self) -> tuple[int, bytes]:
        """Return the serial number of the certificate in use and the response body."""
        self.tls.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
        response = http.client.HTTPResponse(self.tls)
        response.begin()
        return _serial(self.tls), response.read()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.tls.close()


@pytest.mark.parametrize(
    "loop",
    ["asyncio", pytest.param("uvloop", marks=pytest.mark.skipif(sys.platform == "win32", reason="no uvloop"))],
)
def test_uvicorn_reloads_on_either_event_loop(mount, client, old, new, ca, tmp_path_factory, loop):
    """A mismatched pair, a renewed one and a changed client CA, with one connection open throughout."""
    other = Pki(tmp_path_factory.mktemp("other"), "next client CA")
    client.load_cert_chain(*old.paths)
    name = loop.encode()

    def context() -> ssl.SSLContext:
        return server_ssl_context(
            cert_file=mount.cert,
            key_file=mount.key,
            ca_files=mount.ca,
            client_auth="required",
            reload_interval_secs=EACH_TIME,
        )

    with _uvicorn(loop, context) as address, Visitor(client, address) as first:
        assert first.get() == (old.serial, name)

        mount.write(new.cert, old.key, ca)
        with Visitor(client, address) as visitor:
            assert visitor.get() == (old.serial, name)

        mount.write(new.cert, new.key, ca)
        with Visitor(client, address) as visitor:
            assert visitor.get() == (new.serial, name)
            session = visitor.tls.session
        with Visitor(client, address, session) as visitor:
            assert visitor.get() == (new.serial, name)
            assert visitor.tls.session_reused

        mount.write(new.cert, new.key, Path(other.ca).read_bytes())
        with pytest.raises((OSError, http.client.HTTPException)), Visitor(client, address, session) as visitor:
            visitor.get()
        client.load_cert_chain(*other.issue("next"))
        with Visitor(client, address) as visitor:
            assert visitor.get() == (new.serial, name)

        assert first.get() == (old.serial, name)
