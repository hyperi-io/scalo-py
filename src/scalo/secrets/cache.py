"""Disk-based cache for secrets with optional encryption."""

import hashlib
import json
import logging
import os
import sys
import tempfile
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from .._env_compat import control_var
from .exceptions import CacheError
from .types import CacheConfig, SecretValue

logger = logging.getLogger(__name__)

# Optional at-rest encryption. `crypto` imports `cryptography` at module top, so with an
# encryption_key set a missing dependency turns the disk tier off (memory-only) with a warning.
try:
    from . import crypto

    CRYPTO_AVAILABLE = True
except ImportError:
    CRYPTO_AVAILABLE = False
    crypto = None

# File mode for cache files: owner-read/write only (0o600).
_CACHE_FILE_MODE = 0o600
# Directory mode: owner rwx only (0o700).
_CACHE_DIR_MODE = 0o700
# Length of the per-directory salt for credential digests.
_SALT_BYTES = 16


def _user_cache_dir() -> Path:
    """Return the per-user cache directory, by the rule scalo-rs's ``dirs::cache_dir`` follows.

    ``%LOCALAPPDATA%`` on Windows, ``~/Library/Caches`` on macOS, else an absolute
    ``$XDG_CACHE_HOME``, else ``~/.cache``.
    """
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches"
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if xdg_cache and Path(xdg_cache).is_absolute():
        return Path(xdg_cache)
    return Path.home() / ".cache"


def _is_production() -> bool:
    """Return True when the app environment is ``production`` or ``prod``, matching scalo-rs."""
    # Imported on use: scalo.config.config resolves settings files when it is first imported.
    from scalo.config.config import is_production

    return is_production()


