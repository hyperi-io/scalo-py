"""OpenBao/Vault secret provider with httpx2 async support."""

import base64
import contextlib
import fnmatch
import json
import logging
import ssl
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from scalo.concurrency import run_blocking

from ..exceptions import (
    AuthenticationError,
    ProviderError,
    SecretAlreadyExistsError,
    SecretNotFoundError,
    SecretPermissionError,
    SecretVersionNotFoundError,
)
from ..types import OpenBaoConfig, SecretFilter, SecretMetadata, SecretValue, clean_credential
from .base import HealthLog, LoopClients, NoAnswerError, SharedClient, VersionedProvider, credential_digest

logger = logging.getLogger(__name__)

# Optional httpx2 support
try:
    import httpx2

    HTTPX_AVAILABLE = True
except ImportError:
    # The constructor raises before any use of httpx2.
    HTTPX_AVAILABLE = False

# Vault's health statuses for a store that is not initialised (501) and one that is sealed (503).
_HEALTH_STATES = {501: "not initialised", 503: "sealed"}

# Readable by any valid token under OpenBao's default policy.
_LOOKUP_SELF = "/v1/auth/token/lookup-self"


def _object(value: Any, where: str, provider: str) -> dict[str, Any]:
    """Return ``value`` as a JSON object, ``{}`` when it is absent.

    Raises:
        ProviderError: If ``value`` is present and not a JSON object.
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ProviderError(provider, f"the answer's {where} is not a JSON object")
    return value


def _parse_iso_datetime(value: str | None) -> datetime | None:
    """Parse OpenBao ISO datetime string. Returns None for empty/missing/invalid."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError, AttributeError:
        return None


