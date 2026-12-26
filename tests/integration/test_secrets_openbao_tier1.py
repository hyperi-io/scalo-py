# Project:   scalo
# File:      tests/integration/test_secrets_openbao_tier1.py
# Purpose:   Integration tests for OpenBao Tier 1 + Tier 2 against real KV v2 wire protocol
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Integration tests for OpenBao Tier 1 + Tier 2 methods.

Runs against the run's shared dev-mode OpenBao (``openbao_endpoint``, tests/TESTING.md),
and validates the KV v2 wire protocol against the real server, which unit tests
(httpx2-stubbed) cannot. The round trip and the ``vault:`` specs run in core, and the rest run in full.
"""

import json
import os
import uuid
from collections.abc import AsyncIterator

import pytest

from scalo.secrets.exceptions import (
    SecretAlreadyExistsError,
    SecretNotFoundError,
    SecretVersionNotFoundError,
)
from scalo.secrets.manager import SecretsManager
from scalo.secrets.providers.openbao import HTTPX_AVAILABLE, OpenBaoProvider
from scalo.secrets.types import OpenBaoConfig, SecretFilter

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not HTTPX_AVAILABLE, reason="httpx2 not installed"),
]


@pytest.fixture
async def provider(openbao_endpoint) -> AsyncIterator[OpenBaoProvider]:
    addr, token = openbao_endpoint
    provider = OpenBaoProvider(OpenBaoConfig(address=addr, auth_method="token", token=token))
    yield provider
    await provider.close()


def _unique_path(suffix: str) -> str:
    """Per-test unique path so tests can run in parallel without collision."""
    return f"secret/scalo-test/{uuid.uuid4().hex[:8]}/{suffix}"


class TestOpenBaoTier1Roundtrip:
    """Single round-trip per Tier 1 method against a real Vault binary."""

    def test_create_get_metadata_update_delete_roundtrip(self, provider):
        path = _unique_path("roundtrip")

        # create
        meta = provider.create_sync(path, b"value-v1", tags={"env": "test"})
        assert meta.name == path
        assert meta.version == "1"
        assert meta.tags == {"env": "test"}

        # get_metadata reflects custom_metadata + version
        md = provider.get_metadata_sync(path)
        assert md.version == "1"
        assert md.tags == {"env": "test"}
        assert md.created_at is not None

        # update creates a new version
        meta2 = provider.update_sync(path, b"value-v2")
        assert meta2.version == "2"

        # get returns latest
        value = provider.get_sync(path, key="value")
        assert value.decode() == "value-v2"

        # delete (full destroy)
        provider.delete_sync(path)
        with pytest.raises(SecretNotFoundError):
            provider.get_metadata_sync(path)

    @pytest.mark.full
    def test_create_already_exists(self, provider):
        path = _unique_path("dup")
        provider.create_sync(path, b"x")
        try:
            with pytest.raises(SecretAlreadyExistsError):
                provider.create_sync(path, b"y")
        finally:
            provider.delete_sync(path)

    @pytest.mark.full
    def test_update_not_found(self, provider):
        path = _unique_path("missing-update")
        with pytest.raises(SecretNotFoundError):
            provider.update_sync(path, b"x")

    @pytest.mark.full
    def test_delete_not_found(self, provider):
        path = _unique_path("missing-delete")
        with pytest.raises(SecretNotFoundError):
            provider.delete_sync(path)


@pytest.mark.full
class TestOpenBaoTier2Versioning:
    """Tier 2 (versioned) methods against real Vault."""

    def test_get_version_and_list_versions(self, provider):
        path = _unique_path("versions")
        try:
            provider.create_sync(path, b"v1")
            provider.update_sync(path, b"v2")
            provider.update_sync(path, b"v3")

            versions = provider.list_versions_sync(path)
            assert [v.version for v in versions] == ["3", "2", "1"]

            # Specific version round-trip
            v1 = provider.get_version_sync(path, "1", key="value")
            assert v1.decode() == "v1"

            v2 = provider.get_version_sync(path, "2", key="value")
            assert v2.decode() == "v2"
        finally:
            provider.delete_sync(path)

    def test_get_version_not_found(self, provider):
        path = _unique_path("v-404")
        try:
            provider.create_sync(path, b"v1")
            with pytest.raises(SecretVersionNotFoundError):
                provider.get_version_sync(path, "99")
        finally:
            provider.delete_sync(path)

    async def test_the_manager_reads_values_and_versions(self, provider):
        path, missing = _unique_path("managed"), _unique_path("managed-404")
        manager = SecretsManager(providers={"openbao": provider})
        try:
            provider.create_sync(path, b"v1")
            provider.update_sync(path, b"v2")

            assert (await manager.get(path, provider="openbao", key="value")).decode() == "v2"
            assert (await manager.get_version(path, "1", provider="openbao", key="value")).decode() == "v1"
            assert [v.version for v in await manager.list_versions(path, provider="openbao")] == ["2", "1"]
            batch = await manager.batch_get([path, missing], provider="openbao")
            assert {name: json.loads(value.data) for name, value in batch.items()} == {path: {"value": "v2"}}
            with pytest.raises(SecretVersionNotFoundError):
                await manager.get_version(path, "99", provider="openbao")
        finally:
            try:
                provider.delete_sync(path)
            finally:
                await manager.close()

    def test_list_versions_secret_not_found(self, provider):
        path = _unique_path("missing-versions")
        with pytest.raises(SecretNotFoundError):
            provider.list_versions_sync(path)


@pytest.mark.full
class TestOpenBaoListing:
    """Listing under a prefix works against real Vault LIST verb."""

    def test_list_under_prefix(self, provider):
        prefix_path = f"secret/scalo-test/list-{uuid.uuid4().hex[:8]}"
        names = ["alpha", "beta", "gamma"]
        try:
            for n in names:
                provider.create_sync(f"{prefix_path}/{n}", b"x")

            result = provider.list_sync(SecretFilter(prefix=prefix_path))
            assert sorted(result) == sorted(names)
        finally:
            for n in names:
                try:
                    provider.delete_sync(f"{prefix_path}/{n}")
                except SecretNotFoundError:
                    pass

    def test_list_pattern_post_filter(self, provider):
        prefix_path = f"secret/scalo-test/pattern-{uuid.uuid4().hex[:8]}"
        names = ["api_key", "api_secret", "password"]
        try:
            for n in names:
                provider.create_sync(f"{prefix_path}/{n}", b"x")

            result = provider.list_sync(SecretFilter(prefix=prefix_path, pattern="api*"))
            assert sorted(result) == ["api_key", "api_secret"]
        finally:
            for n in names:
                try:
                    provider.delete_sync(f"{prefix_path}/{n}")
                except SecretNotFoundError:
                    pass


@pytest.mark.full
class TestOpenBaoAsyncRoundtrip:
    """Async path against real Vault -- proves the httpx2 async client wiring."""

    async def test_async_create_get_delete(self, provider):
        path = _unique_path("async-rt")
        meta = await provider.create_async(path, b"async-value", tags={"async": "true"})
        assert meta.version == "1"

        value = await provider.get_async(path, key="value")
        assert value.decode() == "async-value"

        await provider.delete_async(path)
        with pytest.raises(SecretNotFoundError):
            await provider.get_metadata_async(path)


class TestVaultCredentialSpec:
    """A ``vault:`` spec returns the stored value, and its failures are told apart from an unconfigured connection."""

    @pytest.fixture
    async def vault_env(self, openbao_endpoint, monkeypatch, tmp_path):
        from scalo.secrets import resolver

        addr, token = openbao_endpoint
        for name in [name for name in os.environ if name.startswith("VAULT_")]:
            monkeypatch.delenv(name)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("VAULT_ADDR", addr)
        monkeypatch.setenv("VAULT_TOKEN", token)
        providers = {}
        monkeypatch.setattr(resolver, "_vault_providers", providers)
        yield monkeypatch
        for provider in providers.values():
            await provider.close()

    def test_specs_resolve_and_fail_by_cause(self, provider, vault_env, openbao_endpoint):
        import httpx2

        from scalo.secrets import (
            AuthenticationError,
            SecretPermissionError,
            VaultCredentialError,
            resolve_sync,
        )

        addr, root_token = openbao_endpoint
        path = _unique_path("spec")
        provider.create_sync(path, b"spec-value")
        try:
            for scheme in ("vault", "bao", "openbao"):
                assert resolve_sync(f"{scheme}:{path}:value") == "spec-value"

            with pytest.raises(VaultCredentialError) as missing:
                resolve_sync(f"vault:{path}-absent:value")
            assert isinstance(missing.value.__cause__, SecretNotFoundError)

            # A token with only the default policy reads its own lookup but not the path: a policy denial.
            created = httpx2.post(
                f"{addr}/v1/auth/token/create",
                headers={"X-Vault-Token": root_token},
                json={"policies": ["default"], "ttl": "5m"},
                timeout=30,
            )
            created.raise_for_status()
            vault_env.setenv("VAULT_TOKEN", created.json()["auth"]["client_token"])
            with pytest.raises(VaultCredentialError) as denied:
                resolve_sync(f"vault:{path}:value")
            assert isinstance(denied.value.__cause__, SecretPermissionError)
            http_error = denied.value.__cause__.__cause__
            assert isinstance(http_error, httpx2.HTTPStatusError)
            assert http_error.response.status_code == 403

            # A token OpenBao doesn't know fails its own lookup too: expired or revoked, not a policy denial.
            vault_env.setenv("VAULT_TOKEN", "not-a-real-token")
            with pytest.raises(VaultCredentialError) as refused:
                resolve_sync(f"vault:{path}:value")
            assert isinstance(refused.value.__cause__, AuthenticationError)
            http_error = refused.value.__cause__.__cause__
            assert isinstance(http_error, httpx2.HTTPStatusError)
            assert http_error.response.status_code == 403

            vault_env.delenv("VAULT_ADDR")
            with pytest.raises(VaultCredentialError, match="VAULT_ADDR") as unconfigured:
                resolve_sync(f"vault:{path}:value")
            assert unconfigured.value.__cause__ is None
        finally:
            provider.delete_sync(path)
