# Project:   scalo
# File:      tests/unit/test_secrets_openbao_tier1.py
# Purpose:   Unit tests for OpenBao Tier 1 + Tier 2 (versioned) methods
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Unit tests for OpenBao Tier 1 + Tier 2 provider methods.

Uses pytest-httpx to fake KV v2 endpoints at the httpx2 transport level --
no mocks, no real Vault required.
"""

import asyncio
import base64
import ssl
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest
from common.fake_secret_backends import running_fake_vault

from scalo.secrets.exceptions import (
    AuthenticationError,
    ProviderError,
    SecretAlreadyExistsError,
    SecretNotFoundError,
    SecretPermissionError,
    SecretVersionNotFoundError,
)
from scalo.secrets.providers.base import NoAnswerError
from scalo.secrets.providers.openbao import HTTPX_AVAILABLE, OpenBaoProvider
from scalo.secrets.types import OpenBaoConfig, SecretFilter

pytestmark = pytest.mark.skipif(not HTTPX_AVAILABLE, reason="httpx2 not installed")

VAULT_ADDR = "http://vault.test:8200"
VAULT_TOKEN = "test-token-42"
KV_DATA_URL = f"{VAULT_ADDR}/v1/secret/data/myapp"
KV_META_URL = f"{VAULT_ADDR}/v1/secret/metadata/myapp"
KV_LIST_URL = f"{VAULT_ADDR}/v1/secret/metadata/myapp/"
LOOKUP_URL = f"{VAULT_ADDR}/v1/auth/token/lookup-self"
APPROLE_LOGIN_URL = f"{VAULT_ADDR}/v1/auth/approle/login"


@pytest.fixture
async def provider() -> AsyncIterator[OpenBaoProvider]:
    provider = OpenBaoProvider(OpenBaoConfig(address=VAULT_ADDR, auth_method="token", token=VAULT_TOKEN))
    yield provider
    await provider.close()


def _token_valid(httpx_mock) -> None:
    """Answer the token lookup a 403 triggers: the token is valid, so the 403 was the path's policy."""
    httpx_mock.add_response(method="GET", url=LOOKUP_URL, json={"data": {"policies": ["default"]}})


# -------------------------------------------------------------------------
# a 403: a policy denial or a bad token
# -------------------------------------------------------------------------

# lookup answer (a status, or None for no answer), exception, whether an AppRole token is dropped
REFUSAL_CASES = [
    pytest.param(200, SecretPermissionError, False, id="policy-denial"),
    pytest.param(403, AuthenticationError, True, id="revoked-token"),
    pytest.param(401, AuthenticationError, True, id="expired-token"),
    pytest.param(500, ProviderError, False, id="lookup-failed"),
    pytest.param(None, ProviderError, False, id="lookup-unreachable"),
]


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(("lookup", "raised", "dropped"), REFUSAL_CASES)
@pytest.mark.parametrize("auth_method", ["token", "approle"])
async def test_a_403_is_classified_by_the_token_lookup(httpx_mock, mode, lookup, raised, dropped, auth_method):
    """Only a valid token's 403 is SecretPermissionError, the one refusal the secrets cache treats as final."""
    if auth_method == "token":
        provider = OpenBaoProvider(OpenBaoConfig(address=VAULT_ADDR, auth_method="token", token=VAULT_TOKEN))
    else:
        provider = OpenBaoProvider(
            OpenBaoConfig(address=VAULT_ADDR, auth_method="approle", role_id="role", secret_id="secret")
        )
        httpx_mock.add_response(method="POST", url=APPROLE_LOGIN_URL, json={"auth": {"client_token": "t-1"}})
    httpx_mock.add_response(method="GET", url=KV_DATA_URL, status_code=403)
    if lookup is None:
        httpx_mock.add_exception(httpx2.ConnectError("refused"), method="GET", url=LOOKUP_URL)
    else:
        httpx_mock.add_response(method="GET", url=LOOKUP_URL, status_code=lookup)
    with pytest.raises(raised) as exc:
        if mode == "sync":
            provider.get_sync("secret/myapp")
        else:
            await provider.get_async("secret/myapp")
    assert type(exc.value) is raised
    assert isinstance(exc.value.__cause__, httpx2.HTTPStatusError)
    assert exc.value.__cause__.response.status_code == 403  # the store answered, and refused
    assert (provider._token is None) is (dropped and auth_method == "approle")


