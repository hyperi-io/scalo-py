#  Project:   scalo
#  File:      tests/unit/test_kafka_openssl_floor.py
#  Purpose:   The Kafka TLS floor: scalo-rs's file text, the one-floor rule, and the self-test in fresh processes
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The TLS floor librdkafka's OpenSSL takes through ``OPENSSL_CONF``.

OpenSSL reads its config once per process, so every scenario that builds a librdkafka client runs
in a fresh interpreter, the way an app starts. The text and the rules run in this process.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scalo.crypto import CryptoProfile
from scalo.crypto.iana import data_text
from scalo.kafka.config import merge_config
from scalo.kafka.openssl_floor import Floor, config_text

_SRC = Path(__file__).parents[2] / "src"
_PARITY = json.loads(data_text("crypto_profiles_parity.json"))

CNSA2, STRICT = CryptoProfile.CNSA2, CryptoProfile.CNSA2_STRICT
OLD_API = {"name": "old-api", "reason": "the brokers have only TLS 1.2", "versions": "tls12"}


@pytest.mark.parametrize("case", _PARITY["cases"], ids=[c["name"] for c in _PARITY["cases"]])
def test_the_floor_file_is_scalo_rs_byte_for_byte(case):
    """A client-only profile, whose file the fixture leaves null, writes none and builds no floor."""
    profile = CryptoProfile(case["name"])
    if case["config_text"] is None:
        for build in (lambda: config_text(profile), lambda: Floor(profile)):
            with pytest.raises(ValueError, match="is for clients only"):
                build()
        return
    assert config_text(profile) == case["config_text"]


# the floor in place, a later client's, whether the later one is stronger
STRENGTH_CASES = [
    (Floor(CNSA2), Floor(CNSA2), False),
    (Floor(CNSA2), Floor(STRICT), False),
    (Floor(STRICT), Floor(CNSA2), False),
    (Floor(CNSA2, "old-api"), Floor(CNSA2), True),
    (Floor(CNSA2, "old-api"), Floor(STRICT), True),
    (Floor(CNSA2), Floor(CNSA2, "old-api"), False),
    (Floor(CNSA2, "old-api"), Floor(CNSA2, "other"), False),
]


@pytest.mark.parametrize(
    ("held", "later", "stronger"), STRENGTH_CASES, ids=[f"{h}-then-{l}" for h, l, _ in STRENGTH_CASES]
)
def test_only_a_higher_minprotocol_or_other_tls13_suites_is_stronger(held, later, stronger):
    assert later.stronger_than(held) is stronger


@pytest.mark.parametrize(
    ("protocol", "tls", "floor"),
    [
        ("PLAINTEXT", {"profile": "cnsa2"}, None),
        ("SSL", {}, Floor(CNSA2)),
        ("sasl_ssl", {"profile": "cnsa2-strict"}, Floor(STRICT)),
        ("SSL", {"exception": OLD_API}, Floor(CNSA2, "old-api")),
        ("SSL", {"exception": {**OLD_API, "versions": [], "groups": "x25519"}}, Floor(CNSA2)),
    ],
)
def test_a_merged_config_carries_the_floor_its_client_needs(protocol, tls, floor):
    merged = merge_config({"security.protocol": protocol, "tls": tls}, {})
    assert merged.tls_floor == floor
    assert merged.copy().tls_floor == floor


# --- In a fresh process -------------------------------------------------------

