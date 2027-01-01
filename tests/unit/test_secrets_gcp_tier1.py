# Project:   scalo
# File:      tests/unit/test_secrets_gcp_tier1.py
# Purpose:   Unit tests for GCP Secret Manager Tier 1 + Tier 2 helpers
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Unit tests for GCP Secret Manager Tier 1 + Tier 2 helpers.

GCP Secret Manager has no official emulator. Coverage strategy:

- **Pure-logic helpers** are tested here (resource-name builders, filter
  translation, metadata mapping, datetime conversion).
- **Calls** go through the real SDK clients to a gRPC fake
  (tests/common/fake_gcp_secrets.py).
- **Live behaviour** is exercised by ``tests/integration/test_secrets_cloud_providers.py``
  with the existing ``@requires_gcp`` skip marker -- runs against real GCP
  when ADC creds are present.
"""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from scalo.secrets.exceptions import ProviderError, SecretAlreadyExistsError, SecretPermissionError
from scalo.secrets.providers.base import LoopClients
from scalo.secrets.providers.gcp import GCP_AVAILABLE, GCPProvider
from scalo.secrets.types import GCPConfig, SecretFilter

pytestmark = pytest.mark.skipif(not GCP_AVAILABLE, reason="google-cloud-secret-manager not installed")


PROJECT = "hyperi-test-project"


@pytest.fixture
def provider() -> GCPProvider:
    return GCPProvider(GCPConfig(project_id=PROJECT))


# -------------------------------------------------------------------------
# Resource name builders
# -------------------------------------------------------------------------


class TestResourceNames:
    def test_parent(self, provider):
        assert provider._parent() == f"projects/{PROJECT}"

    def test_secret_name_from_short_path(self, provider):
        assert provider._secret_name("hyperi-test") == f"projects/{PROJECT}/secrets/hyperi-test"

    def test_secret_name_from_full_resource(self, provider):
        assert provider._secret_name(f"projects/other/secrets/foo") == "projects/other/secrets/foo"

    def test_secret_name_strips_versions_suffix(self, provider):
        assert provider._secret_name("projects/other/secrets/foo/versions/3") == "projects/other/secrets/foo"

    def test_version_resource_name_short(self, provider):
        assert (
            provider._version_resource_name("hyperi-test", "5") == f"projects/{PROJECT}/secrets/hyperi-test/versions/5"
        )

    def test_version_resource_name_latest(self, provider):
        assert (
            provider._version_resource_name("hyperi-test", "latest")
            == f"projects/{PROJECT}/secrets/hyperi-test/versions/latest"
        )

    def test_version_name_legacy_helper_short(self, provider):
        # _version_name (used by get_sync) appends /versions/latest if absent
        assert provider._version_name("hyperi-test") == f"projects/{PROJECT}/secrets/hyperi-test/versions/latest"


class TestShortName:
    def test_strips_full_resource(self):
        assert GCPProvider._short_name("projects/p/secrets/foo") == "foo"

    def test_strips_full_resource_with_version(self):
        assert GCPProvider._short_name("projects/p/secrets/foo/versions/3") == "foo"

    def test_returns_bare_name_unchanged(self):
        assert GCPProvider._short_name("foo") == "foo"


# -------------------------------------------------------------------------
# Filter translation
# -------------------------------------------------------------------------


class TestBuildFilter:
    def test_no_filter(self):
        assert GCPProvider._build_filter(None) == ""

    def test_empty_filter(self):
        assert GCPProvider._build_filter(SecretFilter()) == ""

    def test_prefix_only(self):
        assert GCPProvider._build_filter(SecretFilter(prefix="hyperi")) == "name:hyperi"

    def test_tags_only(self):
        result = GCPProvider._build_filter(SecretFilter(tags={"env": "prod"}))
        assert result == "labels.env=prod"

    def test_prefix_and_tags_joined(self):
        result = GCPProvider._build_filter(SecretFilter(prefix="hyperi", tags={"env": "prod"}))
        assert "name:hyperi" in result
        assert "labels.env=prod" in result
        assert " AND " in result


class TestPostFilter:
    def test_no_filter_sorts(self, provider):
        assert provider._post_filter(["zeta", "alpha", "mu"], None) == ["alpha", "mu", "zeta"]

    def test_pattern_filters_and_sorts(self, provider):
        names = ["api_key", "api_secret", "password"]
        assert provider._post_filter(names, SecretFilter(pattern="api*")) == ["api_key", "api_secret"]

    @pytest.mark.parametrize("prefix", ["db-", f"projects/{PROJECT}/secrets/db-"], ids=["short", "full"])
    def test_a_prefix_matches_only_the_start(self, provider, prefix):
        names = ["old-db-password", "db-password"]
        assert provider._post_filter(names, SecretFilter(prefix=prefix)) == ["db-password"]

    def test_no_pattern_sorts(self, provider):
        assert provider._post_filter(["b", "a"], SecretFilter()) == ["a", "b"]


# -------------------------------------------------------------------------
# Metadata mapping
# -------------------------------------------------------------------------


def _fake_secret(name: str, *, labels: dict | None = None, create_time: datetime | None = None):
    """Build a SimpleNamespace that mimics google.cloud.secretmanager_v1.types.Secret enough for our mapper."""
    return SimpleNamespace(
        name=name,
        labels=labels or {},
        create_time=create_time or datetime(2025, 1, 15, tzinfo=UTC),
        expire_time=None,
    )


def _fake_version(
    name: str, *, create_time: datetime | None = None, destroy_time: datetime | None = None, state: str = "ENABLED"
):
    return SimpleNamespace(
        name=name,
        create_time=create_time or datetime(2025, 2, 1, tzinfo=UTC),
        destroy_time=destroy_time,
        state=state,
    )


class TestSecretToMetadata:
    def test_basic_mapping(self, provider):
        secret = _fake_secret(f"projects/{PROJECT}/secrets/foo", labels={"env": "prod", "team": "platform"})
        meta = provider._secret_to_metadata(secret)
        assert meta.name == "foo"
        assert meta.tags == {"env": "prod", "team": "platform"}
        assert meta.source == "gcp"
        assert meta.created_at is not None

    def test_no_labels_means_no_tags(self, provider):
        secret = _fake_secret(f"projects/{PROJECT}/secrets/foo", labels={})
        meta = provider._secret_to_metadata(secret)
        assert meta.tags is None

    def test_version_count_passed_through(self, provider):
        secret = _fake_secret(f"projects/{PROJECT}/secrets/foo")
        meta = provider._secret_to_metadata(secret, version_count=5)
        assert meta.version_count == 5


class TestVersionToMetadata:
    def test_extracts_version_id(self, provider):
        v = _fake_version(f"projects/{PROJECT}/secrets/versions/versions/3")
        meta = provider._version_to_metadata(v, f"projects/{PROJECT}/secrets/foo")
        assert meta.version == "3"
        assert meta.name == "foo"
        assert meta.source == "gcp"

    def test_destroy_time_overrides_updated_at(self, provider):
        destroy = datetime(2025, 3, 1, tzinfo=UTC)
        v = _fake_version(f"projects/{PROJECT}/secrets/foo/versions/2", destroy_time=destroy)
        meta = provider._version_to_metadata(v, f"projects/{PROJECT}/secrets/foo")
        assert meta.updated_at == destroy


# -------------------------------------------------------------------------
# Datetime conversion
# -------------------------------------------------------------------------


class TestDatetimeFromProtobuf:
    def test_none_returns_none(self):
        assert GCPProvider._dt_from_protobuf(None) is None

    def test_naive_datetime_gets_utc(self):
        naive = datetime(2025, 1, 15, 12, 0, 0)
        result = GCPProvider._dt_from_protobuf(naive)
        assert result is not None
        assert result.tzinfo is not None

    def test_aware_datetime_preserved(self):
        aware = datetime(2025, 1, 15, 12, 0, 0, tzinfo=UTC)
        assert GCPProvider._dt_from_protobuf(aware) == aware

    def test_seconds_nanos_object(self):
        ts = SimpleNamespace(seconds=1737000000, nanos=500_000_000)
        result = GCPProvider._dt_from_protobuf(ts)
        assert result is not None
        assert result.tzinfo is UTC


# -------------------------------------------------------------------------
# Permission hint
# -------------------------------------------------------------------------


class TestPermissionHint:
    def test_format(self, provider):
        assert provider._gcp_hint("create") == "check IAM role for secretmanager.secrets.create"

    def test_includes_operation(self, provider):
        assert "delete" in provider._gcp_hint("delete")


# -------------------------------------------------------------------------
# Payload extraction (existing helper exercised via Tier 2 path)
# -------------------------------------------------------------------------


class TestParsePayload:
    def test_no_key_returns_raw(self, provider):
        assert provider._parse_payload(b"raw bytes", "secret/foo", None) == b"raw bytes"

    def test_extract_key_from_json(self, provider):
        result = provider._parse_payload(b'{"api_key": "xyz", "other": "abc"}', "secret/foo", "api_key")
        assert result == b"xyz"

    def test_missing_key_raises(self, provider):
        from scalo.secrets.exceptions import SecretNotFoundError

        with pytest.raises(SecretNotFoundError):
            provider._parse_payload(b'{"a": 1}', "secret/foo", "b")

    def test_invalid_json_raises(self, provider):
        from scalo.secrets.exceptions import ProviderError

        with pytest.raises(ProviderError):
            provider._parse_payload(b"not json", "secret/foo", "key")


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_an_outage_is_not_a_permission_error(provider, mode):
    """The manager drops a cached value on a permission error and serves it stale on any other failure."""
    from google.api_core.exceptions import ServiceUnavailable

    raised = ServiceUnavailable("made up")

    class Client:
        def access_secret_version(self, request):
            raise raised

    class AsyncClient:
        async def access_secret_version(self, request):
            raise raised

    provider._sync_client.held = Client()
    provider._clients = LoopClients(AsyncClient, provider._close_async_client)
    with pytest.raises(ProviderError) as caught:
        provider.get_sync("app") if mode == "sync" else await provider.get_async("app")
    assert type(caught.value) is ProviderError


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_metadata_names_the_newest_enabled_version(provider, mode):
    """The SDK's state is an int enum, whose ``str`` is the number."""
    from google.cloud import secretmanager_v1 as sm

    name = f"projects/{PROJECT}/secrets/app"
    versions = [
        sm.SecretVersion(name=f"{name}/versions/3", state=sm.SecretVersion.State.DISABLED),
        sm.SecretVersion(name=f"{name}/versions/2", state=sm.SecretVersion.State.ENABLED),
        sm.SecretVersion(name=f"{name}/versions/1", state=sm.SecretVersion.State.ENABLED),
    ]

    class Client:
        def get_secret(self, request):
            return sm.Secret(name=name)

        def list_secret_versions(self, request):
            return versions

    class AsyncClient:
        async def get_secret(self, request):
            return sm.Secret(name=name)

        async def list_secret_versions(self, request):
            async def pages():
                for version in versions:
                    yield version

            return pages()

    provider._sync_client.held = Client()
    provider._clients = LoopClients(AsyncClient, provider._close_async_client)
    meta = provider.get_metadata_sync("app") if mode == "sync" else await provider.get_metadata_async("app")
    assert (meta.version, meta.version_count) == ("2", 3)


