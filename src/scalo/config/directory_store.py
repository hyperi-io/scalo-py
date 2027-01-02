"""Directory-based Configuration Store for scalo.

Provides a YAML directory-backed configuration store where each YAML file
represents a config "table" (analogous to a database table). Supports
in-memory caching with background polling refresh, thread-safe access,
and optional git-aware writes with audit trail.

Git operations use dulwich (pure-Python git) -- no system git binary required.
Safe for containers and environments where git is not installed.

Writers on one repository take turns within a process. Several processes writing one
repository is not supported.

Key Features:
- Each YAML file in the directory = one config table
- Subdirectory support: table names are path-like (e.g. "loaders/edge-loader")
- In-memory cache with background polling refresh (works on S3/FUSE mounts)
- Thread-safe reads via RLock
- Write support with advisory file locking
- Git-aware: auto-commit changes, branch management, optional push
- Change callbacks for reactive configuration

Usage:
    from scalo.config import DirectoryConfigStore

    store = DirectoryConfigStore("/config/app", refresh_interval=30)
    store.start()

    # Read -- root-level table
    config = store.get("edge-loader")
    host = store.get("edge-loader", "database.host")

    # Read -- subdirectory table (path-like name)
    loader = store.get("loaders/edge-loader", "database.host")

    # Write (if writable) -- creates subdirectories automatically
    store.set("loaders/edge-loader", "database.host", "new-host",
              message="Update DB host", author="Config Admin <config-admin@example.com>")

    # Git branch management
    store.list_branches()
    store.switch_branch("staging", create=True)

    store.stop()
"""

import copy
import hashlib
import io
import os
import tempfile
import threading
from collections.abc import Generator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Callable

import yaml
from dulwich import porcelain as git
from dulwich.errors import NotGitRepository
from dulwich.refs import HEADREF, Ref
from dulwich.repo import Repo as DulwichRepo

from .._yaml import safe_load
from ..logger import logger

# Tells a key that is absent from one the caller asked for with a default of None.
_MISSING = object()

# One lock per repository in this process, because a second writer of a git index fails rather than waits.
_repo_locks: dict[Path, threading.RLock] = {}


def _process_umask() -> int:
    """Return the process umask, read from /proc where it is published so no other thread sees it change."""
    with suppress(OSError, ValueError):
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("Umask:"):
                return int(line.split()[1], 8)
    current = os.umask(0o022)
    os.umask(current)
    return current


