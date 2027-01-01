"""Unit tests for secrets manager."""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scalo._env_compat import set_env_prefix
from scalo._ignored import forget_ignored, ignored_settings
from scalo.crypto import TlsException
from scalo.secrets.exceptions import (
    ProviderNotConfiguredError,
    SecretAlreadyExistsError,
    SecretNotFoundError,
    SecretsError,
    VersioningNotSupportedError,
)
from scalo.secrets.manager import SecretsManager
from scalo.secrets.providers.base import deadline
from scalo.secrets.providers.file import FileProvider
from scalo.secrets.providers.kubernetes import KubernetesProvider
from scalo.secrets.types import (
    CacheConfig,
    RotationEvent,
    SecretFilter,
    SecretValue,
    SourceConfig,
)


class TestSecretsManager:
    """Tests for SecretsManager."""

    def test_default_construction(self):
        """Test creating manager with defaults."""
        manager = SecretsManager()

        assert manager._providers["file"] is not None
        assert manager._cache is not None

    @pytest.mark.parametrize("config", [None, {}], ids=["none", "empty"])
    def test_from_config_with_no_secrets_section_gives_the_file_provider(self, config):
        """``settings.get("secrets")`` returns None with no secrets key, and that builds a working manager."""
        manager = SecretsManager.from_config(config)

        assert list(manager._providers) == ["file"]

    def test_cache_disabled(self, tmp_path):
        """Test manager with caching disabled."""
        manager = SecretsManager(cache=CacheConfig(enabled=False))

        # File provider should still work
        secret_file = tmp_path / "secret.txt"
        secret_file.write_text("my-value")

        result = manager.get_sync(str(secret_file))
        assert result.decode() == "my-value"

    def test_get_sync_file_provider(self, tmp_path):
        """Test synchronous get from file provider."""
        secret_file = tmp_path / "secret.txt"
        secret_file.write_text("sync-secret")

        manager = SecretsManager()
        result = manager.get_sync(str(secret_file))

        assert result.decode() == "sync-secret"
        assert result.source == "file"

    @pytest.mark.asyncio
    async def test_get_async_file_provider(self, tmp_path):
        """Test async get from file provider."""
        secret_file = tmp_path / "secret.txt"
        secret_file.write_text("async-secret")

        manager = SecretsManager()
        result = await manager.get(str(secret_file))

        assert result.decode() == "async-secret"

    def test_get_string(self, tmp_path):
        """Test get_string convenience method."""
        secret_file = tmp_path / "secret.txt"
        secret_file.write_text("string-value")

        manager = SecretsManager()
        result = manager.get_string_sync(str(secret_file))

        assert result == "string-value"
        assert isinstance(result, str)

    @pytest.mark.asyncio
    async def test_get_string_async(self, tmp_path):
        """Test async get_string."""
        secret_file = tmp_path / "secret.txt"
        secret_file.write_text("async-string")

        manager = SecretsManager()
        result = await manager.get_string(str(secret_file))

        assert result == "async-string"

    def test_memory_cache_hit(self, tmp_path):
        """Test that memory cache is used on second access."""
        secret_file = tmp_path / "secret.txt"
        secret_file.write_text("original-value")

        # Use custom cache config with short TTL for testing
        cache_config = CacheConfig(
            enabled=True,
            directory=str(tmp_path / "cache"),
            ttl_secs=3600,
        )
        manager = SecretsManager(cache=cache_config)

        # First access - from file
        result1 = manager.get_sync(str(secret_file))
        assert result1.decode() == "original-value"

        # Modify file
        secret_file.write_text("new-value")

        # Second access should use memory cache
        result2 = manager.get_sync(str(secret_file))
        assert result2.decode() == "original-value"  # Still cached

    def test_disk_cache_persistence(self, tmp_path):
        """Test that disk cache persists across manager instances."""
        secret_file = tmp_path / "secret.txt"
        cache_dir = tmp_path / "cache"
        secret_file.write_text("persistent-value")

        # The disk tier writes only sealed entries unless plaintext is opted in.
        cache_config = CacheConfig(enabled=True, directory=str(cache_dir), encryption_key=b"k" * 32)

        # First manager - populate cache
        manager1 = SecretsManager(cache=cache_config)
        result1 = manager1.get_sync(str(secret_file))
        assert result1.decode() == "persistent-value"

        # Delete the original file
        secret_file.unlink()

        # Second manager - should use disk cache
        manager2 = SecretsManager(cache=cache_config)
        # Clear memory cache (new instance has empty memory cache)
        result2 = manager2.get_sync(str(secret_file))
        assert result2.decode() == "persistent-value"

    def test_json_key_extraction(self, tmp_path):
        """Test extracting specific key from JSON secret."""
        secret_file = tmp_path / "secrets.json"
        secret_file.write_text('{"api_key": "secret123", "other": "value"}')

        manager = SecretsManager()
        result = manager.get_sync(str(secret_file), key="api_key")

        assert result.decode() == "secret123"

    def test_provider_not_configured(self):
        """Test error when requesting unconfigured provider."""
        manager = SecretsManager()  # No OpenBao configured

        with pytest.raises(ProviderNotConfiguredError):
            manager.get_sync("secret/path", provider="openbao")

    def test_rotation_callback(self, tmp_path):
        """Test rotation callback is called when version changes.

        Rotation is detected when a provider fetch returns a different version
        than what was previously cached in memory.
        """
        secret_file = tmp_path / "secret.txt"
        secret_file.write_text("value-v1")

        events = []

        def on_rotation(event: RotationEvent):
            events.append(event)

        cache_config = CacheConfig(
            enabled=True,  # Rotation compares against the cached version
            directory=str(tmp_path / "cache"),
            ttl_secs=0,  # TTL of 0 means always re-fetch
        )
        manager = SecretsManager(cache=cache_config)
        cache_key = f"file:{secret_file}:"
        manager.on_rotation(on_rotation, names=[cache_key])

        # First fetch - stores in memory cache
        result1 = manager.get_sync(str(secret_file))
        assert result1.decode() == "value-v1"

        # Modify file (changes version based on mtime)
        import time

        time.sleep(0.1)  # Ensure mtime changes
        secret_file.write_text("value-v2")

        # Second fetch - cache is expired (ttl=0), so will re-fetch from provider
        # This should detect rotation since version changed
        result2 = manager.get_sync(str(secret_file))
        assert result2.decode() == "value-v2"

        # Callback should have been called
        assert len(events) == 1
        assert secret_file.name in events[0].name

    def test_health_check_sync(self):
        """Test sync health check."""
        manager = SecretsManager()
        health = manager.health_check_sync()

        assert "file" in health
        assert health["file"] is True

    @pytest.mark.asyncio
    async def test_health_check_async(self):
        """Test async health check."""
        manager = SecretsManager()
        health = await manager.health_check()

        assert "file" in health
        assert health["file"] is True

    def test_multiple_secrets(self, tmp_path):
        """Test fetching multiple different secrets."""
        (tmp_path / "secret1.txt").write_text("value1")
        (tmp_path / "secret2.txt").write_text("value2")
        (tmp_path / "secret3.txt").write_text("value3")

        manager = SecretsManager()

        r1 = manager.get_sync(str(tmp_path / "secret1.txt"))
        r2 = manager.get_sync(str(tmp_path / "secret2.txt"))
        r3 = manager.get_sync(str(tmp_path / "secret3.txt"))

        assert r1.decode() == "value1"
        assert r2.decode() == "value2"
        assert r3.decode() == "value3"

    def test_secret_not_found_not_cached(self, tmp_path):
        """Test that SecretNotFoundError is raised and nothing is cached."""
        cache_dir = tmp_path / "cache"
        manager = SecretsManager(cache=CacheConfig(enabled=True, directory=str(cache_dir)))

        with pytest.raises(SecretNotFoundError):
            manager.get_sync(str(tmp_path / "nonexistent.txt"))

        # Nothing should be in cache
        assert len(list(cache_dir.glob("*.cache"))) == 0

    def test_file_provider_always_default(self, tmp_path):
        """Test that file provider is used by default for file paths."""
        secret_file = tmp_path / "secret.txt"
        secret_file.write_text("file-value")

        manager = SecretsManager()

        # No provider specified - should auto-detect file
        result = manager.get_sync(str(secret_file))
        assert result.source == "file"

    def test_second_manager_reads_the_shared_disk_cache(self, tmp_path):
        """A second manager on the same cache directory and key reads the first manager's disk entry.

        The memory cache is per instance, so the shared value can only come from the disk tier.
        """
        secret_file = tmp_path / "secret.txt"
        secret_file.write_text("shared-value")

        cache_config = CacheConfig(
            enabled=True,
            directory=str(tmp_path / "cache"),
            encryption_key=b"k" * 32,
        )

        # First instance
        manager1 = SecretsManager(cache=cache_config)
        manager1.get_sync(str(secret_file))

        # Modify file
        secret_file.write_text("new-value")

        # A fresh instance has an empty memory cache, so this read is served from disk
        manager2 = SecretsManager(cache=cache_config)
        result = manager2.get_sync(str(secret_file))

        assert result.decode() == "shared-value"

    def test_explicit_file_provider(self, tmp_path):
        """Test explicitly requesting file provider."""
        secret_file = tmp_path / "secret.txt"
        secret_file.write_text("explicit-file")

        manager = SecretsManager()
        result = manager.get_sync(str(secret_file), provider="file")

        assert result.decode() == "explicit-file"
        assert result.source == "file"


