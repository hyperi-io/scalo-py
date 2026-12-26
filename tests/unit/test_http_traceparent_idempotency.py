#  Project:   scalo
#  File:      tests/unit/test_http_traceparent_idempotency.py
#  Purpose:   Verify HttpClient injects traceparent + Idempotency-Key on retries
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""S7/S8 regression tests: the W3C traceparent header and an
Idempotency-Key passed to the client must ride along on every
attempt of a retried request. Without that, retries of POST/PATCH
silently double-submit and tracing context is lost on the second hop."""

from __future__ import annotations

import http.server
import re
import socket
import threading
import uuid

import httpx2
import pytest
import stamina

from scalo.http.client import AsyncHttpClient, HttpClient, new_idempotency_key


def _flaky_transport(seen_headers: list[dict[str, str]]):
    """Mock httpx2 transport: fail once with 503, succeed second time.
    Records the headers seen on each attempt."""
    call_count = {"n": 0}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_headers.append(dict(request.headers))
        call_count["n"] += 1
        if call_count["n"] == 1:
            return httpx2.Response(503, content=b"upstream busy")
        return httpx2.Response(200, content=b"ok")

    return httpx2.MockTransport(handler)


def _ok_transport(seen_headers: list[dict[str, str]]):
    """Mock transport that succeeds first try (no retry path)."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_headers.append(dict(request.headers))
        return httpx2.Response(200, content=b"ok")

    return httpx2.MockTransport(handler)


