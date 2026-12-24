"""Unit tests for secrets manager."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scalo.crypto import TlsException
from scalo.secrets.exceptions import (
    ProviderError,
    ProviderNotConfiguredError,
    SecretAlreadyExistsError,
    SecretNotFoundError,
    SecretsError,
    SecretVersionNotFoundError,
    VersioningNotSupportedError,
)
from scalo.secrets.manager import SecretsManager
from scalo.secrets.providers.base import VersionedProvider, deadline
from scalo.secrets.providers.file import FileProvider
from scalo.secrets.providers.kubernetes import KubernetesProvider
from scalo.secrets.types import (
    CacheConfig,
    RotationEvent,
    SecretFilter,
    SecretMetadata,
    SecretValue,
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


class TestSecretsManagerWithMockedProviders:
    """Tests with mocked optional providers."""

    @pytest.mark.asyncio
    async def test_openbao_provider_mocked(self, tmp_path):
        """Test OpenBao provider with mocked httpx."""
        # Skip if httpx not available
        pytest.importorskip("httpx")

        from scalo.secrets.types import OpenBaoConfig

        mock_value = SecretValue(
            data=b"vault-secret",
            fetched_at=datetime.now(UTC),
            version="1",
            source="openbao",
        )

        with patch("scalo.secrets.providers.openbao.OpenBaoProvider") as MockProvider:
            mock_instance = MagicMock()
            mock_instance.name = "openbao"
            mock_instance.get_async = AsyncMock(return_value=mock_value)
            mock_instance.health_check_async = AsyncMock(return_value=True)
            MockProvider.return_value = mock_instance

            # Config would be used to construct the provider normally
            _ = OpenBaoConfig(
                address="https://vault:8200",
                token="test-token",
            )

            # Manually set the mocked provider
            manager = SecretsManager()
            manager._providers["openbao"] = mock_instance

            result = await manager.get("secret/data/myapp", provider="openbao")
            assert result.decode() == "vault-secret"

    @pytest.mark.asyncio
    async def test_aws_provider_mocked(self, tmp_path):
        """Test AWS provider with mocked boto3."""
        # Skip if boto3 not available
        pytest.importorskip("boto3")

        from scalo.secrets.types import AWSConfig

        mock_value = SecretValue(
            data=b"aws-secret",
            fetched_at=datetime.now(UTC),
            version="arn:aws:secretsmanager:...",
            source="aws",
        )

        with patch("scalo.secrets.providers.aws.AWSProvider") as MockProvider:
            mock_instance = MagicMock()
            mock_instance.name = "aws"
            mock_instance.get_async = AsyncMock(return_value=mock_value)
            mock_instance.health_check_async = AsyncMock(return_value=True)
            MockProvider.return_value = mock_instance

            # Config would be used to construct the provider normally
            _ = AWSConfig(region="us-west-2")

            # Manually set the mocked provider
            manager = SecretsManager()
            manager._providers["aws"] = mock_instance

            result = await manager.get("my-secret", provider="aws")
            assert result.decode() == "aws-secret"


# =============================================================================
# Plan 3: SecretsManager extensions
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
        ("config", "most"), [({}, 20), ({"batch_concurrency": 1}, 1), ({"batch_concurrency": "3"}, 3)]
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
        for path in paths[:-1]:
            Path(path).write_text(path, encoding="utf-8")
        manager = SecretsManager.from_config(config)
        manager._providers["file"] = Slow()

        result = await manager.batch_get([*paths, paths[0]])

        assert {path: value.decode() for path, value in result.items()} == {path: path for path in paths[:-1]}
        assert list(result) == paths[:-1]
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
    async def test_batch_get_reads_on_past_two_slow_secrets(self, tmp_path):
        class TwoSlow(FileProvider):
            _config = SimpleNamespace(timeout_secs=0.05)

            @deadline
            async def get_async(self, path: str, key: str | None = None) -> SecretValue:
                if "slow" in path:
                    return await asyncio.Future()
                return await super().get_async(path, key)

        paths = [str(tmp_path / name) for name in ("slow0", "slow1", *(f"s{n}" for n in range(10)))]
        for path in paths[2:]:
            Path(path).write_text("v", encoding="utf-8")
        manager = SecretsManager(providers={"file": TwoSlow()}, batch_concurrency=1)

        assert list(await manager.batch_get(paths)) == paths[2:]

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

    @pytest.mark.asyncio
    async def test_batch_get_uses_native_aws_batch(self):
        """AWS provider's native batch_get_async is preferred when present."""
        mock_provider = MagicMock()
        mock_provider.name = "aws"
        mock_provider.batch_get_async = AsyncMock(
            return_value={
                "secret1": SecretValue(data=b"v1", fetched_at=datetime.now(UTC), source="aws"),
                "secret2": SecretValue(data=b"v2", fetched_at=datetime.now(UTC), source="aws"),
            }
        )

        manager = SecretsManager()
        manager._providers["aws"] = mock_provider

        result = await manager.batch_get(["secret1", "secret2"], provider="aws")

        mock_provider.batch_get_async.assert_awaited_once_with(["secret1", "secret2"])
        assert len(result) == 2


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

    @pytest.mark.asyncio
    async def test_get_version_on_versioned_delegates(self):
        """When provider IS a VersionedProvider, call is delegated."""
        # Build a minimal fake versioned provider.
        mock_provider = MagicMock(spec=VersionedProvider)
        mock_provider.name = "vault"
        expected = SecretValue(data=b"v2-value", fetched_at=datetime.now(UTC), source="vault", version="v2")
        mock_provider.get_version_async = AsyncMock(return_value=expected)

        manager = SecretsManager()
        manager._providers["vault"] = mock_provider

        result = await manager.get_version("secret/foo", "v2", provider="vault")
        assert result.decode() == "v2-value"
        mock_provider.get_version_async.assert_awaited_once_with("secret/foo", "v2", None)

    @pytest.mark.asyncio
    async def test_list_versions_on_versioned_delegates(self):
        mock_provider = MagicMock(spec=VersionedProvider)
        mock_provider.name = "vault"
        expected = [
            SecretMetadata(name="secret/foo", version="v2", source="vault"),
            SecretMetadata(name="secret/foo", version="v1", source="vault"),
        ]
        mock_provider.list_versions_async = AsyncMock(return_value=expected)

        manager = SecretsManager()
        manager._providers["vault"] = mock_provider

        result = await manager.list_versions("secret/foo", provider="vault")
        assert len(result) == 2
        assert result[0].version == "v2"

    @pytest.mark.asyncio
    async def test_get_version_propagates_version_not_found(self):
        """SecretVersionNotFoundError from the provider bubbles up unchanged."""
        mock_provider = MagicMock(spec=VersionedProvider)
        mock_provider.name = "vault"
        mock_provider.get_version_async = AsyncMock(
            side_effect=SecretVersionNotFoundError("secret/foo", "v99", "vault")
        )

        manager = SecretsManager()
        manager._providers["vault"] = mock_provider

        with pytest.raises(SecretVersionNotFoundError):
            await manager.get_version("secret/foo", "v99", provider="vault")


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
        assert {source.provider.value for source in manager._sources.values()} == {"openbao"}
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


def test_a_source_left_empty_says_it_has_no_path():
    with pytest.raises(SecretsError, match="has no path"):
        SecretsManager.from_config({"sources": {"db": None}}).get_sync("db")


def test_an_empty_kubernetes_section_says_what_it_needs():
    with pytest.raises(ValueError, match="secret_name"):
        SecretsManager.from_config({"kubernetes": None})
