# Project:   scalo
# File:      src/scalo/kafka/openssl_floor.py
# Purpose:   The TLS floor for librdkafka's OpenSSL, set through a scoped OPENSSL_CONF
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""The TLS floor for librdkafka's OpenSSL, set through ``OPENSSL_CONF`` as scalo-rs sets it.

librdkafka has no property for a TLS version or the TLS 1.3 suites, so a profile's floor reaches
its OpenSSL through the config file ``OPENSSL_CONF`` names, with the cnsa2 profiles' groups and
signature algorithms beside it. The confluent-kafka wheel bundles its own OpenSSL, which reads that
file once, when the process builds its first librdkafka client.

Python's own OpenSSL reads the same variable at its own start. So before the first Kafka TLS client
scalo makes sure Python's OpenSSL has started, writes the floor file, points ``OPENSSL_CONF`` at it,
and builds the client. A self-test then checks that librdkafka refuses a TLS 1.2 server and a TLS
1.3 server offering only AES-128-GCM, and fails closed with :class:`ProfileUnavailableError` if it
doesn't. An ``OPENSSL_CONF`` the environment already sets is handled as scalo-rs handles it.

A TLS exception that enables TLS 1.2 loads only under an operator's OpenSSL config at
``OPENSSL_CONF``, which sets the TLS 1.3 suites for every Kafka client in the process. An operator's
file must be owned by this user or root, and so must the directory it sits in, with neither writable
by group or others (a sticky directory excepted). Anything else there fails every Kafka TLS client.
"""

import datetime
import ipaddress
import logging
import os
import socket
import ssl
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scalo.crypto import CryptoProfile, ProfileUnavailableError, server_ssl_context

logger = logging.getLogger(__name__)

# The first line of every file scalo writes, which marks it as scalo's.
FIRST_LINE = "# scalo: the TLS floor and TLS 1.3 suites for Kafka clients, rewritten at start"

# How long the self-test waits for each loopback handshake.
_SELF_TEST_SECONDS = 2.0


def config_text(profile: CryptoProfile) -> str:
    """Return the OpenSSL config setting ``profile``'s floor, scalo-rs's file byte for byte.

    An exception never changes it: each client widens its own lists.

    Args:
        profile: The profile.

    Returns:
        The file's text.

    Raises:
        ValueError: A client-only profile.
    """
    lists = profile.for_server().openssl_lists()
    return (
        f"{FIRST_LINE}\n"
        "openssl_conf = scalo_openssl\n\n"
        "[scalo_openssl]\n"
        "ssl_conf = scalo_ssl\n\n"
        "[scalo_ssl]\n"
        "system_default = scalo_tls\n\n"
        "[scalo_tls]\n"
        f"MinProtocol = {lists.min_protocol}\n"
        f"Ciphersuites = {lists.tls13_ciphersuites}\n"
        f"Groups = {lists.groups}\n"
        f"SignatureAlgorithms = {lists.sigalgs}\n"
    )


# OpenSSL's TLS 1.3 suites when no config sets them.
_OPENSSL_TLS13_DEFAULT = "TLS_AES_256_GCM_SHA384:TLS_CHACHA20_POLY1305_SHA256:TLS_AES_128_GCM_SHA256"


@dataclass(frozen=True, slots=True)
class Floor:
    """A TLS floor a Kafka client asks for.

    Attributes:
        profile: The profile.
        tls12: The name of the client's TLS exception when it enables TLS 1.2, which loads only
            under an operator's file, else None.

    Raises:
        ValueError: A client-only profile.
    """

    profile: CryptoProfile
    tls12: str | None = None

    def __post_init__(self) -> None:
        self.profile.for_server()

    def stronger_than(self, other: Floor) -> bool:
        """Return whether this floor raises ``other``'s MinProtocol or changes its TLS 1.3 Ciphersuites.

        Groups and signature algorithms don't count: each client sets its own in ``ssl.curves.list`` and
        ``ssl.sigalgs.list``, which override the file's.
        """
        raises_min = self.tls12 is None and other.tls12 is not None
        mine, theirs = self.profile.openssl_lists(), other.profile.openssl_lists()
        return raises_min or mine.tls13_ciphersuites != theirs.tls13_ciphersuites

    def __str__(self) -> str:
        return self.profile.value + (f" with TLS 1.2 (exception `{self.tls12}`)" if self.tls12 else "")


# The floor the process's first Kafka TLS client set, or None before it, with the lock that orders them.
_held: Floor | None = None
_held_lock = threading.Lock()

# Whether scalo holds the held floor, so a later client needing more can be refused.
_written = False


def build_client[T](factory: Callable[[Any], T], config: dict[str, Any]) -> T:
    """Build a librdkafka client from ``config``, setting the TLS floor first when it runs TLS.

    Args:
        factory: A confluent-kafka client class, such as ``Producer``.
        config: A config from :func:`scalo.kafka.config.merge_config`.

    Returns:
        The client.

    Raises:
        ProfileUnavailableError: The floor can't be set, librdkafka ignored it, a client asks for a
            stronger floor than the process holds, or a client enables TLS 1.2 under a floor scalo wrote.
    """
    floor = getattr(config, "tls_floor", None)
    if floor is not None:
        apply(floor)
    return factory(config)


def apply(floor: Floor) -> None:
    """Set ``floor`` for librdkafka's OpenSSL, once per process.

    A later client whose floor raises neither MinProtocol nor changes the TLS 1.3 Ciphersuites keeps the
    first one, with a warning when it differs, as in scalo-rs. Under an operator's ``OPENSSL_CONF``
    scalo doesn't know the floor, so a later client needing more only warns too.

    Raises:
        ProfileUnavailableError: See :func:`build_client`.
    """
    global _held, _written
    with _held_lock:
        if _held is None:
            _written = _set_first(floor)
            _held = floor
            return
        held, written = _held, _written
    if written and floor.tls12:
        raise _tls12_refused(floor.tls12)
    if written and floor.stronger_than(held):
        raise ProfileUnavailableError(
            f"kafka: this client's TLS profile {floor} needs a higher TLS version floor or other TLS 1.3 suites than "
            f"the {held} the process's first Kafka TLS client set, and OpenSSL takes one floor per process: "
            "build that client first"
        )
    if floor != held:
        logger.warning(
            "kafka: OpenSSL takes one TLS floor per process, so this client on %s keeps the first Kafka client's %s",
            floor,
            held,
        )


def _tls12_refused(exception: str) -> ProfileUnavailableError:
    """The error for a client whose exception enables TLS 1.2 under a floor scalo writes."""
    return ProfileUnavailableError(
        f"kafka: tls.exception `{exception}` enables TLS 1.2, but the floor file scalo wrote at OPENSSL_CONF holds "
        "every Kafka client in the process to TLS 1.3: point OPENSSL_CONF at an OpenSSL config of your own, which "
        "scalo leaves alone"
    )


def _tls12_unset(floor: Floor, exception: str) -> ProfileUnavailableError:
    """The error for a client whose exception enables TLS 1.2 with no ``OPENSSL_CONF`` to set the TLS 1.3 suites."""
    return ProfileUnavailableError(
        f"kafka: tls.exception `{exception}` enables TLS 1.2, but OPENSSL_CONF is unset, so librdkafka's OpenSSL "
        f"would also take OpenSSL's TLS 1.3 suites {_OPENSSL_TLS13_DEFAULT}, where the profile allows "
        f"{floor.profile.openssl_lists().tls13_ciphersuites}: point OPENSSL_CONF at an OpenSSL config of your own, "
        "which sets the TLS 1.3 suites"
    )


def _unusable(floor: Floor, why: str) -> ProfileUnavailableError:
    """The error for every client while ``OPENSSL_CONF`` names a file scalo can't use."""
    return ProfileUnavailableError(
        f"kafka: OPENSSL_CONF names a TLS floor file scalo can't use ({why}), so librdkafka's OpenSSL would run "
        f"without profile {floor.profile.value}'s floor: point OPENSSL_CONF at a path scalo can write, or at an "
        "OpenSSL config of your own"
    )


