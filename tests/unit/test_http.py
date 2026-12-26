# Project:   scalo
# File:      tests/unit/test_http.py
# Purpose:   Unit tests for scalo.http module
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Unit tests for scalo.http module."""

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

    def test_get_request(self, httpx_mock):
        """Test GET request."""
        from scalo.http import HttpClient

        httpx_mock.add_response(
            method="GET",
            url="https://api.example.com/users",
            json={"users": []},
        )

        with HttpClient() as client:
            response = client.get("https://api.example.com/users")
            assert response.status_code == 200
            assert response.json() == {"users": []}

    def test_post_request(self, httpx_mock):
        """Test POST request."""
        from scalo.http import HttpClient

        httpx_mock.add_response(
            method="POST",
            url="https://api.example.com/users",
            json={"id": 1},
            status_code=201,
        )

        with HttpClient() as client:
            response = client.post(
                "https://api.example.com/users",
                json={"name": "Test User"},
            )
            assert response.status_code == 201
            assert response.json() == {"id": 1}

    def test_put_request(self, httpx_mock):
        """Test PUT request."""
        from scalo.http import HttpClient

        httpx_mock.add_response(
            method="PUT",
            url="https://api.example.com/users/1",
            json={"id": 1, "name": "Updated"},
        )

        with HttpClient() as client:
            response = client.put(
                "https://api.example.com/users/1",
                json={"name": "Updated"},
            )
            assert response.status_code == 200

    def test_patch_request(self, httpx_mock):
        """Test PATCH request."""
        from scalo.http import HttpClient

        httpx_mock.add_response(
            method="PATCH",
            url="https://api.example.com/users/1",
            json={"id": 1, "name": "Patched"},
        )

        with HttpClient() as client:
            response = client.patch(
                "https://api.example.com/users/1",
                json={"name": "Patched"},
            )
            assert response.status_code == 200

    def test_delete_request(self, httpx_mock):
        """Test DELETE request."""
        from scalo.http import HttpClient

        httpx_mock.add_response(
            method="DELETE",
            url="https://api.example.com/users/1",
            status_code=204,
        )

        with HttpClient() as client:
            response = client.delete("https://api.example.com/users/1")
            assert response.status_code == 204

    def test_head_request(self, httpx_mock):
        """Test HEAD request."""
        from scalo.http import HttpClient

        httpx_mock.add_response(
            method="HEAD",
            url="https://api.example.com/users",
        )

        with HttpClient() as client:
            response = client.head("https://api.example.com/users")
            assert response.status_code == 200

    def test_options_request(self, httpx_mock):
        """Test OPTIONS request."""
        from scalo.http import HttpClient

        httpx_mock.add_response(
            method="OPTIONS",
            url="https://api.example.com/users",
        )

        with HttpClient() as client:
            response = client.options("https://api.example.com/users")
            assert response.status_code == 200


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

    @pytest.mark.asyncio
    async def test_async_get_request(self, httpx_mock):
        """Test async GET request."""
        from scalo.http import AsyncHttpClient

        httpx_mock.add_response(
            method="GET",
            url="https://api.example.com/users",
            json={"users": []},
        )

        async with AsyncHttpClient() as client:
            response = await client.get("https://api.example.com/users")
            assert response.status_code == 200
            assert response.json() == {"users": []}

    @pytest.mark.asyncio
    async def test_async_post_request(self, httpx_mock):
        """Test async POST request."""
        from scalo.http import AsyncHttpClient

        httpx_mock.add_response(
            method="POST",
            url="https://api.example.com/users",
            json={"id": 1},
            status_code=201,
        )

        async with AsyncHttpClient() as client:
            response = await client.post(
                "https://api.example.com/users",
                json={"name": "Test User"},
            )
            assert response.status_code == 201
            assert response.json() == {"id": 1}

    @pytest.mark.asyncio
    async def test_async_put_request(self, httpx_mock):
        """Test async PUT request."""
        from scalo.http import AsyncHttpClient

        httpx_mock.add_response(
            method="PUT",
            url="https://api.example.com/users/1",
            json={"id": 1, "name": "Updated"},
        )

        async with AsyncHttpClient() as client:
            response = await client.put(
                "https://api.example.com/users/1",
                json={"name": "Updated"},
            )
            assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_async_delete_request(self, httpx_mock):
        """Test async DELETE request."""
        from scalo.http import AsyncHttpClient

        httpx_mock.add_response(
            method="DELETE",
            url="https://api.example.com/users/1",
            status_code=204,
        )

        async with AsyncHttpClient() as client:
            response = await client.delete("https://api.example.com/users/1")
            assert response.status_code == 204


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
