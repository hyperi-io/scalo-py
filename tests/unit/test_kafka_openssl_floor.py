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
from scalo.kafka.config import merge_config
from scalo.kafka.openssl_floor import Floor, config_text

_SRC = Path(__file__).parents[2] / "src"
_PARITY = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "crypto_profiles_parity.json").read_text(encoding="utf-8")
)
_ROWS = [(case, row) for case in _PARITY["cases"] for row in case["settings"]]

STANDARD, CNSA2, STRICT = CryptoProfile.STANDARD, CryptoProfile.CNSA2, CryptoProfile.CNSA2_STRICT


@pytest.mark.parametrize(("case", "row"), _ROWS, ids=[f"{c['name']}-tls12-{r['allow_tls12']}" for c, r in _ROWS])
def test_the_floor_file_is_scalo_rs_byte_for_byte(case, row):
    assert config_text(CryptoProfile(case["name"]), row["allow_tls12"]) == row["config_text"]


# the floor in place, a later client's, whether the later one is stronger
STRENGTH_CASES = [
    (Floor(STANDARD, False), Floor(STANDARD, False), False),
    (Floor(STANDARD, True), Floor(STANDARD, False), True),
    (Floor(STANDARD, False), Floor(STANDARD, True), False),
    (Floor(STANDARD, True), Floor(CNSA2, False), True),
    (Floor(STANDARD, True), Floor(STRICT, False), True),
    (Floor(STANDARD, False), Floor(CNSA2, False), False),
    (Floor(STANDARD, False), Floor(STRICT, False), False),
    (Floor(CNSA2, False), Floor(STANDARD, False), False),
    (Floor(CNSA2, False), Floor(STANDARD, True), False),
    (Floor(CNSA2, False), Floor(STRICT, False), False),
    (Floor(STRICT, False), Floor(CNSA2, False), False),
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
        ("SSL", {}, Floor(STANDARD, False)),
        ("sasl_ssl", {"profile": "cnsa2-strict"}, Floor(STRICT, False)),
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
    # "standard+tls12" turns TLS 1.2 on for standard in the cascade before this client, plain "standard" off.
    from scalo.config import settings

    name, _, tls12 = profile.partition("+")
    settings.set("tls", {"profiles": {"standard": {"allow_tls12": tls12 == "tls12"}}})
    tls = {"profile": name}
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
    with ssl.create_default_context(cafile=work / "c").wrap_socket(a, server_hostname="localhost") as tls:
        return tls.version()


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


@pytest.mark.parametrize("profile", ["standard", "cnsa2", "cnsa2-strict"])
def test_the_first_tls_client_sets_the_floor_and_python_tls_is_untouched(tmp_path, profile):
    """The self-test passes, the variable is gone again, and Python's own TLS still reaches an RSA server."""
    seen = _run(tmp_path, "floored", profile)
    assert seen["first"] == "built"
    assert seen["openssl_conf"] is None
    assert seen["python_rsa_tls13"] == "TLSv1.3"
    assert f"INFO kafka: OpenSSL TLS floor set to {profile}" in seen["log"]
    assert seen["first_seconds"] < 10


def test_a_plaintext_client_built_first_makes_the_tls_client_fail_closed(tmp_path):
    seen = _run(tmp_path, "plaintext-first", "standard")
    assert "librdkafka agreed" in seen["first"]
    assert "an earlier Kafka client started it before the floor was set" in seen["first"]


# first profile, later profiles, what each later client gets, the warning logged
ONE_FLOOR_CASES = [
    ("standard", ["cnsa2"], False, ["built"], "this client on cnsa2 keeps the first Kafka client's standard"),
    ("cnsa2", ["cnsa2-strict"], False, ["built"], "this client on cnsa2-strict keeps the first Kafka client's cnsa2"),
    (
        "cnsa2",
        ["standard", "cnsa2"],
        False,
        ["built", "built"],
        "this client on standard keeps the first Kafka client's cnsa2",
    ),
    ("standard+tls12", ["standard"], False, ["needs a higher TLS version floor"], None),
    (
        "standard+tls12",
        ["standard"],
        True,
        ["built"],
        "this client on standard keeps the first Kafka client's standard with TLS 1.2",
    ),
]


@pytest.mark.parametrize(
    ("first", "later", "operator", "outcomes", "warning"),
    ONE_FLOOR_CASES,
    ids=["up", "up-strict", "down", "written-needs-more", "operator-needs-more"],
)
def test_one_floor_per_process(tmp_path, first, later, operator, outcomes, warning):
    """A later client needing more is refused where scalo wrote the floor, and only warned under an operator's file."""
    openssl_conf = None
    if operator:
        openssl_conf = str(tmp_path / "openssl.cnf")
        Path(openssl_conf).write_text("# the operator's file\n", encoding="utf-8")
    seen = _run(tmp_path, "floored", first, *later, openssl_conf=openssl_conf)
    assert seen["first"] == "built"
    for got, expected in zip(seen["later"], outcomes, strict=True):
        assert expected in got
    warnings = [line for line in seen["log"] if line.startswith("WARNING")]
    assert warnings == (
        [] if warning is None else [f"WARNING kafka: OpenSSL takes one TLS floor per process, so {warning}"]
    )


_OVERRIDE_PROBE = r'''
import datetime, ipaddress, json, socket, ssl, sys, tempfile, threading
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from scalo.crypto import CryptoProfile, server_ssl_context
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


def agreed(groups):
    """Return the group a standard-profile server offering only ``groups`` agreed with a cnsa2 client, or None."""
    server = server_ssl_context(CryptoProfile.STANDARD, cert_file=work / "c", key_file=work / "k")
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
        bootstrap = f"127.0.0.1:{listener.getsockname()[1]}"
        producer = KafkaProducer({"bootstrap.servers": bootstrap, "security.protocol": "SSL", "tls": tls})
        thread.join(6)
        del producer
    return seen[0] if seen else "no connection"


KafkaProducer({"bootstrap.servers": "127.0.0.1:1", "security.protocol": "SSL", "tls": {"profile": "standard"}})
print(json.dumps({"x25519": agreed(sys.argv[1]), "mlkem1024": agreed(sys.argv[2])}))
'''


def test_a_cnsa2_client_on_a_standard_floor_keeps_its_own_groups(tmp_path):
    """ssl.curves.list overrides the floor file's groups, so the cnsa2 client refuses X25519 and agrees ML-KEM-1024."""
    env = {key: value for key, value in os.environ.items() if key != "OPENSSL_CONF"}
    env["PYTHONPATH"] = str(_SRC)
    env["APP_ENV"] = "test"
    result = subprocess.run(
        [sys.executable, "-c", _OVERRIDE_PROBE, "X25519", "MLKEM1024"],
        capture_output=True,
        check=False,
        cwd=tmp_path,
        encoding="utf-8",
        env=env,
        errors="replace",
        timeout=120,
    )
    assert result.returncode == 0, f"the probe failed:\n{result.stderr}"
    assert json.loads(result.stdout.strip().splitlines()[-1]) == {"x25519": None, "mlkem1024": "MLKEM1024"}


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


@pytest.mark.parametrize("existing", [None, "scalo's"], ids=["missing", "scalo-written"])
def test_a_scalo_openssl_conf_is_rewritten_for_the_first_profile(tmp_path, existing):
    path = tmp_path / "scalo-openssl.cnf"
    if existing is not None:
        path.write_text(config_text(STANDARD, True), encoding="utf-8")
    seen = _run(tmp_path, "floored", "cnsa2", openssl_conf=str(path))
    assert seen["first"] == "built"
    assert seen["openssl_conf"] == str(path)
    assert path.read_text(encoding="utf-8") == config_text(CNSA2, False)


def test_an_unwritable_scalo_openssl_conf_fails_closed(tmp_path):
    seen = _run(tmp_path, "floored", "standard", openssl_conf=str(tmp_path / "missing-dir" / "openssl.cnf"))
    assert "kafka: the OpenSSL TLS floor file" in seen["first"]
    assert "could not be written" in seen["first"]
