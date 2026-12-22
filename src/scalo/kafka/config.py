# Project:   scalo
# File:      src/scalo/kafka/config.py
# Purpose:   Kafka corporate defaults and configuration utilities
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Kafka configuration defaults and utilities.

Uses librdkafka configuration names directly:
https://github.com/confluentinc/librdkafka/blob/master/CONFIGURATION.md

Supports loading configuration from common file formats:
- .properties - Java-style properties (standard Kafka format)
- .json - JSON format
- .yaml / .yml - YAML format
- .ini - INI format with [kafka] section
"""

import contextlib
import json
import os
import re
import ssl
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from scalo._ini import read_ini
from scalo.crypto import CryptoProfile, ExceptionAxis, TlsException, TlsExceptionError, exception_from_config
from scalo.crypto.exception import widen
from scalo.crypto.profile import check_cascade
from scalo.kafka.openssl_floor import Floor
from scalo.logger.filters import is_credential_name

# Masked on top of the shared credential names: the SASL username names the account a leaked password opens.
_ALSO_MASKED: tuple[str, ...] = ("sasl.username",)


def mask_credentials(config: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``config`` with credential values masked.

    Use when emitting a Kafka client config to logs, repr, or any
    other surface a human or aggregator might read. A key is a
    credential when :func:`~scalo.logger.filters.is_credential_name`
    says so: ``sasl.password``, ``ssl.key.pem`` and
    ``sasl.oauthbearer.client.secret`` all are. The original dict is not
    mutated.
    """
    out: dict[str, Any] = {}
    for k, v in config.items():
        if v not in (None, "") and is_credential_name(str(k), extra=_ALSO_MASKED):
            out[k] = "***"
        else:
            out[k] = v
    return out


# =============================================================================
# Corporate Defaults
# =============================================================================

PRODUCER_DEFAULTS: dict[str, Any] = {
    # Delivery guarantees (at-least-once)
    "acks": "all",  # Wait for all replicas (ensures durability)
    "enable.idempotence": True,  # No duplicate or reordered writes on a retry
    "retries": 5,  # Retry on transient failures
    "retry.backoff.ms": 100,  # Backoff between retries
    # Timeouts
    "delivery.timeout.ms": 120000,  # 2 minutes max delivery time
    "request.timeout.ms": 30000,  # 30 seconds per request
    # Batching and compression
    "linger.ms": 5,  # Small delay for batching
    "compression.type": "zstd",  # Corporate default -- see merge_config for the level pairing
    "compression.level": 3,  # zstd only; dropped by merge_config if the codec is overridden
    "batch.size": 16384,  # 16KB batch size
}

CONSUMER_DEFAULTS: dict[str, Any] = {
    # Offset management
    "auto.offset.reset": "earliest",  # Start from beginning if no offset
    "enable.auto.commit": False,  # Manual commit for control
    # Session management
    "session.timeout.ms": 45000,  # 45 seconds session timeout
    "heartbeat.interval.ms": 3000,  # 3 seconds heartbeat
    "max.poll.interval.ms": 300000,  # 5 minutes max poll interval
    # Fetch settings
    "fetch.min.bytes": 1,  # Return immediately with any data
    "fetch.wait.max.ms": 500,  # Max wait for fetch.min.bytes (librdkafka naming)
    # Incremental rebalances. librdkafka refuses a group whose members mix this with range or roundrobin.
    "partition.assignment.strategy": "cooperative-sticky",
}

ADMIN_DEFAULTS: dict[str, Any] = {
    # Admin client defaults
    "request.timeout.ms": 30000,  # 30 seconds for admin operations
}

# librdkafka accepts each of these settings under either name, the same pairs as scalo-rs's LIBRDKAFKA_ALIASES.
_LIBRDKAFKA_ALIASES: tuple[tuple[str, str], ...] = (
    ("bootstrap.servers", "metadata.broker.list"),
    ("max.in.flight", "max.in.flight.requests.per.connection"),
    ("sasl.mechanism", "sasl.mechanisms"),
    ("sasl.oauthbearer.client.credentials.client.id", "sasl.oauthbearer.client.id"),
    ("sasl.oauthbearer.client.credentials.client.secret", "sasl.oauthbearer.client.secret"),
    ("max.partition.fetch.bytes", "fetch.message.max.bytes"),
    ("linger.ms", "queue.buffering.max.ms"),
    ("retries", "message.send.max.retries"),
    ("compression.type", "compression.codec"),
    ("acks", "request.required.acks"),
    ("delivery.timeout.ms", "message.timeout.ms"),
)