def _is_ours(path: Path) -> bool:
    """Return whether ``path`` is free for scalo to write: missing, or scalo's.

    Raises:
        OSError: The file can't be read.
        UnicodeDecodeError: The file isn't UTF-8.
    """
    try:
        with path.open(encoding="utf-8") as text:
            return text.readline().rstrip("\n") == FIRST_LINE
    except FileNotFoundError:
        return True


def _untrusted(what: str, info: os.stat_result, me: int) -> str | None:
    """Why ``info`` lets a user other than ``me`` or root change the operator's file, or None.

    ``what`` is ``file``, ``link`` (whose own mode never matters) or ``directory`` (open only when
    writable by group or others and not sticky).
    """
    mode = stat.S_IMODE(info.st_mode)
    writable = mode & 0o022 != 0
    closed, rule = {
        "file": (not writable, "not writable by group or others"),
        "link": (True, "whatever its mode"),
        "directory": (not writable or mode & stat.S_ISVTX != 0, "not writable by group or others unless sticky"),
    }[what]
    if closed and info.st_uid in (me, 0):
        return None
    return f"the {what} is owned by uid {info.st_uid} with mode {mode:o}, where it must be owned by uid {me} or root, {rule}"


def _foreign(path: Path) -> str | None:
    """Why the file at ``path`` isn't an operator's, or None when it is.

    It is when this process's user or root owns the file, any link to it and the directories both
    sit in, and no one else can change any of them. Without POSIX file modes any file is the operator's.
    """
    if os.name != "posix":
        return None
    me = os.geteuid()
    try:
        named = path.lstat()
        if stat.S_ISLNK(named.st_mode) and (why := _untrusted("link", named, me)):
            return why
        target = path.resolve(strict=True)
        if why := _untrusted("file", target.stat(), me):
            return f"{target}: {why}"
        for directory in dict.fromkeys((path.parent, target.parent)):
            if why := _untrusted("directory", directory.stat(), me):
                return f"{directory}: {why}"
    except OSError as e:
        return str(e)
    return None


