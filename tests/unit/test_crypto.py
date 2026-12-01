#  Project:   scalo
#  File:      tests/unit/test_crypto.py
#  Purpose:   TLS profiles: names, cascade settings, valves, and real handshakes through httpx
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The TLS profiles, exercised with REAL TLS handshakes (no mocks): P-384 self-signed HTTPS servers,
one with TLS 1.3 and 1.2 and one with TLS 1.2 alone, and httpx consuming the scalo-minted
ssl.SSLContext (object form) and the CA-path primitive."""

import datetime
import http.server
import socket
import ssl
import threading

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

import scalo.crypto
from scalo.config import get_config, settings
from scalo.crypto import (
    CryptoProfile,
    PqcMode,
    ProfileOptions,
    TlsProfiles,
    openssl_supports_pqc,
    ssl_context,
    tls_allow_weak,
    tls_parts,
    tls_verify_default,
)

STRONG, COMMERCIAL, CNSA2 = CryptoProfile.STRONG, CryptoProfile.COMMERCIAL, CryptoProfile.CNSA2


@pytest.fixture(autouse=True)
def clean_tls(monkeypatch):
    """A throwaway settings store with no tls section, no deprecated env valve, and every warning re-armed.

    Dynaconf replays a ``set`` on the next ``reload``, an ``unset`` notwithstanding, so a ``tls.verify: false``
    set on the shared store would come back for a later test.
    """
    monkeypatch.delenv("SCALO_TLS_VERIFY", raising=False)
    monkeypatch.delenv("SCALO_TLS_ALLOW_WEAK", raising=False)
    monkeypatch.setattr(scalo.crypto, "_warned_once", set())
    throwaway = get_config(load_dotenv=False)
    throwaway.configure()
    monkeypatch.setattr(settings, "_wrapped", throwaway._wrapped)
    return settings


def _cert(tmp_path_factory):
    """Write a P-384 self-signed certificate for localhost, returning (cert path, key path)."""
    key = ec.generate_private_key(ec.SECP384R1())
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
        .sign(key, hashes.SHA384())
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


# --- Profile names ------------------------------------------------------------

# name, canonical, has_tls12, wider, pqc, default floor
PROFILE_CASES = [
    ("strong", STRONG, True, COMMERCIAL, PqcMode.PREFER, ssl.TLSVersion.TLSv1_2),
    ("commercial", COMMERCIAL, True, None, PqcMode.PREFER, ssl.TLSVersion.TLSv1_2),
    ("cnsa2", CNSA2, False, STRONG, PqcMode.REQUIRE, ssl.TLSVersion.TLSv1_3),
    ("prod", STRONG, True, COMMERCIAL, PqcMode.PREFER, ssl.TLSVersion.TLSv1_2),
    ("devtest", STRONG, True, COMMERCIAL, PqcMode.PREFER, ssl.TLSVersion.TLSv1_2),
    ("highsec", CNSA2, False, STRONG, PqcMode.REQUIRE, ssl.TLSVersion.TLSv1_3),
]


@pytest.mark.parametrize(
    ("name", "canonical", "tls12", "wider", "pqc", "floor"), PROFILE_CASES, ids=[c[0] for c in PROFILE_CASES]
)
def test_profile_names(name, canonical, tls12, wider, pqc, floor):
    """Each name selects its profile, a deprecated one the profile closest to it, as scalo-rs defines them."""
    profile = CryptoProfile(name)
    assert profile.canonical is canonical
    assert CryptoProfile.parse(name) is canonical
    assert profile.has_tls12() is tls12
    assert profile.wider() is wider
    assert profile.pqc is pqc
    assert profile.tls_floor is floor
    assert profile.warn_on_downgrade is (name != "devtest")


@pytest.mark.parametrize(
    ("name", "reason"),
    [("fips", "needs a FIPS 140-3 build"), ("Strong", "unknown TLS profile `Strong`"), ("", "unknown TLS profile ``")],
)
def test_parse_refuses_a_name_no_profile_has(name, reason):
    with pytest.raises(ValueError, match=reason):
        CryptoProfile.parse(name)


def test_default_is_strong():
    assert ssl_context().minimum_version is ssl.TLSVersion.TLSv1_2
    assert tls_parts().min_version == "1.2"
    assert tls_parts().curves[0] == "X25519MLKEM768"


@pytest.mark.parametrize(("old", "new"), [("prod", "strong"), ("highsec", "cnsa2"), ("devtest", "strong")])
def test_a_deprecated_name_warns_once(caplog, old, new):
    with caplog.at_level("WARNING", logger="scalo.crypto"):
        ssl_context(CryptoProfile(old))
        tls_parts(CryptoProfile(old))
        CryptoProfile.parse(old)
    expected = f"TLS profile {old} is deprecated and goes in the next release: use {new}"
    assert [r.getMessage() for r in caplog.records].count(expected) == 1


# --- tls.profiles -------------------------------------------------------------

STRONG_TLS13 = TlsProfiles().with_tls12(STRONG, False)

TLS_PROFILES_CASES = [
    ("empty", {}, TlsProfiles()),
    ("strong off", {"strong": {"allow_tls12": False}}, STRONG_TLS13),
    ("strong on", {"strong": {"allow_tls12": True}}, TlsProfiles()),
    ("commercial off", {"commercial": {"allow_tls12": False}}, TlsProfiles().with_tls12(COMMERCIAL, False)),
    ("names any case", {"STRONG": {"Allow_TLS12": False}}, STRONG_TLS13),
    ("cnsa2 on", {"cnsa2": {"allow_tls12": True}}, "cnsa2 is TLS 1.3 only, so it takes no allow_tls12"),
    ("unknown profile", {"highsec": {"allow_tls12": True}}, "unknown field `highsec`"),
    ("unknown field", {"strong": {"allow_tls12": True, "min": "1.2"}}, "unknown field `min`"),
    ("missing field", {"strong": {}}, "allow_tls12 must be true or false"),
    ("not a bool", {"strong": {"allow_tls12": "yes"}}, "allow_tls12 must be true or false"),
    ("not a mapping", {"strong": True}, "strong is not a mapping"),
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


def test_tls_profiles_defaults():
    defaults = TlsProfiles()
    assert defaults.options(STRONG) == ProfileOptions(allow_tls12=True)
    assert defaults.options(COMMERCIAL) == ProfileOptions(allow_tls12=True)
    assert defaults.options(CNSA2) == ProfileOptions(allow_tls12=False)
    assert defaults.options(CryptoProfile.PROD) == defaults.options(STRONG)


# --- The posture each profile mints ---------------------------------------------

# profile, tls.profiles section, min version, a substring every TLS 1.2 suite has, groups
POSTURE_CASES = [
    ("strong", STRONG, None, "1.2", "AES256-GCM", ["X25519MLKEM768", "SecP256r1MLKEM768", "P-384", "X25519", "P-256"]),
    ("strong without tls12", STRONG, {"strong": {"allow_tls12": False}}, "1.3", "AES256-GCM", None),
    ("commercial", COMMERCIAL, None, "1.2", "ECDHE", ["X25519MLKEM768", "X25519", "P-256", "P-384"]),
    ("commercial without tls12", COMMERCIAL, {"commercial": {"allow_tls12": False}}, "1.3", "ECDHE", None),
    ("cnsa2", CNSA2, None, "1.3", "AES256-GCM", ["MLKEM1024", "P-384"]),
]


@pytest.mark.parametrize(
    ("profile", "section", "min_version", "suite", "groups"),
    [c[1:] for c in POSTURE_CASES],
    ids=[c[0] for c in POSTURE_CASES],
)
def test_posture(clean_tls, profile, section, min_version, suite, groups):
    if section is not None:
        clean_tls.set("tls", {"profiles": section})
    ctx = ssl_context(profile)
    assert ctx.minimum_version is {"1.2": ssl.TLSVersion.TLSv1_2, "1.3": ssl.TLSVersion.TLSv1_3}[min_version]
    assert ctx.maximum_version is ssl.TLSVersion.TLSv1_3
    tls12 = [c["name"] for c in ctx.get_ciphers() if c["protocol"] == "TLSv1.2"]
    assert tls12
    assert all(suite in name for name in tls12)
    parts = tls_parts(profile, ca_paths=["/tmp/ca.pem"])
    assert parts.min_version == min_version
    assert parts.ca_paths == ["/tmp/ca.pem"]
    if groups is not None:
        assert parts.curves == groups


def test_commercial_offers_the_six_ecdhe_aead_suites():
    tls12 = {c["name"] for c in ssl_context(COMMERCIAL).get_ciphers() if c["protocol"] == "TLSv1.2"}
    assert tls12 == {
        "ECDHE-ECDSA-AES256-GCM-SHA384",
        "ECDHE-ECDSA-AES128-GCM-SHA256",
        "ECDHE-ECDSA-CHACHA20-POLY1305",
        "ECDHE-RSA-AES256-GCM-SHA384",
        "ECDHE-RSA-AES128-GCM-SHA256",
        "ECDHE-RSA-CHACHA20-POLY1305",
    }


def test_a_malformed_section_fails_the_mint(clean_tls):
    clean_tls.set("tls", {"profiles": {"cnsa2": {"allow_tls12": True}}})
    with pytest.raises(ValueError, match="cnsa2 is TLS 1.3 only"):
        ssl_context(STRONG)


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
    ("profile", "section", "expected"),
    [
        (STRONG, None, ("TLSv1.2", "ECDHE-ECDSA-AES256-GCM-SHA384")),
        (CNSA2, None, ssl.SSLError),
        (STRONG, {"strong": {"allow_tls12": False}}, ssl.SSLError),
        (COMMERCIAL, None, ("TLSv1.2", "ECDHE-ECDSA-AES256-GCM-SHA384")),
    ],
    ids=["strong", "cnsa2 refuses", "strong without allow_tls12 refuses", "commercial"],
)
def test_a_tls12_only_peer(clean_tls, tls12_server, profile, section, expected):
    """A peer with no TLS 1.3 connects only on a profile with TLS 1.2 turned on, on that profile's suites."""
    url, ca = tls12_server
    if section is not None:
        clean_tls.set("tls", {"profiles": section})
    ctx = ssl_context(profile, cafile=ca)
    if expected is ssl.SSLError:
        with pytest.raises(ssl.SSLError):
            _handshake(url, ctx)
    else:
        assert _handshake(url, ctx) == expected