def _meta_response(
    *,
    current_version: int = 3,
    versions: dict | None = None,
    custom_metadata: dict | None = None,
    created_time: str = "2025-01-01T00:00:00.000000Z",
    updated_time: str = "2025-02-01T00:00:00.000000Z",
) -> dict:
    """Canonical KV v2 GET /metadata/ response shape."""
    if versions is None:
        versions = {
            "1": {"created_time": "2025-01-01T00:00:00.000000Z", "deletion_time": "", "destroyed": False},
            "2": {"created_time": "2025-01-15T00:00:00.000000Z", "deletion_time": "", "destroyed": False},
            "3": {"created_time": "2025-02-01T00:00:00.000000Z", "deletion_time": "", "destroyed": False},
        }
    return {
        "data": {
            "created_time": created_time,
            "current_version": current_version,
            "max_versions": 0,
            "oldest_version": 0,
            "updated_time": updated_time,
            "custom_metadata": custom_metadata,
            "versions": versions,
        }
    }


def _post_response(version: int, created_time: str = "2025-02-15T00:00:00.000000Z") -> dict:
    """Canonical KV v2 POST /data/ response shape."""
    return {
        "data": {
            "created_time": created_time,
            "deletion_time": "",
            "destroyed": False,
            "version": version,
        }
    }


# -------------------------------------------------------------------------
# no answer from the store
# -------------------------------------------------------------------------


async def _call(provider: OpenBaoProvider, method: str, args: tuple[Any, ...], use_async: bool) -> Any:
    result = getattr(provider, f"{method}_{'async' if use_async else 'sync'}")(*args)
    return await result if use_async else result


@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("fault", [httpx2.ConnectError, httpx2.ReadTimeout])
@pytest.mark.parametrize(
    ("method", "args", "verb", "url", "metadata_answered"),
    [
        ("get", ("secret/myapp",), "GET", KV_DATA_URL, False),
        ("list", (SecretFilter(prefix="secret/myapp"),), "LIST", KV_LIST_URL, False),
        ("get_metadata", ("secret/myapp",), "GET", KV_META_URL, False),
        ("create", ("secret/myapp", b"v"), "POST", KV_DATA_URL, False),
        ("update", ("secret/myapp", b"v"), "GET", KV_META_URL, False),
        ("update", ("secret/myapp", b"v"), "POST", KV_DATA_URL, True),
        ("delete", ("secret/myapp",), "GET", KV_META_URL, False),
        ("delete", ("secret/myapp",), "DELETE", KV_META_URL, True),
        ("get_version", ("secret/myapp", "1"), "GET", f"{KV_DATA_URL}?version=1", False),
        ("list_versions", ("secret/myapp",), "GET", KV_META_URL, False),
    ],
    ids=lambda value: value if isinstance(value, str) and "/" not in value else "",
)
async def test_no_answer_is_a_provider_error(
    httpx_mock, provider, fault, method, args, verb, url, metadata_answered, use_async
):
    """An update and a delete read the secret's metadata first, so either request can go unanswered."""
    if metadata_answered:
        httpx_mock.add_response(method="GET", url=KV_META_URL, json=_meta_response())
    httpx_mock.add_exception(fault("no answer"), method=verb, url=url)
    with pytest.raises(ProviderError, match="no answer") as caught:
        await _call(provider, method, args, use_async)
    # A batch read stops asking after a run of these, so a read says when it timed out.
    timed_out = method == "get" and fault is httpx2.ReadTimeout
    assert type(caught.value) is (NoAnswerError if timed_out else ProviderError)


@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
async def test_no_answer_to_the_tags_of_a_new_secret_names_them(httpx_mock, provider, use_async):
    httpx_mock.add_response(method="POST", url=KV_DATA_URL, json=_post_response(1))
    httpx_mock.add_exception(httpx2.ConnectError("no answer"), method="POST", url=KV_META_URL)
    with pytest.raises(ProviderError, match=r"create secret/myapp \(tags\) failed") as caught:
        await _call(provider, "create", ("secret/myapp", b"v", {"env": "test"}), use_async)
    assert type(caught.value) is ProviderError


# -------------------------------------------------------------------------
# list
# -------------------------------------------------------------------------


