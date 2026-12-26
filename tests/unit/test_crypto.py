#  Project:   scalo
#  File:      tests/unit/test_crypto.py
#  Purpose:   TLS profiles and exceptions: names, scalo-rs parity, and real handshakes through httpx2
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The TLS profiles and exceptions, checked against scalo-rs's crypto_profiles_parity.json and exercised
with REAL TLS handshakes (no mocks): P-384 self-signed HTTPS servers, one with TLS 1.3 and 1.2 and one
with TLS 1.2 alone, and httpx2 consuming the scalo-minted ssl.SSLContext (object form) and the CA-path
primitive."""

import datetime
import http.server
import inspect
import json
import socket
import ssl
import threading

import httpx2
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, mldsa, rsa
from cryptography.x509.oid import NameOID

import scalo.crypto
from scalo.config import get_config, settings
from scalo.crypto import (
    CryptoProfile,
    OpenSslLists,
    ProfileUnavailableError,
    TlsException,
    TlsExceptionError,
    openssl_supports_pqc,
    ssl_context,
    tls_parts,
)
from scalo.crypto import exception as tls_exception
from scalo.crypto.iana import data_text

CNSA2, CNSA2_STRICT, PUBLIC_WEB = CryptoProfile.CNSA2, CryptoProfile.CNSA2_STRICT, CryptoProfile.PUBLIC_WEB
PARITY = json.loads(data_text("crypto_profiles_parity.json"))
RULES = PARITY["rules"]


@pytest.fixture(autouse=True)
def clean_tls(monkeypatch):
    """A throwaway settings store with no tls section, and every exception log line re-armed.

    Dynaconf replays a ``set`` on the next ``reload``, an ``unset`` notwithstanding, so a ``tls.profiles``
    set on the shared store would come back for a later test.
    """
    monkeypatch.setattr(tls_exception, "_logged", set())
    throwaway = get_config(load_dotenv=False)
    throwaway.configure()
    monkeypatch.setattr(settings, "_wrapped", throwaway._wrapped)
    return settings


def _rsa() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


# Each certificate key the handshake tests serve, and the hash it signs with (None for ML-DSA).
CERT_KEYS = {
    "p384": (lambda: ec.generate_private_key(ec.SECP384R1()), hashes.SHA384()),
    "p256": (lambda: ec.generate_private_key(ec.SECP256R1()), hashes.SHA256()),
    "rsa2048": (_rsa, hashes.SHA256()),
    "mldsa87": (mldsa.MLDSA87PrivateKey.generate, None),
    "ed25519": (ed25519.Ed25519PrivateKey.generate, None),
}


def _cert(tmp_path_factory, kind: str = "p384"):
    """Write a self-signed certificate for localhost on a ``CERT_KEYS`` key, returning (cert path, key path)."""
    generate, digest = CERT_KEYS[kind]
    key = generate()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, digest)
    )
    d = tmp_path_factory.mktemp("certs")
    cf, kf = d / "srv.crt", d / "srv.key"
    cf.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    kf.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cf, kf


def _serve(cf, kf, maximum: ssl.TLSVersion):
    """Start an HTTPS server with a TLS 1.2 floor and ``maximum``, returning (server, base url)."""

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.minimum_version = ssl.TLSVersion.TLSv1_2
    sctx.maximum_version = maximum
    sctx.load_cert_chain(str(cf), str(kf))
    srv.socket = sctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"https://localhost:{srv.server_address[1]}/"


@pytest.fixture(scope="module")
def https_server(tmp_path_factory):
    """Yield (base_url, ca_file_path) of a server offering TLS 1.3 and 1.2."""
    cf, kf = _cert(tmp_path_factory)
    srv, url = _serve(cf, kf, ssl.TLSVersion.TLSv1_3)
    yield url, str(cf)
    srv.shutdown()


@pytest.fixture(scope="module")
def tls12_server(tmp_path_factory):
    """Yield (base_url, ca_file_path) of a server with no TLS 1.3."""
    cf, kf = _cert(tmp_path_factory)
    srv, url = _serve(cf, kf, ssl.TLSVersion.TLSv1_2)
    yield url, str(cf)
    srv.shutdown()


def _port(url: str) -> int:
    return int(url.rsplit(":", 1)[1].rstrip("/"))


def _handshake(url: str, ctx: ssl.SSLContext) -> tuple[str | None, str]:
    """Return the negotiated version and cipher of one handshake with ``url``."""
    with (
        socket.create_connection(("localhost", _port(url))) as s,
        ctx.wrap_socket(s, server_hostname="localhost") as ss,
    ):
        cipher = ss.cipher()
        assert cipher is not None
        return ss.version(), cipher[0]


@pytest.fixture(scope="module")
def certs(tmp_path_factory):
    """Map each ``CERT_KEYS`` kind to its (cert path, key path)."""
    return {kind: tuple(str(path) for path in _cert(tmp_path_factory, kind)) for kind in CERT_KEYS}


def _server_context(cert: tuple[str, str], groups: str | None = None, suites: str | None = None) -> ssl.SSLContext:
    """A plain stdlib TLS 1.3 server context on ``cert``, with OpenSSL's groups and suites unless named."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(*cert)
    if groups is not None:
        ctx.set_groups(groups)
    if suites is not None:
        ctx.set_ciphersuites(suites)
    return ctx