class DirectoryConfigStore:
    """YAML directory-based configuration store with optional git awareness.

    Each YAML file in the directory (and subdirectories) is a "table".
    Table names use forward-slash paths: root files are just the stem
    (e.g. "globals"), subdirectory files include the path prefix
    (e.g. "loaders/edge-loader", "monitoring/alerts/thresholds").

    Supports in-memory caching with background refresh, thread-safe reads,
    and git-tracked writes. Git operations use dulwich (pure-Python) -- no
    git binary required.

    Args:
        directory: Path to the YAML config directory.
        refresh_interval: Seconds between background refresh polls.
        writable: Whether writes are allowed. None = auto-detect from permissions.
        git_branch: Branch to checkout for writes. None = use current branch.
        git_push: Automatically push after git commits.
    """

    def __init__(
        self,
        directory: str | Path,
        refresh_interval: int = 30,
        writable: bool | None = None,
        git_branch: str | None = None,
        git_push: bool = False,
    ):
        self._directory = Path(directory).resolve()
        self._refresh_interval = refresh_interval
        self._git_push = git_push

        if not self._directory.is_dir():
            raise FileNotFoundError(f"Config directory does not exist: {self._directory}")

        # Auto-detect writability
        if writable is None:
            self._writable = os.access(str(self._directory), os.W_OK)
        else:
            self._writable = writable

        # Auto-detect git repo using dulwich
        self._repo: DulwichRepo | None = None
        self._is_git = self._open_git_repo()

        # table -> (data, SHA-256 of the file's bytes). An mtime key misses a same-size rewrite inside one timestamp tick.
        self._cache: dict[str, tuple[dict, bytes]] = {}
        # Set by the first full read, after which a table not in the cache is a new one.
        self._read_once = False
        # The branch the cached tables were read on.
        self._read_branch: str | None = None
        self._lock = threading.RLock()
        # Held by each write and each refresh, so a refresh never stores a file it read before a write.
        self._repo_lock = threading.RLock()
        if self._is_git:
            self._repo_lock = _repo_locks.setdefault(self._directory, self._repo_lock)

        # Change watchers: table_name -> list of callbacks
        self._watchers: dict[str, list[Callable[[str, dict], None]]] = {}

        # Background refresh thread
        self._shutdown_event = threading.Event()
        self._refresh_thread: threading.Thread | None = None

        # If git_branch specified, checkout at init (after cache/lock init)
        if git_branch is not None:
            if not self._is_git:
                raise ValueError(f"git_branch='{git_branch}' specified but directory is not a git repo")
            self.switch_branch(git_branch, create=True)

        logger.info(
            f"DirectoryConfigStore initialized: dir={self._directory}, "
            f"writable={self._writable}, git={self._is_git}, "
            f"refresh={self._refresh_interval}s"
        )

    # -- Lifecycle ------------------------------------------------------

    def start(self) -> None:
        """Load initial data and start background polling."""
        self._refresh_all()

        if self._refresh_interval > 0:
            self._shutdown_event.clear()
            self._refresh_thread = threading.Thread(
                target=self._refresh_loop,
                name="directory-config-refresh",
                daemon=True,
            )
            self._refresh_thread.start()
            logger.debug(f"Background refresh started (interval={self._refresh_interval}s)")

    def stop(self) -> None:
        """Stop background polling and cleanup."""
        self._shutdown_event.set()
        if self._refresh_thread is not None:
            self._refresh_thread.join(timeout=10)
            self._refresh_thread = None
        if self._repo is not None:
            self._repo.close()
            self._repo = None
        logger.debug("DirectoryConfigStore stopped")

    def __enter__(self):
        """Context manager entry -- calls start()."""
        self.start()
        return self

    def __exit__(self, *args):
        """Context manager exit -- calls stop()."""
        self.stop()

    # -- Read -----------------------------------------------------------

    def get(self, table: str, key: str | None = None, default: Any = None) -> Any:
        """Get config value from a table.

        Args:
            table: Table name -- bare name for root files (e.g. "globals"),
                   path-like for subdirectories (e.g. "loaders/edge-loader").
            key: Optional dot-notation key (e.g. "database.host").
                 If None, returns the entire table dict.
            default: Value to return if key not found.

        Returns:
            A copy of the config value, or default if not found. Changing
            the copy leaves the store's cache as it was.
        """
        table = self._validate_table_name(table)
        with self._lock:
            entry = self._cache.get(table)
            if entry is None:
                return default
            data, _ = entry
            if key is None:
                return copy.deepcopy(data)
            found = self._get_nested(data, key, _MISSING)
            if found is _MISSING:
                return default
            return copy.deepcopy(found)

    def list_tables(self) -> list[str]:
        """List available config tables (including subdirectories).

        Returns:
            Sorted list of table names. Root files return bare names
            (e.g. "globals"), subdirectory files return path-like names
            (e.g. "loaders/edge-loader").
        """
        return sorted(self._table_files())

    @property
    def directory(self) -> Path:
        """The resolved directory the tables are read from."""
        return self._directory

    def refresh(self) -> None:
        """Re-read every table now, without waiting for the next poll.

        A table changed or added on disk notifies its watchers, and a table whose file is gone leaves the cache.
        """
        self._refresh_all()

    # -- Write ----------------------------------------------------------

    def set(
        self,
        table: str,
        key: str,
        value: Any,
        *,
        message: str | None = None,
        author: str | None = None,
    ) -> None:
        """Set a config value in a table.

        Writes to the YAML file, updates cache, and optionally commits to git.

        Args:
            table: Table name (YAML filename without extension).
            key: Dot-notation key (e.g. "database.host").
            value: Value to set.
            message: Git commit message (used only if directory is a git repo).
            author: Git author string (e.g. "Name <email>").

        Raises:
            PermissionError: If store is not writable.
            ValueError: The table's file is not a YAML mapping, so the write would replace it.
            OSError: The table's file exists but cannot be read.
        """
        if not self._writable:
            raise PermissionError("DirectoryConfigStore is read-only")

        table = self._validate_table_name(table)
        file_path = self._table_path(table)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        with self._repo_lock:
            with self._write_lock(file_path):
                data = self._load_for_write(file_path) if file_path.exists() else {}
                self._set_nested(data, key, copy.deepcopy(value))
                digest = self._write_yaml_locked(file_path, data)
            self._record_write(table, [file_path], (data, digest), message or f"config: set {table}.{key}", author)

        self._publish(table, data)

    def delete(
        self,
        table: str,
        key: str,
        *,
        message: str | None = None,
        author: str | None = None,
    ) -> None:
        """Delete a config key from a table.

        Args:
            table: Table name.
            key: Dot-notation key to delete.
            message: Git commit message.
            author: Git author string.

        Raises:
            PermissionError: If store is not writable.
            KeyError: If key does not exist.
            ValueError: The table's file is not a YAML mapping.
            OSError: The table's file exists but cannot be read.
        """
        if not self._writable:
            raise PermissionError("DirectoryConfigStore is read-only")

        table = self._validate_table_name(table)
        file_path = self._table_path(table)
        if not file_path.parent.is_dir():
            raise KeyError(f"Table '{table}' does not exist")
        with self._repo_lock:
            with self._write_lock(file_path):
                if not file_path.exists():
                    raise KeyError(f"Table '{table}' does not exist")
                data = self._load_for_write(file_path)
                self._delete_nested(data, key)
                digest = self._write_yaml_locked(file_path, data)
            self._record_write(table, [file_path], (data, digest), message or f"config: delete {table}.{key}", author)

        self._publish(table, data)

    def put_table(
        self,
        table: str,
        data: Mapping[str, Any],
        *,
        message: str | None = None,
        author: str | None = None,
    ) -> None:
        """Replace a table's whole document, creating the table if it is new.

        Args:
            table: Table name.
            data: The table's new document.
            message: Git commit message.
            author: Git author string.

        Raises:
            PermissionError: If store is not writable.
            TypeError: ``data`` is not a mapping.
        """
        if not self._writable:
            raise PermissionError("DirectoryConfigStore is read-only")
        if not isinstance(data, Mapping):
            raise TypeError(f"put_table needs a mapping, got {type(data).__name__}")

        table = self._validate_table_name(table)
        file_path = self._table_path(table)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        document = copy.deepcopy(dict(data))
        with self._repo_lock:
            with self._write_lock(file_path):
                digest = self._write_yaml_locked(file_path, document)
            self._record_write(table, [file_path], (document, digest), message or f"config: put {table}", author)

        self._publish(table, document)

    def delete_table(
        self,
        table: str,
        *,
        message: str | None = None,
        author: str | None = None,
    ) -> bool:
        """Delete a table's file, both where it has a ``.yaml`` and a ``.yml``. Its watchers get an empty mapping.

        Args:
            table: Table name.
            message: Git commit message.
            author: Git author string.

        Returns:
            True when the table existed, False when there was nothing to delete.

        Raises:
            PermissionError: If store is not writable.
        """
        if not self._writable:
            raise PermissionError("DirectoryConfigStore is read-only")

        table = self._validate_table_name(table)
        file_path = self._table_path(table)
        if not file_path.parent.is_dir():
            return False
        with self._repo_lock:
            with self._write_lock(file_path):
                removed = []
                for suffix in (".yaml", ".yml"):
                    candidate = self._directory / f"{table}{suffix}"
                    with suppress(FileNotFoundError):
                        candidate.unlink()
                        removed.append(candidate)
                if not removed:
                    return False
                dir_fd = os.open(str(file_path.parent), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            self._record_write(table, removed, None, message or f"config: delete table {table}", author)

        self._publish(table, {})
        return True

    def _record_write(
        self, table: str, file_paths: list[Path], entry: tuple[dict, bytes] | None, message: str, author: str | None
    ) -> None:
        """Cache the written table (None drops it) and commit it where the store is a git repo."""
        with self._lock:
            if entry is None:
                self._cache.pop(table, None)
            else:
                self._cache[table] = entry

        if self._is_git:
            self._git_commit(file_paths, message, author)

    def _publish(self, table: str, data: dict) -> None:
        """Push where asked and notify watchers, outside the repository lock as either may be slow."""
        if self._is_git and self._git_push:
            self._git_push_remote()
        self._notify_watchers(table, data)

    # -- Git ------------------------------------------------------------

    @property
    def is_git(self) -> bool:
        """Whether the config directory is inside a git repository."""
        return self._is_git

    @property
    def current_branch(self) -> str | None:
        """Current git branch name, or None if not a git repo or detached HEAD."""
        if not self._is_git or self._repo is None:
            return None
        try:
            symrefs = self._repo.refs.get_symrefs()
            head_target = symrefs.get(b"HEAD", b"")
            if head_target.startswith(b"refs/heads/"):
                return head_target[len(b"refs/heads/") :].decode("utf-8")
            return None
        except Exception:
            return None

    def list_branches(self) -> list[str]:
        """List all local git branches.

        Returns:
            Sorted list of branch names.

        Raises:
            RuntimeError: If not a git repo.
        """
        if not self._is_git or self._repo is None:
            raise RuntimeError("Directory is not a git repository")

        branches = []
        for ref in self._repo.refs:
            ref_str = ref.decode("utf-8") if isinstance(ref, bytes) else ref
            if ref_str.startswith("refs/heads/"):
                branches.append(ref_str[len("refs/heads/") :])

        return sorted(branches)

    def switch_branch(self, branch: str, create: bool = False) -> None:
        """Switch to a git branch.

        Args:
            branch: Branch name.
            create: If True, create the branch if it doesn't exist.
                    If False, raise ValueError if branch doesn't exist.

        Raises:
            RuntimeError: If not a git repo.
            ValueError: If branch doesn't exist and create=False, or a file has uncommitted changes.
        """
        if not self._is_git or self._repo is None:
            raise RuntimeError("Directory is not a git repository")

        ref_name = Ref(f"refs/heads/{branch}".encode())

        with self._repo_lock:
            existing = self.list_branches()
            if branch not in existing and not create:
                raise ValueError(f"Branch '{branch}' does not exist. Use create=True to create it.")
            if branch != self.current_branch:
                if changed := self._uncommitted():
                    raise ValueError(
                        f"Cannot switch to branch '{branch}' with uncommitted changes to: {', '.join(changed)}"
                    )
                if branch in existing:
                    git.checkout(self._repo, target=branch)
                else:
                    # A new branch starts at HEAD, so the working tree already matches it.
                    self._repo.refs[ref_name] = self._repo.head()
                    self._repo.refs.set_symbolic_ref(HEADREF, ref_name)
                    self._read_branch = branch
            changes = self._read_changes()

        logger.info(f"Switched to branch: {branch}")
        self._notify_changes(changes)

    # -- Watch ----------------------------------------------------------

    def on_change(self, table: str, callback: Callable[[str, dict], None]) -> None:
        """Register a callback for when a table's config changes, or its file appears or goes.

        The callback receives (table_name, new_data_dict) and is invoked
        from the background refresh thread. The dict is the callback's own
        copy of the table.

        Args:
            table: Table name to watch (supports path-like names e.g. "loaders/edge-loader").
            callback: Function called with (table_name, data) on change.
        """
        table = self._validate_table_name(table)
        if table not in self._watchers:
            self._watchers[table] = []
        self._watchers[table].append(callback)

    # -- Internal: Cache & Refresh --------------------------------------

    def _table_files(self) -> dict[str, Path]:
        """Return each table's file, the ``.yaml`` one where a table also has a ``.yml``, as writes choose."""
        files: dict[str, Path] = {}
        for pattern in ("**/*.yml", "**/*.yaml"):
            for path in self._directory.glob(pattern):
                if path.is_file():
                    files[self._path_to_table(self._directory, path)] = path
        return files

    def _refresh_loop(self) -> None:
        """Background polling loop."""
        while not self._shutdown_event.wait(timeout=self._refresh_interval):
            try:
                self._refresh_all()
            except Exception as e:
                logger.error(f"Config refresh failed: {e}")

    def _refresh_all(self) -> None:
        """Re-read all YAML files (including subdirectories), detect changes, notify watchers."""
        with self._repo_lock:
            changes = self._read_changes()
        self._notify_changes(changes)

    def _read_changes(self) -> list[tuple[str, dict]]:
        """Read every table into the cache and return the ones that changed, ``{}`` for one whose file is gone.

        A table whose file can't be read or parsed keeps its last good version, unless that came from another branch.
        """
        branch = self.current_branch
        files = self._table_files()
        with self._lock:
            # A table written since the glob has its file now, so it stays.
            gone = [t for t in self._cache if t not in files and not self._table_path(t).is_file()]
            held = {table: self._cache.pop(table)[0] for table in gone}
        unread: list[str] = []
        changes: list[tuple[str, dict]] = []

        for table, path in files.items():
            try:
                raw = path.read_bytes()
            except FileNotFoundError:
                unread.append(table)
                continue
            except OSError as e:
                logger.warning(f"Failed to read {path}: {e}")
                unread.append(table)
                continue
            digest = hashlib.sha256(raw).digest()

            with self._lock:
                cached = self._cache.get(table)
                if cached is not None and cached[1] == digest:
                    continue

            data = self._parse_yaml(path, raw)
            if data is None:
                unread.append(table)
                continue

            with self._lock:
                self._cache[table] = (data, digest)

            # A new file that is still empty says nothing yet, and {} would read as a table that is gone.
            old = cached[0] if cached else {}
            if old != data and (cached or self._read_once):
                changes.append((table, data))
        self._read_once = True
        if branch != self._read_branch:
            self._read_branch = branch
            with self._lock:
                held |= {table: self._cache.pop(table)[0] for table in unread if table in self._cache}
        return [(table, {}) for table, data in held.items() if data] + changes

    def _notify_changes(self, changes: list[tuple[str, dict]]) -> None:
        for table, data in changes:
            self._notify_watchers(table, data)

    def _notify_watchers(self, table: str, data: dict) -> None:
        """Invoke registered change callbacks for a table, so that each one's last call has the newest data."""
        for callback in list(self._watchers.get(table, [])):
            # What replaced it has calls of its own, which may already have come.
            if self._held(table) != data:
                return
            told: dict | None = data
            while told is not None:
                try:
                    callback(table, copy.deepcopy(told))
                except Exception as e:
                    logger.error(f"Config change callback error for '{table}': {e}")
                # Data that came during the call may have been told first, and this call would be the last.
                newest = self._held(table)
                told = newest if newest != told else None

    def _held(self, table: str) -> dict:
        """Return a table's cached data, ``{}`` for a table with none."""
        with self._lock:
            entry = self._cache.get(table)
        return entry[0] if entry else {}

    # -- Internal: Table Name Handling ---------------------------------

    @staticmethod
    def _validate_table_name(table: str) -> str:
        """Validate and normalise a table name.

        Normalises backslashes to forward slashes, strips leading/trailing
        slashes, and rejects path traversal attempts.

        Args:
            table: Table name to validate.

        Returns:
            Normalised table name.

        Raises:
            ValueError: If table name contains path traversal or is absolute.
        """
        # Normalise backslashes
        table = table.replace("\\", "/")
        # Strip leading/trailing slashes
        table = table.strip("/")

        if ".." in table.split("/"):
            raise ValueError(f"Table name must not contain '..': {table}")
        if not table:
            raise ValueError("Table name must not be empty")

        return table

    @staticmethod
    def _path_to_table(base_dir: Path, file_path: Path) -> str:
        """Convert a YAML file path to a table name.

        Args:
            base_dir: The config root directory.
            file_path: Absolute path to a YAML file.

        Returns:
            Table name with forward-slash separators (e.g. "loaders/edge-loader").
        """
        rel = file_path.relative_to(base_dir)
        return str(rel.with_suffix("")).replace(os.sep, "/")

    # -- Internal: YAML I/O ---------------------------------------------

    def _table_path(self, table: str) -> Path:
        """Get the YAML file path for a table name (supports subdirectories)."""
        # Table name uses "/" separators -- convert to path components
        path = self._directory / f"{table}.yaml"
        if not path.exists():
            yml_path = self._directory / f"{table}.yml"
            if yml_path.exists():
                return yml_path
        return path

    @staticmethod
    def _parse_yaml(path: Path, raw: bytes) -> dict | None:
        """Parse a table file's bytes, logging rather than raising.

        Returns:
            Parsed dict, or None on error.
        """
        try:
            data = safe_load(raw.decode("utf-8"))
            if data is None:
                return {}
            if not isinstance(data, dict):
                logger.warning(f"YAML file is not a mapping: {path}")
                return None
            return data
        except yaml.YAMLError as e:
            logger.warning(f"Failed to parse YAML {path}: {e}")
            return None
        except UnicodeDecodeError as e:
            logger.warning(f"YAML file is not UTF-8: {path}: {e}")
            return None

    @staticmethod
    def _load_for_write(path: Path) -> dict:
        """Load an existing table's mapping for a read-modify-write, raising rather than reading it as empty.

        Raises:
            ValueError: The file is not valid YAML, or not a mapping.
            OSError: The file cannot be read.
        """
        text = path.read_text(encoding="utf-8")
        try:
            data = safe_load(text)
        except yaml.YAMLError as e:
            raise ValueError(f"{path} is not valid YAML, so it is left as it is: {e}") from e
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise ValueError(f"{path} holds a {type(data).__name__}, not a mapping, so it is left as it is")
        return data

    @staticmethod
    @contextmanager
    def _write_lock(path: Path) -> Generator[None]:
        """Hold an exclusive advisory lock on the table's directory across a read-modify-write.

        The table file itself cannot carry the lock, because each write replaces its inode.

        Raises:
            NotImplementedError: On a platform without ``fcntl``, such as Windows.
        """
        # fcntl is POSIX only, so it is imported here and `import scalo` still works on Windows
        try:
            import fcntl
        except ModuleNotFoundError as e:
            raise NotImplementedError("DirectoryConfigStore writes need POSIX flock, which this platform lacks") from e
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            fcntl.flock(dir_fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(dir_fd, fcntl.LOCK_UN)
            os.close(dir_fd)

    def _write_yaml_locked(self, path: Path, data: dict) -> bytes:
        """Write YAML to a temporary sibling and rename it over the table.

        A reader, the refresh thread included, sees the old table or the new one, never a partial one.

        Returns:
            The SHA-256 of the bytes written, the table's cache key.
        """
        content = yaml.safe_dump(data, default_flow_style=False, sort_keys=True).encode("utf-8")
        owner: tuple[int, int] | None = None
        try:
            st = path.stat()
            mode = st.st_mode & 0o777
            owner = (st.st_uid, st.st_gid)
        except FileNotFoundError:
            mode = 0o644 & ~_process_umask()
        # The .tmp suffix keeps the half-written file out of the *.yaml / *.yml table scan.
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, mode)
            # The new inode belongs to the writer, so a table another uid or group reads keeps its owner,
            # and a write that cannot keep it fails rather than lock the readers out.
            if owner is not None:
                tmp_stat = os.stat(tmp_name)
                if (tmp_stat.st_uid, tmp_stat.st_gid) != owner:
                    os.chown(tmp_name, *owner)
            os.replace(tmp_name, path)
            # The rename lives in the directory, which a crash can lose until it is synced too.
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError as e:
            with suppress(FileNotFoundError):
                os.unlink(tmp_name)
            raise OSError(f"Failed to write {path}: {e}") from e
        return hashlib.sha256(content).digest()

    # -- Internal: Nested Key Access ------------------------------------

    @staticmethod
    def _get_nested(d: dict, key: str, default: Any = None) -> Any:
        """Get nested dict value from dot-notation key.

        Example: _get_nested({"database": {"host": "localhost"}}, "database.host")
                 -> "localhost"
        """
        keys = key.split(".")
        current = d
        for k in keys:
            if not isinstance(current, dict):
                return default
            current = current.get(k)
            if current is None:
                return default
        return current

    @staticmethod
    def _set_nested(d: dict, key: str, value: Any) -> None:
        """Set nested dict value from dot-notation key.

        Example: _set_nested({}, "database.host", "localhost")
                 -> {"database": {"host": "localhost"}}
        """
        keys = key.split(".")
        for k in keys[:-1]:
            child = d.get(k)
            if child is None:
                child = d[k] = {}
            d = child
        d[keys[-1]] = value

    @staticmethod
    def _delete_nested(d: dict, key: str) -> None:
        """Delete nested dict value from dot-notation key.

        Raises KeyError if key doesn't exist.
        """
        keys = key.split(".")
        current = d
        for k in keys[:-1]:
            if not isinstance(current, dict) or k not in current:
                raise KeyError(f"Key '{key}' not found")
            current = current[k]
        if not isinstance(current, dict) or keys[-1] not in current:
            raise KeyError(f"Key '{key}' not found")
        del current[keys[-1]]

    # -- Internal: Git (dulwich) ----------------------------------------

    def _open_git_repo(self) -> bool:
        """Open the directory as a dulwich git repo, never a repo above it, as scalo-rs does."""
        try:
            self._repo = DulwichRepo(str(self._directory))
            return True
        except NotGitRepository:
            self._repo = None
            return False
        except Exception as e:
            logger.warning(f"Failed to open git repo at {self._directory}: {e}")
            self._repo = None
            return False

    def _uncommitted(self) -> list[str]:
        """Return the files that differ from HEAD, untracked ones included and ignored ones not."""
        if self._repo is None:
            return []
        status = git.status(self._repo, untracked_files="all")
        paths = [*status.unstaged, *status.untracked]
        for staged in status.staged.values():
            paths.extend(staged)
        return sorted({os.fsdecode(path) for path in paths})

    def _git_commit(self, file_paths: list[Path], message: str, author: str | None = None) -> None:
        """Stage and commit files using dulwich."""
        if self._repo is None:
            return

        try:
            repo_root = Path(self._repo.path)
            rel_paths = [str(path.relative_to(repo_root)) for path in file_paths]

            # Stage and commit via porcelain
            git.add(self._repo, paths=rel_paths)

            author_bytes = author.encode("utf-8") if author else None
            commit_id = git.commit(
                self._repo,
                message=message.encode("utf-8"),
                author=author_bytes,
                committer=author_bytes,
            )
            logger.debug(f"Git commit {commit_id.decode()[:8]}: {message}")
        except Exception as e:
            logger.error(f"Git commit failed: {e}")

    def _git_push_remote(self) -> None:
        """Push current branch to remote origin using dulwich."""
        if self._repo is None:
            return

        branch = self.current_branch
        if branch is None:
            logger.warning("Cannot push: detached HEAD")
            return

        try:
            refspec = f"refs/heads/{branch}".encode()
            # dulwich reports to stdout and stderr, and its success line has the remote's URL, credentials included.
            quiet = io.BytesIO()
            pushed = git.push(
                self._repo, remote_location="origin", refspecs=[refspec], outstream=quiet, errstream=quiet
            )
            if refused := [error for error in (pushed.ref_status or {}).values() if error]:
                logger.error(f"Git push to origin/{branch} was refused: {', '.join(refused)}")
                return
            logger.debug(f"Git pushed to origin/{branch}")
        except Exception as e:
            logger.error(f"Git push failed: {e}")
