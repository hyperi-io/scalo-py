"""Unit tests for file provider."""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from scalo.secrets.exceptions import (
    ProviderError,
    SecretAlreadyExistsError,
    SecretNotFoundError,
    SecretPermissionError,
)
from scalo.secrets.providers import file as file_module
from scalo.secrets.providers.file import FileProvider
from scalo.secrets.types import SecretFilter


class TestFileProvider:
    """Tests for FileProvider."""

    def test_provider_name(self):
        """Test provider name."""
        provider = FileProvider()
        assert provider.name == "file"

    def test_read_text_file(self, tmp_path):
        """Test reading a plain text file."""
        secret_file = tmp_path / "secret.txt"
        secret_file.write_text("my-secret-value")

        provider = FileProvider()
        result = provider.get_sync(str(secret_file))

        assert result.decode() == "my-secret-value"
        assert result.source == "file"
        assert result.version is not None  # mtime:size

    def test_read_binary_file(self, tmp_path):
        """Test reading a binary file."""
        secret_file = tmp_path / "secret.bin"
        binary_data = bytes([0x00, 0x01, 0x02, 0xFF])
        secret_file.write_bytes(binary_data)

        provider = FileProvider()
        result = provider.get_sync(str(secret_file))

        assert result.data == binary_data

    def test_read_json_with_key(self, tmp_path):
        """Test reading a specific key from JSON file."""
        secret_file = tmp_path / "secrets.json"
        data = {"api_key": "secret123", "password": "hunter2"}
        secret_file.write_text(json.dumps(data))

        provider = FileProvider()
        result = provider.get_sync(str(secret_file), key="api_key")

        assert result.decode() == "secret123"

    def test_read_json_nested_value(self, tmp_path):
        """Test reading a nested JSON value (returns JSON string)."""
        secret_file = tmp_path / "secrets.json"
        data = {"database": {"host": "localhost", "port": 5432}}
        secret_file.write_text(json.dumps(data))

        provider = FileProvider()
        result = provider.get_sync(str(secret_file), key="database")

        # Nested objects are returned as JSON
        parsed = json.loads(result.decode())
        assert parsed["host"] == "localhost"
        assert parsed["port"] == 5432

    def test_file_not_found(self, tmp_path):
        """Test error when file doesn't exist."""
        provider = FileProvider()

        with pytest.raises(SecretNotFoundError) as exc_info:
            provider.get_sync(str(tmp_path / "nonexistent.txt"))

        assert "nonexistent.txt" in str(exc_info.value)
        assert exc_info.value.provider == "file"

    def test_json_key_not_found(self, tmp_path):
        """Test error when JSON key doesn't exist."""
        secret_file = tmp_path / "secrets.json"
        secret_file.write_text('{"existing": "value"}')

        provider = FileProvider()

        with pytest.raises(SecretNotFoundError) as exc_info:
            provider.get_sync(str(secret_file), key="nonexistent")

        assert "nonexistent" in str(exc_info.value)

    def test_invalid_json(self, tmp_path):
        """Test error when file is not valid JSON."""
        secret_file = tmp_path / "invalid.json"
        secret_file.write_text("not valid json {")

        provider = FileProvider()

        with pytest.raises(ProviderError) as exc_info:
            provider.get_sync(str(secret_file), key="anything")

        assert "invalid JSON" in str(exc_info.value)

    def test_version_from_mtime(self, tmp_path):
        """Test that version is computed from file metadata."""
        import time

        secret_file = tmp_path / "secret.txt"
        secret_file.write_text("value1")

        provider = FileProvider()
        result1 = provider.get_sync(str(secret_file))

        # Ensure mtime changes (filesystem may have 1-second resolution)
        time.sleep(0.1)

        # Modify file with different size to guarantee version change
        secret_file.write_text("value2-longer-content")
        result2 = provider.get_sync(str(secret_file))

        # Versions should be different after modification
        assert result1.version != result2.version

    def test_health_check_sync(self):
        """Test health check always returns True."""
        provider = FileProvider()
        assert provider.health_check_sync() is True

    @pytest.mark.asyncio
    async def test_get_async(self, tmp_path):
        """Test async get delegates to sync."""
        secret_file = tmp_path / "secret.txt"
        secret_file.write_text("async-value")

        provider = FileProvider()
        result = await provider.get_async(str(secret_file))

        assert result.decode() == "async-value"

    @pytest.mark.asyncio
    async def test_health_check_async(self):
        """Test async health check."""
        provider = FileProvider()
        assert await provider.health_check_async() is True

    def test_kubernetes_secrets_style(self, tmp_path):
        """Test reading Kubernetes-style mounted secrets."""
        # Kubernetes mounts secrets as individual files in a directory
        secrets_dir = tmp_path / "secrets"
        secrets_dir.mkdir()
        (secrets_dir / "username").write_text("admin")
        (secrets_dir / "password").write_text("s3cr3t")

        provider = FileProvider()

        username = provider.get_sync(str(secrets_dir / "username"))
        password = provider.get_sync(str(secrets_dir / "password"))

        assert username.decode() == "admin"
        assert password.decode() == "s3cr3t"

    def test_docker_secrets_style(self, tmp_path):
        """Test reading Docker-style secrets from /run/secrets."""
        # Docker mounts secrets in /run/secrets/
        run_secrets = tmp_path / "run" / "secrets"
        run_secrets.mkdir(parents=True)
        (run_secrets / "db_password").write_text("docker-secret")

        provider = FileProvider()
        result = provider.get_sync(str(run_secrets / "db_password"))

        assert result.decode() == "docker-secret"

    def test_whitespace_preserved(self, tmp_path):
        """Test that whitespace in secrets is preserved."""
        secret_file = tmp_path / "secret.txt"
        # Secrets often have trailing newlines from echo
        secret_file.write_text("value-with-newline\n")

        provider = FileProvider()
        result = provider.get_sync(str(secret_file))

        assert result.decode() == "value-with-newline\n"

    def test_empty_file(self, tmp_path):
        """Test reading an empty file."""
        secret_file = tmp_path / "empty.txt"
        secret_file.write_text("")

        provider = FileProvider()
        result = provider.get_sync(str(secret_file))

        assert result.data == b""
        assert result.decode() == ""