class TestListSync:
    def test_returns_leaf_keys_sorted(self, provider, httpx_mock):
        httpx_mock.add_response(
            method="LIST",
            url=KV_LIST_URL,
            json={"data": {"keys": ["zeta", "alpha", "subdir/", "mu"]}},
        )
        result = provider.list_sync(SecretFilter(prefix="secret/myapp"))
        assert result == ["alpha", "mu", "zeta"]

    def test_pattern_post_filter(self, provider, httpx_mock):
        httpx_mock.add_response(
            method="LIST",
            url=KV_LIST_URL,
            json={"data": {"keys": ["api_key", "password", "config", "api_secret"]}},
        )
        result = provider.list_sync(SecretFilter(prefix="secret/myapp", pattern="api*"))
        assert result == ["api_key", "api_secret"]

    def test_no_prefix_returns_empty(self, provider):
        assert provider.list_sync(SecretFilter()) == []

    def test_no_filter_returns_empty(self, provider):
        assert provider.list_sync() == []

    def test_404_returns_empty(self, provider, httpx_mock):
        httpx_mock.add_response(method="LIST", url=KV_LIST_URL, status_code=404)
        assert provider.list_sync(SecretFilter(prefix="secret/myapp")) == []

    def test_403_raises_permission(self, provider, httpx_mock):
        httpx_mock.add_response(method="LIST", url=KV_LIST_URL, status_code=403)
        _token_valid(httpx_mock)
        with pytest.raises(SecretPermissionError) as exc:
            provider.list_sync(SecretFilter(prefix="secret/myapp"))
        assert exc.value.operation == "list"
        assert exc.value.path == "secret/myapp"
        assert "Vault policy" in (exc.value.hint or "")
        assert isinstance(exc.value.__cause__, httpx2.HTTPStatusError)
        assert exc.value.__cause__.response.status_code == 403

    def test_500_raises_provider_error(self, provider, httpx_mock):
        httpx_mock.add_response(method="LIST", url=KV_LIST_URL, status_code=500)
        with pytest.raises(ProviderError):
            provider.list_sync(SecretFilter(prefix="secret/myapp"))


class TestListAsync:
    async def test_returns_leaf_keys_sorted(self, provider, httpx_mock):
        httpx_mock.add_response(
            method="LIST",
            url=KV_LIST_URL,
            json={"data": {"keys": ["beta", "alpha"]}},
        )
        result = await provider.list_async(SecretFilter(prefix="secret/myapp"))
        assert result == ["alpha", "beta"]

    async def test_403_raises_permission(self, provider, httpx_mock):
        httpx_mock.add_response(method="LIST", url=KV_LIST_URL, status_code=403)
        _token_valid(httpx_mock)
        with pytest.raises(SecretPermissionError):
            await provider.list_async(SecretFilter(prefix="secret/myapp"))


# -------------------------------------------------------------------------
# get_metadata
# -------------------------------------------------------------------------


class TestGetMetadataSync:
    def test_happy_path_populates_all_fields(self, provider, httpx_mock):
        httpx_mock.add_response(
            method="GET",
            url=KV_META_URL,
            json=_meta_response(current_version=3, custom_metadata={"env": "prod"}),
        )
        meta = provider.get_metadata_sync("secret/myapp")
        assert meta.name == "secret/myapp"
        assert meta.version == "3"
        assert meta.version_count == 3
        assert meta.tags == {"env": "prod"}
        assert meta.source == "openbao"
        assert meta.created_at is not None
        assert meta.updated_at is not None

    def test_404_raises_not_found(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=KV_META_URL, status_code=404)
        with pytest.raises(SecretNotFoundError):
            provider.get_metadata_sync("secret/myapp")

    def test_403_raises_permission(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=KV_META_URL, status_code=403)
        _token_valid(httpx_mock)
        with pytest.raises(SecretPermissionError) as exc:
            provider.get_metadata_sync("secret/myapp")
        assert exc.value.operation == "read"

    def test_no_custom_metadata_means_no_tags(self, provider, httpx_mock):
        httpx_mock.add_response(
            method="GET",
            url=KV_META_URL,
            json=_meta_response(custom_metadata=None),
        )
        meta = provider.get_metadata_sync("secret/myapp")
        assert meta.tags is None


