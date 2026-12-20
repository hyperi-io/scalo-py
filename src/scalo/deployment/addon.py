# Project:   scalo
# File:      deployment/addon.py
# Purpose:   A binary the image downloads at build time, with a pinned checksum per architecture
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""The contract's slot for a downloaded add-on binary, scalo-rs's ``scalo::deployment::AddonBinary``."""

import json
import re

from pydantic import BaseModel, ConfigDict, Field, field_validator

ADDON_ARCHES = ("amd64", "arm64")
"""The architectures an add-on can pin a checksum for, as Docker's ``TARGETARCH`` spells them."""

_MACHINES = {"amd64": "x86_64", "arm64": "aarch64"}
_PLACEHOLDERS = ("{arch}", "{machine}", "{version}")
_NAME = re.compile(r"[a-z][a-z0-9_-]{0,62}")
_VERSION = re.compile(r"[A-Za-z0-9._+-]+")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_PATH = re.compile(r"[A-Za-z0-9._+/-]+")
_URL_REFUSED = frozenset("'\"\\`$")


def _quoted(text: str) -> str:
    return json.dumps(text)


def _path_fault(path: str) -> str | None:
    """Describe why ``path`` is not a plain relative path inside a tarball, or None."""
    sound = _PATH.fullmatch(path) is not None and all(part not in ("", ".", "..") for part in path.split("/"))
    if sound:
        return None
    return (
        f"{_quoted(path)} is not a relative path of letters, digits, '.', '_', '+', '-' and '/' "
        "with no empty, '.' or '..' segment"
    )


class AddonBinary(BaseModel):
    """A binary the image downloads at build time and installs beside the app's.

    The generated Dockerfile fetches it with ``ADD --checksum=sha256:<digest>`` in a stage of its own, so BuildKit
    refuses a file whose digest differs and the image has no download tool. A build for an architecture with no
    pinned digest fails. ``ADD --checksum`` needs BuildKit (Dockerfile syntax 1.6 or later), and a builder without
    it rejects the flag. The scalo-service chart reads none of it.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    """File name under ``/usr/local/bin``: 1 to 63 lowercase letters, digits, ``-`` and ``_``, starting with a letter."""

    version: str = Field(default="", exclude_if=lambda value: not value)
    """What ``{version}`` stands for in the URL. Empty when the URL has no ``{version}``."""

    url_template: str
    """An ``https://`` URL. ``{arch}`` is ``amd64`` or ``arm64``, ``{machine}`` is ``x86_64`` or ``aarch64``."""

    sha256: dict[str, str]
    """The SHA-256 of the download, 64 lowercase hex digits, keyed by architecture (``amd64`` or ``arm64``)."""

    binary_path: str = Field(default="", exclude_if=lambda value: not value)
    """The binary inside a gzip tarball. Empty when the download is the binary itself."""

    licence_paths: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)
    """Licence files inside the tarball, installed under ``/usr/share/licenses/<name>/`` with their paths kept."""

    @field_validator("sha256")
    @classmethod
    def _sorted_by_arch(cls, value: dict[str, str]) -> dict[str, str]:
        """Order the digests by architecture, so the JSON matches scalo-rs's ``BTreeMap``."""
        return dict(sorted(value.items()))

    def url_for(self, arch: str) -> str | None:
        """Return the URL for ``arch`` (``amd64`` or ``arm64``), or None for any other."""
        machine = _MACHINES.get(arch)
        if machine is None:
            return None
        return (
            self.url_template.replace("{arch}", arch).replace("{machine}", machine).replace("{version}", self.version)
        )

    def fault(self) -> tuple[str, str] | None:
        """Return the first field at fault, as the path after ``addons[<name>].`` and why, or None when sound."""
        if _NAME.fullmatch(self.name) is None:
            return (
                "name",
                f"{_quoted(self.name)} is not 1 to 63 lowercase letters, digits, '-' or '_', starting with a letter",
            )
        if (reason := self._url_fault()) is not None:
            return ("url_template", reason)
        if self.version and _VERSION.fullmatch(self.version) is None:
            return (
                "version",
                f"{_quoted(self.version)} holds a character other than a letter, a digit, '.', '_', '+' or '-'",
            )
        if (fault := self._sha256_fault()) is not None:
            return fault
        if self.binary_path and (reason := _path_fault(self.binary_path)) is not None:
            return ("binary_path", reason)
        if self.licence_paths and not self.binary_path:
            return (
                "licence_paths",
                "names files inside a tarball, but binary_path is empty, so the download is the binary itself",
            )
        for index, path in enumerate(self.licence_paths):
            if (reason := _path_fault(path)) is not None:
                return (f"licence_paths[{index}]", reason)
        return None

    def _url_fault(self) -> str | None:
        url = self.url_template
        if not url.startswith("https://"):
            return (
                f"{_quoted(url)} does not start with https://, and a download is only as authentic as the "
                "connection to it"
            )
        if not all("!" <= char <= "~" and char not in _URL_REFUSED for char in url):
            return (
                f"{_quoted(url)} holds a space, quote, backslash, '$', backtick or control character, "
                "which a Dockerfile line reads as syntax"
            )
        host = url.removeprefix("https://").split("/", 1)[0]
        if not host or "{" in host:
            return f"{_quoted(url)} has no host or a placeholder in it, and the host is what the build trusts"
        rest = url
        while (at := rest.find("{")) != -1:
            tail = rest[at:]
            known = next((p for p in _PLACEHOLDERS if tail.startswith(p)), None)
            if known is None:
                return f"{_quoted(url)} has a '{{' that starts none of {{arch}}, {{machine}} or {{version}}"
            rest = tail[len(known) :]
        if "{version}" in url and not self.version:
            return f"{_quoted(url)} uses {{version}}, and version is empty"
        return None

    def _sha256_fault(self) -> tuple[str, str] | None:
        if not self.sha256:
            return (
                "sha256",
                "pins no checksum, so the download would not be verified. Pin a SHA-256 for each architecture "
                "the image builds",
            )
        for arch, digest in sorted(self.sha256.items()):
            if arch not in ADDON_ARCHES:
                return (f"sha256.{arch}", f"{_quoted(arch)} is not amd64 or arm64")
            if _DIGEST.fullmatch(digest) is None:
                return (f"sha256.{arch}", f"{_quoted(digest)} is not 64 lowercase hex digits")
        return None