# =============================================================================
# List, create, update, delete, batch and versions
# =============================================================================


class TestSecretsManagerList:
    """Tests for SecretsManager.list / list_sync."""

    def test_list_sync_delegates_to_file_provider(self, tmp_path):
        (tmp_path / "a").write_text("1")
        (tmp_path / "b").write_text("2")

        manager = SecretsManager()
        result = manager.list_sync(SecretFilter(prefix=str(tmp_path)))

        assert sorted(Path(p).name for p in result) == ["a", "b"]

    @pytest.mark.asyncio
    async def test_list_async_delegates(self, tmp_path):
        (tmp_path / "a").write_text("1")
        manager = SecretsManager()
        result = await manager.list(SecretFilter(prefix=str(tmp_path)))
        assert len(result) == 1

    def test_list_unknown_provider_raises(self):
        manager = SecretsManager()
        with pytest.raises(ProviderNotConfiguredError):
            manager.list_sync(SecretFilter(prefix="/tmp"), provider="nonexistent")

    def test_list_defaults_to_file_provider(self, tmp_path):
        (tmp_path / "a").write_text("1")
        manager = SecretsManager()
        result = manager.list_sync(SecretFilter(prefix=str(tmp_path)))
        assert len(result) == 1


class TestSecretsManagerMetadata:
    """Tests for SecretsManager.get_metadata / get_metadata_sync."""

    def test_get_metadata_sync(self, tmp_path):
        path = tmp_path / "secret"
        path.write_text("value")

        manager = SecretsManager()
        md = manager.get_metadata_sync(str(path))

        assert md.name == str(path)
        assert md.source == "file"
        assert md.created_at is not None

    def test_get_metadata_missing_raises(self, tmp_path):
        manager = SecretsManager()
        with pytest.raises(SecretNotFoundError):
            manager.get_metadata_sync(str(tmp_path / "missing"))

    @pytest.mark.asyncio
    async def test_get_metadata_async(self, tmp_path):
        path = tmp_path / "secret"
        path.write_text("value")
        manager = SecretsManager()
        md = await manager.get_metadata(str(path))
        assert md.name == str(path)


