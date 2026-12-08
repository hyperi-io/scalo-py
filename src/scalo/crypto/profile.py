# Project:   scalo
# File:      src/scalo/crypto/profile.py
# Purpose:   The TLS profiles every connection runs on, by name and by list
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""The three TLS profiles, their lists by IANA name, and the ``tls.profiles`` cascade check."""

import enum
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any


class CryptoProfile(enum.Enum):
    """A named TLS profile. ``DEFAULT`` is ``CNSA2``.

    ``PUBLIC_WEB`` is for clients only: cnsa2 first, then TLS 1.2, AES-128-GCM, X25519 and P-256, and
    the RSA and ECDSA chains public CAs issue. ``CryptoProfile("standard")`` and the other retired names
    raise ``ValueError`` naming cnsa2, as do ``fips`` and any unknown name.
    """

    CNSA2 = "cnsa2"
    CNSA2_STRICT = "cnsa2-strict"
    PUBLIC_WEB = "public-web"
    DEFAULT = "cnsa2"  # noqa: PIE796 - an alias of CNSA2, which iteration skips

    @classmethod
    def _missing_(cls, value: object) -> CryptoProfile:
        """Refuse a name no profile has.

        Raises:
            ValueError: ``fips``, which needs a FIPS 140-3 build, a retired name, or any other name.
        """
        names = profile_list(cls)
        if value == "fips":
            raise ValueError(
                f"TLS profile `fips` needs a FIPS 140-3 build of scalo, and this build is not one: name {names}"
            )
        if value in RETIRED:
            default = cls.DEFAULT.value
            raise ValueError(
                f"TLS profile `{value}` is retired: name {default}, and give a peer that can't do {default} "
                "a TLS exception on its connection"
            )
        raise ValueError(f"unknown TLS profile `{value}`: name {names}")

    @classmethod
    def parse(cls, name: str) -> CryptoProfile:
        """Read a profile name as config gives it.

        Args:
            name: ``cnsa2``, ``cnsa2-strict`` or ``public-web``.

        Returns:
            The profile.

        Raises:
            ValueError: ``fips``, a retired name, or a name no profile has.
        """
        return cls(name)

    def takes_exceptions(self) -> bool:
        """Return whether a connection on this profile can take a TLS exception."""
        return self is not CryptoProfile.CNSA2_STRICT

    def client_only(self) -> bool:
        """Return whether only a client runs on this profile, so a server or Kafka connection refuses it."""
        return self is CryptoProfile.PUBLIC_WEB

    def for_server(self) -> CryptoProfile:
        """Return the profile for a server or Kafka connection.

        Raises:
            ValueError: A client-only profile.
        """
        if self.client_only():
            names = profile_list(p for p in CryptoProfile if not p.client_only())
            raise ValueError(
                f"TLS profile `{self.value}` is for clients only: a server or Kafka connection names {names}"
            )
        return self

    def lists(self) -> ProfileLists:
        """Return the profile's lists by IANA name, most preferred first."""
        return _LISTS[self]

    def openssl_lists(self) -> OpenSslLists:
        """Return the profile in OpenSSL 3.5's names, the algorithms scalo-rs offers in its order."""
        lists = self.lists()
        tls12 = "TLSv1_2" in lists.versions
        return OpenSslLists(
            min_protocol="TLSv1.2" if tls12 else "TLSv1.3",
            tls13_ciphersuites=":".join(c for c in lists.ciphers if c not in _OPENSSL_TLS12),
            tls12_ciphers=":".join(_OPENSSL_TLS12[c] for c in lists.ciphers if c in _OPENSSL_TLS12),
            groups=":".join(lists.groups),
            sigalgs=":".join(lists.signatures),
        )


def profile_list(profiles: Iterable[CryptoProfile]) -> str:
    """Return the profiles' names as ``a, b or c``."""
    *rest, last = (p.value for p in profiles)
    return f"{', '.join(rest)} or {last}" if rest else last


# Every retired profile name. Each fails config load.
RETIRED = ("standard", "strong", "commercial", "prod", "devtest", "highsec")

# OpenSSL's names for the TLS 1.2 suites a profile lists.
_OPENSSL_TLS12 = {
    "TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384": "ECDHE-ECDSA-AES256-GCM-SHA384",
    "TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384": "ECDHE-RSA-AES256-GCM-SHA384",
    "TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256": "ECDHE-ECDSA-AES128-GCM-SHA256",
    "TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256": "ECDHE-RSA-AES128-GCM-SHA256",
}