def _pair(client: ssl.SSLContext, server: ssl.SSLContext) -> tuple[str | None, str, str | None]:
    """Run one in-process handshake over a socket pair, returning the client's version, suite and group.

    The client reads one byte the server sends, because a TLS 1.3 server refuses a client certificate
    after the client's handshake has returned.

    Raises:
        ssl.SSLError: The handshake failed, or the server refused the client after it.
    """
    client_sock, server_sock = socket.socketpair()
    client_sock.settimeout(10)
    server_sock.settimeout(10)

    def accept() -> None:
        # The server's own failure shows as the client's alert, so it is not re-raised here.
        try:
            with server.wrap_socket(server_sock, server_side=True) as tls:
                tls.sendall(b"k")
        except ssl.SSLError, OSError:
            server_sock.close()

    thread = threading.Thread(target=accept)
    thread.start()
    try:
        with client.wrap_socket(client_sock, server_hostname="localhost") as tls:
            if tls.recv(1) != b"k":
                raise ssl.SSLError("the server closed the connection without a byte")
            cipher = tls.cipher()
            assert cipher is not None
            return tls.version(), cipher[0], tls.group()
    finally:
        client_sock.close()
        thread.join(10)


# --- scalo-rs parity: crypto_profiles_parity.json -------------------------------


def test_parity_fixture_lists_every_profile():
    assert [case["name"] for case in PARITY["cases"]] == [profile.value for profile in CryptoProfile]
    assert RULES["profiles"] == [profile.value for profile in CryptoProfile]
    assert CryptoProfile.DEFAULT is CryptoProfile(RULES["default"])


@pytest.mark.parametrize("case", PARITY["cases"], ids=[c["name"] for c in PARITY["cases"]])
def test_profile_matches_scalo_rs(case):
    """Each profile's default, exception stance, lists and OpenSSL lists are scalo-rs's byte for byte."""
    profile = CryptoProfile(case["name"])
    default = inspect.signature(ssl_context).parameters["profile"].default
    assert (profile is default) is case["is_default"]
    assert profile.takes_exceptions() is case["takes_exceptions"]
    lists = profile.lists()
    for axis in tls_exception.ExceptionAxis:
        assert list(getattr(lists, axis.value)) == case["lists"][axis.value], axis
    assert profile.openssl_lists() == OpenSslLists(**case["openssl_lists"])


@pytest.mark.parametrize("case", PARITY["cases"], ids=[c["name"] for c in PARITY["cases"]])
def test_each_profile_name_resolves_against_the_build(case):
    """Every name a profile lists is one this build's ssl module and OpenSSL have."""
    for axis in tls_exception.ExceptionAxis:
        for name in case["lists"][axis.value]:
            item = tls_exception.find(axis, name)
            assert item is not None, f"{axis} {name}"
            assert item.label == name


@pytest.mark.parametrize("case", PARITY["cases"], ids=[c["name"] for c in PARITY["cases"]])
def test_a_context_runs_the_profiles_lists(case):
    profile = CryptoProfile(case["name"])
    openssl = case["openssl_lists"]
    ctx = ssl_context(profile)
    assert ctx.minimum_version.name == openssl["min_protocol"].replace(".", "_")
    assert ctx.maximum_version is ssl.TLSVersion.TLSv1_3
    tls13 = [c["name"] for c in ctx.get_ciphers() if c["protocol"] == "TLSv1.3"]
    assert tls13 == openssl["tls13_ciphersuites"].split(":")
    tls12 = [c["name"] for c in ctx.get_ciphers() if c["protocol"] == "TLSv1.2"]
    assert tls12 == (openssl["tls12_ciphers"] or scalo.crypto._TLS12_BOUND).split(":")
    assert tls_parts(profile).min_version == openssl["min_protocol"].removeprefix("TLSv")


@pytest.mark.parametrize("name", RULES["retired"])
def test_a_retired_name_fails_naming_cnsa2(name):
    error = RULES["retired_error"].replace("<name>", name)
    for read in (CryptoProfile, CryptoProfile.parse):
        with pytest.raises(ValueError) as raised:
            read(name)
        assert str(raised.value) == error