class TestSecretsManagerCRUD:
    """Tests for SecretsManager create / update / delete."""

    def test_create_sync(self, tmp_path):
        path = tmp_path / "new_secret"
        manager = SecretsManager()

        md = manager.create_sync(str(path), b"value")

        assert path.read_bytes() == b"value"
        assert md.name == str(path)

    def test_create_sync_already_exists_raises(self, tmp_path):
        path = tmp_path / "existing"
        path.write_text("old")

        manager = SecretsManager()
        with pytest.raises(SecretAlreadyExistsError):
            manager.create_sync(str(path), b"new")

    def test_update_sync(self, tmp_path):
        path = tmp_path / "secret"
        path.write_text("old")

        manager = SecretsManager()
        md = manager.update_sync(str(path), b"new")

        assert path.read_bytes() == b"new"
        assert md.name == str(path)

    def test_update_sync_missing_raises(self, tmp_path):
        manager = SecretsManager()
        with pytest.raises(SecretNotFoundError):
            manager.update_sync(str(tmp_path / "missing"), b"v")

    def test_delete_sync(self, tmp_path):
        path = tmp_path / "secret"
        path.write_text("v")

        manager = SecretsManager()
        manager.delete_sync(str(path))

        assert not path.exists()

    def test_delete_sync_missing_raises(self, tmp_path):
        manager = SecretsManager()
        with pytest.raises(SecretNotFoundError):
            manager.delete_sync(str(tmp_path / "missing"))

    @pytest.mark.asyncio
    async def test_async_crud_roundtrip(self, tmp_path):
        path = str(tmp_path / "async_secret")
        manager = SecretsManager()

        await manager.create(path, b"v1")
        await manager.update(path, b"v2")
        assert Path(path).read_bytes() == b"v2"
        await manager.delete(path)
        assert not Path(path).exists()