_PROBE = r"""
import json, logging, os, socket, ssl, sys, tempfile, threading, time, datetime
from pathlib import Path

records = []
class Keep(logging.Handler):
    def emit(self, record):
        records.append(f"{record.levelname} {record.getMessage()}")
logging.getLogger("scalo.kafka.openssl_floor").addHandler(Keep())
logging.getLogger("scalo.kafka.openssl_floor").setLevel(logging.INFO)

from scalo.crypto import ProfileUnavailableError
from scalo.kafka import KafkaProducer

scenario, first, *later = sys.argv[1:]


def client(profile, protocol="SSL"):
    # "cnsa2+tls12" gives the client a TLS exception that enables TLS 1.2.
    name, _, tls12 = profile.partition("+")
    tls = {"profile": name}
    if tls12:
        tls["exception"] = {"name": "old-api", "reason": "TLS 1.2 brokers", "versions": "tls12"}
    return KafkaProducer({"bootstrap.servers": "127.0.0.1:1", "security.protocol": protocol, "tls": tls})


def python_reaches_an_rsa_tls13_server():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .sign(key, hashes.SHA256()))
    work = Path(tempfile.mkdtemp())
    (work / "c").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (work / "k").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.minimum_version = ssl.TLSVersion.TLSv1_3
    server.load_cert_chain(work / "c", work / "k")
    a, b = socket.socketpair()
    threading.Thread(target=lambda: server.wrap_socket(b, server_side=True).close(), daemon=True).start()
    try:
        with ssl.create_default_context(cafile=work / "c").wrap_socket(a, server_hostname="localhost") as tls:
            return tls.version()
    except ssl.SSLError as e:
        return str(e)


result = {}
if scenario == "plaintext-first":
    client(first, "PLAINTEXT")
started = time.monotonic()
try:
    client(first)
    result["first"] = "built"
except ProfileUnavailableError as e:
    result["first"] = str(e)
result["first_seconds"] = round(time.monotonic() - started, 3)
result["later"] = []
for profile in later:
    try:
        client(profile)
        result["later"].append("built")
    except ProfileUnavailableError as e:
        result["later"].append(str(e))
result["openssl_conf"] = os.environ.get("OPENSSL_CONF")
result["python_rsa_tls13"] = python_reaches_an_rsa_tls13_server()
result["log"] = records
print(json.dumps(result))
"""


def _run(tmp_path: Path, *args: str, openssl_conf: str | None = None) -> dict:
    env = {key: value for key, value in os.environ.items() if key != "OPENSSL_CONF"}
    env["PYTHONPATH"] = str(_SRC)
    env["APP_ENV"] = "test"
    if openssl_conf is not None:
        env["OPENSSL_CONF"] = openssl_conf
    result = subprocess.run(
        [sys.executable, "-c", _PROBE, *args],
        capture_output=True,
        check=False,
        cwd=tmp_path,
        encoding="utf-8",
        env=env,
        errors="replace",
        timeout=120,
    )
    assert result.returncode == 0, f"the probe failed:\n{result.stderr}"
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("profile", ["cnsa2", "cnsa2-strict"])
def test_the_first_tls_client_sets_the_floor_and_python_tls_is_untouched(tmp_path, profile):
    """The self-test passes, the variable is gone again, and Python's own TLS still reaches an RSA server."""
    seen = _run(tmp_path, "floored", profile)
    assert seen["first"] == "built"
    assert seen["openssl_conf"] is None
    assert seen["python_rsa_tls13"] == "TLSv1.3"
    assert f"INFO kafka: OpenSSL TLS floor set to {profile}" in seen["log"]
    assert seen["first_seconds"] < 10


def test_a_plaintext_client_built_first_makes_the_tls_client_fail_closed(tmp_path):
    seen = _run(tmp_path, "plaintext-first", "cnsa2")
    assert "librdkafka agreed" in seen["first"]
    assert "an earlier Kafka client started it before the floor was set" in seen["first"]


TLS12_REFUSED = "tls.exception `old-api` enables TLS 1.2, but the floor file scalo wrote at OPENSSL_CONF"
OLD_API_FLOOR = "cnsa2 with TLS 1.2 (exception `old-api`)"

# first profile, later profiles, whether OPENSSL_CONF names an operator's file, each later client's outcome,
# the one-floor warning logged
ONE_FLOOR_CASES = [
    ("cnsa2", ["cnsa2-strict"], False, ["built"], "this client on cnsa2-strict keeps the first Kafka client's cnsa2"),
    ("cnsa2-strict", ["cnsa2"], False, ["built"], "this client on cnsa2 keeps the first Kafka client's cnsa2-strict"),
    ("cnsa2", ["cnsa2+tls12"], False, [TLS12_REFUSED], None),
    ("cnsa2+tls12", ["cnsa2"], False, ["needs a higher TLS version floor"], None),
    ("cnsa2+tls12", ["cnsa2+tls12"], False, ["built"], None),
    ("cnsa2+tls12", ["cnsa2"], True, ["built"], f"this client on cnsa2 keeps the first Kafka client's {OLD_API_FLOOR}"),
    ("cnsa2", ["cnsa2+tls12"], True, ["built"], f"this client on {OLD_API_FLOOR} keeps the first Kafka client's cnsa2"),
]