@pytest.mark.parametrize(
    ("name", "error"),
    [
        ("fips", RULES["fips_error"]),
        ("Cnsa2", RULES["unknown_name_error"].replace("<name>", "Cnsa2")),
        ("", RULES["unknown_name_error"].replace("<name>", "")),
        ("cnsa2strict", RULES["unknown_name_error"].replace("<name>", "cnsa2strict")),
    ],
)
def test_a_name_no_profile_has_raises(name, error):
    with pytest.raises(ValueError) as raised:
        CryptoProfile.parse(name)
    assert str(raised.value) == error


# --- tls.profiles -------------------------------------------------------------

ALLOW_TLS12 = RULES["allow_tls12_key"].removeprefix("tls.profiles.<name>.")

# section, the error it raises or None
TLS_PROFILES_CASES = [
    ("empty", {}, None),
    ("cnsa2 off", {"cnsa2": {ALLOW_TLS12: False}}, None),
    ("cnsa2-strict off", {"cnsa2-strict": {ALLOW_TLS12: False}}, None),
    ("no options", {"cnsa2": None}, None),
    (
        "cnsa2 on",
        {"cnsa2": {ALLOW_TLS12: True}},
        "TLS profiles: cnsa2 is TLS 1.3 only, so it takes no allow_tls12: give a peer that has only TLS 1.2 "
        "`versions: tls12` in its connection's TLS exception",
    ),
    ("cnsa2-strict on", {"cnsa2-strict": {ALLOW_TLS12: True}}, "cnsa2-strict is TLS 1.3 only"),
    ("public-web off", {"public-web": {ALLOW_TLS12: False}}, None),
    (
        "public-web on",
        {"public-web": {ALLOW_TLS12: True}},
        "TLS profiles: public-web offers TLS 1.2 already, so it takes no allow_tls12",
    ),
    (
        "retired standard",
        {"standard": {ALLOW_TLS12: True}},
        "TLS profiles: tls.profiles.standard: " + RULES["retired_error"].replace("<name>", "standard"),
    ),
    ("retired strong", {"strong": {ALLOW_TLS12: False}}, "tls.profiles.strong: TLS profile `strong` is retired"),
    ("unknown profile", {"cnsa3": {ALLOW_TLS12: False}}, "tls.profiles.cnsa3: unknown TLS profile `cnsa3`"),
    ("unknown field", {"cnsa2": {ALLOW_TLS12: False, "min": "1.2"}}, "unknown field `min`"),
    ("not a bool", {"cnsa2": {ALLOW_TLS12: "yes"}}, "allow_tls12 must be true or false"),
    ("not a mapping", {"cnsa2": True}, "tls.profiles.cnsa2 is not a mapping"),
]


@pytest.mark.parametrize(("raw", "error"), [c[1:] for c in TLS_PROFILES_CASES], ids=[c[0] for c in TLS_PROFILES_CASES])
def test_tls_profiles_section(clean_tls, raw, error):
    """The section takes only a profile's name with TLS 1.2 off, and fails each context build otherwise."""
    assert RULES["allow_tls12_refused"] is True
    clean_tls.set("tls", {"profiles": raw})
    if error is None:
        ssl_context()
        return
    with pytest.raises(ValueError) as raised:
        ssl_context()
    assert error in str(raised.value)


# --- The posture each profile mints ---------------------------------------------


@pytest.mark.parametrize(
    ("profile", "curves"),
    [(CNSA2, ["MLKEM1024", "SecP384r1MLKEM1024", "P-384"]), (CNSA2_STRICT, ["MLKEM1024"])],
    ids=["cnsa2", "cnsa2-strict"],
)
def test_posture(profile, curves):
    ctx = ssl_context(profile)
    assert ctx.verify_mode is ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    tls12_suites = {c["name"] for c in ctx.get_ciphers() if c["protocol"] == "TLSv1.2"}
    assert tls12_suites == {"ECDHE-ECDSA-AES256-GCM-SHA384", "ECDHE-RSA-AES256-GCM-SHA384"}
    parts = tls_parts(profile, ca_paths=["/tmp/ca.pem"])
    assert parts.min_version == "1.3"
    assert parts.curves == curves
    assert parts.cipher_string == "ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384"
    assert parts.ca_paths == ["/tmp/ca.pem"]


def test_default_is_cnsa2_tls13():
    assert ssl_context().minimum_version is ssl.TLSVersion.TLSv1_3
    assert tls_parts().min_version == "1.3"
    assert tls_parts().curves[0] == "MLKEM1024"


@pytest.mark.parametrize(("argument", "reader"), [("verify", "tls_verify_default"), ("allow_weak", "tls_allow_weak")])
def test_verification_and_the_floor_have_no_off_switch(argument, reader):
    assert argument not in inspect.signature(ssl_context).parameters
    assert argument not in inspect.signature(tls_parts).parameters
    assert not hasattr(scalo.crypto, reader)


