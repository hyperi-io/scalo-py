#  Project:   scalo
#  File:      tests/unit/test_crypto.py
#  Purpose:   TLS profiles: names, cascade settings, scalo-rs parity, and real handshakes through httpx
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The TLS profiles, checked against scalo-rs's crypto_profiles_parity.json and exercised with REAL TLS
handshakes (no mocks): P-384 self-signed HTTPS servers, one with TLS 1.3 and 1.2 and one with TLS 1.2
alone, and httpx consuming the scalo-minted ssl.SSLContext (object form) and the CA-path primitive."""

import datetime
import http.server
import inspect
import json
import socket
import ssl
import threading
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, mldsa
from cryptography.x509.oid import NameOID

import scalo.crypto
from scalo.config import get_config, settings
from scalo.crypto import (
    CryptoProfile,
    OpenSslLists,
    PqcMode,
    ProfileOptions,
    ProfileUnavailableError,
    TlsProfiles,
    openssl_supports_pqc,
    ssl_context,
    tls_parts,
)

STANDARD, CNSA2, CNSA2_STRICT = CryptoProfile.STANDARD, CryptoProfile.CNSA2, CryptoProfile.CNSA2_STRICT
PARITY = json.loads((Path(__file__).parents[1] / "fixtures" / "crypto_profiles_parity.json").read_text("utf-8"))
RULES = PARITY["rules"]
SETTINGS_ROWS = [(case, row) for case in PARITY["cases"] for row in case["settings"]]

# rustls's names for what each profile offers, as OpenSSL names them.
RUSTLS_TO_OPENSSL = {
    "TLS13_AES_256_GCM_SHA384": "TLS_AES_256_GCM_SHA384",
    "TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384": "ECDHE-ECDSA-AES256-GCM-SHA384",
    "TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384": "ECDHE-RSA-AES256-GCM-SHA384",
    "X25519MLKEM768": "X25519MLKEM768",
    "secp256r1MLKEM768": "SecP256r1MLKEM768",
    "SecP384r1MLKEM1024": "SecP384r1MLKEM1024",
    "MLKEM1024": "MLKEM1024",
    "secp384r1": "secp384r1",
    "secp256r1": "prime256v1",
    "ECDSA_NISTP384_SHA384": "ecdsa_secp384r1_sha384",
    "ECDSA_NISTP256_SHA256": "ecdsa_secp256r1_sha256",
    "ECDSA_NISTP521_SHA512": "ecdsa_secp521r1_sha512",
    "RSA_PSS_SHA512": "rsa_pss_rsae_sha512",
    "RSA_PSS_SHA384": "rsa_pss_rsae_sha384",
    "RSA_PSS_SHA256": "rsa_pss_rsae_sha256",
    "RSA_PKCS1_SHA512": "rsa_pkcs1_sha512",
    "RSA_PKCS1_SHA384": "rsa_pkcs1_sha384",
    "RSA_PKCS1_SHA256": "rsa_pkcs1_sha256",
    "ML_DSA_44": "mldsa44",
    "ML_DSA_65": "mldsa65",
    "ML_DSA_87": "mldsa87",
}


@pytest.fixture(autouse=True)
def clean_tls(monkeypatch):
    """A throwaway settings store with no tls section, and every warning re-armed.

    Dynaconf replays a ``set`` on the next ``reload``, an ``unset`` notwithstanding, so a ``tls.profiles``
    set on the shared store would come back for a later test.
    """
    monkeypatch.setattr(scalo.crypto, "_warned_once", set())
    throwaway = get_config(load_dotenv=False)
    throwaway.configure()
    monkeypatch.setattr(settings, "_wrapped", throwaway._wrapped)
    return settings


def _allow_tls12(clean_tls, profile: CryptoProfile, allow: bool) -> None:
    """Set ``tls.profiles.<profile>.allow_tls12`` where the profile takes it."""
    if profile.has_tls12():
        clean_tls.set("tls", {"profiles": {profile.value: {"allow_tls12": allow}}})


# Each certificate key the handshake tests serve, and the hash it signs with (None for ML-DSA).
CERT_KEYS = {
    "p384": (lambda: ec.generate_private_key(ec.SECP384R1()), hashes.SHA384()),
    "p256": (lambda: ec.generate_private_key(ec.SECP256R1()), hashes.SHA256()),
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


@pytest.mark.parametrize("case", PARITY["cases"], ids=[c["name"] for c in PARITY["cases"]])
def test_profile_matches_scalo_rs(case):
    """Each profile's name, default, allow_tls12 rules, fail-closed stance and wider profile are scalo-rs's."""
    profile = CryptoProfile(case["name"])
    default = inspect.signature(ssl_context).parameters["profile"].default
    assert (profile is default) is case["is_default"]
    assert (profile.value == RULES["default"]) is case["is_default"]
    assert TlsProfiles().allow_tls12(profile) is case["allow_tls12_default"] is RULES["allow_tls12_default"]
    assert profile.has_tls12() is case["allow_tls12_settable"]
    assert (profile.value in RULES["allow_tls12_refused"]) is not case["allow_tls12_settable"]
    assert profile.fails_closed is case["fails_closed"]
    wider = profile.wider()
    assert (wider.value if wider else None) == case["wider"]
    assert profile.pqc is (PqcMode.REQUIRE if case["fails_closed"] else PqcMode.PREFER)


@pytest.mark.parametrize(
    ("case", "row"), SETTINGS_ROWS, ids=[f"{c['name']}-tls12-{r['allow_tls12']}" for c, r in SETTINGS_ROWS]
)
def test_openssl_lists_match_scalo_rs(clean_tls, case, row):
    """openssl_lists is scalo-rs's byte for byte, and a context minted under the setting offers its versions."""
    profile = CryptoProfile(case["name"])
    assert profile.openssl_lists(row["allow_tls12"]) == OpenSslLists(**row["openssl_lists"])
    _allow_tls12(clean_tls, profile, row["allow_tls12"])
    floor = {"TLSv1.3": ssl.TLSVersion.TLSv1_3, "TLSv1.2": ssl.TLSVersion.TLSv1_2}[row["versions"][-1]]
    ctx = ssl_context(profile)
    assert ctx.minimum_version is floor
    assert ctx.maximum_version is ssl.TLSVersion.TLSv1_3
    assert profile.tls_floor is floor
    assert tls_parts(profile).min_version == row["versions"][-1].removeprefix("TLSv")


