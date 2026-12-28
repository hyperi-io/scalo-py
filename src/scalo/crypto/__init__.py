"""TLS profiles, which every scalo TLS client and server selects by name, and the exception that widens one.

A client names a :class:`CryptoProfile` and inherits its TLS versions, suites, key-exchange groups and
signature algorithms. It never assembles a cipher or curve list itself. The profiles are scalo-rs's. The
two CNSA 2.0 profiles are TLS 1.3 only on TLS_AES_256_GCM_SHA384:

| Profile | Groups, in order | Signatures |
| --- | --- | --- |
| ``cnsa2`` (default) | MLKEM1024, SecP384r1MLKEM1024, P-384 | ECDSA P-384, ML-DSA-87 |
| ``cnsa2-strict`` | MLKEM1024 | ML-DSA-87 |
| ``public-web`` (clients only) | ``cnsa2``'s, then X25519MLKEM768, X25519, P-256 | ``cnsa2``'s, then RSA and ECDSA |

``public-web`` is for a client reaching any public site: TLS 1.3 and 1.2, AES-GCM only, and the schemes
public CAs sign with. A server, a config emitter or a Kafka connection naming it raises ``ValueError``.

A peer that can't do ``cnsa2`` is reached through a :class:`TlsException` on that one connection: a
name, a reason, and the versions, ciphers, groups and signatures it adds after the profile's own.
``cnsa2-strict`` takes none. In config it sits on a client's ``tls`` section:

```yaml
tls:
  exception:
    name: object-store
    reason: the object store serves an RSA-2048 chain
    signatures: public_pki
```

The retired names ``standard``, ``strong``, ``commercial``, ``prod``, ``devtest`` and ``highsec`` raise
``ValueError`` naming cnsa2, and so does ``allow_tls12: true`` under the cascade's ``tls.profiles``.
Certificate verification is always on.

:func:`ssl_context` mints a client :class:`ssl.SSLContext`, which httpx2, aiohttp, urllib3, asyncpg and
aiokafka take as it is, :func:`server_ssl_context` a server one, and :func:`tls_parts` the primitives
(paths and strings) for libpq, librdkafka and the config emitters. :meth:`CryptoProfile.openssl_lists`
gives the profile in OpenSSL 3.5's names.

Each context takes its lists, groups and signature algorithms included, through Python 3.15's
per-context setters. Where OpenSSL refuses them, as one before 3.5 does, it fails closed.
"""

import logging
import os
import ssl
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from scalo.crypto.exception import (
    ExceptionAxis,
    TlsException,
    TlsExceptionError,
    exception_from_config,
    widen,
)
from scalo.crypto.profile import CryptoProfile, OpenSslLists, ProfileLists, check_cascade
from scalo.crypto.server_tls import ReloadingServerContext

logger = logging.getLogger(__name__)

# The TLS 1.2 suites a cipher list holds a context to while it has no TLS 1.2: ECDHE with AES-256-GCM.
_TLS12_BOUND = "ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384"


@dataclass(frozen=True)
class TlsParts:
    """Primitive TLS values for consumers that take paths and strings rather than an ``ssl.SSLContext``.

    Those consumers are libpq (``sslmode``/``sslrootcert``), librdkafka (``ssl.ca.location``,
    ``ssl.cipher.suites``, ``ssl.curves.list``) and ``requests``. Same posture as :func:`ssl_context`,
    and a consumer always verifies the peer certificate.
    """

    min_version: str  # "1.3"
    curves: list[str]  # preference order
    cipher_string: str  # the TLS 1.2 suites
    ca_paths: list[str] = field(default_factory=list)


def openssl_supports_pqc() -> bool:
    """Return True if the runtime OpenSSL ships the ML-KEM groups (>= 3.5)."""
    return ssl.OPENSSL_VERSION_INFO[:3] >= (3, 5, 0)


class ProfileUnavailableError(RuntimeError):
    """The runtime OpenSSL can't take a profile's groups or signature algorithms."""


@dataclass(frozen=True, slots=True)
class _ContextLists:
    """What one context sets: its profile's lists, then its exception's."""

    minimum: ssl.TLSVersion
    tls13_suites: str
    tls12_suites: str
    groups: str
    sigalgs: str