@pytest.mark.parametrize(
    ("first", "later", "operator", "outcomes", "warning"),
    ONE_FLOOR_CASES,
    ids=[
        "strict-later",
        "cnsa2-later",
        "tls12-under-written",
        "tls13-after-tls12",
        "tls12-twice",
        "operator-tls13-after-tls12",
        "operator-tls12-later",
    ],
)
def test_one_floor_per_process(tmp_path, first, later, operator, outcomes, warning):
    """A later client needing more is refused where scalo holds the floor, and only warned under an operator's file."""
    openssl_conf = None
    if operator:
        openssl_conf = str(tmp_path / "openssl.cnf")
        Path(openssl_conf).write_text("# the operator's file\n", encoding="utf-8")
    seen = _run(tmp_path, "floored", first, *later, openssl_conf=openssl_conf)
    assert seen["first"] == "built"
    for got, expected in zip(seen["later"], outcomes, strict=True):
        assert expected in got
    warnings = [line for line in seen["log"] if "one TLS floor per process" in line]
    assert warnings == (
        [] if warning is None else [f"WARNING kafka: OpenSSL takes one TLS floor per process, so {warning}"]
    )


# OPENSSL_CONF: unset, an operator's file, or a path scalo writes, then what the TLS 1.2 client gets and logs
@pytest.mark.parametrize(
    ("conf", "first", "log"),
    [
        (
            None,
            "built",
            "WARNING kafka: OPENSSL_CONF is unset and TLS exception `old-api` enables TLS 1.2, so librdkafka's "
            "OpenSSL also takes OpenSSL's TLS 1.3 suites "
            "TLS_AES_256_GCM_SHA384:TLS_CHACHA20_POLY1305_SHA256:TLS_AES_128_GCM_SHA256, where the profile allows "
            "TLS_AES_256_GCM_SHA384",
        ),
        (
            "operator",
            "built",
            "INFO kafka: TLS exception `old-api` enables TLS 1.2, which the operator's OpenSSL config at "
            "OPENSSL_CONF allows or refuses",
        ),
        ("scalo", "kafka: " + TLS12_REFUSED, None),
    ],
    ids=["unset", "operator", "scalo-written"],
)
def test_a_tls12_exception_runs_with_no_floor_file(tmp_path, conf, first, log):
    operator, scalo = tmp_path / "openssl.cnf", tmp_path / "scalo-openssl.cnf"
    operator.write_text("# the operator's file\n", encoding="utf-8")
    openssl_conf = {"operator": str(operator), "scalo": str(scalo)}.get(conf)
    seen = _run(tmp_path, "floored", "cnsa2+tls12", openssl_conf=openssl_conf)
    assert seen["first"].startswith(first)
    assert seen["log"] == ([] if log is None else [log])
    assert not scalo.exists()


