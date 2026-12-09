# Project:   scalo
# File:      src/scalo/crypto/catalogue.py
# Purpose:   The published TLS configurations an exception extends
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""The entries a TLS exception's ``extends`` names, each a published configuration by IANA name.

- ``mozilla-modern`` and ``mozilla-intermediate``: the TLSRef server-side TLS guidelines 6.0, in
  ``scalo/crypto/data/tlsref-guidelines-6.0.json`` (MPL-2.0), read through the name maps in
  ``crypto_profiles_parity.json``.
- ``iana-recommended``: every row IANA marks Recommended in the stored registries.

An exception keeps the items its profile lacks and this build's OpenSSL has.
"""

import functools
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import scalo.crypto.iana as iana
from scalo.crypto.iana import Registry

AXES = ("versions", "ciphers", "groups", "signatures")


@dataclass(frozen=True, slots=True)
class Entry:
    """One published configuration.

    Attributes:
        name: The name ``extends`` takes.
        items: Per axis name, its IANA names in the entry's order, versions as ``0x0303`` code points.
    """

    name: str
    items: Mapping[str, tuple[str, ...]]

    def names(self, axis: str) -> tuple[str, ...]:
        """Return the entry's items on ``axis``."""
        return self.items[axis]


def _mapped(names: Sequence[str], map_: Mapping[str, str]) -> list[str]:
    """Return ``names`` through ``map_``, a name it lacks as written, which then matches nothing OpenSSL has."""
    return [map_.get(name, name) for name in names]


def _expand(section: Mapping[str, Any], raw: Mapping[str, Any], guidelines: Mapping[str, Any]) -> Entry:
    items: dict[str, list[str]] = {axis: [] for axis in AXES}
    config = guidelines["configurations"].get(raw.get("tlsref") or "")
    if config is not None:
        items["versions"] = _mapped(config["tls_versions"], section["tlsref_versions"])
        items["ciphers"] = [*config["ciphersuites"], *config["ciphers"]["iana"]]
        items["groups"] = _mapped(config["tls_curves"], section["tlsref_groups"])
        for kind in config["certificate_types"]:
            if kind == "ecdsa":
                items["signatures"] += _mapped(config["certificate_curves"], section["tlsref_ecdsa"])
            elif kind == "rsa":
                items["signatures"] += section["tlsref_rsa"]
    if raw.get("iana_recommended"):
        items["ciphers"] = list(iana.recommended(Registry.CIPHERS))
        items["groups"] = list(iana.recommended(Registry.GROUPS))
        items["signatures"] = list(iana.recommended(Registry.SIGNATURES))
    items["versions"] += raw.get("versions", [])
    return Entry(name=raw["name"], items={axis: tuple(names) for axis, names in items.items()})


@functools.cache
def entries() -> tuple[Entry, ...]:
    """Return every entry, in the fixture's order."""
    section = json.loads(iana.data_text("crypto_profiles_parity.json"))["catalogue"]
    guidelines = json.loads(iana.data_text("tlsref-guidelines-6.0.json"))
    return tuple(_expand(section, raw, guidelines) for raw in section["entries"])


def find(name: str) -> Entry | None:
    """Return the entry ``name`` names, case ignored and ``-`` matching ``_``, or None."""
    return next((entry for entry in entries() if iana.same_name(entry.name, name)), None)


def names() -> str:
    """Return every entry's name, for an error message."""
    return ", ".join(f"`{entry.name}`" for entry in entries())


__all__ = ["Entry", "entries", "find", "names"]
