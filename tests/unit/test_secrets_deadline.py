#  Project:   scalo
#  File:      tests/unit/test_secrets_deadline.py
#  Purpose:   timeout_secs bounds a whole provider call, sync and async
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Each real SDK is pointed at a server that accepts a connection and never answers."""

import asyncio
import contextlib
import socket
import tempfile
import threading
import time
import weakref
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from scalo.secrets.manager import SecretsManager
from scalo.secrets.providers.base import NoAnswerError, deadline
from scalo.secrets.types import AWSConfig, AzureConfig, CacheConfig, GCPConfig, KubernetesConfig, OpenBaoConfig


@pytest.fixture
def silent_server(monkeypatch) -> Generator[int]:
    """Yield the port of a server that accepts and never writes."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(32)
    held: list[socket.socket] = []

    def accept() -> None:
        while True:
            try:
                held.append(server.accept()[0])
            except OSError:
                return

    accepting = threading.Thread(target=accept, daemon=True)
    accepting.start()
    yield server.getsockname()[1]
    # On Linux a close leaves the thread in accept(), and a shutdown wakes it.
    with contextlib.suppress(OSError):
        server.shutdown(socket.SHUT_RDWR)
    server.close()
    accepting.join(5)
    assert not accepting.is_alive()
    for connection in held:
        connection.close()


def _aws(port: int):
    pytest.importorskip("boto3")
    from scalo.secrets.providers.aws import AWSProvider

    return AWSProvider(
        AWSConfig(
            region="ap-southeast-2",
            endpoint_url=f"http://127.0.0.1:{port}",
            access_key_id="made-up",
            secret_access_key="made-up",
            timeout_secs=1,
        )
    )


def _azure(port: int):
    pytest.importorskip("azure.keyvault.secrets")
    from azure.core.credentials import AccessToken

    from scalo.secrets.providers.azure import AzureProvider

    class Credential:
        def get_token(self, *args, **kwargs):
            return AccessToken("made-up", 2**32)

    class AsyncCredential:
        async def get_token(self, *args, **kwargs):
            return AccessToken("made-up", 2**32)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def close(self):
            return None

    provider = AzureProvider(AzureConfig(vault_url=f"https://127.0.0.1:{port}", timeout_secs=1))
    provider._sync_credential = Credential
    provider._async_credential = AsyncCredential
    return provider


def _gcp(port: int):
    pytest.importorskip("google.cloud.secretmanager")
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import secretmanager

    from scalo.secrets.providers.gcp import GCPProvider

    provider = GCPProvider(GCPConfig(project_id="made-up", timeout_secs=1))
    provider._sync_client.held = secretmanager.SecretManagerServiceClient(
        credentials=AnonymousCredentials(),
        transport="rest",
        client_options={"api_endpoint": f"http://127.0.0.1:{port}"},
    )
    return provider


def _openbao(port: int):
    pytest.importorskip("httpx2")
    from scalo.secrets.providers.openbao import OpenBaoProvider

    return OpenBaoProvider(
        OpenBaoConfig(address=f"http://127.0.0.1:{port}", auth_method="token", token="made-up", timeout_secs=1)
    )


def _openbao_approle(port: int):
    pytest.importorskip("httpx2")
    from scalo.secrets.providers.openbao import OpenBaoProvider

    return OpenBaoProvider(
        OpenBaoConfig(
            address=f"http://127.0.0.1:{port}",
            auth_method="approle",
            role_id="made-up",
            secret_id="made-up",
            timeout_secs=1,
        )
    )


def _kubernetes(port: int):
    pytest.importorskip("httpx2")
    pytest.importorskip("stamina")
    from scalo.secrets.providers.kubernetes import KubernetesProvider

    folder = tempfile.TemporaryDirectory()
    token = Path(folder.name) / "token"
    token.write_text("made-up", encoding="utf-8")
    provider = KubernetesProvider(
        KubernetesConfig(
            secret_name="app",
            namespace="default",
            api_server=f"http://127.0.0.1:{port}",
            token_path=str(token),
            allow_insecure_http=True,
            ca_cert=None,
            timeout_secs=1,
        )
    )
    # The token is read at each call, so its directory lives as long as the provider.
    weakref.finalize(provider, folder.cleanup)
    return provider


@pytest.mark.parametrize(
    ("build", "call"),
    [
        (_aws, "get_sync"),
        (_aws, "get_async"),
        (_aws, "list_sync"),
        (_azure, "get_sync"),
        (_azure, "get_async"),
        (_gcp, "get_sync"),
        (_openbao, "get_sync"),
        (_openbao, "get_async"),
        (_kubernetes, "get_sync"),
        (_kubernetes, "get_async"),
    ],
    ids=lambda value: getattr(value, "__name__", value).lstrip("_"),
)
def test_a_call_to_a_silent_server_ends_at_timeout_secs(silent_server, build, call):
    provider = build(silent_server)
    method = getattr(provider, call)
    args = () if call.startswith("list") else ("app",)
    started = time.monotonic()

    with pytest.raises(NoAnswerError, match="no answer within 1s"):
        if call.endswith("async"):
            asyncio.run(method(*args))
        else:
            method(*args)

    assert time.monotonic() - started < 10


@pytest.mark.parametrize("build", [_openbao, _openbao_approle, _kubernetes])
def test_a_batch_from_a_silent_server_stops_early(silent_server, build):
    manager = SecretsManager(
        providers={"silent": build(silent_server)}, cache=CacheConfig(enabled=False), batch_concurrency=4
    )
    started = time.monotonic()

    assert asyncio.run(manager.batch_get([f"app-{n}" for n in range(60)], provider="silent")) == {}

    # Each of the 15 rounds would take a second.
    assert 1 <= time.monotonic() - started < 10


async def test_only_the_deadline_running_out_is_reported_as_no_answer():
    """A cancelled caller and an SDK's own timeout each keep their error."""

    class Provider:
        name = "made-up"
        _config = SimpleNamespace(timeout_secs=30)

        @deadline
        async def call(self, waiting: asyncio.Event | None) -> None:
            if waiting is None:
                raise TimeoutError("the SDK's own")
            waiting.set()
            await asyncio.Event().wait()

        @deadline
        def call_sync(self) -> None:
            raise TimeoutError("the SDK's own")

    with pytest.raises(TimeoutError, match="the SDK's own"):
        await Provider().call(None)
    with pytest.raises(TimeoutError, match="the SDK's own"):
        Provider().call_sync()

    waiting = asyncio.Event()
    task = asyncio.create_task(Provider().call(waiting))
    await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_a_sync_write_slower_than_timeout_secs_reports_what_it_did():
    """Given up on, it would still change the secret after its caller was told it failed."""

    class Slow(BaseHTTPRequestHandler):
        def _answer(self, body: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            time.sleep(1.5)
            self._answer(b'{"name": "projects/made-up/secrets/app/versions/2"}')

        def do_GET(self) -> None:
            self._answer(b'{"name": "projects/made-up/secrets/app"}')

        def log_message(self, format: str, *args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        written = _gcp(server.server_port).update_sync("app", b"made-up-value")
    finally:
        server.shutdown()
        server.server_close()

    assert written.version == "2"
