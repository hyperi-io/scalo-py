#  Project:   scalo
#  File:      tests/unit/test_tls_expiry.py
#  Purpose:   A server context reports when its certificates expire
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The gauge and the warnings of contexts built from real certificates."""

import logging
import math
import os
import ssl
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from common.pki import Pki
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import mldsa
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import Encoding

from scalo.crypto import server_ssl_context, ssl_context
from scalo.crypto.expiry import ExpiryWatch
from scalo.crypto.server_tls import ReloadingServerContext
from scalo.logger.scrub import build_scrubber
from scalo.metrics import create_metrics

# Short enough that every connection looks at the files.
EACH_TIME = 1e-9
DAY = 86400


@pytest.fixture(scope="module")
def pki(tmp_path_factory) -> Pki:
    return Pki(tmp_path_factory.mktemp("pki"), "far CA", days=3650)


@pytest.fixture(scope="module")
def near_ca(tmp_path_factory) -> Pki:
    return Pki(tmp_path_factory.mktemp("near"), "near CA", days=10)


@pytest.fixture(autouse=True)
def _logged(caplog) -> None:
    """Keep the records whatever level another test left on the root logger."""
    caplog.set_level(logging.INFO, "scalo.crypto.expiry")


@pytest.fixture
def metrics():
    return create_metrics("tlsexpiry", backend="prometheus", metric_prefix="")


def _ends(*paths: str) -> float:
    """Return the first expiry among the certificates in ``paths``, in Unix seconds."""
    certs = [cert for path in paths for cert in x509.load_pem_x509_certificates(Path(path).read_bytes())]
    return min(cert.not_valid_after_utc.timestamp() for cert in certs)


def _gauge(metrics) -> dict[tuple[str, str], float]:
    """Return the gauge's value for each listener and certificate."""
    series = {}
    for line in metrics.get_metrics_text().splitlines():
        if line.startswith("tls_certificate_expiry_timestamp_seconds{"):
            labels, value = line.rsplit(" ", 1)
            _, certificate, _, listener, _ = labels.split('"')
            series[listener, certificate] = float(value)
    return series


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "scalo.crypto.expiry" and r.levelname == "WARNING"]


def _connect(server: ssl.SSLContext) -> None:
    """Take a connection as asyncio does, which is when the context looks at its files."""
    server.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_side=True)


def _served(server: ssl.SSLContext, ca_file: str) -> float:
    """Shake hands in memory and return when the certificate the client was given expires."""
    to_client, to_server = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = ssl_context(cafile=ca_file).wrap_bio(to_client, to_server, server_hostname="localhost")
    listener = server.wrap_bio(to_server, to_client, server_side=True)
    for end in (client, listener, client, listener):
        try:
            end.do_handshake()
        except ssl.SSLWantReadError:
            pass
    der = client.getpeercert(binary_form=True)
    assert der is not None
    return x509.load_der_x509_certificate(der).not_valid_after_utc.timestamp()


def test_the_gauge_follows_a_renewal_and_the_client_cas(tmp_path, pki, near_ca, metrics, caplog):
    cert, key = tmp_path / "tls.crt", tmp_path / "tls.key"

    def write(pair: tuple[str, str], *chain: str) -> float:
        cert.write_bytes(b"".join(Path(path).read_bytes() for path in (pair[0], *chain)))
        key.write_bytes(Path(pair[1]).read_bytes())
        return _ends(cert)

    # The leaf outlives the CA sent with it, and the first to expire counts.
    old = write(pki.issue("old", days=365), near_ca.ca)
    assert old == _ends(near_ca.ca)
    server = server_ssl_context(
        cert_file=cert,
        key_file=key,
        ca_files=[pki.ca, near_ca.ca],
        client_auth="optional",
        connection="api",
        reload_interval_secs=EACH_TIME,
        metrics=metrics,
    )
    assert _gauge(metrics) == {("api", "server"): old, ("api", "client_ca"): _ends(near_ca.ca)}
    served, trusted = _warnings(caplog)
    assert "certificate of listener `api` expires in 9 days: CN=near CA, SHA-256 " in served
    assert "client CA of listener `api` expires in 9 days: CN=near CA, SHA-256 " in trusted
    # The log scrubber leaves the whole text.
    assert build_scrubber().scrub(served + trusted) == served + trusted

    new = write(pki.issue("new", days=365))
    server.verify_mode = ssl.CERT_NONE
    _connect(server)
    values = _gauge(metrics)
    assert values["api", "server"] == new
    # Nobody's certificate is checked any more.
    assert math.isnan(values["api", "client_ca"])
    assert len(_warnings(caplog)) == 2

    # A pair that doesn't load leaves the date of the one in service.
    write((pki.issue("mismatched", days=700)[0], str(key)))
    _connect(server)
    assert _gauge(metrics)["api", "server"] == new