# =============================================================================
# Configuration Utilities
# =============================================================================


def _idempotence_refused(config: dict[str, Any]) -> bool:
    """Return True when ``config`` sets acks, retries or in-flight requests librdkafka refuses with idempotence."""
    acks = str(config.get("acks", config.get("request.required.acks", "all"))).lower()
    retries = config.get("retries", config.get("message.send.max.retries"))
    in_flight = config.get("max.in.flight", config.get("max.in.flight.requests.per.connection"))
    try:
        return (
            acks not in ("all", "-1")
            or (retries is not None and int(retries) == 0)
            or (in_flight is not None and int(in_flight) > 5)
        )
    except TypeError, ValueError:
        return False


# =============================================================================
# The tls section
# =============================================================================

# The protocols that run TLS, as librdkafka names them in any letter case.
_TLS_PROTOCOLS = ("ssl", "sasl_ssl")

_TRUST_CHOICES = ("native", "platform", "bundle")

_TLS_FIELDS = (
    "profile",
    "trust",
    "ca_paths",
    "client_cert_path",
    "client_key_path",
    "pin_sha256",
    "server_name",
    "key_share",
    "exception",
)

# The librdkafka keys that set a TLS list, and the exception axis that widens each instead.
_TLS_LIST_KEYS = (
    ("ssl.cipher.suites", ExceptionAxis.CIPHERS),
    ("ssl.curves.list", ExceptionAxis.GROUPS),
    ("ssl.sigalgs.list", ExceptionAxis.SIGNATURES),
)

# The TLS 1.2 suites librdkafka's cipher list holds a TLS 1.2 peer to while no floor file keeps TLS 1.2 off.
_TLS12_BOUND = "ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384"


def librdkafka_tls_settings(profile: CryptoProfile, exception: TlsException | None = None) -> dict[str, str]:
    """Return the librdkafka TLS lists for ``profile`` widened by ``exception``, as scalo-rs sets them.

    librdkafka sets no TLS 1.3 suite or version per client, so an exception widens ``ssl.curves.list``
    and ``ssl.sigalgs.list``, and its TLS 1.2 suites replace ``ssl.cipher.suites``. The version floor
    and the TLS 1.3 suites reach OpenSSL through :mod:`scalo.kafka.openssl_floor`.

    Args:
        profile: The profile.
        exception: What the connection adds, or None.

    Returns:
        ``ssl.cipher.suites``, ``ssl.curves.list`` and ``ssl.sigalgs.list``.

    Raises:
        ValueError: A client-only profile, the exception's own refusals, or a TLS 1.3 suite in it.
    """
    lists = profile.for_server().openssl_lists()
    settings = {
        "ssl.cipher.suites": lists.tls12_ciphers or _TLS12_BOUND,
        "ssl.curves.list": lists.groups,
        "ssl.sigalgs.list": lists.sigalgs,
    }
    if exception is None:
        return settings
    if exception.extends:
        raise TlsExceptionError(
            f"TLS exception `{exception.name}` extends `{exception.extends[0]}`: every entry adds a TLS 1.3 suite, "
            "which a Kafka connection takes only from the OPENSSL_CONF floor file: name the entry's TLS 1.2 "
            "suites, groups and signatures instead"
        )
    added = widen(profile, exception).openssl()
    if added.tls13_ciphers:
        raise TlsExceptionError(
            f"TLS exception `{exception.name}` ciphers: `{added.tls13_ciphers[0]}` is a TLS 1.3 suite, which a "
            "Kafka connection takes only from the OPENSSL_CONF floor file, since librdkafka sets none per client"
        )
    if added.tls12:
        settings["ssl.cipher.suites"] = ":".join(added.tls12_ciphers)
    settings["ssl.curves.list"] = ":".join((lists.groups, *added.groups))
    settings["ssl.sigalgs.list"] = ":".join((lists.sigalgs, *added.sigalgs))
    return settings


# Keys scalo-rs's ClientTlsConfig removed, and the key each became.
_REMOVED_TLS_FIELDS = {
    "ca_path": "ca_paths, one path or a list",
    "native_roots": "trust: native, or trust: bundle to leave the OS store out",
    "extra_roots": "ca_paths",
    "exclusive": "trust: bundle",
    "domain": "server_name",
    "client_cert": "client_cert_path",
    "client_key": "client_key_path",
}


