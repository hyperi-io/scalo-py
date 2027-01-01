"""AWS Secrets Manager provider with aiobotocore async support."""

import functools
import inspect
import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from itertools import batched
from typing import Any, cast, override

from scalo.secrets.providers.base import (
    ON_GONE,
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
    SecretPendingDeletionError,
    SecretPermissionError,
    SecretVersionNotFoundError,
)
from ..types import AWSConfig, SecretFilter, SecretMetadata, SecretValue

logger = logging.getLogger(__name__)

# Optional boto3/aiobotocore support
try:
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError

    BOTO3_AVAILABLE = True
except ImportError:
    # The constructor raises before any use of boto3 or ClientError.
    BOTO3_AVAILABLE = False

try:
    from aiobotocore.session import get_session as get_aiobotocore_session

    AIOBOTOCORE_AVAILABLE = True
except ImportError:
    # Every use of get_aiobotocore_session is guarded by AIOBOTOCORE_AVAILABLE.
    AIOBOTOCORE_AVAILABLE = False

# The most ids BatchGetSecretValue takes in one call.
_BATCH_MAX = 20

# AWS reports a name inside its recovery window only as InvalidRequestException, so the message decides.
_PENDING_DELETION = re.compile(r"(?:marked|scheduled) for deletion|marked deleted", re.IGNORECASE)


