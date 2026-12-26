#  Project:   scalo
#  File:      tests/common/fake_gcp_secrets.py
#  Purpose:   Local gRPC fake of GCP Secret Manager
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""An in-memory Secret Manager on a localhost gRPC port, called through the real SDK clients.

``fail`` maps an RPC name to the status it answers with, and one in ``stuck`` sets ``arrived`` and answers
only once ``release`` is set. A ``name:`` filter matches anywhere in the name, as
<https://cloud.google.com/secret-manager/docs/filtering> describes.
"""

import threading
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import grpc
from google.cloud import secretmanager
from google.cloud.secretmanager_v1.services.secret_manager_service import transports
from google.cloud.secretmanager_v1.types import resources, service

from scalo.secrets.providers.base import LoopClients
from scalo.secrets.providers.gcp import GCPProvider
from scalo.secrets.types import GCPConfig

_SERVICE = "google.cloud.secretmanager.v1.SecretManagerService"


@dataclass
class FakeSecretManager:
    """The stored values by secret name, oldest first, their labels, and the RPCs that fail or never answer."""

    address: str = ""
    values: dict[str, list[bytes]] = field(default_factory=dict)
    labels: dict[str, dict[str, str]] = field(default_factory=dict)
    fail: dict[str, grpc.StatusCode] = field(default_factory=dict)
    stuck: set[str] = field(default_factory=set)
    arrived: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    providers: list[GCPProvider] = field(default_factory=list)

    def _stored(self, name: str, context: grpc.ServicerContext) -> list[bytes]:
        if name not in self.values:
            context.abort(grpc.StatusCode.NOT_FOUND, f"{name} not found")
        return self.values[name]

    def create_secret(self, request: service.CreateSecretRequest, context: grpc.ServicerContext) -> resources.Secret:
        name = f"{request.parent}/secrets/{request.secret_id}"
        if name in self.values:
            context.abort(grpc.StatusCode.ALREADY_EXISTS, f"{name} exists")
        self.values[name] = []
        self.labels[name] = dict(request.secret.labels)
        return resources.Secret(name=name, labels=self.labels[name])

    def add_secret_version(
        self, request: service.AddSecretVersionRequest, context: grpc.ServicerContext
    ) -> resources.SecretVersion:
        stored = self._stored(request.parent, context)
        stored.append(request.payload.data)
        return resources.SecretVersion(name=f"{request.parent}/versions/{len(stored)}")

    def get_secret(self, request: service.GetSecretRequest, context: grpc.ServicerContext) -> resources.Secret:
        self._stored(request.name, context)
        return resources.Secret(name=request.name, labels=self.labels.get(request.name))

    def access_secret_version(
        self, request: service.AccessSecretVersionRequest, context: grpc.ServicerContext
    ) -> service.AccessSecretVersionResponse:
        name, _, version = request.name.partition("/versions/")
        stored = self._stored(name, context)
        number = len(stored) if version == "latest" else int(version)
        if not 1 <= number <= len(stored):
            context.abort(grpc.StatusCode.NOT_FOUND, f"{name} has no version {version}")
        return service.AccessSecretVersionResponse(
            name=f"{name}/versions/{number}", payload=resources.SecretPayload(data=stored[number - 1])
        )

    def list_secrets(
        self, request: service.ListSecretsRequest, context: grpc.ServicerContext
    ) -> service.ListSecretsResponse:
        wanted = request.filter.removeprefix("name:")
        return service.ListSecretsResponse(
            secrets=[resources.Secret(name=name) for name in self.values if wanted in name.rpartition("/")[2]]
        )

    def list_secret_versions(
        self, request: service.ListSecretVersionsRequest, context: grpc.ServicerContext
    ) -> service.ListSecretVersionsResponse:
        stored = self._stored(request.parent, context)
        return service.ListSecretVersionsResponse(
            versions=[resources.SecretVersion(name=f"{request.parent}/versions/{n + 1}") for n in range(len(stored))]
        )

    def delete_secret(self, request: service.DeleteSecretRequest, context: grpc.ServicerContext) -> None:
        self._stored(request.name, context)
        del self.values[request.name]


_RPCS: dict[str, tuple[Callable[..., Any], Any]] = {
    "CreateSecret": (FakeSecretManager.create_secret, service.CreateSecretRequest),
    "AddSecretVersion": (FakeSecretManager.add_secret_version, service.AddSecretVersionRequest),
    "GetSecret": (FakeSecretManager.get_secret, service.GetSecretRequest),
    "AccessSecretVersion": (FakeSecretManager.access_secret_version, service.AccessSecretVersionRequest),
    "ListSecrets": (FakeSecretManager.list_secrets, service.ListSecretsRequest),
    "ListSecretVersions": (FakeSecretManager.list_secret_versions, service.ListSecretVersionsRequest),
    "DeleteSecret": (FakeSecretManager.delete_secret, service.DeleteSecretRequest),
}


def _handler(fake: FakeSecretManager, rpc: str) -> grpc.RpcMethodHandler:
    method, request_type = _RPCS[rpc]

    def answer(request: object, context: grpc.ServicerContext) -> object:
        if rpc in fake.stuck:
            fake.arrived.set()
            fake.release.wait(timeout=30)
        if status := fake.fail.get(rpc):
            context.abort(status, "made up")
        return method(fake, request, context) or b""

    return grpc.unary_unary_rpc_method_handler(
        answer,
        request_deserializer=request_type.deserialize,
        # An empty reply is DeleteSecret's, a google.protobuf.Empty.
        response_serializer=lambda reply: reply if isinstance(reply, bytes) else type(reply).serialize(reply),
    )


@contextmanager
def running_fake_secret_manager() -> Generator[FakeSecretManager]:
    """Serve Secret Manager on localhost until the block exits."""
    fake = FakeSecretManager()
    server = grpc.server(ThreadPoolExecutor(max_workers=4))
    server.add_generic_rpc_handlers(
        [grpc.method_handlers_generic_handler(_SERVICE, {rpc: _handler(fake, rpc) for rpc in _RPCS})]
    )
    fake.address = f"127.0.0.1:{server.add_insecure_port('127.0.0.1:0')}"
    server.start()
    try:
        yield fake
    finally:
        for provider in fake.providers:
            provider._sync_client.close()
        fake.release.set()
        server.stop(grace=None).wait(timeout=5)


def provider_for(fake: FakeSecretManager) -> GCPProvider:
    """A provider whose SDK clients call ``fake``, which no ``GCPConfig`` setting can name."""
    provider = GCPProvider(GCPConfig(project_id="made-up", timeout_secs=60))
    provider._sync_client.held = secretmanager.SecretManagerServiceClient(
        transport=transports.SecretManagerServiceGrpcTransport(channel=grpc.insecure_channel(fake.address))
    )
    fake.providers.append(provider)
    provider._clients = LoopClients(
        lambda: secretmanager.SecretManagerServiceAsyncClient(
            transport=transports.SecretManagerServiceGrpcAsyncIOTransport(
                channel=grpc.aio.insecure_channel(fake.address)
            )
        ),
        provider._close_async_client,
    )
    return provider
