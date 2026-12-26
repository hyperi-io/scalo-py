# Project:   scalo
# File:      tests/unit/test_http.py
# Purpose:   Unit tests for scalo.http module
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Unit tests for scalo.http module."""

import json

import httpx2
import pytest
import stamina


@pytest.fixture(autouse=True)
def _disable_stamina_retries():
    """Disable stamina retries for tests in this module only.

    Module-level `set_testing(True)` leaks into the rest of the suite
    via pytest's shared process. Scope it per-test with autouse + teardown
    so cross-file tests that DO need retries (resilience composition,
    HTTP header passthrough) get the default behaviour.
    """
    stamina.set_testing(True)
    yield
    stamina.set_testing(False)


class TestHttpClient:
    """Tests for synchronous HttpClient."""

    def test_import(self):
        """Test that HttpClient can be imported."""
        from scalo.http import HttpClient

        assert HttpClient is not None

    def test_init_defaults(self):
        """Test HttpClient initialises with defaults."""
        from scalo.http import HttpClient

        client = HttpClient()
        assert client._timeout == 30.0
        assert client._retries == 3
        client.close()

    def test_init_custom_timeout(self):
        """Test HttpClient with custom timeout."""
        from scalo.http import HttpClient

        client = HttpClient(timeout=60.0)
        assert client._timeout == 60.0
        client.close()

    def test_init_custom_retries(self):
        """Test HttpClient with custom retries."""
        from scalo.http import HttpClient

        client = HttpClient(retries=5)
        assert client._retries == 5
        client.close()

    def test_init_with_base_url(self):
        """Test HttpClient with base URL."""
        from scalo.http import HttpClient

        client = HttpClient(base_url="https://api.example.com")
        assert client._client.base_url == httpx2.URL("https://api.example.com")
        client.close()

    def test_context_manager(self):
        """Test HttpClient as context manager."""
        from scalo.http import HttpClient

        with HttpClient() as client:
            assert client is not None
            assert client._client is not None


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    ("method", "sent", "status", "answer"),
    [
        ("get", None, 200, {"users": []}),
        ("post", {"name": "Test User"}, 201, {"id": 1}),
        ("put", {"name": "Updated"}, 200, {"id": 1}),
        ("patch", {"name": "Patched"}, 200, {"id": 1}),
        ("delete", None, 204, None),
        ("head", None, 200, None),
        ("options", None, 200, None),
    ],
)
async def test_each_method_sends_what_it_is_given_and_returns_the_answer(
    httpx_mock, asynchronous, method, sent, status, answer
):
    from scalo.http import AsyncHttpClient, HttpClient

    content = b"" if answer is None else json.dumps(answer).encode()
    httpx_mock.add_response(status_code=status, content=content)
    arguments = {"headers": {"X-Trace": "t-1"}, "params": {"page": "2"}, **({"json": sent} if sent else {})}
    url = "https://api.example.com/users"
    if asynchronous:
        async with AsyncHttpClient() as client:
            response = await getattr(client, method)(url, **arguments)
    else:
        with HttpClient() as client:
            response = getattr(client, method)(url, **arguments)

    assert (response.status_code, response.content) == (status, content)
    (request,) = httpx_mock.get_requests()
    assert (request.method, str(request.url)) == (method.upper(), f"{url}?page=2")
    assert request.headers["X-Trace"] == "t-1"
    assert (json.loads(request.content) if request.content else None) == sent


class TestAsyncHttpClient:
    """Tests for asynchronous AsyncHttpClient."""

    def test_import(self):
        """Test that AsyncHttpClient can be imported."""
        from scalo.http import AsyncHttpClient

        assert AsyncHttpClient is not None

    def test_init_defaults(self):
        """Test AsyncHttpClient initialises with defaults."""
        from scalo.http import AsyncHttpClient

        client = AsyncHttpClient()
        assert client._timeout == 30.0
        assert client._retries == 3

    def test_init_custom_timeout(self):
        """Test AsyncHttpClient with custom timeout."""
        from scalo.http import AsyncHttpClient

        client = AsyncHttpClient(timeout=60.0)
        assert client._timeout == 60.0

    def test_init_custom_retries(self):
        """Test AsyncHttpClient with custom retries."""
        from scalo.http import AsyncHttpClient

        client = AsyncHttpClient(retries=5)
        assert client._retries == 5

    def test_init_with_base_url(self):
        """Test AsyncHttpClient with base URL."""
        from scalo.http import AsyncHttpClient

        client = AsyncHttpClient(base_url="https://api.example.com")
        assert client._client.base_url == httpx2.URL("https://api.example.com")

    @pytest.mark.asyncio
    async def test_async_context_manager(self):
        """Test AsyncHttpClient as async context manager."""
        from scalo.http import AsyncHttpClient

        async with AsyncHttpClient() as client:
            assert client is not None
            assert client._client is not None


class TestFromCascade:
    """``from_cascade`` reads the ``http_client`` section under scalo-rs's key names."""

    def test_reads_the_section_and_kwargs_win(self):
        from scalo.config import settings
        from scalo.http.client import HttpClient

        settings.set(
            "http_client",
            {
                "timeout_secs": 12,
                "connect_timeout_secs": 3,
                "max_retries": 1,
                "min_retry_interval_ms": 50,
                "max_retry_interval_ms": 2000,
                "retry_non_idempotent": True,
                "user_agent": "probe/1",
                "max_response_bytes": "2000",
            },
        )
        try:
            client = HttpClient.from_cascade("https://example.com", retries=5, crypto_profile=None)
            timeout = client._client.timeout
            assert (timeout.read, timeout.connect) == (12.0, 3.0)
            assert client._retries == 5
            assert (client._min_retry_interval, client._max_retry_interval) == (0.05, 2.0)
            assert client._retry_non_idempotent is True
            assert client._reply_limit.max_bytes == 2000
            assert client._client.headers["User-Agent"] == "probe/1"
            client.close()
        finally:
            settings.unset("http_client", force=True)

    def test_without_a_section_takes_the_defaults(self):
        from scalo.http.client import HttpClient

        client = HttpClient.from_cascade(crypto_profile=None)
        timeout = client._client.timeout
        assert (timeout.read, timeout.connect, client._retries) == (30.0, 10.0, 3)
        client.close()


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        pytest.param("false", False, id="quoted-false"),
        pytest.param("off", False, id="off"),
        pytest.param("0", False, id="zero-text"),
        pytest.param(0, False, id="zero"),
        pytest.param("true", True, id="quoted-true"),
        pytest.param(True, True, id="bool"),
    ],
)
def test_retry_non_idempotent_reads_a_bool_strictly(configured, expected):
    from scalo.config import settings
    from scalo.http.client import HttpClient

    settings.set("http_client", {"retry_non_idempotent": configured})
    try:
        client = HttpClient.from_cascade(crypto_profile=None)
        assert client._retry_non_idempotent is expected
        client.close()
    finally:
        settings.unset("http_client", force=True)


def test_an_unreadable_retry_non_idempotent_is_refused():
    from scalo.config import settings
    from scalo.http.client import HttpClient

    settings.set("http_client", {"retry_non_idempotent": "maybe"})
    try:
        with pytest.raises(ValueError, match="is not a boolean"):
            HttpClient.from_cascade(crypto_profile=None)
    finally:
        settings.unset("http_client", force=True)