def test_openssl_pqc_capability_matches_runtime():
    # PQC availability tracks OpenSSL >= 3.5. It is environment-dependent (the
    # whole point of the capability check - CI runners on OpenSSL 3.0 report
    # False and degrade gracefully), so assert it matches the runtime, not a
    # fixed value.
    expected = ssl.OPENSSL_VERSION_INFO[:3] >= (3, 5, 0)
    assert openssl_supports_pqc() == expected


def test_emit_envoy_config():
    from scalo.crypto import emit_envoy_client_traffic_policy

    y = emit_envoy_client_traffic_policy(COMMERCIAL)
    assert 'minVersion: "1.2"' in y
    assert "X25519MLKEM768" in y
    assert "ECDHE-ECDSA-AES256-GCM-SHA384" in y
    assert 'minVersion: "1.2"' in emit_envoy_client_traffic_policy()
    assert 'minVersion: "1.3"' in emit_envoy_client_traffic_policy(CNSA2)


def test_emit_terraform_and_aws_with_deltas():
    from scalo.crypto import emit_aws_lb_ssl_policy, emit_terraform_tfvars

    assert 'tls_min_version = "1.3"' in emit_terraform_tfvars(CNSA2)
    assert emit_aws_lb_ssl_policy(CNSA2)[0] == "ELBSecurityPolicy-TLS13-1-3-2021-06"
    name, deltas = emit_aws_lb_ssl_policy(COMMERCIAL)
    assert name == "ELBSecurityPolicy-TLS13-1-2-2021-06"
    assert deltas  # the bundle's shortfalls are recorded, not hidden


