"""TLS profiles, which every scalo TLS client selects by name.

A client names a :class:`CryptoProfile` and inherits its TLS versions, TLS 1.2 suites and key-exchange
groups. It never assembles a cipher or curve list itself. The profiles are scalo-rs's:

| Profile | TLS | TLS 1.2 suites | Groups, in order |
| --- | --- | --- | --- |
| ``strong`` (default) | 1.3 and 1.2, 1.3 only with ``allow_tls12: false`` | ECDHE AES-256-GCM | X25519MLKEM768, SecP256r1MLKEM768, P-384, X25519, P-256 |
| ``commercial`` | 1.3 and 1.2 | the six ECDHE AEAD suites | X25519MLKEM768, X25519, P-256, P-384 |
| ``cnsa2`` | 1.3 only | none | MLKEM1024, P-384 |

TLS 1.2 is a profile setting, read from the config cascade for every client that names the profile:

```yaml
tls:
  profiles:
    strong:
      allow_tls12: false
```

One profile mints an :class:`ssl.SSLContext`, which httpx, aiohttp, urllib3, asyncpg and aiokafka take as
it is, and the :class:`TlsParts` primitives (paths and strings) for libpq, librdkafka and the config
emitters.

**What Python's ssl can't set.** The version floor, the TLS 1.2 suites and certificate checks are set
here. The TLS 1.3 suites, the key-exchange groups and the signature algorithms are not: CPython's
``ssl`` has no API for them, so the SSLContext form takes OpenSSL's defaults. On OpenSSL 3.5 those
are strong's TLS 1.3 suites in strong's order, with X25519MLKEM768 offered first. cnsa2's
AES-256-GCM-only TLS 1.3 list and its MLKEM1024 group can't be forced, and below OpenSSL 3.5 there is
no post-quantum group at all. The primitives carry each profile's groups for a consumer that can set
them, such as librdkafka's ``ssl.curves.list``.

**Two escape valves, both cascade keys.** ``tls.verify: false`` drops the peer-certificate check and
keeps the floor, for self-signed dev and test infra. ``tls.allow_weak: true`` drops the floor to TLS
1.0 with permissive ciphers, for a legacy peer until it is fixed, and cnsa2 refuses it. Each logs one
warning per process, and an explicit ``verify=`` or ``allow_weak=`` argument wins per client.
"""

import enum
import logging
import os
import ssl
import warnings
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

logger = logging.getLogger(__name__)

_STRONG_TLS12 = "ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384"
_COMMERCIAL_TLS12 = (
    "ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-ECDSA-CHACHA20-POLY1305:"
    "ECDHE-RSA-AES256-GCM-SHA384:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-RSA-CHACHA20-POLY1305"
)
_WEAK_CIPHERS = "DEFAULT:@SECLEVEL=0"

# The cascade keys that replace the env valves, and the env names that still work for one release.
_VERIFY_KEY = "tls.verify"
_ALLOW_WEAK_KEY = "tls.allow_weak"
_TLS_VERIFY_ENV = "SCALO_TLS_VERIFY"
_TLS_ALLOW_WEAK_ENV = "SCALO_TLS_ALLOW_WEAK"
_TRUE = frozenset({"true", "1", "yes", "on"})
_FALSE = frozenset({"false", "0", "no", "off"})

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
    REQUIRE = "require"  # post-quantum first, as cnsa2's MLKEM1024
    OFF = "off"  # classical only


