"""Abstract base classes for secret providers, and the ``scalo.health.transitions`` health log they share."""

import asyncio
import contextvars
import functools
import hashlib
import inspect
import json
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Coroutine, Mapping
from concurrent.futures import Future
from contextvars import ContextVar
from typing import Any, cast

from scalo.concurrency import run_blocking
from scalo.health.transitions import HealthLog, mask_fault, mask_fault_off_loop
from scalo.secrets.exceptions import OperationNotSupportedError, ProviderError, SecretNotFoundError
from scalo.secrets.types import SecretFilter, SecretMetadata, SecretValue

# scrypt cost: about 16 MiB and tens of milliseconds per credential, paid once per provider instance.
_SCRYPT_N = 2**14
_SCRYPT_R = 8


class NoAnswerError(ProviderError):
    """A provider gave no answer inside its ``timeout_secs``."""


def credential_digest(value: str | bytes | None, salt: bytes) -> str:
    """Return a salted scrypt digest of a credential, or "" for none, to scope a cache entry to it.

    The digest reaches cache file names on disk, so a fast hash would let a low-entropy
    password be guessed offline. scrypt with the cache directory's own salt does not.

    Args:
        value: The credential.
        salt: The cache directory's salt (``DiskCache.salt``).

    Returns:
        32 hex digits, or "" when there is no credential.
    """
    if not value:
        return ""
    raw = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.scrypt(raw, salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=1, dklen=16).hex()


def deadline[F: Callable[..., Any]](method: F) -> F:
    """Bound a provider method, its retries included, to the ``timeout_secs`` of the provider's config.

    A sync call that overruns is left on its thread for the SDK to end, so a sync write never takes this:
    it could change the secret after its caller was told it failed. ``0`` sets no limit.

    Raises:
        NoAnswerError: The method did not return in time.
    """
    if inspect.iscoroutinefunction(method):

        @functools.wraps(method)
        async def run_async(self: Any, *args: Any, **kwargs: Any) -> Any:
            limit = self._config.timeout_secs or None
            try:
                async with asyncio.timeout(limit) as scope:
                    return await method(self, *args, **kwargs)
            except TimeoutError as e:
                if not scope.expired():
                    raise
                # The cancellation carries what a write had done by then.
                notes = getattr(e.__cause__, "__notes__", [])
                raise NoAnswerError(self.name, ": ".join([f"no answer within {limit}s", *notes])) from None

        return cast("F", run_async)

    @functools.wraps(method)
    def run(self: Any, *args: Any, **kwargs: Any) -> Any:
        limit = self._config.timeout_secs
        if not limit:
            return method(self, *args, **kwargs)
        outcome: Future[Any] = Future()
        context = contextvars.copy_context()

        def work() -> None:
            try:
                outcome.set_result(context.run(method, self, *args, **kwargs))
            except BaseException as e:
                outcome.set_exception(e)

        threading.Thread(target=work, name=f"secrets-{self.name}", daemon=True).start()
        try:
            return outcome.result(limit)
        except TimeoutError:
            # The call's own TimeoutError, or one that finished as the wait ran out.
            if outcome.done():
                return outcome.result()
            raise NoAnswerError(self.name, f"no answer within {limit}s") from None

    return cast("F", run)


class LoopClients[C]:
    """One async client for each event loop, because its connections belong to the loop that opened them."""

    def __init__(self, build: Callable[[], C], aclose: Callable[[C], Coroutine[Any, Any, None]]) -> None:
        """Take how to build a client, and how to close one."""
        self._build = build
        self._aclose = aclose
        self._clients: dict[asyncio.AbstractEventLoop, C] = {}

    def get(self) -> C:
        """Return the running loop's client, building it on the loop's first use."""
        loop = asyncio.get_running_loop()
        # A closed loop's client cannot be closed, only let go.
        for dead in [old for old in list(self._clients) if old.is_closed()]:
            self._clients.pop(dead, None)
        client = self._clients.get(loop)
        if client is None:
            client = self._clients[loop] = self._build()
        return client

    def live(self) -> list[C]:
        """Return every client held."""
        return list(self._clients.values())

    async def close(self) -> None:
        """Close the running loop's client, and ask each other running loop to close its own."""
        current = asyncio.get_running_loop()
        for loop in list(self._clients):
            client = self._clients.pop(loop, None)
            if client is None:
                continue
            if loop is current:
                await self._aclose(client)
            elif loop.is_running():
                asyncio.run_coroutine_threadsafe(self._aclose(client), loop)