_OVERRIDE_PROBE = r'''
import datetime, ipaddress, json, socket, ssl, sys, tempfile, threading
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from scalo.kafka import KafkaProducer

work = Path(tempfile.mkdtemp())
key = ec.generate_private_key(ec.SECP384R1())
name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "broker")])
now = datetime.datetime.now(datetime.UTC)
cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(1).not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .sign(key, hashes.SHA384()))
(work / "c").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
(work / "k").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))


def agreed(groups, client_groups):
    """Return the group a server offering only ``groups`` agreed with a cnsa2 client, or None.

    The client takes ``client_groups`` through a TLS exception, when set.
    """
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.minimum_version = ssl.TLSVersion.TLSv1_3
    server.load_cert_chain(work / "c", work / "k")
    server.set_groups(groups)
    seen = []
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(5)

        def accept():
            conn, _ = listener.accept()
            conn.settimeout(5)
            try:
                with server.wrap_socket(conn, server_side=True) as tls:
                    seen.append(tls.group())
            except (ssl.SSLError, OSError):
                seen.append(None)

        thread = threading.Thread(target=accept, daemon=True)
        thread.start()
        tls = {"profile": "cnsa2", "trust": "bundle", "ca_paths": str(work / "c")}
        if client_groups:
            tls["exception"] = {"name": "x25519", "reason": "an X25519 broker", "groups": client_groups}
        bootstrap = f"127.0.0.1:{listener.getsockname()[1]}"
        producer = KafkaProducer({"bootstrap.servers": bootstrap, "security.protocol": "SSL", "tls": tls})
        thread.join(6)
        del producer
    return seen[0] if seen else "no connection"


KafkaProducer({"bootstrap.servers": "127.0.0.1:1", "security.protocol": "SSL", "tls": {"profile": "cnsa2-strict"}})
print(json.dumps({
    "x25519": agreed("X25519", None),
    "x25519 by exception": agreed("X25519", "x25519"),
    "p384": agreed("secp384r1", None),
}))
'''


def test_a_cnsa2_client_on_a_strict_floor_keeps_its_own_lists(tmp_path):
    """ssl.curves.list and ssl.sigalgs.list override the floor file's, so each client runs its own lists.

    The strict floor file names ML-KEM-1024 and ML-DSA-87 alone, and the cnsa2 client still agrees P-384 on a
    P-384 certificate, and X25519 through its exception.
    """
    env = {key: value for key, value in os.environ.items() if key != "OPENSSL_CONF"}
    env["PYTHONPATH"] = str(_SRC)
    env["APP_ENV"] = "test"
    result = subprocess.run(
        [sys.executable, "-c", _OVERRIDE_PROBE],
        capture_output=True,
        check=False,
        cwd=tmp_path,
        encoding="utf-8",
        env=env,
        errors="replace",
        timeout=120,
    )
    assert result.returncode == 0, f"the probe failed:\n{result.stderr}"
    assert json.loads(result.stdout.strip().splitlines()[-1]) == {
        "x25519": None,
        "x25519 by exception": "x25519",
        "p384": "secp384r1",
    }


def test_an_operators_openssl_conf_is_left_alone(tmp_path):
    operator = tmp_path / "openssl.cnf"
    operator.write_text("# the operator's file\n", encoding="utf-8")
    seen = _run(tmp_path, "floored", "cnsa2", openssl_conf=str(operator))
    assert seen["first"] == "built"
    assert seen["openssl_conf"] == str(operator)
    assert operator.read_text(encoding="utf-8") == "# the operator's file\n"
    assert seen["log"] == [
        f"INFO kafka: OPENSSL_CONF names {operator}, a file scalo did not write, so its TLS floor is the operator's"
    ]


@pytest.mark.parametrize(
    ("existing", "python_rsa_tls13"),
    [(None, "TLSv1.3"), ("scalo's", "SSLV3_ALERT_HANDSHAKE_FAILURE")],
    ids=["missing", "scalo-written"],
)
def test_a_scalo_openssl_conf_is_rewritten_for_the_first_profile(tmp_path, existing, python_rsa_tls13):
    """A floor file there at start holds Python's own OpenSSL too, so its default context refuses an RSA server."""
    path = tmp_path / "scalo-openssl.cnf"
    if existing is not None:
        path.write_text(config_text(STRICT), encoding="utf-8")
    seen = _run(tmp_path, "floored", "cnsa2", openssl_conf=str(path))
    assert seen["first"] == "built"
    assert seen["openssl_conf"] == str(path)
    assert path.read_text(encoding="utf-8") == config_text(CNSA2)
    assert python_rsa_tls13 in seen["python_rsa_tls13"]


def test_an_unwritable_scalo_openssl_conf_fails_closed(tmp_path):
    seen = _run(tmp_path, "floored", "cnsa2", openssl_conf=str(tmp_path / "missing-dir" / "openssl.cnf"))
    assert "kafka: the OpenSSL TLS floor file" in seen["first"]
    assert "could not be written" in seen["first"]