def _context_lists(profile: CryptoProfile, exception: TlsException | None, connection: str | None) -> _ContextLists:
    """Return ``profile``'s lists widened by ``exception``, logging the exception once.

    Raises:
        ValueError: A malformed ``tls.profiles`` cascade section, or an exception the profile refuses.
    """
    check_cascade()
    lists = profile.openssl_lists()
    minimum = ssl.TLSVersion[lists.min_protocol.replace(".", "_")]
    if exception is None:
        return _ContextLists(
            minimum, lists.tls13_ciphersuites, lists.tls12_ciphers or _TLS12_BOUND, lists.groups, lists.sigalgs
        )
    widening = widen(profile, exception)
    added = widening.openssl()
    widening.log_once(connection)
    return _ContextLists(
        minimum=ssl.TLSVersion.TLSv1_2 if added.tls12 else minimum,
        tls13_suites=":".join((lists.tls13_ciphersuites, *added.tls13_ciphers)),
        tls12_suites=":".join(s for s in (lists.tls12_ciphers, *added.tls12_ciphers) if s) or _TLS12_BOUND,
        groups=":".join((lists.groups, *added.groups)),
        sigalgs=":".join((lists.sigalgs, *added.sigalgs)),
    )


def _apply_lists(ctx: ssl.SSLContext, profile: CryptoProfile, lists: _ContextLists) -> None:
    """Set the floor, suites, groups and signature algorithms ``lists`` holds on ``ctx``.

    Raises:
        ProfileUnavailableError: OpenSSL refused the groups or signature algorithms.
    """
    ctx.minimum_version = lists.minimum
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    ctx.set_ciphersuites(lists.tls13_suites)
    # Narrows TLS 1.2 to the profile's suites and an exception's, ECDHE AES-256-GCM where neither has one.
    # nosemgrep: python.lang.security.audit.insecure-transport.ssl.no-set-ciphers.no-set-ciphers
    ctx.set_ciphers(lists.tls12_suites)
    # Tried on a throwaway context first, so a refusal never leaves ``ctx`` half set.
    try:
        _set_groups_and_sigalgs(ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT), lists)
    except ssl.SSLError as e:
        raise ProfileUnavailableError(
            f"TLS profile `{profile.value}` needs OpenSSL 3.5 or later with groups {lists.groups} and "
            f"signature algorithms {lists.sigalgs}, and {ssl.OPENSSL_VERSION} refused them: {e}"
        ) from e
    _set_groups_and_sigalgs(ctx, lists)


def _set_groups_and_sigalgs(ctx: ssl.SSLContext, lists: _ContextLists) -> None:
    """Set the groups and signature algorithms ``lists`` names on ``ctx``, for both ends of a handshake."""
    ctx.set_groups(lists.groups)
    ctx.set_server_sigalgs(lists.sigalgs)
    ctx.set_client_sigalgs(lists.sigalgs)


def ssl_context(
    profile: CryptoProfile = CryptoProfile.DEFAULT,
    *,
    cafile: str | None = None,
    capath: str | None = None,
    exception: TlsException | None = None,
    connection: str | None = None,
) -> ssl.SSLContext:
    """Mint a client ``ssl.SSLContext`` with the profile's posture, widened by ``exception``.

    Sets the version floor, the TLS 1.3 and 1.2 suites, the groups and the signature algorithms, and
    checks the peer certificate and hostname. Where OpenSSL refuses the groups or signature
    algorithms, as one before 3.5 does, it fails closed.

    Args:
        profile: The profile.
        cafile: CA file to trust in place of the system store.
        capath: CA directory to trust in place of the system store.
        exception: What this connection adds to the profile, logged once with its reason.
        connection: The peer, such as a URL, named in the exception's log line.

    Returns:
        The context.

    Raises:
        ValueError: The cascade's ``tls.profiles`` section is malformed, or ``exception`` doesn't
            resolve against the profile (:class:`TlsExceptionError`).
        ProfileUnavailableError: OpenSSL refused the groups or signature algorithms.
    """
    lists = _context_lists(profile, exception, connection)
    ctx = ssl.create_default_context(cafile=cafile, capath=capath)
    _apply_lists(ctx, profile, lists)
    return ctx


