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
from scalo.kafka.openssl_floor import (
    Floor,
    Offer,
    admission,
    config_text,
    parse_client_hello,
    probe_refusal,
)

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
import contextlib, json, logging, os, socket, ssl, sys, tempfile, threading, datetime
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
    folder = tempfile.TemporaryDirectory()
    work = Path(folder.name)
    (work / "c").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (work / "k").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.minimum_version = ssl.TLSVersion.TLSv1_3
    server.load_cert_chain(work / "c", work / "k")
    a, b = socket.socketpair()
    a.settimeout(10)
    b.settimeout(10)

    def serve():
        # The client returns the failure. A traceback still printing at exit aborts the interpreter.
        with contextlib.suppress(OSError):
            server.wrap_socket(b, server_side=True).close()

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        with ssl.create_default_context(cafile=work / "c").wrap_socket(a, server_hostname="localhost") as tls:
            return tls.version()
    except ssl.SSLError as e:
        return str(e)
    finally:
        a.close()
        thread.join()


result = {}
if scenario == "plaintext-first":
    client(first, "PLAINTEXT")
gettempdir = tempfile.gettempdir
if scenario == "no-temp":
    def none():
        raise FileNotFoundError("No usable temporary directory found")
    tempfile.gettempdir = none
if scenario == "full":
    import resource
    # tempfile picks its directory by writing to it, so it picks before the limit.
    gettempdir()
    size, most = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, most))
try:
    client(first)
    result["first"] = "built"
except ProfileUnavailableError as e:
    result["first"] = str(e)
tempfile.gettempdir = gettempdir
if scenario == "full":
    resource.setrlimit(resource.RLIMIT_FSIZE, (size, most))
result["left"] = [path.name for path in Path(gettempdir()).glob("scalo-openssl-*")]
if named := os.environ.get("OPENSSL_CONF"):
    result["left"] += [path.name for path in Path(named).parent.glob("*") if path.name != Path(named).name]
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
    # Its own, so a floor file another process holds is never seen as left behind.
    temp = tmp_path / "temp"
    temp.mkdir()
    env["TMPDIR"] = str(temp)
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


# An operator's OpenSSL config holding cnsa2's floor, which a file scalo didn't write must do itself.
OPERATOR_TEXT = "# the operator's file\n" + config_text(CNSA2).partition("\n")[2]


def _operator_file(tmp_path: Path, mode: int = 0o600, text: str = OPERATOR_TEXT) -> Path:
    """An OpenSSL config of the operator's, closed to group and others unless ``mode`` opens it."""
    path = tmp_path / "openssl.cnf"
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


@pytest.mark.parametrize("profile", ["cnsa2", "cnsa2-strict"])
def test_the_first_tls_client_sets_the_floor_and_python_tls_is_untouched(tmp_path, profile):
    """The self-test passes, the variable is gone again, and Python's own TLS still reaches an RSA server."""
    seen = _run(tmp_path, "floored", profile)
    assert seen["left"] == []
    assert seen["first"] == "built"
    assert seen["openssl_conf"] is None
    assert seen["python_rsa_tls13"] == "TLSv1.3"
    assert f"INFO kafka: OpenSSL TLS floor set to {profile}" in seen["log"]


def test_a_plaintext_client_built_first_makes_the_tls_client_fail_closed(tmp_path):
    seen = _run(tmp_path, "plaintext-first", "cnsa2")
    assert seen["first"].startswith("kafka: librdkafka's OpenSSL offers TLS 1.3 suites ")
    assert seen["first"].endswith("OpenSSL started before scalo wrote the floor file at OPENSSL_CONF: " + PY_STARTED)


TLS12_REFUSED = "tls.exception `old-api` enables TLS 1.2, but the floor file scalo wrote at OPENSSL_CONF"
OLD_API_FLOOR = "cnsa2 with TLS 1.2 (exception `old-api`)"

# first profile, later profiles, whether OPENSSL_CONF names an operator's file, each later client's outcome,
# the one-floor warning logged
ONE_FLOOR_CASES = [
    ("cnsa2", ["cnsa2-strict"], False, ["built"], "this client on cnsa2-strict keeps the first Kafka client's cnsa2"),
    ("cnsa2-strict", ["cnsa2"], False, ["built"], "this client on cnsa2 keeps the first Kafka client's cnsa2-strict"),
    ("cnsa2", ["cnsa2+tls12"], False, [TLS12_REFUSED], None),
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
        "operator-tls13-after-tls12",
        "operator-tls12-later",
    ],
)
def test_one_floor_per_process(tmp_path, first, later, operator, outcomes, warning):
    """A later client needing more is refused where scalo holds the floor, and only warned under an operator's file."""
    openssl_conf = str(_operator_file(tmp_path)) if operator else None
    seen = _run(tmp_path, "floored", first, *later, openssl_conf=openssl_conf)
    assert seen["first"] == "built"
    for got, expected in zip(seen["later"], outcomes, strict=True):
        assert expected in got
    warnings = [line for line in seen["log"] if "one TLS floor per process" in line]
    assert warnings == (
        [] if warning is None else [f"WARNING kafka: OpenSSL takes one TLS floor per process, so {warning}"]
    )