class CryptoProfile(enum.Enum):
    """A named TLS profile. ``STRONG`` is the default.

    ``PROD``, ``HIGHSEC`` and ``DEVTEST`` are deprecated names, each mapped onto the profile closest
    to it (:attr:`canonical`) with one warning per process when a context is minted from it.
    """

    STRONG = "strong"
    COMMERCIAL = "commercial"
    CNSA2 = "cnsa2"
    PROD = "prod"
    HIGHSEC = "highsec"
    DEVTEST = "devtest"

    @classmethod
    def parse(cls, name: str) -> CryptoProfile:
        """Read a profile name as config gives it.

        Args:
            name: ``strong``, ``commercial`` or ``cnsa2``, or a deprecated name, which warns once.

        Returns:
            The profile, its deprecated names mapped.

        Raises:
            ValueError: ``fips``, which needs a FIPS 140-3 build, or a name no profile has.
        """
        if name == "fips":
            raise ValueError(
                "TLS profile `fips` needs a FIPS 140-3 build of scalo, and this build is not one: "
                "choose strong, commercial or cnsa2"
            )
        try:
            profile = cls(name)
        except ValueError:
            raise ValueError(f"unknown TLS profile `{name}`: choose strong, commercial or cnsa2") from None
        return _select(profile)[0]

    @property
    def canonical(self) -> CryptoProfile:
        """The profile this name selects: itself, or for a deprecated name the profile it maps onto."""
        return _ALIASES.get(self, self)

    def wider(self) -> CryptoProfile | None:
        """Return the profile to try when a peer refuses every suite and group this one offers, or None."""
        return {CryptoProfile.CNSA2: CryptoProfile.STRONG, CryptoProfile.STRONG: CryptoProfile.COMMERCIAL}.get(
            self.canonical
        )

    def has_tls12(self) -> bool:
        """Return whether the profile can turn TLS 1.2 on at all."""
        return self.canonical is not CryptoProfile.CNSA2

    @property
    def tls_floor(self) -> ssl.TLSVersion:
        """Minimum TLS version the profile negotiates under the cascade's ``tls.profiles``.

        Raises:
            ValueError: The ``tls.profiles`` section is malformed.
        """
        allow_tls12 = TlsProfiles.from_cascade().options(self).allow_tls12
        return ssl.TLSVersion.TLSv1_2 if allow_tls12 else ssl.TLSVersion.TLSv1_3

    @property
    def pqc(self) -> PqcMode:
        """Post-quantum stance: cnsa2 leads with MLKEM1024 alone, the others prefer a hybrid."""
        return PqcMode.REQUIRE if self.canonical is CryptoProfile.CNSA2 else PqcMode.PREFER

    @property
    def warn_on_downgrade(self) -> bool:
        """Whether a below-preferred negotiation warns. ``DEVTEST`` is the one name that keeps quiet."""
        return self is not CryptoProfile.DEVTEST


# Deprecated names, mapped onto the closest profile: prod and devtest had strong's TLS 1.2 suites.
_ALIASES = {
    CryptoProfile.PROD: CryptoProfile.STRONG,
    CryptoProfile.DEVTEST: CryptoProfile.STRONG,
    CryptoProfile.HIGHSEC: CryptoProfile.CNSA2,
}

_TLS12_CIPHERS = {
    CryptoProfile.STRONG: _STRONG_TLS12,
    CryptoProfile.COMMERCIAL: _COMMERCIAL_TLS12,
    CryptoProfile.CNSA2: _STRONG_TLS12,
}

_GROUPS = {
    CryptoProfile.STRONG: ["X25519MLKEM768", "SecP256r1MLKEM768", "P-384", "X25519", "P-256"],
    CryptoProfile.COMMERCIAL: ["X25519MLKEM768", "X25519", "P-256", "P-384"],
    CryptoProfile.CNSA2: ["MLKEM1024", "P-384"],
}

_PROFILE_NAMES = ("strong", "commercial", "cnsa2")


def _select(profile: CryptoProfile) -> tuple[CryptoProfile, bool]:
    """Return the profile a name selects, warning once for a deprecated one, and whether it keeps quiet."""
    canonical = profile.canonical
    if canonical is not profile:
        _warn_once(
            f"profile:{profile.value}",
            "TLS profile %s is deprecated and goes in the next release: use %s",
            profile.value,
            canonical.value,
        )
    return canonical, not profile.warn_on_downgrade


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

    ``strong`` and ``commercial`` default to TLS 1.3 and 1.2, ``cnsa2`` to TLS 1.3 only. ``cnsa2``
    refuses ``allow_tls12``. scalo-rs's ``strong`` is TLS 1.3 only, and scalo-py's follows next release.

    Attributes:
        strong: The ``strong`` profile.
        commercial: The ``commercial`` profile.
        cnsa2: The ``cnsa2`` profile.
    """

    strong: ProfileOptions = ProfileOptions(allow_tls12=True)
    commercial: ProfileOptions = ProfileOptions(allow_tls12=True)
    cnsa2: ProfileOptions = ProfileOptions(allow_tls12=False)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> TlsProfiles:
        """Read a ``tls.profiles`` section over the defaults: a profile it leaves out keeps its default.

        Raises:
            ValueError: An unknown profile or field, a missing or non-bool ``allow_tls12``, or
                ``allow_tls12`` on cnsa2.
        """
        profiles = cls()
        for name, options in raw.items():
            name = str(name).lower()
            if name not in _PROFILE_NAMES:
                raise ValueError(f"TLS profiles: unknown field `{name}`, expected one of strong, commercial, cnsa2")
            if not isinstance(options, Mapping):
                raise ValueError(f"TLS profiles: {name} is not a mapping")
            fields = {str(key).lower(): value for key, value in options.items()}
            unknown = sorted(set(fields) - {"allow_tls12"})
            if unknown:
                raise ValueError(f"TLS profiles: {name}: unknown field `{unknown[0]}`, expected `allow_tls12`")
            allow = fields.get("allow_tls12")
            if not isinstance(allow, bool):
                raise ValueError(f"TLS profiles: {name}: allow_tls12 must be true or false")
            profiles = profiles.with_tls12(CryptoProfile(name), allow)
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

    def options(self, profile: CryptoProfile) -> ProfileOptions:
        """Return the settings of ``profile``, a deprecated name read as the profile it maps onto."""
        return getattr(self, profile.canonical.value)

    def with_tls12(self, profile: CryptoProfile, allow: bool) -> TlsProfiles:
        """Return these settings with ``allow_tls12`` set on ``profile``."""
        return replace(self, **{profile.canonical.value: ProfileOptions(allow_tls12=allow)})


def _cascade_value(key: str) -> Any:
    """Return the cascade's value at dotted ``key``, None when it has none."""
    from scalo.config import settings

    return settings.get(key, None)


