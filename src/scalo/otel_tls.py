# Project:   scalo
# File:      src/scalo/otel_tls.py
# Purpose:   TLS for the OTLP exporters, on scalo's profiles
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""TLS for the OTLP exporters, from each one's ``tls`` section and the ``OTEL_EXPORTER_OTLP_*`` variables.

The http exporters run on ``requests``, so they get a session on :func:`scalo.crypto.ssl_context`. The
gRPC ones run on grpcio's own TLS, which has no setting for groups, suites or versions. They take the CA
and client certificate, and a warning says the profile isn't applied.
"""

import importlib.metadata
import os
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

# scalo._loguru rather than ``scalo.logger``: ``logger.setup()`` composes the span exporter.
from scalo._loguru import logger
from scalo.crypto import CryptoProfile
from scalo.crypto.client_tls import ClientTls
from scalo.otel_backoff import signal_env

if TYPE_CHECKING:  # pragma: no cover - typing only
    import ssl

    import grpc
    import requests

# Why an exporter takes none of these ``tls`` keys.
_REFUSED = {
    "pin_sha256": "the exporter checks the collector's chain and name, not a key pin",
    "server_name": "the exporter checks the endpoint's own name",
    "key_share": "OpenSSL sends its own key share",
}


def _settings(section: Any, signal: str, owner: str) -> ClientTls:
    """Read ``owner``'s section, with the OTel spec's certificate variables over it.

    ``OTEL_EXPORTER_OTLP_CERTIFICATE`` is the whole trust store, as the OTel SDK takes it.
    """
    tls = ClientTls.read(section, owner, refused=_REFUSED)
    ca, cert, key = (
        signal_env(signal, name)[0] or None for name in ("CERTIFICATE", "CLIENT_CERTIFICATE", "CLIENT_KEY")
    )
    if ca:
        tls = replace(tls, trust="bundle", ca_paths=(ca,))
    if cert:
        # A certificate with no key file is a PEM holding both.
        tls = replace(tls, client_cert_path=cert, client_key_path=key or cert)
    return tls


def _is_https(endpoint: str, section: Any, owner: str) -> bool:
    """Return whether ``endpoint`` runs TLS.

    Raises:
        ValueError: A ``tls`` section beside an endpoint that runs none.
    """
    if urlsplit(endpoint).scheme.lower() == "https":
        return True
    if section:
        raise ValueError(f"{owner}: a tls section needs an https:// endpoint")
    return False


def http_session(endpoint: str, section: Any, signal: str, owner: str) -> requests.Session | None:
    """Return the session an http exporter posts to ``endpoint`` through, or None for a plaintext one.

    Args:
        endpoint: The URL the exporter posts to.
        section: The exporter's ``tls`` section, or None.
        signal: ``TRACES`` or ``METRICS``, for the per-signal variables.
        owner: The config section holding ``tls``, which every error opens with.

    Raises:
        ValueError: The section is malformed, or sits beside an ``http://`` endpoint.
        OSError: A CA, certificate or key file can't be read.
    """
    if not _is_https(endpoint, section, owner):
        return None
    tls = _settings(section, signal, owner)
    session = _credential_session(signal)
    origin = f"https://{urlsplit(endpoint).netloc}/"
    if tls.exception is not None:
        # The exception is the collector's alone, so a redirect elsewhere runs on the plain profile.
        session.mount("https://", _adapter(replace(tls, exception=None).context(origin)))
    session.mount(origin if tls.exception is not None else "https://", _adapter(tls.context(origin)))
    return session


def grpc_credentials(endpoint: str, section: Any, signal: str, owner: str) -> grpc.ChannelCredentials | None:
    """Return the credentials a gRPC exporter dials ``endpoint`` with.

    None leaves them to the OTel SDK: for a plaintext endpoint, or with no ``tls`` section.

    Raises:
        ValueError: As :func:`http_session`, or a profile or exception, which gRPC can't apply.
        OSError: A CA, certificate or key file can't be read.
    """
    if not _is_https(endpoint, section, owner):
        return None
    tls = _settings(section, signal, owner)
    if tls.exception is not None or tls.profile is not CryptoProfile.DEFAULT:
        raise ValueError(
            f"{owner}: tls.profile and tls.exception need protocol: http, because grpcio's own TLS takes neither"
        )
    logger.warning(
        f"{owner}: OTLP over gRPC to {endpoint} runs on grpcio's own TLS, which scalo can't hold to the "
        f"{tls.profile.value} profile: set protocol: http to use it"
    )
    if not section:
        return None

    import grpc

    cert, key = (
        None if path is None else Path(path).read_bytes() for path in (tls.client_cert_path, tls.client_key_path)
    )
    return grpc.ssl_channel_credentials(tls.ca_pem().encode(), key, cert)


def _credential_session(signal: str) -> requests.Session:
    """Return the session the SDK's credential provider variables name, else a new one.

    The SDK reads those variables only when it is given no session.

    Raises:
        ValueError: The variable names no installed provider.
    """
    import requests

    name = os.environ.get("OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER") or os.environ.get(
        f"OTEL_PYTHON_EXPORTER_OTLP_HTTP_{signal}_CREDENTIAL_PROVIDER"
    )
    if not name:
        return requests.Session()
    found = list(importlib.metadata.entry_points(group="opentelemetry_otlp_credential_provider", name=name))
    if not found:
        raise ValueError(f"OTLP credential provider `{name}` is not installed")
    return found[0].load()()


def _adapter(context: ssl.SSLContext) -> Any:
    """Return a ``requests`` adapter whose every TLS connection runs on ``context`` alone."""
    from requests.adapters import HTTPAdapter

    class ContextAdapter(HTTPAdapter):
        """``requests`` would add its CA bundle to the context, so ``verify`` and ``cert`` are left out."""

        def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
            super().init_poolmanager(*args, ssl_context=context, **kwargs)

        def proxy_manager_for(self, proxy: str, **kwargs: Any) -> Any:
            return super().proxy_manager_for(proxy, ssl_context=context, **kwargs)

        def build_connection_pool_key_attributes(self, request: Any, verify: Any, cert: Any = None) -> Any:
            host, _tls = super().build_connection_pool_key_attributes(request, True, None)
            return host, {}

        def cert_verify(self, conn: Any, url: Any, verify: Any, cert: Any) -> None:
            """Leave the connection's CAs and client certificate to the context."""

    return ContextAdapter()