_ADMISSION = _PARITY["kafka_floor_admission"]


@pytest.mark.parametrize(
    "row", _ADMISSION, ids=[f"{r['floor']}-{'tls12' if r['tls12'] else 'tls13'}" for r in _ADMISSION]
)
def test_each_openssl_conf_admits_a_client_as_scalo_rs_does(tmp_path, row):
    """scalo-rs's admission table, but unset admits a client with no TLS 1.2 exception.

    There scalo writes a floor file of its own and removes it, where scalo-rs needs ``set_openssl_conf``
    in ``main``. A file scalo can't use is a group-writable one here.
    """
    written = tmp_path / "scalo-openssl.cnf"
    openssl_conf = {
        "unset": None,
        "written": str(written),
        "operator": str(_operator_file(tmp_path)) if row["floor"] == "operator" else None,
        "failed": str(_operator_file(tmp_path, 0o666)) if row["floor"] == "failed" else None,
    }[row["floor"]]
    seen = _run(tmp_path, "floored", "cnsa2+tls12" if row["tls12"] else "cnsa2", openssl_conf=openssl_conf)
    refusal = None if row["floor"] == "unset" and not row["tls12"] else row["refusal"]
    if refusal is None:
        assert seen["first"] == "built"
        return
    head, _, tail = refusal.replace("<exception>", "old-api").partition("<why>")
    assert seen["first"].startswith(head)
    assert seen["first"].endswith(tail)
    if tail:
        assert "with mode 666, where it must be owned by uid" in seen["first"]
    assert not written.exists()


