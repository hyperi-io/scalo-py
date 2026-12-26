"""File-based secret provider (always available)."""

import contextlib
import fnmatch
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

from scalo.concurrency import run_blocking
from scalo.secrets.providers.base import SecretProvider, json_key

from ..exceptions import ProviderError, SecretAlreadyExistsError, SecretNotFoundError, SecretPermissionError
from ..types import SecretFilter, SecretMetadata, SecretValue

logger = logging.getLogger(__name__)

_FILE_MODE = 0o600
_DIR_MODE = 0o700


def _make_private_dirs(directory: Path) -> None:
    """Create ``directory`` and any missing parents as owner-only (0o700), leaving existing ones alone."""
    missing: list[Path] = []
    current = directory
    while not current.exists():
        missing.append(current)
        current = current.parent
    for path in reversed(missing):
        try:
            path.mkdir(mode=_DIR_MODE)
        except FileExistsError:
            continue
        # The umask can strip owner bits from the mkdir mode.
        path.chmod(_DIR_MODE)


def _sync_directory(directory: Path) -> None:
    """Flush a directory entry change to disk, where the platform can open a directory."""
    if os.name == "nt":
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_private(path: Path, value: bytes, *, replace: bool) -> None:
    """Put ``value`` at ``path`` as an owner-only (0o600) file, whatever the umask, all or nothing.

    The value goes to a private sibling first, flushed to disk, which is then renamed over ``path``
    (``replace``) or linked in only if ``path`` does not exist. A reader sees the old secret or the
    new one, never an empty or partial file, and a failed write leaves the old secret in place.

    Raises:
        FileExistsError: ``replace`` is False and ``path`` exists.
        FileNotFoundError: ``replace`` is True and ``path`` does not exist.
        PermissionError: The existing file is not writable or not this user's, or the directory cannot take
            the sibling.
        OSError: The write or the rename failed.
    """
    if replace:
        # Read first, because os.access answers False for a file that has gone.
        owner = path.stat().st_uid
        if not os.access(path, os.W_OK):
            raise PermissionError(f"{path} is not writable")
        # The rename would hand another user's file to this process, which chmod refuses.
        if os.name != "nt" and os.geteuid() not in (0, owner):
            raise PermissionError(f"{path} belongs to another user")
    staged = path.with_name(f".{path.name}.{os.urandom(6).hex()}.tmp")
    # O_BINARY exists only on Windows, where its absence would translate newlines.
    fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), _FILE_MODE)
    try:
        with open(fd, "wb") as handle:
            os.fchmod(handle.fileno(), _FILE_MODE)
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        if replace:
            os.replace(staged, path)
        else:
            os.link(staged, path)
            staged.unlink()
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    _sync_directory(path.parent)