_CLIENT_AUTH = {"none": ssl.CERT_NONE, "optional": ssl.CERT_OPTIONAL, "required": ssl.CERT_REQUIRED}


def server_ssl_context(
    profile: CryptoProfile = CryptoProfile.DEFAULT,
    *,
    cert_file: str | os.PathLike[str],
    key_file: str | os.PathLike[str],
    ca_files: str | os.PathLike[str] | Iterable[str | os.PathLike[str]] = (),
    client_auth: str = "none",
    exception: TlsException | None = None,
    connection: str | None = None,
    reload_interval_secs: float = 30,
    metrics: Any = None,
) -> ssl.SSLContext:
    """Mint a server ``ssl.SSLContext`` with the profile's posture, for a TLS listener such as uvicorn's.

    The names are scalo-rs's ``ServerTlsConfig``. The floor, suites, groups and signature algorithms
    apply as :func:`ssl_context` applies them.

    A renewed certificate, key or client CA is served to new connections, and open ones carry on. Files
    that don't load leave the ones in service, with an error logged. The CAs, CRLs and certificates an
    app loads into the context survive a reload, as do its ALPN protocols and the settings in
    ``server_tls._KEPT_SETTINGS``. Any other change to it is lost at the first one.

    Args:
        profile: The profile.
        cert_file: PEM certificate chain, leaf first.
        key_file: PEM private key.
        ca_files: PEM CA files client certificates must chain to, one path or several.
        client_auth: ``none`` asks for no client certificate, ``optional`` checks one when presented,
            and ``required`` refuses a client without one.
        exception: What this listener adds to the profile, logged once with its reason.
        connection: The listener, named in the exception's log line, the expiry warning and the
            ``listener`` label.
        reload_interval_secs: The least time between looks at the files, which happen as a connection
            arrives. 0 loads them once.
        metrics: A ``MetricsManager``. It counts reloads as ``tls_certificate_reloads_total``, label
            ``result``, and holds the first expiry as ``tls_certificate_expiry_timestamp_seconds``,
            labels ``listener`` and ``certificate``.

    Returns:
        The context.

    Raises:
        ValueError: A client-only profile, an unknown ``client_auth``, ``optional`` or ``required`` with
            no ``ca_files``, a negative ``reload_interval_secs``, a malformed ``tls.profiles`` cascade
            section, or an exception the profile refuses.
        ProfileUnavailableError: OpenSSL refused the groups or signature algorithms.
        OSError: A certificate, key or CA file can't be read.
        ssl.SSLError: A certificate, key or CA file doesn't parse, or the key doesn't match.
    """
    profile = profile.for_server()
    verify_mode = _CLIENT_AUTH.get(client_auth)
    if verify_mode is None:
        raise ValueError(f"TLS: client_auth `{client_auth}`: expected none, optional or required")
    cas = [ca_files] if isinstance(ca_files, str | os.PathLike) else list(ca_files)
    # A reload reads the files again, after the app may have changed directory.
    cert_file, key_file = Path(cert_file).absolute(), Path(key_file).absolute()
    cas = [Path(ca).absolute() for ca in cas]
    if verify_mode is not ssl.CERT_NONE and not cas:
        raise ValueError(f"TLS: client_auth `{client_auth}` needs `ca_files`")
    if not reload_interval_secs >= 0:
        raise ValueError(f"TLS: reload_interval_secs {reload_interval_secs}: expected 0 or more")
    if verify_mode is ssl.CERT_NONE:
        cas = []
    lists = _context_lists(profile, exception, connection)

    def load(ctx: ssl.SSLContext, password: Callable[[], str] | None = None) -> None:
        _apply_lists(ctx, profile, lists)
        ctx.load_cert_chain(cert_file, key_file, password)
        for ca in cas:
            ctx.load_verify_locations(cafile=ca)
        ctx.verify_mode = verify_mode

    reloading = ReloadingServerContext(ssl.PROTOCOL_TLS_SERVER)
    reloading.watch(load, [cert_file, key_file, *cas], reload_interval_secs, metrics, connection)
    return reloading


