# Project:   scalo
# File:      http/client.py
# Purpose:   HTTP client implementations with retries and observability
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""HTTP client implementations with automatic retries, timeouts, and metrics.

Uses Stamina for retries -- exponential backoff with jitter, structlog/Prometheus
auto-detection, and ``stamina.set_testing(...)`` for deterministic test runs.

**Composition with CircuitBreaker** -- when stacking, put the breaker
OUTSIDE the retry context:

    with breaker:
        for attempt in stamina.retry_context(...):
            with attempt:
                response = client.get(url)

That way the retry budget is consumed inside one breaker call, and a
fully-failed retry budget counts as ONE failure to the breaker -- not
N. Reversing the order (retry around breaker) means each rejection
from an OPEN breaker eats a retry slot, which is wasteful and slow.

**Distributed tracing** -- callers can pass ``traceparent=<header>``
to inject a W3C trace-context header on a single request, or wire it
globally via httpx event hooks at construction time (see
``HttpClient.__init__`` extras).

**Retry policy** -- the one scalo-rs's client uses: 408, 429, 500, 502, 503 and
504 retry, ``Retry-After`` is honoured up to the ceiling, and the wait doubles
from 100 ms to 30 s with 20% jitter either side. ``retries`` counts the
retries after the first attempt. On a status that is still failing when the
retries run out, scalo-py raises ``httpx.HTTPStatusError`` where scalo-rs
returns the response.