# -------------------------------------------------------------------------
# Calls to a gRPC fake, through the real SDK clients
# -------------------------------------------------------------------------


@pytest.fixture
def fake():
    from common.fake_gcp_secrets import running_fake_secret_manager

    with running_fake_secret_manager() as running:
        yield running


def _call(provider, mode: str, method: str, *args):
    """Call ``method`` on ``provider``, an async one on an event loop of its own."""
    if mode == "sync":
        return getattr(provider, f"{method}_sync")(*args)

    async def call_then_close():
        try:
            return await getattr(provider, f"{method}_async")(*args)
        finally:
            await provider._clients.close()

    return asyncio.run(call_then_close())


_MODES = pytest.mark.parametrize("mode", ["sync", "async"])
_OPERATIONS = [
    ("list", ()),
    ("get", ("app",)),
    ("get_metadata", ("app",)),
    ("create", ("app", b"made-up")),
    ("update", ("app", b"made-up")),
    ("delete", ("app",)),
    ("get_version", ("app", "1")),
    ("list_versions", ("app",)),
]


@_MODES
def test_each_operation_reaches_secret_manager(fake, mode):
    """Each async call runs on a loop of its own, which one client shared by every loop could not serve."""
    from common.fake_gcp_secrets import provider_for

    provider = provider_for(fake)
    created = _call(provider, mode, "create", "app", b"one", {"env": "prod"})
    updated = _call(provider, mode, "update", "app", b"two")
    assert (created.version, created.tags) == ("1", {"env": "prod"})
    assert (updated.version, updated.tags) == ("2", {"env": "prod"})
    assert _call(provider, mode, "get", "app").data == b"two"
    assert _call(provider, mode, "get_version", "app", "1").data == b"one"
    assert _call(provider, mode, "get_metadata", "app").version_count == 2
    assert len(_call(provider, mode, "list_versions", "app")) == 2
    fake.values["projects/made-up/secrets/old-app"] = [b"other"]
    assert _call(provider, mode, "list", SecretFilter(prefix="app")) == ["app"]
    _call(provider, mode, "delete", "app")
    assert _call(provider, mode, "list") == ["old-app"]


