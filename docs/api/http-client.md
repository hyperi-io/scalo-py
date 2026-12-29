# HTTP client

Sync and async HTTP clients built on `httpx2`, with `stamina`-driven retries (exponential backoff + jitter) and a 30 s default timeout. stamina's default retry hooks log and count each retry (see [Observability](#observability)). Use it in place of ad-hoc `requests` or `httpx2` calls.

```bash
pip install scalo[http]
```

```python
from scalo.http import HttpClient

client = HttpClient(base_url="https://api.example.com")
response = client.get("/users/123")
data = response.json()
```

- Default 30 s timeout silences Bandit B113 and stops hung connections from holding a worker forever.
- Stamina retries transport errors and a 408, 429, 500, 502, 503 or 504, honouring `Retry-After`, with the same set and schedule as scalo-rs's client. Any other status surfaces at once.
- A retry is logged and counted by stamina's default hooks, which name the error by class and status only, never the request URL.
- `stamina.set_testing(True, attempts=4)` disables backoff in tests and keeps retries. Plain `set_testing(True)` caps every call at 1 attempt.

## Sync vs async

Pick by call site:

```python
# Sync -- startup probes, CLI tools, CI checks
from scalo.http import HttpClient

with HttpClient(base_url="https://api.example.com") as client:
    r = client.get("/health")
    assert r.status_code == 200

# Async -- anything running inside an asyncio loop
from scalo.http import AsyncHttpClient

async with AsyncHttpClient(base_url="https://api.example.com") as client:
    r = await client.get("/users/123")
```

Both expose the same surface: `get`, `post`, `put`, `patch`, `delete`,
`head`, `options`. All return `httpx2.Response`.

## Retry policy

The policy is scalo-rs's, so a Python and a Rust service treat a struggling dependency the same way.

The policy, setting by setting:

- Attempts -- 4: the first, then `retries=3`
- Wait -- `Retry-After` when the response sends one, capped at `max_retry_interval`. Else 100 ms doubling each retry, 20% jitter either side, capped at 30 s (`min_retry_interval`, `max_retry_interval`)
- Retry on -- `httpx2.TransportError` other than `httpx2.LocalProtocolError` and `httpx2.UnsupportedProtocol`, and 408, 429, 500, 502, 503, 504
- Never retry on -- any other status, `httpx2.LocalProtocolError`, `httpx2.UnsupportedProtocol`
- Methods retried -- GET, HEAD, PUT, DELETE and OPTIONS. Any other method only with an idempotency key, or `retry_non_idempotent=True` on the client
- Timeouts -- 30 s a request (`timeout`), 10 s to connect (`connect_timeout`)

Both protocol errors mean httpx2 refused to send the request, so they are raised at once. `httpx2.LocalProtocolError` comes from a header value holding a line break, and `httpx2.UnsupportedProtocol` from a URL with no `http://` or `https://` scheme. The `LocalProtocolError` message quotes the refused header value, which can be a credential. scalo's logger masks that value whatever its auth scheme (see [Layer 2](../core-pillars/scrubbing-layers.md#layer-2-field-name-regex)), and any other log path needs to log the class rather than the text.

One difference from scalo-rs stays: when the retries run out on a failing status, scalo-py raises `httpx2.HTTPStatusError`, and scalo-rs hands back the last response.

`from_cascade()` builds either client from the cascade's `http_client` section, with scalo-rs's key names: `timeout_secs`, `connect_timeout_secs`, `max_retries`, `min_retry_interval_ms`, `max_retry_interval_ms`, `retry_non_idempotent` and `user_agent`. scalo-py also reads `max_response_bytes`. Arguments passed to it win.

Override via constructor:

```python
client = HttpClient(timeout=60.0, retries=5, base_url="https://slow.api")
```

`response.raise_for_status()` runs before each retry decision: a status outside the retry set, and a 3xx when redirects are not followed, escape immediately.