@pytest.mark.parametrize("case", PARITY["cases"], ids=[c["name"] for c in PARITY["cases"]])
def test_openssl_lists_name_what_rustls_offers(case):
    """The OpenSSL lists are the suites, groups and signatures scalo-rs's rustls offers, in its order."""
    profile = CryptoProfile(case["name"])
    rustls = case["rustls"]
    widest = profile.openssl_lists(allow_tls12=True)
    assert widest.tls13_ciphersuites.split(":") == [RUSTLS_TO_OPENSSL[s] for s in rustls["tls13_suites"]]
    assert [s for s in widest.tls12_ciphers.split(":") if s] == [RUSTLS_TO_OPENSSL[s] for s in rustls["tls12_suites"]]
    assert widest.groups.split(":") == [RUSTLS_TO_OPENSSL[g] for g in rustls["groups"]]
    assert widest.sigalgs.split(":") == [RUSTLS_TO_OPENSSL[s] for s in rustls["signatures"]]


@pytest.mark.parametrize(("name", "loads_as"), RULES["retired"].items())
def test_a_retired_name_loads_as_its_successor_and_warns_once(caplog, name, loads_as):
    """The warning names the mapping, and for standard the allow_tls12 setting a TLS 1.2 peer needs."""
    with caplog.at_level("WARNING", logger="scalo.crypto"):
        assert CryptoProfile(name) is CryptoProfile(loads_as)
        assert CryptoProfile.parse(name) is CryptoProfile(loads_as)
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 1
    assert messages[0].startswith(
        f"TLS profile `{name}` is retired and loads as `{loads_as}`: name `{loads_as}` instead"
    )
    if loads_as == "standard":
        assert RULES["allow_tls12_key"].replace("<name>", "standard") in messages[0]


