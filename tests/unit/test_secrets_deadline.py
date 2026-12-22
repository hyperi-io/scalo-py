#  Project:   scalo
#  File:      tests/unit/test_secrets_deadline.py
#  Purpose:   timeout_secs bounds a whole provider call, sync and async
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Each real SDK is pointed at a server that accepts a connection and never answers."""

import asyncio
import socket
import threading
import time
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from scalo.secrets.exceptions import ProviderError
from scalo.secrets.types import AWSConfig, AzureConfig, GCPConfig


@pytest.fixture
def silent_server() -> Generator[int]:
    """Yield the port of a server that accepts and never writes."""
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

    threading.Thread(target=accept, daemon=True).start()
    yield server.getsockname()[1]
    for connection in held:
        connection.close()
    server.close()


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
    provider._sync_client = secretmanager.SecretManagerServiceClient(
        credentials=AnonymousCredentials(),
        transport="rest",
        client_options={"api_endpoint": f"http://127.0.0.1:{port}"},
    )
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
    ],
    ids=lambda value: getattr(value, "__name__", value).lstrip("_"),
)
def test_a_call_to_a_silent_server_ends_at_timeout_secs(silent_server, build, call):
    provider = build(silent_server)
    method = getattr(provider, call)
    args = () if call.startswith("list") else ("app",)
    started = time.monotonic()

    with pytest.raises(ProviderError, match="no answer within 1s"):
        if call.endswith("async"):
            asyncio.run(method(*args))
        else:
            method(*args)

    assert time.monotonic() - started < 10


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