POST, PATCH and any other method outside the list are sent once by default. A request that timed out or came back 5xx may have been applied, and a resend would apply it twice. A request opts in with `idempotency_key=` (or its `Idempotency-Key` header), which a deduplicating service such as Stripe or AWS honours. A client whose endpoint dedupes, or whose POST only reads, opts in for every request:

```python
client = HttpClient(base_url="https://query.internal", retry_non_idempotent=True)
```

scalo-rs makes the same split with `retry_non_idempotent` in its HTTP client config.

### Response size limit

`max_response_bytes` (100 MiB) is the largest body a client reads, counted once unpacked. A larger one raises `scalo.http.ResponseTooLargeError` and isn't retried, at once where `Content-Length` already says so. 0 sets no limit. Redirects and an `auth=` login's own requests count too. With a limit set, an `event_hooks` response hook runs once the body is read, so it uses `response.content`.

## Passing through to httpx2, and closing

Extra kwargs on the constructor flow into `httpx2.Client(...)`:

```python
client = HttpClient(
    base_url="https://api.example.com",
    headers={"User-Agent": "my-service/1.0"},
    cafile="/etc/ssl/ca-bundle.pem",
    follow_redirects=True,
    auth=("user", "pass"),
)
```

Extra kwargs on each call flow into `httpx2.Client.request(...)` (or `httpx2.AsyncClient.request(...)`):

```python
client.post("/data", json={"k": "v"}, headers={"X-Trace-Id": trace_id})
client.get("/search", params={"q": "term", "limit": 10})
```

## TLS

Both clients build their TLS context with `scalo.crypto.ssl_context` and a TLS profile. The default is `CryptoProfile.CNSA2`, and `crypto_profile=` takes `CryptoProfile.CNSA2_STRICT` or `CryptoProfile.PUBLIC_WEB` (the string names go in `http_client.tls.profile` for `from_cascade()`). `cnsa2` is TLS 1.3 on AES-256-GCM with ML-KEM-1024 or P-384 and a P-384 or ML-DSA-87 chain, and the peer's certificate and hostname are verified. `PUBLIC_WEB` reaches any public site, adding TLS 1.2, AES-128-GCM, X25519, P-256 and RSA or ECDSA chains after `cnsa2`.

Any other peer outside `cnsa2` needs `tls_exception=TlsException(...)`, or `http_client.tls.exception` for `from_cascade()`, which reads `http_client.tls.profile` too. `cafile=` or `capath=` trusts that CA in place of the system store, and `crypto_profile=None` falls back to plain httpx2 defaults. A `verify=` `ssl.SSLContext` replaces the scalo context outright and drops the TLS profile. `verify=False` raises `ValueError`. The profiles, hybrid groups included, are in [crypto.md](crypto.md).

`origins=["https://api.example.com"]`, or `http_client.origins` (a list, or one comma-separated string), lists the scheme, host and port the client reaches. A request or redirect to any other origin raises `scalo.http.OriginError`, an `httpx2.RequestError`, before it connects, and is never retried. A `tls_exception` needs `origins`, so the widened handshake reaches only those hosts, and the client raises `ValueError` without them. None means any origin. A `base_url` is not taken as one, as scalo-rs's client has none.

Always close the client -- its connection pool lives until you do. The pool takes httpx2's default limits (100 connections, 20 kept alive), and `limits=httpx2.Limits(...)` passes through to change them.

```python
# Context manager (preferred)
with HttpClient() as client:
    ...

async with AsyncHttpClient() as client:
    ...

# Manual
client = HttpClient()
try:
    ...
finally:
    client.close()      # sync
    await client.aclose()  # async
```

## Caller-chosen URLs