@pytest.mark.parametrize(
    ("name", "error"),
    [
        ("fips", RULES["fips_error"]),
        ("Standard", RULES["unknown_name_error"].replace("<name>", "Standard")),
        ("", RULES["unknown_name_error"].replace("<name>", "")),
        ("cnsa2strict", RULES["unknown_name_error"].replace("<name>", "cnsa2strict")),
    ],
)
def test_a_name_no_profile_has_raises(name, error):
    with pytest.raises(ValueError) as raised:
        CryptoProfile.parse(name)
    assert str(raised.value) == error


# --- tls.profiles -------------------------------------------------------------

STANDARD_TLS12 = TlsProfiles().with_tls12(STANDARD, True)

TLS_PROFILES_CASES = [
    ("empty", {}, TlsProfiles()),
    ("standard on", {"standard": {"allow_tls12": True}}, STANDARD_TLS12),
    ("standard off", {"standard": {"allow_tls12": False}}, TlsProfiles()),
    ("names any case", {"STANDARD": {"Allow_TLS12": True}}, STANDARD_TLS12),
    ("retired strong sets standard", {"strong": {"allow_tls12": True}}, STANDARD_TLS12),
    ("retired commercial sets standard", {"commercial": {"allow_tls12": True}}, STANDARD_TLS12),
    ("standard wins", {"standard": {"allow_tls12": False}, "strong": {"allow_tls12": True}}, TlsProfiles()),
    (
        "strong wins over commercial",
        {"strong": {"allow_tls12": True}, "commercial": {"allow_tls12": False}},
        STANDARD_TLS12,
    ),
    ("cnsa2 off", {"cnsa2": {"allow_tls12": False}}, TlsProfiles()),
    ("cnsa2 on", {"cnsa2": {"allow_tls12": True}}, "cnsa2 is TLS 1.3 only, so it takes no allow_tls12"),
    ("cnsa2-strict", {"cnsa2-strict": {"allow_tls12": False}}, "unknown field `cnsa2-strict`"),
    ("unknown profile", {"highsec": {"allow_tls12": True}}, "unknown field `highsec`"),
    ("unknown field", {"standard": {"allow_tls12": True, "min": "1.2"}}, "unknown field `min`"),
    ("missing field", {"standard": {}}, "allow_tls12 must be true or false"),
    ("not a bool", {"standard": {"allow_tls12": "yes"}}, "allow_tls12 must be true or false"),
    ("not a mapping", {"standard": True}, "standard is not a mapping"),
]


@pytest.mark.parametrize(
    ("raw", "expected"), [c[1:] for c in TLS_PROFILES_CASES], ids=[c[0] for c in TLS_PROFILES_CASES]
)
def test_tls_profiles_section(clean_tls, raw, expected):
    """The section reads as scalo-rs reads it, from a mapping and from the cascade alike."""
    if isinstance(expected, str):
        with pytest.raises(ValueError, match=expected):
            TlsProfiles.from_mapping(raw)
        clean_tls.set("tls", {"profiles": raw})
        with pytest.raises(ValueError, match=expected):
            TlsProfiles.from_cascade()
    else:
        assert TlsProfiles.from_mapping(raw) == expected
        clean_tls.set("tls", {"profiles": raw})
        assert TlsProfiles.from_cascade() == expected


@pytest.mark.parametrize("retired", ["strong", "commercial"])
def test_a_retired_tls_profiles_entry_warns(caplog, retired):
    with caplog.at_level("WARNING", logger="scalo.crypto"):
        TlsProfiles.from_mapping({retired: {"allow_tls12": True}})
    assert f"TLS profile `{retired}` is retired and loads as `standard`" in caplog.text


