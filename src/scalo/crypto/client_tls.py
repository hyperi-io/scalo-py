# Project:   scalo
# File:      src/scalo/crypto/client_tls.py
# Purpose:   The `tls` config section a scalo client reads
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""The ``tls`` section of a client's config, with the keys of scalo-rs's ``ClientTlsConfig``."""

import contextlib
import os
import re
import ssl
import sys
from collections.abc import Generator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

from scalo.crypto import CryptoProfile, TlsException, exception_from_config, ssl_context
from scalo.crypto.profile import check_cascade
from scalo.crypto.server_tls import reject_encrypted_key

_TRUST_CHOICES = ("native", "platform", "bundle")

_FIELDS = (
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

# Keys scalo-rs's ClientTlsConfig removed, and the key each became.
_REMOVED_FIELDS = {
    "ca_path": "ca_paths, one path or a list",
    "native_roots": "trust: native, or trust: bundle to leave the OS store out",
    "extra_roots": "ca_paths",
    "exclusive": "trust: bundle",
    "domain": "server_name",
    "client_cert": "client_cert_path",
    "client_key": "client_key_path",
}


@dataclass(frozen=True, slots=True)
class ClientTls:
    """One client's TLS settings.

    Attributes:
        profile: The TLS profile, ``cnsa2`` by default.
        trust: ``native`` (default) trusts the OS store and ``ca_paths``, ``bundle`` trusts
            ``ca_paths`` alone, and ``platform`` is Windows' own store.
        ca_paths: CA PEM files, one path or a list.
        client_cert_path: Client certificate PEM for mutual TLS, with ``client_key_path``.
        client_key_path: Client private key PEM for mutual TLS, with ``client_cert_path``.
        exception: What the peer needs beyond the profile.
    """

    profile: CryptoProfile = CryptoProfile.DEFAULT
    trust: str = "native"
    ca_paths: tuple[str, ...] = ()
    client_cert_path: str | None = None
    client_key_path: str | None = None
    exception: TlsException | None = None

    @classmethod
    def read(cls, raw: Any, owner: str, *, refused: Mapping[str, str]) -> Self:
        """Read ``owner``'s ``tls`` section.

        Args:
            raw: The section, or None for the defaults.
            owner: The config section holding it, which every error opens with.
            refused: Why the client takes no ``pin_sha256``, ``server_name`` or classical
                ``key_share``, by key.

        Raises:
            ValueError: Not a mapping, a removed, unknown or refused key, an unknown profile or
                trust, ``platform`` off Windows or beside CA files, ``bundle`` with no CA file, half
                a client identity, or a malformed exception or ``tls.profiles`` cascade section.
        """
        if raw is None:
            raw = {}
        if not isinstance(raw, Mapping):
            raise ValueError(f"{owner}: tls is not a mapping")
        fields = {str(key).lower(): value for key, value in raw.items()}
        for key in fields:
            if key in _REMOVED_FIELDS:
                raise ValueError(f"{owner}: tls: `{key}` is removed: set {_REMOVED_FIELDS[key]} (docs/migrations.md)")
            if key not in _FIELDS:
                raise ValueError(f"{owner}: tls: unknown field `{key}`, expected one of {', '.join(_FIELDS)}")
        _refuse_unsupported(fields, owner, refused)
        try:
            profile = CryptoProfile(fields.get("profile", CryptoProfile.DEFAULT.value))
        except ValueError as e:
            raise ValueError(f"{owner}: tls.profile: {e}") from e
        raw_paths = fields.get("ca_paths") or ()
        if isinstance(raw_paths, str | os.PathLike):
            raw_paths = (raw_paths,)
        elif not isinstance(raw_paths, list | tuple):
            raise ValueError(f"{owner}: tls.ca_paths is not a path or a list of paths")
        ca_paths = tuple(map(str, raw_paths))
        trust = _trust(str(fields.get("trust", "native")), ca_paths, owner)
        cert, key = fields.get("client_cert_path"), fields.get("client_key_path")
        if (cert is None) != (key is None):
            raise ValueError(f"{owner}: tls: mutual TLS needs both client_cert_path and client_key_path")
        try:
            check_cascade()
        except ValueError as e:
            raise ValueError(f"{owner}: {e}") from e
        try:
            exception = exception_from_config(fields.get("exception"))
        except ValueError as e:
            raise ValueError(f"{owner}: tls: {e}") from e
        return cls(
            profile=profile,
            trust=trust,
            ca_paths=ca_paths,
            client_cert_path=None if cert is None else str(cert),
            client_key_path=None if key is None else str(key),
            exception=exception,
        )

    def context(self, connection: str) -> ssl.SSLContext:
        """Return the client context these settings describe, for a peer named ``connection``.

        Raises:
            ValueError: The profile refuses the exception.
            UnreadableCaError: A CA file can't be read, or isn't PEM.
            OSError: The client certificate or key can't be read, they don't match, or the key is encrypted.
            ProfileUnavailableError: OpenSSL refused the profile's groups or signature algorithms.
        """
        paths = list(self.ca_paths)
        # ssl_context trusts a CA it is given in place of the OS store.
        first = paths.pop(0) if self.trust == "bundle" else None
        with _naming_ca(first):
            context = ssl_context(self.profile, **_ca_argument(first), exception=self.exception, connection=connection)
        for path in paths:
            with _naming_ca(path):
                context.load_verify_locations(**_ca_argument(path))
        if self.client_cert_path is not None:
            try:
                context.load_cert_chain(self.client_cert_path, self.client_key_path, reject_encrypted_key)
            except (OSError, ValueError) as e:
                raise OSError(
                    f"client certificate {self.client_cert_path} with key {self.client_key_path} can't be loaded: "
                    f"{getattr(e, 'strerror', None) or e}"
                ) from e
        return context

    def files(self) -> list[Path]:
        """Return every file and directory :meth:`context` reads."""
        return [Path(path) for path in (*self.ca_paths, self.client_cert_path, self.client_key_path) if path]

    def ca_pem(self) -> str:
        """Return every CA these settings trust as one PEM string.

        Raises:
            UnreadableCaError: A file in ``ca_paths`` can't be read, or a directory has no hashed CA in it.
        """
        parts: list[str] = []
        if self.trust != "bundle":
            parts.extend(ssl.DER_cert_to_PEM_cert(der) for der in _os_ca_certs())
        for path in self.ca_paths:
            source = Path(path)
            files = [source]
            try:
                if source.is_dir():
                    files = sorted(file for file in source.iterdir() if _HASHED_CA_NAME.fullmatch(file.name))
                parts.extend(file.read_text(encoding="utf-8") + "\n" for file in files)
            except OSError, UnicodeDecodeError:
                raise UnreadableCaError(path) from None
            if not files:
                raise UnreadableCaError(path)
        return "".join(parts)


class UnreadableCaError(OSError):
    """A CA file in ``ca_paths`` that can't be read."""

    def __init__(self, path: str) -> None:
        self.path = path
        super().__init__(f"CA file {path} can't be read")