class TestSecretsManagerBatchGet:
    """Tests for SecretsManager.batch_get / batch_get_sync."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("config", "most"),
        [({}, 20), ({"batch_concurrency": None}, 20), ({"batch_concurrency": 1}, 1), ({"batch_concurrency": "3"}, 3)],
    )
    async def test_batch_get_bounds_the_reads_in_flight(self, tmp_path, config, most):
        in_flight = peak = 0
        read = []

        class Slow(FileProvider):
            async def get_async(self, path: str, key: str | None = None) -> SecretValue:
                nonlocal in_flight, peak
                read.append(path)
                in_flight += 1
                peak = max(peak, in_flight)
                await asyncio.sleep(0.001)
                try:
                    return await super().get_async(path, key)
                finally:
                    in_flight -= 1

        paths = [str(tmp_path / f"s{n}") for n in range(60)]
        # The last is missing and the one before it can't be read.
        readable = paths[:-2]
        Path(paths[-2]).mkdir()
        for path in readable:
            Path(path).write_text(path, encoding="utf-8")
        manager = SecretsManager.from_config(config)
        manager._providers["file"] = Slow()

        result = await manager.batch_get([*paths, paths[0]])

        assert {path: value.decode() for path, value in result.items()} == {path: path for path in readable}
        assert peak == most
        assert sorted(read) == sorted(paths)

    @pytest.mark.asyncio
    async def test_batch_get_of_nothing_is_empty(self):
        assert await SecretsManager().batch_get([]) == {}

    @pytest.mark.asyncio
    async def test_batch_get_ends_its_other_reads_before_it_raises(self):
        read, ended = [], []

        class Broken(FileProvider):
            async def get_async(self, path: str, key: str | None = None) -> SecretValue:
                read.append(path)
                await asyncio.sleep(0)
                if path == "s0":
                    raise ValueError(path)
                try:
                    return await asyncio.Future()
                finally:
                    await asyncio.sleep(0)
                    ended.append(path)

        manager = SecretsManager(providers={"file": Broken()}, batch_concurrency=2)
        with pytest.raises(ValueError, match="s0"):
            async with asyncio.timeout(5):
                await manager.batch_get([f"s{n}" for n in range(60)])

        assert read == ["s0", "s1"]
        assert ended == ["s1"]

    @pytest.mark.asyncio
    async def test_batch_get_stops_once_the_provider_gives_no_answer(self, caplog):
        read = []

        class Silent(FileProvider):
            _config = SimpleNamespace(timeout_secs=0.01)

            @deadline
            async def get_async(self, path: str, key: str | None = None) -> SecretValue:
                read.append(path)
                return await asyncio.Future()

        paths = [f"s{n}" for n in range(60)]
        manager = SecretsManager(providers={"file": Silent()}, batch_concurrency=4)

        assert await manager.batch_get(paths) == {}
        assert 4 <= len(read) <= 8
        assert caplog.records[-1].paths == paths[len(read) :]

    @pytest.mark.asyncio
    async def test_an_answer_of_any_kind_ends_a_run_of_slow_secrets(self):
        class SomeSlow(FileProvider):
            _config = SimpleNamespace(timeout_secs=0.05)

            @deadline
            async def get_async(self, path: str, key: str | None = None) -> SecretValue:
                if "slow" in path:
                    return await asyncio.Future()
                if "missing" in path:
                    raise SecretNotFoundError(path, "file")
                return SecretValue(data=b"v", fetched_at=datetime.now(UTC))

        paths = ["slow0", "slow1", "missing", "slow2", "slow3", "s0", "slow4", "slow5", "s1"]
        manager = SecretsManager(providers={"file": SomeSlow()}, batch_concurrency=1)

        assert list(await manager.batch_get(paths)) == ["s0", "s1"]

    @pytest.mark.parametrize("unusable", [0, -1, "0", "lots", "", True, 2.9])
    def test_a_batch_concurrency_that_is_no_count_is_rejected(self, unusable):
        with pytest.raises(ValueError, match="batch_concurrency"):
            SecretsManager.from_config({"batch_concurrency": unusable})

    def test_batch_get_sync(self, tmp_path):
        p1 = tmp_path / "a"
        p1.write_text("v1")
        p2 = tmp_path / "b"
        p2.write_text("v2")

        manager = SecretsManager()
        result = manager.batch_get_sync([str(p1), str(p2)])

        assert len(result) == 2

    def test_batch_get_sync_omits_failures(self, tmp_path):
        p1 = tmp_path / "exists"
        p1.write_text("v")

        manager = SecretsManager()
        result = manager.batch_get_sync([str(p1), str(tmp_path / "missing")])

        assert len(result) == 1
        assert str(p1) in result


class TestSecretsManagerVersioning:
    """Tests for SecretsManager versioning capability checks."""

    def test_get_version_sync_on_non_versioned_raises(self, tmp_path):
        """File provider does not inherit from VersionedProvider."""
        manager = SecretsManager()
        with pytest.raises(VersioningNotSupportedError) as exc_info:
            manager.get_version_sync(str(tmp_path / "secret"), "v1")
        assert exc_info.value.provider == "file"

    def test_list_versions_sync_on_non_versioned_raises(self):
        manager = SecretsManager()
        with pytest.raises(VersioningNotSupportedError):
            manager.list_versions_sync("secret", provider="file")

    @pytest.mark.asyncio
    async def test_get_version_async_on_non_versioned_raises(self):
        manager = SecretsManager()
        with pytest.raises(VersioningNotSupportedError):
            await manager.get_version("secret", "v1")

    @pytest.mark.asyncio
    async def test_list_versions_async_on_non_versioned_raises(self):
        manager = SecretsManager()
        with pytest.raises(VersioningNotSupportedError):
            await manager.list_versions("secret")


_VAULT_VARS = (
    "VAULT_ADDR",
    "VAULT_TOKEN",
    "VAULT_TOKEN_FILE",
    "VAULT_ROLE_ID",
    "VAULT_SECRET_ID",
    "VAULT_K8S_ROLE",
    "VAULT_NAMESPACE",
    "VAULT_CACERT",
    "VAULT_SKIP_VERIFY",
    "VAULT_CLIENT_TIMEOUT",
)


@pytest.fixture
def vault_env(monkeypatch, tmp_path):
    """Clear every VAULT_* variable and point HOME at an empty directory, so ~/.vault-token is the test's own."""
    for name in _VAULT_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