class SharedClient[C]:
    """One sync client for every thread, built outside the lock so a stuck build holds up no other call or close.

    Attributes:
        held: The client in use, None before the first call and after ``close``.
    """

    def __init__(self, build: Callable[[], C], close: Callable[[C], object]) -> None:
        """Take how to build the client, and how to close it."""
        self._build = build
        self._close = close
        # Reentrant, because a signal handler can ask for the client on the thread holding the lock.
        self._lock = threading.RLock()
        self._closes = 0
        self.held: C | None = None

    def get(self) -> C:
        """Return the client, building it on first use. Threads that race to build one all get the first."""
        with self._lock:
            if self.held is not None:
                return self.held
            closes = self._closes
        built = self._build()
        with self._lock:
            # Closed during the build: the client serves this call alone, and nothing keeps it open after.
            if self._closes != closes:
                return built
            if self.held is None:
                self.held = built
                return built
        self._close(built)
        # Asked for again, because a close meanwhile may have closed the first.
        return self.get()

    def close(self) -> None:
        """Close the client held. The next ``get`` builds another."""
        with self._lock:
            client, self.held = self.held, None
            self._closes += 1
        if client is not None:
            self._close(client)


def json_key(data: bytes | str, path: str, key: str, provider: str) -> bytes:
    """Return ``key`` out of the JSON object a secret at ``path`` holds, as UTF-8 bytes.

    A string value comes back as its text, and any other value as its JSON.

    Raises:
        ProviderError: The secret is not UTF-8, not JSON, nested past the
            interpreter's recursion limit, holds an integer over 4,300 digits, or
            is not a JSON object.
        SecretNotFoundError: The object has no ``key``.
    """
    try:
        parsed = json.loads(data)
    except (ValueError, RecursionError) as e:
        raise ProviderError(provider, f"invalid JSON in {path}: {e}") from None
    if not isinstance(parsed, dict):
        raise ProviderError(provider, f"invalid JSON in {path}: not an object")
    if key not in parsed:
        raise SecretNotFoundError(f"{path}[{key}]", provider)
    value = parsed[key]
    if isinstance(value, str):
        # JSON's \ud800 escape decodes to a lone surrogate, which UTF-8 can't hold.
        try:
            return value.encode("utf-8")
        except UnicodeEncodeError:
            raise ProviderError(provider, f"invalid JSON in {path}[{key}]: not UTF-8 text") from None
    # json.loads can accept a depth that json.dumps then runs out of stack on.
    try:
        return json.dumps(value).encode("utf-8")
    except RecursionError:
        raise ProviderError(provider, f"invalid JSON in {path}[{key}]: nested too deep") from None


ON_GONE: ContextVar[Callable[[str], None] | None] = ContextVar("on_gone", default=None)
"""What a batch read calls with each path the backend says is missing, going or forbidden."""