class TestFileProviderMetadata:
    """Tests for FileProvider get_metadata."""

    def test_get_metadata_returns_stat_based_info(self, tmp_path):
        """get_metadata_sync reads timestamps from stat()."""
        secret_file = tmp_path / "secret.txt"
        secret_file.write_text("value")

        provider = FileProvider()
        md = provider.get_metadata_sync(str(secret_file))

        assert md.name == str(secret_file)
        assert md.created_at is not None
        assert md.updated_at is not None
        assert md.source == "file"
        # File provider has no concept of tags / version_count / expires_at
        assert md.tags is None
        assert md.version_count is None
        assert md.expires_at is None

    def test_get_metadata_missing_file_raises(self, tmp_path):
        """get_metadata_sync raises SecretNotFoundError for missing files."""
        provider = FileProvider()
        with pytest.raises(SecretNotFoundError):
            provider.get_metadata_sync(str(tmp_path / "does_not_exist"))

    @pytest.mark.asyncio
    async def test_get_metadata_async_delegates(self, tmp_path):
        secret_file = tmp_path / "secret.txt"
        secret_file.write_text("v")
        provider = FileProvider()
        md = await provider.get_metadata_async(str(secret_file))
        assert md.name == str(secret_file)


class TestFileProviderList:
    """Tests for FileProvider list."""

    def test_list_directory_returns_files(self, tmp_path):
        """list_sync treats prefix as a directory and returns its files."""
        (tmp_path / "a").write_text("1")
        (tmp_path / "b").write_text("2")
        (tmp_path / "c").write_text("3")

        provider = FileProvider()
        result = provider.list_sync(SecretFilter(prefix=str(tmp_path)))

        assert sorted(Path(p).name for p in result) == ["a", "b", "c"]

    def test_list_pattern_filters_fnmatch(self, tmp_path):
        """list_sync applies fnmatch pattern as client-side filter."""
        (tmp_path / "api_key").write_text("1")
        (tmp_path / "db_password").write_text("2")
        (tmp_path / "api_token").write_text("3")

        provider = FileProvider()
        result = provider.list_sync(SecretFilter(prefix=str(tmp_path), pattern="api_*"))

        names = sorted(Path(p).name for p in result)
        assert names == ["api_key", "api_token"]

    def test_list_no_filter_returns_empty(self, tmp_path):
        """list_sync without a prefix returns empty (no 'list all' concept)."""
        (tmp_path / "a").write_text("1")
        provider = FileProvider()
        # No filter means no prefix -> provider cannot enumerate without a root
        result = provider.list_sync(None)
        assert result == []

    def test_list_missing_directory_returns_empty(self, tmp_path):
        """list_sync returns empty for a non-existent prefix directory."""
        provider = FileProvider()
        result = provider.list_sync(SecretFilter(prefix=str(tmp_path / "missing")))
        assert result == []

    def test_list_tags_ignored(self, tmp_path):
        """list_sync ignores tags filter (file provider has no tags)."""
        (tmp_path / "a").write_text("1")
        provider = FileProvider()
        result = provider.list_sync(SecretFilter(prefix=str(tmp_path), tags={"env": "prod"}))
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_list_async_delegates(self, tmp_path):
        (tmp_path / "a").write_text("1")
        provider = FileProvider()
        result = await provider.list_async(SecretFilter(prefix=str(tmp_path)))
        assert len(result) == 1