# --- Real handshakes ------------------------------------------------------------


def test_httpx_consumes_ssl_context_object(https_server):
    url, ca = https_server
    r = httpx2.get(url, verify=ssl_context(cafile=ca))  # object form, AS-IS
    assert r.status_code == 200
    assert r.text == "ok"


def test_httpx_consumes_ca_path_primitive(https_server):
    url, ca = https_server
    parts = tls_parts(ca_paths=[ca])
    # httpx2 deprecated verify=<path>, so the primitive path goes through the stdlib constructor.
    r = httpx2.get(url, verify=ssl.create_default_context(cafile=parts.ca_paths[0]))
    assert r.status_code == 200


def test_real_handshake_is_tls13_aes256(https_server):
    url, ca = https_server
    assert _handshake(url, ssl_context(cafile=ca)) == ("TLSv1.3", "TLS_AES_256_GCM_SHA384")


TLS12 = TlsException("old-api", "the server has only TLS 1.2", versions="tls12")


@pytest.mark.parametrize(
    ("exception", "expected"),
    [
        (None, ssl.SSLError),
        (TLS12, ("TLSv1.2", "ECDHE-ECDSA-AES256-GCM-SHA384")),
        (
            TlsException(
                "old-api", "TLS 1.2 on AES-128", versions="TLSv1_2", ciphers="TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256"
            ),
            ("TLSv1.2", "ECDHE-ECDSA-AES128-GCM-SHA256"),
        ),
    ],
    ids=["cnsa2 refuses", "tls12 preset", "tls12 with a named suite"],
)
def test_a_tls12_only_peer(tls12_server, exception, expected):
    """A peer with no TLS 1.3 connects only through a TLS 1.2 exception, on the exception's suites."""
    url, ca = tls12_server
    ctx = ssl_context(cafile=ca, exception=exception)
    if expected is ssl.SSLError:
        with pytest.raises(ssl.SSLError):
            _handshake(url, ctx)
    else:
        assert _handshake(url, ctx) == expected


def test_cnsa2_strict_takes_no_exception():
    with pytest.raises(TlsExceptionError) as raised:
        ssl_context(CNSA2_STRICT, exception=TLS12)
    assert str(raised.value) == (
        "TLS exception `old-api`: profile cnsa2-strict takes no exception: name cnsa2 for a connection that needs one"
    )


# client profile, server certificate, server groups (None for OpenSSL's), the group agreed or ssl.SSLError
GROUP_CASES = [
    ("cnsa2 leads with MLKEM1024", CNSA2, "p384", "X25519MLKEM768:MLKEM1024:secp384r1", "MLKEM1024"),
    ("cnsa2 takes the P-384 hybrid", CNSA2, "p384", "SecP384r1MLKEM1024:X25519", "SecP384r1MLKEM1024"),
    ("cnsa2 falls back to P-384", CNSA2, "p384", "secp384r1", "secp384r1"),
    ("cnsa2 refuses an X25519-only server", CNSA2, "p384", "X25519", ssl.SSLError),
    ("cnsa2 refuses a P-256 certificate", CNSA2, "p256", None, ssl.SSLError),
    ("cnsa2 refuses an RSA certificate", CNSA2, "rsa2048", None, ssl.SSLError),
    ("cnsa2 refuses an Ed25519 certificate", CNSA2, "ed25519", None, ssl.SSLError),
    ("cnsa2 takes an ML-DSA-87 certificate", CNSA2, "mldsa87", "MLKEM1024", "MLKEM1024"),
    ("cnsa2-strict on ML-KEM-1024 and ML-DSA-87", CNSA2_STRICT, "mldsa87", "MLKEM1024:secp384r1", "MLKEM1024"),
    ("cnsa2-strict refuses a P-384 certificate", CNSA2_STRICT, "p384", "MLKEM1024", ssl.SSLError),
    ("cnsa2-strict refuses a P-384 group", CNSA2_STRICT, "mldsa87", "secp384r1", ssl.SSLError),
]


@pytest.mark.parametrize(
    ("profile", "cert", "groups", "expected"), [c[1:] for c in GROUP_CASES], ids=[c[0] for c in GROUP_CASES]
)
def test_each_context_offers_its_profiles_groups_and_signatures(certs, profile, cert, groups, expected):
    """A context sets its groups and signatures on itself, so a server outside them is refused."""
    client = ssl_context(profile, cafile=certs[cert][0])
    server = _server_context(certs[cert], groups)
    if expected is ssl.SSLError:
        with pytest.raises(ssl.SSLError):
            _pair(client, server)
    else:
        assert _pair(client, server) == ("TLSv1.3", "TLS_AES_256_GCM_SHA384", expected)