class OpenBaoProvider(VersionedProvider):
    """OpenBao/Vault secret provider.

    Uses httpx2 for true async HTTP operations (no thread pool).

    Supports:
    - Token authentication
    - AppRole authentication
    - Kubernetes authentication
    - KV v2 secrets engine
    """

    def __init__(self, config: OpenBaoConfig) -> None:
        """Initialize OpenBao provider.

        Args:
            config: OpenBao configuration.

        Raises:
            ProviderNotAvailableError: httpx2 not installed.
            ValueError: ``skip_verify`` in production (see :meth:`OpenBaoConfig.validate`).
        """
        if not HTTPX_AVAILABLE:
            from ..exceptions import ProviderNotAvailableError

            raise ProviderNotAvailableError(
                "openbao", "httpx2", "pip install httpx2 or pip install scalo[secrets-vault]"
            )

        from scalo.config.config import is_production

        # Checked where the provider is built, so no app has to remember a startup call.
        config.validate(is_production())

        self._config = config
        self._token: str | None = config.token
        self._token_expires_at: datetime | None = None
        # Reentrant, because a signal handler can log in on the thread holding it.
        self._token_lock = threading.RLock()
        self._clients = LoopClients(self._build_async_client, lambda client: client.aclose())
        self._sync_client = SharedClient(self._build_sync_client, lambda client: client.close())
        self._health = HealthLog(logger, self.name)

    @property
    def name(self) -> str:
        """Provider name."""
        return "openbao"

    def cache_identity(self, salt: bytes) -> tuple[str, ...]:
        """See base class. The role id names the principal, and a secret id is often renewed at each deploy."""
        return (
            self.name,
            self._config.address,
            self._config.namespace or "",
            self._config.mount or "",
            self._config.auth_method,
            self._config.role or "",
            self._config.token_path,
            credential_digest(self._config.token, salt),
            credential_digest(self._config.role_id, salt),
        )

    def _get_base_headers(self) -> dict[str, str]:
        """Get base headers for requests."""
        headers: dict[str, str] = {}
        if self._token:
            headers["X-Vault-Token"] = self._token
        if self._config.namespace:
            headers["X-Vault-Namespace"] = self._config.namespace
        return headers

    def _get_ssl_context(self) -> ssl.SSLContext:
        """Build the OpenBao TLS context on the default ``cnsa2`` profile, widened by ``tls_exception``.

        ``ca_cert`` is the trust anchor. ``skip_verify``, scalo-rs's Vault setting, drops only the
        peer-certificate check and keeps the profile's floor.
        """
        from scalo.crypto import ssl_context

        try:
            ctx = ssl_context(
                cafile=self._config.ca_cert or None,
                exception=self._config.tls_exception,
                connection=self._config.address,
            )
        except OSError as e:
            raise ProviderError(self.name, f"cannot load the CA {self._config.ca_cert}: {e}") from e
        if self._config.skip_verify:
            # check_hostname goes first: CERT_NONE while it is True raises ValueError.
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            logger.warning("OpenBao skip_verify is set: the server certificate is not checked")
        return ctx

    def _timeout(self) -> float | None:
        """Return the per-request timeout httpx2 takes: ``timeout_secs``, or None for ``0``, which sets no limit."""
        return self._config.timeout_secs or None

    def _build_async_client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            base_url=self._config.address,
            headers=self._get_base_headers(),
            timeout=self._timeout(),
            verify=self._get_ssl_context(),
        )

    async def _get_async_client(self) -> httpx2.AsyncClient:
        """Get or create the running event loop's HTTP client, with the token of the last login on any thread."""
        return self._with_token(self._clients.get())

    def _build_sync_client(self) -> httpx2.Client:
        return httpx2.Client(
            base_url=self._config.address,
            headers=self._get_base_headers(),
            timeout=self._timeout(),
            verify=self._get_ssl_context(),
        )

    def _get_sync_client(self) -> httpx2.Client:
        """Get or create sync HTTP client, with the token of the last login on any thread."""
        return self._with_token(self._sync_client.get())

    def _with_token[C: (httpx2.Client, httpx2.AsyncClient)](self, client: C) -> C:
        if token := self._token:
            client.headers["X-Vault-Token"] = token
        return client

    async def _authenticate_async(self) -> None:
        """Authenticate and obtain a token."""
        if self._config.auth_method == "token":
            if not self._token:
                raise AuthenticationError(self.name, "no token provided")
            return

        client = await self._get_async_client()

        if self._config.auth_method == "approle":
            await self._auth_approle_async(client)
        elif self._config.auth_method == "kubernetes":
            await self._auth_kubernetes_async(client)
        else:
            raise AuthenticationError(self.name, f"unsupported auth method: {self._config.auth_method}")

    def _authenticate_sync(self) -> None:
        """Authenticate and obtain a token (sync)."""
        if self._config.auth_method == "token":
            if not self._token:
                raise AuthenticationError(self.name, "no token provided")
            return

        client = self._get_sync_client()

        if self._config.auth_method == "approle":
            self._auth_approle_sync(client)
        elif self._config.auth_method == "kubernetes":
            self._auth_kubernetes_sync(client)
        else:
            raise AuthenticationError(self.name, f"unsupported auth method: {self._config.auth_method}")

    async def _auth_approle_async(self, client: httpx2.AsyncClient) -> None:
        """Authenticate with AppRole."""
        if not self._config.role_id or not self._config.secret_id:
            raise AuthenticationError(self.name, "AppRole requires role_id and secret_id")

        mount = self._config.mount or "approle"
        url = f"/v1/auth/{mount}/login"

        try:
            response = await client.post(
                url,
                json={"role_id": self._config.role_id, "secret_id": self._config.secret_id},
            )
            response.raise_for_status()
            data = response.json()
        except (httpx2.HTTPError, ValueError, RecursionError) as e:
            raise self._login_error("AppRole", e) from e
        self._set_token_from_auth(data)

    def _auth_approle_sync(self, client: httpx2.Client) -> None:
        """Authenticate with AppRole (sync)."""
        if not self._config.role_id or not self._config.secret_id:
            raise AuthenticationError(self.name, "AppRole requires role_id and secret_id")

        mount = self._config.mount or "approle"
        url = f"/v1/auth/{mount}/login"

        try:
            response = client.post(
                url,
                json={"role_id": self._config.role_id, "secret_id": self._config.secret_id},
            )
            response.raise_for_status()
            data = response.json()
        except (httpx2.HTTPError, ValueError, RecursionError) as e:
            raise self._login_error("AppRole", e) from e
        self._set_token_from_auth(data)

    def _service_account_jwt(self) -> str:
        """Return the service account token Kubernetes login sends.

        Raises:
            AuthenticationError: The file is missing or can't be read, or the token holds a control character.
        """
        token_path = Path(self._config.token_path)
        try:
            return clean_credential(token_path.read_text(encoding="utf-8"), "service account token") or ""
        except FileNotFoundError:
            raise AuthenticationError(self.name, f"Service account token not found: {token_path}") from None
        except OSError as e:
            raise AuthenticationError(self.name, f"cannot read {token_path}: {e.strerror}") from None
        except ValueError as e:
            raise AuthenticationError(self.name, str(e)) from None

    async def _auth_kubernetes_async(self, client: httpx2.AsyncClient) -> None:
        """Authenticate with Kubernetes service account."""
        if not self._config.role:
            raise AuthenticationError(self.name, "Kubernetes auth requires role")

        jwt = self._service_account_jwt()
        mount = self._config.mount or "kubernetes"
        url = f"/v1/auth/{mount}/login"

        try:
            response = await client.post(url, json={"role": self._config.role, "jwt": jwt})
            response.raise_for_status()
            data = response.json()
        except (httpx2.HTTPError, ValueError, RecursionError) as e:
            raise self._login_error("Kubernetes", e) from e
        self._set_token_from_auth(data)

    def _auth_kubernetes_sync(self, client: httpx2.Client) -> None:
        """Authenticate with Kubernetes service account (sync)."""
        if not self._config.role:
            raise AuthenticationError(self.name, "Kubernetes auth requires role")

        jwt = self._service_account_jwt()
        mount = self._config.mount or "kubernetes"
        url = f"/v1/auth/{mount}/login"

        try:
            response = client.post(url, json={"role": self._config.role, "jwt": jwt})
            response.raise_for_status()
            data = response.json()
        except (httpx2.HTTPError, ValueError, RecursionError) as e:
            raise self._login_error("Kubernetes", e) from e
        self._set_token_from_auth(data)

    def _login_error(self, method: str, exc: Exception) -> ProviderError:
        """Classify a failed login: a 4xx other than 429 is a refusal, anything else means the store did not answer.

        Returns AuthenticationError (a ProviderError subclass) when OpenBao answered 400-499, other than
        429, and so refused the credentials. Returns NoAnswerError on a timeout, and a plain ProviderError when it was rate limited
        (429), redirected (3xx), failed with a 5xx, was unreachable, or sent a body that is not JSON.
        Callers raise the result ``from exc``.
        """
        if isinstance(exc, httpx2.HTTPStatusError):
            status = exc.response.status_code
            if 400 <= status < 500 and status != 429:
                return AuthenticationError(self.name, f"{method} login refused: HTTP {status}")
            return ProviderError(self.name, f"{method} login failed: OpenBao returned HTTP {status}")
        if isinstance(exc, httpx2.TimeoutException):
            return NoAnswerError(self.name, f"{method} login failed: no answer within {self._config.timeout_secs}s")
        if isinstance(exc, httpx2.TransportError):
            return ProviderError(self.name, f"{method} login failed: OpenBao unreachable: {exc}")
        return ProviderError(self.name, f"{method} login failed: unreadable response: {exc}")

    def _set_token_from_auth(self, data: Any) -> None:
        """Extract and set token from auth response."""
        auth = _object(_object(data, "login", self.name).get("auth"), "auth", self.name)
        token = auth.get("client_token")
        if not isinstance(token, str) or not token:
            raise AuthenticationError(self.name, "no client_token in auth response")
        expires_at = None
        lease_duration = auth.get("lease_duration", 0)
        if type(lease_duration) is int and lease_duration > 0:
            # A lease past datetime's range is no expiry worth tracking.
            with contextlib.suppress(OverflowError):
                expires_at = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=lease_duration)
        with self._token_lock:
            self._token, self._token_expires_at = token, expires_at

    def _is_token_expired(self) -> bool:
        """Check if token needs renewal."""
        if not self._token_expires_at:
            return False
        # Renew 60 seconds before expiration
        buffer = __import__("datetime").timedelta(seconds=60)
        return datetime.now(UTC) >= (self._token_expires_at - buffer)

    async def get_async(self, path: str, key: str | None = None) -> SecretValue:
        """Get secret from OpenBao/Vault.

        Args:
            path: Vault path (e.g., "secret/data/myapp/config").
            key: Optional key within the secret data.

        Returns:
            SecretValue with secret data.

        Raises:
            SecretNotFoundError: Secret does not exist.
            ProviderError: Vault request failed.
        """
        # Ensure authenticated
        if not self._token or self._is_token_expired():
            await self._authenticate_async()

        client = await self._get_async_client()

        # Normalize path for KV v2
        api_path = self._normalize_kv_path(path)

        try:
            response = await client.get(api_path)

            if response.status_code == 404:
                raise SecretNotFoundError(path, self.name)

            response.raise_for_status()
            data = response.json()

            return self._parse_kv_response(data, path, key)

        except SecretNotFoundError:
            raise
        except httpx2.HTTPStatusError as e:
            if e.response.status_code == 403:
                raise await self._denied_async(e.response, "read", path, "read")
            raise ProviderError(self.name, f"request failed: {e.response.status_code}")
        except httpx2.TimeoutException:
            raise NoAnswerError(self.name, f"no answer within {self._config.timeout_secs}s") from None
        except Exception as e:
            if isinstance(e, (SecretNotFoundError, AuthenticationError, ProviderError)):
                raise
            raise ProviderError(self.name, f"request failed: {e}")

    def get_sync(self, path: str, key: str | None = None) -> SecretValue:
        """Get secret from OpenBao/Vault (sync).

        Args:
            path: Vault path (e.g., "secret/data/myapp/config").
            key: Optional key within the secret data.

        Returns:
            SecretValue with secret data.

        Raises:
            SecretNotFoundError: Secret does not exist.
            ProviderError: Vault request failed.
        """
        # Ensure authenticated
        if not self._token or self._is_token_expired():
            self._authenticate_sync()

        client = self._get_sync_client()

        # Normalize path for KV v2
        api_path = self._normalize_kv_path(path)

        try:
            response = client.get(api_path)

            if response.status_code == 404:
                raise SecretNotFoundError(path, self.name)

            response.raise_for_status()
            data = response.json()

            return self._parse_kv_response(data, path, key)

        except SecretNotFoundError:
            raise
        except httpx2.HTTPStatusError as e:
            if e.response.status_code == 403:
                raise self._denied_sync(e.response, "read", path, "read")
            raise ProviderError(self.name, f"request failed: {e.response.status_code}")
        except httpx2.TimeoutException:
            raise NoAnswerError(self.name, f"no answer within {self._config.timeout_secs}s") from None
        except Exception as e:
            if isinstance(e, (SecretNotFoundError, AuthenticationError, ProviderError)):
                raise
            raise ProviderError(self.name, f"request failed: {e}")

    def canonical_path(self, path: str) -> str:
        """Return the path without ``v1`` and each ``data`` and ``metadata`` under the mount.

        A delete takes ``metadata/`` for the endpoint where a read takes it for the secret's own name, and a
        nested mount hides where the endpoint sits, so every one goes and no spelling is missed.
        """
        mount, *rest = path.lstrip("/").removeprefix("v1/").split("/")
        return "/".join([mount, *(name for name in rest if name not in ("data", "metadata"))])

    def _normalize_kv_path(self, path: str) -> str:
        """Normalize path for KV v2 API.

        Ensures path starts with /v1/ and has /data/ for KV v2.
        """
        # Remove leading slash if present
        path = path.lstrip("/")

        # If already starts with v1/, use as-is
        if path.startswith("v1/"):
            return f"/{path}"

        # For KV v2, insert /data/ after mount point
        # e.g., "secret/myapp/config" -> "/v1/secret/data/myapp/config"
        parts = path.split("/", 1)
        if len(parts) == 2:
            mount, rest = parts
            # Check if 'data' is already in path
            if not rest.startswith("data/"):
                return f"/v1/{mount}/data/{rest}"
        return f"/v1/{path}"

    def _answer(self, response: httpx2.Response) -> dict[str, Any]:
        """The JSON object OpenBao answered with.

        Raises:
            ProviderError: The body is not JSON, nests past the interpreter's
                recursion limit, or is not an object.
        """
        try:
            body = response.json()
        except (ValueError, RecursionError) as e:
            raise ProviderError(self.name, f"the answer is not JSON: {e}") from None
        if not isinstance(body, dict):
            raise ProviderError(self.name, "the answer is not a JSON object")
        return body

    def _parse_kv_response(self, data: dict, path: str, key: str | None) -> SecretValue:
        """Parse KV v2 response into SecretValue."""
        envelope = _object(data.get("data"), "data", self.name)
        secret_data = _object(envelope.get("data"), "data.data", self.name)
        metadata = _object(envelope.get("metadata"), "data.metadata", self.name)

        if not secret_data:
            raise SecretNotFoundError(path, self.name)

        if key is not None and key not in secret_data:
            raise SecretNotFoundError(f"{path}[{key}]", self.name)
        value = secret_data if key is None else secret_data[key]
        # A lone surrogate can't be UTF-8, and json.dumps can run out of stack on
        # nesting that json.loads accepted.
        try:
            result_data = value.encode("utf-8") if isinstance(value, str) else json.dumps(value).encode("utf-8")
        except (UnicodeEncodeError, RecursionError) as e:
            raise ProviderError(self.name, f"unreadable secret at {path}: {type(e).__name__}") from None

        return SecretValue(
            data=result_data,
            fetched_at=datetime.now(UTC),
            version=str(metadata.get("version", "")),
            source=self.name,
        )

    @staticmethod
    def _health_failure(status_code: int) -> str | None:
        """Return why a health answer is not healthy, or None for one that is."""
        # Vault returns 200 for initialized+unsealed, 429/472/473/501/503 for other states
        if status_code in (200, 429):
            return None
        state = _HEALTH_STATES.get(status_code)
        return f"/v1/sys/health answered {status_code}" + (f" ({state})" if state else "")

    async def _probe_async(self) -> str | None:
        client = await self._get_async_client()
        response = await client.get("/v1/sys/health")
        return self._health_failure(response.status_code)

    def _probe_sync(self) -> str | None:
        client = self._get_sync_client()
        response = client.get("/v1/sys/health")
        return self._health_failure(response.status_code)

    async def health_check_async(self) -> bool:
        """Check if Vault is healthy and reachable, logging the reason once when it is not."""
        return await self._health.arun(self._probe_async)

    def health_check_sync(self) -> bool:
        """Check if Vault is healthy and reachable (sync), logging the reason once when it is not."""
        return self._health.run(self._probe_sync)

    async def close(self) -> None:
        """Close HTTP clients."""
        await self._clients.close()
        await run_blocking(self._sync_client.close)

    # --- Helpers for Tier 1+2 ---

    def _normalize_metadata_path(self, path: str) -> str:
        """Normalize a Vault path to its KV v2 metadata endpoint.

        Examples:
            "secret/myapp/config" -> "/v1/secret/metadata/myapp/config"
            "secret/data/myapp"   -> "/v1/secret/metadata/myapp"  (data/ swapped for metadata/)
            "v1/secret/metadata/x" -> "/v1/secret/metadata/x" (already qualified)
        """
        path = path.lstrip("/")
        if path.startswith("v1/"):
            return f"/{path}"
        parts = path.split("/", 1)
        if len(parts) == 2:
            mount, rest = parts
            if rest.startswith("metadata/"):
                return f"/v1/{mount}/{rest}"
            if rest.startswith("data/"):
                return f"/v1/{mount}/metadata/{rest[len('data/') :]}"
            return f"/v1/{mount}/metadata/{rest}"
        return f"/v1/{path}"

    def _normalize_list_path(self, prefix: str) -> str:
        """Normalize a prefix into a KV v2 LIST URL (trailing slash required)."""
        mount, _, rest = prefix.strip("/").partition("/")
        if mount != "v1" and rest in ("", "data", "metadata"):
            return f"/v1/{mount}/metadata/"
        url = self._normalize_metadata_path(prefix)
        if not url.endswith("/"):
            url += "/"
        return url

    @staticmethod
    def _encode_value_for_storage(value: bytes) -> dict[str, str]:
        """Wrap raw bytes for KV v2 storage.

        Stored under key "value" if the value is valid utf-8, else under
        "value_b64" as base64 (allowing arbitrary binary). Round-trips through
        ``get_sync(path, key="value")`` or ``key="value_b64"``.
        """
        try:
            return {"value": value.decode("utf-8")}
        except UnicodeDecodeError:
            return {"value_b64": base64.b64encode(value).decode("ascii")}

    def _permission_hint(self, operation: str) -> str:
        """Standard Vault permission hint."""
        return f"check Vault policy for '{operation}' capability on this path"

    def _refusal(
        self, refused: httpx2.Response, lookup_status: int | None, operation: str, path: str, hint: str
    ) -> ProviderError:
        """Classify a 403 by the token's own lookup, since OpenBao answers 403 for a bad token and a policy denial alike.

        A token that can still read its own lookup was denied by policy: SecretPermissionError. A 401 or
        403 on the lookup means the token is expired or revoked: AuthenticationError, and a login method
        logs in again on the next call. Anything else leaves the cause unknown: a plain ProviderError.
        Only the first is authoritative to the secrets cache. Each has the refused response as an
        ``httpx2.HTTPStatusError`` ``__cause__``, so a caller sees the store answered.
        """
        if lookup_status == 200:
            exc: ProviderError = SecretPermissionError(self.name, operation, path, self._permission_hint(hint))
        elif lookup_status in (401, 403):
            with self._token_lock:
                if self._config.auth_method != "token" and self._token == self._sent_token(refused):
                    self._token = None
            exc = AuthenticationError(self.name, f"{operation} {path} refused: the token is expired or revoked")
        else:
            detail = f"HTTP {lookup_status}" if lookup_status is not None else "no answer"
            exc = ProviderError(self.name, f"{operation} {path} refused, and the token lookup gave {detail}")
        exc.__cause__ = httpx2.HTTPStatusError(f"HTTP {refused.status_code}", request=refused.request, response=refused)
        return exc

    @staticmethod
    def _sent_token(refused: httpx2.Response) -> str:
        """The token a refused request went out with, which a login on another thread may have replaced since."""
        return refused.request.headers.get("X-Vault-Token", "")

    async def _denied_async(self, refused: httpx2.Response, operation: str, path: str, hint: str) -> ProviderError:
        """Return the exception for a 403 on ``operation``, after asking OpenBao whether the token is still valid."""
        client = await self._get_async_client()
        try:
            headers = {"X-Vault-Token": self._sent_token(refused)}
            status: int | None = (await client.get(_LOOKUP_SELF, headers=headers)).status_code
        except httpx2.HTTPError:
            status = None
        return self._refusal(refused, status, operation, path, hint)

    def _denied_sync(self, refused: httpx2.Response, operation: str, path: str, hint: str) -> ProviderError:
        """Return the exception for a 403 on ``operation`` (sync). See ``_denied_async``."""
        try:
            headers = {"X-Vault-Token": self._sent_token(refused)}
            status: int | None = self._get_sync_client().get(_LOOKUP_SELF, headers=headers).status_code
        except httpx2.HTTPError:
            status = None
        return self._refusal(refused, status, operation, path, hint)

    def _list_result(self, response_json: dict, pattern: str | None) -> list[str]:
        """Return the sorted leaf names of a KV v2 LIST answer that match ``pattern``.

        Raises:
            ProviderError: If ``data`` is not an object or ``data.keys`` is not a list of strings.
        """
        keys = _object(response_json.get("data"), "data", self.name).get("keys") or []
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            raise ProviderError(self.name, "the answer's data.keys is not a list of strings")
        results = [k for k in keys if not k.endswith("/")]
        if pattern:
            results = [r for r in results if fnmatch.fnmatch(r, pattern)]
        return sorted(results)

    def _parse_metadata_response(self, response_json: dict, name: str) -> SecretMetadata:
        """Convert a KV v2 GET /metadata/ response into SecretMetadata."""
        data = _object(response_json.get("data"), "data", self.name)
        current_version = data.get("current_version")
        versions = _object(data.get("versions"), "data.versions", self.name)
        return SecretMetadata(
            name=name,
            created_at=_parse_iso_datetime(data.get("created_time")),
            updated_at=_parse_iso_datetime(data.get("updated_time")),
            version=str(current_version) if current_version is not None else None,
            version_count=len(versions) if versions else None,
            tags=self._tags(data),
            source=self.name,
        )

    def _parse_post_response(
        self, response_json: dict, name: str, tags: dict[str, str] | None = None
    ) -> SecretMetadata:
        """Convert a KV v2 POST /data/ response into SecretMetadata.

        POST /data/ returns only the new version's create_time and version
        number; older versions and aggregate metadata are not echoed back.
        """
        data = _object(response_json.get("data"), "data", self.name)
        version = data.get("version")
        created = _parse_iso_datetime(data.get("created_time"))
        return SecretMetadata(
            name=name,
            created_at=created,
            updated_at=created,
            version=str(version) if version is not None else None,
            version_count=version if type(version) is int and version > 0 else None,
            tags=tags or None,
            source=self.name,
        )

    def _tags(self, data: dict) -> dict | None:
        """``data.custom_metadata``, or None when it is missing or empty.

        Raises:
            ProviderError: ``custom_metadata`` is not a JSON object.
        """
        tags = data.get("custom_metadata")
        if tags is None:
            return None
        return _object(tags, "data.custom_metadata", self.name) or None

    @staticmethod
    def _is_cas_conflict(body: dict) -> bool:
        """Detect a KV v2 cas (compare-and-set) conflict in an error body."""
        errors = body.get("errors")
        return isinstance(errors, list) and any("check-and-set parameter" in str(e) for e in errors)

    # --- List ---

    async def list_async(self, filter: SecretFilter | None = None) -> list[str]:
        """List secrets under a prefix. Requires ``filter.prefix`` to identify the mount.

        ``filter.tags`` is ignored -- KV v2 LIST does not filter on custom_metadata
        server-side. ``filter.pattern`` is applied as a client-side fnmatch.
        Sub-paths (keys ending in "/") are excluded from results.
        """
        if not filter or not filter.prefix:
            return []

        if not self._token or self._is_token_expired():
            await self._authenticate_async()

        client = await self._get_async_client()
        url = self._normalize_list_path(filter.prefix)

        try:
            response = await client.request("LIST", url)
        except httpx2.HTTPError as e:
            raise ProviderError(self.name, f"list {filter.prefix} failed: {e}")

        if response.status_code == 404:
            return []
        if response.status_code == 403:
            raise await self._denied_async(response, "list", filter.prefix, "list")
        if response.status_code >= 400:
            raise ProviderError(self.name, f"list {filter.prefix} failed: HTTP {response.status_code}")

        return self._list_result(self._answer(response), filter.pattern)

    def list_sync(self, filter: SecretFilter | None = None) -> list[str]:
        """List secrets under a prefix (sync). See ``list_async``."""
        if not filter or not filter.prefix:
            return []

        if not self._token or self._is_token_expired():
            self._authenticate_sync()

        client = self._get_sync_client()
        url = self._normalize_list_path(filter.prefix)

        try:
            response = client.request("LIST", url)
        except httpx2.HTTPError as e:
            raise ProviderError(self.name, f"list {filter.prefix} failed: {e}")

        if response.status_code == 404:
            return []
        if response.status_code == 403:
            raise self._denied_sync(response, "list", filter.prefix, "list")
        if response.status_code >= 400:
            raise ProviderError(self.name, f"list {filter.prefix} failed: HTTP {response.status_code}")

        return self._list_result(self._answer(response), filter.pattern)

    # --- Metadata ---

    async def get_metadata_async(self, path: str) -> SecretMetadata:
        """Get KV v2 metadata for a secret (no value returned)."""
        if not self._token or self._is_token_expired():
            await self._authenticate_async()
        client = await self._get_async_client()

        try:
            response = await client.get(self._normalize_metadata_path(path))
        except httpx2.HTTPError as e:
            raise ProviderError(self.name, f"get_metadata {path} failed: {e}")

        if response.status_code == 404:
            raise SecretNotFoundError(path, self.name)
        if response.status_code == 403:
            raise await self._denied_async(response, "read", path, "read")
        if response.status_code >= 400:
            raise ProviderError(self.name, f"get_metadata {path} failed: HTTP {response.status_code}")

        return self._parse_metadata_response(self._answer(response), path)

    def get_metadata_sync(self, path: str) -> SecretMetadata:
        """Get KV v2 metadata for a secret (sync)."""
        if not self._token or self._is_token_expired():
            self._authenticate_sync()
        client = self._get_sync_client()

        try:
            response = client.get(self._normalize_metadata_path(path))
        except httpx2.HTTPError as e:
            raise ProviderError(self.name, f"get_metadata {path} failed: {e}")

        if response.status_code == 404:
            raise SecretNotFoundError(path, self.name)
        if response.status_code == 403:
            raise self._denied_sync(response, "read", path, "read")
        if response.status_code >= 400:
            raise ProviderError(self.name, f"get_metadata {path} failed: HTTP {response.status_code}")

        return self._parse_metadata_response(self._answer(response), path)

    # --- Create ---

    async def create_async(self, path: str, value: bytes, tags: dict[str, str] | None = None) -> SecretMetadata:
        """Create a new secret. Fails if it already exists (KV v2 cas=0).

        ``value`` is wrapped as ``{"value": <utf-8>}`` (or ``{"value_b64": ...}``
        for non-utf-8 bytes). ``tags`` are stored as KV v2 ``custom_metadata``
        via a separate POST to the metadata endpoint.
        """
        if not self._token or self._is_token_expired():
            await self._authenticate_async()
        client = await self._get_async_client()

        body = {"data": self._encode_value_for_storage(value), "options": {"cas": 0}}
        try:
            response = await client.post(self._normalize_kv_path(path), json=body)
        except httpx2.HTTPError as e:
            raise ProviderError(self.name, f"create {path} failed: {e}")

        if response.status_code == 403:
            raise await self._denied_async(response, "create", path, "create")
        if response.status_code == 400 and self._is_cas_conflict(self._answer(response)):
            raise SecretAlreadyExistsError(path, self.name)
        if response.status_code >= 400:
            raise ProviderError(self.name, f"create {path} failed: HTTP {response.status_code}")

        metadata = self._parse_post_response(self._answer(response), path, tags)

        if tags:
            md_url = self._normalize_metadata_path(path)
            try:
                md_response = await client.post(md_url, json={"custom_metadata": tags})
            except httpx2.HTTPError as e:
                raise ProviderError(self.name, f"create {path} (tags) failed: {e}")
            if md_response.status_code == 403:
                raise await self._denied_async(md_response, "create", path, "create (custom_metadata)")
            if md_response.status_code >= 400:
                raise ProviderError(self.name, f"create {path} (tags) failed: HTTP {md_response.status_code}")

        return metadata

    def create_sync(self, path: str, value: bytes, tags: dict[str, str] | None = None) -> SecretMetadata:
        """Create a new secret (sync). See ``create_async``."""
        if not self._token or self._is_token_expired():
            self._authenticate_sync()
        client = self._get_sync_client()

        body = {"data": self._encode_value_for_storage(value), "options": {"cas": 0}}
        try:
            response = client.post(self._normalize_kv_path(path), json=body)
        except httpx2.HTTPError as e:
            raise ProviderError(self.name, f"create {path} failed: {e}")

        if response.status_code == 403:
            raise self._denied_sync(response, "create", path, "create")
        if response.status_code == 400 and self._is_cas_conflict(self._answer(response)):
            raise SecretAlreadyExistsError(path, self.name)
        if response.status_code >= 400:
            raise ProviderError(self.name, f"create {path} failed: HTTP {response.status_code}")

        metadata = self._parse_post_response(self._answer(response), path, tags)

        if tags:
            md_url = self._normalize_metadata_path(path)
            try:
                md_response = client.post(md_url, json={"custom_metadata": tags})
            except httpx2.HTTPError as e:
                raise ProviderError(self.name, f"create {path} (tags) failed: {e}")
            if md_response.status_code == 403:
                raise self._denied_sync(md_response, "create", path, "create (custom_metadata)")
            if md_response.status_code >= 400:
                raise ProviderError(self.name, f"create {path} (tags) failed: HTTP {md_response.status_code}")

        return metadata

    # --- Update ---

    async def update_async(self, path: str, value: bytes) -> SecretMetadata:
        """Update an existing secret (creates a new version). Fails if absent.

        The update is a two-step pre-check + POST: first GET /metadata/ to map
        absence cleanly to ``SecretNotFoundError`` (KV v2 has no native
        "must-exist" precondition for write), then POST /data/.
        """
        if not self._token or self._is_token_expired():
            await self._authenticate_async()
        client = await self._get_async_client()

        # Pre-check existence -- maps to SecretNotFoundError if absent.
        await self.get_metadata_async(path)

        body = {"data": self._encode_value_for_storage(value)}
        try:
            response = await client.post(self._normalize_kv_path(path), json=body)
        except httpx2.HTTPError as e:
            raise ProviderError(self.name, f"update {path} failed: {e}")

        if response.status_code == 403:
            raise await self._denied_async(response, "update", path, "update")
        if response.status_code >= 400:
            raise ProviderError(self.name, f"update {path} failed: HTTP {response.status_code}")

        return self._parse_post_response(self._answer(response), path)

    def update_sync(self, path: str, value: bytes) -> SecretMetadata:
        """Update an existing secret (sync). See ``update_async``."""
        if not self._token or self._is_token_expired():
            self._authenticate_sync()
        client = self._get_sync_client()

        self.get_metadata_sync(path)

        body = {"data": self._encode_value_for_storage(value)}
        try:
            response = client.post(self._normalize_kv_path(path), json=body)
        except httpx2.HTTPError as e:
            raise ProviderError(self.name, f"update {path} failed: {e}")

        if response.status_code == 403:
            raise self._denied_sync(response, "update", path, "update")
        if response.status_code >= 400:
            raise ProviderError(self.name, f"update {path} failed: HTTP {response.status_code}")

        return self._parse_post_response(self._answer(response), path)

    # --- Delete ---

    async def delete_async(self, path: str) -> None:
        """Delete a secret entirely (DELETE /metadata/ destroys all versions)."""
        if not self._token or self._is_token_expired():
            await self._authenticate_async()
        client = await self._get_async_client()

        # Pre-check existence so callers see SecretNotFoundError, not silent success.
        await self.get_metadata_async(path)

        url = self._normalize_metadata_path(path)
        try:
            response = await client.delete(url)
        except httpx2.HTTPError as e:
            raise ProviderError(self.name, f"delete {path} failed: {e}")

        if response.status_code == 403:
            raise await self._denied_async(response, "delete", path, "delete")
        if response.status_code not in (200, 204):
            raise ProviderError(self.name, f"delete {path} failed: HTTP {response.status_code}")

    def delete_sync(self, path: str) -> None:
        """Delete a secret entirely (sync)."""
        if not self._token or self._is_token_expired():
            self._authenticate_sync()
        client = self._get_sync_client()

        self.get_metadata_sync(path)

        url = self._normalize_metadata_path(path)
        try:
            response = client.delete(url)
        except httpx2.HTTPError as e:
            raise ProviderError(self.name, f"delete {path} failed: {e}")

        if response.status_code == 403:
            raise self._denied_sync(response, "delete", path, "delete")
        if response.status_code not in (200, 204):
            raise ProviderError(self.name, f"delete {path} failed: HTTP {response.status_code}")

    # --- Versioning ---

    async def get_version_async(self, path: str, version: str, key: str | None = None) -> SecretValue:
        """Fetch a specific version of a secret."""
        if not self._token or self._is_token_expired():
            await self._authenticate_async()
        client = await self._get_async_client()

        url = self._normalize_kv_path(path)
        try:
            response = await client.get(url, params={"version": version})
        except httpx2.HTTPError as e:
            raise ProviderError(self.name, f"get_version {path}@{version} failed: {e}")

        if response.status_code == 404:
            # KV v2 returns 404 for both missing secret and missing version;
            # disambiguate via metadata (cheap second call only on the failure path).
            try:
                await self.get_metadata_async(path)
            except SecretNotFoundError:
                raise SecretNotFoundError(path, self.name)
            raise SecretVersionNotFoundError(path, version, self.name)
        if response.status_code == 403:
            raise await self._denied_async(response, "read", path, "read")
        if response.status_code >= 400:
            raise ProviderError(self.name, f"get_version {path}@{version} failed: HTTP {response.status_code}")

        return self._parse_kv_response(self._answer(response), path, key)

    def get_version_sync(self, path: str, version: str, key: str | None = None) -> SecretValue:
        """Fetch a specific version of a secret (sync)."""
        if not self._token or self._is_token_expired():
            self._authenticate_sync()
        client = self._get_sync_client()

        url = self._normalize_kv_path(path)
        try:
            response = client.get(url, params={"version": version})
        except httpx2.HTTPError as e:
            raise ProviderError(self.name, f"get_version {path}@{version} failed: {e}")

        if response.status_code == 404:
            try:
                self.get_metadata_sync(path)
            except SecretNotFoundError:
                raise SecretNotFoundError(path, self.name)
            raise SecretVersionNotFoundError(path, version, self.name)
        if response.status_code == 403:
            raise self._denied_sync(response, "read", path, "read")
        if response.status_code >= 400:
            raise ProviderError(self.name, f"get_version {path}@{version} failed: HTTP {response.status_code}")

        return self._parse_kv_response(self._answer(response), path, key)

    async def list_versions_async(self, path: str) -> list[SecretMetadata]:
        """List all versions of a secret, newest first."""
        if not self._token or self._is_token_expired():
            await self._authenticate_async()
        client = await self._get_async_client()

        try:
            response = await client.get(self._normalize_metadata_path(path))
        except httpx2.HTTPError as e:
            raise ProviderError(self.name, f"list_versions {path} failed: {e}")

        if response.status_code == 404:
            raise SecretNotFoundError(path, self.name)
        if response.status_code == 403:
            raise await self._denied_async(response, "read", path, "read")
        if response.status_code >= 400:
            raise ProviderError(self.name, f"list_versions {path} failed: HTTP {response.status_code}")

        return self._build_version_list(self._answer(response), path)

    def list_versions_sync(self, path: str) -> list[SecretMetadata]:
        """List all versions of a secret, newest first (sync)."""
        if not self._token or self._is_token_expired():
            self._authenticate_sync()
        client = self._get_sync_client()

        try:
            response = client.get(self._normalize_metadata_path(path))
        except httpx2.HTTPError as e:
            raise ProviderError(self.name, f"list_versions {path} failed: {e}")

        if response.status_code == 404:
            raise SecretNotFoundError(path, self.name)
        if response.status_code == 403:
            raise self._denied_sync(response, "read", path, "read")
        if response.status_code >= 400:
            raise ProviderError(self.name, f"list_versions {path} failed: HTTP {response.status_code}")

        return self._build_version_list(self._answer(response), path)

    def _build_version_list(self, response_json: dict, name: str) -> list[SecretMetadata]:
        """Turn KV v2 ``data.versions`` dict into a newest-first list of SecretMetadata."""
        data = _object(response_json.get("data"), "data", self.name)
        versions = _object(data.get("versions"), "data.versions", self.name)
        tags = self._tags(data)

        items: list[SecretMetadata] = []
        for v_str, value in versions.items():
            try:
                v_int = int(v_str)
            except TypeError, ValueError:
                continue
            v_meta = _object(value, f"data.versions.{v_str}", self.name)
            items.append(
                SecretMetadata(
                    name=name,
                    created_at=_parse_iso_datetime(v_meta.get("created_time")),
                    updated_at=_parse_iso_datetime(v_meta.get("deletion_time"))
                    or _parse_iso_datetime(v_meta.get("created_time")),
                    version=str(v_int),
                    version_count=None,
                    tags=tags,
                    source=self.name,
                )
            )
        items.sort(key=lambda m: int(m.version) if m.version else 0, reverse=True)
        return items


__all__ = ["HTTPX_AVAILABLE", "OpenBaoProvider"]