def _ca_argument(path: str | None) -> dict[str, str]:
    """Return the keyword ``ssl`` takes ``path`` under."""
    if path is None:
        return {}
    return {"capath" if Path(path).is_dir() else "cafile": path}


@contextlib.contextmanager
def _naming_ca(path: str | None) -> Generator[None]:
    """Raise :class:`UnreadableCaError` for ``path``, where ``ssl`` raises an ``OSError`` that names no file."""
    try:
        yield
    except OSError as e:
        if path is None:
            raise
        raise UnreadableCaError(path) from e


def _refuse_unsupported(fields: Mapping[str, Any], owner: str, refused: Mapping[str, str]) -> None:
    """Raise ``ValueError`` for a scalo-rs key no Python client can honour."""
    if fields.get("pin_sha256"):
        raise ValueError(f"{owner}: tls.pin_sha256 is not taken: {refused['pin_sha256']}")
    if fields.get("server_name") is not None:
        raise ValueError(f"{owner}: tls.server_name is not taken: {refused['server_name']}")
    key_share = str(fields.get("key_share", "profile"))
    if key_share == "classical":
        raise ValueError(f"{owner}: tls.key_share classical is not taken: {refused['key_share']}")
    if key_share != "profile":
        raise ValueError(f"{owner}: tls.key_share: unknown `{key_share}`, expected profile or classical")


def _trust(trust: str, ca_paths: tuple[str, ...], owner: str) -> str:
    """Return ``trust`` once it fits ``ca_paths`` and the platform.

    Raises:
        ValueError: It doesn't.
    """
    if trust not in _TRUST_CHOICES:
        raise ValueError(f"{owner}: tls.trust: unknown `{trust}`, expected native, platform or bundle")
    if trust == "platform" and sys.platform != "win32":
        raise ValueError(
            f"{owner}: tls.trust platform is Windows only: use native, which reads the OS store, or bundle"
        )
    if trust == "platform" and ca_paths:
        raise ValueError(
            f"{owner}: tls.trust platform reads the Windows certificate store alone and takes no ca_paths: "
            "use native for the store and the files"
        )
    if trust == "bundle" and not ca_paths:
        raise ValueError(f"{owner}: tls.trust bundle needs a CA file in ca_paths")
    return trust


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