class TestFileProviderCreate:
    """Tests for FileProvider create."""

    def test_create_new_file(self, tmp_path):
        """create_sync writes a new file and returns metadata."""
        path = str(tmp_path / "new_secret")
        provider = FileProvider()

        md = provider.create_sync(path, b"value")

        assert Path(path).read_bytes() == b"value"
        assert md.name == path
        assert md.source == "file"

    def test_create_already_exists_raises(self, tmp_path):
        """create_sync raises SecretAlreadyExistsError if file exists."""
        path = tmp_path / "existing"
        path.write_text("old")

        provider = FileProvider()
        with pytest.raises(SecretAlreadyExistsError):
            provider.create_sync(str(path), b"new")

        # Original content should not be overwritten
        assert path.read_text() == "old"

    def test_create_tags_ignored(self, tmp_path):
        """create_sync ignores the tags argument (file provider has no tags)."""
        path = str(tmp_path / "tagged")
        provider = FileProvider()
        md = provider.create_sync(path, b"v", tags={"env": "prod"})
        assert md.tags is None

    @pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root writes anywhere")
    def test_create_permission_denied(self, tmp_path):
        """create_sync raises SecretPermissionError on OSError PermissionError."""
        # Make tmp_path read-only so we cannot create files inside
        os.chmod(tmp_path, 0o500)
        try:
            provider = FileProvider()
            with pytest.raises(SecretPermissionError) as exc_info:
                provider.create_sync(str(tmp_path / "denied"), b"v")
            assert exc_info.value.operation == "create"
        finally:
            os.chmod(tmp_path, 0o700)

    @pytest.mark.asyncio
    async def test_create_async_delegates(self, tmp_path):
        path = str(tmp_path / "async_secret")
        provider = FileProvider()
        md = await provider.create_async(path, b"v")
        assert md.name == path


class TestFileProviderUpdate:
    """Tests for FileProvider update."""

    def test_update_existing_file(self, tmp_path):
        path = tmp_path / "secret"
        path.write_text("old")

        provider = FileProvider()
        md = provider.update_sync(str(path), b"new")

        assert path.read_bytes() == b"new"
        assert md.name == str(path)

    def test_update_missing_raises(self, tmp_path):
        provider = FileProvider()
        with pytest.raises(SecretNotFoundError):
            provider.update_sync(str(tmp_path / "missing"), b"v")

    @pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root writes anywhere")
    def test_update_permission_denied(self, tmp_path):
        path = tmp_path / "readonly"
        path.write_text("v")
        os.chmod(path, 0o400)
        try:
            provider = FileProvider()
            with pytest.raises(SecretPermissionError) as exc_info:
                provider.update_sync(str(path), b"new")
            assert exc_info.value.operation == "update"
        finally:
            os.chmod(path, 0o600)

    @pytest.mark.asyncio
    async def test_update_async_delegates(self, tmp_path):
        path = tmp_path / "secret"
        path.write_text("old")
        provider = FileProvider()
        md = await provider.update_async(str(path), b"new")
        assert md.name == str(path)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture(params=[0o000, 0o022, 0o277], ids=["umask-000", "umask-022", "umask-277"])