# The group names TlsParts and the infra emitters print, which Envoy and the cloud load balancers use.
_DISPLAY_GROUPS = {"secp384r1": "P-384", "secp256r1": "P-256"}


def tls_parts(profile: CryptoProfile = CryptoProfile.DEFAULT, *, ca_paths: list[str] | None = None) -> TlsParts:
    """Emit the primitives form for path- and string-based consumers.

    Raises:
        ValueError: The cascade's ``tls.profiles`` section is malformed.
    """
    check_cascade()
    lists = profile.openssl_lists()
    return TlsParts(
        min_version=lists.min_protocol.removeprefix("TLSv"),
        curves=[_DISPLAY_GROUPS.get(group, group) for group in lists.groups.split(":")],
        cipher_string=lists.tls12_ciphers or _TLS12_BOUND,
        ca_paths=list(ca_paths or []),
    )


def warn_if_downgraded(profile: CryptoProfile, negotiated_version: ssl.TLSVersion | None, peer: str) -> None:
    """Warn if a completed handshake negotiated TLS 1.2."""
    if negotiated_version == ssl.TLSVersion.TLSv1_2:
        logger.warning("TLS negotiated 1.2 to %s on profile %s, below the preferred 1.3", peer, profile.value)


# --- Config-emitter mint form ------------------------------------------------
# The same posture, emitted as infra/IaC config for the layers that are not a
# code library at all - Envoy, Terraform, a cloud load balancer.


def emit_envoy_client_traffic_policy(profile: CryptoProfile = CryptoProfile.DEFAULT) -> str:
    """Emit the Envoy Gateway ClientTrafficPolicy ``tls`` block for a profile.

    Raises:
        ValueError: A client-only profile.
    """
    p = tls_parts(profile.for_server())
    curves = "\n".join(f"      - {g}" for g in p.curves)
    ciphers = "\n".join(f"      - {c}" for c in p.cipher_string.split(":"))
    return f'tls:\n  minVersion: "{p.min_version}"\n  maxVersion: "1.3"\n  ecdhCurves:\n{curves}\n  ciphers:\n{ciphers}'


def emit_terraform_tfvars(profile: CryptoProfile = CryptoProfile.DEFAULT) -> str:
    """Emit terraform.tfvars for a TLS module from a profile.

    Raises:
        ValueError: A client-only profile.
    """
    p = tls_parts(profile.for_server())
    curves = ", ".join(f'"{g}"' for g in p.curves)
    return f'tls_min_version = "{p.min_version}"\ntls_ecdh_curves = [{curves}]\ntls_ciphers     = "{p.cipher_string}"\n'


def emit_aws_lb_ssl_policy(profile: CryptoProfile = CryptoProfile.DEFAULT) -> tuple[str, list[str]]:
    """Pick the closest AWS ALB/NLB named ``ssl_policy`` and the deltas it cannot express.

    Named bundles are not a-la-carte, so the deltas are RECORDED, not hidden
    (the managed-service caveat, machine-readable).

    Raises:
        ValueError: A client-only profile.
    """
    p = tls_parts(profile.for_server())
    name = "ELBSecurityPolicy-TLS13-1-3-2021-06" if p.min_version == "1.3" else "ELBSecurityPolicy-TLS13-1-2-2021-06"
    deltas = [
        "also admits AES-128-GCM and ChaCha20-Poly1305 (the profile offers AES-256-GCM only)",
        "also admits X25519 ECDHE, which no profile offers",
        "no ML-KEM at the AWS edge yet - classical only on this hop",
    ]
    return name, deltas


__all__ = [
    "CryptoProfile",
    "ExceptionAxis",
    "OpenSslLists",
    "ProfileLists",
    "ProfileUnavailableError",
    "TlsException",
    "TlsExceptionError",
    "TlsParts",
    "emit_aws_lb_ssl_policy",
    "emit_envoy_client_traffic_policy",
    "emit_terraform_tfvars",
    "exception_from_config",
    "openssl_supports_pqc",
    "server_ssl_context",
    "ssl_context",
    "tls_parts",
    "warn_if_downgraded",
]
