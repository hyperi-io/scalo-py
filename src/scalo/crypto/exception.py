# Project:   scalo
# File:      src/scalo/crypto/exception.py
# Purpose:   The named TLS exception that widens cnsa2 for one connection
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""A :class:`TlsException` and what it adds to a profile, in IANA's names and OpenSSL's.

Every name resolves against what this process's ``ssl`` module and OpenSSL take, so an exception
accepts any item the build has and no name list is kept:

- versions: ``ssl.TLSVersion``, from the lowest a default context allows
- cipher suites: TLS 1.2 suites from ``get_ciphers`` over every suite OpenSSL has, and TLS 1.3 suites
  by IANA name that ``set_ciphersuites`` takes with an AEAD cipher
- groups: ``get_groups``
- signatures: IANA names ``set_client_sigalgs`` takes

A name matches an item's IANA name, OpenSSL's name or its code point (``0x1301``), case ignored and
``-`` matching ``_``. The presets are rules over IANA names in scalo-rs's
``crypto_profiles_parity.json``, which both libraries read.
"""

import enum
import functools
import json
import logging
import ssl
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Self

import scalo.crypto.catalogue as catalogue
import scalo.crypto.iana as iana
from scalo.crypto.iana import Registry
from scalo.crypto.profile import CryptoProfile, profile_list

logger = logging.getLogger("scalo.crypto")

# The longest exception name.
NAME_MAX = 63

# The exception label on a connection with none, so no exception takes it.
NO_EXCEPTION = "none"

# The exceptions written by name alone, `exception: public-rest`: each one's reason and the names it
# adds per axis. scalo-rs's parity fixture holds the same definitions under `exception.named`.
_BUILT_IN: dict[str, tuple[str, dict[str, tuple[str, ...]]]] = {
    "public-rest": (
        "a public REST API's CA chain and its x25519 key exchange are outside cnsa2, so this widens cnsa2 with "
        "the public_pki signatures and the x25519 group",
        {"groups": ("x25519",), "signatures": ("public_pki",)},
    ),
}

# Names no exception takes in any case: a public-web client with no exception labels its handshakes
# `public-web`, so an exception named after a profile would share its series. A built-in exception's
# name labels the built-in's own.
RESERVED_NAMES = (NO_EXCEPTION, *(profile.value for profile in CryptoProfile), *_BUILT_IN)

_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


class ExceptionAxis(enum.StrEnum):
    """One axis a :class:`TlsException` widens, in the order config and logs list them."""

    VERSIONS = "versions"
    CIPHERS = "ciphers"
    GROUPS = "groups"
    SIGNATURES = "signatures"


class TlsExceptionError(ValueError):
    """A TLS exception that can't be built or doesn't resolve against its profile."""


type AxisNames = str | int | Iterable[str | int]


def _names(value: AxisNames) -> tuple[str, ...]:
    """Return an axis's names from a list or one comma-separated string, trimmed, empty entries dropped.

    A number is a code point, as YAML reads ``0x1301``.
    """
    if isinstance(value, str):
        parts: list[str] = value.split(",")
    elif isinstance(value, int):
        parts = [_entry(value)]
    else:
        parts = [_entry(item) for item in value]
    return tuple(part.strip() for part in parts if part.strip())


def _entry(item: str | int) -> str:
    """Return one axis entry as text, a number as its code point."""
    return f"0x{item:04x}" if isinstance(item, int) and not isinstance(item, bool) else str(item)


@dataclass(frozen=True, slots=True, init=False)
class TlsException:
    """A named, reasoned widening of the profile for one connection or listener.

    Each axis takes names the build has, code points such as ``0x1301``, or a preset:
    ``versions: tls12`` adds TLS 1.2 and, unless ``ciphers`` names a TLS 1.2 suite, the ECDHE
    AES-256-GCM suites, and ``signatures: public_pki`` adds the RSA and ECDSA schemes public CAs sign
    with. ``extends`` names a published configuration, ``mozilla-modern``, ``mozilla-intermediate`` or
    ``iana-recommended``, and adds every item of it the profile lacks and OpenSSL has. Every name goes
    after the profile's own, so the profile's stay preferred, and none is removed. An axis takes a list or one comma-separated string. Config builds it through this
    constructor too.

    A built-in exception is written by its name alone, ``exception: public-rest`` in config or
    :meth:`built_in` in code. ``public-rest`` adds ``signatures: public_pki`` and ``groups: x25519``, for a
    public REST API.

    Attributes:
        name: Letters, digits, ``.``, ``_`` and ``-``, at most 63, and not ``none``, a profile name or a
            built-in exception's name unless it is that built-in. Labels the exception in its startup log line.
        reason: Why this peer can't do cnsa2, logged once at startup.
        extends: Published configurations to add, such as ``mozilla-intermediate``.
        versions: TLS versions to add, such as ``tls12``.
        ciphers: Cipher suites to add.
        groups: Key-exchange groups to add.
        signatures: Signature schemes to add, such as ``public_pki``.

    Examples:
        >>> exception = TlsException("object-store", "an RSA-2048 chain", signatures="public_pki")
        >>> exception.signatures
        ('public_pki',)
    """

    name: str
    reason: str
    extends: tuple[str, ...]
    versions: tuple[str, ...]
    ciphers: tuple[str, ...]
    groups: tuple[str, ...]
    signatures: tuple[str, ...]

    def __init__(
        self,
        name: str,
        reason: str,
        *,
        extends: str | Iterable[str] = (),
        versions: AxisNames = (),
        ciphers: AxisNames = (),
        groups: AxisNames = (),
        signatures: AxisNames = (),
    ) -> None:
        """Build and check an exception.

        Raises:
            TlsExceptionError: The name is empty, too long, holds another character, is ``none`` or a
                profile name in any case, or is a built-in exception's name in any case with another
                reason, ``extends`` or axes, the reason is blank, or neither ``extends`` nor any axis
                names anything.
        """
        object.__setattr__(self, "name", str(name))
        object.__setattr__(self, "reason", str(reason))
        object.__setattr__(self, "extends", _names(extends))
        object.__setattr__(self, "versions", _names(versions))
        object.__setattr__(self, "ciphers", _names(ciphers))
        object.__setattr__(self, "groups", _names(groups))
        object.__setattr__(self, "signatures", _names(signatures))
        self._validate()

    @classmethod
    def built_in(cls, name: str) -> Self:
        """Return the built-in exception ``name``, matched exactly with its case: ``public-rest``.

        Raises:
            TlsExceptionError: ``name`` is not a built-in exception's.
        """
        definition = _BUILT_IN.get(name)
        if definition is None:
            names = " or ".join(f"`{built_in}`" for built_in in _BUILT_IN)
            raise TlsExceptionError(
                f"TLS exception `{name}` is not a built-in one: name {names}, or spell the exception with a "
                "`name`, a `reason` and the axes it widens"
            )
        reason, axes = definition
        return cls(name, reason, **axes)

    def names(self, axis: ExceptionAxis) -> tuple[str, ...]:
        """Return the names given for ``axis``, as written."""
        return getattr(self, axis.value)

    def to_config(self) -> str | dict[str, list[str] | str]:
        """Return the config value :func:`exception_from_config` reads back as this exception.

        Returns:
            A built-in exception's bare name, else a mapping of ``name``, ``reason`` and each key that
            names anything.
        """
        if self._is_built_in():
            return self.name
        fields: dict[str, list[str] | str] = {"name": self.name, "reason": self.reason}
        if self.extends:
            fields["extends"] = list(self.extends)
        for axis in ExceptionAxis:
            if names := self.names(axis):
                fields[axis.value] = list(names)
        return fields

    def _is_built_in(self) -> bool:
        """Return whether this is a built-in exception: its exact name, reason and axes, and no ``extends``."""
        definition = _BUILT_IN.get(self.name)
        if definition is None or self.extends:
            return False
        reason, axes = definition
        return self.reason == reason and all(self.names(axis) == axes.get(axis.value, ()) for axis in ExceptionAxis)

    def _validate(self) -> None:
        name = self.name
        if not name:
            raise TlsExceptionError("TLS exception: `name` is required, and labels the exception's handshakes")
        if len(name) > NAME_MAX or not set(name) <= _NAME_CHARS:
            raise TlsExceptionError(
                f"TLS exception name `{name}`: use at most {NAME_MAX} letters, digits, `.`, `_` and `-`"
            )
        if name.lower() == NO_EXCEPTION:
            raise TlsExceptionError(
                f"TLS exception name `{name}` is reserved: `{NO_EXCEPTION}` labels the handshakes of a connection "
                "with no exception"
            )
        if name.lower() in {profile.value for profile in CryptoProfile}:
            raise TlsExceptionError(
                f"TLS exception name `{name}` is reserved: it names a TLS profile, so its handshakes would share "
                "that profile's label"
            )
        if name.lower() in _BUILT_IN and not self._is_built_in():
            raise TlsExceptionError(
                f"TLS exception name `{name}` is reserved: it names a built-in exception, which labels its own "
                f"handshakes: write `exception: {name.lower()}` alone for the built-in"
            )
        if not self.reason.strip():
            raise TlsExceptionError(
                f"TLS exception `{name}`: `reason` is required: say why this peer can't do profile "
                f"{CryptoProfile.DEFAULT.value}"
            )
        if not self.extends and not any(self.names(axis) for axis in ExceptionAxis):
            raise TlsExceptionError(
                f"TLS exception `{name}` widens nothing: set extends, versions, ciphers, groups or signatures"
            )


_CONFIG_KEYS = ("name", "reason", "extends", *ExceptionAxis)


def exception_from_config(raw: Any) -> TlsException | None:
    """Return the exception a config section's ``exception`` value holds, through :class:`TlsException`.

    Args:
        raw: A built-in exception's name such as ``public-rest``, the ``exception`` mapping, a
            :class:`TlsException` (returned as is), or None.

    Returns:
        The exception, or None for None.

    Raises:
        TlsExceptionError: A string that isn't a built-in exception's name with its case, neither a
            string nor a mapping, an unknown key, or what :class:`TlsException` refuses.
    """
    if raw is None or isinstance(raw, TlsException):
        return raw
    if isinstance(raw, str):
        return TlsException.built_in(raw)
    if not isinstance(raw, Mapping):
        raise TlsExceptionError("TLS exception: `exception` is neither a built-in exception's name nor a mapping")
    fields = {str(key).lower(): value for key, value in raw.items()}
    unknown = sorted(set(fields) - set(_CONFIG_KEYS))
    if unknown:
        raise TlsExceptionError(
            f"TLS exception: unknown field `{unknown[0]}`, expected one of {', '.join(_CONFIG_KEYS)}"
        )
    axes = {axis.value: fields[axis.value] or () for axis in ExceptionAxis if axis.value in fields}
    return TlsException(
        str(fields.get("name") or ""), str(fields.get("reason") or ""), extends=fields.get("extends") or (), **axes
    )


# --- What the build has -------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Item:
    """One version, suite, group or signature scheme the build has.

    Attributes:
        label: The IANA name, else OpenSSL's, else the code point.
        openssl: The name OpenSSL takes for it.
        code: The code point, None for a group IANA doesn't name.
        tls13: Whether a cipher suite is TLS 1.3's.
    """

    label: str
    openssl: str
    code: int | None
    tls13: bool = False

    def is_named(self, name: str) -> bool:
        """Return whether ``name`` names this item by IANA name, OpenSSL name or code point."""
        if iana.same_name(self.label, name) or iana.same_name(self.openssl, name):
            return True
        return self.code is not None and iana.parse_code(name) == self.code


def _scratch() -> ssl.SSLContext:
    return ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


@functools.cache
def _versions() -> tuple[Item, ...]:
    lowest = ssl.create_default_context().minimum_version
    return tuple(
        Item(label=v.name, openssl=v.name, code=v.value)
        for v in ssl.TLSVersion
        if v.value > 0 and v >= lowest and v <= ssl.TLSVersion.TLSv1_3
    )


@functools.cache
def _ciphers() -> tuple[Item, ...]:
    tls13: list[Item] = []
    for code, name in iana.table(Registry.CIPHERS).items():
        ctx = _scratch()
        try:
            ctx.set_ciphersuites(name)
        except ssl.SSLError:
            continue
        if any(c["protocol"] == "TLSv1.3" and c["aead"] for c in ctx.get_ciphers()):
            tls13.append(Item(label=name, openssl=name, code=code, tls13=True))
    ctx = _scratch()
    # Lists every TLS 1.2 suite OpenSSL has with a cipher and an authenticated peer.
    # nosemgrep: python.lang.security.audit.insecure-transport.ssl.no-set-ciphers.no-set-ciphers
    ctx.set_ciphers("ALL:!aNULL:!eNULL:@SECLEVEL=0")
    tls12: list[Item] = []
    for cipher in ctx.get_ciphers():
        if cipher["protocol"] == "TLSv1.3":
            continue
        code = cipher["id"] & 0xFFFF
        tls12.append(Item(label=iana.name(Registry.CIPHERS, code) or cipher["name"], openssl=cipher["name"], code=code))
    return (*tls13, *tls12)


@functools.cache
def _groups() -> tuple[Item, ...]:
    by_name = {iana.fold(name): (code, name) for code, name in iana.table(Registry.GROUPS).items()}
    items = []
    for openssl in _scratch().get_groups():
        code, label = by_name.get(iana.fold(openssl), (None, openssl))
        items.append(Item(label=label, openssl=openssl, code=code))
    return tuple(items)


@functools.cache
def _signatures() -> tuple[Item, ...]:
    items = []
    for code, name in iana.table(Registry.SIGNATURES).items():
        try:
            _scratch().set_client_sigalgs(name)
        except ssl.SSLError:
            continue
        items.append(Item(label=name, openssl=name, code=code))
    return tuple(items)


_AXIS_ITEMS = {
    ExceptionAxis.VERSIONS: _versions,
    ExceptionAxis.CIPHERS: _ciphers,
    ExceptionAxis.GROUPS: _groups,
    ExceptionAxis.SIGNATURES: _signatures,
}


def items(axis: ExceptionAxis) -> tuple[Item, ...]:
    """Return every item the build has on ``axis``."""
    return _AXIS_ITEMS[axis]()


def find(axis: ExceptionAxis, name: str) -> Item | None:
    """Return the item on ``axis`` that ``name`` names, or None where the build has none."""
    return next((item for item in items(axis) if item.is_named(name)), None)


# --- Presets ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Rule:
    axis: ExceptionAxis
    prefixes: tuple[str, ...]
    suffixes: tuple[str, ...]
    only_if_none_named: bool

    def matches(self, name: str) -> bool:
        """Return whether ``name`` is one of the prefixes followed by one of the suffixes."""
        for prefix in self.prefixes:
            if len(name) > len(prefix) and iana.same_name(name[: len(prefix)], prefix):
                rest = name[len(prefix) :]
                if any(iana.same_name(rest, suffix) for suffix in self.suffixes):
                    return True
        return False


@dataclass(frozen=True, slots=True)
class _Preset:
    name: str
    axis: ExceptionAxis
    versions: tuple[int, ...]
    rule: _Rule


@functools.cache
def _presets() -> tuple[_Preset, ...]:
    fixture = json.loads(iana.data_text("crypto_profiles_parity.json"))
    presets = []
    for row in fixture["exception"]["presets"]:
        rule = row["rule"]
        presets.append(
            _Preset(
                name=row["name"],
                axis=ExceptionAxis(row["axis"]),
                versions=tuple(code for v in row.get("versions", ()) if (code := iana.parse_code(v)) is not None),
                rule=_Rule(
                    axis=ExceptionAxis(rule["axis"]),
                    prefixes=tuple(rule["prefixes"]),
                    suffixes=tuple(rule["suffixes"]),
                    only_if_none_named=bool(rule.get("only_if_none_named", False)),
                ),
            )
        )
    return tuple(presets)


def _preset(axis: ExceptionAxis, name: str) -> _Preset | None:
    return next((p for p in _presets() if p.axis == axis and iana.same_name(p.name, name)), None)


def _rule_items(rule: _Rule, names: Iterable[str], keep: Any) -> list[Item]:
    """Return the build's items among ``names`` that ``rule`` picks and ``keep`` accepts, skipping any it lacks."""
    picked = []
    for name in names:
        if not rule.matches(name):
            continue
        item = find(rule.axis, name)
        if item is None:
            logger.debug("TLS exception preset: %s `%s` is not one this build has, skipped", rule.axis, name)
        elif keep(item):
            picked.append(item)
    return picked