@_MODES
@pytest.mark.parametrize(("method", "args"), _OPERATIONS, ids=[name for name, _ in _OPERATIONS])
@pytest.mark.parametrize(("status", "denied"), [("PERMISSION_DENIED", True), ("UNAUTHENTICATED", False)])
def test_only_an_iam_refusal_is_a_permission_error(fake, mode, method, args, status, denied):
    """An IAM hint is no help to a caller whose credentials expired."""
    import grpc
    from common.fake_gcp_secrets import _RPCS, provider_for

    fake.fail = dict.fromkeys(_RPCS, getattr(grpc.StatusCode, status))
    with pytest.raises(ProviderError) as caught:
        _call(provider_for(fake), mode, method, *args)
    assert isinstance(caught.value, SecretPermissionError) is denied
    assert ("authentication error" in str(caught.value)) is not denied


@_MODES
@pytest.mark.parametrize(
    ("status", "error"),
    [
        ("INVALID_ARGUMENT", ProviderError),
        ("UNAUTHENTICATED", ProviderError),
        ("PERMISSION_DENIED", SecretPermissionError),
    ],
)
def test_a_create_that_writes_no_value_says_the_secret_exists(fake, mode, status, error):
    import grpc
    from common.fake_gcp_secrets import provider_for

    provider = provider_for(fake)
    fake.fail = {"AddSecretVersion": getattr(grpc.StatusCode, status)}
    with pytest.raises(error, match="the secret now exists and may hold no value, so set it with update") as caught:
        _call(provider, mode, "create", "app", b"made-up")
    assert type(caught.value) is error

    fake.fail = {}
    with pytest.raises(SecretAlreadyExistsError):
        _call(provider, mode, "create", "app", b"made-up")
    _call(provider, mode, "update", "app", b"made-up")
    assert _call(provider, mode, "get", "app").data == b"made-up"