# Each row: section, env, files under HOME, expected fields. Section values beat env, env beats the token file.
OPENBAO_CONFIG_CASES = [
    ("defaults", {}, {}, {}, {"address": "", "auth_method": "token", "token": None, "timeout_secs": 60}),
    (
        "section wins over env",
        {"address": "https://cfg:8200", "namespace": "cfg", "timeout_secs": 5, "auth": {"token": "cfg-token"}},
        {"VAULT_ADDR": "https://env:8200", "VAULT_TOKEN": "env-token", "VAULT_NAMESPACE": "env"},
        {".vault-token": "file-token"},
        {"address": "https://cfg:8200", "token": "cfg-token", "namespace": "cfg", "timeout_secs": 5},
    ),
    (
        "env fills the section",
        {},
        {
            "VAULT_ADDR": "https://env:8200",
            "VAULT_TOKEN": "env-token",
            "VAULT_NAMESPACE": "team",
            "VAULT_CACERT": "/etc/ca.pem",
            "VAULT_SKIP_VERIFY": "TRUE",
            "VAULT_CLIENT_TIMEOUT": "30s",
        },
        {},
        {
            "address": "https://env:8200",
            "token": "env-token",
            "namespace": "team",
            "ca_cert": "/etc/ca.pem",
            "skip_verify": True,
            "timeout_secs": 30,
        },
    ),
    ("home token file", {}, {}, {".vault-token": " file-token\n"}, {"auth_method": "token", "token": "file-token"}),
    (
        "tls exception",
        {"tls": {"exception": {"name": "bao", "reason": "a public CA chain", "signatures": "public_pki"}}},
        {},
        {},
        {"tls_exception": TlsException("bao", "a public CA chain", signatures="public_pki")},
    ),
    (
        "named token file beats home",
        {},
        {"VAULT_TOKEN_FILE": "{home}/named"},
        {".vault-token": "home-token", "named": "named-token"},
        {"token": "named-token"},
    ),
    (
        "env token beats the file",
        {},
        {"VAULT_TOKEN": "env-token"},
        {".vault-token": "file-token"},
        {"token": "env-token"},
    ),
    ("empty token file", {}, {}, {".vault-token": "\n"}, {"token": None}),
    (
        "approle from env",
        {},
        {"VAULT_ROLE_ID": "rid", "VAULT_SECRET_ID": "sid"},
        {},
        {"auth_method": "approle", "role_id": "rid", "secret_id": "sid"},
    ),
    ("kubernetes from env", {}, {"VAULT_K8S_ROLE": "app"}, {}, {"auth_method": "kubernetes", "role": "app"}),
    (
        "named kubernetes takes the env role",
        {"auth": {"method": "kubernetes"}},
        {"VAULT_K8S_ROLE": "app"},
        {},
        {"role": "app"},
    ),
    ("token auth ignores the env role", {}, {"VAULT_TOKEN": "t", "VAULT_K8S_ROLE": "app"}, {}, {"role": None}),
    (
        "token beats approle",
        {},
        {"VAULT_TOKEN": "t", "VAULT_ROLE_ID": "rid", "VAULT_SECRET_ID": "sid"},
        {},
        {"auth_method": "token"},
    ),
    (
        "named approle skips the token file",
        {"auth": {"method": "approle"}},
        {},
        {".vault-token": "file-token"},
        {"auth_method": "approle", "token": None},
    ),
    ("timeout zero", {}, {"VAULT_CLIENT_TIMEOUT": "0"}, {}, {"timeout_secs": 0}),
    ("timeout with a sign", {}, {"VAULT_CLIENT_TIMEOUT": " +5 "}, {}, {"timeout_secs": 5}),
    ("timeout in minutes is unread", {}, {"VAULT_CLIENT_TIMEOUT": "1m"}, {}, {"timeout_secs": 60}),
    ("timeout not a number", {}, {"VAULT_CLIENT_TIMEOUT": "abc"}, {}, {"timeout_secs": 60}),
    ("skip verify false", {}, {"VAULT_SKIP_VERIFY": "false"}, {}, {"skip_verify": False}),
    ("skip verify is not trimmed", {}, {"VAULT_SKIP_VERIFY": " true"}, {}, {"skip_verify": False}),
    ("section skip verify beats env", {"skip_verify": False}, {"VAULT_SKIP_VERIFY": "1"}, {}, {"skip_verify": False}),
]


class TestOpenBaoConfigFromVaultEnv:
    """The openbao section fills each key it leaves out from Vault's own env names."""

    @pytest.mark.parametrize(
        ("section", "env", "files", "expected"),
        [case[1:] for case in OPENBAO_CONFIG_CASES],
        ids=[case[0] for case in OPENBAO_CONFIG_CASES],
    )
    def test_section_and_env(self, vault_env, monkeypatch, section, env, files, expected):
        for name, text in files.items():
            (vault_env / name).write_text(text, encoding="utf-8")
        for name, value in env.items():
            monkeypatch.setenv(name, value.format(home=vault_env))
        config = SecretsManager._parse_openbao_config(section)
        assert {field: getattr(config, field) for field in expected} == expected

    @pytest.mark.parametrize(
        ("env", "expected"),
        [
            ({}, None),
            ({"VAULT_TOKEN": "t"}, None),
            ({"VAULT_ADDR": "https://v:8200"}, None),
            ({"VAULT_ADDR": "https://v:8200", "VAULT_ROLE_ID": "rid"}, None),
            ({"VAULT_ADDR": "https://v:8200", "VAULT_TOKEN": "t"}, "token"),
            ({"VAULT_ADDR": "https://v:8200", "VAULT_ROLE_ID": "r", "VAULT_SECRET_ID": "s"}, "approle"),
            ({"VAULT_ADDR": "https://v:8200", "VAULT_K8S_ROLE": "app"}, "kubernetes"),
        ],
        ids=["nothing", "no address", "no auth", "half an approle", "token", "approle", "kubernetes"],
    )
    def test_from_env_needs_an_address_and_a_method(self, vault_env, monkeypatch, env, expected):
        from scalo.secrets.manager import _openbao_config_from_env

        for name, value in env.items():
            monkeypatch.setenv(name, value)
        config = _openbao_config_from_env()
        assert (config.auth_method if config else None) == expected

    @pytest.mark.parametrize(("timeout_secs", "read"), [(60, 60), (0, None)])
    def test_provider_timeout_zero_sets_no_limit(self, timeout_secs, read):
        from scalo.secrets.providers.openbao import OpenBaoProvider
        from scalo.secrets.types import OpenBaoConfig

        provider = OpenBaoProvider(OpenBaoConfig(address="https://v:8200", token="t", timeout_secs=timeout_secs))
        assert provider._get_sync_client().timeout.read == read