def test_tls_profiles_defaults():
    defaults = TlsProfiles()
    assert defaults.standard == defaults.cnsa2 == ProfileOptions(allow_tls12=False)
    assert not any(defaults.allow_tls12(profile) for profile in CryptoProfile)
    assert not STANDARD_TLS12.allow_tls12(CNSA2_STRICT)
    with pytest.raises(ValueError, match="cnsa2-strict takes no settings"):
        defaults.with_tls12(CNSA2_STRICT, False)


def test_a_malformed_section_fails_the_mint(clean_tls):
    clean_tls.set("tls", {"profiles": {"cnsa2": {"allow_tls12": True}}})
    with pytest.raises(ValueError, match="cnsa2 is TLS 1.3 only"):
        ssl_context(STANDARD)


# --- The posture each profile mints ---------------------------------------------

# profile, allow_tls12 on standard, TlsParts.curves
POSTURE_CASES = [
    ("standard", STANDARD, False, ["X25519MLKEM768", "SecP256r1MLKEM768", "MLKEM1024", "P-384", "P-256"]),
    ("standard with tls12", STANDARD, True, ["X25519MLKEM768", "SecP256r1MLKEM768", "MLKEM1024", "P-384", "P-256"]),
    ("cnsa2", CNSA2, False, ["MLKEM1024", "SecP384r1MLKEM1024", "P-384"]),
    ("cnsa2-strict", CNSA2_STRICT, False, ["MLKEM1024"]),
]


@pytest.mark.parametrize(
    ("profile", "tls12", "curves"), [c[1:] for c in POSTURE_CASES], ids=[c[0] for c in POSTURE_CASES]
)
def test_posture(clean_tls, profile, tls12, curves):
    _allow_tls12(clean_tls, profile, tls12)
    ctx = ssl_context(profile)
    assert ctx.verify_mode is ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    tls12_suites = {c["name"] for c in ctx.get_ciphers() if c["protocol"] == "TLSv1.2"}
    assert tls12_suites == {"ECDHE-ECDSA-AES256-GCM-SHA384", "ECDHE-RSA-AES256-GCM-SHA384"}
    parts = tls_parts(profile, ca_paths=["/tmp/ca.pem"])
    assert parts.min_version == ("1.2" if tls12 else "1.3")
    assert parts.curves == curves
    assert parts.cipher_string == "ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384"
    assert parts.ca_paths == ["/tmp/ca.pem"]


def test_default_is_standard_tls13():
    assert ssl_context().minimum_version is ssl.TLSVersion.TLSv1_3
    assert tls_parts().min_version == "1.3"
    assert tls_parts().curves[0] == "X25519MLKEM768"


@pytest.mark.parametrize(("argument", "reader"), [("verify", "tls_verify_default"), ("allow_weak", "tls_allow_weak")])
def test_verification_and_the_floor_have_no_off_switch(argument, reader):
    assert argument not in inspect.signature(ssl_context).parameters
    assert argument not in inspect.signature(tls_parts).parameters
    assert not hasattr(scalo.crypto, reader)


# --- Real handshakes ------------------------------------------------------------


def test_httpx_consumes_ssl_context_object(https_server):
    url, ca = https_server
    r = httpx.get(url, verify=ssl_context(cafile=ca))  # object form, AS-IS
    assert r.status_code == 200
    assert r.text == "ok"


def test_httpx_consumes_ca_path_primitive(https_server):
    url, ca = https_server
    parts = tls_parts(ca_paths=[ca])
    # httpx deprecated verify=<path>, so the primitive path goes through the stdlib constructor.
    r = httpx.get(url, verify=ssl.create_default_context(cafile=parts.ca_paths[0]))
    assert r.status_code == 200


def test_real_handshake_is_tls13_aes256(https_server):
    url, ca = https_server
    assert _handshake(url, ssl_context(cafile=ca)) == ("TLSv1.3", "TLS_AES_256_GCM_SHA384")