def _cascade_flag(key: str) -> bool | None:
    """Return the cascade's bool at ``key``, None when it has none.

    Raises:
        ValueError: The value is not a bool, nor text that reads as one.
    """
    value = _cascade_value(key)
    if value is None or isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE or text in _FALSE:
        return text in _TRUE
    raise ValueError(f"{key} must be true or false, not {value!r}")


def _deprecated_env(name: str, key: str) -> str | None:
    """Read a deprecated env valve, warning once that the cascade key replaces it."""
    value = os.environ.get(name)
    if value is not None:
        _warn_once(f"env:{name}", "%s is deprecated and goes in the next release: set %s in the config", name, key)
    return value


@dataclass(frozen=True)
class TlsParts:
    """Primitive TLS values for consumers that take paths and strings rather than an ``ssl.SSLContext``.

    Those consumers are libpq (``sslmode``/``sslrootcert``), librdkafka (``ssl.ca.location``,
    ``ssl.cipher.suites``, ``ssl.curves.list``) and ``requests``. Same posture as :func:`ssl_context`.
    """

    min_version: str  # "1.0" (allow_weak) | "1.2" | "1.3"
    curves: list[str]  # preference order
    cipher_string: str  # the TLS 1.2 suites
    ca_paths: list[str] = field(default_factory=list)
    verify: bool = True


def tls_verify_default() -> bool:
    """Return the default for certificate verification: the cascade's ``tls.verify``, true when unset.

    ``SCALO_TLS_VERIFY`` set falsey still turns it off for one release when the cascade has no value,
    with a deprecation warning.

    Raises:
        ValueError: ``tls.verify`` is not a bool.
    """
    configured = _cascade_flag(_VERIFY_KEY)
    if configured is not None:
        return configured
    legacy = _deprecated_env(_TLS_VERIFY_ENV, _VERIFY_KEY)
    return legacy is None or legacy.strip().lower() not in _FALSE


def tls_allow_weak() -> bool:
    """Return the default for the legacy weak floor: the cascade's ``tls.allow_weak``, false when unset.

    ``SCALO_TLS_ALLOW_WEAK`` set truthy still turns it on for one release when the cascade has no
    value, with a deprecation warning.

    Raises:
        ValueError: ``tls.allow_weak`` is not a bool.
    """
    configured = _cascade_flag(_ALLOW_WEAK_KEY)
    if configured is not None:
        return configured
    legacy = _deprecated_env(_TLS_ALLOW_WEAK_ENV, _ALLOW_WEAK_KEY)
    return legacy is not None and legacy.strip().lower() in _TRUE


def openssl_supports_pqc() -> bool:
    """Return True if the runtime OpenSSL ships the hybrid ML-KEM groups (>= 3.5).

    CPython's ``ssl`` has no API to set the group, so this only reports whether OpenSSL's default
    offers one.
    """
    return ssl.OPENSSL_VERSION_INFO[:3] >= (3, 5, 0)