A URL taken from a request, such as a webhook or a feed, decides where the service connects. `scalo.outbound.confine_outbound_url(url, field, allowed_hosts=...)` takes http and https only. It refuses a host that names or resolves to a loopback, link-local, unspecified, multicast or reserved address, the cloud metadata endpoint included, or to an IPv6 metadata address (`fd00:ec2::254`, `fd20:ce::254`), and passes any other private one. It refuses a host holding a percent sign, which urllib and requests decode before they connect. It raises `BlockedUrlError`, whose `code` is `bad_url_scheme`, `bad_url`, `host_blocked` or `host_not_allowed`, and `install_problem_handlers` answers it with a 422. It resolves the name, so run it off the event loop. DNS can still change between the check and the connect, so pair it with `origins=` on the client.

## The Kubernetes API from a pod

`scalo.http.kubernetes.in_cluster_client()` returns an `httpx2.Client` for the Kubernetes API, or None off a cluster or with no service account token mounted. It reads the token on every request, because the kubelet rotates it, and checks the API server against the service account's `ca.crt` on the cnsa2 profile, widened by `tls_exception=`. `api_server_url()` and `read_service_account_token()` are the pieces the Kubernetes secrets provider uses too.

## Observability

scalo-py adds no retry hooks. stamina enables its defaults whatever the app does: a `stamina.retry_scheduled` warning on the `stamina` logger (through structlog instead when structlog is installed), and a Prometheus retry counter when `prometheus_client` is importable. Call `stamina.instrumentation.set_on_retry_hooks` to change them.

The error those hooks record is identified by class, plus the status for an `HTTPStatusError`: `HTTPStatusError(status=503)` or `ConnectError`. An httpx2 error's repr has the request URL, which can hold user ids, so it never reaches them. The Prometheus counter's `error_type` label for these retries is `scalo.http.client._RetriedHTTPError`. The caller still receives the original httpx2 exception.

For request-level metrics (latency histograms, status-code counters)
wire the HTTP middleware from
[`core-pillars/metrics.md`](../core-pillars/metrics.md).

## Testing

```python
import stamina

def test_my_service():
    stamina.set_testing(True, attempts=4)  # No backoff. Omit attempts= to cap at 1 attempt
    ...
```

Single global flag, no per-client wiring. Use `httpx2`'s `MockTransport` for fully offline tests:

```python
import httpx2
from scalo.http import HttpClient

def handler(request):
    return httpx2.Response(200, json={"ok": True})

# Pass a custom transport through to httpx2.Client. A relative URL needs a base_url.
client = HttpClient(base_url="http://test", transport=httpx2.MockTransport(handler))
assert client.get("/anything").json() == {"ok": True}
```

## Errors, and when to reach for something else

Errors that escape after retries are exhausted:

- `httpx2.TransportError` -- DNS, TCP, TLS, read/write errors
- `httpx2.HTTPStatusError` -- a retryable status after every attempt, a retryable status to a method that was not opted in, any other 4xx or 5xx, and a 3xx when redirects are not followed, immediately
- `httpx2.TimeoutException` -- exceeded `timeout` or `connect_timeout` (immediately for a method not opted in to retries, else after the retries)
- `scalo.http.OriginError` -- a request or redirect outside `origins`, immediately
- `scalo.http.ResponseTooLargeError` -- a body over `max_response_bytes`, immediately. It is an `httpx2.RequestError`
- `httpx2.LocalProtocolError`, `httpx2.UnsupportedProtocol` -- a request httpx2 refused to send, immediately

Wrap with `try/except` at the call site. The clients never swallow exceptions.

- For a circuit breaker around a downstream, compose with [`resilience.md`](resilience.md)'s `CircuitBreaker`, outside the retry loop. The HTTP client itself is retry-only.
- For streaming responses, drop down to raw `httpx2`. `HttpClient._client` is the underlying instance if you need it, and `max_response_bytes` doesn't apply to a request made on it directly, unless one of that client's response hooks or its `auth` makes it. Prefer a sibling helper that exposes the parts you need.
- HTTP/2 server push and WebSockets are out of scope. Use `httpx2` or `websockets` directly.
