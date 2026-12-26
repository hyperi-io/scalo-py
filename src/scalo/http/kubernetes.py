# Project:   scalo
# File:      http/kubernetes.py
# Purpose:   An httpx2 client for the Kubernetes API, with the pod's service account token and CA
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""Talk to the Kubernetes API from inside a pod with its service account.

The client reads the token on every request, because the kubelet rotates it, and checks
the API server against the service account's CA on the cnsa2 profile. Off a cluster, or
with no token mounted, :func:`in_cluster_client` returns None so a caller can skip the call.
"""

import os
import re
import ssl
from collections.abc import Generator
from pathlib import Path

import httpx2

from scalo.crypto import TlsException, ssl_context

__all__ = [
    "SERVICE_ACCOUNT",
    "ServiceAccountAuth",
    "ServiceAccountTokenError",
    "api_server_url",
    "in_cluster_client",
    "read_service_account_token",
]

SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
"""Where Kubernetes mounts a pod's service account: ``token``, ``ca.crt`` and ``namespace``."""

# RFC 6750 token68, which a JWT's base64url segments and dots fit inside.
_TOKEN68 = re.compile(r"[A-Za-z0-9\-._~+/]+=*")


class ServiceAccountTokenError(Exception):
    """The token file can't be read or holds no bearer token. The message names the file, never its content."""


def api_server_url(api_server: str | None = None) -> str | None:
    """Return ``api_server``, else the URL Kubernetes gives every pod, else None off a cluster."""
    if api_server:
        return api_server.rstrip("/")
    host = os.environ.get("KUBERNETES_SERVICE_HOST")
    port = os.environ.get("KUBERNETES_SERVICE_PORT")
    if not host or not port:
        return None
    if ":" in host:
        host = f"[{host}]"
    return f"https://{host}:{port}"


def read_service_account_token(path: Path | str) -> str:
    """Return the bearer token in ``path``.

    Raises:
        ServiceAccountTokenError: The file can't be read, is empty, or holds anything but a token68 token.
    """
    path = Path(path)
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError as e:
        raise ServiceAccountTokenError(f"service account token not readable at {path}: {e.strerror}") from None
    except UnicodeDecodeError:
        raise ServiceAccountTokenError(f"service account token at {path} is not UTF-8 text") from None
    if not token:
        raise ServiceAccountTokenError(f"service account token at {path} is empty")
    if not _TOKEN68.fullmatch(token):
        # httpx2 would quote a control character into its error, or raise on non-ASCII, either way the token.
        raise ServiceAccountTokenError(f"service account token at {path} holds characters a bearer token cannot")
    return token


class ServiceAccountAuth(httpx2.Auth):
    """Send the service account token, read fresh for each request."""

    def __init__(self, token_path: Path | str) -> None:
        """Read the token from ``token_path`` on each request."""
        self._path = Path(token_path)

    def auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response]:
        """Add ``Authorization: Bearer <token>`` to ``request``."""
        request.headers["Authorization"] = f"Bearer {read_service_account_token(self._path)}"
        yield request


def in_cluster_client(
    *,
    api_server: str | None = None,
    service_account: Path = SERVICE_ACCOUNT,
    tls_exception: TlsException | None = None,
    timeout: float = 5.0,
    headers: dict[str, str] | None = None,
    transport: httpx2.BaseTransport | None = None,
) -> httpx2.Client | None:
    """Return a client for the Kubernetes API, or None off a cluster or with no token mounted.

    Args:
        api_server: The API server URL. None takes the one Kubernetes gives every pod.
        service_account: The mounted service account directory.
        tls_exception: What the API server needs beyond the cnsa2 profile.
        timeout: Seconds a request may take.
        headers: Headers sent on every request, such as a merge-patch ``Content-Type``.
        transport: An httpx2 transport in place of the network, for tests.

    Raises:
        ssl.SSLError: The service account CA can't be loaded.
    """
    base_url = api_server_url(api_server)
    token_path = service_account / "token"
    if base_url is None or not token_path.is_file():
        return None
    ca = service_account / "ca.crt"
    try:
        verify = ssl_context(cafile=str(ca) if ca.is_file() else None, exception=tls_exception, connection=base_url)
    except OSError as e:
        raise ssl.SSLError(f"cannot load the Kubernetes CA {ca}: {e}") from e
    return httpx2.Client(
        base_url=base_url,
        auth=ServiceAccountAuth(token_path),
        verify=verify,
        timeout=timeout,
        headers={"Accept": "application/json", **(headers or {})},
        transport=transport,
    )