# exception axes, server certificate, server groups, server suite, the (suite, group) agreed
EXCEPTION_CASES = [
    ("public_pki takes a P-256 chain", {"signatures": "public_pki"}, "p256", None, None, None),
    ("public_pki takes an RSA chain", {"signatures": "public_pki"}, "rsa2048", None, None, None),
    ("a named scheme takes a P-256 chain", {"signatures": "ecdsa_secp256r1_sha256"}, "p256", None, None, None),
    ("x25519 reaches an X25519-only server", {"groups": "x25519"}, "p384", "X25519", None, "x25519"),
    ("a group by code point", {"groups": "0x0017"}, "p384", "prime256v1", None, "secp256r1"),
    (
        "an AES-128 suite",
        {"ciphers": "TLS_AES_128_GCM_SHA256"},
        "p384",
        None,
        "TLS_AES_128_GCM_SHA256",
        None,
    ),
]


@pytest.mark.parametrize(
    ("axes", "cert", "groups", "suite", "group"), [c[1:] for c in EXCEPTION_CASES], ids=[c[0] for c in EXCEPTION_CASES]
)
def test_an_exception_reaches_the_peer_cnsa2_refuses(certs, axes, cert, groups, suite, group):
    """Each axis lets through the one peer it names, which cnsa2 alone refuses."""
    server = _server_context(certs[cert], groups, suite)
    with pytest.raises(ssl.SSLError):
        _pair(ssl_context(cafile=certs[cert][0]), server)
    exception = TlsException("edge", "a peer outside cnsa2", **axes)
    version, agreed_suite, agreed_group = _pair(ssl_context(cafile=certs[cert][0], exception=exception), server)
    assert version == "TLSv1.3"
    assert agreed_suite == (suite or "TLS_AES_256_GCM_SHA384")
    if group is not None:
        assert agreed_group == group


def test_an_exception_keeps_the_profile_first(certs):
    """An exception's group goes after cnsa2's own, so a server with both still agrees ML-KEM-1024."""
    server = _server_context(certs["p384"], "X25519:MLKEM1024")
    exception = TlsException("edge", "an X25519 peer", groups="x25519")
    assert _pair(ssl_context(cafile=certs["p384"][0], exception=exception), server)[2] == "MLKEM1024"


def test_an_exception_logs_once_with_its_reason(caplog):
    exception = TlsException("billing", "the billing API has a public CA chain", signatures="public_pki")
    with caplog.at_level("WARNING", logger="scalo.crypto"):
        for _ in range(2):
            ssl_context(exception=exception, connection="https://billing.example")
        ssl_context(exception=exception, connection="https://other.example")
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 2
    assert "connection=https://billing.example exception=billing" in lines[0]
    assert "reason=the billing API has a public CA chain profile=cnsa2" in lines[0]
    assert "signatures=ecdsa_secp384r1_sha384,mldsa87,ecdsa_secp256r1_sha256," in lines[0]


@pytest.mark.parametrize("profile", list(CryptoProfile))
@pytest.mark.parametrize("suite", ["TLS_AES_256_GCM_SHA384", "TLS_AES_128_GCM_SHA256", "TLS_CHACHA20_POLY1305_SHA256"])
def test_each_profile_agrees_only_its_own_suites(certs, profile, suite):
    """The server offers one suite and a group and signature every profile has, so the suite alone decides."""
    client = ssl_context(profile, cafile=certs["mldsa87"][0])
    server = _server_context(certs["mldsa87"], "X25519MLKEM768:MLKEM1024:secp384r1", suite)
    if suite in profile.lists().ciphers:
        assert _pair(client, server)[:2] == ("TLSv1.3", suite)
    else:
        with pytest.raises(ssl.SSLError):
            _pair(client, server)


# server certificate, its highest version, its groups, the (version, suite, group) public-web agrees
PUBLIC_WEB_CASES = [
    (
        "a TLS 1.2 RSA site",
        "rsa2048",
        ssl.TLSVersion.TLSv1_2,
        "X25519",
        ("TLSv1.2", "ECDHE-RSA-AES256-GCM-SHA384", "x25519"),
    ),
    (
        "a P-256 site on X25519",
        "p256",
        ssl.TLSVersion.TLSv1_3,
        "X25519",
        ("TLSv1.3", "TLS_AES_256_GCM_SHA384", "x25519"),
    ),
    (
        "a site on X25519MLKEM768",
        "p256",
        ssl.TLSVersion.TLSv1_3,
        "X25519MLKEM768:X25519",
        ("TLSv1.3", "TLS_AES_256_GCM_SHA384", "X25519MLKEM768"),
    ),
]