def test_what_the_app_loads_itself_is_reported(pki, near_ca, metrics):
    cert, key = pki.issue("served", days=300)
    server = server_ssl_context(cert_file=cert, key_file=key, reload_interval_secs=EACH_TIME, metrics=metrics)
    assert _gauge(metrics) == {("", "server"): _ends(cert)}

    # A second key type is served beside the first, and a second pair of one type in its place.
    other = pki.issue("other-type", mldsa.MLDSA87PrivateKey.generate(), days=200)
    replaced, last = pki.issue("replaced", days=100), pki.issue("last", days=150)
    server.verify_mode = ssl.CERT_REQUIRED
    server.load_verify_locations(cafile=near_ca.ca)
    for pairs, first in (([other], other), ([replaced], replaced), ([last], last)):
        for pair in pairs:
            server.load_cert_chain(*pair)
        _connect(server)
        assert _gauge(metrics) == {("", "server"): _ends(first[0]), ("", "client_ca"): _ends(near_ca.ca)}
    # The server's own renewal keeps the app's certificates.
    for path, renewed in zip((cert, key), pki.issue("renewed", days=350), strict=True):
        os.replace(renewed, path)
    _connect(server)
    assert _gauge(metrics)["", "server"] == _ends(last[0])


def test_the_os_store_an_app_trusts_is_reported(pki, near_ca, metrics, monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", near_ca.ca)
    cert, key = pki.issue("os-store", days=300)
    server = server_ssl_context(cert_file=cert, key_file=key, metrics=metrics)
    server.set_default_verify_paths()
    server.verify_mode = ssl.CERT_REQUIRED
    _connect(server)
    assert _gauge(metrics)["", "client_ca"] == _ends(near_ca.ca)


@pytest.mark.parametrize("loads", ["certificate", "client CA", "OS store"])
def test_what_the_app_loads_during_a_reload_is_kept_and_reported(pki, near_ca, metrics, monkeypatch, loads):
    monkeypatch.setenv("SSL_CERT_FILE", near_ca.ca)
    cert, key = pki.issue("reloaded", days=300)
    server = server_ssl_context(cert_file=cert, key_file=key, reload_interval_secs=EACH_TIME, metrics=metrics)
    assert isinstance(server, ReloadingServerContext)
    server.verify_mode = ssl.CERT_OPTIONAL
    own = pki.issue("own", days=100)
    load = {
        "certificate": lambda: server.load_cert_chain(*own),
        "client CA": lambda: server.load_verify_locations(cafile=near_ca.ca),
        "OS store": server.set_default_verify_paths,
    }[loads]
    app = threading.Thread(target=load)
    copy_settings = server._copy_settings

    def load_before_the_swap(context: ssl.SSLContext) -> None:
        # The fresh context has the app's earlier loads by now, and isn't in service yet.
        if app.ident is None:
            app.start()
            app.join(0.3)
        copy_settings(context)

    monkeypatch.setattr(server, "_copy_settings", load_before_the_swap)
    renewed = pki.issue("next", days=350)
    served = _ends((own if loads == "certificate" else renewed)[0])
    for path, new in zip((cert, key), renewed, strict=True):
        os.replace(new, path)
    _connect(server)
    app.join(10)
    assert not app.is_alive()
    # A file loaded now is found by the next look, so there is none.
    server._due = math.inf
    assert _served(server, pki.ca) == served
    trusted = {} if loads == "certificate" else {("", "client_ca"): _ends(near_ca.ca)}
    assert _gauge(metrics) == {("", "server"): served, **trusted}


def test_each_certificate_has_a_warning_a_day_from_thirty_days_out(tmp_path, pki, caplog):
    leaves = [pki.issue(f"day-{days}", days=days)[0] for days in (110, 100)]
    chain = tmp_path / "chain.pem"
    chain.write_bytes(b"".join(Path(leaf).read_bytes() for leaf in leaves))
    watch, end = ExpiryWatch("api"), _ends(chain)
    watch.serve(chain)

    def warned(now: float) -> list[str]:
        caplog.clear()
        watch.report(checks_clients=False, now=now)
        return _warnings(caplog)

    for days_left, want in (
        (30, []),
        (29.9, ["expires in 29 days: CN=day-100"]),
        (29, []),
        (28.8, ["expires in 28 days: CN=day-100"]),
        (19.5, ["expires in 19 days: CN=day-100", "expires in 29 days: CN=day-110"]),
        (0.5, ["expires in 0 days: CN=day-100", "expires in 10 days: CN=day-110"]),
        (-0.6, ["has expired: CN=day-100", "expires in 9 days: CN=day-110"]),
        # The clock was set back.
        (20.1, ["expires in 20 days: CN=day-100"]),
    ):
        now = end - days_left * DAY
        warnings = warned(now)
        assert len(warnings) == len(want), days_left
        for text, warning in zip(want, warnings, strict=True):
            assert text in warning
            assert f"({len(want)} expired or within 30 days of it)" in warning
        if want:
            # Another load names none of them twice in a day.
            watch.serve(chain, pki.issue("extra", mldsa.MLDSA87PrivateKey.generate(), days=365)[0])
            assert warned(now + 60) == []

    # A new one is named at once, alone, and one that comes back isn't named again.
    now = end - 20.1 * DAY + 60
    watch.serve(chain, pki.issue("sooner", mldsa.MLDSA87PrivateKey.generate(), days=1)[0], fresh=True)
    (sooner,) = warned(now)
    assert "CN=sooner" in sooner
    assert "(2 expired or within 30 days of it)" in sooner
    watch.serve(pki.issue("alone", days=365)[0], fresh=True)
    assert warned(now) == []
    watch.serve(chain, fresh=True)
    assert warned(now) == []


def test_each_client_ca_has_its_warning_and_a_reload_repeats_none(tmp_path_factory, near_ca, caplog):
    other = Pki(tmp_path_factory.mktemp("other"), "other CA", days=20)
    cas = [x509.load_pem_x509_certificate(Path(pki.ca).read_bytes()) for pki in (near_ca, other)]
    ders = [ca.public_bytes(Encoding.DER) for ca in cas]
    watch = ExpiryWatch("api")
    for _reload in range(2):
        watch.trust(ders)
        watch.report(checks_clients=True)
    warnings = _warnings(caplog)
    assert len(warnings) == 2
    for name, ca, warning in zip(("near CA", "other CA"), cas, warnings, strict=True):
        assert f"CN={name}, SHA-256 {ca.fingerprint(SHA256()).hex()[:8]} (2 " in warning


def test_an_intermediate_two_chains_share_is_named_and_counted_once(tmp_path, pki, near_ca, caplog):
    chains = []
    for name, key in (("ec", None), ("mldsa", mldsa.MLDSA87PrivateKey.generate())):
        leaf = pki.issue(name, key, days=365)[0]
        chains.append(tmp_path / f"{name}.pem")
        chains[-1].write_bytes(Path(leaf).read_bytes() + Path(near_ca.ca).read_bytes())
    watch = ExpiryWatch("api")
    watch.serve(*chains)
    watch.report(checks_clients=False)
    (warning,) = _warnings(caplog)
    assert "CN=near CA" in warning
    assert "(1 expired or within 30 days of it)" in warning


@pytest.mark.parametrize("interval", [0, 7 * DAY])
def test_a_listener_that_seldom_or_never_reloads_warns_each_day(near_ca, caplog, monkeypatch, interval):
    """The dates are looked at once an hour, and a warning is due once a day."""
    uptime, day = 1000.0, 0.0
    monkeypatch.setattr("scalo.crypto.server_tls.time", SimpleNamespace(monotonic=lambda: uptime))
    monkeypatch.setattr("scalo.crypto.expiry.time", SimpleNamespace(time=lambda: time.time() + day * DAY))
    cert, key = near_ca.issue("static", days=5)
    served = _ends(cert)
    server = server_ssl_context(cert_file=cert, key_file=key, reload_interval_secs=interval)
    for path, renewed in zip((cert, key), near_ca.issue("unread", days=8), strict=True):
        os.replace(renewed, path)
    seen = []
    for day, minutes in ((0, 1), (1, 58), (1, 2), (2, 58), (2, 2)):
        uptime += minutes * 60
        assert _served(server, near_ca.ca) == served
        seen.append(len(_warnings(caplog)))
    assert seen == [1, 1, 2, 2, 3]
    assert all("CN=static" in warning for warning in _warnings(caplog))


def test_a_client_ca_a_reload_removed_stays_out(tmp_path, tmp_path_factory, pki, near_ca, metrics):
    trusted = tmp_path / "ca.crt"
    trusted.write_bytes(Path(near_ca.ca).read_bytes())
    cert, key = pki.issue("removed", days=300)
    server = server_ssl_context(
        cert_file=cert,
        key_file=key,
        ca_files=trusted,
        client_auth="required",
        reload_interval_secs=EACH_TIME,
        metrics=metrics,
    )
    assert _gauge(metrics)["", "client_ca"] == _ends(near_ca.ca)
    renewed = tmp_path / "renewed.crt"
    renewed.write_bytes(Path(pki.ca).read_bytes())
    os.replace(renewed, trusted)
    _connect(server)
    assert _gauge(metrics)["", "client_ca"] == _ends(pki.ca)

    own = Pki(tmp_path_factory.mktemp("own"), "own CA", days=500)
    server.load_verify_locations(cafile=own.ca)
    _connect(server)
    assert _gauge(metrics)["", "client_ca"] == _ends(own.ca)


@pytest.mark.parametrize("content", [None, b"", b"-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"])
def test_a_certificate_that_cannot_be_read_leaves_no_date(tmp_path, pki, metrics, caplog, content):
    watch = ExpiryWatch("api", metrics)
    watch.serve(pki.issue("readable", days=300)[0])
    watch.report(checks_clients=False)
    bad = tmp_path / "bad.pem"
    if content is not None:
        bad.write_bytes(content)
    watch.serve(bad, fresh=True)
    watch.trust([b"not a certificate"])
    watch.report(checks_clients=True)
    values = _gauge(metrics)
    assert list(values) == [("api", "server")]
    assert math.isnan(values["api", "server"])
    unread_file, unread_ca = _warnings(caplog)
    assert str(bad) in unread_file
    assert "client CA of listener `api`" in unread_ca


@pytest.mark.parametrize("lacks", ["load_pem_x509_certificates", "public_key_algorithm_oid"])
def test_an_older_cryptography_package_does_not_stop_a_listener(near_ca, metrics, caplog, monkeypatch, lacks):
    cert, key = near_ca.issue("older", days=5)
    if lacks == "load_pem_x509_certificates":
        monkeypatch.delattr(x509, lacks)
    else:
        (leaf,) = x509.load_pem_x509_certificates(Path(cert).read_bytes())
        older = SimpleNamespace(
            not_valid_after_utc=leaf.not_valid_after_utc, subject=leaf.subject, fingerprint=leaf.fingerprint
        )
        monkeypatch.setattr(x509, "load_pem_x509_certificates", lambda _pem: [older])
    server_ssl_context(cert_file=cert, key_file=key, metrics=metrics)
    (warning,) = _warnings(caplog)
    assert cert in warning
    assert _gauge(metrics) == {}


@pytest.mark.parametrize("counted", [True, False])
def test_a_listener_serves_without_the_cryptography_package(near_ca, metrics, caplog, monkeypatch, counted):
    cert, key = near_ca.issue("bare", days=5)
    monkeypatch.setitem(sys.modules, "cryptography", None)
    server = server_ssl_context(
        cert_file=cert,
        key_file=key,
        ca_files=near_ca.ca,
        client_auth="optional",
        reload_interval_secs=EACH_TIME,
        metrics=metrics if counted else None,
    )
    assert _served(server, near_ca.ca) == _ends(cert)
    (record,) = [r for r in caplog.records if r.name == "scalo.crypto.expiry"]
    assert record.levelname == ("WARNING" if counted else "INFO")
    assert "scalo[metrics]" in record.getMessage()
    assert _gauge(metrics) == {}