@dataclass(frozen=True, slots=True)
class KafkaTls:
    """The ``tls`` section of a Kafka config, scalo-rs's ``ClientTlsConfig`` as librdkafka can honour it.

    It sits under ``tls`` in the config dict a client takes, or under ``kafka.tls`` in the config
    cascade when the dict has none.

    Attributes:
        profile: The TLS profile, ``cnsa2`` by default.
        trust: ``native`` (default) trusts the OS store and ``ca_paths``, ``bundle`` trusts
            ``ca_paths`` alone, and ``platform`` is Windows' own store.
        ca_paths: CA PEM files, one path or a list.
        client_cert_path: Client certificate PEM for mutual TLS, with ``client_key_path``.
        client_key_path: Client private key PEM for mutual TLS, with ``client_cert_path``.
        exception: What the brokers need beyond the profile: groups, signatures and TLS 1.2 suites.
    """

    profile: CryptoProfile = CryptoProfile.DEFAULT
    trust: str = "native"
    ca_paths: tuple[str, ...] = ()
    client_cert_path: str | None = None
    client_key_path: str | None = None
    exception: TlsException | None = None

    @property
    def tls12_exception(self) -> str | None:
        """The exception's name when it enables TLS 1.2, else None."""
        if self.exception is None or not widen(self.profile, self.exception).tls12:
            return None
        return self.exception.name

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> KafkaTls:
        """Read a ``tls`` section, refusing what librdkafka can't honour as scalo-rs does.

        Raises:
            ValueError: A removed or unknown key, an unknown profile or trust, a pin, a
                ``server_name``, a classical ``key_share``, ``platform`` off Windows or beside CA
                files, ``bundle`` with no CA file, half a client identity, a malformed
                ``tls.profiles`` cascade section, or an exception librdkafka can't take.
        """
        fields = {str(key).lower(): value for key, value in raw.items()}
        for key in fields:
            if key in _REMOVED_TLS_FIELDS:
                raise ValueError(f"kafka: tls: `{key}` is removed: set {_REMOVED_TLS_FIELDS[key]} (docs/migrations.md)")
            if key not in _TLS_FIELDS:
                raise ValueError(f"kafka: tls: unknown field `{key}`, expected one of {', '.join(_TLS_FIELDS)}")
        if fields.get("pin_sha256"):
            raise ValueError(
                "kafka: tls.pin_sha256 is not taken: librdkafka checks the broker's chain and name, not a key pin"
            )
        if fields.get("server_name") is not None:
            raise ValueError("kafka: tls.server_name is not taken: librdkafka checks each broker's own name")
        key_share = str(fields.get("key_share", "profile"))
        if key_share == "classical":
            raise ValueError(
                "kafka: tls.key_share classical is not taken: librdkafka sends its OpenSSL's own key share"
            )
        if key_share != "profile":
            raise ValueError(f"kafka: tls.key_share: unknown `{key_share}`, expected profile or classical")
        try:
            profile = CryptoProfile(fields.get("profile", CryptoProfile.DEFAULT.value)).for_server()
        except ValueError as e:
            raise ValueError(f"kafka: tls.profile: {e}") from e
        trust = str(fields.get("trust", "native"))
        if trust not in _TRUST_CHOICES:
            raise ValueError(f"kafka: tls.trust: unknown `{trust}`, expected native, platform or bundle")
        raw_paths = fields.get("ca_paths", ())
        ca_paths = (str(raw_paths),) if isinstance(raw_paths, str | os.PathLike) else tuple(map(str, raw_paths))
        if trust == "platform" and sys.platform != "win32":
            raise ValueError(
                "kafka: tls.trust platform is Windows only for Kafka: use native, which reads the OS store, or bundle"
            )
        if trust == "platform" and ca_paths:
            raise ValueError(
                "kafka: tls.trust platform reads the Windows certificate store alone and takes no ca_paths: "
                "use native for the store and the files"
            )
        if trust == "bundle" and not ca_paths:
            raise ValueError("kafka: tls.trust bundle needs a CA file in ca_paths")
        cert, key = fields.get("client_cert_path"), fields.get("client_key_path")
        if (cert is None) != (key is None):
            raise ValueError("kafka: tls: mutual TLS needs both client_cert_path and client_key_path")
        try:
            check_cascade()
        except ValueError as e:
            raise ValueError(f"kafka: {e}") from e
        try:
            exception = exception_from_config(fields.get("exception"))
            librdkafka_tls_settings(profile, exception)
        except ValueError as e:
            raise ValueError(f"kafka: tls: {e}") from e
        return cls(
            profile=profile,
            trust=trust,
            ca_paths=ca_paths,
            client_cert_path=None if cert is None else str(cert),
            client_key_path=None if key is None else str(key),
            exception=exception,
        )

    def librdkafka_properties(self, security_protocol: Any) -> dict[str, str]:
        """Return the librdkafka properties this section sets, the profile's lists only when the protocol runs TLS.

        A CA file that can't be read is passed as ``ssl.ca.location``, so librdkafka refuses the
        client naming it.
        """
        properties: dict[str, str] = {}
        if self.ca_paths and self.trust != "platform":
            if self.trust == "bundle" and len(self.ca_paths) == 1:
                properties["ssl.ca.location"] = self.ca_paths[0]
            else:
                try:
                    properties["ssl.ca.pem"] = _ca_pem(self.trust == "native", self.ca_paths)
                except _UnreadableCaError as e:
                    properties["ssl.ca.location"] = e.path
        if self.client_cert_path is not None and self.client_key_path is not None:
            properties["ssl.certificate.location"] = self.client_cert_path
            properties["ssl.key.location"] = self.client_key_path
        if _runs_tls(security_protocol):
            properties.update(librdkafka_tls_settings(self.profile, self.exception))
            if self.exception is not None:
                widen(self.profile, self.exception).log_once("kafka")
        return properties