class FileProvider(SecretProvider):
    """File-based secret provider.

    Reads secrets from local filesystem. Always available with no extra dependencies.

    Use cases:
    - Kubernetes secrets mounted as files
    - Docker secrets in /run/secrets
    - Local development with file-based credentials
    - External Secrets Operator (ESO) synced files

    Args:
        root: Directory every secret path must resolve inside, symlinks followed. A relative
            path is read under it. None, the default, allows any path the process can read.
    """

    # A class default, so a subclass whose __init__ skips super() still reads any path, as before.
    _root: Path | None = None

    def __init__(self, root: str | Path | None = None) -> None:
        self._root = Path(root).resolve() if root is not None else None

    @property
    def name(self) -> str:
        """Provider name."""
        return "file"

    def cache_identity(self, salt: bytes) -> tuple[str, ...]:
        """See base class. A root is part of it, because it decides which file a relative path names."""
        return (self.name,) if self._root is None else (self.name, str(self._root))

    def _path(self, path: str, operation: str) -> Path:
        """``path`` under :attr:`_root`, refused when it resolves outside it.

        The check reads the tree as it stands when the call starts, so it confines the paths a
        caller names, not a tree another process rewrites during the call.

        Raises:
            SecretPermissionError: ``root`` is set and ``path`` resolves outside it.
            SecretNotFoundError: ``root`` is set and no file can have this name, one with a NUL byte for example.
            ProviderError: The same name, for a create.
        """
        if self._root is None:
            return Path(path)
        joined = self._root / path
        try:
            resolved = joined.resolve()
        except ValueError as e:
            # Raised here, because a create would make the parent directories, which may be outside root.
            if operation == "create":
                raise ProviderError(self.name, f"failed to create {path}: {e}") from None
            raise SecretNotFoundError(path, self.name) from None
        if not resolved.is_relative_to(self._root):
            raise SecretPermissionError(self.name, operation, path, f"the file provider is confined to {self._root}")
        return joined

    def _require(self, file_path: Path, path: str, operation: str = "read") -> None:
        """Raise unless ``file_path`` can be stated, telling a missing file from one this process may not reach.

        ``Path.exists`` answers False for both, and the manager drops its cache differently for each.

        Raises:
            SecretNotFoundError: There is no such file.
            SecretPermissionError: A directory on the way to it cannot be searched.
            ProviderError: The filesystem could not answer.
        """
        try:
            file_path.stat()
        except FileNotFoundError, NotADirectoryError, ValueError:
            raise SecretNotFoundError(path, self.name) from None
        except PermissionError:
            raise SecretPermissionError(
                self.name, operation, path, f"check filesystem permissions on '{path}'"
            ) from None
        except OSError as e:
            raise ProviderError(self.name, f"failed to {operation} {path}: {e}") from e

    @staticmethod
    def _is_file(entry: Path) -> bool:
        """Return whether a directory entry is a file or a link to one.

        Raises:
            PermissionError: The directory cannot be searched, for which ``Path.is_file`` answers False.
        """
        if entry.is_file():
            return True
        with contextlib.suppress(FileNotFoundError):
            entry.lstat()
        return False

    def _compute_version(self, path: Path) -> str:
        """Compute version from file mtime and size."""
        stat = path.stat()
        return f"{stat.st_mtime}:{stat.st_size}"

    def _build_metadata(self, path: Path) -> SecretMetadata:
        """Build SecretMetadata from file stat."""
        stat = path.stat()
        return SecretMetadata(
            name=str(path),
            created_at=datetime.fromtimestamp(stat.st_ctime, tz=UTC),
            updated_at=datetime.fromtimestamp(stat.st_mtime, tz=UTC),
            version=f"{stat.st_mtime}:{stat.st_size}",
            source=self.name,
        )

    # --- Read ---

    async def get_async(self, path: str, key: str | None = None) -> SecretValue:
        """Async get via run_blocking (file I/O is blocking)."""
        return await run_blocking(self.get_sync, path, key)

    def get_sync(self, path: str, key: str | None = None) -> SecretValue:
        """Read secret from file.

        Args:
            path: Path to the secret file.
            key: Optional key to extract from JSON file.

        Returns:
            SecretValue with file contents.

        Raises:
            SecretNotFoundError: File does not exist.
            SecretPermissionError: This process may not read it.
            ProviderError: Read or parse failed.
        """
        file_path = self._path(path, "read")
        self._require(file_path, path)

        try:
            data = file_path.read_bytes()

            if key is not None:
                data = json_key(data, path, key, self.name)

            return SecretValue(
                data=data,
                fetched_at=datetime.now(UTC),
                version=self._compute_version(file_path),
                source=self.name,
            )

        except SecretNotFoundError, ProviderError:
            raise
        except FileNotFoundError:
            raise SecretNotFoundError(path, self.name)
        except PermissionError:
            raise SecretPermissionError(self.name, "read", path, f"check filesystem permissions on '{path}'")
        except OSError as e:
            raise ProviderError(self.name, f"failed to read {path}: {e}")

    # --- List ---

    async def list_async(self, filter: SecretFilter | None = None) -> list[str]:
        """Async list via run_blocking (glob is blocking)."""
        return await run_blocking(self.list_sync, filter)

    def list_sync(self, filter: SecretFilter | None = None) -> list[str]:
        """List secret files matching filter.

        prefix is treated as a directory path. Files in that directory are listed.
        pattern applies fnmatch glob filtering on filenames.
        tags are ignored (filesystem has no tag concept).

        Raises:
            SecretPermissionError: This process may not read the directory.
            ProviderError: The filesystem could not list it.
        """
        if not filter or not filter.prefix:
            return []  # No prefix = no directory to list

        try:
            base = self._path(filter.prefix, "list")
            results = [str(p) for p in base.iterdir() if self._is_file(p)]
        except FileNotFoundError, NotADirectoryError, SecretNotFoundError, ValueError:
            return []
        except PermissionError:
            raise SecretPermissionError(
                self.name, "list", filter.prefix, f"check filesystem permissions on '{filter.prefix}'"
            ) from None
        except OSError as e:
            raise ProviderError(self.name, f"failed to list {filter.prefix}: {e}") from e

        if filter and filter.pattern:
            results = [r for r in results if fnmatch.fnmatch(Path(r).name, filter.pattern)]

        return sorted(results)

    # --- Metadata ---

    async def get_metadata_async(self, path: str) -> SecretMetadata:
        """Get file metadata, on a worker thread."""
        return await run_blocking(self.get_metadata_sync, path)

    def get_metadata_sync(self, path: str) -> SecretMetadata:
        """Get file metadata without reading contents."""
        file_path = self._path(path, "read")
        self._require(file_path, path)

        try:
            return self._build_metadata(file_path)
        except FileNotFoundError:
            raise SecretNotFoundError(path, self.name)
        except PermissionError:
            raise SecretPermissionError(self.name, "read", path, f"check filesystem permissions on '{path}'")
        except OSError as e:
            raise ProviderError(self.name, f"failed to stat {path}: {e}")

    # --- Create ---

    async def create_async(self, path: str, value: bytes, tags: dict[str, str] | None = None) -> SecretMetadata:
        """Create the file, on a worker thread."""
        return await run_blocking(self.create_sync, path, value, tags)

    def create_sync(self, path: str, value: bytes, tags: dict[str, str] | None = None) -> SecretMetadata:
        """Create a new secret file, mode 0o600, in directories it creates as 0o700. Fails if file already exists."""
        file_path = self._path(path, "create")

        if file_path.exists():
            raise SecretAlreadyExistsError(path, self.name)

        try:
            _make_private_dirs(file_path.parent)
            _write_private(file_path, value, replace=False)
            return self._build_metadata(file_path)
        except FileExistsError:
            raise SecretAlreadyExistsError(path, self.name)
        except PermissionError:
            raise SecretPermissionError(self.name, "create", path, f"check filesystem permissions on '{path}'")
        except (OSError, ValueError) as e:
            raise ProviderError(self.name, f"failed to create {path}: {e}")

    # --- Update ---

    async def update_async(self, path: str, value: bytes) -> SecretMetadata:
        """Update the file, on a worker thread."""
        return await run_blocking(self.update_sync, path, value)

    def update_sync(self, path: str, value: bytes) -> SecretMetadata:
        """Update an existing secret file, setting its mode to 0o600. Fails if file doesn't exist."""
        file_path = self._path(path, "update")
        self._require(file_path, path, "update")

        try:
            _write_private(file_path.resolve(), value, replace=True)
            return self._build_metadata(file_path)
        except FileNotFoundError:
            raise SecretNotFoundError(path, self.name)
        except PermissionError:
            raise SecretPermissionError(self.name, "update", path, f"check filesystem permissions on '{path}'")
        except OSError as e:
            raise ProviderError(self.name, f"failed to update {path}: {e}")

    # --- Delete ---

    async def delete_async(self, path: str) -> None:
        """Delete the file, on a worker thread."""
        await run_blocking(self.delete_sync, path)

    def delete_sync(self, path: str) -> None:
        """Delete a secret file."""
        file_path = self._path(path, "delete")
        self._require(file_path, path, "delete")

        try:
            file_path.unlink()
        except FileNotFoundError:
            raise SecretNotFoundError(path, self.name)
        except PermissionError:
            raise SecretPermissionError(self.name, "delete", path, f"check filesystem permissions on '{path}'")
        except OSError as e:
            raise ProviderError(self.name, f"failed to delete {path}: {e}")

    # --- Health ---

    async def health_check_async(self) -> bool:
        """File provider is always healthy."""
        return True

    def health_check_sync(self) -> bool:
        """File provider is always healthy."""
        return True


__all__ = ["FileProvider"]