class TestGetMetadataAsync:
    async def test_happy_path(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=KV_META_URL, json=_meta_response())
        meta = await provider.get_metadata_async("secret/myapp")
        assert meta.version == "3"

    async def test_404(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=KV_META_URL, status_code=404)
        with pytest.raises(SecretNotFoundError):
            await provider.get_metadata_async("secret/myapp")


# -------------------------------------------------------------------------
# create
# -------------------------------------------------------------------------


class TestCreateSync:
    def test_happy_path_utf8_value(self, provider, httpx_mock):
        httpx_mock.add_response(
            method="POST",
            url=KV_DATA_URL,
            json=_post_response(version=1),
            match_json={"data": {"value": "secret-value"}, "options": {"cas": 0}},
        )
        meta = provider.create_sync("secret/myapp", b"secret-value")
        assert meta.name == "secret/myapp"
        assert meta.version == "1"
        assert meta.tags is None
        assert meta.source == "openbao"

    def test_with_tags_makes_two_calls(self, provider, httpx_mock):
        httpx_mock.add_response(
            method="POST",
            url=KV_DATA_URL,
            json=_post_response(version=1),
            match_json={"data": {"value": "x"}, "options": {"cas": 0}},
        )
        httpx_mock.add_response(
            method="POST",
            url=KV_META_URL,
            status_code=204,
            match_json={"custom_metadata": {"env": "prod", "team": "platform"}},
        )
        meta = provider.create_sync("secret/myapp", b"x", tags={"env": "prod", "team": "platform"})
        assert meta.tags == {"env": "prod", "team": "platform"}

    def test_non_utf8_uses_base64_envelope(self, provider, httpx_mock):
        binary = b"\xff\xfe\x00\x01"  # invalid utf-8
        expected_b64 = base64.b64encode(binary).decode("ascii")
        httpx_mock.add_response(
            method="POST",
            url=KV_DATA_URL,
            json=_post_response(version=1),
            match_json={"data": {"value_b64": expected_b64}, "options": {"cas": 0}},
        )
        meta = provider.create_sync("secret/myapp", binary)
        assert meta.version == "1"

    def test_cas_conflict_raises_already_exists(self, provider, httpx_mock):
        httpx_mock.add_response(
            method="POST",
            url=KV_DATA_URL,
            status_code=400,
            json={"errors": ["check-and-set parameter did not match the current version"]},
        )
        with pytest.raises(SecretAlreadyExistsError):
            provider.create_sync("secret/myapp", b"x")

    def test_403_raises_permission(self, provider, httpx_mock):
        httpx_mock.add_response(method="POST", url=KV_DATA_URL, status_code=403)
        _token_valid(httpx_mock)
        with pytest.raises(SecretPermissionError) as exc:
            provider.create_sync("secret/myapp", b"x")
        assert exc.value.operation == "create"

    def test_500_raises_provider_error(self, provider, httpx_mock):
        httpx_mock.add_response(method="POST", url=KV_DATA_URL, status_code=500)
        with pytest.raises(ProviderError):
            provider.create_sync("secret/myapp", b"x")


class TestCreateAsync:
    async def test_happy_path(self, provider, httpx_mock):
        httpx_mock.add_response(method="POST", url=KV_DATA_URL, json=_post_response(version=1))
        meta = await provider.create_async("secret/myapp", b"x")
        assert meta.version == "1"

    async def test_cas_conflict(self, provider, httpx_mock):
        httpx_mock.add_response(
            method="POST",
            url=KV_DATA_URL,
            status_code=400,
            json={"errors": ["check-and-set parameter did not match the current version"]},
        )
        with pytest.raises(SecretAlreadyExistsError):
            await provider.create_async("secret/myapp", b"x")


# -------------------------------------------------------------------------
# update
# -------------------------------------------------------------------------