class _UnreadableCaError(Exception):
    """A CA file in ``ca_paths`` that can't be read."""

    def __init__(self, path: str) -> None:
        self.path = path
        super().__init__(path)


# The names OpenSSL looks CAs up by in a directory: the subject's hash, then a counter.
_HASHED_CA_NAME = re.compile(r"[0-9a-f]{8}\.[0-9]+")


def _os_ca_certs() -> list[bytes]:
    """Return the OS root store's CAs, in DER.

    OpenSSL reads a CA directory during a handshake, so ``get_ca_certs`` leaves its files out until
    they are loaded here. uv's Python has the directory alone on Debian and Ubuntu.
    """
    context = ssl.create_default_context()
    defaults = ssl.get_default_verify_paths()
    directories = os.environ.get(defaults.openssl_capath_env) or defaults.openssl_capath
    for directory in filter(None, directories.split(os.pathsep)):
        with contextlib.suppress(OSError):
            for path in sorted(Path(directory).iterdir()):
                if _HASHED_CA_NAME.fullmatch(path.name):
                    with contextlib.suppress(OSError):
                        context.load_verify_locations(cafile=path)
    return context.get_ca_certs(binary_form=True)


def _ca_pem(with_os: bool, paths: tuple[str, ...]) -> str:
    """Return the CA files at ``paths``, after the OS root store when ``with_os``, as one PEM string.

    Raises:
        _UnreadableCaError: A file can't be read.
    """
    parts: list[str] = []
    if with_os:
        parts.extend(ssl.DER_cert_to_PEM_cert(der) for der in _os_ca_certs())
    for path in paths:
        try:
            parts.append(Path(path).read_text(encoding="utf-8") + "\n")
        except OSError, UnicodeDecodeError:
            raise _UnreadableCaError(path) from None
    return "".join(parts)


def _runs_tls(security_protocol: Any) -> bool:
    """Return whether librdkafka's ``security.protocol`` value runs TLS."""
    return str(security_protocol or "").strip().lower() in _TLS_PROTOCOLS


def _tls_section(user_config: Mapping[str, Any]) -> KafkaTls:
    """Return the config's ``tls`` section, else the cascade's ``kafka.tls``, else the defaults.

    Raises:
        ValueError: The section is malformed (see :meth:`KafkaTls.from_mapping`).
    """
    raw = user_config.get("tls")
    if raw is None:
        from scalo.config import settings

        raw = settings.get("kafka.tls", None)
    if raw is None:
        return KafkaTls.from_mapping({})
    if not isinstance(raw, Mapping):
        raise ValueError("kafka: tls is not a mapping")
    return KafkaTls.from_mapping(raw)


def _default_ca_location() -> str:
    """Return the CA a TLS client trusts when its config names none, as scalo-rs picks it.

    That is the bundle ``SSL_CERT_FILE`` names, else the directory ``SSL_CERT_DIR`` names, else
    librdkafka's ``probe`` of the usual system paths, which reads neither variable.
    """
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        value = os.environ.get(name, "")
        if value.strip():
            return value
    return "probe"