class DiskCache:
    """Disk-based cache for secrets with optional encryption.

    Features:
    - TTL-based expiration with stale grace period
    - AES-256-GCM encryption at rest (CNSA 2.0 symmetric target;
      shares the wire format with the scalo-rs secrets cache, see
      :mod:`scalo.secrets.crypto`). Without ``encryption_key`` the disk
      tier is off unless ``allow_plaintext_disk_cache`` is set.
    - Atomic writes via unique tempfile + fsync + os.replace
    - Owner-only file permissions (0o600) on cache files

    **Crypto note**: ``CacheConfig.encryption_key`` should be
    high-entropy key material -- e.g. the output of
    ``secrets.token_bytes(32)`` stored in an env var, or a value pulled
    from a KMS. It is run through HKDF-SHA256 (fixed library salt/info)
    to a 32-byte AES-256 key, so any length is accepted, but HKDF has no
    work factor: it is NOT a password-stretching KDF. If the input could
    be a low-entropy human password, pre-derive a key with PBKDF2/argon2
    BEFORE passing it here.
    """

    def __init__(self, config: CacheConfig) -> None:
        self._config = config
        self._directory = self._resolve_directory(config.directory)
        self._legacy_directory = self._resolve_legacy_directory(config.directory)
        self._salt: bytes | None = None
        # Normalised encryption key bytes (HKDF IKM), or None = plaintext.
        self._enc_key: bytes | None = None

        if config.encryption_key and CRYPTO_AVAILABLE:
            key_bytes = config.encryption_key
            if isinstance(key_bytes, str):
                key_bytes = key_bytes.encode("utf-8")
            self._enc_key = key_bytes
        elif config.encryption_key and not CRYPTO_AVAILABLE:
            logger.warning(
                "Cache encryption requested but cryptography not installed. Install with: pip install cryptography"
            )

        plaintext = config.allow_plaintext_disk_cache and not config.encryption_key
        if config.enabled and plaintext and _is_production():
            raise CacheError(
                "allow_plaintext_disk_cache is not permitted in production -- set encryption_key, "
                "or leave the disk tier off (memory-only)"
            )
        self._disk_enabled = config.enabled and (self._enc_key is not None or plaintext)

        if self._disk_enabled:
            try:
                self._directory.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                # A read-only filesystem must not stop a read reaching its provider.
                logger.warning("Secrets disk cache is off, its directory cannot be created", extra={"error": str(e)})
                self._disk_enabled = False
        elif config.enabled:
            logger.debug("Secrets disk cache is off (no encryption_key); caching in memory only")

        if self._disk_enabled:
            # Tighten dir perms even if mkdir's mode arg was ignored
            # under umask. No-op on Windows (chmod sets read-only only).
            try:
                self._directory.chmod(_CACHE_DIR_MODE)
            except OSError, NotImplementedError:
                pass
            if plaintext:
                logger.warning(
                    "Secrets disk cache is writing UNENCRYPTED secrets (allow_plaintext_disk_cache, no encryption_key)",
                    extra={"directory": str(self._directory)},
                )

    def salt(self) -> bytes:
        """Return the 16 random bytes this directory salts its credential digests with.

        They live in ``.salt`` (0600) in the cache directory, so every manager sharing the
        directory derives the same keys. A new directory takes the legacy directory's salt,
        so the entries still read there keep their keys. With the disk tier off nothing is
        written, and the salt is this instance's own. A salt file that cannot be read or
        created turns the disk tier off, so a read still reaches its provider.
        """
        if self._salt is not None:
            return self._salt
        if self._disk_enabled:
            try:
                self._salt = self._stored_salt()
                return self._salt
            except OSError as e:
                logger.warning("Secrets disk cache is off, its salt cannot be used", extra={"error": str(e)})
                self._disk_enabled = False
        self._salt = os.urandom(_SALT_BYTES)
        return self._salt

    def _stored_salt(self) -> bytes:
        """Return the salt in the directory's ``.salt``, creating the file first.

        Raises:
            OSError: It cannot be read or created, or does not hold a salt.
        """
        path = self._directory / ".salt"
        if not path.exists():
            # Written whole to a private sibling and linked in, so a reader never sees a part of it.
            staged = self._directory / f".salt.{os.urandom(6).hex()}.tmp"
            fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), _CACHE_FILE_MODE)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(self._legacy_salt() or os.urandom(_SALT_BYTES))
                    handle.flush()
                    os.fsync(handle.fileno())
                with suppress(FileExistsError):
                    os.link(staged, path)
            finally:
                staged.unlink(missing_ok=True)
        salt = path.read_bytes()
        if len(salt) != _SALT_BYTES:
            raise OSError(f"{path} holds {len(salt)} bytes, not a {_SALT_BYTES}-byte salt")
        return salt

    @property
    def config(self) -> CacheConfig:
        """Get cache configuration."""
        return self._config

    def _resolve_directory(self, directory: str | None) -> Path:
        """Resolve the cache directory, which is never /tmp.

        Priority: explicit arg, SECRETS_CACHE_DIR, then ``<user cache dir>/scalo/secrets``,
        the directory scalo-rs uses.
        """
        if directory:
            return Path(directory)

        env_dir = control_var("SECRETS_CACHE_DIR")
        if env_dir:
            return Path(env_dir)

        return _user_cache_dir() / "scalo" / "secrets"

    def _resolve_legacy_directory(self, directory: str | None) -> Path | None:
        """Return the default directory earlier releases used, or None when it is not read.

        It is read beside the current one for one release, so a cache filled before
        the move still serves. A directory set explicitly or by SECRETS_CACHE_DIR has
        no legacy twin.
        """
        if directory or control_var("SECRETS_CACHE_DIR"):
            return None
        xdg_cache = os.environ.get("XDG_CACHE_HOME")
        if xdg_cache:
            legacy = Path(xdg_cache) / "hs-secrets"
        elif sys.platform == "win32":
            legacy = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "scalo" / "secrets-cache"
        else:
            legacy = Path.home() / ".cache" / "scalo" / "secrets-cache"
        return None if legacy == self._directory else legacy

    def _legacy_salt(self) -> bytes | None:
        """Return the legacy directory's salt, so its entries keep their keys, or None."""
        if self._legacy_directory is None:
            return None
        try:
            salt = (self._legacy_directory / ".salt").read_bytes()
        except OSError:
            return None
        return salt if len(salt) == _SALT_BYTES else None

    def _paths_for(self, secret_name: str, group: str | None, part: str = "") -> list[Path]:
        """Return the entry's path in the current directory, then in the legacy one."""
        path = self._key_to_path(secret_name, group, part)
        if self._legacy_directory is None:
            return [path]
        return [path, self._legacy_directory / path.name]

    def _directories(self) -> list[Path]:
        """Return the current directory, then the legacy one when it is read."""
        if self._legacy_directory is None:
            return [self._directory]
        return [self._directory, self._legacy_directory]

    @staticmethod
    def _digest(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    def _key_to_path(self, secret_name: str, group: str | None = None, part: str = "") -> Path:
        """Convert secret name to cache file path.

        Uses hash to avoid filesystem issues with special characters. An entry in
        a ``group`` is named by the group's digest first, then its ``part``'s, so
        :meth:`delete_group` finds every entry in either.
        """
        name_hash = self._digest(secret_name)
        if group is not None:
            within = f"{self._digest(part)}-" if part else ""
            return self._directory / f"{self._digest(group)}-{within}{name_hash}.cache"
        # Sanitize name for filename (keep first 50 chars)
        safe_name = "".join(c if c.isalnum() or c in "._-" else "_" for c in secret_name)[:50]
        return self._directory / f"{safe_name}_{name_hash}.cache"

    def get(self, secret_name: str, group: str | None = None, part: str = "") -> SecretValue | None:
        """Get cached secret if valid.

        Args:
            secret_name: The entry's key.
            group: The group the entry was set in, if any.
            part: The part of the group, if any.

        Returns:
            SecretValue if cache hit and not expired, None otherwise.
        """
        if not self._disk_enabled:
            return None

        path = next((p for p in self._paths_for(secret_name, group, part) if p.exists()), None)
        if path is None:
            return None

        try:
            data = path.read_bytes()

            if self._enc_key is not None and crypto is not None:
                try:
                    data = crypto.open_envelope(self._enc_key, data, crypto.aad_for(secret_name))
                except crypto.RetiredEnvelopeError:
                    # An entry from before HKDF-SHA384 is expected after an upgrade, so it is no warning.
                    logger.debug("Cache entry is a retired envelope version", extra={"secret_name": secret_name})
                    path.unlink(missing_ok=True)
                    return None
                except Exception as e:
                    # Wrong key, tampered data, or a legacy (pre-AES-256)
                    # entry that won't parse: treat as a cache miss and
                    # drop the file. The cache re-fills from the backend.
                    # secret_name names the secret; CacheError never carries the plaintext.
                    logger.warning("Cache decryption failed", extra={"secret_name": secret_name, "error": str(e)})
                    path.unlink(missing_ok=True)
                    return None

            cached = json.loads(data.decode("utf-8"))

            value = SecretValue(
                data=bytes.fromhex(cached["data_hex"]),
                fetched_at=datetime.fromisoformat(cached["fetched_at"]),
                version=cached.get("version"),
                source=cached.get("source", "cache"),
            )

            if value.is_expired(self._config.ttl_secs):
                if value.is_within_grace(self._config.ttl_secs, self._config.stale_grace_secs):
                    # secret_name names the secret; its value never reaches the log.
                    logger.debug("Using stale cached secret", extra={"secret_name": secret_name})
                    return value
                else:
                    # Expired beyond grace period
                    # secret_name names the secret; its value never reaches the log.
                    logger.debug("Cache expired beyond grace period", extra={"secret_name": secret_name})
                    path.unlink(missing_ok=True)
                    return None

            # Name only: secret_name is not the value, and no read, decode or parse error below carries it.
            logger.debug("Cache hit", extra={"secret_name": secret_name})
            return value

        except Exception as e:
            logger.warning("Cache read failed", extra={"secret_name": secret_name, "error": str(e)})
            return None

    def set(self, secret_name: str, value: SecretValue, group: str | None = None, part: str = "") -> None:
        """Cache a secret value.

        Uses a UNIQUE tempfile (tempfile.NamedTemporaryFile in the same
        directory as the target) + fsync + os.replace. Two writers
        racing on the same secret name no longer share a ``.tmp`` path,
        and a crash mid-write can't leave the final path pointing at
        truncated data. File mode is set to 0o600 before rename.

        Writes nothing unless the entry can be sealed with ``encryption_key`` or
        ``allow_plaintext_disk_cache`` is set; the memory tier still serves it.
        """
        if not self._disk_enabled:
            return

        path = self._key_to_path(secret_name, group, part)

        try:
            cached = {
                "data_hex": value.data.hex(),
                "fetched_at": value.fetched_at.isoformat(),
                "version": value.version,
                "source": value.source,
            }

            data = json.dumps(cached).encode("utf-8")

            if self._enc_key is not None and crypto is not None:
                data = crypto.seal(self._enc_key, data, crypto.aad_for(secret_name))

            # Atomic write: unique tempfile in same dir, fsync, replace.
            # NamedTemporaryFile gives us a fresh inode per writer so
            # concurrent set() calls for the same secret can't trample
            # each other's bytes.
            fd, tmp_str = tempfile.mkstemp(
                prefix=f".{path.name}.",
                suffix=".tmp",
                dir=str(self._directory),
            )
            tmp_path = Path(tmp_str)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                try:
                    os.chmod(tmp_path, _CACHE_FILE_MODE)
                except OSError, NotImplementedError:
                    pass
                os.replace(tmp_path, path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise

            # Name only: secret_name is not the value, and no seal or file-write error below carries it.
            logger.debug("Cache set", extra={"secret_name": secret_name})

        except Exception as e:
            logger.warning("Cache write failed", extra={"secret_name": secret_name, "error": str(e)})

    def delete(self, secret_name: str, group: str | None = None, part: str = "") -> bool:
        """Delete cached secret.

        Returns:
            True if deleted, False if not found or error.
        """
        try:
            for path in self._paths_for(secret_name, group, part):
                path.unlink(missing_ok=True)
            return True
        except Exception:
            return False

    def delete_group(self, group: str, part: str | None = None) -> int:
        """Delete every entry set in ``group``, from the legacy directory as well.

        Args:
            group: The group.
            part: Delete the entries of this part alone, "" being those set with none.

        Returns:
            Number of entries deleted.

        Raises:
            OSError: An entry exists and cannot be removed, so this cache could still serve it.
        """
        count = 0
        if part is None:
            entries = "*"
        else:
            entries = f"{self._digest(part)}-*" if part else "?" * len(self._digest(""))
        for directory in self._directories():
            if not directory.exists():
                continue
            for cache_file in directory.glob(f"{self._digest(group)}-{entries}.cache"):
                try:
                    cache_file.unlink(missing_ok=True)
                except OSError as e:
                    if self._disk_enabled:
                        raise
                    logger.warning("An old secrets cache entry cannot be removed", extra={"error": str(e)})
                    continue
                count += 1
        return count

    def clear(self) -> int:
        """Clear all cached secrets, from the legacy directory as well.

        Raises ``OSError`` if a cache directory cannot be listed
        (caller gets a real signal). Per-file unlink failures are still
        swallowed (best-effort).

        Returns:
            Number of deleted cache entries.
        """
        count = 0
        for directory in self._directories():
            if not directory.exists():
                continue
            for cache_file in directory.glob("*.cache"):
                try:
                    cache_file.unlink()
                    count += 1
                except OSError as e:
                    logger.warning("Cache file unlink failed", extra={"path": str(cache_file), "error": str(e)})
        return count


__all__ = ["DiskCache"]
