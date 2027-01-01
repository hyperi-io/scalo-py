# Project:   scalo
# File:      secrets/providers/azure.py
# Purpose:   Azure Key Vault secrets provider
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Azure Key Vault secrets provider."""

import logging
from datetime import UTC, datetime
from typing import override

from scalo.secrets.providers.base import (
    HealthLog,
    SharedClient,
    VersionedProvider,
    credential_digest,
    deadline,
    json_key,
)

from ...concurrency import run_blocking
from ..exceptions import (
    ProviderError,
    SecretAlreadyExistsError,
    SecretNotFoundError,
    SecretPermissionError,
    SecretVersionNotFoundError,
)
from ..types import AzureConfig, SecretFilter, SecretMetadata, SecretValue

logger = logging.getLogger(__name__)

try:
    from azure.core.exceptions import (
        ClientAuthenticationError,
        HttpResponseError,
        ResourceNotFoundError,
    )
    from azure.identity import ClientSecretCredential, DefaultAzureCredential
    from azure.keyvault.secrets import SecretClient

    AZURE_AVAILABLE = True
except ImportError:
    # The constructor raises before any use of the Azure SDK names.
    AZURE_AVAILABLE = False

try:
    from azure.identity.aio import ClientSecretCredential as AsyncClientSecretCredential
    from azure.identity.aio import DefaultAzureCredential as AsyncDefaultAzureCredential
    from azure.keyvault.secrets.aio import SecretClient as AsyncSecretClient

    AZURE_ASYNC_AVAILABLE = True
except ImportError:
    # Every use of the async SDK names is guarded by AZURE_ASYNC_AVAILABLE.
    AZURE_ASYNC_AVAILABLE = False


class AzureProvider(VersionedProvider):
    """Azure Key Vault secrets provider.

    Uses azure-keyvault-secrets with DefaultAzureCredential (managed identity,
    environment variables, Azure CLI, etc.) or explicit ClientSecretCredential.

    Features:
    - Native async via azure.keyvault.secrets.aio
    - JSON key extraction
    - Version tracking via secret properties
    - DefaultAzureCredential chain (managed identity, env, CLI)
    """

    def __init__(self, config: AzureConfig) -> None:
        """Initialise Azure Key Vault provider.

        Args:
            config: Azure configuration.

        Raises:
            ProviderNotAvailableError: azure-keyvault-secrets not installed.
        """
        if not AZURE_AVAILABLE:
            from ..exceptions import ProviderNotAvailableError

            raise ProviderNotAvailableError(
                "azure",
                "azure-keyvault-secrets",
                "pip install scalo[secrets-azure]",
            )
        self._config = config
        self._sync_client = SharedClient(self._build_sync_client, lambda client: client.close())
        self._health = HealthLog(logger, self.name)

    @property
    def name(self) -> str:
        """Provider name."""
        return "azure"

    def cache_identity(self, salt: bytes) -> tuple[str, ...]:
        """See base class."""
        return (
            self.name,
            self._config.vault_url,
            self._config.tenant_id or "",
            self._config.client_id or "",
            credential_digest(self._config.client_secret, salt),
        )

    def canonical_path(self, path: str) -> str:
        """Return the name in lower case, because Key Vault takes a name in any case."""
        return path.lower()

    def _sync_credential(self):
        """Return sync credential -- explicit service principal or DefaultAzureCredential."""
        if self._config.tenant_id and self._config.client_id and self._config.client_secret:
            return ClientSecretCredential(
                tenant_id=self._config.tenant_id,
                client_id=self._config.client_id,
                client_secret=self._config.client_secret,
            )
        return DefaultAzureCredential()

    def _build_sync_client(self):
        limit = self._config.timeout_secs
        # azure-core waits 300 s by default, which would hold a thread the deadline has left behind.
        timeouts = {"connection_timeout": limit, "read_timeout": limit} if limit else {}
        return SecretClient(vault_url=self._config.vault_url, credential=self._sync_credential(), **timeouts)

    def _get_sync_client(self):
        """Get or create sync Key Vault client."""
        return self._sync_client.get()

    def _async_credential(self):
        """Return async credential -- explicit service principal or DefaultAzureCredential."""
        if self._config.tenant_id and self._config.client_id and self._config.client_secret:
            return AsyncClientSecretCredential(
                tenant_id=self._config.tenant_id,
                client_id=self._config.client_id,
                client_secret=self._config.client_secret,
            )
        return AsyncDefaultAzureCredential()

    def _parse_value(self, secret_value: str | None, path: str, key: str | None) -> bytes:
        """Extract key from JSON secret value, or return full value as bytes."""
        if secret_value is None:
            raise ProviderError(self.name, f"no secret value in response for {path}")
        if key is None:
            return secret_value.encode("utf-8")
        return json_key(secret_value, path, key, self.name)

    @deadline
    async def get_async(self, path: str, key: str | None = None) -> SecretValue:
        """Get secret from Azure Key Vault.

        Args:
            path: Secret name in the vault.
            key: Optional key to extract from JSON secret.

        Returns:
            SecretValue with secret data.

        Raises:
            SecretNotFoundError: Secret does not exist.
            ProviderError: Azure request failed.
        """
        if not AZURE_ASYNC_AVAILABLE:
            return await run_blocking(self.get_sync, path, key)

        try:
            credential = self._async_credential()
            async with credential, AsyncSecretClient(vault_url=self._config.vault_url, credential=credential) as client:
                secret = await client.get_secret(path)
                data = self._parse_value(secret.value, path, key)
                version = secret.properties.version
                return SecretValue(data=data, fetched_at=datetime.now(UTC), version=version, source=self.name)
        except ResourceNotFoundError:
            raise SecretNotFoundError(path, self.name)
        except ClientAuthenticationError as e:
            raise ProviderError(self.name, f"authentication error: {e}")
        except HttpResponseError as e:
            if self._is_403(e):
                raise SecretPermissionError(self.name, "get", path, self._azure_hint())
            raise ProviderError(self.name, f"request failed: {e}")
        except SecretNotFoundError, ProviderError:
            raise
        except Exception as e:
            raise ProviderError(self.name, f"request failed: {e}")

    @deadline
    def get_sync(self, path: str, key: str | None = None) -> SecretValue:
        """Get secret from Azure Key Vault (sync).

        Args:
            path: Secret name in the vault.
            key: Optional key to extract from JSON secret.

        Returns:
            SecretValue with secret data.

        Raises:
            SecretNotFoundError: Secret does not exist.
            ProviderError: Azure request failed.
        """
        try:
            client = self._get_sync_client()
            secret = client.get_secret(path)
            data = self._parse_value(secret.value, path, key)
            version = secret.properties.version
            return SecretValue(data=data, fetched_at=datetime.now(UTC), version=version, source=self.name)
        except ResourceNotFoundError:
            raise SecretNotFoundError(path, self.name)
        except ClientAuthenticationError as e:
            raise ProviderError(self.name, f"authentication error: {e}")
        except HttpResponseError as e:
            if self._is_403(e):
                raise SecretPermissionError(self.name, "get", path, self._azure_hint())
            raise ProviderError(self.name, f"request failed: {e}")
        except SecretNotFoundError, ProviderError:
            raise
        except Exception as e:
            raise ProviderError(self.name, f"request failed: {e}")

    @deadline
    async def _probe_async(self) -> None:
        credential = self._async_credential()
        async with credential, AsyncSecretClient(vault_url=self._config.vault_url, credential=credential) as client:
            async for _ in client.list_properties_of_secrets(max_page_size=1):
                break

    @deadline
    def _probe_sync(self) -> None:
        for _ in self._get_sync_client().list_properties_of_secrets(max_page_size=1):
            break

    async def health_check_async(self) -> bool:
        """Check if Azure Key Vault is reachable, logging the reason once when it is not."""
        if not AZURE_ASYNC_AVAILABLE:
            return await run_blocking(self.health_check_sync)
        return await self._health.arun(self._probe_async)

    def health_check_sync(self) -> bool:
        """Check if Azure Key Vault is reachable (sync), logging the reason once when it is not."""
        return self._health.run(self._probe_sync)

    async def close(self) -> None:
        """Close sync client and release credentials."""
        await run_blocking(self._sync_client.close)

    # --- Helpers for Tier 1+2 ---

    @staticmethod
    def _decode_value_for_storage(value: bytes) -> str:
        """Azure Key Vault stores secret values as UTF-8 strings.

        For binary values, callers must pre-encode (e.g. base64) before passing
        bytes; we don't transparently wrap because there's no portable convention
        across providers. Raise ``ProviderError`` for non-utf-8 bytes so the
        failure is explicit.
        """
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError as e:
            from ..exceptions import ProviderError

            raise ProviderError("azure", f"value is not valid utf-8 (Azure stores strings only): {e}")

    def _azure_hint(self) -> str:
        """Permission hint for Azure."""
        return "check Key Vault access policy or RBAC role assignment"

    def _props_to_metadata(self, props, fallback_name: str | None = None) -> SecretMetadata:
        """Convert SecretProperties (from list_properties_of_secrets / get_secret().properties) to SecretMetadata."""
        return SecretMetadata(
            name=props.name or fallback_name or "",
            created_at=props.created_on,
            updated_at=props.updated_on,
            expires_at=props.expires_on,
            version=props.version,
            version_count=None,
            tags=dict(props.tags) if props.tags else None,
            source=self.name,
        )

    def _post_filter(self, names: list[str], filter: SecretFilter | None) -> list[str]:
        """Apply client-side prefix + fnmatch + tag filters (Azure has no server-side filter)."""
        import fnmatch

        if not filter:
            return sorted(names)
        if filter.prefix:
            names = [n for n in names if n.startswith(filter.prefix)]
        if filter.pattern:
            names = [n for n in names if fnmatch.fnmatch(n, filter.pattern)]
        return sorted(names)

    def _is_404(self, err: Exception) -> bool:
        """True if the exception represents an Azure 404 / ResourceNotFound."""
        if isinstance(err, ResourceNotFoundError):
            return True
        status = getattr(err, "status_code", None) or getattr(getattr(err, "response", None), "status_code", None)
        return status == 404

    def _is_403(self, err: Exception) -> bool:
        """True if the exception represents an Azure 403 / Forbidden."""
        status = getattr(err, "status_code", None) or getattr(getattr(err, "response", None), "status_code", None)
        return status == 403

    # --- List ---

    @deadline
    async def list_async(self, filter: SecretFilter | None = None) -> list[str]:
        """List secret names, filtering client-side.

        Azure has no server-side prefix or tag filter for list_properties_of_secrets.
        """
        if not AZURE_ASYNC_AVAILABLE:
            return await run_blocking(self.list_sync, filter)

        try:
            credential = self._async_credential()
            async with credential, AsyncSecretClient(vault_url=self._config.vault_url, credential=credential) as client:
                names: list[str] = []
                async for props in client.list_properties_of_secrets():
                    if not props.name:
                        continue
                    if filter and filter.tags and not self._tags_match(props.tags or {}, filter.tags):
                        continue
                    names.append(props.name)
                return self._post_filter(names, filter)
        except ClientAuthenticationError as e:
            raise ProviderError(self.name, f"authentication error: {e}")
        except HttpResponseError as e:
            if self._is_403(e):
                raise SecretPermissionError(self.name, "list", "*", self._azure_hint())
            raise ProviderError(self.name, f"list failed: {e}")
        except SecretPermissionError, ProviderError:
            raise
        except Exception as e:
            raise ProviderError(self.name, f"list failed: {e}")

    @override
    @deadline
    def list_sync(self, filter: SecretFilter | None = None) -> list[str]:
        try:
            client = self._get_sync_client()
            names: list[str] = []
            for props in client.list_properties_of_secrets():
                if not props.name:
                    continue
                if filter and filter.tags and not self._tags_match(props.tags or {}, filter.tags):
                    continue
                names.append(props.name)
            return self._post_filter(names, filter)
        except ClientAuthenticationError as e:
            raise ProviderError(self.name, f"authentication error: {e}")
        except HttpResponseError as e:
            if self._is_403(e):
                raise SecretPermissionError(self.name, "list", "*", self._azure_hint())
            raise ProviderError(self.name, f"list failed: {e}")
        except SecretPermissionError, ProviderError:
            raise
        except Exception as e:
            raise ProviderError(self.name, f"list failed: {e}")

    @staticmethod
    def _tags_match(have: dict, want: dict) -> bool:
        """All requested tags must be present and equal."""
        return all(have.get(k) == v for k, v in want.items())

    # --- Metadata ---

    @override
    @deadline
    async def get_metadata_async(self, path: str) -> SecretMetadata:
        if not AZURE_ASYNC_AVAILABLE:
            return await run_blocking(self.get_metadata_sync, path)

        try:
            credential = self._async_credential()
            async with credential, AsyncSecretClient(vault_url=self._config.vault_url, credential=credential) as client:
                secret = await client.get_secret(path)
                return self._props_to_metadata(secret.properties, fallback_name=path)
        except ResourceNotFoundError:
            raise SecretNotFoundError(path, self.name)
        except ClientAuthenticationError as e:
            raise ProviderError(self.name, f"authentication error: {e}")
        except HttpResponseError as e:
            if self._is_403(e):
                raise SecretPermissionError(self.name, "get", path, self._azure_hint())
            raise ProviderError(self.name, f"get_metadata {path} failed: {e}")
        except SecretNotFoundError, SecretPermissionError, ProviderError:
            raise
        except Exception as e:
            raise ProviderError(self.name, f"get_metadata {path} failed: {e}")

    @override
    @deadline
    def get_metadata_sync(self, path: str) -> SecretMetadata:
        try:
            client = self._get_sync_client()
            secret = client.get_secret(path)
            return self._props_to_metadata(secret.properties, fallback_name=path)
        except ResourceNotFoundError:
            raise SecretNotFoundError(path, self.name)
        except ClientAuthenticationError as e:
            raise ProviderError(self.name, f"authentication error: {e}")
        except HttpResponseError as e:
            if self._is_403(e):
                raise SecretPermissionError(self.name, "get", path, self._azure_hint())
            raise ProviderError(self.name, f"get_metadata {path} failed: {e}")
        except SecretNotFoundError, SecretPermissionError, ProviderError:
            raise
        except Exception as e:
            raise ProviderError(self.name, f"get_metadata {path} failed: {e}")

    # --- Create ---

    @deadline
    async def create_async(self, path: str, value: bytes, tags: dict[str, str] | None = None) -> SecretMetadata:
        """Create a new secret, raising ``SecretAlreadyExistsError`` if it already exists.

        Azure has no create-only call, so this pre-checks with ``get_secret``.
        Read-then-write is race-tolerant, not race-safe.
        """
        if not AZURE_ASYNC_AVAILABLE:
            return await run_blocking(self.create_sync, path, value, tags)

        # Pre-check existence
        try:
            await self.get_metadata_async(path)
        except SecretNotFoundError:
            pass
        else:
            raise SecretAlreadyExistsError(path, self.name)

        return await self._set_secret_async(path, value, tags)

    @override
    def create_sync(self, path: str, value: bytes, tags: dict[str, str] | None = None) -> SecretMetadata:
        try:
            self.get_metadata_sync(path)
        except SecretNotFoundError:
            pass
        else:
            raise SecretAlreadyExistsError(path, self.name)

        return self._set_secret_sync(path, value, tags)

    async def _set_secret_async(self, path: str, value: bytes, tags: dict[str, str] | None) -> SecretMetadata:
        try:
            credential = self._async_credential()
            async with credential, AsyncSecretClient(vault_url=self._config.vault_url, credential=credential) as client:
                str_value = self._decode_value_for_storage(value)
                secret = await client.set_secret(path, str_value, tags=tags or None)
                return self._props_to_metadata(secret.properties, fallback_name=path)
        except ClientAuthenticationError as e:
            raise ProviderError(self.name, f"authentication error: {e}")
        except HttpResponseError as e:
            if self._is_403(e):
                raise SecretPermissionError(self.name, "set", path, self._azure_hint())
            raise ProviderError(self.name, f"set {path} failed: {e}")
        except ProviderError, SecretPermissionError:
            raise
        except Exception as e:
            raise ProviderError(self.name, f"set {path} failed: {e}")

    def _set_secret_sync(self, path: str, value: bytes, tags: dict[str, str] | None) -> SecretMetadata:
        try:
            client = self._get_sync_client()
            str_value = self._decode_value_for_storage(value)
            secret = client.set_secret(path, str_value, tags=tags or None)
            return self._props_to_metadata(secret.properties, fallback_name=path)
        except ClientAuthenticationError as e:
            raise ProviderError(self.name, f"authentication error: {e}")
        except HttpResponseError as e:
            if self._is_403(e):
                raise SecretPermissionError(self.name, "set", path, self._azure_hint())
            raise ProviderError(self.name, f"set {path} failed: {e}")
        except ProviderError, SecretPermissionError:
            raise
        except Exception as e:
            raise ProviderError(self.name, f"set {path} failed: {e}")

    # --- Update ---

    @deadline
    async def update_async(self, path: str, value: bytes) -> SecretMetadata:
        """Update by writing a new version (Azure ``set_secret`` is upsert).

        Reads the secret first, to raise ``SecretNotFoundError`` for a missing one and to carry its tags
        over, because Key Vault keeps tags on each version.
        """
        if not AZURE_ASYNC_AVAILABLE:
            return await run_blocking(self.update_sync, path, value)

        current = await self.get_metadata_async(path)
        return await self._set_secret_async(path, value, tags=current.tags)

    @override
    def update_sync(self, path: str, value: bytes) -> SecretMetadata:
        current = self.get_metadata_sync(path)
        return self._set_secret_sync(path, value, tags=current.tags)

    # --- Delete ---

    @deadline
    async def delete_async(self, path: str) -> None:
        """Soft-delete a secret. Azure schedules deletion with the vault's recovery period."""
        if not AZURE_ASYNC_AVAILABLE:
            return await run_blocking(self.delete_sync, path)

        try:
            credential = self._async_credential()
            async with credential, AsyncSecretClient(vault_url=self._config.vault_url, credential=credential) as client:
                # The aio client has no begin_delete_secret, and its delete_secret polls until the delete completes.
                await client.delete_secret(path)
        except ResourceNotFoundError:
            raise SecretNotFoundError(path, self.name)
        except ClientAuthenticationError as e:
            raise ProviderError(self.name, f"authentication error: {e}")
        except HttpResponseError as e:
            if self._is_403(e):
                raise SecretPermissionError(self.name, "delete", path, self._azure_hint())
            raise ProviderError(self.name, f"delete {path} failed: {e}")
        except SecretNotFoundError, SecretPermissionError, ProviderError:
            raise
        except Exception as e:
            raise ProviderError(self.name, f"delete {path} failed: {e}")

    @override
    def delete_sync(self, path: str) -> None:
        try:
            client = self._get_sync_client()
            poller = client.begin_delete_secret(path)
            poller.wait()
        except ResourceNotFoundError:
            raise SecretNotFoundError(path, self.name)
        except ClientAuthenticationError as e:
            raise ProviderError(self.name, f"authentication error: {e}")
        except HttpResponseError as e:
            if self._is_403(e):
                raise SecretPermissionError(self.name, "delete", path, self._azure_hint())
            raise ProviderError(self.name, f"delete {path} failed: {e}")
        except SecretNotFoundError, SecretPermissionError, ProviderError:
            raise
        except Exception as e:
            raise ProviderError(self.name, f"delete {path} failed: {e}")

    # --- Versioning ---

    @override
    @deadline
    async def get_version_async(self, path: str, version: str, key: str | None = None) -> SecretValue:
        if not AZURE_ASYNC_AVAILABLE:
            return await run_blocking(self.get_version_sync, path, version, key)

        try:
            credential = self._async_credential()
            async with credential, AsyncSecretClient(vault_url=self._config.vault_url, credential=credential) as client:
                secret = await client.get_secret(path, version=version)
                data = self._parse_value(secret.value, path, key)
                return SecretValue(data=data, fetched_at=datetime.now(UTC), version=version, source=self.name)
        except ResourceNotFoundError:
            # Disambiguate: secret missing vs version missing
            try:
                await self.get_metadata_async(path)
            except SecretNotFoundError:
                raise SecretNotFoundError(path, self.name)
            raise SecretVersionNotFoundError(path, version, self.name)
        except ClientAuthenticationError as e:
            raise ProviderError(self.name, f"authentication error: {e}")
        except HttpResponseError as e:
            if self._is_403(e):
                raise SecretPermissionError(self.name, "get", path, self._azure_hint())
            raise ProviderError(self.name, f"get_version {path}@{version} failed: {e}")
        except SecretNotFoundError, SecretVersionNotFoundError, SecretPermissionError, ProviderError:
            raise
        except Exception as e:
            raise ProviderError(self.name, f"get_version {path}@{version} failed: {e}")

    @override
    @deadline
    def get_version_sync(self, path: str, version: str, key: str | None = None) -> SecretValue:
        try:
            client = self._get_sync_client()
            secret = client.get_secret(path, version=version)
            data = self._parse_value(secret.value, path, key)
            return SecretValue(data=data, fetched_at=datetime.now(UTC), version=version, source=self.name)
        except ResourceNotFoundError:
            try:
                self.get_metadata_sync(path)
            except SecretNotFoundError:
                raise SecretNotFoundError(path, self.name)
            raise SecretVersionNotFoundError(path, version, self.name)
        except ClientAuthenticationError as e:
            raise ProviderError(self.name, f"authentication error: {e}")
        except HttpResponseError as e:
            if self._is_403(e):
                raise SecretPermissionError(self.name, "get", path, self._azure_hint())
            raise ProviderError(self.name, f"get_version {path}@{version} failed: {e}")
        except SecretNotFoundError, SecretVersionNotFoundError, SecretPermissionError, ProviderError:
            raise
        except Exception as e:
            raise ProviderError(self.name, f"get_version {path}@{version} failed: {e}")

    @override
    @deadline
    async def list_versions_async(self, path: str) -> list[SecretMetadata]:
        if not AZURE_ASYNC_AVAILABLE:
            return await run_blocking(self.list_versions_sync, path)

        try:
            credential = self._async_credential()
            async with credential, AsyncSecretClient(vault_url=self._config.vault_url, credential=credential) as client:
                items: list[SecretMetadata] = []
                async for props in client.list_properties_of_secret_versions(path):
                    items.append(self._props_to_metadata(props, fallback_name=path))
                if not items:
                    raise SecretNotFoundError(path, self.name)
                items.sort(key=lambda m: m.created_at or datetime.fromtimestamp(0, tz=UTC), reverse=True)
                return items
        except ResourceNotFoundError:
            raise SecretNotFoundError(path, self.name)
        except ClientAuthenticationError as e:
            raise ProviderError(self.name, f"authentication error: {e}")
        except HttpResponseError as e:
            if self._is_403(e):
                raise SecretPermissionError(self.name, "list", path, self._azure_hint())
            raise ProviderError(self.name, f"list_versions {path} failed: {e}")
        except SecretNotFoundError, SecretPermissionError, ProviderError:
            raise
        except Exception as e:
            raise ProviderError(self.name, f"list_versions {path} failed: {e}")

    @override
    @deadline
    def list_versions_sync(self, path: str) -> list[SecretMetadata]:
        try:
            client = self._get_sync_client()
            items: list[SecretMetadata] = []
            for props in client.list_properties_of_secret_versions(path):
                items.append(self._props_to_metadata(props, fallback_name=path))
            if not items:
                raise SecretNotFoundError(path, self.name)
            items.sort(key=lambda m: m.created_at or datetime.fromtimestamp(0, tz=UTC), reverse=True)
            return items
        except ResourceNotFoundError:
            raise SecretNotFoundError(path, self.name)
        except ClientAuthenticationError as e:
            raise ProviderError(self.name, f"authentication error: {e}")
        except HttpResponseError as e:
            if self._is_403(e):
                raise SecretPermissionError(self.name, "list", path, self._azure_hint())
            raise ProviderError(self.name, f"list_versions {path} failed: {e}")
        except SecretNotFoundError, SecretPermissionError, ProviderError:
            raise
        except Exception as e:
            raise ProviderError(self.name, f"list_versions {path} failed: {e}")


__all__ = ["AZURE_ASYNC_AVAILABLE", "AZURE_AVAILABLE", "AzureProvider"]