@pytest.mark.parametrize(
    ("profile", "allow_tls12", "expected"),
    [
        (STANDARD, False, ssl.SSLError),
        (STANDARD, True, ("TLSv1.2", "ECDHE-ECDSA-AES256-GCM-SHA384")),
        (CNSA2, False, ssl.SSLError),
        (CNSA2_STRICT, False, ssl.SSLError),
    ],
    ids=["standard refuses", "standard with allow_tls12", "cnsa2 refuses", "cnsa2-strict refuses"],
)
def test_a_tls12_only_peer(clean_tls, tls12_server, profile, allow_tls12, expected):
    """A peer with no TLS 1.3 connects only on standard with TLS 1.2 turned on, on its own suites."""
    url, ca = tls12_server
    _allow_tls12(clean_tls, profile, allow_tls12)
    ctx = ssl_context(profile, cafile=ca)
    if expected is ssl.SSLError:
        with pytest.raises(ssl.SSLError):
            _handshake(url, ctx)
    else:
        assert _handshake(url, ctx) == expected


# client profile, server certificate, server groups (None for OpenSSL's), the group agreed or ssl.SSLError
GROUP_CASES = [
    ("standard leads with X25519MLKEM768", STANDARD, "p384", None, "X25519MLKEM768"),
    ("standard to a P-256 certificate", STANDARD, "p256", None, "X25519MLKEM768"),
    ("standard takes ML-KEM-1024", STANDARD, "p384", "MLKEM1024:secp384r1", "MLKEM1024"),
    ("standard falls back to P-256", STANDARD, "p384", "prime256v1", "secp256r1"),
    ("standard refuses an X25519-only server", STANDARD, "p384", "X25519", ssl.SSLError),
    ("standard refuses an Ed25519 certificate", STANDARD, "ed25519", None, ssl.SSLError),
    ("cnsa2 leads with MLKEM1024", CNSA2, "p384", "X25519MLKEM768:MLKEM1024:secp384r1", "MLKEM1024"),
    ("cnsa2 takes the P-384 hybrid", CNSA2, "p384", "SecP384r1MLKEM1024:X25519", "SecP384r1MLKEM1024"),
    ("cnsa2 falls back to P-384", CNSA2, "p384", "secp384r1", "secp384r1"),
    ("cnsa2 refuses an X25519-only server", CNSA2, "p384", "X25519", ssl.SSLError),
    ("cnsa2 refuses a P-256 certificate", CNSA2, "p256", None, ssl.SSLError),
    ("cnsa2 takes an ML-DSA-87 certificate", CNSA2, "mldsa87", "MLKEM1024", "MLKEM1024"),
    ("cnsa2-strict on ML-KEM-1024 and ML-DSA-87", CNSA2_STRICT, "mldsa87", "MLKEM1024:secp384r1", "MLKEM1024"),
    ("cnsa2-strict refuses a P-384 certificate", CNSA2_STRICT, "p384", "MLKEM1024", ssl.SSLError),
    ("cnsa2-strict refuses a P-384 group", CNSA2_STRICT, "mldsa87", "secp384r1", ssl.SSLError),
]


@pytest.mark.parametrize(
    ("profile", "cert", "groups", "expected"), [c[1:] for c in GROUP_CASES], ids=[c[0] for c in GROUP_CASES]
)
def test_each_context_offers_its_profiles_groups_and_signatures(certs, profile, cert, groups, expected):
    """A cnsa2 context sets its groups and signatures on itself, so a server outside them is refused."""
    client = ssl_context(profile, cafile=certs[cert][0])
    server = _server_context(certs[cert], groups)
    if expected is ssl.SSLError:
        with pytest.raises(ssl.SSLError):
            _pair(client, server)
    else:
        assert _pair(client, server) == ("TLSv1.3", "TLS_AES_256_GCM_SHA384", expected)