@pytest.mark.parametrize(
    ("headers", "kwargs", "name", "expected"),
    [
        ({"Traceparent": "old"}, {"traceparent": "new"}, "traceparent", ["new"]),
        ({"idempotency-key": "old"}, {"idempotency_key": "new"}, "idempotency-key", ["new"]),
        ([("x-tag", "a"), ("x-tag", "b")], {"traceparent": "new"}, "x-tag", ["a", "b"]),
    ],
    ids=["traceparent", "idempotency-key", "repeated-header-kept"],
)
def test_an_injected_header_replaces_the_callers_whatever_its_case(headers, kwargs, name, expected):
    sent: list[list[str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.headers.get_list(name))
        return httpx2.Response(200)

    with HttpClient(transport=httpx2.MockTransport(handler)) as client:
        client.get("https://example.com/", headers=headers, **kwargs)

    assert sent == [expected]


def test_traceparent_rides_every_retry():
    """Same traceparent on attempt 1 (fails) and attempt 2 (succeeds)."""
    seen: list[dict[str, str]] = []
    tp = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    client = HttpClient(transport=_flaky_transport(seen))
    try:
        r = client.get("https://example.com/", traceparent=tp)
        assert r.status_code == 200
    finally:
        client.close()

    assert len(seen) == 2
    assert seen[0]["traceparent"] == tp
    assert seen[1]["traceparent"] == tp


def test_idempotency_key_rides_every_retry():
    seen: list[dict[str, str]] = []
    key = new_idempotency_key()
    assert re.match(r"^[0-9a-f-]{36}$", key)

    client = HttpClient(transport=_flaky_transport(seen))
    try:
        r = client.post("https://example.com/charge", idempotency_key=key, json={"amt": 100})
        assert r.status_code == 200
    finally:
        client.close()

    assert seen[0]["idempotency-key"] == key
    assert seen[1]["idempotency-key"] == key


def test_no_headers_when_not_requested():
    """Default behaviour unchanged: no traceparent/idempotency-key headers."""
    seen: list[dict[str, str]] = []
    client = HttpClient(transport=_ok_transport(seen))
    try:
        client.get("https://example.com/")
    finally:
        client.close()

    assert "traceparent" not in seen[0]
    assert "idempotency-key" not in seen[0]


@pytest.mark.asyncio
async def test_async_client_traceparent_rides_every_retry():
    seen: list[dict[str, str]] = []
    tp = "00-1111111111111111111111111111aaaa-2222222222222222-01"
    client = AsyncHttpClient(transport=_flaky_transport(seen))
    try:
        r = await client.get("https://example.com/", traceparent=tp)
        assert r.status_code == 200
    finally:
        await client.aclose()

    assert seen[0]["traceparent"] == tp
    assert seen[1]["traceparent"] == tp


class _ApplyThenFail(http.server.BaseHTTPRequestHandler):
    """Apply the request, then answer the status its path names (/503) or drop the connection (path /drop)."""

    hits: list[str]

    def _handle(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.hits.append(self.command)
        if self.path == "/drop":
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        status = int(self.path.lstrip("/")) if self.path.lstrip("/").isdigit() else 503
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # Names fixed by BaseHTTPRequestHandler's dispatch.
    def do_GET(self) -> None:
        self._handle()

    def do_PUT(self) -> None:
        self._handle()

    def do_POST(self) -> None:
        self._handle()

    def do_DELETE(self) -> None:
        self._handle()

    def do_OPTIONS(self) -> None:
        self._handle()

    def do_PURGE(self) -> None:
        self._handle()

    def do_PATCH(self) -> None:
        self._handle()

    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.fixture
def apply_then_fail():
    """A real local server that applies every request and then fails it, recording each one it applied."""
    hits: list[str] = []
    handler = type("_Handler", (_ApplyThenFail,), {"hits": hits})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    stamina.set_testing(True, attempts=3)
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", hits
    finally:
        stamina.set_testing(False)
        server.shutdown()
        server.server_close()


_MUTATION_CASES = [
    pytest.param("POST", "/503", {}, {}, 1, id="post-503-not-retried"),
    pytest.param("PATCH", "/drop", {}, {}, 1, id="patch-dropped-not-retried"),
    pytest.param("POST", "/drop", {}, {"idempotency_key": "k-1"}, 3, id="post-with-key-retried"),
    pytest.param("PATCH", "/503", {}, {"headers": {"Idempotency-Key": "k-2"}}, 3, id="patch-with-key-header-retried"),
    pytest.param(
        "POST", "/503", {"headers": {"Idempotency-Key": "k-3"}}, {}, 3, id="post-with-client-key-header-retried"
    ),
    pytest.param("POST", "/503", {"retry_non_idempotent": True}, {}, 3, id="post-opted-in-retried"),
    pytest.param("PUT", "/503", {}, {}, 3, id="put-replayable-retried"),
    pytest.param("GET", "/drop", {}, {}, 3, id="get-replayable-retried"),
    pytest.param("DELETE", "/503", {}, {}, 3, id="delete-replayable-retried"),
    pytest.param("OPTIONS", "/503", {}, {}, 3, id="options-replayable-retried"),
    pytest.param("PURGE", "/503", {}, {}, 1, id="purge-not-idempotent-not-retried"),
    pytest.param("GET", "/408", {}, {}, 3, id="408-retried"),
    pytest.param("GET", "/429", {}, {}, 3, id="429-retried"),
    pytest.param("GET", "/500", {}, {}, 3, id="500-retried"),
    pytest.param("GET", "/502", {}, {}, 3, id="502-retried"),
    pytest.param("GET", "/504", {}, {}, 3, id="504-retried"),
    pytest.param("GET", "/501", {}, {}, 1, id="501-not-retried"),
    pytest.param("GET", "/505", {}, {}, 1, id="505-not-retried"),
    pytest.param("GET", "/404", {}, {}, 1, id="404-not-retried"),
]


@pytest.mark.parametrize(("method", "path", "client_kwargs", "request_kwargs", "want_hits"), _MUTATION_CASES)
def test_sync_client_resends_a_mutation_only_when_it_is_safe(
    apply_then_fail, method, path, client_kwargs, request_kwargs, want_hits
):
    base, hits = apply_then_fail
    with HttpClient(base_url=base, timeout=5.0, **client_kwargs) as client, pytest.raises(httpx2.HTTPError):
        client._request(method, path, **request_kwargs)

    assert len(hits) == want_hits, f"the server applied the {method} {len(hits)} times"


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "client_kwargs", "request_kwargs", "want_hits"), _MUTATION_CASES)
async def test_async_client_resends_a_mutation_only_when_it_is_safe(
    apply_then_fail, method, path, client_kwargs, request_kwargs, want_hits
):
    base, hits = apply_then_fail
    async with AsyncHttpClient(base_url=base, timeout=5.0, **client_kwargs) as client:
        with pytest.raises(httpx2.HTTPError):
            await client._request(method, path, **request_kwargs)

    assert len(hits) == want_hits, f"the server applied the {method} {len(hits)} times"