# --- Resolution ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OpenSslAdditions:
    """What an exception adds, in OpenSSL 3.5's names.

    Attributes:
        tls12: Whether it enables TLS 1.2.
        tls12_ciphers: Its TLS 1.2 suites, for OpenSSL's cipher list.
        tls13_ciphers: Its TLS 1.3 suites, for ``set_ciphersuites``.
        groups: Its groups, for ``set_groups``.
        sigalgs: Its signature schemes, for ``set_client_sigalgs`` and ``set_server_sigalgs``.
    """

    tls12: bool = False
    tls12_ciphers: tuple[str, ...] = ()
    tls13_ciphers: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    sigalgs: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Widening:
    """A :class:`TlsException` resolved to the items it adds to a profile.

    Attributes:
        exception: The exception.
        profile: The profile it widens.
        added: The items it adds, per axis, in order.
    """

    exception: TlsException
    profile: CryptoProfile
    added: Mapping[ExceptionAxis, tuple[Item, ...]]

    def labels(self, axis: ExceptionAxis) -> tuple[str, ...]:
        """Return the added items on ``axis`` by IANA name."""
        return tuple(item.label for item in self.added[axis])

    @property
    def tls12(self) -> bool:
        """Whether the exception enables TLS 1.2."""
        return any(item.code == ssl.TLSVersion.TLSv1_2.value for item in self.added[ExceptionAxis.VERSIONS])

    def openssl(self) -> OpenSslAdditions:
        """Return the additions in OpenSSL 3.5's names."""
        suites = self.added[ExceptionAxis.CIPHERS]
        return OpenSslAdditions(
            tls12=self.tls12,
            tls12_ciphers=tuple(s.openssl for s in suites if not s.tls13),
            tls13_ciphers=tuple(s.openssl for s in suites if s.tls13),
            groups=tuple(g.openssl for g in self.added[ExceptionAxis.GROUPS]),
            sigalgs=tuple(s.openssl for s in self.added[ExceptionAxis.SIGNATURES]),
        )

    def log_once(self, connection: str | None = None) -> None:
        """Log the exception and the lists it gives, the first time this process builds ``connection`` on it."""
        own = self.profile.lists()
        lists = {axis: ",".join((*getattr(own, axis.value), *self.labels(axis))) for axis in ExceptionAxis}
        key = (connection or "", self.exception.name, self.exception.reason, self.profile, *lists.values())
        with _logged_lock:
            if key in _logged:
                return
            _logged.add(key)
        logger.warning(
            "TLS exception widens the profile for the connections that name it: connection=%s exception=%s "
            "reason=%s profile=%s versions=%s ciphers=%s groups=%s signatures=%s",
            connection or "",
            self.exception.name,
            self.exception.reason,
            self.profile.value,
            *lists.values(),
        )