_OVERRIDE_PROBE = r'''
import datetime, ipaddress, json, socket, ssl, sys, tempfile, threading
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from scalo.kafka import KafkaProducer

folder = tempfile.TemporaryDirectory()
work = Path(folder.name)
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
    operator = _operator_file(tmp_path)
    seen = _run(tmp_path, "floored", "cnsa2", openssl_conf=str(operator))
    assert seen["first"] == "built"
    assert seen["openssl_conf"] == str(operator)
    assert operator.read_text(encoding="utf-8") == OPERATOR_TEXT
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
    assert seen["first"].startswith("kafka: OPENSSL_CONF names a TLS floor file scalo can't use (")
    assert "No such file or directory" in seen["first"]


_NEEDS_FILE_SIZE_LIMIT = pytest.mark.skipif(sys.platform == "win32", reason="Windows has no file size limit")


@pytest.mark.parametrize(
    ("scenario", "why"),
    [
        ("no-temp", "No usable temporary directory found"),
        pytest.param("full", "[Errno 27] File too large", marks=_NEEDS_FILE_SIZE_LIMIT),
    ],
)
def test_a_temp_directory_that_cant_take_the_floor_refuses_that_client_only(tmp_path, scenario, why):
    """The next client tries again, so a temp directory that comes back needs no restart."""
    seen = _run(tmp_path, scenario, "cnsa2", "cnsa2")
    assert seen["first"].startswith(f"kafka: scalo can't write a TLS floor file ({why})")
    assert seen["first"].endswith("point OPENSSL_CONF at a path scalo can write, or at an OpenSSL config of your own")
    assert seen["left"] == []
    assert seen["later"] == ["built"]
    assert seen["openssl_conf"] is None


@_NEEDS_FILE_SIZE_LIMIT
def test_a_full_disk_at_openssl_conf_refuses_that_client_only(tmp_path):
    path = tmp_path / "floor" / "openssl.cnf"
    path.parent.mkdir()
    seen = _run(tmp_path, "full", "cnsa2", "cnsa2", openssl_conf=str(path))
    assert seen["first"].startswith(f"kafka: OPENSSL_CONF names a TLS floor file scalo can't use ({path}: [Errno 27]")
    assert seen["left"] == []
    assert seen["later"] == ["built"]
    assert path.read_text(encoding="utf-8") == config_text(CNSA2)


_WRITER = """
import sys
from pathlib import Path
from scalo.crypto import CryptoProfile
from scalo.kafka.openssl_floor import _write_whole, config_text
text = config_text(CryptoProfile.CNSA2)
print("ready", flush=True)
sys.stdin.readline()
for _ in range(300):
    _write_whole(Path(sys.argv[1]), text)
"""


def test_processes_sharing_openssl_conf_write_it_together(tmp_path):
    """Each write lands, and a reader never sees part of the file."""
    # The longest name a file can have, which leaves a staged name no room to add to it.
    path = tmp_path / f"{'o' * 251}.cnf"
    text = config_text(CNSA2)
    path.write_text(text, encoding="utf-8")
    command = [sys.executable, "-c", _WRITER, str(path)]
    env = {**os.environ, "PYTHONPATH": str(_SRC)}
    pipe = subprocess.PIPE
    writers = [
        subprocess.Popen(command, encoding="utf-8", env=env, stdin=pipe, stdout=pipe, stderr=pipe) for _ in range(4)
    ]
    try:
        for writer in writers:
            assert writer.stdout is not None
            assert writer.stdout.readline() == "ready\n"
        for writer in writers:
            assert writer.stdin is not None
            writer.stdin.write("\n")
            writer.stdin.flush()
        read = {text}
        while any(writer.poll() is None for writer in writers):
            read.add(path.read_text(encoding="utf-8"))
        assert [writer.communicate()[1] for writer in writers] == [""] * 4
    finally:
        for writer in writers:
            writer.kill()
            writer.communicate()
    assert read == {text}
    assert list(tmp_path.iterdir()) == [path]


# what the operator's file holds, the client's profile, the outcome or None for built, the TLS 1.2 line logged
OPERATOR_PROBE_CASES = [
    ("empty", "cnsa2", "kafka: librdkafka's OpenSSL offers TLS 1.3 suites ", None),
    ("tls12", "cnsa2", "kafka: librdkafka's OpenSSL offers TLS 1.2, which profile cnsa2 takes only with", None),
    ("tls12", "cnsa2+tls12", None, "INFO kafka: TLS exception `old-api` enables TLS 1.2, which librdkafka offers"),
    ("tls13", "cnsa2+tls12", None, "WARNING kafka: TLS exception `old-api` enables TLS 1.2, but librdkafka doesn't"),
]
OPERATOR_TEXTS = {
    "empty": "# the operator's file\n",
    "tls12": OPERATOR_TEXT.replace("MinProtocol = TLSv1.3", "MinProtocol = TLSv1.2"),
    "tls13": OPERATOR_TEXT,
}


@pytest.mark.parametrize(
    ("held", "profile", "refusal", "logged"),
    OPERATOR_PROBE_CASES,
    ids=[f"{held}-{profile}" for held, profile, _, _ in OPERATOR_PROBE_CASES],
)
def test_the_probe_holds_an_operators_file_to_the_floor(tmp_path, held, profile, refusal, logged):
    """OpenSSL's own TLS 1.3 suites, or TLS 1.2 for a client with no exception, refuse; a missing TLS 1.2 warns."""
    operator = _operator_file(tmp_path, text=OPERATOR_TEXTS[held])
    seen = _run(tmp_path, "floored", profile, openssl_conf=str(operator))
    if refusal is None:
        assert seen["first"] == "built"
    else:
        assert seen["first"].startswith(refusal)
    exception_lines = [line for line in seen["log"] if "enables TLS 1.2" in line]
    assert [line.startswith(logged) for line in exception_lines] == ([] if logged is None else [True])


def _client_hello(*, legacy=0x0303, suites=(0x1302,), versions=(0x0304,), extensions=None):
    """A ClientHello record offering ``suites`` and, in supported_versions, ``versions``."""
    listed = b"".join(v.to_bytes(2) for v in versions)
    supported = (43).to_bytes(2) + (len(listed) + 1).to_bytes(2) + bytes([len(listed)]) + listed
    ext = supported if extensions is None else extensions
    codes = b"".join(c.to_bytes(2) for c in suites)
    body = (
        legacy.to_bytes(2)
        + bytes(32)
        + b"\x00"
        + len(codes).to_bytes(2)
        + codes
        + b"\x01\x00"
        + len(ext).to_bytes(2)
        + ext
    )
    handshake = b"\x01" + len(body).to_bytes(3) + body
    return b"\x16\x03\x01" + len(handshake).to_bytes(2) + handshake


# the ClientHello, what it offers: (TLS 1.2, TLS 1.3 suites)
HELLO_CASES = [
    ("tls13 only", _client_hello(), (False, ("TLS_AES_256_GCM_SHA384",))),
    (
        "tls12 offered",
        _client_hello(suites=(0x1302, 0x1301, 0xC02C), versions=(0x0304, 0x0303)),
        (True, ("TLS_AES_256_GCM_SHA384", "TLS_AES_128_GCM_SHA256")),
    ),
    (
        "ccm",
        _client_hello(suites=(0x1302, 0x1304, 0x1305)),
        (False, ("TLS_AES_256_GCM_SHA384", "TLS_AES_128_CCM_SHA256", "TLS_AES_128_CCM_8_SHA256")),
    ),
    ("grease is no version", _client_hello(versions=(0x3A3A, 0x0304)), (False, ("TLS_AES_256_GCM_SHA384",))),
    ("no supported_versions", _client_hello(extensions=b""), (True, ("TLS_AES_256_GCM_SHA384",))),
]


@pytest.mark.parametrize(("hello", "offer"), [c[1:] for c in HELLO_CASES], ids=[c[0] for c in HELLO_CASES])
def test_a_client_hello_parses_to_what_it_offers(hello, offer):
    parsed = parse_client_hello(hello)
    assert parsed is not None
    assert (parsed.tls12, parsed.tls13) == offer
    for cut in (0, 3, 5, len(hello) - 1):
        assert parse_client_hello(hello[:cut]) is None


def test_a_client_hello_split_over_two_records_parses():
    hello = _client_hello()
    handshake = hello[5:]
    split = b"".join(b"\x16\x03\x03" + len(part).to_bytes(2) + part for part in (handshake[:10], handshake[10:]))
    assert parse_client_hello(split) == Offer(tls12=False, tls13=("TLS_AES_256_GCM_SHA384",))


@pytest.mark.parametrize(
    ("data", "error"),
    [
        (b"\x17\x03\x03\x00\x01\x00", "TLS record type 0x17 is not a handshake"),
        (b"\x16\x03\x03\x00\x04\x02\x00\x00\x00", "handshake type 2 is not a ClientHello"),
        (b"\x16\x03\x03\x00\x06\x01\x00\x00\x02\x03\x03", "the ClientHello ends inside a field"),
    ],
    ids=["not a handshake", "a ServerHello", "truncated body"],
)
def test_bytes_that_are_no_client_hello_raise(data, error):
    with pytest.raises(ValueError, match=error):
        parse_client_hello(data)


_PROBE_ADMISSION = _PARITY["kafka_probe_admission"]
OPERATOR_CONF = "/etc/kafka/openssl.cnf"
# scalo-rs's fix for a floor file read too late names its own setup calls.
RS_STARTED = (
    "build Kafka clients after config::setup, or call scalo::transport::kafka::set_openssl_conf first thing in main"
)
PY_STARTED = "build Kafka TLS clients before any other Kafka client"


def _probe_id(row: dict) -> str:
    offered = row["offered"]
    read = "none" if offered is None else f"{'tls12+' if offered['tls12'] else ''}{len(offered['tls13'])}-suites"
    return f"{row['floor']}-{'tls12' if row['tls12'] else 'tls13'}-{read}"


@pytest.mark.parametrize("row", _PROBE_ADMISSION, ids=[_probe_id(r) for r in _PROBE_ADMISSION])
def test_each_probe_reading_admits_a_client_as_scalo_rs_does(row):
    """scalo-rs's probe table byte for byte, but for the fix that names its setup calls."""
    floor = Floor(CNSA2, "old-api" if row["tls12"] else None)
    operator = OPERATOR_CONF if row["floor"] == "operator" else None
    offered = row["offered"]
    if offered is None:
        offer = probe_refusal(Floor(CNSA2), "timed out")
    else:
        offer = Offer(offered["tls12"], tuple(offered["tls13"]))
    refusal = row["refusal"]
    if refusal is not None:
        refusal = refusal.replace("<exception>", "old-api").replace("<path>", OPERATOR_CONF)
        refusal = refusal.replace("<why>", "timed out").replace(RS_STARTED, PY_STARTED)
    assert admission(offer, floor, operator=operator) == refusal


# what the probe read, the client's floor, the operator's file or None, the refusal or None
ADMISSION_CASES = [
    (
        Offer(False, ("TLS_AES_256_GCM_SHA384", "TLS_AES_128_CCM_SHA256")),
        Floor(CNSA2),
        OPERATOR_CONF,
        "kafka: librdkafka's OpenSSL offers TLS 1.3 suites TLS_AES_128_CCM_SHA256, where profile cnsa2 allows "
        f"TLS_AES_256_GCM_SHA384: set Ciphersuites = TLS_AES_256_GCM_SHA384 in the OpenSSL config at {OPERATOR_CONF}",
    ),
    (
        Offer(True, ("TLS_AES_256_GCM_SHA384",)),
        Floor(STRICT),
        None,
        "kafka: librdkafka's OpenSSL offers TLS 1.2, which profile cnsa2-strict takes only with a tls.exception "
        f"enabling it: OpenSSL started before scalo wrote the floor file at OPENSSL_CONF: {PY_STARTED}",
    ),
    (Offer(False, ()), Floor(CNSA2), None, None),
]


@pytest.mark.parametrize(("offer", "floor", "operator", "refusal"), ADMISSION_CASES, ids=["ccm", "strict", "no-suites"])
def test_admission_refuses_what_the_floor_should_have_held(offer, floor, operator, refusal):
    assert admission(offer, floor, operator=operator) == refusal