def _botocore_errors[F: Callable[..., Any]](method: F) -> F:
    """Raise what botocore raises before an answer, such as no connection or credentials, as ProviderError."""
    if inspect.iscoroutinefunction(method):

        @functools.wraps(method)
        async def run_async(self: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                return await method(self, *args, **kwargs)
            except BotoCoreError as e:
                raise ProviderError(self.name, f"request failed: {e}") from e

        return cast("F", run_async)

    @functools.wraps(method)
    def run(self: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return method(self, *args, **kwargs)
        except BotoCoreError as e:
            raise ProviderError(self.name, f"request failed: {e}") from e

    return cast("F", run)


class AWSProvider(VersionedProvider):
    """AWS Secrets Manager provider.

    Uses boto3 for sync operations and aiobotocore for async operations.

    Features:
    - Native async with aiobotocore
    - JSON key extraction
    - Version tracking
    - Automatic credential chain
    """

    def __init__(self, config: AWSConfig) -> None:
        """Initialize AWS provider.

        Args:
            config: AWS configuration.

        Raises:
            ProviderNotAvailableError: boto3 not installed.
        """
        if not BOTO3_AVAILABLE:
            from ..exceptions import ProviderNotAvailableError

            raise ProviderNotAvailableError("aws", "boto3", "pip install boto3 or pip install scalo[secrets-aws]")

        self._config = config
        self._sync_client = SharedClient(self._build_sync_client, lambda client: client.close())
        self._health = HealthLog(logger, self.name)

    @property
    def name(self) -> str:
        """Provider name."""
        return "aws"

    def cache_identity(self, salt: bytes) -> tuple[str, ...]:
        """See base class. Without configured keys, the principal is the one the environment names."""
        key_id, role, profile = self._config.access_key_id, "", ""
        if not (key_id and self._config.secret_access_key):
            role = os.environ.get("AWS_ROLE_ARN", "")
            profile = os.environ.get("AWS_PROFILE") or os.environ.get("AWS_DEFAULT_PROFILE", "")
            key_id = os.environ.get("AWS_ACCESS_KEY_ID", "")
            # A temporary key's id (ASIA...) changes at each renewal, which would empty the cache.
            key_id = key_id if key_id.startswith("AKIA") else ""
        return (
            self.name,
            self._config.region or "",
            self._config.endpoint_url or "",
            credential_digest(key_id, salt),
            role,
            profile,
        )

    def _get_client_kwargs(self) -> dict:
        """Get kwargs for boto3/aiobotocore client creation."""
        kwargs: dict = {"service_name": "secretsmanager"}

        # An unset region is left to the SDK chain, never pinned to a default.
        if self._config.region:
            kwargs["region_name"] = self._config.region

        if self._config.endpoint_url:
            kwargs["endpoint_url"] = self._config.endpoint_url

        if self._config.access_key_id and self._config.secret_access_key:
            kwargs["aws_access_key_id"] = self._config.access_key_id
            kwargs["aws_secret_access_key"] = self._config.secret_access_key

        return kwargs

    def _build_sync_client(self):
        from botocore.config import Config

        limit = self._config.timeout_secs or None
        config = Config(connect_timeout=limit, read_timeout=limit)
        return boto3.client(**self._get_client_kwargs(), config=config)

    def _get_sync_client(self):
        """Get or create sync boto3 client."""
        return self._sync_client.get()

    async def close(self) -> None:
        """Close the sync client's connections."""
        await run_blocking(self._sync_client.close)

    @deadline
    @_botocore_errors
    async def get_async(self, path: str, key: str | None = None) -> SecretValue:
        """Get secret from AWS Secrets Manager.

        Args:
            path: Secret ID or ARN.
            key: Optional key within JSON secret.

        Returns:
            SecretValue with secret data.

        Raises:
            SecretNotFoundError: Secret does not exist.
            ProviderError: AWS request failed.
        """
        if not AIOBOTOCORE_AVAILABLE:
            # Fall back to sync in thread pool if aiobotocore not available

            return await run_blocking(self.get_sync, path, key)

        session = get_aiobotocore_session()
        kwargs = self._get_client_kwargs()

        try:
            async with session.create_client(**kwargs) as client:
                response = await client.get_secret_value(SecretId=path)
                return self._parse_response(response, path, key)

        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "")
            if error_code == "ResourceNotFoundException":
                raise SecretNotFoundError(path, self.name)
            elif error_code == "AccessDeniedException":
                raise SecretPermissionError(self.name, "GetSecretValue", path, self._aws_hint("GetSecretValue"))
            elif error_code == "DecryptionFailure":
                raise ProviderError(self.name, f"decryption failed for {path}")
            elif self._is_pending_deletion(e):
                raise SecretPendingDeletionError(self.name, "GetSecretValue", path)
            else:
                raise ProviderError(self.name, f"AWS error: {error_code}")
        except Exception as e:
            if isinstance(e, (SecretNotFoundError, ProviderError)):
                raise
            raise ProviderError(self.name, f"request failed: {e}")

    @deadline
    @_botocore_errors
    def get_sync(self, path: str, key: str | None = None) -> SecretValue:
        """Get secret from AWS Secrets Manager (sync).

        Args:
            path: Secret ID or ARN.
            key: Optional key within JSON secret.

        Returns:
            SecretValue with secret data.

        Raises:
            SecretNotFoundError: Secret does not exist.
            ProviderError: AWS request failed.
        """
        client = self._get_sync_client()

        try:
            response = client.get_secret_value(SecretId=path)
            return self._parse_response(response, path, key)

        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "")
            if error_code == "ResourceNotFoundException":
                raise SecretNotFoundError(path, self.name)
            elif error_code == "AccessDeniedException":
                raise SecretPermissionError(self.name, "GetSecretValue", path, self._aws_hint("GetSecretValue"))
            elif error_code == "DecryptionFailure":
                raise ProviderError(self.name, f"decryption failed for {path}")
            elif self._is_pending_deletion(e):
                raise SecretPendingDeletionError(self.name, "GetSecretValue", path)
            else:
                raise ProviderError(self.name, f"AWS error: {error_code}")
        except Exception as e:
            if isinstance(e, (SecretNotFoundError, ProviderError)):
                raise
            raise ProviderError(self.name, f"request failed: {e}")

    def _parse_response(self, response: dict, path: str, key: str | None) -> SecretValue:
        """Parse AWS response into SecretValue."""
        # Get secret value (string or binary)
        if "SecretString" in response:
            secret_string = response["SecretString"]
            data = secret_string.encode("utf-8")

            if key is not None:
                data = json_key(secret_string, path, key, self.name)

        elif "SecretBinary" in response:
            data = response["SecretBinary"]
            if key is not None:
                raise ProviderError(self.name, f"cannot extract key from binary secret: {path}")
        else:
            raise ProviderError(self.name, f"no secret value in response for {path}")

        return SecretValue(
            data=data,
            fetched_at=datetime.now(UTC),
            version=response.get("VersionId"),
            source=self.name,
        )

    @deadline
    async def _probe_async(self) -> None:
        session = get_aiobotocore_session()
        async with session.create_client(**self._get_client_kwargs()) as client:
            # List secrets with max 1 result to test connectivity
            await client.list_secrets(MaxResults=1)

    @deadline
    def _probe_sync(self) -> None:
        self._get_sync_client().list_secrets(MaxResults=1)

    async def health_check_async(self) -> bool:
        """Check if AWS Secrets Manager is reachable, logging the reason once when it is not."""
        if not AIOBOTOCORE_AVAILABLE:
            return await run_blocking(self.health_check_sync)
        return await self._health.arun(self._probe_async)

    def health_check_sync(self) -> bool:
        """Check if AWS Secrets Manager is reachable (sync), logging the reason once when it is not."""
        return self._health.run(self._probe_sync)

    # --- Helpers for Tier 1+2 ---

    @staticmethod
    def _encode_value(value: bytes) -> dict:
        """Pick SecretString vs SecretBinary based on utf-8 validity."""
        try:
            return {"SecretString": value.decode("utf-8")}
        except UnicodeDecodeError:
            return {"SecretBinary": value}

    def _aws_hint(self, operation: str) -> str:
        """IAM permission hint for this operation."""
        return f"check IAM policy for secretsmanager:{operation} permission"

    @staticmethod
    def _is_pending_deletion(error: ClientError) -> bool:
        """Whether AWS refused the call because the secret is inside its recovery window."""
        detail = error.response.get("Error", {})
        return detail.get("Code") == "InvalidRequestException" and bool(
            _PENDING_DELETION.search(detail.get("Message") or "")
        )

    def _map_client_error(self, error: ClientError, operation: str, path: str) -> Exception:
        """Map a botocore ClientError to the appropriate domain exception."""
        code = error.response.get("Error", {}).get("Code", "")
        if code == "ResourceNotFoundException":
            return SecretNotFoundError(path, self.name)
        if code == "ResourceExistsException":
            return SecretAlreadyExistsError(path, self.name)
        if code == "AccessDeniedException":
            return SecretPermissionError(self.name, operation, path, self._aws_hint(operation))
        if self._is_pending_deletion(error):
            return SecretPendingDeletionError(self.name, operation, path)
        return ProviderError(self.name, f"{operation} {path} failed: {code or 'unknown'}")

    def _to_metadata(self, response: dict, fallback_name: str | None = None) -> SecretMetadata:
        """Convert a describe_secret / create_secret / update_secret response into SecretMetadata."""
        name = response.get("Name") or fallback_name or ""
        tag_list = response.get("Tags") or []
        tags = {t["Key"]: t["Value"] for t in tag_list if "Key" in t and "Value" in t} or None

        version_stages = response.get("VersionIdsToStages") or {}
        current_version: str | None = None
        for vid, stages in version_stages.items():
            if "AWSCURRENT" in stages:
                current_version = vid
                break
        if current_version is None:
            # create_secret / update_secret returns just VersionId at the top level
            current_version = response.get("VersionId")

        return SecretMetadata(
            name=name,
            created_at=response.get("CreatedDate"),
            updated_at=response.get("LastChangedDate") or response.get("CreatedDate"),
            expires_at=response.get("NextRotationDate"),
            version=current_version,
            version_count=len(version_stages) if version_stages else None,
            tags=tags,
            source=self.name,
        )

    @staticmethod
    def _tags_for_aws(tags: dict[str, str] | None) -> list[dict[str, str]] | None:
        """Encode a tag dict to AWS Tags list shape."""
        if not tags:
            return None
        return [{"Key": k, "Value": v} for k, v in tags.items()]

    # --- List ---

    @deadline
    @_botocore_errors
    async def list_async(self, filter: SecretFilter | None = None) -> list[str]:
        """List secret names matching ``filter``.

        ``filter.prefix`` filters server-side and ``filter.pattern`` is a client-side fnmatch.
        AWS matches a tag key and a tag value apart, so each secret's pairs are checked here too.
        """
        if not AIOBOTOCORE_AVAILABLE:
            return await run_blocking(self.list_sync, filter)

        session = get_aiobotocore_session()
        kwargs = self._get_client_kwargs()
        aws_filters = self._build_list_filters(filter)

        names: list[str] = []
        try:
            async with session.create_client(**kwargs) as client:
                next_token: str | None = None
                while True:
                    params: dict = {"MaxResults": 100}
                    if aws_filters:
                        params["Filters"] = aws_filters
                    if next_token:
                        params["NextToken"] = next_token
                    response = await client.list_secrets(**params)
                    names.extend(self._listed_names(response, filter))
                    next_token = response.get("NextToken")
                    if not next_token:
                        break
        except ClientError as e:
            raise self._map_client_error(e, "list", filter.prefix if filter and filter.prefix else "*")

        return self._post_filter(names, filter)

    @deadline
    @_botocore_errors
    def list_sync(self, filter: SecretFilter | None = None) -> list[str]:
        """List secret names (sync)."""
        client = self._get_sync_client()
        aws_filters = self._build_list_filters(filter)

        names: list[str] = []
        try:
            paginator = client.get_paginator("list_secrets")
            paginate_kwargs: dict = {"MaxResults": 100}
            if aws_filters:
                paginate_kwargs["Filters"] = aws_filters
            for page in paginator.paginate(**paginate_kwargs):
                names.extend(self._listed_names(page, filter))
        except ClientError as e:
            raise self._map_client_error(e, "list", filter.prefix if filter and filter.prefix else "*")

        return self._post_filter(names, filter)

    @staticmethod
    def _build_list_filters(filter: SecretFilter | None) -> list[dict] | None:
        """Translate a SecretFilter into AWS list_secrets Filters list."""
        if not filter:
            return None
        aws_filters: list[dict] = []
        if filter.prefix:
            aws_filters.append({"Key": "name", "Values": [filter.prefix]})
        if filter.tags:
            for k, v in filter.tags.items():
                aws_filters.append({"Key": "tag-key", "Values": [k]})
                aws_filters.append({"Key": "tag-value", "Values": [v]})
        return aws_filters or None

    @staticmethod
    def _listed_names(page: dict, filter: SecretFilter | None) -> list[str]:
        """Names on a ``ListSecrets`` page whose secrets carry every tag pair ``filter`` asks for."""
        wanted = set((filter.tags or {}).items()) if filter else set()
        return [
            secret["Name"]
            for secret in page.get("SecretList", [])
            if secret.get("Name") and wanted <= {(tag.get("Key"), tag.get("Value")) for tag in secret.get("Tags") or []}
        ]

    @staticmethod
    def _post_filter(names: list[str], filter: SecretFilter | None) -> list[str]:
        """Apply client-side fnmatch on already-filtered names."""
        import fnmatch

        if filter and filter.pattern:
            names = [n for n in names if fnmatch.fnmatch(n, filter.pattern)]
        return sorted(names)

    # --- Metadata ---

    @override
    @deadline
    @_botocore_errors
    async def get_metadata_async(self, path: str) -> SecretMetadata:
        if not AIOBOTOCORE_AVAILABLE:
            return await run_blocking(self.get_metadata_sync, path)

        session = get_aiobotocore_session()
        kwargs = self._get_client_kwargs()

        try:
            async with session.create_client(**kwargs) as client:
                response = await client.describe_secret(SecretId=path)
                return self._to_metadata(response, fallback_name=path)
        except ClientError as e:
            raise self._map_client_error(e, "describe", path)

    @override
    @deadline
    @_botocore_errors
    def get_metadata_sync(self, path: str) -> SecretMetadata:
        client = self._get_sync_client()
        try:
            response = client.describe_secret(SecretId=path)
            return self._to_metadata(response, fallback_name=path)
        except ClientError as e:
            raise self._map_client_error(e, "describe", path)

    # --- Create ---

    def _create_kwargs(self, path: str, value: bytes, tags: dict[str, str] | None) -> dict:
        """CreateSecret arguments, carrying the configured KMS key when one is set."""
        api_kwargs: dict = {"Name": path, **self._encode_value(value)}
        aws_tags = self._tags_for_aws(tags)
        if aws_tags:
            api_kwargs["Tags"] = aws_tags
        if self._config.kms_key_id:
            api_kwargs["KmsKeyId"] = self._config.kms_key_id
        return api_kwargs

    @override
    @deadline
    @_botocore_errors
    async def create_async(self, path: str, value: bytes, tags: dict[str, str] | None = None) -> SecretMetadata:
        if not AIOBOTOCORE_AVAILABLE:
            return await run_blocking(self.create_sync, path, value, tags)

        session = get_aiobotocore_session()
        kwargs = self._get_client_kwargs()
        api_kwargs = self._create_kwargs(path, value, tags)

        try:
            async with session.create_client(**kwargs) as client:
                response = await client.create_secret(**api_kwargs)
                meta = self._to_metadata(response, fallback_name=path)
                if tags and not meta.tags:
                    meta.tags = tags  # AWS create response doesn't echo Tags
                return meta
        except ClientError as e:
            raise self._map_client_error(e, "CreateSecret", path)

    @override
    @_botocore_errors
    def create_sync(self, path: str, value: bytes, tags: dict[str, str] | None = None) -> SecretMetadata:
        client = self._get_sync_client()
        api_kwargs = self._create_kwargs(path, value, tags)

        try:
            response = client.create_secret(**api_kwargs)
            meta = self._to_metadata(response, fallback_name=path)
            if tags and not meta.tags:
                meta.tags = tags
            return meta
        except ClientError as e:
            raise self._map_client_error(e, "CreateSecret", path)

    # --- Update ---

    @deadline
    @_botocore_errors
    async def update_async(self, path: str, value: bytes) -> SecretMetadata:
        """Update an existing secret. Maps ResourceNotFoundException to SecretNotFoundError."""
        if not AIOBOTOCORE_AVAILABLE:
            return await run_blocking(self.update_sync, path, value)

        session = get_aiobotocore_session()
        kwargs = self._get_client_kwargs()

        try:
            async with session.create_client(**kwargs) as client:
                response = await client.update_secret(SecretId=path, **self._encode_value(value))
                return self._to_metadata(response, fallback_name=path)
        except ClientError as e:
            raise self._map_client_error(e, "UpdateSecret", path)

    @override
    @_botocore_errors
    def update_sync(self, path: str, value: bytes) -> SecretMetadata:
        client = self._get_sync_client()
        try:
            response = client.update_secret(SecretId=path, **self._encode_value(value))
            return self._to_metadata(response, fallback_name=path)
        except ClientError as e:
            raise self._map_client_error(e, "UpdateSecret", path)

    # --- Delete ---

    def _delete_kwargs(self, path: str) -> dict:
        """DeleteSecret arguments for the configured ``recovery_window_days``."""
        api_kwargs: dict = {"SecretId": path}
        window = self._config.recovery_window_days
        if window == 0:
            api_kwargs["ForceDeleteWithoutRecovery"] = True
        elif window is not None:
            api_kwargs["RecoveryWindowInDays"] = window
        return api_kwargs

    @deadline
    @_botocore_errors
    async def delete_async(self, path: str) -> None:
        """Delete a secret, applying ``AWSConfig.recovery_window_days``.

        Unset, AWS keeps the secret recoverable for its default 30 days. ``0`` deletes it at once, with no
        recovery, and 7-30 sets the window. Until the window ends a read, update or create of the name raises
        ``SecretPendingDeletionError``.
        """
        if not AIOBOTOCORE_AVAILABLE:
            return await run_blocking(self.delete_sync, path)

        session = get_aiobotocore_session()
        kwargs = self._get_client_kwargs()

        try:
            async with session.create_client(**kwargs) as client:
                await client.delete_secret(**self._delete_kwargs(path))
        except ClientError as e:
            raise self._map_client_error(e, "DeleteSecret", path)

    @_botocore_errors
    def delete_sync(self, path: str) -> None:
        """Delete a secret, applying ``AWSConfig.recovery_window_days`` (see ``delete_async``)."""
        client = self._get_sync_client()
        try:
            client.delete_secret(**self._delete_kwargs(path))
        except ClientError as e:
            raise self._map_client_error(e, "DeleteSecret", path)

    # --- Versioning ---

    @override
    @deadline
    @_botocore_errors
    async def get_version_async(self, path: str, version: str, key: str | None = None) -> SecretValue:
        if not AIOBOTOCORE_AVAILABLE:
            return await run_blocking(self.get_version_sync, path, version, key)

        session = get_aiobotocore_session()
        kwargs = self._get_client_kwargs()

        try:
            async with session.create_client(**kwargs) as client:
                response = await client.get_secret_value(SecretId=path, VersionId=version)
                return self._parse_response(response, path, key)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code == "ResourceNotFoundException":
                # AWS uses the same code for "secret missing" and "version missing".
                # Disambiguate via describe_secret on the failure path.
                try:
                    await self.get_metadata_async(path)
                except SecretNotFoundError:
                    raise SecretNotFoundError(path, self.name)
                raise SecretVersionNotFoundError(path, version, self.name)
            raise self._map_client_error(e, "GetSecretValue", path)

    @override
    @deadline
    @_botocore_errors
    def get_version_sync(self, path: str, version: str, key: str | None = None) -> SecretValue:
        client = self._get_sync_client()
        try:
            response = client.get_secret_value(SecretId=path, VersionId=version)
            return self._parse_response(response, path, key)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code == "ResourceNotFoundException":
                try:
                    self.get_metadata_sync(path)
                except SecretNotFoundError:
                    raise SecretNotFoundError(path, self.name)
                raise SecretVersionNotFoundError(path, version, self.name)
            raise self._map_client_error(e, "GetSecretValue", path)

    @override
    @deadline
    @_botocore_errors
    async def list_versions_async(self, path: str) -> list[SecretMetadata]:
        if not AIOBOTOCORE_AVAILABLE:
            return await run_blocking(self.list_versions_sync, path)

        session = get_aiobotocore_session()
        kwargs = self._get_client_kwargs()

        items: list[dict] = []
        try:
            async with session.create_client(**kwargs) as client:
                next_token: str | None = None
                while True:
                    params: dict = {"SecretId": path, "IncludeDeprecated": False}
                    if next_token:
                        params["NextToken"] = next_token
                    response = await client.list_secret_version_ids(**params)
                    items.extend(response.get("Versions", []))
                    next_token = response.get("NextToken")
                    if not next_token:
                        break
        except ClientError as e:
            raise self._map_client_error(e, "ListSecretVersionIds", path)

        return self._build_version_list(items, path)

    @override
    @deadline
    @_botocore_errors
    def list_versions_sync(self, path: str) -> list[SecretMetadata]:
        client = self._get_sync_client()
        items: list[dict] = []
        try:
            next_token: str | None = None
            while True:
                params: dict = {"SecretId": path, "IncludeDeprecated": False}
                if next_token:
                    params["NextToken"] = next_token
                response = client.list_secret_version_ids(**params)
                items.extend(response.get("Versions", []))
                next_token = response.get("NextToken")
                if not next_token:
                    break
        except ClientError as e:
            raise self._map_client_error(e, "ListSecretVersionIds", path)

        return self._build_version_list(items, path)

    def _build_version_list(self, versions: list[dict], name: str) -> list[SecretMetadata]:
        """Convert list_secret_version_ids items into newest-first SecretMetadata list."""
        items = []
        for v in versions:
            items.append(
                SecretMetadata(
                    name=name,
                    created_at=v.get("CreatedDate"),
                    updated_at=v.get("CreatedDate"),
                    version=v.get("VersionId"),
                    version_count=None,
                    tags=None,
                    source=self.name,
                )
            )
        items.sort(key=lambda m: m.created_at or datetime.fromtimestamp(0, tz=UTC), reverse=True)
        return items

    # --- Native batch ---

    @deadline
    @_botocore_errors
    async def batch_get_async(self, paths: list[str]) -> dict[str, SecretValue]:
        """Native AWS batch fetch via batch_get_secret_value.

        Returns a dict mapping path -> SecretValue for successfully fetched
        secrets. Failures are logged and omitted from the result, matching
        SecretsManager.batch_get's non-fatal contract.
        """
        if not paths:
            return {}

        if not AIOBOTOCORE_AVAILABLE:
            return await run_blocking(self._batch_get_sync, paths)

        session = get_aiobotocore_session()
        kwargs = self._get_client_kwargs()

        results: dict[str, SecretValue] = {}
        try:
            async with session.create_client(**kwargs) as client:
                for chunk in batched(dict.fromkeys(paths), _BATCH_MAX, strict=False):
                    response = await client.batch_get_secret_value(SecretIdList=list(chunk))
                    results.update(self._collect_batch(response, chunk))
        except ClientError as e:
            raise self._map_client_error(e, "BatchGetSecretValue", "<batch>")

        return results

    @deadline
    @_botocore_errors
    def _batch_get_sync(self, paths: list[str]) -> dict[str, SecretValue]:
        """Sync sibling of batch_get_async, used as the fallback path."""
        if not paths:
            return {}
        client = self._get_sync_client()
        results: dict[str, SecretValue] = {}
        try:
            for chunk in batched(dict.fromkeys(paths), _BATCH_MAX, strict=False):
                response = client.batch_get_secret_value(SecretIdList=list(chunk))
                results.update(self._collect_batch(response, chunk))
        except ClientError as e:
            raise self._map_client_error(e, "BatchGetSecretValue", "<batch>")

        return results

    def _collect_batch(self, response: dict, requested: tuple[str, ...]) -> dict[str, SecretValue]:
        """Key each value by the id that asked for it, logging and omitting each per-secret failure."""
        results: dict[str, SecretValue] = {}
        for err in response.get("Errors", []) or []:
            logger.warning(
                "AWS batch_get error",
                # codeql[py/clear-text-logging-sensitive-data] an Errors entry holds the name or ARN, never the value
                extra={
                    "secret_id": err.get("SecretId"),
                    "code": err.get("ErrorCode"),
                    # "message" is a reserved LogRecord attribute, so extra= rejects it.
                    "error_message": err.get("Message"),
                },
            )
            path = err.get("SecretId") or ""
            answer = {"Error": {"Code": err.get("ErrorCode") or "", "Message": err.get("Message") or ""}}
            error = self._map_client_error(ClientError(answer, "BatchGetSecretValue"), "BatchGetSecretValue", path)
            on_gone = ON_GONE.get()
            if on_gone is not None and isinstance(
                error, SecretNotFoundError | SecretPendingDeletionError | SecretPermissionError
            ):
                on_gone(path)
        for entry in response.get("SecretValues", []) or []:
            name = entry.get("Name", "")
            arn = entry.get("ARN", "")
            value = self._parse_response(entry, name, key=None)
            # A partial ARN leaves off the "-" and six characters Secrets Manager adds.
            asked = [
                path
                for path in requested
                if path in (name, arn)
                or (path.startswith("arn:") and arn.startswith(f"{path}-") and len(arn) - len(path) == 7)
            ]
            for path in asked or [name]:
                results[path] = value
        return results


__all__ = ["AIOBOTOCORE_AVAILABLE", "BOTO3_AVAILABLE", "AWSProvider"]