class MergedConfig(dict[str, Any]):
    """A merged librdkafka config, holding the TLS floor its client needs.

    Attributes:
        tls_floor: The floor :func:`scalo.kafka.openssl_floor.build_client` sets before a client is
            built from this config, or None when it runs no TLS.
    """

    __slots__ = ("tls_floor",)

    def __init__(self, items: Mapping[str, Any], tls_floor: Floor | None) -> None:
        super().__init__(items)
        self.tls_floor = tls_floor

    def copy(self) -> MergedConfig:
        """Return a shallow copy that keeps the TLS floor."""
        return MergedConfig(self, self.tls_floor)


def merge_config(
    user_config: dict[str, Any],
    defaults: dict[str, Any],
) -> MergedConfig:
    """Merge user configuration with defaults.

    User configuration takes precedence over defaults. The ``tls`` section (see :class:`KafkaTls`)
    becomes librdkafka's ``ssl.*`` properties, and a raw ``ssl.*`` key in the user config wins
    over the one it sets, except the three TLS lists the profile owns. With TLS on and no CA named,
    the client trusts the default CA (see :func:`_default_ca_location`). Certificate verification is
    always on.

    Args:
        user_config: User-provided configuration
        defaults: Default configuration to apply

    Returns:
        Merged configuration dictionary, with the TLS floor a scalo client sets before building a
        librdkafka client from it (see :mod:`scalo.kafka.openssl_floor`).

    Raises:
        ValueError: The ``tls`` section is malformed, or the config or defaults set
            ``ssl.cipher.suites``, ``ssl.curves.list`` or ``ssl.sigalgs.list``.
    """
    for layer in (user_config, defaults):
        for key in layer:
            axis = next((axis for name, axis in _TLS_LIST_KEYS if str(key).lower() == name), None)
            if axis is not None:
                raise ValueError(
                    f"kafka: `{key}` sets a TLS list scalo derives from tls.profile: widen the profile with "
                    f"tls.exception `{axis}` instead"
                )
    raw_config = {key: value for key, value in user_config.items() if key != "tls"}
    protocol = raw_config.get("security.protocol", defaults.get("security.protocol"))
    section = _tls_section(user_config)
    tls_properties = section.librdkafka_properties(protocol)

    # Start with defaults, then the tls section, then overlay user config
    merged = {**defaults, **tls_properties, **raw_config}

    # A user setting under one librdkafka name replaces our default under the other rather than racing it.
    for name, alias in _LIBRDKAFKA_ALIASES:
        for ours, theirs in ((name, alias), (alias, name)):
            if theirs in user_config and ours not in user_config and ours in defaults:
                del merged[ours]

    # compression.level=3 only tunes zstd. lz4 treats any level above 0 as
    # its slow high-compression mode, so a codec override without an
    # explicit level must not inherit ours.
    codec = merged.get("compression.type", merged.get("compression.codec"))
    if "compression.level" in defaults and "compression.level" not in user_config and str(codec).lower() != "zstd":
        del merged["compression.level"]

    # librdkafka refuses idempotence beside these, so a user's explicit choice outranks our default.
    if "enable.idempotence" in defaults and "enable.idempotence" not in user_config and _idempotence_refused(merged):
        del merged["enable.idempotence"]

    # librdkafka's probe reads neither SSL_CERT_FILE nor SSL_CERT_DIR, so a private CA named there is passed on.
    runs_tls = _runs_tls(merged.get("security.protocol"))
    if runs_tls and not ({"ssl.ca.location", "ssl.ca.pem"} & merged.keys()):
        merged["ssl.ca.location"] = _default_ca_location()

    floor = None
    if runs_tls:
        floor = Floor(section.profile, section.tls12_exception)
    return MergedConfig(merged, floor)


# =============================================================================
# Internal consumer group ids
# =============================================================================

# Anchors scalo's own group ids when a config names neither a group nor a client, as scalo-rs does.
_DEFAULT_CLIENT_ID = "scalo"

# Names the offset-query consumer in its derived group id, the same role scalo-rs's KafkaAdmin uses.
_OFFSET_QUERY_GROUP_ROLE = "admin"


