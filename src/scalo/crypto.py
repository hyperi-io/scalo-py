"""TLS profiles, which every scalo TLS client selects by name.

A client names a :class:`CryptoProfile` and inherits its TLS versions, suites, key-exchange groups and
signature algorithms. It never assembles a cipher or curve list itself. The profiles are scalo-rs's,
and every one offers TLS_AES_256_GCM_SHA384 alone on TLS 1.3:

| Profile | TLS | Groups, in order |
| --- | --- | --- |
| ``standard`` (default) | 1.3, and 1.2 only with ``allow_tls12`` | X25519MLKEM768, SecP256r1MLKEM768, MLKEM1024, P-384, P-256 |
| ``cnsa2`` | 1.3 only | MLKEM1024, SecP384r1MLKEM1024, P-384 |
| ``cnsa2-strict`` | 1.3 only | MLKEM1024 |

TLS 1.2 is a profile setting, read from the config cascade for every client that names the profile.
Only ``standard`` takes it:

```yaml
tls:
  profiles:
    standard:
      allow_tls12: true
```

The retired names ``strong``, ``commercial``, ``prod`` and ``devtest`` load as ``standard``, and
``highsec`` as ``cnsa2``, each with one warning per process. Any other name raises ``ValueError``.
Certificate verification is always on.

One profile mints a client :class:`ssl.SSLContext` with :func:`ssl_context`, which httpx, aiohttp,
urllib3, asyncpg and aiokafka take as it is, a server one with :func:`server_ssl_context`, and the
:class:`TlsParts` primitives (paths and strings) for libpq, librdkafka and the config emitters. :meth:`CryptoProfile.openssl_lists` gives the profile in OpenSSL 3.5's names.

Each context takes its profile's lists, groups and signature algorithms included, through Python
3.15's per-context setters. Where OpenSSL refuses them, as one before 3.5 does, the cnsa2 profiles fail
closed and ``standard`` takes OpenSSL's defaults with one warning.
"""

import enum
import logging
import os
import ssl
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

logger = logging.getLogger(__name__)

_TLS13_SUITES = "TLS_AES_256_GCM_SHA384"
_TLS12_SUITES = "ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384"
_CHOICES = "choose standard, cnsa2 or cnsa2-strict"
_TLS12_ESCAPE = "a TLS 1.2 peer needs tls.profiles.standard.allow_tls12: true"

# Warnings fire once per process, keyed to avoid log spam. Tests clear the set.
_warned_once: set[str] = set()


def _warn_once(key: str, msg: str, *args: object) -> None:
    """Log a warning at most once per process, keyed to avoid spam."""
    if key in _warned_once:
        return
    _warned_once.add(key)
    logger.warning(msg, *args)


class PqcMode(enum.Enum):
    """Post-quantum key-exchange stance."""

    PREFER = "prefer"  # hybrid preferred, classical fallback
    REQUIRE = "require"  # post-quantum first, as the cnsa2 profiles' MLKEM1024


@dataclass(frozen=True, slots=True)
class OpenSslLists:
    """A profile in OpenSSL 3.5's names, from :meth:`CryptoProfile.openssl_lists`.

    Attributes:
        apply_groups_and_sigalgs: Whether scalo-rs's Kafka clients set ``groups`` and ``sigalgs`` on
            librdkafka. False for ``standard``, which leaves them to OpenSSL there. An in-process
            context sets them on every profile.
        min_protocol: The lowest version as OpenSSL's ``MinProtocol`` takes it, ``TLSv1.3`` or
            ``TLSv1.2``.
        tls13_ciphersuites: The TLS 1.3 suites, for OpenSSL's ``Ciphersuites``.
        tls12_ciphers: The TLS 1.2 suites, for OpenSSL's cipher list. Empty with TLS 1.2 off.
        groups: The key-exchange groups, most preferred first.
        sigalgs: The signature algorithms by their TLS 1.3 names.
    """

    apply_groups_and_sigalgs: bool
    min_protocol: str
    tls13_ciphersuites: str
    tls12_ciphers: str
    groups: str
    sigalgs: str