@pytest.mark.parametrize("profile", list(CryptoProfile))
@pytest.mark.parametrize("suite", ["TLS_AES_256_GCM_SHA384", "TLS_AES_128_GCM_SHA256", "TLS_CHACHA20_POLY1305_SHA256"])
def test_every_profile_agrees_aes_256_gcm_alone(certs, profile, suite):
    """The server offers one suite and a group and signature every profile has, so the suite alone decides."""
    client = ssl_context(profile, cafile=certs["mldsa87"][0])
    server = _server_context(certs["mldsa87"], "X25519MLKEM768:MLKEM1024:secp384r1", suite)
    if suite == "TLS_AES_256_GCM_SHA384":
        assert _pair(client, server)[:2] == ("TLSv1.3", suite)
    else:
        with pytest.raises(ssl.SSLError):
            _pair(client, server)


@pytest.mark.parametrize(
    ("profile", "lists"),
    [
        (CNSA2, CNSA2.openssl_lists(False).__replace__(groups="MLKEM1024:NoSuchGroup")),
        (CNSA2_STRICT, CNSA2_STRICT.openssl_lists(False).__replace__(sigalgs="no_such_sigalg")),
    ],
    ids=["groups", "sigalgs"],
)
def test_a_cnsa2_context_fails_closed_on_lists_openssl_refuses(profile, lists):
    """Where OpenSSL refuses the lists, as one before 3.5 refuses ML-KEM, no context is returned."""
    with pytest.raises(ProfileUnavailableError, match=f"TLS profile `{profile.value}` needs OpenSSL 3.5"):
        scalo.crypto._apply_lists(ssl.create_default_context(), profile, lists)


@pytest.mark.parametrize(
    "lists",
    [
        STANDARD.openssl_lists(False).__replace__(groups="X25519MLKEM768:NoSuchGroup"),
        STANDARD.openssl_lists(False).__replace__(sigalgs="no_such_sigalg"),
    ],
    ids=["groups", "sigalgs"],
)
def test_standard_falls_back_to_openssls_lists_with_one_warning(certs, caplog, lists):
    """standard keeps OpenSSL's groups and signatures whole, so it still agrees X25519 with a classical server."""
    with caplog.at_level("WARNING", logger="scalo.crypto"):
        for _ in range(2):
            client = ssl.create_default_context(cafile=certs["p384"][0])
            scalo.crypto._apply_lists(client, STANDARD, lists)
    assert [r.getMessage() for r in caplog.records if "falls back" in r.getMessage()] == [
        f"TLS profile standard falls back to OpenSSL's groups and signature algorithms: {ssl.OPENSSL_VERSION} "
        f"refused the profile's ({caplog.records[0].args[2]}), so connections use classical key exchange"
    ]
    assert _pair(client, _server_context(certs["p384"], "X25519"))[2] == "x25519"


# --- server_ssl_context ----------------------------------------------------------

# server profile, its certificate, client profile, the group agreed
SERVER_CASES = [
    ("standard", STANDARD, "p384", STANDARD, "X25519MLKEM768"),
    ("cnsa2", CNSA2, "p384", CNSA2, "MLKEM1024"),
    ("cnsa2-strict", CNSA2_STRICT, "mldsa87", CNSA2_STRICT, "MLKEM1024"),
    ("cnsa2 server, cnsa2-strict client", CNSA2, "mldsa87", CNSA2_STRICT, "MLKEM1024"),
    ("cnsa2-strict server, cnsa2 client", CNSA2_STRICT, "mldsa87", CNSA2, "MLKEM1024"),
    ("cnsa2 server, standard client", CNSA2, "p384", STANDARD, "MLKEM1024"),
    ("standard server, cnsa2 client", STANDARD, "p384", CNSA2, "MLKEM1024"),
]


@pytest.mark.parametrize(
    ("server_profile", "cert", "client_profile", "group"),
    [c[1:] for c in SERVER_CASES],
    ids=[c[0] for c in SERVER_CASES],
)
def test_server_context_handshakes_on_each_profile(certs, server_profile, cert, client_profile, group):
    """Every pair agrees ML-KEM-1024 or X25519MLKEM768 on AES-256-GCM, as scalo-rs's profile matrix does."""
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