@pytest.mark.parametrize(
    ("cert", "maximum", "groups", "agreed"), [c[1:] for c in PUBLIC_WEB_CASES], ids=[c[0] for c in PUBLIC_WEB_CASES]
)
def test_public_web_reaches_a_public_site_cnsa2_refuses(certs, cert, maximum, groups, agreed):
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.minimum_version = ssl.TLSVersion.TLSv1_2
    server.maximum_version = maximum
    server.load_cert_chain(*certs[cert])
    server.set_groups(groups)
    with pytest.raises(ssl.SSLError):
        _pair(ssl_context(cafile=certs[cert][0]), server)
    assert _pair(ssl_context(PUBLIC_WEB, cafile=certs[cert][0]), server) == agreed


def test_public_web_keeps_cnsa2_first(certs):
    """A server with ML-KEM-1024 and X25519 agrees ML-KEM-1024 with a public-web client."""
    server = _server_context(certs["p384"], "X25519:MLKEM1024")
    assert _pair(ssl_context(PUBLIC_WEB, cafile=certs["p384"][0]), server)[2] == "MLKEM1024"


def test_a_server_or_emitter_refuses_public_web(certs):
    cert_file, key_file = certs["p384"]
    builds = [
        lambda: scalo.crypto.server_ssl_context(PUBLIC_WEB, cert_file=cert_file, key_file=key_file),
        lambda: scalo.crypto.emit_envoy_client_traffic_policy(PUBLIC_WEB),
        lambda: scalo.crypto.emit_terraform_tfvars(PUBLIC_WEB),
        lambda: scalo.crypto.emit_aws_lb_ssl_policy(PUBLIC_WEB),
    ]
    for build in builds:
        with pytest.raises(ValueError) as raised:
            build()
        assert str(raised.value) == RULES["client_only_error"]


@pytest.mark.parametrize(
    ("profile", "field", "value"),
    [(CNSA2, "groups", "MLKEM1024:NoSuchGroup"), (CNSA2_STRICT, "sigalgs", "no_such_sigalg")],
    ids=["groups", "sigalgs"],
)
def test_a_context_fails_closed_on_lists_openssl_refuses(profile, field, value):
    """Where OpenSSL refuses the lists, as one before 3.5 refuses ML-KEM, no context is returned."""
    lists = scalo.crypto._context_lists(profile, None, None).__replace__(**{field: value})
    with pytest.raises(ProfileUnavailableError, match=f"TLS profile `{profile.value}` needs OpenSSL 3.5"):
        scalo.crypto._apply_lists(ssl.create_default_context(), profile, lists)


# --- server_ssl_context ----------------------------------------------------------

# server profile, its certificate, client profile, the group agreed
SERVER_CASES = [
    ("cnsa2", CNSA2, "p384", CNSA2, "MLKEM1024"),
    ("cnsa2-strict", CNSA2_STRICT, "mldsa87", CNSA2_STRICT, "MLKEM1024"),
    ("cnsa2 server, cnsa2-strict client", CNSA2, "mldsa87", CNSA2_STRICT, "MLKEM1024"),
    ("cnsa2-strict server, cnsa2 client", CNSA2_STRICT, "mldsa87", CNSA2, "MLKEM1024"),
]


@pytest.mark.parametrize(
    ("server_profile", "cert", "client_profile", "group"),
    [c[1:] for c in SERVER_CASES],
    ids=[c[0] for c in SERVER_CASES],
)
def test_server_context_handshakes_on_each_profile(certs, server_profile, cert, client_profile, group):
    """Every pair agrees ML-KEM-1024 on AES-256-GCM, as scalo-rs's profile matrix does."""
    server = scalo.crypto.server_ssl_context(server_profile, cert_file=certs[cert][0], key_file=certs[cert][1])
    assert server.minimum_version is ssl.TLSVersion.TLSv1_3
    assert server.verify_mode is ssl.CERT_NONE
    client = ssl_context(client_profile, cafile=certs[cert][0])
    assert _pair(client, server) == ("TLSv1.3", "TLS_AES_256_GCM_SHA384", group)


# client groups, the server's certificate, whether the cnsa2 server agrees
@pytest.mark.parametrize(
    ("groups", "cert", "agrees"),
    [("X25519", "p384", False), ("X25519MLKEM768:prime256v1", "p384", False), ("secp384r1", "p384", True)],
    ids=["x25519-only", "x25519mlkem768-and-p256", "p384"],
)
def test_a_cnsa2_server_refuses_a_client_without_its_groups(certs, groups, cert, agrees):
    server = scalo.crypto.server_ssl_context(CNSA2, cert_file=certs[cert][0], key_file=certs[cert][1])
    client = ssl.create_default_context(cafile=certs[cert][0])
    client.set_groups(groups)
    if agrees:
        assert _pair(client, server)[2] == groups
    else:
        with pytest.raises(ssl.SSLError):
            _pair(client, server)