def _internal_group_id(config: dict[str, Any], role: str) -> str:
    """Return the group id for one of scalo's own consumers, ``role`` naming it.

    librdkafka looks up the coordinator for a consumer's ``group.id`` as soon as it
    connects, and a broker that grants groups by prefix refuses any group outside
    the prefix. So the id is ``<group.id>-<role>``, falling back to
    ``<client.id>-<role>`` and, with neither set, ``scalo-<role>``.

    Args:
        config: The caller's librdkafka config.
        role: What the consumer is for, appended to the anchor.

    Returns:
        The derived group id, never empty.
    """
    anchor = config.get("group.id") or config.get("client.id") or _DEFAULT_CLIENT_ID
    return f"{anchor}-{role}"


def _offset_query_consumer_config(user_config: dict[str, Any]) -> dict[str, Any]:
    """Build the config for a consumer that only reads watermarks and offsets.

    The consumer inherits the caller's SASL/SSL settings, never subscribes, assigns
    or commits, and takes a group id derived from ``user_config`` (see
    ``_internal_group_id``).

    Args:
        user_config: The caller's librdkafka config; not modified.

    Returns:
        The caller's config over ``CONSUMER_DEFAULTS``, with the derived ``group.id``.
    """
    base_config = user_config.copy()
    base_config["group.id"] = _internal_group_id(user_config, _OFFSET_QUERY_GROUP_ROLE)
    return merge_config(base_config, CONSUMER_DEFAULTS)


def _topic_missing(metadata: Any, topic: str) -> bool:
    """Whether cluster metadata from ``list_topics(topic)`` says ``topic`` does not exist.

    A broker with topic auto-create off still lists a topic it was asked about,
    carrying ``UNKNOWN_TOPIC_OR_PART``, so absence from the dict is not enough.

    Raises:
        KafkaException: The broker listed the topic with any other error, such as
            ``TOPIC_AUTHORIZATION_FAILED``, which leaves it with no partitions to read.
    """
    from confluent_kafka import KafkaError, KafkaException

    found = metadata.topics.get(topic)
    if found is None:
        return True
    if found.error is None:
        return False
    if found.error.code() == KafkaError.UNKNOWN_TOPIC_OR_PART:
        return True
    raise KafkaException(found.error)


# =============================================================================
# Bounded broker calls
# =============================================================================

# The bound when a config sets no socket.timeout.ms, matching ADMIN_DEFAULTS' request.timeout.ms.
_DEFAULT_CALL_TIMEOUT_MS = 30000


class KafkaTimeoutError(TimeoutError):
    """A broker gave no answer to a blocking call within its timeout.

    Attributes:
        operation: The librdkafka call that timed out, such as ``committed``.
        timeout: The bound it ran under, in seconds.
    """

    def __init__(self, operation: str, timeout: float):
        self.operation = operation
        self.timeout = timeout
        super().__init__(f"Kafka {operation}: no usable broker answer within {timeout}s")


def call_timeout(config: Mapping[str, Any]) -> float:
    """Return the seconds one blocking metadata, watermark or offset call may wait.

    The bound is the config's ``socket.timeout.ms``, librdkafka's own timeout for a
    network request, and 30 s where the config does not set it.

    Args:
        config: A librdkafka config.

    Returns:
        The bound in seconds.

    Raises:
        ValueError: ``socket.timeout.ms`` is not a positive number.
    """
    raw = config.get("socket.timeout.ms", _DEFAULT_CALL_TIMEOUT_MS)
    try:
        ms = float(raw)
    except TypeError, ValueError:
        ms = 0.0
    if not ms > 0:
        raise ValueError(f"socket.timeout.ms must be a positive number of milliseconds, not {raw!r}")
    return ms / 1000


def broker_call[T](timeout: float, call: Callable[..., T], *args: Any) -> T:
    """Run a blocking librdkafka call with ``timeout``, naming the call when no broker answered.

    Args:
        timeout: Seconds the call may wait, passed as its ``timeout`` argument.
        call: A confluent-kafka method that takes ``timeout``, such as ``Consumer.committed``.
        *args: Its positional arguments.

    Returns:
        What ``call`` returned.

    Raises:
        KafkaTimeoutError: librdkafka gave up waiting for a broker. Any other
            ``KafkaException`` propagates unchanged.
    """
    from confluent_kafka import KafkaError, KafkaException

    # The codes librdkafka raises when the bound ran out with no broker answer.
    no_answer = (KafkaError._TIMED_OUT, KafkaError._TRANSPORT, KafkaError._ALL_BROKERS_DOWN)
    try:
        return call(*args, timeout=timeout)
    except KafkaException as exc:
        error = exc.args[0] if exc.args else None
        if isinstance(error, KafkaError) and error.code() in no_answer:
            raise KafkaTimeoutError(getattr(call, "__name__", "call"), timeout) from exc
        raise