class TestOldOpenBaoSpellings:
    """The vault section, source provider and call name still work, each logging one deprecation."""

    @pytest.fixture(autouse=True)
    def fresh_deprecations(self, monkeypatch, vault_env):
        monkeypatch.setattr("scalo.secrets.manager._deprecations_logged", set())

    def test_vault_section_builds_openbao_and_warns_once(self, caplog):
        config = {
            "vault": {"address": "https://v:8200", "auth": {"token": "t"}},
            "sources": {
                "a": {"provider": "vault", "path": "secret/a", "key": "k"},
                "b": {"provider": "vault", "path": "secret/b", "key": "k"},
            },
        }
        with caplog.at_level("WARNING", logger="scalo.secrets.manager"):
            manager = SecretsManager.from_config(config)
            manager._get_provider("vault")
            manager._get_provider("vault")
            manager._get_provider("openbao")
        assert manager._providers["openbao"] is manager._providers["vault"]
        assert {source.provider for source in manager._sources.values()} == {"openbao"}
        warnings = [r.getMessage() for r in caplog.records if "deprecated" in r.getMessage()]
        assert warnings == [
            "secrets.vault is deprecated and goes in the next release: use secrets.openbao",
            "secrets source provider vault is deprecated and goes in the next release: use provider openbao",
            'provider="vault" is deprecated and goes in the next release: use provider="openbao"',
        ]

    def test_openbao_section_wins_and_is_quiet(self, caplog):
        config = {"openbao": {"address": "https://new:8200"}, "vault": {"address": "https://old:8200"}}
        with caplog.at_level("WARNING", logger="scalo.secrets.manager"):
            manager = SecretsManager.from_config(config)
        from scalo.secrets.providers.openbao import OpenBaoProvider

        provider = manager._providers["openbao"]
        assert isinstance(provider, OpenBaoProvider)
        assert provider._config.address == "https://new:8200"
        assert "deprecated" not in caplog.text

    @pytest.mark.parametrize("empty", [{}, None])
    def test_an_empty_vault_section_is_no_server_and_quiet(self, caplog, empty):
        with caplog.at_level("WARNING", logger="scalo.secrets.manager"):
            assert set(SecretsManager.from_config({"vault": empty})._providers) == {"file"}
        assert "deprecated" not in caplog.text


def _counter(metrics, name: str) -> float:
    for line in metrics.get_metrics().decode().splitlines():
        if line.startswith(f"{name} ") or line.startswith(f"{name}{{"):
            return float(line.rsplit(" ", 1)[1])
    return 0.0


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_secrets_counters_move_with_reads(tmp_path, mode):
    """A first read misses and fetches, a second read hits the memory tier."""
    import time

    from scalo.metrics import create_metrics

    metrics = create_metrics(f"secrets_{time.monotonic_ns()}", backend="prometheus", enable_auto_update=False)
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("v")
    manager = SecretsManager(cache=CacheConfig(directory=str(tmp_path / "cache")), metrics=metrics)
    for _ in range(2):
        if mode == "sync":
            manager.get_sync(str(secret_file))
        else:
            asyncio.run(manager.get(str(secret_file)))
    assert _counter(metrics, "secrets_cache_misses_total") == 1
    assert _counter(metrics, "secrets_fetch_total") == 1
    assert _counter(metrics, "secrets_cache_hits_total") == 1


def test_without_metrics_nothing_is_registered(tmp_path):
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("v")
    manager = SecretsManager()
    assert manager.get_sync(str(secret_file)).decode() == "v"
    assert manager._metrics is None


_BOOL_KEYS = [
    ("cache", "allow_plaintext_disk_cache"),
    ("kubernetes", "allow_insecure_http"),
]


def _config_with(section: str, key: str, value: object, tmp_path: Path) -> dict:
    sections = {
        "cache": {"directory": str(tmp_path / "cache")},
        "kubernetes": {"secret_name": "made-up", "api_server": "https://127.0.0.1:1"},
    }
    return {section: {**sections[section], key: value}}


@pytest.mark.parametrize(("section", "key"), _BOOL_KEYS)
@pytest.mark.parametrize("word", ["False", "off", "0", "no"])
def test_from_config_reads_an_off_word_as_off(tmp_path, section, key, word):
    """An env var's ``False`` reaches the config as text, which is truthy."""
    manager = SecretsManager.from_config(_config_with(section, key, word, tmp_path))
    if section == "cache":
        assert manager._cache.config.allow_plaintext_disk_cache is False
    else:
        provider = manager._providers["kubernetes"]
        assert isinstance(provider, KubernetesProvider)
        assert provider._config.allow_insecure_http is False


@pytest.mark.parametrize(("section", "key"), _BOOL_KEYS)
def test_from_config_refuses_a_value_that_is_no_boolean_and_names_the_key(tmp_path, section, key):
    with pytest.raises(ValueError, match=f"secrets.{section}.{key}"):
        SecretsManager.from_config(_config_with(section, key, "maybe", tmp_path))