class TestUpdateSync:
    def test_happy_path(self, provider, httpx_mock):
        # Pre-existence check
        httpx_mock.add_response(method="GET", url=KV_META_URL, json=_meta_response(current_version=3))
        # Actual update POST (no cas)
        httpx_mock.add_response(
            method="POST",
            url=KV_DATA_URL,
            json=_post_response(version=4),
            match_json={"data": {"value": "new-value"}},
        )
        meta = provider.update_sync("secret/myapp", b"new-value")
        assert meta.version == "4"

    def test_not_found_via_precheck(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=KV_META_URL, status_code=404)
        with pytest.raises(SecretNotFoundError):
            provider.update_sync("secret/myapp", b"x")

    def test_403_on_write_raises_permission(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=KV_META_URL, json=_meta_response())
        httpx_mock.add_response(method="POST", url=KV_DATA_URL, status_code=403)
        _token_valid(httpx_mock)
        with pytest.raises(SecretPermissionError) as exc:
            provider.update_sync("secret/myapp", b"x")
        assert exc.value.operation == "update"


class TestUpdateAsync:
    async def test_happy_path(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=KV_META_URL, json=_meta_response())
        httpx_mock.add_response(method="POST", url=KV_DATA_URL, json=_post_response(version=4))
        meta = await provider.update_async("secret/myapp", b"x")
        assert meta.version == "4"

    async def test_not_found(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=KV_META_URL, status_code=404)
        with pytest.raises(SecretNotFoundError):
            await provider.update_async("secret/myapp", b"x")


# -------------------------------------------------------------------------
# delete
# -------------------------------------------------------------------------


class TestDeleteSync:
    def test_happy_path(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=KV_META_URL, json=_meta_response())
        httpx_mock.add_response(method="DELETE", url=KV_META_URL, status_code=204)
        provider.delete_sync("secret/myapp")  # no exception

    def test_not_found_via_precheck(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=KV_META_URL, status_code=404)
        with pytest.raises(SecretNotFoundError):
            provider.delete_sync("secret/myapp")

    def test_403_on_delete_raises_permission(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=KV_META_URL, json=_meta_response())
        httpx_mock.add_response(method="DELETE", url=KV_META_URL, status_code=403)
        _token_valid(httpx_mock)
        with pytest.raises(SecretPermissionError) as exc:
            provider.delete_sync("secret/myapp")
        assert exc.value.operation == "delete"


class TestDeleteAsync:
    async def test_happy_path(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=KV_META_URL, json=_meta_response())
        httpx_mock.add_response(method="DELETE", url=KV_META_URL, status_code=200)
        await provider.delete_async("secret/myapp")

    async def test_not_found(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=KV_META_URL, status_code=404)
        with pytest.raises(SecretNotFoundError):
            await provider.delete_async("secret/myapp")


# -------------------------------------------------------------------------
# get_version
# -------------------------------------------------------------------------


def _kv_data_response(value: str = "the-secret", version: int = 2) -> dict:
    return {
        "data": {
            "data": {"value": value},
            "metadata": {
                "created_time": "2025-01-15T00:00:00.000000Z",
                "deletion_time": "",
                "destroyed": False,
                "version": version,
            },
        }
    }


class TestGetVersionSync:
    def test_happy_path(self, provider, httpx_mock):
        httpx_mock.add_response(
            method="GET",
            url=f"{KV_DATA_URL}?version=2",
            json=_kv_data_response(value="version-two", version=2),
        )
        result = provider.get_version_sync("secret/myapp", "2", key="value")
        assert result.decode() == "version-two"
        assert result.version == "2"

    def test_version_not_found_when_secret_exists(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=f"{KV_DATA_URL}?version=99", status_code=404)
        # disambiguator call: secret exists
        httpx_mock.add_response(method="GET", url=KV_META_URL, json=_meta_response())
        with pytest.raises(SecretVersionNotFoundError) as exc:
            provider.get_version_sync("secret/myapp", "99")
        assert exc.value.version == "99"

    def test_secret_not_found(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=f"{KV_DATA_URL}?version=2", status_code=404)
        # disambiguator: secret missing too
        httpx_mock.add_response(method="GET", url=KV_META_URL, status_code=404)
        with pytest.raises(SecretNotFoundError) as exc:
            provider.get_version_sync("secret/myapp", "2")
        assert not isinstance(exc.value, SecretVersionNotFoundError)


class TestGetVersionAsync:
    async def test_happy_path(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=f"{KV_DATA_URL}?version=2", json=_kv_data_response())
        result = await provider.get_version_async("secret/myapp", "2", key="value")
        assert result.decode() == "the-secret"


# -------------------------------------------------------------------------
# list_versions
# -------------------------------------------------------------------------