def test_new_idempotency_key_is_unique():
    keys = {new_idempotency_key() for _ in range(20)}
    assert len(keys) == 20  # all unique
    for k in keys:
        uuid.UUID(k)  # parses as a valid UUID


def _status_transport(status: int, calls: list[int], headers: dict[str, str] | None = None) -> httpx2.MockTransport:
    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        return httpx2.Response(status, headers=headers or {})

    return httpx2.MockTransport(handler)


def test_retries_count_after_the_first_attempt():
    calls: list[int] = []
    client = HttpClient(transport=_status_transport(503, calls), min_retry_interval=0.001, crypto_profile=None)
    with client, pytest.raises(httpx2.HTTPStatusError):
        client.get("https://example.com/")
    assert len(calls) == 4


def test_zero_retries_sends_once():
    calls: list[int] = []
    client = HttpClient(transport=_status_transport(503, calls), retries=0, crypto_profile=None)
    with client, pytest.raises(httpx2.HTTPStatusError):
        client.get("https://example.com/")
    assert len(calls) == 1


def _status_error(status: int, retry_after: str | bytes | None = None) -> httpx2.HTTPStatusError:
    request = httpx2.Request("GET", "https://example.com/")
    headers: dict[str, str] | dict[bytes, bytes] = {}
    if isinstance(retry_after, bytes):
        headers = {b"Retry-After": retry_after}
    elif retry_after is not None:
        headers = {"Retry-After": retry_after}
    response = httpx2.Response(status, headers=headers, request=request)
    return httpx2.HTTPStatusError("x", request=request, response=response)


@pytest.mark.parametrize(
    ("retry_after", "expected"),
    [
        pytest.param("2", 2.0, id="seconds"),
        pytest.param("90", 30.0, id="capped-at-the-ceiling"),
        pytest.param("0", 0.0, id="zero"),
        pytest.param("Thu, 01 Jan 1970 00:00:00 GMT", 0.0, id="date-in-the-past"),
        pytest.param("Thu, 01 Jan 1970 00:00:00 -0000", 0.0, id="date-with-no-zone"),
        pytest.param("Thu, 01 Jan 2099 00:00:00", 30.0, id="naive-future-date-capped"),
        pytest.param("soon", None, id="unreadable-falls-back"),
        # httpx2 reads header bytes as latin-1, where 0xB2 and 0xB9 are superscript two and one.
        pytest.param(b"\xb2", None, id="superscript-digit-falls-back"),
        pytest.param(b"1\xb9", None, id="trailing-superscript-falls-back"),
    ],
)
def test_backoff_takes_retry_after_capped(retry_after, expected):
    from scalo.http.client import _backoff

    wait = _backoff(True, 0.1, 30.0)(_status_error(429, retry_after))
    if expected is None:
        assert 0.08 <= wait <= 0.12
    else:
        assert wait == expected


def test_backoff_doubles_with_jitter_and_caps():
    from scalo.http.client import _backoff

    hook = _backoff(True, 0.1, 0.5)
    waits = [hook(_status_error(503)) for _ in range(5)]
    for wait, base in zip(waits, [0.1, 0.2, 0.4, 0.8, 1.6], strict=True):
        assert isinstance(wait, float)
        assert min(0.5, base) * 0.8 <= wait <= min(0.5, base * 1.2)


@pytest.mark.parametrize(
    ("replayable", "error", "expected"),
    [
        pytest.param(False, _status_error(503), False, id="not-replayable"),
        pytest.param(True, _status_error(404), False, id="404"),
        pytest.param(True, _status_error(501), False, id="501"),
    ],
)
def test_backoff_refuses(replayable, error, expected):
    from scalo.http.client import _backoff

    assert _backoff(replayable, 0.1, 30.0)(error) is expected