def test_a_standard_server_takes_tls12_only_with_allow_tls12(clean_tls, certs):
    client = ssl.create_default_context(cafile=certs["p384"][0])
    client.maximum_version = ssl.TLSVersion.TLSv1_2
    cert_file, key_file = certs["p384"]
    with pytest.raises(ssl.SSLError):
        _pair(client, scalo.crypto.server_ssl_context(cert_file=cert_file, key_file=key_file))
    _allow_tls12(clean_tls, STANDARD, True)
    server = scalo.crypto.server_ssl_context(cert_file=cert_file, key_file=key_file)
    assert _pair(client, server)[:2] == ("TLSv1.2", "ECDHE-ECDSA-AES256-GCM-SHA384")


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
@pytest.mark.parametrize("profile", [STANDARD, CNSA2])
def test_server_client_auth(certs, tmp_path_factory, profile, client_auth, presents, accepted):
    """client_auth reads as scalo-rs's ServerTlsConfig reads it, the client CA as one path."""
    client_cert, client_key = (str(path) for path in _cert(tmp_path_factory, "p384"))
    server = scalo.crypto.server_ssl_context(
        profile,
        cert_file=certs["p384"][0],
        key_file=certs["p384"][1],
        ca_files=client_cert if client_auth != "none" else (),
        client_auth=client_auth,
    )
    client = ssl_context(profile, cafile=certs["p384"][0])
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


@pytest.mark.parametrize(("profile", "cert"), [(STANDARD, "p384"), (CNSA2, "p384"), (CNSA2_STRICT, "mldsa87")])
def test_uvicorn_serves_tls_from_server_ssl_context(certs, profile, cert):
    """uvicorn takes the context through ssl_context_factory, and an httpx client on the same profile reads from it."""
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
        response = httpx.get(f"https://localhost:{port}/", verify=ssl_context(profile, cafile=cert_file))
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


def test_emit_envoy_config(clean_tls):
    from scalo.crypto import emit_envoy_client_traffic_policy

    _allow_tls12(clean_tls, STANDARD, True)
    y = emit_envoy_client_traffic_policy()
    assert 'minVersion: "1.2"' in y
    assert "X25519MLKEM768" in y
    assert "ECDHE-ECDSA-AES256-GCM-SHA384" in y
    assert 'minVersion: "1.3"' in emit_envoy_client_traffic_policy(CNSA2)


def test_emit_terraform_and_aws_with_deltas(clean_tls):
    from scalo.crypto import emit_aws_lb_ssl_policy, emit_terraform_tfvars

    assert 'tls_min_version = "1.3"' in emit_terraform_tfvars(CNSA2)
    assert emit_aws_lb_ssl_policy(CNSA2)[0] == "ELBSecurityPolicy-TLS13-1-3-2021-06"
    assert emit_aws_lb_ssl_policy()[0] == "ELBSecurityPolicy-TLS13-1-3-2021-06"
    _allow_tls12(clean_tls, STANDARD, True)
    name, deltas = emit_aws_lb_ssl_policy()
    assert name == "ELBSecurityPolicy-TLS13-1-2-2021-06"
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


def test_version_check_uses_the_scalo_tls_posture(https_server):
    from scalo.version_check.checker import VersionCheckConfig, _do_http_check

    url, _ = https_server
    config = VersionCheckConfig(product="scalo", current_version="1.0.0", api_url=url, send_instance_id=False)
    # The server's certificate is self-signed, so the scalo context refuses it before any request.
    with pytest.raises(httpx.ConnectError):
        _do_http_check(config)


def test_http_client_default_posture_rejects_untrusted(https_server):
    from scalo.http import HttpClient

    url, _ = https_server
    # default posture really verifies: an untrusted self-signed cert is rejected
    # (retries=1 -> fail fast, no stamina backoff).
    with HttpClient(retries=1) as client, pytest.raises(httpx.ConnectError):
        client.get(url)
