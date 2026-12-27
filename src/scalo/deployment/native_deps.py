# Project:   scalo
# File:      deployment/native_deps.py
# Purpose:   Runtime native dependency declarations for container images
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Runtime native dependency contracts -- mirrors scalo-rs's ``scalo::deployment::native_deps``.

For Python apps, the equivalent of scalo-rs's ``for_scalo_features`` is
``for_scalo_extras`` -- pass the list of scalo-py optional extras the app uses,
get back the runtime APT packages and any custom repos needed.

No extra installs anything: the wheels carry their C libraries (confluent-kafka
bundles a librdkafka with OpenSSL and zlib linked in), and the Python image
holds its own OpenSSL. The base packages the Dockerfile always installs include
``ca-certificates``, the CA store those libraries read.
"""

import json
import re
from enum import StrEnum
from pathlib import Path
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .registry import DEFAULT_DISTRO_CODENAME


class BaseDistro(StrEnum):
    """A distro release scalo knows by its codename (scalo-rs ``BaseDistro``)."""

    RESOLUTE = "resolute"
    TRIXIE = "trixie"
    BOOKWORM = "bookworm"
    NOBLE = "noble"
    JAMMY = "jammy"
    FOCAL = "focal"


def _known_distro(codename: str) -> BaseDistro | None:
    """The release ``codename`` names, or None for one scalo doesn't know."""
    try:
        return BaseDistro(codename)
    except ValueError:
        return None


class AptRepoContract(BaseModel):
    """A custom APT repository."""

    model_config = ConfigDict(extra="forbid")

    key_url: str
    """GPG key URL for the repo."""

    key_fingerprint: str = ""
    """OpenPGP fingerprint of the primary key at ``key_url``, uppercase hex, no spaces.

    The keyring holds that key alone, or the build fails. Without it the build
    downloads the key fresh every time and trusts whatever comes back: a
    compromised mirror or an intercepted TLS session serves its own key,
    ``signed-by`` then validates the attacker's repo, and the image installs the
    attacker's packages. Pinning converts an every-build trust-on-first-use into a one-time
    one; it does not establish that the key was legitimate to begin with.

    Empty skips the check, for a repo whose fingerprint has not been derived.
    """

    keyring: str
    """Absolute path of the keyring file, ending in ``.gpg`` (e.g., ``/usr/share/keyrings/vendor.gpg``)."""

    url: str
    """Repository base URL (e.g., ``https://apt.vendor.example/deb``)."""

    codename: str = ""
    """Distribution codename (e.g., ``noble``, ``bookworm``).

    If empty, the contract's ``distro_codename`` at generation time.
    """

    packages: list[str] = Field(default_factory=list)
    """APT packages to install from this specific repo."""

    install_env: dict[str, str] = Field(default_factory=dict, exclude_if=lambda env: not env)
    """Environment set for the ``apt-get install`` of this repo's packages only.

    A prefix on that one command, never an image ``ENV``, so the value does not
    reach the running container: ``{"ACCEPT_EULA": "Y"}`` for a package whose
    preinst waits for a licence. Values are single-quoted in the Dockerfile, and
    an empty map is left out of the contract JSON, as scalo-rs leaves it out.
    """

    @field_validator("key_fingerprint")
    @classmethod
    def _fingerprint_is_uppercase_hex(cls, value: str) -> str:
        """Refuse a fingerprint gpg would never print, which fails the image build with no message."""
        if value and not re.fullmatch("[0-9A-F]{40}|[0-9A-F]{64}", value):
            raise ValueError(
                f"{json.dumps(value)} is not a fingerprint: write the primary key's as uppercase hex with no spaces, "
                "or leave it empty to skip the check. It takes 40 or 64 digits"
            )
        return value

    @field_validator("keyring")
    @classmethod
    def _keyring_is_an_absolute_gpg_path(cls, value: str) -> str:
        """Refuse a path that breaks the Dockerfile, or that APT ignores or reads as another key format."""
        if not re.fullmatch(r"(/[A-Za-z0-9_-][A-Za-z0-9._-]*)+\.gpg", value):
            raise ValueError(
                f"{json.dumps(value)} is not a keyring path: write an absolute path ending in .gpg, such as "
                '/usr/share/keyrings/vendor.gpg. Each part takes letters, digits, ".", "_" and "-", '
                "and can't start with a dot"
            )
        return value