def test_a_server_takes_tls12_only_with_a_tls12_exception(certs):
    client = ssl.create_default_context(cafile=certs["p384"][0])
    client.maximum_version = ssl.TLSVersion.TLSv1_2
    cert_file, key_file = certs["p384"]
    with pytest.raises(ssl.SSLError):
        _pair(client, scalo.crypto.server_ssl_context(cert_file=cert_file, key_file=key_file))
    server = scalo.crypto.server_ssl_context(
        cert_file=cert_file, key_file=key_file, exception=TLS12, connection=":8443"
    )
    assert _pair(client, server)[:2] == ("TLSv1.2", "ECDHE-ECDSA-AES256-GCM-SHA384")


def test_a_server_exception_takes_an_x25519_client(certs):
    cert_file, key_file = certs["p384"]
    client = ssl.create_default_context(cafile=cert_file)
    client.set_groups("X25519")
    with pytest.raises(ssl.SSLError):
        _pair(client, scalo.crypto.server_ssl_context(cert_file=cert_file, key_file=key_file))
    exception = TlsException("x25519-clients", "an old client fleet", groups="x25519")
    server = scalo.crypto.server_ssl_context(cert_file=cert_file, key_file=key_file, exception=exception)
    assert _pair(client, server)[2] == "x25519"


# client_auth, whether the client presents its certificate, whether the server takes it
CLIENT_AUTH_CASES = [
    ("none", False, True),
    ("optional", False, True),
    ("optional", True, True),
    ("required", True, True),
    ("required", False, False),
]


@pytest.mark.parametrize(
    ("client_auth", "presents", "accepted"),
    CLIENT_AUTH_CASES,
    ids=[f"{mode}-{'cert' if presents else 'no-cert'}" for mode, presents, _ in CLIENT_AUTH_CASES],
)
def test_server_client_auth(certs, tmp_path_factory, client_auth, presents, accepted):
    """client_auth reads as scalo-rs's ServerTlsConfig reads it, the client CA as one path."""
    client_cert, client_key = (str(path) for path in _cert(tmp_path_factory, "p384"))
    server = scalo.crypto.server_ssl_context(
        cert_file=certs["p384"][0],
        key_file=certs["p384"][1],
        ca_files=client_cert if client_auth != "none" else (),
        client_auth=client_auth,
    )
    client = ssl_context(cafile=certs["p384"][0])
    if presents:
        client.load_cert_chain(client_cert, client_key)
    if accepted:
        assert _pair(client, server)[0] == "TLSv1.3"
    else:
        with pytest.raises(ssl.SSLError):
            _pair(client, server)


@pytest.mark.parametrize(
    ("ca_files", "client_auth", "error"),
    [
        ((), "required", "client_auth `required` needs `ca_files`"),
        ([], "optional", "client_auth `optional` needs `ca_files`"),
        ((), "require", "client_auth `require`: expected none, optional or required"),
        ((), "", "client_auth ``: expected none, optional or required"),
    ],
)
def test_server_context_refuses_client_auth_it_cannot_check(certs, ca_files, client_auth, error):
    with pytest.raises(ValueError) as raised:
        scalo.crypto.server_ssl_context(
            cert_file=certs["p384"][0], key_file=certs["p384"][1], ca_files=ca_files, client_auth=client_auth
        )
    assert str(raised.value) == f"TLS: {error}"


@pytest.mark.parametrize(("profile", "cert"), [(CNSA2, "p384"), (CNSA2_STRICT, "mldsa87")])
def test_uvicorn_serves_tls_from_server_ssl_context(certs, profile, cert):
    """uvicorn takes the context through ssl_context_factory, and an httpx2 client on the same profile reads from it."""
    import time

    import uvicorn

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]})
        await send({"type": "http.response.body", "body": b"ok"})

    cert_file, key_file = certs[cert]
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=0,
        # uvicorn picks uvloop when it is installed, which test_server_tls.py covers.
        loop="asyncio",
        # No log config or level, so uvicorn leaves the process's logging as the other tests expect it.
        log_config=None,
        lifespan="off",
        ssl_certfile=cert_file,
        ssl_context_factory=lambda _config, _default: scalo.crypto.server_ssl_context(
            profile, cert_file=cert_file, key_file=key_file
        ),
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "uvicorn did not start"
        time.sleep(0.01)
    try:
        port = server.servers[0].sockets[0].getsockname()[1]
        response = httpx2.get(f"https://localhost:{port}/", verify=ssl_context(profile, cafile=cert_file))
        assert (response.status_code, response.text) == (200, "ok")
    finally:
        server.should_exit = True
        thread.join(10)


def test_server_context_refuses_a_key_that_is_not_the_certificates(certs):
    with pytest.raises(ssl.SSLError):
        scalo.crypto.server_ssl_context(cert_file=certs["p384"][0], key_file=certs["p256"][1])