_CACHE_NUMBERS = {
    "ttl_secs": 3600,
    "stale_grace_secs": 86400,
    "refresh_interval_secs": 1800,
    "refresh_jitter_secs": 300,
}
_PROVIDER_TIMEOUTS = {
    "openbao": (SecretsManager._parse_openbao_config, 60),
    "aws": (SecretsManager._parse_aws_config, 30),
    "gcp": (SecretsManager._parse_gcp_config, 30),
    "azure": (SecretsManager._parse_azure_config, 30),
    "kubernetes": (SecretsManager._parse_kubernetes_config, 30),
}


@pytest.fixture
def no_number_env(monkeypatch, vault_env):
    for name in ("SECRETS_CACHE_TTL", "SECRETS_CACHE_DIR", "SECRETS_CACHE_KEY"):
        for prefix in ("", "APP_"):
            monkeypatch.delenv(prefix + name, raising=False)
    forget_ignored()


@pytest.mark.usefixtures("no_number_env")
@pytest.mark.parametrize("name", [*(f"cache.{key}" for key in _CACHE_NUMBERS), *_PROVIDER_TIMEOUTS])
@pytest.mark.parametrize(
    ("given", "read"),
    [
        *(("45", 45), (45, 45), ("0.5", 0.5), (0.5, 0.5), ("0", 0), (None, "default"), (7776000, 7776000)),
        *((Decimal("0.5"), 0.5), ("1" + "0" * 400, "endless"), (float("inf"), "endless"), ("1e300", "endless")),
        *((value, "warned") for value in ("soon-hunter2", "-1", -1, "nan", "-inf", "", True, ["5"])),
    ],
)
def test_from_config_reads_a_number_quoted_or_not(caplog, name, given, read):
    caplog.set_level("WARNING", logger="scalo.secrets.manager")
    section, _, key = name.partition(".")
    if read == "endless":
        read = float("inf") if key else "warned"
    if key:
        built = SecretsManager.from_config({"cache": {key: given}})._cache.config
        default = _CACHE_NUMBERS[key]
        # No other key may take this one's value.
        assert all(getattr(built, other) == value for other, value in _CACHE_NUMBERS.items() if other != key)
    else:
        key = "timeout_secs"
        parse, default = _PROVIDER_TIMEOUTS[section]
        built = parse({"secret_name": "made-up", key: given})

    assert getattr(built, key) == (default if read in ("default", "warned") else read)
    assert ignored_settings() == ([f"secrets.{section}.{key}"] if read == "warned" else [])
    assert (f"secrets.{section}.{key}" in caplog.text) is (read == "warned")
    assert "hunter2" not in caplog.text


@pytest.mark.usefixtures("no_number_env")
@pytest.mark.parametrize(
    ("given", "read"),
    [("2", 2), ("0", 0), (2.0, 2), (None, 5), ("-1", 5), ("2.5", 5), ("2.0000000000000001", 5), (2.5, 5), (True, 5)],
)
def test_from_config_reads_the_kubernetes_retries_quoted_or_not(given, read):
    section = {"secret_name": "made-up", "api_server": "https://127.0.0.1:1", "conflict_retries": given}
    retries = SecretsManager._parse_kubernetes_config(section).conflict_retries
    assert (retries, type(retries)) == (read, int)


@pytest.mark.usefixtures("no_number_env")
@pytest.mark.parametrize(
    ("config", "env", "read", "ignored"),
    [
        pytest.param(None, "120", 120, [], id="env"),
        pytest.param(None, "", 3600, [], id="env-blank"),
        pytest.param("60", "120", 60, [], id="config-over-env"),
        pytest.param("60", "soon", 60, [], id="env-unread-under-config"),
        pytest.param(None, "soon", 3600, ["APP_SECRETS_CACHE_TTL"], id="env-not-a-number"),
        pytest.param("soon", "120", 120, ["secrets.cache.ttl_secs"], id="config-not-a-number"),
    ],
)
def test_the_cache_ttl_comes_from_config_then_the_environment(monkeypatch, config, env, read, ignored):
    set_env_prefix("APP")
    monkeypatch.setenv("APP_SECRETS_CACHE_TTL", env)
    assert SecretsManager.from_config({"cache": {"ttl_secs": config}})._cache.config.ttl_secs == read
    assert ignored_settings() == ignored


@pytest.mark.usefixtures("no_number_env")
@pytest.mark.parametrize(
    ("config", "env", "read", "ignored"),
    [
        pytest.param("5", "soon", 5, [], id="env-unread-under-config"),
        pytest.param("later", "90s", 90, ["secrets.openbao.timeout_secs"], id="config-not-a-number"),
        pytest.param(None, "hunter2", 60, ["VAULT_CLIENT_TIMEOUT"], id="env-not-a-number"),
        pytest.param(None, "9" * 5000, 60, ["VAULT_CLIENT_TIMEOUT"], id="env-too-long-for-int"),
    ],
)
def test_the_openbao_timeout_comes_from_config_then_vaults_own(monkeypatch, caplog, config, env, read, ignored):
    monkeypatch.setenv("VAULT_CLIENT_TIMEOUT", env)
    assert SecretsManager._parse_openbao_config({"timeout_secs": config}).timeout_secs == read
    assert ignored_settings() == ignored
    assert all(name in caplog.text for name in ignored)
    assert "hunter2" not in caplog.text