def sources_list_stem(repo: AptRepoContract) -> str:
    """Return the name of the repo's sources list, its keyring's file name without the extension."""
    return Path(repo.keyring).stem


class NativeDepsContract(BaseModel):
    """Runtime native dependencies for a container image.

    Populate via ``NativeDepsContract.for_scalo_extras`` from the list of
    ``pyproject.toml`` extras the app uses, or via ``for_scalo_features``
    for polyglot apps that re-bind a Rust core.
    """

    model_config = ConfigDict(extra="forbid")

    apt_repos: list[AptRepoContract] = Field(default_factory=list)
    """Custom APT repositories to add before installing packages."""

    apt_packages: list[str] = Field(default_factory=list)
    """APT packages to install from default repos."""

    distro: BaseDistro | None = Field(default=None, exclude_if=lambda value: value is None)
    """The release the package names were resolved for, as scalo-rs records it.

    None, and left out of the emitted contract, when the contract does not say.
    """

    unresolved_base_image: str | None = Field(default=None, exclude_if=lambda value: value is None)
    """The base image whose release could not be derived, so the default was assumed.

    Left out of the emitted contract when unset.
    """

    contradicted_base_image: str | None = Field(default=None, exclude_if=lambda value: value is None)
    """The base image that names a different release from the one config stated.

    Left out of the emitted contract when unset.
    """

    distro_codename: str = DEFAULT_DISTRO_CODENAME
    """Base-image distro suite the package names were selected for.

    Stated explicitly rather than sniffed from the base-image string, and
    recorded in the emitted contract so CI can audit which suite an image
    targets. An APT repo with no ``codename`` takes it. A contract that names
    ``distro`` but not this takes it from ``distro``.
    """

    @model_validator(mode="after")
    def _sources_lists_are_unique(self) -> Self:
        """Refuse two repos whose keyrings share a file name, because one sources list would overwrite the other."""
        seen: dict[str, int] = {}
        for index, repo in enumerate(self.apt_repos):
            first = seen.setdefault(sources_list_stem(repo), index)
            if first != index:
                raise ValueError(
                    f"apt_repos[{index}].keyring: {json.dumps(repo.keyring)} has the file name of apt_repos[{first}]'s "
                    "keyring, and each repo's sources list is named after it. Give each repo a keyring name of its own"
                )
        return self

    @model_validator(mode="before")
    @classmethod
    def _codename_follows_distro(cls, data: Any) -> Any:
        """Read ``distro_codename`` from ``distro`` when only ``distro`` is given, as scalo-rs writes it."""
        if isinstance(data, dict) and data.get("distro") is not None and "distro_codename" not in data:
            return {**data, "distro_codename": data["distro"]}
        return data

    def is_empty(self) -> bool:
        """True if there are no native deps to install."""
        return not self.apt_repos and not self.apt_packages

    @classmethod
    def for_scalo_extras(
        cls,
        extras: list[str],  # noqa: ARG003, V107 -- no extra maps to a package, and callers still pass them
        base_image: str,  # noqa: ARG003, V107 -- the signature matches for_scalo_features
        *,
        distro_codename: str = DEFAULT_DISTRO_CODENAME,
    ) -> Self:
        """Build runtime native deps from a list of scalo optional extras.

        Pass the same extra strings used in ``pyproject.toml`` (e.g.
        ``"kafka"``, ``"secrets-azure"``). No extra maps to a package, so the
        contract records only the release, from ``distro_codename``.
        ``base_image`` is accepted for parity with :meth:`for_scalo_features`.
        """
        return cls(distro=_known_distro(distro_codename), distro_codename=distro_codename)

    @classmethod
    def for_scalo_features(
        cls,
        features: list[str],
        base_image: str,
        *,
        distro_codename: str = DEFAULT_DISTRO_CODENAME,
    ) -> Self:
        """Build runtime native deps from a list of scalo-rs feature flags.

        For polyglot apps that re-bind a Rust core. A scalo-rs release build
        links every C library it uses into the binary, so no feature maps to a
        package and this returns what :meth:`for_scalo_extras` does.
        """
        return cls.for_scalo_extras(features, base_image, distro_codename=distro_codename)


__all__ = [
    "DEFAULT_DISTRO_CODENAME",
    "AptRepoContract",
    "BaseDistro",
    "NativeDepsContract",
]