class TestListVersionsSync:
    def test_returns_newest_first(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=KV_META_URL, json=_meta_response(current_version=3))
        versions = provider.list_versions_sync("secret/myapp")
        assert [v.version for v in versions] == ["3", "2", "1"]
        assert all(v.name == "secret/myapp" for v in versions)
        assert all(v.source == "openbao" for v in versions)

    def test_404_raises_not_found(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=KV_META_URL, status_code=404)
        with pytest.raises(SecretNotFoundError):
            provider.list_versions_sync("secret/myapp")

    def test_403_raises_permission(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=KV_META_URL, status_code=403)
        _token_valid(httpx_mock)
        with pytest.raises(SecretPermissionError):
            provider.list_versions_sync("secret/myapp")

    def test_tags_propagate_to_each_version(self, provider, httpx_mock):
        httpx_mock.add_response(
            method="GET",
            url=KV_META_URL,
            json=_meta_response(custom_metadata={"team": "platform"}),
        )
        versions = provider.list_versions_sync("secret/myapp")
        assert all(v.tags == {"team": "platform"} for v in versions)


class TestListVersionsAsync:
    async def test_newest_first(self, provider, httpx_mock):
        httpx_mock.add_response(method="GET", url=KV_META_URL, json=_meta_response(current_version=3))
        versions = await provider.list_versions_async("secret/myapp")
        assert [v.version for v in versions] == ["3", "2", "1"]


# -------------------------------------------------------------------------
# Path normalisation
# -------------------------------------------------------------------------


class TestPathNormalisation:
    def test_metadata_path_for_bare_path(self, provider):
        assert provider._normalize_metadata_path("secret/myapp/config") == "/v1/secret/metadata/myapp/config"

    def test_metadata_path_swaps_data_for_metadata(self, provider):
        assert provider._normalize_metadata_path("secret/data/myapp") == "/v1/secret/metadata/myapp"

    def test_metadata_path_passes_through_qualified(self, provider):
        assert provider._normalize_metadata_path("v1/secret/metadata/x") == "/v1/secret/metadata/x"

    def test_list_path_appends_trailing_slash(self, provider):
        assert provider._normalize_list_path("secret/myapp").endswith("/")

    def test_encode_value_utf8(self):
        assert OpenBaoProvider._encode_value_for_storage(b"hello") == {"value": "hello"}

    def test_encode_value_non_utf8_uses_b64(self):
        result = OpenBaoProvider._encode_value_for_storage(b"\xff\xfe")
        assert "value_b64" in result
        assert "value" not in result


# app environment variables and settings app_env, skip_verify, the verify mode, or the error production raises
SKIP_VERIFY_CASES = [
    ("unset, verify", {}, False, ssl.CERT_REQUIRED),
    ("unset, skip", {}, True, ssl.CERT_NONE),
    ("staging, skip", {"APP_ENV": "staging"}, True, ssl.CERT_NONE),
    ("production, verify", {"APP_ENV": "production"}, False, ssl.CERT_REQUIRED),
    ("production, skip", {"APP_ENV": "production"}, True, "not permitted in production"),
    ("prod in capitals, skip", {"APP_ENV": " PROD\n"}, True, "not permitted in production"),
    ("ENVIRONMENT=prod, skip", {"ENVIRONMENT": "prod"}, True, "not permitted in production"),
    ("blank APP_ENV over ENV=production, skip", {"APP_ENV": " ", "ENV": "production"}, True, "not permitted"),
    ("APP_ENV=dev over ENV=production, skip", {"APP_ENV": "dev", "ENV": "production"}, True, ssl.CERT_NONE),
    ("settings app_env production, skip", {"app_env": "production"}, True, "not permitted in production"),
    ("APP_ENV=dev over settings production, skip", {"APP_ENV": "dev", "app_env": "production"}, True, ssl.CERT_NONE),
]