@dataclass(frozen=True, slots=True)
class ProfileLists:
    """A profile's lists, most preferred first: versions by ``ssl.TLSVersion`` name, the rest by IANA name.

    Attributes:
        versions: TLS versions.
        ciphers: Cipher suites.
        groups: Key-exchange groups.
        signatures: Signature schemes.
    """

    versions: tuple[str, ...]
    ciphers: tuple[str, ...]
    groups: tuple[str, ...]
    signatures: tuple[str, ...]


_LISTS = {
    CryptoProfile.CNSA2: ProfileLists(
        versions=("TLSv1_3",),
        ciphers=("TLS_AES_256_GCM_SHA384",),
        groups=("MLKEM1024", "SecP384r1MLKEM1024", "secp384r1"),
        signatures=("ecdsa_secp384r1_sha384", "mldsa87"),
    ),
    CryptoProfile.CNSA2_STRICT: ProfileLists(
        versions=("TLSv1_3",),
        ciphers=("TLS_AES_256_GCM_SHA384",),
        groups=("MLKEM1024",),
        signatures=("mldsa87",),
    ),
}
_CNSA2 = _LISTS[CryptoProfile.CNSA2]
_LISTS[CryptoProfile.PUBLIC_WEB] = ProfileLists(
    versions=(*_CNSA2.versions, "TLSv1_2"),
    ciphers=(
        *_CNSA2.ciphers,
        "TLS_AES_128_GCM_SHA256",
        "TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384",
        "TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384",
        "TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256",
        "TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256",
    ),
    groups=(*_CNSA2.groups, "X25519MLKEM768", "x25519", "secp256r1"),
    # cnsa2's, then what the public_pki exception preset adds to cnsa2, in scalo-rs's order.
    signatures=(
        *_CNSA2.signatures,
        "ecdsa_secp256r1_sha256",
        "ecdsa_secp521r1_sha512",
        "rsa_pss_rsae_sha512",
        "rsa_pss_rsae_sha384",
        "rsa_pss_rsae_sha256",
        "rsa_pkcs1_sha512",
        "rsa_pkcs1_sha384",
        "rsa_pkcs1_sha256",
    ),
)


@dataclass(frozen=True, slots=True)
class OpenSslLists:
    """A profile in OpenSSL 3.5's names, from :meth:`CryptoProfile.openssl_lists`.

    Attributes:
        min_protocol: The lowest version as OpenSSL's ``MinProtocol`` takes it.
        tls13_ciphersuites: The TLS 1.3 suites, for OpenSSL's ``Ciphersuites``.
        tls12_ciphers: The TLS 1.2 suites, empty on a TLS 1.3 only profile.
        groups: The key-exchange groups, most preferred first.
        sigalgs: The signature algorithms by their TLS 1.3 names.
    """

    min_protocol: str
    tls13_ciphersuites: str
    tls12_ciphers: str
    groups: str
    sigalgs: str


def check_profiles_section(raw: Any) -> None:
    """Check a ``tls.profiles`` section: each key names a profile, and none sets ``allow_tls12: true``.

    Raises:
        ValueError: The section is not a mapping, names a retired or unknown profile, has a field
            other than ``allow_tls12``, or sets ``allow_tls12: true``.
    """
    if raw is None:
        return
    if not isinstance(raw, Mapping):
        raise ValueError("TLS profiles: tls.profiles is not a mapping")
    for key, options in raw.items():
        name = str(key)
        try:
            profile = CryptoProfile.parse(name)
        except ValueError as e:
            raise ValueError(f"TLS profiles: tls.profiles.{name}: {e}") from e
        if options is None:
            continue
        if not isinstance(options, Mapping):
            raise ValueError(f"TLS profiles: tls.profiles.{name} is not a mapping")
        for field, value in options.items():
            if str(field).lower() != "allow_tls12":
                raise ValueError(f"TLS profiles: tls.profiles.{name}: unknown field `{field}`, expected `allow_tls12`")
            if not isinstance(value, bool):
                raise ValueError(f"TLS profiles: tls.profiles.{name}: allow_tls12 must be true or false")
            if value and "TLSv1_2" in profile.lists().versions:
                raise ValueError(f"TLS profiles: {name} offers TLS 1.2 already, so it takes no allow_tls12")
            if value:
                raise ValueError(
                    f"TLS profiles: {name} is TLS 1.3 only, so it takes no allow_tls12: give a peer that has only "
                    "TLS 1.2 `versions: tls12` in its connection's TLS exception"
                )


def check_cascade() -> None:
    """Check the cascade's ``tls.profiles`` section, passing when it has none.

    Raises:
        ValueError: See :func:`check_profiles_section`.
    """
    from scalo.config import settings

    check_profiles_section(settings.get("tls.profiles", None))


__all__ = [
    "RETIRED",
    "CryptoProfile",
    "OpenSslLists",
    "ProfileLists",
    "check_cascade",
    "check_profiles_section",
    "profile_list",
]