**Idempotent retries** -- only GET, HEAD, PUT, DELETE and OPTIONS are
replayed by default, because any other request may already have landed. A
request opts in with ``idempotency_key="<uuid>"`` (sent as the
``Idempotency-Key`` header, which services such as Stripe and AWS deduplicate
on) or its own ``Idempotency-Key`` header. A client whose endpoint dedupes,
or whose POST is a read, opts in for every request with
``retry_non_idempotent=True``.
"""

import uuid
from collections.abc import Callable, Sequence
from typing import Any

import httpx
import stamina

from scalo._bools import read_bool
from scalo._retry_after import retry_after_seconds
from scalo.backoff import Backoff
from scalo.crypto import CryptoProfile, TlsException, exception_from_config, ssl_context
from scalo.http.origins import Origins
from scalo.logger import logger

# Default configuration
DEFAULT_TIMEOUT = 30.0  # Solves B113 bandit warnings
DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_RETRIES = 3
MIN_RETRY_INTERVAL = 0.1
MAX_RETRY_INTERVAL = 30.0

_RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "PUT", "DELETE", "OPTIONS"})


def _apply_crypto_posture(
    client_kwargs: dict[str, Any],
    crypto_profile: CryptoProfile | None,
    cafile: str | None,
    capath: str | None,
    tls_exception: TlsException | None,
    base_url: str | None,
) -> None:
    """Bake the scalo crypto TLS posture into httpx kwargs as ``verify``.

    Every scalo HTTP client inherits its profile's posture (TLS 1.3, AES-256-GCM,
    post-quantum key exchange first, verified certificates) with no per-call
    config, widened by ``tls_exception``. Skipped when the caller passes its own
    context as ``verify=`` or opts out with ``crypto_profile=None`` (plain httpx
    defaults).

    Raises:
        ValueError: ``verify=False``, because certificate verification is always on, an
            exception the profile refuses, or ``tls_exception`` with ``verify=`` or ``crypto_profile=None``.
    """
    if client_kwargs.get("verify") is False:
        raise ValueError(
            "HttpClient verify=False: certificate verification is always on, so pass cafile= for a private CA"
        )
    if tls_exception is not None and (crypto_profile is None or "verify" in client_kwargs):
        raise ValueError(
            f"HttpClient tls_exception `{tls_exception.name}` widens scalo's TLS context, so it can't go with "
            "verify= or crypto_profile=None"
        )
    if crypto_profile is not None and "verify" not in client_kwargs:
        client_kwargs["verify"] = ssl_context(
            crypto_profile, cafile=cafile, capath=capath, exception=tls_exception, connection=base_url
        )


def _bind_origins(
    client_kwargs: dict[str, Any],
    origins: Sequence[str] | None,
    tls_exception: TlsException | None,
    *,
    asynchronous: bool,
) -> None:
    """Hook the ``origins`` check in front of every request and redirect the client sends.

    Raises:
        ValueError: ``tls_exception`` without ``origins``, or an origin that isn't an http or https URL.
    """
    if tls_exception is not None and not origins:
        raise ValueError(
            f"tls.exception `{tls_exception.name}` needs `origins`, the URLs this client reaches, so the exception "
            "widens no other host's handshake"
        )
    if not origins:
        return
    bound = Origins(origins)
    hooks = dict(client_kwargs.get("event_hooks") or {})
    hooks["request"] = [bound.check_async if asynchronous else bound.check, *hooks.get("request", [])]
    client_kwargs["event_hooks"] = hooks


def _describe(error: httpx.HTTPError) -> str:
    """Name an HTTP error by class, and status where there is one, because its own repr carries the request URL."""
    name = type(error).__name__
    if isinstance(error, httpx.HTTPStatusError):
        return f"{name}(status={error.response.status_code})"
    return name


class _RetriedHTTPError(Exception):
    """Carries an httpx error through stamina, so retry instrumentation logs only ``_describe`` of it.

    stamina's logging and structlog hooks record ``repr(caused_by)``, and an httpx
    error's repr includes the request URL, which can hold user ids. The client
    unwraps this before returning, so callers only ever see the httpx error.

    Attributes:
        error: The httpx error being retried.
    """

    def __init__(self, error: httpx.HTTPError) -> None:
        """Wrap ``error``, with the class-and-status description as the message."""
        super().__init__(_describe(error))
        self.error = error

    def __repr__(self) -> str:
        """Return the class-and-status description, never the URL."""
        return _describe(self.error)


def _is_retryable(exc: BaseException) -> bool:
    """Retry on transport errors and a 408, 429, 500, 502, 503 or 504, never on a request httpx refused to send."""
    if isinstance(exc, _RetriedHTTPError):
        exc = exc.error
    # httpx refused to send the request, for a header value holding a line break or a URL with no http scheme, so every attempt fails the same way.
    if isinstance(exc, (httpx.LocalProtocolError, httpx.UnsupportedProtocol)):
        return False
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _RETRY_STATUSES
    return False


def _retry_after(response: httpx.Response) -> float | None:
    """Return the wait a ``Retry-After`` header asks for, in seconds, or None without a readable one."""
    return retry_after_seconds(response.headers.get("retry-after", ""))


def _backoff(replayable: bool, min_wait: float, max_wait: float) -> Callable[[BaseException], bool | float]:
    """Return a stamina hook giving each retry's wait: the server's ``Retry-After``, else a jittered doubling."""
    failures = 0
    schedule = Backoff(min(min_wait, max_wait), max_wait)

    def hook(exc: BaseException) -> bool | float:
        nonlocal failures
        if not replayable or not _is_retryable(exc):
            return False
        failures += 1
        error = exc.error if isinstance(exc, _RetriedHTTPError) else exc
        hint = _retry_after(error.response) if isinstance(error, httpx.HTTPStatusError) else None
        return schedule.next_delay(failures, retry_after=hint)

    return hook


def _replayable(method: str, kwargs: dict[str, Any], retry_non_idempotent: bool, client_headers: httpx.Headers) -> bool:
    """Return True when resending the request cannot apply it twice."""
    if retry_non_idempotent or method.upper() in _IDEMPOTENT_METHODS:
        return True
    # A key set on the client is sent with every request, so it counts as much as a per-request one.
    return "idempotency-key" in client_headers or "idempotency-key" in httpx.Headers(kwargs.get("headers"))


def _apply_request_headers(
    kwargs: dict[str, Any],
    traceparent: str | None,
    idempotency_key: str | None,
) -> None:
    """Inject W3C traceparent + Idempotency-Key headers if provided."""
    if traceparent is None and idempotency_key is None:
        return
    # httpx.Headers replaces a name whatever its case, where a dict would send both spellings.
    headers = httpx.Headers(kwargs.get("headers"))
    if traceparent is not None:
        headers["traceparent"] = traceparent
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    kwargs["headers"] = headers


def _cascade_kwargs() -> dict[str, Any]:
    """Return client arguments from the cascade's ``http_client`` section, under scalo-rs's key names."""
    from scalo.config import settings

    section = settings.get("http_client") or {}
    kwargs: dict[str, Any] = {}
    seconds = {"timeout_secs": "timeout", "connect_timeout_secs": "connect_timeout"}
    millis = {"min_retry_interval_ms": "min_retry_interval", "max_retry_interval_ms": "max_retry_interval"}
    for key, name in seconds.items():
        if section.get(key) is not None:
            kwargs[name] = float(section[key])
    for key, name in millis.items():
        if section.get(key) is not None:
            kwargs[name] = float(section[key]) / 1000
    if section.get("max_retries") is not None:
        kwargs["retries"] = int(section["max_retries"])
    if section.get("retry_non_idempotent") is not None:
        kwargs["retry_non_idempotent"] = read_bool(section["retry_non_idempotent"], "http_client.retry_non_idempotent")
    if section.get("user_agent"):
        kwargs["headers"] = {"User-Agent": str(section["user_agent"])}
    if section.get("origins"):
        origins = section["origins"]
        if isinstance(origins, str):
            # A string of separators alone stays whole, so it fails the load rather than lifting the limit.
            origins = [part.strip() for part in origins.split(",") if part.strip()] or [origins]
        kwargs["origins"] = [str(url) for url in origins]
    tls = section.get("tls") or {}
    if tls.get("profile") is not None:
        kwargs["crypto_profile"] = CryptoProfile.parse(str(tls["profile"]))
    if tls.get("exception") is not None:
        kwargs["tls_exception"] = exception_from_config(tls["exception"])
    return kwargs


def new_idempotency_key() -> str:
    """Generate a random Idempotency-Key (UUIDv4) suitable for POST/PATCH retry safety."""
    return str(uuid.uuid4())


class HttpClient:
    """Synchronous HTTP client with retries, timeouts, and observability.

    Features:
        - Default 30s timeout (configurable)
        - Automatic retries with exponential backoff via Stamina
        - Prometheus metrics auto-detected by Stamina
        - structlog integration auto-detected by Stamina

    Usage:
        >>> client = HttpClient(base_url="https://api.example.com")
        >>> response = client.get("/users/123")
        >>> data = response.json()

        >>> # With custom settings
        >>> client = HttpClient(timeout=60.0, retries=5)
        >>> response = client.post("/data", json={"key": "value"})

    Testing:
        >>> import stamina
        >>> stamina.set_testing(True)  # Disables retries in tests
    """

    def __init__(
        self,
        base_url: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        retries: int = DEFAULT_RETRIES,
        *,
        crypto_profile: CryptoProfile | None = CryptoProfile.DEFAULT,
        cafile: str | None = None,
        capath: str | None = None,
        tls_exception: TlsException | None = None,
        origins: Sequence[str] | None = None,
        retry_non_idempotent: bool = False,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        min_retry_interval: float = MIN_RETRY_INTERVAL,
        max_retry_interval: float = MAX_RETRY_INTERVAL,
        **client_kwargs: Any,
    ) -> None:
        """Initialise HTTP client.

        Args:
            base_url: Base URL for all requests (optional)
            timeout: Request timeout in seconds (default: 30.0)
            retries: Retries after the first attempt (default: 3, so 4 attempts)
            crypto_profile: TLS posture to bake in (default cnsa2). ``None`` opts out (plain httpx
                defaults). See :func:`scalo.crypto.ssl_context`.
            cafile: PEM CA file for verifying an internal-CA peer (optional).
            capath: OpenSSL CA directory (optional).
            tls_exception: What the peer needs beyond the profile, such as ``public_pki`` for a
                public CA chain (optional). See :class:`scalo.crypto.TlsException`.
            origins: The origins the client reaches, as URLs such as ``https://api.example.com``. A
                request or redirect to any other raises :class:`scalo.http.OriginError` unsent. Required
                with ``tls_exception``. None reaches any origin.
            retry_non_idempotent: Retry POST and PATCH without an idempotency key. Only for
                endpoints that dedupe, or a POST that only reads.
            connect_timeout: Seconds to wait for a connection (default: 10.0).
            min_retry_interval: First retry's wait in seconds, doubled each retry (default: 0.1).
            max_retry_interval: Longest wait between retries in seconds, ``Retry-After`` included (default: 30.0).
            **client_kwargs: Additional arguments passed to httpx.Client. A
                ``verify=`` context replaces the posture. ``verify=False`` raises
                ``ValueError``.
        """
        self._timeout = timeout
        self._retries = retries
        self._retry_non_idempotent = retry_non_idempotent
        self._min_retry_interval = min_retry_interval
        self._max_retry_interval = max_retry_interval
        _apply_crypto_posture(client_kwargs, crypto_profile, cafile, capath, tls_exception, base_url)
        _bind_origins(client_kwargs, origins, tls_exception, asynchronous=False)
        self._client = httpx.Client(
            base_url=base_url or "",
            timeout=httpx.Timeout(timeout, connect=connect_timeout),
            **client_kwargs,
        )
        logger.debug(
            "HTTP client initialised",
            base_url=base_url,
            timeout=timeout,
            retries=retries,
        )

    @classmethod
    def from_cascade(cls, base_url: str | None = None, **kwargs: Any) -> HttpClient:
        """Build a client from the cascade's ``http_client`` section, ``kwargs`` winning over it.

        Keys, as scalo-rs reads them: ``timeout_secs`` (30), ``connect_timeout_secs`` (10),
        ``max_retries`` (3), ``min_retry_interval_ms`` (100), ``max_retry_interval_ms`` (30000),
        ``retry_non_idempotent`` (false), ``user_agent``, ``origins``, and ``tls.profile`` and ``tls.exception``.

        Raises:
            ValueError: An unknown ``tls.profile``, a malformed ``tls.exception``, or one without ``origins``.
        """
        return cls(base_url, **(_cascade_kwargs() | kwargs))

    def __enter__(self) -> HttpClient:
        """Context manager entry."""
        return self

    def __exit__(self, *args: Any) -> None:
        """Context manager exit - close client."""
        self.close()

    def close(self) -> None:
        """Close the HTTP client and release resources."""
        self._client.close()

    def _request(
        self,
        method: str,
        url: str,
        *,
        traceparent: str | None = None,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Execute HTTP request with stamina-driven retries.

        Retries on transport errors and a 408, 429, 500, 502, 503 or 504, as the
        module docstring sets out. Any other status surfaces at once. A method
        other than GET, HEAD, PUT, DELETE or OPTIONS is sent once unless the
        request carries an idempotency key or the client was built with
        ``retry_non_idempotent=True``.

        Args:
            method: HTTP method (GET, POST, etc.)
            url: Request URL (absolute or relative to base_url)
            traceparent: Optional W3C trace-context header (e.g. propagated
                from an OTel current span via TraceContextTextMapPropagator).
                When set, the SAME traceparent goes on every retry.
            idempotency_key: Optional Idempotency-Key header value for
                retry-safe POST/PATCH. Use :func:`new_idempotency_key` to
                generate one. The same key is sent on every retry, so
                downstream services that honour the pattern deduplicate.
            **kwargs: Additional arguments passed to httpx request

        Returns:
            httpx.Response object

        Raises:
            httpx.HTTPError: On non-retryable errors or after retries exhausted
        """
        _apply_request_headers(kwargs, traceparent, idempotency_key)
        retry_on = _backoff(
            _replayable(method, kwargs, self._retry_non_idempotent, self._client.headers),
            self._min_retry_interval,
            self._max_retry_interval,
        )
        try:
            for attempt in stamina.retry_context(
                on=retry_on,
                attempts=self._retries + 1,
                timeout=None,
            ):
                with attempt:
                    try:
                        response = self._client.request(method, url, **kwargs)
                        response.raise_for_status()
                    except httpx.HTTPError as e:
                        raise _RetriedHTTPError(e) from e
                    return response
        except _RetriedHTTPError as retried:
            # Re-raised from its own cause: callers read the socket error under it to say why a call got no answer.
            raise retried.error from retried.error.__cause__
        # Unreachable: stamina.retry_context always raises on exhaustion
        raise RuntimeError("retry context exhausted without raising")  # pragma: no cover

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        """Send GET request.

        Args:
            url: Request URL
            **kwargs: Additional arguments (params, headers, etc.)

        Returns:
            httpx.Response object
        """
        return self._request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        """Send POST request.

        Args:
            url: Request URL
            **kwargs: Additional arguments (json, data, headers, etc.)

        Returns:
            httpx.Response object
        """
        return self._request("POST", url, **kwargs)

    def put(self, url: str, **kwargs: Any) -> httpx.Response:
        """Send PUT request.

        Args:
            url: Request URL
            **kwargs: Additional arguments (json, data, headers, etc.)

        Returns:
            httpx.Response object
        """
        return self._request("PUT", url, **kwargs)

    def patch(self, url: str, **kwargs: Any) -> httpx.Response:
        """Send PATCH request.

        Args:
            url: Request URL
            **kwargs: Additional arguments (json, data, headers, etc.)

        Returns:
            httpx.Response object
        """
        return self._request("PATCH", url, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> httpx.Response:
        """Send DELETE request.

        Args:
            url: Request URL
            **kwargs: Additional arguments (headers, etc.)

        Returns:
            httpx.Response object
        """
        return self._request("DELETE", url, **kwargs)

    def head(self, url: str, **kwargs: Any) -> httpx.Response:
        """Send HEAD request.

        Args:
            url: Request URL
            **kwargs: Additional arguments (headers, etc.)

        Returns:
            httpx.Response object
        """
        return self._request("HEAD", url, **kwargs)

    def options(self, url: str, **kwargs: Any) -> httpx.Response:
        """Send OPTIONS request.

        Args:
            url: Request URL
            **kwargs: Additional arguments (headers, etc.)

        Returns:
            httpx.Response object
        """
        return self._request("OPTIONS", url, **kwargs)


class AsyncHttpClient:
    """Asynchronous HTTP client with retries, timeouts, and observability.

    Features:
        - Default 30s timeout (configurable)
        - Automatic retries with exponential backoff via Stamina
        - Prometheus metrics auto-detected by Stamina
        - structlog integration auto-detected by Stamina

    Usage:
        >>> async with AsyncHttpClient(base_url="https://api.example.com") as client:
        ...     response = await client.get("/users/123")
        ...     data = response.json()

        >>> # Or manage lifecycle manually
        >>> client = AsyncHttpClient()
        >>> try:
        ...     response = await client.get("https://api.example.com/users")
        ... finally:
        ...     await client.aclose()

    Testing:
        >>> import stamina
        >>> stamina.set_testing(True)  # Disables retries in tests
    """

    def __init__(
        self,
        base_url: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        retries: int = DEFAULT_RETRIES,
        *,
        crypto_profile: CryptoProfile | None = CryptoProfile.DEFAULT,
        cafile: str | None = None,
        capath: str | None = None,
        tls_exception: TlsException | None = None,
        origins: Sequence[str] | None = None,
        retry_non_idempotent: bool = False,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        min_retry_interval: float = MIN_RETRY_INTERVAL,
        max_retry_interval: float = MAX_RETRY_INTERVAL,
        **client_kwargs: Any,
    ) -> None:
        """Initialise async HTTP client.

        Args:
            base_url: Base URL for all requests (optional)
            timeout: Request timeout in seconds (default: 30.0)
            retries: Retries after the first attempt (default: 3, so 4 attempts)
            crypto_profile: TLS posture to bake in (default cnsa2). ``None`` opts out (plain httpx
                defaults). See :func:`scalo.crypto.ssl_context`.
            cafile: PEM CA file for verifying an internal-CA peer (optional).
            capath: OpenSSL CA directory (optional).
            tls_exception: What the peer needs beyond the profile, such as ``public_pki`` for a
                public CA chain (optional). See :class:`scalo.crypto.TlsException`.
            origins: The origins the client reaches, as URLs such as ``https://api.example.com``. A
                request or redirect to any other raises :class:`scalo.http.OriginError` unsent. Required
                with ``tls_exception``. None reaches any origin.
            retry_non_idempotent: Retry POST and PATCH without an idempotency key. Only for
                endpoints that dedupe, or a POST that only reads.
            connect_timeout: Seconds to wait for a connection (default: 10.0).
            min_retry_interval: First retry's wait in seconds, doubled each retry (default: 0.1).
            max_retry_interval: Longest wait between retries in seconds, ``Retry-After`` included (default: 30.0).
            **client_kwargs: Additional arguments passed to httpx.AsyncClient. A
                ``verify=`` context replaces the posture. ``verify=False`` raises
                ``ValueError``.
        """
        self._timeout = timeout
        self._retries = retries
        self._retry_non_idempotent = retry_non_idempotent
        self._min_retry_interval = min_retry_interval
        self._max_retry_interval = max_retry_interval
        _apply_crypto_posture(client_kwargs, crypto_profile, cafile, capath, tls_exception, base_url)
        _bind_origins(client_kwargs, origins, tls_exception, asynchronous=True)
        self._client = httpx.AsyncClient(
            base_url=base_url or "",
            timeout=httpx.Timeout(timeout, connect=connect_timeout),
            **client_kwargs,
        )
        logger.debug(
            "Async HTTP client initialised",
            base_url=base_url,
            timeout=timeout,
            retries=retries,
        )

    @classmethod
    def from_cascade(cls, base_url: str | None = None, **kwargs: Any) -> AsyncHttpClient:
        """Build a client from the cascade's ``http_client`` section, ``kwargs`` winning over it.

        See :meth:`HttpClient.from_cascade` for the keys.
        """
        return cls(base_url, **(_cascade_kwargs() | kwargs))

    async def __aenter__(self) -> AsyncHttpClient:
        """Async context manager entry."""
        return self

    async def __aexit__(self, *args: Any) -> None:
        """Async context manager exit - close client."""
        await self.aclose()

    async def aclose(self) -> None:
        """Close the async HTTP client and release resources."""
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        url: str,
        *,
        traceparent: str | None = None,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Execute async HTTP request with stamina-driven retries.

        See ``HttpClient._request`` for retry policy + traceparent /
        idempotency_key semantics.
        """
        _apply_request_headers(kwargs, traceparent, idempotency_key)
        retry_on = _backoff(
            _replayable(method, kwargs, self._retry_non_idempotent, self._client.headers),
            self._min_retry_interval,
            self._max_retry_interval,
        )
        try:
            async for attempt in stamina.retry_context(
                on=retry_on,
                attempts=self._retries + 1,
                timeout=None,
            ):
                with attempt:
                    try:
                        response = await self._client.request(method, url, **kwargs)
                        response.raise_for_status()
                    except httpx.HTTPError as e:
                        raise _RetriedHTTPError(e) from e
                    return response
        except _RetriedHTTPError as retried:
            # Re-raised from its own cause: callers read the socket error under it to say why a call got no answer.
            raise retried.error from retried.error.__cause__
        raise RuntimeError("retry context exhausted without raising")  # pragma: no cover

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        """Send async GET request.

        Args:
            url: Request URL
            **kwargs: Additional arguments (params, headers, etc.)

        Returns:
            httpx.Response object
        """
        return await self._request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        """Send async POST request.

        Args:
            url: Request URL
            **kwargs: Additional arguments (json, data, headers, etc.)

        Returns:
            httpx.Response object
        """
        return await self._request("POST", url, **kwargs)

    async def put(self, url: str, **kwargs: Any) -> httpx.Response:
        """Send async PUT request.

        Args:
            url: Request URL
            **kwargs: Additional arguments (json, data, headers, etc.)

        Returns:
            httpx.Response object
        """
        return await self._request("PUT", url, **kwargs)

    async def patch(self, url: str, **kwargs: Any) -> httpx.Response:
        """Send async PATCH request.

        Args:
            url: Request URL
            **kwargs: Additional arguments (json, data, headers, etc.)

        Returns:
            httpx.Response object
        """
        return await self._request("PATCH", url, **kwargs)

    async def delete(self, url: str, **kwargs: Any) -> httpx.Response:
        """Send async DELETE request.

        Args:
            url: Request URL
            **kwargs: Additional arguments (headers, etc.)

        Returns:
            httpx.Response object
        """
        return await self._request("DELETE", url, **kwargs)

    async def head(self, url: str, **kwargs: Any) -> httpx.Response:
        """Send async HEAD request.

        Args:
            url: Request URL
            **kwargs: Additional arguments (headers, etc.)

        Returns:
            httpx.Response object
        """
        return await self._request("HEAD", url, **kwargs)

    async def options(self, url: str, **kwargs: Any) -> httpx.Response:
        """Send async OPTIONS request.

        Args:
            url: Request URL
            **kwargs: Additional arguments (headers, etc.)

        Returns:
            httpx.Response object
        """
        return await self._request("OPTIONS", url, **kwargs)