@pytest.mark.parametrize(
    ("env", "skip_verify", "expected"), [c[1:] for c in SKIP_VERIFY_CASES], ids=[c[0] for c in SKIP_VERIFY_CASES]
)
def test_skip_verify_is_refused_in_production_and_warns_elsewhere(
    monkeypatch, caplog, env, skip_verify, expected
) -> None:
    """skip_verify, scalo-rs's Vault setting, is refused in production and keeps the TLS 1.3 floor elsewhere."""
    from scalo.config import config as config_module

    for name in ("APP_ENV", "ENVIRONMENT", "ENV"):
        monkeypatch.delenv(name, raising=False)
    loaded = config_module.get_config(load_dotenv=False, merge_existing=False)
    loaded.configure()
    monkeypatch.setattr(config_module.settings, "_wrapped", loaded._wrapped)
    for name, value in env.items():
        # The lower-case key is the loaded settings' app_env, the rest are variables.
        if name.islower():
            loaded.set(name, value)
        else:
            monkeypatch.setenv(name, value)
    config = OpenBaoConfig(address=VAULT_ADDR, auth_method="token", token=VAULT_TOKEN, skip_verify=skip_verify)
    if isinstance(expected, str):
        with pytest.raises(ValueError, match=expected) as raised:
            OpenBaoProvider(config)
        assert str(raised.value) == (
            "vault: skip_verify (TLS verification disabled) is not permitted in production -- "
            "configure ca_cert for private-CA trust instead"
        )
        return
    with caplog.at_level("WARNING", logger="scalo.secrets.providers.openbao"):
        ctx = OpenBaoProvider(config)._get_ssl_context()
    assert ctx.verify_mode is expected
    assert ctx.check_hostname is not skip_verify
    assert ctx.minimum_version is ssl.TLSVersion.TLSv1_3
    assert ("server certificate is not checked" in caplog.text) is skip_verify


# -------------------------------------------------------------------------
# hostile answers: JSON that parses but has the wrong structure
# -------------------------------------------------------------------------

HOSTILE_ANSWERS = [
    pytest.param("login", "POST", APPROLE_LOGIN_URL, [], id="login-list"),
    pytest.param("login", "POST", APPROLE_LOGIN_URL, {"auth": []}, id="login-auth-list"),
    pytest.param("login", "POST", APPROLE_LOGIN_URL, {"auth": {"client_token": 5}}, id="login-token-int"),
    pytest.param("get", "GET", KV_DATA_URL, {"data": []}, id="get-data-list"),
    pytest.param("get", "GET", KV_DATA_URL, {"data": {"data": "x"}}, id="get-data-data-str"),
    pytest.param("get", "GET", KV_DATA_URL, {"data": {"data": {"a": "b"}, "metadata": []}}, id="get-metadata-list"),
    pytest.param("version", "GET", f"{KV_DATA_URL}?version=2", {"data": {"data": ["x"]}}, id="version-data-list"),
    pytest.param("metadata", "GET", KV_META_URL, {"data": []}, id="metadata-data-list"),
    pytest.param("metadata", "GET", KV_META_URL, {"data": {"versions": []}}, id="metadata-versions-list"),
    pytest.param("versions", "GET", KV_META_URL, {"data": {"versions": {"1": []}}}, id="versions-entry-list"),
    pytest.param(
        "metadata", "GET", KV_META_URL, {"data": {"versions": {}, "custom_metadata": ["x"]}}, id="metadata-tags-list"
    ),
    pytest.param("list", "LIST", KV_LIST_URL, {"data": []}, id="list-data-list"),
    pytest.param("list", "LIST", KV_LIST_URL, {"data": {"keys": "abc"}}, id="list-keys-str"),
    pytest.param("list", "LIST", KV_LIST_URL, {"data": {"keys": [1]}}, id="list-key-int"),
    pytest.param("create", "POST", KV_DATA_URL, {"data": []}, id="create-data-list"),
]


@pytest.mark.parametrize(("operation", "method", "url", "body"), HOSTILE_ANSWERS)
def test_a_hostile_answer_raises_provider_error(httpx_mock, operation, method, url, body):
    """Every parse helper turns an answer of the wrong structure into ProviderError, never AttributeError."""
    if operation == "login":
        provider = OpenBaoProvider(
            OpenBaoConfig(address=VAULT_ADDR, auth_method="approle", role_id="role", secret_id="secret")
        )
    else:
        provider = OpenBaoProvider(OpenBaoConfig(address=VAULT_ADDR, auth_method="token", token=VAULT_TOKEN))
    httpx_mock.add_response(method=method, url=url, json=body)
    calls = {
        "login": lambda: provider.get_sync("secret/myapp"),
        "get": lambda: provider.get_sync("secret/myapp"),
        "version": lambda: provider.get_version_sync("secret/myapp", "2"),
        "metadata": lambda: provider.get_metadata_sync("secret/myapp"),
        "versions": lambda: provider.list_versions_sync("secret/myapp"),
        "list": lambda: provider.list_sync(SecretFilter(prefix="secret/myapp")),
        "create": lambda: provider.create_sync("secret/myapp", b"x"),
    }
    with pytest.raises(ProviderError):
        calls[operation]()