class CryptoProfile(enum.Enum):
    """A named TLS profile. ``STANDARD`` is the default.

    ``CryptoProfile("strong")`` and the other retired names load as their successor with one warning
    per process, and ``fips`` or an unknown name raises ``ValueError``.
    """

    STANDARD = "standard"
    CNSA2 = "cnsa2"
    CNSA2_STRICT = "cnsa2-strict"

    @classmethod
    def _missing_(cls, value: object) -> CryptoProfile:
        """Load a retired name as its successor, warning once.

        Raises:
            ValueError: ``fips``, which needs a FIPS 140-3 build, or a name no profile has.
        """
        if value == "fips":
            raise ValueError(
                f"TLS profile `fips` needs a FIPS 140-3 build of scalo, and this build is not one: {_CHOICES}"
            )
        if isinstance(value, str) and value in _RETIRED:
            return _load_retired(value)
        raise ValueError(f"unknown TLS profile `{value}`: {_CHOICES}")

    @classmethod
    def parse(cls, name: str) -> CryptoProfile:
        """Read a profile name as config gives it.

        Args:
            name: ``standard``, ``cnsa2`` or ``cnsa2-strict``, or a retired name, which warns once.

        Returns:
            The profile.

        Raises:
            ValueError: ``fips``, which needs a FIPS 140-3 build, or a name no profile has.
        """
        return cls(name)

    def wider(self) -> CryptoProfile | None:
        """Return the profile to try when a peer refuses every suite and group this one offers, or None."""
        return {CryptoProfile.CNSA2_STRICT: CryptoProfile.CNSA2, CryptoProfile.CNSA2: CryptoProfile.STANDARD}.get(self)

    def has_tls12(self) -> bool:
        """Return whether the profile can turn TLS 1.2 on at all."""
        return self is CryptoProfile.STANDARD

    @property
    def fails_closed(self) -> bool:
        """Whether a context refuses to build where OpenSSL can't take the profile's groups and signatures."""
        return self is not CryptoProfile.STANDARD

    @property
    def tls_floor(self) -> ssl.TLSVersion:
        """Minimum TLS version the profile negotiates under the cascade's ``tls.profiles``.

        Raises:
            ValueError: The ``tls.profiles`` section is malformed.
        """
        allow_tls12 = TlsProfiles.from_cascade().allow_tls12(self)
        return ssl.TLSVersion.TLSv1_2 if allow_tls12 else ssl.TLSVersion.TLSv1_3

    @property
    def pqc(self) -> PqcMode:
        """Post-quantum stance: the cnsa2 profiles lead with MLKEM1024, standard prefers a hybrid."""
        return PqcMode.PREFER if self is CryptoProfile.STANDARD else PqcMode.REQUIRE

    def openssl_lists(self, allow_tls12: bool) -> OpenSslLists:
        """Return the profile in OpenSSL 3.5's names, with TLS 1.2 on where asked and the profile has it.

        Args:
            allow_tls12: Turn TLS 1.2 on. A profile without TLS 1.2 ignores it.

        Returns:
            The lists, the same algorithms in the same order scalo-rs offers.
        """
        tls12 = allow_tls12 and self.has_tls12()
        groups, sigalgs = _OPENSSL_GROUPS_AND_SIGALGS[self]
        return OpenSslLists(
            apply_groups_and_sigalgs=self is not CryptoProfile.STANDARD,
            min_protocol="TLSv1.2" if tls12 else "TLSv1.3",
            tls13_ciphersuites=_TLS13_SUITES,
            tls12_ciphers=_TLS12_SUITES if tls12 else "",
            groups=groups,
            sigalgs=sigalgs,
        )


_OPENSSL_GROUPS_AND_SIGALGS = {
    CryptoProfile.STANDARD: (
        "X25519MLKEM768:SecP256r1MLKEM768:MLKEM1024:secp384r1:prime256v1",
        "ecdsa_secp384r1_sha384:ecdsa_secp256r1_sha256:ecdsa_secp521r1_sha512:"
        "rsa_pss_rsae_sha512:rsa_pss_rsae_sha384:rsa_pss_rsae_sha256:"
        "rsa_pkcs1_sha512:rsa_pkcs1_sha384:rsa_pkcs1_sha256:"
        "mldsa44:mldsa65:mldsa87",
    ),
    CryptoProfile.CNSA2: ("MLKEM1024:SecP384r1MLKEM1024:secp384r1", "ecdsa_secp384r1_sha384:mldsa87"),
    CryptoProfile.CNSA2_STRICT: ("MLKEM1024", "mldsa87"),
}