def _write_whole(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` in one rename, so OpenSSL never reads half of it."""
    staged = path.with_name(f"{path.name}.staged")
    staged.write_text(text, encoding="utf-8", newline="\n")
    staged.replace(path)


def _set_first(floor: Floor) -> bool:
    """Point librdkafka's OpenSSL at ``floor`` before its first client, and prove it took.

    With ``OPENSSL_CONF`` unset or empty scalo writes the floor to a file of its own for the
    first client and removes it again, where scalo-rs refuses the client.

    Returns:
        Whether scalo holds the floor, False where ``OPENSSL_CONF`` names an operator's file.

    Raises:
        ProfileUnavailableError: See :func:`build_client`, a TLS 1.2 exception anywhere but under an
            operator's file, or a file at ``OPENSSL_CONF`` scalo can't use.
    """
    # Python's OpenSSL reads OPENSSL_CONF once, at its first context, so it starts before the variable changes.
    ssl.create_default_context()
    named = os.environ.get("OPENSSL_CONF", "")
    if not named.strip():
        if floor.tls12:
            raise _tls12_unset(floor, floor.tls12)
    else:
        try:
            ours = _is_ours(Path(named))
        except (OSError, UnicodeDecodeError) as e:
            raise _unusable(floor, f"{named}: {e}") from e
        if not ours:
            if why := _foreign(Path(named)):
                raise _unusable(floor, f"{named}: {why}")
            if floor.tls12:
                logger.info(
                    "kafka: TLS exception `%s` enables TLS 1.2, which the operator's OpenSSL config at OPENSSL_CONF "
                    "allows or refuses",
                    floor.tls12,
                )
            else:
                logger.info(
                    "kafka: OPENSSL_CONF names %s, a file scalo did not write, so its TLS floor is the operator's",
                    named,
                )
            return False
        if floor.tls12:
            raise _tls12_refused(floor.tls12)
    text = config_text(floor.profile)
    if named.strip():
        try:
            _write_whole(Path(named), text)
        except OSError as e:
            raise _unusable(floor, f"{named}: {e}") from e
        _self_test(floor)
        logger.info("kafka: OpenSSL TLS floor set to %s in %s", floor, named)
        return True
    handle, written = tempfile.mkstemp(prefix="scalo-openssl-", suffix=".cnf")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as out:
            out.write(text)
        os.environ["OPENSSL_CONF"] = written
        try:
            _self_test(floor)
        finally:
            # librdkafka's OpenSSL has read the file, so child processes need neither it nor the variable.
            del os.environ["OPENSSL_CONF"]
    finally:
        Path(written).unlink(missing_ok=True)
    logger.info("kafka: OpenSSL TLS floor set to %s", floor)
    return True


@dataclass(slots=True)
class _Outcome:
    """What one loopback server saw of the self-test client's handshake."""

    version: str | None = None
    failed: bool = False


def _certificate(directory: Path, profile: CryptoProfile) -> tuple[str, str]:
    """Write a throwaway certificate for 127.0.0.1 the profile accepts, returning (cert, key) paths."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, mldsa
    from cryptography.x509.oid import NameOID

    strict = profile is CryptoProfile.CNSA2_STRICT
    key = mldsa.MLDSA87PrivateKey.generate() if strict else ec.generate_private_key(ec.SECP384R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "scalo Kafka TLS floor self-test")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .sign(key, None if strict else hashes.SHA384())
    )
    cert_file, key_file = directory / "cert", directory / "key"
    cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return str(cert_file), str(key_file)


class _Quiet:
    """A librdkafka logger that drops the self-test's expected connection failures."""

    def log(self, *_args: object) -> None:
        return None


def _handshake(server: ssl.SSLContext, client_config: Mapping[str, Any]) -> _Outcome:
    """Run one librdkafka client against a loopback server on ``server``, returning what the server saw."""
    from confluent_kafka import Producer

    outcome = _Outcome()
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(_SELF_TEST_SECONDS)

        def accept() -> None:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            conn.settimeout(_SELF_TEST_SECONDS)
            try:
                with server.wrap_socket(conn, server_side=True) as tls:
                    outcome.version = tls.version()
            except ssl.SSLError, OSError:
                outcome.failed = True

        thread = threading.Thread(target=accept, name="scalo-kafka-tls-self-test", daemon=True)
        thread.start()
        port = listener.getsockname()[1]
        producer = Producer({**client_config, "bootstrap.servers": f"127.0.0.1:{port}", "logger": _Quiet()})
        thread.join(_SELF_TEST_SECONDS + 0.5)
        del producer
    return outcome


def _self_test(floor: Floor) -> None:
    """Check that librdkafka refuses what ``floor`` refuses, against loopback servers.

    Raises:
        ProfileUnavailableError: librdkafka ignored the floor, or couldn't reach the server the floor allows.
    """
    from scalo.kafka.config import KafkaTls

    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="scalo-kafka-tls-") as directory:
        cert_file, key_file = _certificate(Path(directory), floor.profile)
        properties = KafkaTls(profile=floor.profile).librdkafka_properties("ssl")
        client = {
            **properties,
            "security.protocol": "ssl",
            "ssl.ca.location": cert_file,
            "socket.timeout.ms": int(_SELF_TEST_SECONDS * 1000),
            "reconnect.backoff.ms": 60000,
            "reconnect.backoff.max.ms": 60000,
        }

        def server(maximum: ssl.TLSVersion | None = None, suites: str | None = None) -> ssl.SSLContext:
            context = server_ssl_context(floor.profile, cert_file=cert_file, key_file=key_file)
            if maximum is not None:
                context.minimum_version = context.maximum_version = maximum
            if suites is not None:
                context.set_ciphersuites(suites)
            return context

        if _handshake(server(), client).version is None:
            raise ProfileUnavailableError(
                f"kafka: the TLS floor self-test for {floor} could not complete a handshake its floor allows, "
                "so the floor can't be shown to hold"
            )
        refused = {
            "TLS 1.3 with AES-128-GCM alone": server(suites="TLS_AES_128_GCM_SHA256"),
            "TLS 1.2": server(maximum=ssl.TLSVersion.TLSv1_2),
        }
        for what, context in refused.items():
            if _handshake(context, client).version is not None:
                raise ProfileUnavailableError(
                    f"kafka: librdkafka agreed {what} below the {floor} floor, so its OpenSSL ignored the floor file: "
                    "it shares Python's OpenSSL, or an earlier Kafka client started it before the floor was set"
                )
    logger.debug("kafka: TLS floor self-test for %s took %.2fs", floor, time.monotonic() - started)


__all__ = ["FIRST_LINE", "Floor", "apply", "build_client", "config_text"]