def config_from_env(prefix: str = "KAFKA_") -> dict[str, Any]:
    """Build Kafka configuration from environment variables.

    Reads environment variables and converts them to librdkafka config names.

    Environment variables:
        KAFKA_BOOTSTRAP_SERVERS -> bootstrap.servers
        KAFKA_SECURITY_PROTOCOL -> security.protocol
        KAFKA_SASL_MECHANISM -> sasl.mechanism
        KAFKA_SASL_USERNAME -> sasl.username
        KAFKA_SASL_PASSWORD -> sasl.password
        KAFKA_SSL_ENDPOINT_IDENTIFICATION_ALGORITHM -> ssl.endpoint.identification.algorithm

    A variable set to the empty string is skipped unless the adopted config's
    ``env_empty_as_set`` names it or its ``env_empty_as_unset`` is off.

    Args:
        prefix: Environment variable prefix (default: "KAFKA_")

    Returns:
        Configuration dictionary with librdkafka keys
    """
    # Mapping from env var suffix to librdkafka config name
    env_to_librdkafka = {
        "BOOTSTRAP_SERVERS": "bootstrap.servers",
        "SECURITY_PROTOCOL": "security.protocol",
        "SASL_MECHANISM": "sasl.mechanism",
        "SASL_USERNAME": "sasl.username",
        "SASL_PASSWORD": "sasl.password",
        "SSL_ENDPOINT_IDENTIFICATION_ALGORITHM": "ssl.endpoint.identification.algorithm",
        "CLIENT_ID": "client.id",
        "GROUP_ID": "group.id",
    }

    from scalo.config.config import env_reads_empty

    config: dict[str, Any] = {}

    for env_suffix, librdkafka_key in env_to_librdkafka.items():
        env_var = f"{prefix}{env_suffix}"
        value = os.environ.get(env_var)
        if value is not None and (value or env_reads_empty(env_var)):
            config[librdkafka_key] = value

    return config


def get_default_config() -> dict[str, Any]:
    """Get default Kafka configuration from environment.

    Combines environment variables with admin defaults.

    Returns:
        Configuration dictionary ready for KafkaClient
    """
    env_config = config_from_env()
    return merge_config(env_config, ADMIN_DEFAULTS)


# =============================================================================
# SASL-SCRAM helpers
# =============================================================================
#
# Generic builders for the two common SCRAM shapes: SCRAM over SASL_SSL for
# external brokers that speak SCRAM (self-hosted Apache Kafka, Redpanda, AWS MSK
# provisioned), and SCRAM over SASL_PLAINTEXT for in-cluster brokers where TLS is
# already terminated by the network mesh. They save per-project hand-rolling of
# security.protocol + sasl.* fields.
#
# NOTE: not every managed provider speaks SCRAM - Confluent Cloud is API-key
# PLAIN over TLS, AWS MSK Serverless is IAM-only. For a provider-driven config
# that picks the right mechanism automatically, use scalo.kafka.providers.


def _reject_plain_over_plaintext(security_protocol: str, mechanism: str) -> None:
    """The one hard floor: PLAIN must ride TLS - never send the password in clear."""
    if mechanism == "PLAIN" and security_protocol != "SASL_SSL":
        raise ValueError(
            "SASL PLAIN requires security.protocol=SASL_SSL (never send a PLAIN password over a plaintext transport)"
        )


def external_sasl_scram(
    brokers: str,
    username: str,
    password: str,
    *,
    mechanism: str = "SCRAM-SHA-512",
) -> dict[str, Any]:
    """Build a Kafka client config for an external broker using SASL_SSL + SCRAM.

    The common shape for internet-facing brokers that speak SCRAM: self-hosted
    Apache Kafka, Redpanda, AWS MSK provisioned. NOT Confluent Cloud (API-key
    PLAIN) or MSK Serverless (IAM) - use scalo.kafka.providers for those.

    Args:
        brokers: Bootstrap servers (e.g. "broker1:9093,broker2:9093")
        username: SASL username
        password: SASL password
        mechanism: SCRAM variant; defaults to ``SCRAM-SHA-512``

    Returns:
        Configuration dict ready to merge with PRODUCER/CONSUMER/ADMIN_DEFAULTS

    Example:
        >>> base = external_sasl_scram("kafka.prod:9093", "svc-loader", "***")
        >>> config = merge_config(base, PRODUCER_DEFAULTS)
    """
    _reject_plain_over_plaintext("SASL_SSL", mechanism)
    return {
        "bootstrap.servers": brokers,
        "security.protocol": "SASL_SSL",
        "sasl.mechanisms": mechanism,
        "sasl.username": username,
        "sasl.password": password,
    }


