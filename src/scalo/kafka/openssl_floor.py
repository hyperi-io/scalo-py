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
and builds the client. Under that file or an operator's, a probe client then sends its ClientHello to
a loopback listener, which reads the versions and TLS 1.3 suites it offers. A TLS 1.3 suite outside the
profile, no ClientHello within 5 seconds, or TLS 1.2 for a client with no exception enabling it fails
closed with :class:`ProfileUnavailableError`. An ``OPENSSL_CONF`` the environment already sets is
handled as scalo-rs handles it.

A TLS exception that enables TLS 1.2 loads only under an operator's OpenSSL config at
``OPENSSL_CONF``, which sets the TLS 1.3 suites for every Kafka client in the process. An operator's
file must be owned by this user or root, and so must the directory it sits in, with neither writable
by group or others (a sticky directory excepted). Anything else there fails every Kafka TLS client.
"""

import contextlib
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

import scalo.crypto.iana as iana
from scalo.crypto import CryptoProfile, ProfileUnavailableError
from scalo.crypto.iana import Registry

logger = logging.getLogger(__name__)

# The first line of every file scalo writes, which marks it as scalo's.
FIRST_LINE = "# scalo: the TLS floor and TLS 1.3 suites for Kafka clients, rewritten at start"

# How long the probe waits for librdkafka's ClientHello.
_PROBE_SECONDS = 5.0

# TLS 1.3's version and cipher suite code points, and the supported_versions extension.
_TLS13 = 0x0304
_TLS13_SUITES = range(0x1301, 0x1306)
_SUPPORTED_VERSIONS = 43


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

# What the probe read under the held floor, or why it read nothing, which refuses every later client.
_offer: Offer | str | None = None

# The operator's OpenSSL config that OPENSSL_CONF named at the first client, or None where scalo wrote the floor.
_operator: str | None = None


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
    global _held, _written, _offer, _operator
    with _held_lock:
        first = _held is None
        if first:
            _written, _offer, _operator = _set_first(floor)
            _held = floor
        held, written, offer, operator = _held, _written, _offer, _operator
    if offer is not None and (refusal := admission(offer, floor, operator=operator)):
        raise ProfileUnavailableError(refusal)
    if not written and floor.tls12 and isinstance(offer, Offer):
        if offer.tls12:
            logger.info(
                "kafka: TLS exception `%s` enables TLS 1.2, which librdkafka offers under the operator's OpenSSL config "
                "at OPENSSL_CONF",
                floor.tls12,
            )
        else:
            logger.warning(
                "kafka: TLS exception `%s` enables TLS 1.2, but librdkafka doesn't offer it under the operator's "
                "OpenSSL config at OPENSSL_CONF, so a TLS 1.2 broker fails the handshake",
                floor.tls12,
            )
    if first:
        return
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
    # Worker processes can share one OPENSSL_CONF and start together, so each stages under its own name.
    staged = path.with_name(f".{os.urandom(6).hex()}.staged")
    try:
        staged.write_text(text, encoding="utf-8", newline="\n")
        staged.replace(path)
    except OSError:
        with contextlib.suppress(OSError):
            staged.unlink()
        raise


def _write_temporary(text: str) -> Path:
    """Write ``text`` to a new file in the temp directory, leaving none behind when it fails."""
    handle, name = tempfile.mkstemp(prefix="scalo-openssl-", suffix=".cnf")
    written = Path(name)
    try:
        with open(handle, "w", encoding="utf-8", newline="\n") as out:
            out.write(text)
    except OSError:
        written.unlink(missing_ok=True)
        raise
    return written


def _set_first(floor: Floor) -> tuple[bool, Offer | str, str | None]:
    """Point librdkafka's OpenSSL at ``floor`` before its first client, and probe what it offers.

    With ``OPENSSL_CONF`` unset or empty scalo writes the floor to a file of its own for the
    first client and removes it again, where scalo-rs refuses the client.

    Returns:
        Whether scalo holds the floor (False where ``OPENSSL_CONF`` names an operator's file), what the
        probe read or why it read nothing, and the operator's file or None.

    Raises:
        ProfileUnavailableError: See :func:`build_client`, a TLS 1.2 exception anywhere but under an
            operator's file, a file at ``OPENSSL_CONF`` scalo can't use, or no temp directory it can write one in.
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
            logger.info(
                "kafka: OPENSSL_CONF names %s, a file scalo did not write, so its TLS floor is the operator's", named
            )
            return False, _probed(floor), named
        if floor.tls12:
            raise _tls12_refused(floor.tls12)
    text = config_text(floor.profile)
    if named.strip():
        try:
            _write_whole(Path(named), text)
        except OSError as e:
            raise _unusable(floor, f"{named}: {e}") from e
        offer = _probed(floor)
        logger.info("kafka: OpenSSL TLS floor set to %s in %s", floor, named)
        return True, offer, None
    try:
        written = _write_temporary(text)
    except OSError as e:
        raise ProfileUnavailableError(
            f"kafka: scalo can't write a TLS floor file ({e}), so librdkafka's OpenSSL would run without profile "
            f"{floor.profile.value}'s floor: point OPENSSL_CONF at a path scalo can write, or at an OpenSSL config of "
            "your own"
        ) from e
    try:
        os.environ["OPENSSL_CONF"] = str(written)
        try:
            offer = _probed(floor)
        finally:
            # librdkafka's OpenSSL has read the file, so child processes need neither it nor the variable.
            del os.environ["OPENSSL_CONF"]
    finally:
        written.unlink(missing_ok=True)
    logger.info("kafka: OpenSSL TLS floor set to %s", floor)
    return True, offer, None


def _probed(floor: Floor) -> Offer | str:
    """Return what :func:`_probe` read, or its refusal, which then holds for every Kafka TLS client."""
    try:
        return _probe(floor)
    except ProfileUnavailableError as e:
        return str(e)


class _Quiet:
    """A librdkafka logger that drops the probe's expected connection failures."""

    def log(self, *_args: object) -> None:
        return None


@dataclass(frozen=True, slots=True)
class Offer:
    """What librdkafka's ClientHello offered under the floor.

    Attributes:
        tls12: Whether it offered TLS 1.2 or lower.
        tls13: Its TLS 1.3 suites by IANA name, in its order.
    """

    tls12: bool
    tls13: tuple[str, ...]


class _Reader:
    """Reads big-endian fields off a ClientHello, raising ValueError past its end."""

    def __init__(self, data: bytes) -> None:
        self.data, self.at = data, 0

    def take(self, size: int) -> bytes:
        if self.at + size > len(self.data):
            raise ValueError("the ClientHello ends inside a field")
        self.at += size
        return self.data[self.at - size : self.at]

    def number(self, size: int) -> int:
        return int.from_bytes(self.take(size))

    def vector(self, size: int) -> bytes:
        """Return a field whose length the next ``size`` bytes give."""
        return self.take(self.number(size))

    def left(self) -> bool:
        return self.at < len(self.data)


def _is_grease(version: int) -> bool:
    return version & 0x0F0F == 0x0A0A and version >> 8 == version & 0xFF


def parse_client_hello(data: bytes) -> Offer | None:
    """Return what a ClientHello at the start of ``data`` offers, or None while ``data`` holds only part of it.

    Raises:
        ValueError: ``data`` doesn't start with a TLS ClientHello.
    """
    payload, at = b"", 0
    while True:
        if len(data) < at + 5:
            return None
        if data[at] != 0x16:
            raise ValueError(f"TLS record type {data[at]:#04x} is not a handshake")
        end = at + 5 + int.from_bytes(data[at + 3 : at + 5])
        if len(data) < end:
            return None
        payload += data[at + 5 : end]
        at = end
        if len(payload) >= 4:
            if payload[0] != 1:
                raise ValueError(f"handshake type {payload[0]} is not a ClientHello")
            size = 4 + int.from_bytes(payload[1:4])
            if len(payload) >= size:
                return _read_offer(payload[4:size])


def _read_offer(body: bytes) -> Offer:
    hello = _Reader(body)
    versions = [hello.number(2)]
    hello.take(32)
    hello.vector(1)
    suites = _Reader(hello.vector(2))
    hello.vector(1)
    extensions = _Reader(hello.vector(2) if hello.left() else b"")
    while extensions.left():
        kind, field = extensions.number(2), _Reader(extensions.vector(2))
        if kind == _SUPPORTED_VERSIONS:
            listed = _Reader(field.vector(1))
            versions = [listed.number(2) for _ in range(len(listed.data) // 2)]
    codes = [suites.number(2) for _ in range(len(suites.data) // 2)]
    tls13 = tuple(iana.name(Registry.CIPHERS, c) or iana.format_code(c) for c in codes if c in _TLS13_SUITES)
    return Offer(tls12=any(v < _TLS13 and not _is_grease(v) for v in versions), tls13=tls13)


def _probe(floor: Floor) -> Offer:
    """Read the ClientHello one librdkafka client on ``floor`` sends to a loopback listener, completing no handshake.

    Raises:
        ProfileUnavailableError: No ClientHello was read within the deadline.
    """
    from confluent_kafka import Producer

    from scalo.kafka.config import KafkaTls

    started = time.monotonic()
    deadline = started + _PROBE_SECONDS
    seen: list[Offer | str] = []
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(_PROBE_SECONDS)

        def read() -> None:
            try:
                conn, _ = listener.accept()
            except OSError as e:
                seen.append(f"no connection: {e}")
                return
            data = b""
            with conn:
                try:
                    while (offer := parse_client_hello(data)) is None:
                        conn.settimeout(max(deadline - time.monotonic(), 0.01))
                        chunk = conn.recv(65536)
                        if not chunk:
                            seen.append("the connection closed before a whole ClientHello")
                            return
                        data += chunk
                except (OSError, ValueError) as e:
                    seen.append(str(e))
                    return
            seen.append(offer)

        thread = threading.Thread(target=read, name="scalo-kafka-tls-probe", daemon=True)
        thread.start()
        client = {
            **KafkaTls(profile=floor.profile).librdkafka_properties("ssl"),
            "security.protocol": "ssl",
            "bootstrap.servers": f"127.0.0.1:{listener.getsockname()[1]}",
            "reconnect.backoff.ms": 60000,
            "reconnect.backoff.max.ms": 60000,
            "logger": _Quiet(),
        }
        producer = Producer(client)
        thread.join(max(deadline - time.monotonic(), 0) + 0.5)
        del producer
    outcome = seen[0] if seen else f"none within {_PROBE_SECONDS:g}s"
    if not isinstance(outcome, Offer):
        raise ProfileUnavailableError(probe_refusal(floor, outcome))
    logger.debug(
        "kafka: TLS floor probe for %s took %.2fs: TLS 1.2 %s, TLS 1.3 suites %s",
        floor,
        time.monotonic() - started,
        "offered" if outcome.tls12 else "not offered",
        ":".join(outcome.tls13),
    )
    return outcome


def probe_refusal(floor: Floor, why: str) -> str:
    """Return the refusal for every Kafka TLS client when the probe on ``floor`` read no ClientHello, and ``why``."""
    return (
        f"kafka: the TLS floor self-test read no ClientHello from librdkafka on loopback ({why}), so profile "
        f"{floor.profile.value}'s floor can't be shown to hold"
    )


def admission(offer: Offer | str, floor: Floor, operator: str | None) -> str | None:
    """Return why a client on ``floor`` is refused under what the probe read, or None to admit it.

    The order is scalo-rs's: a TLS 1.2 exception under scalo's file, then no ClientHello, then a TLS 1.3
    suite outside the profile, then TLS 1.2 on offer for a client with no TLS 1.2 exception.

    Args:
        offer: What librdkafka's ClientHello offered, or why the probe read none.
        floor: The client's floor.
        operator: The operator's OpenSSL config ``OPENSSL_CONF`` names, or None where scalo wrote the floor.

    Returns:
        The refusal, or None.
    """
    if operator is None and floor.tls12:
        return str(_tls12_refused(floor.tls12))
    if isinstance(offer, str):
        return offer
    profile = floor.profile.value
    allowed = floor.profile.openssl_lists().tls13_ciphersuites
    # scalo-rs's text up to the colon, then the fix this library has.
    started = (
        "OpenSSL started before scalo wrote the floor file at OPENSSL_CONF: build Kafka TLS clients before any "
        "other Kafka client"
    )
    if outside := [suite for suite in offer.tls13 if suite not in allowed.split(":")]:
        fix = started if operator is None else f"set Ciphersuites = {allowed} in the OpenSSL config at {operator}"
        return (
            f"kafka: librdkafka's OpenSSL offers TLS 1.3 suites {':'.join(outside)}, where profile {profile} "
            f"allows {allowed}: {fix}"
        )
    if offer.tls12 and not floor.tls12:
        fix = (
            started
            if operator is None
            else f"set MinProtocol = TLSv1.3 in the OpenSSL config at {operator}, or give the client tls.exception "
            "`versions: tls12`"
        )
        return f"kafka: librdkafka's OpenSSL offers TLS 1.2, which profile {profile} takes only with a tls.exception enabling it: {fix}"
    return None


__all__ = [
    "FIRST_LINE",
    "Floor",
    "Offer",
    "admission",
    "apply",
    "build_client",
    "config_text",
    "parse_client_hello",
    "probe_refusal",
]