class SecretProvider(ABC):
    """Abstract base class for secret providers.

    A provider needs ``name`` and ``get_sync``. Any other sync method it leaves out raises
    :class:`OperationNotSupportedError`, and each async method it leaves out runs the sync one on a
    worker thread. The manager calls these from several threads at once.
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Provider name for logging and error messages."""
        ...

    def cache_identity(self, salt: bytes) -> tuple[str, ...]:  # noqa: V107 -- overrides digest credentials with it
        """Name the backend and principal this provider reads as, to key the shared disk cache.

        Two providers that can return different values for one path must differ here.
        A credential appears only as :func:`credential_digest` with ``salt``. The manager
        calls this once per provider.

        Args:
            salt: The cache directory's salt.

        Returns:
            The identity, the provider's name first. Empty, the default, keeps this provider's
            secrets out of the disk cache.
        """
        return ()

    def canonical_path(self, path: str) -> str:
        """Return one spelling for every path that names the same secret, so a change drops them all from the cache.

        Two secrets may share a spelling: each keeps its value, and a change to one costs the other a read.
        """
        return path

    # --- Read ---

    async def get_async(self, path: str, key: str | None = None) -> SecretValue:
        """Fetch secret asynchronously.

        Args:
            path: Secret path (file path, Vault path, or AWS secret ID).
            key: Optional key to extract from JSON secret.

        Returns:
            SecretValue with raw data and metadata.

        Raises:
            SecretNotFoundError: Secret does not exist.
            ProviderError: Provider communication failed.
        """
        return await run_blocking(self.get_sync, path, key)

    @abstractmethod
    def get_sync(self, path: str, key: str | None = None) -> SecretValue:
        """Fetch secret synchronously.

        Same semantics as get_async(). A plug-in whose sources have keys of their own takes each as
        a keyword argument, here and in a ``get_async`` of its own.
        """
        ...

    # --- List ---

    async def list_async(self, filter: SecretFilter | None = None) -> list[str]:
        """List secret names/paths matching filter.

        Args:
            filter: Optional filter (prefix, tags, pattern).
                prefix: server-side on most providers, primary efficient filter.
                tags: server-side on cloud providers, ignored by file-based.
                pattern: client-side fnmatch post-filter on results.

        Returns:
            List of secret names/paths.
        """
        return await run_blocking(self.list_sync, filter)

    def list_sync(self, filter: SecretFilter | None = None) -> list[str]:
        """List secret names/paths matching filter (sync)."""
        raise OperationNotSupportedError(self.name, "list")

    # --- Metadata ---

    async def get_metadata_async(self, path: str) -> SecretMetadata:
        """Get secret metadata without fetching the value.

        Args:
            path: Secret path.

        Returns:
            SecretMetadata with available fields populated.

        Raises:
            SecretNotFoundError: Secret does not exist.
            ProviderError: Provider communication failed.
        """
        return await run_blocking(self.get_metadata_sync, path)

    def get_metadata_sync(self, path: str) -> SecretMetadata:
        """Get secret metadata without fetching the value (sync)."""
        raise OperationNotSupportedError(self.name, "read metadata")

    # --- Create ---

    async def create_async(self, path: str, value: bytes, tags: dict[str, str] | None = None) -> SecretMetadata:
        """Create a new secret.

        Args:
            path: Secret path/name.
            value: Secret value as bytes.
            tags: Optional tags/labels. Ignored by file-based providers.

        Returns:
            SecretMetadata of the created secret.

        Raises:
            SecretAlreadyExistsError: Secret already exists.
            SecretPermissionError: Caller lacks write permission.
            ProviderError: Write failed.
        """
        return await run_blocking(self.create_sync, path, value, tags)

    def create_sync(self, path: str, value: bytes, tags: dict[str, str] | None = None) -> SecretMetadata:
        """Create a new secret (sync)."""
        raise OperationNotSupportedError(self.name, "create")

    # --- Update ---

    async def update_async(self, path: str, value: bytes) -> SecretMetadata:
        """Update an existing secret's value.

        Args:
            path: Secret path/name.
            value: New secret value as bytes.

        Returns:
            SecretMetadata of the updated secret (new version).

        Raises:
            SecretNotFoundError: Secret does not exist.
            SecretPermissionError: Caller lacks write permission.
            ProviderError: Write failed.
        """
        return await run_blocking(self.update_sync, path, value)

    def update_sync(self, path: str, value: bytes) -> SecretMetadata:
        """Update an existing secret's value (sync)."""
        raise OperationNotSupportedError(self.name, "update")

    # --- Delete ---

    async def delete_async(self, path: str) -> None:
        """Delete a secret.

        Args:
            path: Secret path/name.

        Raises:
            SecretNotFoundError: Secret does not exist.
            SecretPermissionError: Caller lacks write permission.
            ProviderError: Delete failed.
        """
        await run_blocking(self.delete_sync, path)

    def delete_sync(self, path: str) -> None:
        """Delete a secret (sync)."""
        raise OperationNotSupportedError(self.name, "delete")

    # --- Health ---

    async def health_check_async(self) -> bool:
        """Check if provider is healthy."""
        return await run_blocking(self.health_check_sync)

    def health_check_sync(self) -> bool:
        """Check if provider is healthy synchronously."""
        raise OperationNotSupportedError(self.name, "check health")

    async def close(self) -> None:  # noqa: B027
        """Release provider resources. Default: no-op."""


async def read_async(provider: SecretProvider, path: str, key: str | None, options: Mapping[str, Any]) -> SecretValue:
    """Read a secret through ``get_async``, with a source's other keys when the provider takes them.

    The inherited ``get_async`` has no parameters for them, so ``get_sync`` gets them on a worker thread.
    """
    if options and type(provider).get_async is SecretProvider.get_async:
        return await run_blocking(functools.partial(provider.get_sync, path, key, **options))
    return await provider.get_async(path, key, **options)


class VersionedProvider(SecretProvider):
    """Extended base class for providers that support versioned secret access, which need the two sync methods too.

    Providers: OpenBao, AWS, GCP, Azure.
    Not implemented by: File, Kubernetes.

    Use isinstance(provider, VersionedProvider) to check capability before
    calling version-specific methods.
    """

    async def get_version_async(self, path: str, version: str, key: str | None = None) -> SecretValue:
        """Fetch a specific version of a secret.

        Args:
            path: Secret path.
            version: Version identifier (provider-specific format).
            key: Optional key to extract from structured secret.

        Returns:
            SecretValue for the requested version.

        Raises:
            SecretVersionNotFoundError: Version does not exist.
            SecretNotFoundError: Secret does not exist.
            ProviderError: Provider communication failed.
        """
        return await run_blocking(self.get_version_sync, path, version, key)

    @abstractmethod
    def get_version_sync(self, path: str, version: str, key: str | None = None) -> SecretValue:
        """Fetch a specific version (sync)."""
        ...

    async def list_versions_async(self, path: str) -> list[SecretMetadata]:
        """List all versions of a secret, newest first.

        Args:
            path: Secret path.

        Returns:
            List of SecretMetadata, one per version.

        Raises:
            SecretNotFoundError: Secret does not exist.
            ProviderError: Provider communication failed.
        """
        return await run_blocking(self.list_versions_sync, path)

    @abstractmethod
    def list_versions_sync(self, path: str) -> list[SecretMetadata]:
        """List all versions (sync)."""
        ...


__all__ = ["HealthLog", "SecretProvider", "VersionedProvider", "mask_fault", "mask_fault_off_loop"]