# The group names TlsParts and the infra emitters print, which Envoy and the cloud load balancers use.
_DISPLAY_GROUPS = {"secp384r1": "P-384", "prime256v1": "P-256"}

# Each retired name, the profile it loads as, and what a peer it cuts off needs.
_RETIRED = {
    "strong": (CryptoProfile.STANDARD, _TLS12_ESCAPE),
    "commercial": (CryptoProfile.STANDARD, _TLS12_ESCAPE),
    "prod": (CryptoProfile.STANDARD, _TLS12_ESCAPE),
    "devtest": (CryptoProfile.STANDARD, _TLS12_ESCAPE),
    "highsec": (CryptoProfile.CNSA2, "a peer without a P-384 certificate needs profile standard on that connection"),
}


def _load_retired(name: str) -> CryptoProfile:
    """Return the profile retired ``name`` loads as, warning the first time the process reads it."""
    loads_as, escape = _RETIRED[name]
    _warn_once(
        f"retired:{name}",
        "TLS profile `%s` is retired and loads as `%s`: name `%s` instead, and %s",
        name,
        loads_as.value,
        loads_as.value,
        escape,
    )
    return loads_as


@dataclass(frozen=True, slots=True)
class ProfileOptions:
    """Settings one profile takes from the ``tls.profiles`` cascade section.

    Attributes:
        allow_tls12: Negotiate TLS 1.2 with a peer that has no TLS 1.3, on the profile's own TLS 1.2
            suites.
    """

    allow_tls12: bool


@dataclass(frozen=True, slots=True)
class TlsProfiles:
    """The ``tls.profiles`` cascade section: per-profile settings for every client that names the profile.

    Both default to TLS 1.3 only. ``cnsa2`` refuses ``allow_tls12``, and ``cnsa2-strict`` takes no
    settings.

    Attributes:
        standard: The ``standard`` profile.
        cnsa2: The ``cnsa2`` profile.
    """

    standard: ProfileOptions = ProfileOptions(allow_tls12=False)
    cnsa2: ProfileOptions = ProfileOptions(allow_tls12=False)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> TlsProfiles:
        """Read a ``tls.profiles`` section over the defaults: a profile it leaves out keeps its default.

        A retired ``strong`` or ``commercial`` entry sets ``standard`` with the retired-name warning,
        and a ``standard`` entry wins over both, then ``strong`` over ``commercial``.

        Raises:
            ValueError: An unknown profile or field, a missing or non-bool ``allow_tls12``, or
                ``allow_tls12`` on cnsa2.
        """
        entries: dict[str, ProfileOptions] = {}
        for name, options in raw.items():
            name = str(name).lower()
            if name not in ("standard", "cnsa2", "strong", "commercial"):
                raise ValueError(f"TLS profiles: unknown field `{name}`, expected one of standard, cnsa2")
            if not isinstance(options, Mapping):
                raise ValueError(f"TLS profiles: {name} is not a mapping")
            fields = {str(key).lower(): value for key, value in options.items()}
            unknown = sorted(set(fields) - {"allow_tls12"})
            if unknown:
                raise ValueError(f"TLS profiles: {name}: unknown field `{unknown[0]}`, expected `allow_tls12`")
            allow = fields.get("allow_tls12")
            if not isinstance(allow, bool):
                raise ValueError(f"TLS profiles: {name}: allow_tls12 must be true or false")
            entries[name] = ProfileOptions(allow_tls12=allow)
        for retired in ("strong", "commercial"):
            if retired in entries:
                _load_retired(retired)
        defaults = cls()
        standard = entries.get("standard") or entries.get("strong") or entries.get("commercial")
        profiles = cls(standard=standard or defaults.standard, cnsa2=entries.get("cnsa2", defaults.cnsa2))
        profiles.validate()
        return profiles

    @classmethod
    def from_cascade(cls) -> TlsProfiles:
        """Read the cascade's ``tls.profiles`` section, the defaults when it has none.

        Raises:
            ValueError: The section is malformed (see :meth:`from_mapping`).
        """
        raw = _cascade_value("tls.profiles")
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping):
            raise ValueError("TLS profiles: tls.profiles is not a mapping")
        return cls.from_mapping(raw)

    def validate(self) -> None:
        """Refuse settings no profile can honour.

        Raises:
            ValueError: ``allow_tls12`` on cnsa2, which has no TLS 1.2 suite.
        """
        if self.cnsa2.allow_tls12:
            raise ValueError("TLS profiles: cnsa2 is TLS 1.3 only, so it takes no allow_tls12")

    def allow_tls12(self, profile: CryptoProfile) -> bool:
        """Return whether ``profile`` negotiates TLS 1.2 under these settings."""
        return profile is CryptoProfile.STANDARD and self.standard.allow_tls12

    def with_tls12(self, profile: CryptoProfile, allow: bool) -> TlsProfiles:
        """Return these settings with ``allow_tls12`` set on ``profile``.

        Raises:
            ValueError: ``profile`` is cnsa2-strict, which takes no settings.
        """
        if profile is CryptoProfile.CNSA2_STRICT:
            raise ValueError("TLS profiles: cnsa2-strict takes no settings")
        return replace(self, **{profile.value: ProfileOptions(allow_tls12=allow)})