@pytest.mark.parametrize("errors", [123, {"code": 1}, None], ids=["int", "object", "null"])
def test_a_create_error_body_of_the_wrong_structure_raises_provider_error(httpx_mock, errors):
    provider = OpenBaoProvider(OpenBaoConfig(address=VAULT_ADDR, auth_method="token", token=VAULT_TOKEN))
    httpx_mock.add_response(method="POST", url=KV_DATA_URL, status_code=400, json={"errors": errors})
    with pytest.raises(ProviderError):
        provider.create_sync("secret/myapp", b"x")


@pytest.mark.parametrize("lease", [10**20, True, -1], ids=["past-datetime", "bool", "negative"])
def test_a_lease_duration_out_of_range_logs_in_without_an_expiry(httpx_mock, lease):
    provider = OpenBaoProvider(
        OpenBaoConfig(address=VAULT_ADDR, auth_method="approle", role_id="role", secret_id="secret")
    )
    httpx_mock.add_response(
        method="POST", url=APPROLE_LOGIN_URL, json={"auth": {"client_token": "t", "lease_duration": lease}}
    )
    provider._authenticate_sync()
    assert provider._token == "t"
    assert provider._token_expires_at is None


@pytest.mark.parametrize(
    "prefix",
    ["secret", "secret/", "/secret", "secret/metadata", "secret/metadata/", "secret/data", "secret/data/"],
)
def test_a_bare_mount_lists_its_metadata_root(prefix):
    provider = OpenBaoProvider(OpenBaoConfig(address=VAULT_ADDR, token="made-up"))
    assert provider._normalize_list_path(prefix) == "/v1/secret/metadata/"


def test_a_provider_serves_one_event_loop_after_another():
    """A secret read under ``asyncio.run`` at startup must not break the service's own loop."""
    with running_fake_vault() as vault:
        vault.answer = lambda *_: (200, {"data": {"data": {"k": "v"}, "metadata": {"version": 1}}})
        provider = OpenBaoProvider(OpenBaoConfig(address=vault.url, token="made-up"))

        for _ in range(3):
            assert asyncio.run(provider.get_async("secret/app", "k")).data == b"v"
        assert len(provider._clients.live()) == 1
        asyncio.run(provider.close())
        assert provider._clients.live() == []


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_a_ca_that_cannot_be_loaded_is_a_provider_error(tmp_path, mode):
    provider = OpenBaoProvider(
        OpenBaoConfig(address="https://127.0.0.1:1", token="made-up", ca_cert=str(tmp_path / "none.pem"))
    )
    with pytest.raises(ProviderError, match="cannot load the CA"):
        provider.get_sync("secret/app") if mode == "sync" else asyncio.run(provider.get_async("secret/app"))


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_a_403_is_checked_with_the_token_it_was_sent_with(httpx_mock, mode):
    """A login on another thread would make an expired token look like a policy denial, which empties the cache."""
    config = OpenBaoConfig(address=VAULT_ADDR, auth_method="approle", role_id="made-up", secret_id="made-up")
    provider = OpenBaoProvider(config)
    provider._token = "expired"

    def refuse_as_another_thread_logs_in(request):
        provider._set_token_from_auth({"auth": {"client_token": "renewed"}})
        return httpx2.Response(403)

    httpx_mock.add_callback(refuse_as_another_thread_logs_in, method="GET", url=f"{VAULT_ADDR}/v1/secret/data/app")
    httpx_mock.add_response(url=LOOKUP_URL, match_headers={"X-Vault-Token": "expired"}, status_code=403)
    with pytest.raises(AuthenticationError, match="expired or revoked"):
        await provider.get_async("secret/data/app") if mode == "async" else provider.get_sync("secret/data/app")
    assert provider._token == "renewed", "the new token is kept"
    await provider.close()