# --- Escape valve 1: certificate verification (tls.verify) ----------------------


def test_verify_on_by_default():
    ctx = ssl_context()
    assert ctx.verify_mode is ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    assert tls_verify_default() is True


def test_verify_false_drops_cert_check_keeps_floor():
    ctx = ssl_context(verify=False)
    assert ctx.verify_mode is ssl.CERT_NONE
    assert ctx.check_hostname is False
    # the ALGORITHM floor is untouched - only the peer-cert check is dropped
    assert ctx.minimum_version is ssl.TLSVersion.TLSv1_2


# cascade value, deprecated env value, expected, deprecation warned
VERIFY_CASES = [
    (False, None, False, False),
    ("off", None, False, False),
    (True, "false", True, False),
    (None, "false", False, True),
    (None, "0", False, True),
    (None, "true", True, True),
    (None, None, True, False),
]


@pytest.mark.parametrize(("cascade", "env", "expected", "warned"), VERIFY_CASES)
def test_verify_valve(clean_tls, monkeypatch, caplog, cascade, env, expected, warned):
    """tls.verify sets the default, and SCALO_TLS_VERIFY still does for one release when it is unset."""
    if cascade is not None:
        clean_tls.set("tls", {"verify": cascade})
    if env is not None:
        monkeypatch.setenv("SCALO_TLS_VERIFY", env)
    with caplog.at_level("WARNING", logger="scalo.crypto"):
        assert tls_verify_default() is expected
        assert (ssl_context().verify_mode is ssl.CERT_NONE) is not expected  # verify=None -> the valve
        assert tls_parts().verify is expected
    assert ("SCALO_TLS_VERIFY is deprecated" in caplog.text) is warned