@pytest.mark.usefixtures("no_number_env")
def test_a_secret_is_read_twice_under_a_quoted_cache_age(tmp_path):
    secret = tmp_path / "db"
    secret.write_text("v1", encoding="utf-8")
    manager = SecretsManager.from_config({"cache": {"directory": str(tmp_path / "cache"), "ttl_secs": "60"}})
    assert manager.get_sync(str(secret)).data == b"v1"
    secret.write_text("v2", encoding="utf-8")
    assert manager.get_sync(str(secret)).data == b"v1"


def test_from_config_reads_the_aws_recovery_window_quoted_or_not():
    for given, read in (("7", 7), ("0", 0), (30, 30), (None, None)):
        assert SecretsManager._parse_aws_config({"recovery_window_days": given}).recovery_window_days == read
    for refused in ("3", "soon", True):
        with pytest.raises(ValueError, match="recovery_window_days"):
            SecretsManager._parse_aws_config({"recovery_window_days": refused})


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_a_key_given_for_a_named_source_replaces_the_sources_own(tmp_path, monkeypatch, mode):
    secret = tmp_path / "db.json"
    secret.write_text('{"user": "made-up-user", "password": "made-up-pw"}', encoding="utf-8")
    manager = SecretsManager.from_config(
        {
            "cache": {"enabled": False},
            "sources": {"db": {"path": str(secret), "key": "password", "env_fallback": "DB_PASSWORD_FALLBACK"}},
        }
    )

    async def read(key=None):
        return manager.get_sync("db", key=key) if mode == "sync" else await manager.get("db", key=key)

    assert (await read()).data == b"made-up-pw"
    assert (await read("user")).data == b"made-up-user"

    monkeypatch.setenv("DB_PASSWORD_FALLBACK", "from-env")
    secret.unlink()
    assert (await read()).data == b"from-env"
    assert (await read("password")).data == b"from-env"
    with pytest.raises(SecretNotFoundError):
        await read("user")


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_an_empty_key_reads_the_whole_secret_either_way(tmp_path, mode):
    secret = tmp_path / "db.json"
    secret.write_text('{"a": 1}', encoding="utf-8")
    manager = SecretsManager()

    value = manager.get_sync(str(secret), key="") if mode == "sync" else await manager.get(str(secret), key="")

    assert value.data == b'{"a": 1}'


@pytest.mark.parametrize("section", ["file", "openbao", "aws", "cache", "sources"])
def test_a_section_left_empty_reads_as_absent(section):
    assert "file" in SecretsManager.from_config({section: None})._providers


def test_a_config_in_upper_case_reads_as_one_in_lower(vault_env, monkeypatch):
    """An env var's name reaches a section in upper case, and the login it sets beats the one in the environment."""
    monkeypatch.setenv("VAULT_TOKEN", "from-env")
    given = {
        "OPENBAO": {"ADDRESS": "https://bao.invalid", "AUTH": {"TOKEN": "from-config"}},
        "CACHE": {"ENABLED": False},
    }
    manager = SecretsManager.from_config(given)
    provider: Any = manager._get_provider("openbao")
    assert provider._config.token == "from-config"
    assert manager._cache.config.enabled is False
    tls = {"EXCEPTION": {"no_such_key": True}}
    with pytest.raises(ValueError, match="no_such_key"):
        SecretsManager.from_config({"OPENBAO": {"ADDRESS": "https://bao.invalid", "TLS": tls}})


def test_a_built_in_source_ignores_a_key_that_is_not_its_own(tmp_path):
    (tmp_path / "pw").write_text("made-up-pw", encoding="utf-8")
    source = {"path": str(tmp_path / "pw"), "description": "the database login"}
    assert SecretsManager.from_config({"sources": {"db": source}}).get_sync("db").data == b"made-up-pw"


def test_a_source_added_or_changed_later_is_read_as_it_stands(tmp_path, monkeypatch):
    for name in ("a", "b"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    sources = {"first": SourceConfig("file", path=str(tmp_path / "a"))}
    manager = SecretsManager(sources=sources, cache=CacheConfig(enabled=False))
    sources["second"] = SourceConfig("file", path=str(tmp_path / "a"))
    sources["first"] = SourceConfig("file", path=str(tmp_path / "b"))
    assert [manager.get_sync(name).data for name in sources] == [b"b", b"a"]
    monkeypatch.delenv("THIRD", raising=False)
    sources["third"] = SourceConfig("file", path=str(tmp_path / "gone"))
    with pytest.raises(SecretNotFoundError):
        manager.get_sync("third")
    monkeypatch.setenv("THIRD", "from-env")
    assert manager.get_sync("third").data == b"from-env"

    class RemovedMeanwhile(FileProvider):
        def get_sync(self, path, key=None):
            sources.pop("third")
            raise SecretNotFoundError(path, self.name)

    manager._providers["file"] = RemovedMeanwhile()
    with pytest.raises(SecretNotFoundError):
        manager.get_sync("third")


def test_a_sources_own_keys_stay_out_of_its_repr():
    assert "made-up" not in repr(SourceConfig("acme", path="x", options={"token": "made-up-token"}))


def test_a_source_left_empty_says_it_has_no_path():
    with pytest.raises(SecretsError, match="has no path"):
        SecretsManager.from_config({"sources": {"db": None}}).get_sync("db")


def test_an_empty_kubernetes_section_says_what_it_needs():
    with pytest.raises(ValueError, match="secret_name"):
        SecretsManager.from_config({"kubernetes": None})
