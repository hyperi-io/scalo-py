#  Project:   scalo
#  File:      tests/unit/test_secrets_provider_clients.py
#  Purpose:   Each provider builds one sync client, whatever number of threads ask, and closes it
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The sync client of each networked provider: one for every thread, and none after ``close``."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from scalo.secrets.providers.base import SharedClient
from scalo.secrets.types import AWSConfig, AzureConfig, GCPConfig, KubernetesConfig, OpenBaoConfig


def _aws():
    pytest.importorskip("boto3")
    from scalo.secrets.providers import aws

    config = AWSConfig(region="ap-southeast-2", access_key_id="made-up", secret_access_key="made-up")
    return aws.AWSProvider(config), "_get_client_kwargs"


def _azure():
    pytest.importorskip("azure.identity")
    pytest.importorskip("azure.keyvault.secrets")
    from scalo.secrets.providers import azure

    return azure.AzureProvider(AzureConfig(vault_url="https://made-up.vault.azure.net/")), "_sync_credential"


def _gcp():
    pytest.importorskip("google.cloud.secretmanager")
    from google.auth.credentials import AnonymousCredentials

    from scalo.secrets.providers import gcp

    provider = gcp.GCPProvider(GCPConfig(project_id="made-up"))
    provider._credentials = AnonymousCredentials
    return provider, "_credentials"


def _kubernetes():
    pytest.importorskip("httpx2")
    pytest.importorskip("stamina")
    from scalo.secrets.providers import kubernetes

    config = KubernetesConfig(secret_name="app", namespace="default", api_server="https://127.0.0.1:1", ca_cert=None)
    return kubernetes.KubernetesProvider(config), "_base_url"


def _openbao():
    pytest.importorskip("httpx2")
    from scalo.secrets.providers import openbao

    config = OpenBaoConfig(address="http://127.0.0.1:1", auth_method="token", token="made-up")
    return openbao.OpenBaoProvider(config), "_get_base_headers"


_PROVIDERS = pytest.mark.parametrize(
    "build", [_aws, _azure, _gcp, _kubernetes, _openbao], ids=lambda f: f.__name__.lstrip("_")
)


def _count_closes(provider) -> list[object]:
    """Collect each client the provider closes."""
    closed = []
    shared = provider._sync_client
    original = shared._close

    def close(client):
        closed.append(client)
        original(client)

    shared._close = close
    return closed


@_PROVIDERS
def test_threads_racing_for_the_sync_client_share_one_and_close_closes_it(build):
    """A client that loses the race is closed at once."""
    provider, _ = build()
    closed = _count_closes(provider)
    built: list[object] = []
    build_client = provider._sync_client._build
    building: list[int] = []
    two_building = threading.Event()

    def build_beside_another():
        building.append(threading.get_ident())
        if len(building) > 1:
            two_building.set()
        assert two_building.wait(timeout=30)
        client = build_client()
        built.append(client)
        return client

    provider._sync_client._build = build_beside_another
    threads = 8
    with ThreadPoolExecutor(threads) as pool:
        clients = [
            future.result(timeout=60) for future in [pool.submit(provider._get_sync_client) for _ in range(threads)]
        ]

    assert len({id(client) for client in clients}) == 1
    assert len(closed) == len(built) - 1 > 0
    assert clients[0] not in closed
    asyncio.run(provider.close())
    assert provider._sync_client.held is None
    assert closed[-1] is clients[0]
    assert len(closed) == len(built)


@_PROVIDERS
def test_close_does_not_wait_for_a_client_still_being_built(build):
    """An SDK can take minutes to find credentials, and a shutdown would stop every task that long."""
    provider, step = build()
    original = getattr(provider, step)
    building, release = threading.Event(), threading.Event()

    def stuck(*args):
        building.set()
        assert release.wait(timeout=30)
        return original(*args)

    setattr(provider, step, stuck)
    with ThreadPoolExecutor(1) as pool:
        late = pool.submit(provider._get_sync_client)
        try:
            assert building.wait(timeout=10)
            asyncio.run(asyncio.wait_for(provider.close(), timeout=10))
            assert not late.done()
        finally:
            release.set()
        client = late.result(timeout=30)
    assert provider._sync_client.held is None, "a client finished after close is not kept open"
    setattr(provider, step, original)
    assert provider._get_sync_client() is not client
    provider._sync_client._close(client)
    asyncio.run(provider.close())


def test_a_thread_that_loses_the_race_never_gets_a_client_closed_meanwhile():
    built: list[str] = []
    closed: list[str] = []

    def build() -> str:
        name = f"client-{len(built)}"
        built.append(name)
        if name == "client-0":
            assert shared.get() == "client-1"
        return name

    def close(name: str) -> None:
        closed.append(name)
        if name == "client-0":
            shared.close()

    shared = SharedClient(build, close)
    assert shared.get() == "client-2"
    assert closed == ["client-0", "client-1"]


async def test_the_gcp_async_client_is_built_from_the_configured_credentials():
    """Every other test hands the provider a client of its own."""
    provider, _ = _gcp()
    credentials = provider._credentials()
    provider._credentials = lambda: credentials
    assert provider._get_async_client().transport._credentials is credentials
    await provider.close()


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_a_login_during_a_build_reaches_the_client_built_with_the_old_token(mode):
    provider, _ = _openbao()
    headers = provider._get_base_headers

    def login_after_the_token_is_read():
        read = headers()
        provider._set_token_from_auth({"auth": {"client_token": "renewed"}})
        return read

    provider._get_base_headers = login_after_the_token_is_read
    client = provider._get_sync_client() if mode == "sync" else await provider._get_async_client()
    assert client.headers["X-Vault-Token"] == "renewed"
    await provider.close()