def process_umask(request, tmp_path):
    """Run the test under a given umask, after tmp_path is made so it stays writable."""
    previous = os.umask(request.param)
    yield request.param
    os.umask(previous)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
class TestFileProviderModes:
    """Secret files are 0o600 and the directories the provider makes are 0o700, whatever the umask."""

    def test_create_writes_owner_only(self, tmp_path, process_umask):
        path = tmp_path / "secret"
        FileProvider().create_sync(str(path), b"value")
        assert _mode(path) == 0o600
        assert path.read_bytes() == b"value"

    def test_create_makes_missing_directories_owner_only(self, tmp_path, process_umask):
        before = _mode(tmp_path)
        path = tmp_path / "a" / "b" / "secret"
        FileProvider().create_sync(str(path), b"value")
        assert _mode(tmp_path / "a") == 0o700
        assert _mode(tmp_path / "a" / "b") == 0o700
        assert _mode(path) == 0o600
        # A directory the provider did not make keeps its mode.
        assert _mode(tmp_path) == before

    @pytest.mark.parametrize("operation", ["update", "create"])
    def test_a_write_that_fails_partway_leaves_the_old_secret(self, tmp_path, operation):
        """A file-size limit makes the write fail after 1 KiB, as a full disk would."""
        provider = "scalo.secrets.providers.file.FileProvider()"
        path = tmp_path / "secret"
        if operation == "update":
            path.write_bytes(b"old-secret")
        script = (
            "import resource, signal, sys\n"
            "import scalo.secrets.providers.file\n"
            "signal.signal(signal.SIGXFSZ, signal.SIG_IGN)\n"
            "resource.setrlimit(resource.RLIMIT_FSIZE, (1024, resource.RLIM_INFINITY))\n"
            "try:\n"
            f"    {provider}.{operation}_sync(sys.argv[1], b'x' * 8192)\n"
            "except Exception as exc:\n"
            "    print(type(exc).__name__)\n"
        )
        done = subprocess.run(
            [sys.executable, "-c", script, str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        assert done.stdout.strip() == "ProviderError", done.stderr
        if operation == "update":
            assert path.read_bytes() == b"old-secret"
        else:
            assert not path.exists(), "a failed create left a partial secret behind"
        assert sorted(p.name for p in tmp_path.iterdir()) == (["secret"] if operation == "update" else [])

    def test_update_tightens_a_readable_file(self, tmp_path, process_umask):
        path = tmp_path / "secret"
        path.write_bytes(b"old-value-that-is-longer")
        path.chmod(0o644)
        FileProvider().update_sync(str(path), b"new")
        assert _mode(path) == 0o600
        assert path.read_bytes() == b"new"


class TestFileProviderDelete:
    """Tests for FileProvider delete."""

    def test_delete_existing_file(self, tmp_path):
        path = tmp_path / "secret"
        path.write_text("v")

        provider = FileProvider()
        provider.delete_sync(str(path))

        assert not path.exists()

    def test_delete_missing_raises(self, tmp_path):
        provider = FileProvider()
        with pytest.raises(SecretNotFoundError):
            provider.delete_sync(str(tmp_path / "missing"))

    @pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root writes anywhere")
    def test_delete_permission_denied(self, tmp_path):
        path = tmp_path / "secret"
        path.write_text("v")
        # Remove write permission on the parent directory (needed to unlink)
        os.chmod(tmp_path, 0o500)
        try:
            provider = FileProvider()
            with pytest.raises(SecretPermissionError) as exc_info:
                provider.delete_sync(str(path))
            assert exc_info.value.operation == "delete"
        finally:
            os.chmod(tmp_path, 0o700)

    @pytest.mark.asyncio
    async def test_delete_async_delegates(self, tmp_path):
        path = tmp_path / "secret"
        path.write_text("v")
        provider = FileProvider()
        await provider.delete_async(str(path))
        assert not path.exists()


class TestFileProviderRoot:
    """``root=`` confines every operation to one directory."""

    @pytest.fixture
    def confined(self, tmp_path):
        root = tmp_path / "secrets"
        root.mkdir()
        (root / "db").write_text("inside")
        (tmp_path / "outside").write_text("outside")
        (root / "escape").symlink_to(tmp_path / "outside")
        return FileProvider(root=root), root, tmp_path

    @pytest.mark.parametrize("name", ["db", "{root}/db"])
    def test_a_path_under_the_root_is_read(self, confined, name):
        provider, root, _ = confined
        assert provider.get_sync(name.format(root=root)).decode() == "inside"

    @pytest.mark.parametrize("name", ["../outside", "{tmp}/outside", "escape", "/etc/hostname"])
    @pytest.mark.parametrize(
        "operation",
        [
            lambda p, n: p.get_sync(n),
            lambda p, n: p.get_metadata_sync(n),
            lambda p, n: p.create_sync(n, b"x"),
            lambda p, n: p.update_sync(n, b"x"),
            lambda p, n: p.delete_sync(n),
            lambda p, n: p.list_sync(SecretFilter(prefix=n)),
        ],
        ids=["get", "metadata", "create", "update", "delete", "list"],
    )
    def test_a_path_outside_the_root_is_refused(self, confined, name, operation):
        provider, _, tmp_path = confined
        with pytest.raises(SecretPermissionError, match="confined to"):
            operation(provider, name.format(tmp=tmp_path))
        assert (tmp_path / "outside").read_text() == "outside"

    def test_without_a_root_any_path_is_read(self, confined):
        _, _, tmp_path = confined
        assert FileProvider().get_sync(str(tmp_path / "outside")).decode() == "outside"

    def test_from_config_takes_the_root(self, confined):
        from scalo.secrets import SecretsManager

        _, root, tmp_path = confined
        manager = SecretsManager.from_config({"file": {"root": str(root)}})
        assert manager.get_sync("db").decode() == "inside"
        with pytest.raises(SecretPermissionError):
            manager.get_sync(str(tmp_path / "outside"))

    def test_the_root_is_part_of_the_cache_identity(self, tmp_path):
        assert FileProvider().cache_identity(b"salt") == ("file",)
        first = FileProvider(root=tmp_path / "a").cache_identity(b"salt")
        second = FileProvider(root=tmp_path / "b").cache_identity(b"salt")
        assert first != second
        assert first[0] == "file"

    def test_two_roots_sharing_a_disk_cache_read_their_own_files(self, tmp_path):
        from scalo.secrets import SecretsManager
        from scalo.secrets.types import CacheConfig

        for name, value in (("a", "alpha"), ("b", "bravo")):
            (tmp_path / name).mkdir()
            (tmp_path / name / "db").write_text(value)
        cache = CacheConfig(enabled=True, directory=str(tmp_path / "cache"), encryption_key="k" * 32, ttl_secs=3600)

        first = SecretsManager(providers={"file": FileProvider(root=tmp_path / "a")}, cache_config=cache)
        assert first.get_sync("db").decode() == "alpha"
        second = SecretsManager(providers={"file": FileProvider(root=tmp_path / "b")}, cache_config=cache)
        assert second.get_sync("db").decode() == "bravo"


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads through any mode")
@pytest.mark.parametrize("locked", ["directory", "file"])
@pytest.mark.parametrize(
    ("call", "args"),
    [("get_sync", ()), ("get_metadata_sync", ()), ("update_sync", (b"two",)), ("delete_sync", ())],
    ids=["get", "get_metadata", "update", "delete"],
)
def test_a_secret_this_process_may_not_reach_is_refused_and_not_reported_missing(tmp_path, locked, call, args):
    """A missing file and a denied one empty the cache for different reasons, and only one is a fault to fix."""
    directory = tmp_path / "locked"
    directory.mkdir()
    secret = directory / "token"
    secret.write_text("made-up", encoding="utf-8")
    target = directory if locked == "directory" else secret
    target.chmod(0)
    try:
        if locked == "file" and call in ("get_metadata_sync", "delete_sync"):
            # Both need the directory's permissions, not the file's.
            getattr(FileProvider(), call)(str(secret), *args)
            return
        with pytest.raises(SecretPermissionError) as caught:
            getattr(FileProvider(), call)(str(secret), *args)
        assert caught.value.operation == {"update_sync": "update", "delete_sync": "delete"}.get(call, "read")
    finally:
        if target.exists():
            target.chmod(0o700)


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads through any mode")
@pytest.mark.parametrize("mode", [0o000, 0o300, 0o400], ids=["locked", "write-only", "names-only"])
def test_listing_a_directory_this_process_may_not_read_is_refused(tmp_path, mode):
    directory = tmp_path / "locked"
    directory.mkdir()
    (directory / "token").write_text("made-up", encoding="utf-8")
    directory.chmod(mode)
    try:
        with pytest.raises(SecretPermissionError) as caught:
            FileProvider().list_sync(SecretFilter(prefix=str(directory)))
        assert caught.value.operation == "list"
    finally:
        directory.chmod(0o700)


def test_listing_skips_what_is_not_a_file(tmp_path, monkeypatch):
    (tmp_path / "token").write_text("made-up", encoding="utf-8")
    (tmp_path / "link").symlink_to(tmp_path / "token")
    (tmp_path / "directory").mkdir()
    (tmp_path / "dangling").symlink_to(tmp_path / "gone")
    entries = [*tmp_path.iterdir(), tmp_path / "removed-while-listing"]
    monkeypatch.setattr(Path, "iterdir", lambda _self: iter(entries))
    listed = FileProvider().list_sync(SecretFilter(prefix=str(tmp_path)))
    assert listed == [str(tmp_path / "link"), str(tmp_path / "token")]


@pytest.mark.parametrize("escape", ["../outside/new", "{absolute}", "link/new"], ids=["dots", "absolute", "link"])
def test_a_create_with_an_impossible_name_makes_no_directory_outside_the_root(tmp_path, escape):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "link").symlink_to(outside)
    with pytest.raises(ProviderError, match="failed to create"):
        FileProvider(root=root).create_sync(f"{escape.format(absolute=outside / 'new')}/a\0b", b"made-up")
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("rooted", [False, True], ids=["no-root", "root"])
def test_a_name_no_file_can_have_is_not_found(tmp_path, rooted):
    provider = FileProvider(root=tmp_path if rooted else None)
    assert provider.list_sync(SecretFilter(prefix="a\0b")) == []
    for call in (provider.get_sync, provider.get_metadata_sync, provider.delete_sync):
        with pytest.raises(SecretNotFoundError):
            call("a\0b")
    with pytest.raises(SecretNotFoundError):
        provider.update_sync("a\0b", b"made-up")
    with pytest.raises(ProviderError):
        provider.create_sync("a\0b", b"made-up")


@pytest.mark.parametrize(
    ("call", "args"),
    [("get_sync", ()), ("get_metadata_sync", ()), ("update_sync", (b"two",)), ("delete_sync", ())],
    ids=["get", "get_metadata", "update", "delete"],
)
def test_a_secret_that_goes_after_the_check_is_not_found(tmp_path, monkeypatch, call, args):
    provider = FileProvider()
    secret = tmp_path / "token"
    secret.write_text("made-up", encoding="utf-8")
    check = provider._require

    def check_then_remove(*of):
        check(*of)
        secret.unlink()

    monkeypatch.setattr(provider, "_require", check_then_remove)
    with pytest.raises(SecretNotFoundError):
        getattr(provider, call)(str(secret), *args)


@pytest.mark.parametrize(
    ("call", "error"), [("create_sync", ProviderError), ("update_sync", SecretNotFoundError)], ids=["create", "update"]
)
def test_a_secret_removed_just_after_its_write_raises_a_secrets_error(tmp_path, monkeypatch, call, error):
    secret = tmp_path / "token"
    if call == "update_sync":
        secret.write_text("made-up", encoding="utf-8")
    write = file_module._write_private

    def write_then_remove(path, value, *, replace):
        write(path, value, replace=replace)
        path.unlink()

    monkeypatch.setattr(file_module, "_write_private", write_then_remove)
    with pytest.raises(error):
        getattr(FileProvider(), call)(str(secret), b"two")