def test_verify_valve_refuses_a_non_bool(clean_tls):
    clean_tls.set("tls", {"verify": "maybe"})
    with pytest.raises(ValueError, match="tls.verify must be true or false"):
        ssl_context()


# --- Escape valve 2: legacy weak floor (tls.allow_weak) -------------------------


def test_default_posture_keeps_floor_and_security_level():
    # The weak valve is opt-in: with it unset, nothing lowers the floor, the ciphers or the security level.
    ctx = ssl_context(COMMERCIAL)
    assert ctx.minimum_version is ssl.TLSVersion.TLSv1_2
    assert ctx.security_level > 0
    assert "SECLEVEL" not in tls_parts(COMMERCIAL).cipher_string
    assert tls_allow_weak() is False


# cascade value, deprecated env value, expected, deprecation warned
WEAK_CASES = [
    (True, None, True, False),
    ("yes", None, True, False),
    (False, "true", False, False),
    (None, "true", True, True),
    (None, "on", True, True),
    (None, "false", False, True),
    (None, None, False, False),
]


@pytest.mark.parametrize(("cascade", "env", "expected", "warned"), WEAK_CASES)
def test_allow_weak_valve(clean_tls, monkeypatch, caplog, cascade, env, expected, warned):
    """tls.allow_weak sets the default, and SCALO_TLS_ALLOW_WEAK still does for one release when it is unset."""
    if cascade is not None:
        clean_tls.set("tls", {"allow_weak": cascade})
    if env is not None:
        monkeypatch.setenv("SCALO_TLS_ALLOW_WEAK", env)
    with caplog.at_level("WARNING", logger="scalo.crypto"):
        assert tls_allow_weak() is expected
        floor = ssl_context().minimum_version
        parts = tls_parts()
    assert (floor is ssl.TLSVersion.TLSv1) is expected
    assert (parts.min_version == "1.0") is expected
    assert ("SECLEVEL=0" in parts.cipher_string) is expected
    assert ("SCALO_TLS_ALLOW_WEAK is deprecated" in caplog.text) is warned


def test_allow_weak_argument_drops_version_floor():
    assert ssl_context(allow_weak=True).minimum_version is ssl.TLSVersion.TLSv1  # 1.0 for the old peer


@pytest.mark.parametrize("profile", [CNSA2, CryptoProfile.HIGHSEC])
def test_cnsa2_refuses_weak_floor(profile):
    # cnsa2 is a deliberate opt-in. An env/arg must not quietly weaken it.
    assert ssl_context(profile, allow_weak=True).minimum_version is ssl.TLSVersion.TLSv1_3
    assert tls_parts(profile, allow_weak=True).min_version == "1.3"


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
def test_http_client_verify_false_warns_as_ssl_context_does(client_class, caplog):
    import scalo.http

    with caplog.at_level("WARNING", logger="scalo.crypto"):
        getattr(scalo.http, client_class)(verify=False)
    assert "verification is DISABLED (HttpClient verify=False)" in caplog.text


def test_http_client_keeps_quiet_with_verification_on(caplog):
    from scalo.http import HttpClient

    with caplog.at_level("WARNING", logger="scalo.crypto"):
        HttpClient()
    assert "DISABLED" not in caplog.text


@pytest.mark.parametrize(("verify", "raised"), [(None, httpx.ConnectError), (False, httpx.HTTPStatusError)])
def test_version_check_uses_the_scalo_tls_posture(clean_tls, https_server, verify, raised):
    from scalo.version_check.checker import VersionCheckConfig, _do_http_check

    url, _ = https_server
    if verify is not None:
        # Only scalo's ssl_context reads this valve, so the handshake gets through to the server's 501.
        clean_tls.set("tls", {"verify": verify})
    config = VersionCheckConfig(product="scalo", current_version="1.0.0", api_url=url, send_instance_id=False)
    with pytest.raises(raised):
        _do_http_check(config)


def test_http_client_verify_false_override(https_server):
    from scalo.http import HttpClient

    url, _ = https_server
    # self-signed server, no CA given: explicit verify=False must be respected
    with HttpClient(verify=False) as client:
        assert client.get(url).status_code == 200


def test_http_client_default_posture_rejects_untrusted(https_server):
    from scalo.http import HttpClient

    url, _ = https_server
    # default posture really verifies: an untrusted self-signed cert is rejected
    # (retries=1 -> fail fast, no stamina backoff).
    with HttpClient(retries=1) as client, pytest.raises(httpx.ConnectError):
        client.get(url)