_logged: set[tuple[Any, ...]] = set()
_logged_lock = threading.Lock()


class _Resolver:
    """One exception being resolved against one profile."""

    def __init__(self, profile: CryptoProfile, exception: TlsException) -> None:
        self.profile = profile
        self.exception = exception
        self.own = profile.lists()
        self.added: dict[ExceptionAxis, list[Item]] = {axis: [] for axis in ExceptionAxis}

    def error(self, axis: ExceptionAxis, what: str) -> TlsExceptionError:
        return TlsExceptionError(f"TLS exception `{self.exception.name}` {axis}: {what}")

    def is_own(self, axis: ExceptionAxis, item: Item) -> bool:
        return item.label in getattr(self.own, axis.value)

    def push(self, axis: ExceptionAxis, item: Item) -> None:
        if item not in self.added[axis]:
            self.added[axis].append(item)

    def item(self, axis: ExceptionAxis, name: str) -> Item:
        """Return the item ``name`` names, refusing an unknown name or one the profile has."""
        found = find(axis, name)
        own = getattr(self.own, axis.value)
        if (found is not None and self.is_own(axis, found)) or any(iana.same_name(o, name) for o in own):
            raise self.error(axis, f"`{name}` is already in profile {self.profile.value}, and an exception only adds")
        if found is None:
            raise self.error(axis, f"`{name}` is not one this build has")
        return found

    def preset(self, preset: _Preset) -> list[tuple[ExceptionAxis, Item]]:
        """Return the items ``preset`` adds on its own axis: its versions, or the signatures its rule picks.

        A rule on another axis is applied once every name is read.
        """
        versions = ExceptionAxis.VERSIONS
        found = [(versions, self.item(versions, iana.format_code(code))) for code in preset.versions]
        if preset.rule.axis == ExceptionAxis.SIGNATURES:
            signatures = ExceptionAxis.SIGNATURES
            # public-web's list holds the schemes scalo-rs's verifier has, in its order: no rsa_pss_pss_*.
            names = CryptoProfile.PUBLIC_WEB.lists().signatures
            picked = _rule_items(preset.rule, names, lambda item: not self.is_own(signatures, item))
            found += [(signatures, item) for item in picked]
        return found

    def entry(self, entry: catalogue.Entry) -> None:
        """Add the items of ``entry`` the profile lacks and the build has, refusing an entry that adds none."""
        adds = False
        for axis in ExceptionAxis:
            for name in entry.names(axis):
                found = find(axis, name)
                if found is not None and not self.is_own(axis, found):
                    self.push(axis, found)
                    adds = True
        if not adds:
            raise TlsExceptionError(
                f"TLS exception `{self.exception.name}` extends `{entry.name}`: it adds nothing to profile "
                f"{self.profile.value} that this build has"
            )

    def resolve(self) -> Widening:
        for name in self.exception.extends:
            entry = catalogue.find(name)
            if entry is None:
                raise TlsExceptionError(
                    f"TLS exception `{self.exception.name}` extends `{name}`: not a configuration scalo has: use "
                    f"{catalogue.names()}"
                )
            self.entry(entry)
        cipher_rules: list[_Preset] = []
        for axis in ExceptionAxis:
            for name in self.exception.names(axis):
                preset = _preset(axis, name)
                if preset is None:
                    self.push(axis, self.item(axis, name))
                    continue
                found = self.preset(preset)
                if not found and preset.rule.axis == axis:
                    raise self.error(axis, f"preset `{name}` adds nothing to profile {self.profile.value}")
                for found_axis, item in found:
                    self.push(found_axis, item)
                if preset.rule.axis != axis:
                    cipher_rules.append(preset)
        tls12 = any(v.code == ssl.TLSVersion.TLSv1_2.value for v in self.added[ExceptionAxis.VERSIONS])
        named_tls12 = [s for s in self.added[ExceptionAxis.CIPHERS] if not s.tls13]
        if named_tls12 and not tls12 and ssl.TLSVersion.TLSv1_2.name not in self.own.versions:
            raise self.error(
                ExceptionAxis.CIPHERS,
                f"`{named_tls12[0].label}` is a TLS 1.2 suite, and the exception doesn't enable TLS 1.2: add "
                "`versions: tls12`",
            )
        for preset in cipher_rules:
            if preset.rule.only_if_none_named and named_tls12:
                continue
            for item in _rule_items(preset.rule, iana.table(Registry.CIPHERS).values(), lambda item: not item.tls13):
                self.push(ExceptionAxis.CIPHERS, item)
        if tls12 and not any(not s.tls13 for s in self.added[ExceptionAxis.CIPHERS]):
            raise self.error(
                ExceptionAxis.VERSIONS,
                "TLS 1.2 needs a TLS 1.2 suite: name one in `ciphers`, or write `versions: tls12`",
            )
        added = {axis: tuple(found) for axis, found in self.added.items()}
        return Widening(exception=self.exception, profile=self.profile, added=added)


def widen(profile: CryptoProfile, exception: TlsException) -> Widening:
    """Resolve what ``exception`` adds to ``profile``.

    Args:
        profile: The profile.
        exception: The exception.

    Returns:
        The items it adds, per axis.

    Raises:
        TlsExceptionError: The profile takes no exception, a name is unknown or already in the profile,
            an ``extends`` entry is unknown or adds nothing, a preset adds nothing, a TLS 1.2 suite comes without TLS 1.2, or TLS 1.2 without a TLS 1.2
            suite.
    """
    if not profile.takes_exceptions():
        takers = profile_list(p for p in CryptoProfile if p.takes_exceptions() and not p.client_only())
        raise TlsExceptionError(
            f"TLS exception `{exception.name}`: profile {profile.value} takes no exception: name {takers} for a "
            "connection that needs one"
        )
    return _Resolver(profile, exception).resolve()


__all__ = [
    "NAME_MAX",
    "NO_EXCEPTION",
    "RESERVED_NAMES",
    "ExceptionAxis",
    "Item",
    "OpenSslAdditions",
    "TlsException",
    "TlsExceptionError",
    "Widening",
    "exception_from_config",
    "find",
    "items",
    "widen",
]