def _warn_pqc_once(quiet: bool) -> None:
    if quiet or openssl_supports_pqc():
        return
    _warn_once(
        "pqc",
        "post-quantum TLS unavailable: OpenSSL %s < 3.5 has no ML-KEM; connections use classical key exchange",
        ssl.OPENSSL_VERSION,
    )


def _warn_verify_off_once(source: str) -> None:
    _warn_once(
        "verify_off",
        "TLS certificate verification is DISABLED (%s) - the cipher/version floor "
        "still applies, but the peer certificate is NOT checked. Dev/test only, "
        "NEVER production.",
        source,
    )


def _warn_weak_floor_once() -> None:
    _warn_once(
        "weak_floor",
        "TLS crypto floor RELAXED (%s) - accepting legacy TLS versions/ciphers a "
        "modern peer would reject. INSECURE: that is all the peer offers, so we "
        "accept it until you remediate, but the peer (not scalo) is the problem.",
        _ALLOW_WEAK_KEY,
    )


def _posture(profile: CryptoProfile, allow_weak: bool | None) -> tuple[str, str]:
    """Return the minimum TLS version (``"1.0"``, ``"1.2"`` or ``"1.3"``) and the TLS 1.2 suites for a profile."""
    if allow_weak is None:
        allow_weak = tls_allow_weak()
    if allow_weak and profile is CryptoProfile.CNSA2:
        _warn_once("weak_refused", "%s ignored: the cnsa2 profile refuses to weaken its floor", _ALLOW_WEAK_KEY)
        allow_weak = False
    if allow_weak:
        _warn_weak_floor_once()
        return "1.0", _WEAK_CIPHERS
    allow_tls12 = TlsProfiles.from_cascade().options(profile).allow_tls12
    return ("1.2" if allow_tls12 else "1.3"), _TLS12_CIPHERS[profile]


_TLS_VERSIONS = {"1.2": ssl.TLSVersion.TLSv1_2, "1.3": ssl.TLSVersion.TLSv1_3}


def ssl_context(
    profile: CryptoProfile = CryptoProfile.STRONG,
    *,
    cafile: str | None = None,
    capath: str | None = None,
    verify: bool | None = None,
    allow_weak: bool | None = None,
) -> ssl.SSLContext:
    """Mint an ``ssl.SSLContext`` with the profile's posture (the object form).

    Sets the version floor, the TLS 1.2 suites and certificate checks. The TLS 1.3 suites and the
    groups are OpenSSL's defaults (see the module docstring for why they can't be set here).

    Args:
        profile: The profile. A deprecated name maps onto its profile with one warning.
        cafile: CA file to trust in place of the system store.
        capath: CA directory to trust in place of the system store.
        verify: ``False`` drops the peer-certificate check and keeps the floor. ``None`` reads
            ``tls.verify``.
        allow_weak: ``True`` drops the floor to TLS 1.0 with permissive ciphers for a legacy peer.
            ``None`` reads ``tls.allow_weak``. cnsa2 refuses it.

    Returns:
        The context.

    Raises:
        ValueError: The cascade's ``tls`` section is malformed.
    """
    profile, quiet = _select(profile)
    min_version, ciphers = _posture(profile, allow_weak)
    ctx = ssl.create_default_context(cafile=cafile, capath=capath)
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    if min_version == "1.0":
        # The stdlib deprecates TLSv1 rightly, and the weak-floor warning is the real signal here.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            ctx.minimum_version = ssl.TLSVersion.TLSv1
        # Reached only through the tls.allow_weak / allow_weak=True opt-in, which cnsa2 refuses.
        try:
            # nosemgrep: python.lang.security.audit.insecure-transport.ssl.no-set-ciphers.no-set-ciphers
            ctx.set_ciphers(ciphers)
        except ssl.SSLError:  # pragma: no cover - depends on OpenSSL build
            # nosemgrep: python.lang.security.audit.insecure-transport.ssl.no-set-ciphers.no-set-ciphers
            ctx.set_ciphers("DEFAULT")
    else:
        ctx.minimum_version = _TLS_VERSIONS[min_version]
        # Narrows TLS 1.2 to the profile's ECDHE AEAD suites, a subset of the stdlib default list.
        # nosemgrep: python.lang.security.audit.insecure-transport.ssl.no-set-ciphers.no-set-ciphers
        ctx.set_ciphers(ciphers)
    if verify is None:
        verify = tls_verify_default()
    if not verify:
        # Order matters: CERT_NONE while check_hostname is True raises ValueError.
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        _warn_verify_off_once(f"verify=False / {_VERIFY_KEY}")
    _warn_pqc_once(quiet)
    return ctx