@pytest.mark.parametrize(
    ("method", "stuck", "says"),
    [
        ("create", "CreateSecret", "no answer within 60s$"),
        ("create", "AddSecretVersion", "the secret now exists and may hold no value, so set it with update"),
        ("update", "GetSecret", "the new value is written"),
        ("update", "AddSecretVersion", "no answer within 60s$"),
    ],
    ids=["create-unknown", "create-no-value", "update-written", "update-unknown"],
)
async def test_a_write_out_of_time_says_what_it_had_done(fake, monkeypatch, method, stuck, says):
    """The sync writes have no deadline of their own."""
    from common.fake_gcp_secrets import provider_for

    from scalo.secrets.providers.base import NoAnswerError

    if method == "update":
        fake.values["projects/made-up/secrets/app"] = [b"one"]
    fake.stuck = {stuck}
    provider = provider_for(fake)
    timeout, limits = asyncio.timeout, []

    def remembered(delay):
        limits.append(timeout(delay))
        return limits[-1]

    monkeypatch.setattr(asyncio, "timeout", remembered)
    write = asyncio.create_task(getattr(provider, f"{method}_async")("app", b"made-up"))
    # The deadline ends once the stuck call has arrived, however long the call before it took.
    assert await asyncio.to_thread(fake.arrived.wait, 30)
    limits[0].reschedule(asyncio.get_running_loop().time())
    with pytest.raises(NoAnswerError, match=says):
        await write
    await provider.close()


@_MODES
@pytest.mark.parametrize("status", ["PERMISSION_DENIED", "INTERNAL"])
def test_an_update_that_cannot_read_the_secret_back_still_succeeds(fake, mode, status):
    """A retry of an update reported as failed adds one more version."""
    import grpc
    from common.fake_gcp_secrets import provider_for

    fake.values["projects/made-up/secrets/app"] = [b"one"]
    fake.fail = {"GetSecret": getattr(grpc.StatusCode, status)}
    meta = _call(provider_for(fake), mode, "update", "app", b"two")
    assert (meta.name, meta.version, meta.tags) == ("app", "2", None)
    assert fake.values["projects/made-up/secrets/app"] == [b"one", b"two"]


def test_an_async_call_works_on_each_event_loop_with_no_close_between(fake):
    from common.fake_gcp_secrets import provider_for

    fake.values["projects/made-up/secrets/app"] = [b"made-up"]
    provider = provider_for(fake)
    for _ in range(3):
        assert asyncio.run(provider.get_async("app")).data == b"made-up"
    assert len(provider._clients.live()) == 1


def test_close_closes_both_grpc_channels(fake):
    from common.fake_gcp_secrets import provider_for

    fake.values["projects/made-up/secrets/app"] = [b"made-up"]
    provider = provider_for(fake)
    request = {"name": "projects/made-up/secrets/app"}

    async def use_then_close():
        assert (await provider.get_async("app")).data == b"made-up"
        [client] = provider._clients.live()
        await provider.close()
        with pytest.raises(UsageError, match="closed"):
            await client.transport.access_secret_version(service.AccessSecretVersionRequest(request), metadata=())

    from google.cloud.secretmanager_v1.types import service
    from grpc.aio import UsageError

    assert provider.get_sync("app").data == b"made-up"
    channel = provider._get_sync_client().transport
    asyncio.run(use_then_close())
    assert provider._sync_client.held is None
    assert provider._clients.live() == []
    with pytest.raises(ValueError, match="closed channel"):
        channel.access_secret_version(service.AccessSecretVersionRequest(request), metadata=())