def internal_sasl_scram(
    brokers: str,
    username: str,
    password: str,
    *,
    mechanism: str = "SCRAM-SHA-512",
) -> dict[str, Any]:
    """Build a Kafka client config for an internal broker using SASL_PLAINTEXT + SCRAM.

    Used when TLS is terminated upstream (mTLS service mesh, in-cluster Kafka)
    so wire encryption is already provided by the network layer.

    Args:
        brokers: Bootstrap servers (e.g. "kafka.svc:9092")
        username: SASL username
        password: SASL password
        mechanism: SCRAM variant; defaults to ``SCRAM-SHA-512``, the stronger
            of the two

    Returns:
        Configuration dict ready to merge with PRODUCER/CONSUMER/ADMIN_DEFAULTS
    """
    _reject_plain_over_plaintext("SASL_PLAINTEXT", mechanism)
    return {
        "bootstrap.servers": brokers,
        "security.protocol": "SASL_PLAINTEXT",
        "sasl.mechanisms": mechanism,
        "sasl.username": username,
        "sasl.password": password,
    }


# =============================================================================
# File-based Configuration
# =============================================================================

ConfigFormat = Literal["properties", "json", "yaml", "ini"]


def config_from_file(
    path: str,
    format: ConfigFormat | None = None,
    section: str = "kafka",
) -> dict[str, Any]:
    """Load Kafka configuration from a file.

    Supports common configuration file formats used with Kafka:
    - .properties - Java-style properties (key=value, # comments)
    - .json - JSON format
    - .yaml / .yml - YAML format
    - .ini - INI format (uses [kafka] section by default)

    Args:
        path: Path to configuration file
        format: Explicit format override (auto-detected from extension if None)
        section: INI section name (default: "kafka")

    Returns:
        Configuration dictionary with librdkafka keys

    Raises:
        FileNotFoundError: If file doesn't exist
        ValueError: If file format is unsupported

    Example:
        # Load from properties file (standard Kafka format)
        config = config_from_file("kafka.properties")

        # Load from JSON
        config = config_from_file("kafka.json")

        # Use with KafkaClient
        client = KafkaClient(config_from_file("kafka.properties"))
    """
    file_path = Path(path)

    if not file_path.exists():
        raise FileNotFoundError(f"Configuration file not found: {path}")

    # Determine format from extension if not specified
    if format is None:
        ext = file_path.suffix.lower()
        format_map: dict[str, ConfigFormat] = {
            ".properties": "properties",
            ".json": "json",
            ".yaml": "yaml",
            ".yml": "yaml",
            ".ini": "ini",
        }
        format = format_map.get(ext)
        if format is None:
            raise ValueError(
                f"Unsupported configuration file extension: {ext}. Supported: .properties, .json, .yaml, .yml, .ini"
            )

    content = file_path.read_text(encoding="utf-8")

    if format == "properties":
        return _parse_properties(content)
    elif format == "json":
        return _parse_json(content)
    elif format == "yaml":
        return _parse_yaml(content)
    elif format == "ini":
        return _parse_ini(content, section)
    else:
        raise ValueError(f"Unsupported format: {format}")


def _parse_properties(content: str) -> dict[str, Any]:
    """Parse Java-style properties format.

    Handles:
    - key=value pairs
    - # and ! comments
    - Values containing = signs
    - Empty lines
    """
    config: dict[str, Any] = {}

    for line in content.splitlines():
        line = line.strip()

        # Skip empty lines and comments
        if not line or line.startswith("#") or line.startswith("!"):
            continue

        # Split on first = only (values may contain =)
        if "=" in line:
            key, value = line.split("=", 1)
            config[key.strip()] = value.strip()

    return config


def _parse_json(content: str) -> dict[str, Any]:
    """Parse JSON configuration."""
    return json.loads(content)


def _parse_yaml(content: str) -> dict[str, Any]:
    """Parse YAML configuration."""
    from scalo._yaml import safe_load

    return safe_load(content) or {}


def _parse_ini(content: str, section: str) -> dict[str, Any]:
    """Parse INI configuration from specified section."""
    parser = read_ini(content)

    if section not in parser:
        raise ValueError(f"Section [{section}] not found in INI file")

    return dict(parser[section])