def test_openssl_pqc_capability_matches_runtime():
    # PQC availability tracks OpenSSL >= 3.5, so assert it matches the runtime, not a fixed value.
    expected = ssl.OPENSSL_VERSION_INFO[:3] >= (3, 5, 0)
    assert openssl_supports_pqc() == expected


def test_emit_envoy_config():
    from scalo.crypto import emit_envoy_client_traffic_policy

    y = emit_envoy_client_traffic_policy()
    assert 'minVersion: "1.3"' in y
    assert "MLKEM1024" in y
    assert "ECDHE-ECDSA-AES256-GCM-SHA384" in y
    assert "      - MLKEM1024\n" in emit_envoy_client_traffic_policy(CNSA2_STRICT)


def test_emit_terraform_and_aws_with_deltas():
    from scalo.crypto import emit_aws_lb_ssl_policy, emit_terraform_tfvars

    assert 'tls_min_version = "1.3"' in emit_terraform_tfvars(CNSA2)
    name, deltas = emit_aws_lb_ssl_policy()
    assert name == "ELBSecurityPolicy-TLS13-1-3-2021-06"
    assert deltas  # the bundle's shortfalls are recorded, not hidden


# --- scalo.http inherits the posture (real handshake, no mocks) ---------------


def test_async_http_client_verifies_against_provided_ca(https_server):
    import asyncio

    from scalo.http import AsyncHttpClient

    url, ca = https_server

    async def _run():
        # posture applied by default, verified against the internal CA we pass
        async with AsyncHttpClient(cafile=ca) as client:
            r = await client.get(url)
            assert r.status_code == 200

    asyncio.run(_run())


@pytest.mark.parametrize("client_class", ["HttpClient", "AsyncHttpClient"])
def test_http_client_refuses_verify_false(client_class):
    import scalo.http

    with pytest.raises(ValueError, match="certificate verification is always on"):
        getattr(scalo.http, client_class)(verify=False)


def test_http_client_takes_its_callers_context(https_server):
    from scalo.http import HttpClient

    url, ca = https_server
    with HttpClient(verify=ssl_context(cafile=ca)) as client:
        assert client.get(url).status_code == 200


def test_http_client_takes_a_tls_exception(tls12_server):
    from scalo.http import HttpClient

    url, ca = tls12_server
    with HttpClient(cafile=ca, retries=0) as client, pytest.raises(httpx2.ConnectError):
        client.get(url)
    with HttpClient(cafile=ca, retries=0, tls_exception=TLS12, origins=[url]) as client:
        assert client.get(url).status_code == 200


def test_http_client_reads_its_tls_exception_from_the_cascade(clean_tls, tls12_server):
    from scalo.http import HttpClient

    url, ca = tls12_server
    exception = {"name": "old-api", "reason": "TLS 1.2 only", "versions": "tls12"}
    clean_tls.set(
        "http_client", {"max_retries": 0, "origins": [url], "tls": {"profile": "cnsa2", "exception": exception}}
    )
    with HttpClient.from_cascade(cafile=ca) as client:
        assert client.get(url).status_code == 200
    clean_tls.set("http_client", {"tls": {"profile": "standard"}})
    with pytest.raises(ValueError, match="TLS profile `standard` is retired"):
        HttpClient.from_cascade()


def test_version_check_uses_the_scalo_tls_posture(https_server):
    from scalo.version_check.checker import VersionCheckConfig, _do_http_check

    url, _ = https_server
    config = VersionCheckConfig(product="scalo", current_version="1.0.0", api_url=url, send_instance_id=False)
    # The server's certificate is self-signed, so the scalo context refuses it before any request.
    with pytest.raises(httpx2.ConnectError):
        _do_http_check(config)


def test_version_check_reads_its_tls_exception(clean_tls, tls12_server):
    """version_check.tls.exception reaches the context: a TLS 1.2-only endpoint passes the handshake."""
    from scalo.version_check.checker import VersionCheckConfig, _do_http_check

    url, _ = tls12_server
    config = VersionCheckConfig(product="scalo", current_version="1.0.0", api_url=url, send_instance_id=False)
    with pytest.raises(httpx2.ConnectError, match="(?i)version|protocol"):
        _do_http_check(config)
    clean_tls.set("version_check", {"tls": {"exception": {"name": "old", "reason": "TLS 1.2", "versions": "tls12"}}})
    # Past the version check, the self-signed chain is what fails.
    with pytest.raises(httpx2.ConnectError, match="(?i)certificate"):
        _do_http_check(config)


def test_http_client_default_posture_rejects_untrusted(https_server):
    from scalo.http import HttpClient

    url, _ = https_server
    # default posture really verifies: an untrusted self-signed cert is rejected
    # (retries=1 -> fail fast, no stamina backoff).
    with HttpClient(retries=1) as client, pytest.raises(httpx2.ConnectError):
        client.get(url)