def _cascade_value(key: str) -> Any:
    """Return the cascade's value at dotted ``key``, None when it has none."""
    from scalo.config import settings

    return settings.get(key, None)


@dataclass(frozen=True)
class TlsParts:
    """Primitive TLS values for consumers that take paths and strings rather than an ``ssl.SSLContext``.

    Those consumers are libpq (``sslmode``/``sslrootcert``), librdkafka (``ssl.ca.location``,
    ``ssl.cipher.suites``, ``ssl.curves.list``) and ``requests``. Same posture as :func:`ssl_context`,
    and a consumer always verifies the peer certificate.
    """

    min_version: str  # "1.2" | "1.3"
    curves: list[str]  # preference order
    cipher_string: str  # the TLS 1.2 suites
    ca_paths: list[str] = field(default_factory=list)


def openssl_supports_pqc() -> bool:
    """Return True if the runtime OpenSSL ships the ML-KEM groups (>= 3.5)."""
    return ssl.OPENSSL_VERSION_INFO[:3] >= (3, 5, 0)


class ProfileUnavailableError(RuntimeError):
    """The runtime OpenSSL can't take a fail-closed profile's groups or signature algorithms."""


def _apply_lists(ctx: ssl.SSLContext, profile: CryptoProfile, lists: OpenSslLists) -> None:
    """Set the profile's floor, suites, groups and signature algorithms on ``ctx``.

    Raises:
        ProfileUnavailableError: OpenSSL refused a cnsa2 profile's groups or signature algorithms.
    """
    ctx.minimum_version = _TLS_VERSIONS[lists.min_protocol]
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    ctx.set_ciphersuites(lists.tls13_ciphersuites)
    # Narrows TLS 1.2 to the profile's ECDHE AES-256-GCM suites, a subset of the stdlib default list.
    # nosemgrep: python.lang.security.audit.insecure-transport.ssl.no-set-ciphers.no-set-ciphers
    ctx.set_ciphers(_TLS12_SUITES)
    # Tried on a throwaway context first, so a refusal leaves ``ctx`` on OpenSSL's lists, not half of each.
    try:
        _set_groups_and_sigalgs(ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT), lists)
    except ssl.SSLError as e:
        if profile.fails_closed:
            raise ProfileUnavailableError(
                f"TLS profile `{profile.value}` needs OpenSSL 3.5 or later with groups {lists.groups} and "
                f"signature algorithms {lists.sigalgs}, and {ssl.OPENSSL_VERSION} refused them: {e}"
            ) from e
        _warn_once(
            "pqc",
            "TLS profile %s falls back to OpenSSL's groups and signature algorithms: %s refused the profile's (%s), "
            "so connections use classical key exchange",
            profile.value,
            ssl.OPENSSL_VERSION,
            e,
        )
        return
    _set_groups_and_sigalgs(ctx, lists)