def tls_parts(
    profile: CryptoProfile = CryptoProfile.STRONG,
    *,
    ca_paths: list[str] | None = None,
    verify: bool | None = None,
    allow_weak: bool | None = None,
) -> TlsParts:
    """Emit the primitives form for path- and string-based consumers.

    ``verify`` and ``allow_weak`` read as :func:`ssl_context` reads them. ``TlsParts.verify`` is what a
    libpq ``sslmode``, a clickhouse-connect ``verify`` or librdkafka's
    ``enable.ssl.certificate.verification`` should follow.

    Raises:
        ValueError: The cascade's ``tls`` section is malformed.
    """
    profile, _ = _select(profile)
    min_version, ciphers = _posture(profile, allow_weak)
    if verify is None:
        verify = tls_verify_default()
    if not verify:
        _warn_verify_off_once(f"verify=False / {_VERIFY_KEY}")
    return TlsParts(
        min_version=min_version,
        curves=list(_GROUPS[profile]),
        cipher_string=ciphers,
        ca_paths=list(ca_paths or []),
        verify=verify,
    )


def warn_if_downgraded(profile: CryptoProfile, negotiated_version: ssl.TLSVersion | None, peer: str) -> None:
    """Warn if a completed handshake negotiated TLS 1.2.

    Python ``ssl`` exposes ``SSLSocket.version()`` but not the negotiated group, so (unlike scalo-rs)
    only the version is observable here.
    """
    canonical, quiet = _select(profile)
    if quiet:
        return
    if negotiated_version == ssl.TLSVersion.TLSv1_2:
        logger.warning("TLS negotiated 1.2 to %s on profile %s, below the preferred 1.3", peer, canonical.value)


# --- Config-emitter mint form ------------------------------------------------
# The same posture, emitted as infra/IaC config for the layers that are not a
# code library at all - Envoy, Terraform, a cloud load balancer.


def emit_envoy_client_traffic_policy(profile: CryptoProfile = CryptoProfile.STRONG) -> str:
    """Emit the Envoy Gateway ClientTrafficPolicy ``tls`` block for a profile."""
    p = tls_parts(profile)
    curves = "\n".join(f"      - {g}" for g in p.curves)
    ciphers = "\n".join(f"      - {c}" for c in p.cipher_string.split(":"))
    return f'tls:\n  minVersion: "{p.min_version}"\n  maxVersion: "1.3"\n  ecdhCurves:\n{curves}\n  ciphers:\n{ciphers}'


def emit_terraform_tfvars(profile: CryptoProfile = CryptoProfile.STRONG) -> str:
    """Emit terraform.tfvars for a TLS module from a profile."""
    p = tls_parts(profile)
    curves = ", ".join(f'"{g}"' for g in p.curves)
    return f'tls_min_version = "{p.min_version}"\ntls_ecdh_curves = [{curves}]\ntls_ciphers     = "{p.cipher_string}"\n'


def emit_aws_lb_ssl_policy(profile: CryptoProfile = CryptoProfile.STRONG) -> tuple[str, list[str]]:
    """Pick the closest AWS ALB/NLB named ``ssl_policy`` and the deltas it cannot express.

    Named bundles are not a-la-carte, so the deltas are RECORDED, not hidden
    (the managed-service caveat, machine-readable).
    """
    p = tls_parts(profile)
    name = "ELBSecurityPolicy-TLS13-1-3-2021-06" if p.min_version == "1.3" else "ELBSecurityPolicy-TLS13-1-2-2021-06"
    deltas = [
        "also admits AES-128-GCM (posture prefers AES-256-GCM only)",
        "also admits P-256 ECDHE (posture prefers P-384 + hybrid ML-KEM)",
        "no hybrid ML-KEM at the AWS edge yet - classical only on this hop",
    ]
    return name, deltas


__all__ = [
    "CryptoProfile",
    "PqcMode",
    "ProfileOptions",
    "TlsParts",
    "TlsProfiles",
    "emit_aws_lb_ssl_policy",
    "emit_envoy_client_traffic_policy",
    "emit_terraform_tfvars",
    "openssl_supports_pqc",
    "ssl_context",
    "tls_allow_weak",
    "tls_parts",
    "tls_verify_default",
    "warn_if_downgraded",
]