def _set_groups_and_sigalgs(ctx: ssl.SSLContext, lists: OpenSslLists) -> None:
    """Set the groups and signature algorithms ``lists`` names on ``ctx``, for both ends of a handshake."""
    ctx.set_groups(lists.groups)
    ctx.set_server_sigalgs(lists.sigalgs)
    ctx.set_client_sigalgs(lists.sigalgs)


def _lists(profile: CryptoProfile) -> OpenSslLists:
    """Return the profile's OpenSSL lists under the cascade's ``tls.profiles``."""
    return profile.openssl_lists(TlsProfiles.from_cascade().allow_tls12(profile))


_TLS_VERSIONS = {"TLSv1.2": ssl.TLSVersion.TLSv1_2, "TLSv1.3": ssl.TLSVersion.TLSv1_3}


def ssl_context(
    profile: CryptoProfile = CryptoProfile.STANDARD,
    *,
    cafile: str | None = None,
    capath: str | None = None,
) -> ssl.SSLContext:
    """Mint a client ``ssl.SSLContext`` with the profile's posture (the object form).

    Sets the version floor, the TLS 1.3 and 1.2 suites, the groups and the signature algorithms, and
    checks the peer certificate and hostname. Where OpenSSL refuses the groups or signature algorithms,
    as one before 3.5 does, the cnsa2 profiles fail closed and ``standard`` takes OpenSSL's with one
    warning.

    Args:
        profile: The profile.
        cafile: CA file to trust in place of the system store.
        capath: CA directory to trust in place of the system store.

    Returns:
        The context.

    Raises:
        ValueError: The cascade's ``tls`` section is malformed.
        ProfileUnavailableError: OpenSSL refused a cnsa2 profile's groups or signature algorithms.
    """
    lists = _lists(profile)
    ctx = ssl.create_default_context(cafile=cafile, capath=capath)
    _apply_lists(ctx, profile, lists)
    return ctx


_CLIENT_AUTH = {"none": ssl.CERT_NONE, "optional": ssl.CERT_OPTIONAL, "required": ssl.CERT_REQUIRED}


def server_ssl_context(
    profile: CryptoProfile = CryptoProfile.STANDARD,
    *,
    cert_file: str | os.PathLike[str],
    key_file: str | os.PathLike[str],
    ca_files: str | os.PathLike[str] | Iterable[str | os.PathLike[str]] = (),
    client_auth: str = "none",
) -> ssl.SSLContext:
    """Mint a server ``ssl.SSLContext`` with the profile's posture, for a TLS listener such as uvicorn's.

    The names are scalo-rs's ``ServerTlsConfig``. The profile's floor, suites, groups and signature
    algorithms apply as :func:`ssl_context` applies them, and a cnsa2 profile fails closed.

    Args:
        profile: The profile.
        cert_file: PEM certificate chain, leaf first.
        key_file: PEM private key.
        ca_files: PEM CA files client certificates must chain to, one path or several.
        client_auth: ``none`` asks for no client certificate, ``optional`` checks one when presented,
            and ``required`` refuses a client without one.

    Returns:
        The context.

    Raises:
        ValueError: An unknown ``client_auth``, ``optional`` or ``required`` with no ``ca_files``, or a
            malformed ``tls`` cascade section.
        ProfileUnavailableError: OpenSSL refused a cnsa2 profile's groups or signature algorithms.
        OSError: A certificate, key or CA file can't be read.
        ssl.SSLError: A certificate, key or CA file doesn't parse, or the key doesn't match.
    """
    verify_mode = _CLIENT_AUTH.get(client_auth)
    if verify_mode is None:
        raise ValueError(f"TLS: client_auth `{client_auth}`: expected none, optional or required")
    cas = [ca_files] if isinstance(ca_files, str | os.PathLike) else list(ca_files)
    if verify_mode is not ssl.CERT_NONE and not cas:
        raise ValueError(f"TLS: client_auth `{client_auth}` needs `ca_files`")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    _apply_lists(ctx, profile, _lists(profile))
    ctx.load_cert_chain(cert_file, key_file)
    if verify_mode is not ssl.CERT_NONE:
        for ca in cas:
            ctx.load_verify_locations(cafile=ca)
        ctx.verify_mode = verify_mode
    return ctx


def tls_parts(profile: CryptoProfile = CryptoProfile.STANDARD, *, ca_paths: list[str] | None = None) -> TlsParts:
    """Emit the primitives form for path- and string-based consumers.

    Raises:
        ValueError: The cascade's ``tls`` section is malformed.
    """
    lists = _lists(profile)
    return TlsParts(
        min_version=lists.min_protocol.removeprefix("TLSv"),
        curves=[_DISPLAY_GROUPS.get(group, group) for group in lists.groups.split(":")],
        cipher_string=_TLS12_SUITES,
        ca_paths=list(ca_paths or []),
    )


def warn_if_downgraded(profile: CryptoProfile, negotiated_version: ssl.TLSVersion | None, peer: str) -> None:
    """Warn if a completed handshake negotiated TLS 1.2."""
    if negotiated_version == ssl.TLSVersion.TLSv1_2:
        logger.warning("TLS negotiated 1.2 to %s on profile %s, below the preferred 1.3", peer, profile.value)


# --- Config-emitter mint form ------------------------------------------------
# The same posture, emitted as infra/IaC config for the layers that are not a
# code library at all - Envoy, Terraform, a cloud load balancer.


def emit_envoy_client_traffic_policy(profile: CryptoProfile = CryptoProfile.STANDARD) -> str:
    """Emit the Envoy Gateway ClientTrafficPolicy ``tls`` block for a profile."""
    p = tls_parts(profile)
    curves = "\n".join(f"      - {g}" for g in p.curves)
    ciphers = "\n".join(f"      - {c}" for c in p.cipher_string.split(":"))
    return f'tls:\n  minVersion: "{p.min_version}"\n  maxVersion: "1.3"\n  ecdhCurves:\n{curves}\n  ciphers:\n{ciphers}'


def emit_terraform_tfvars(profile: CryptoProfile = CryptoProfile.STANDARD) -> str:
    """Emit terraform.tfvars for a TLS module from a profile."""
    p = tls_parts(profile)
    curves = ", ".join(f'"{g}"' for g in p.curves)
    return f'tls_min_version = "{p.min_version}"\ntls_ecdh_curves = [{curves}]\ntls_ciphers     = "{p.cipher_string}"\n'


def emit_aws_lb_ssl_policy(profile: CryptoProfile = CryptoProfile.STANDARD) -> tuple[str, list[str]]:
    """Pick the closest AWS ALB/NLB named ``ssl_policy`` and the deltas it cannot express.

    Named bundles are not a-la-carte, so the deltas are RECORDED, not hidden
    (the managed-service caveat, machine-readable).
    """
    p = tls_parts(profile)
    name = "ELBSecurityPolicy-TLS13-1-3-2021-06" if p.min_version == "1.3" else "ELBSecurityPolicy-TLS13-1-2-2021-06"
    deltas = [
        "also admits AES-128-GCM and ChaCha20-Poly1305 (the profile offers AES-256-GCM only)",
        "also admits X25519 ECDHE, which no profile offers",
        "no ML-KEM at the AWS edge yet - classical only on this hop",
    ]
    return name, deltas


__all__ = [
    "CryptoProfile",
    "OpenSslLists",
    "PqcMode",
    "ProfileOptions",
    "ProfileUnavailableError",
    "TlsParts",
    "TlsProfiles",
    "emit_aws_lb_ssl_policy",
    "emit_envoy_client_traffic_policy",
    "emit_terraform_tfvars",
    "openssl_supports_pqc",
    "server_ssl_context",
    "ssl_context",
    "tls_parts",
    "warn_if_downgraded",
]
