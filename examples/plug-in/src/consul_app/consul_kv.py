#  Project:   scalo
#  File:      examples/plug-in/src/consul_app/consul_kv.py
#  Purpose:   Example secrets provider for Consul KV
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Read secrets from the Consul KV store."""

from datetime import UTC, datetime
from urllib.parse import quote

import httpx2
from scalo.crypto import ssl_context
from scalo.secrets import (
    ProviderError,
    SecretNotFoundError,
    SecretPermissionError,
    SecretProvider,
    SecretValue,
    credential_digest,
    json_key,
)


class ConsulKV(SecretProvider):
    """Read raw values from Consul KV with an ACL token."""

    def __init__(self, address: str, token: str) -> None:
        self._address = address
        self._token = token
        self._http = httpx2.Client(
            base_url=address,
            headers={"X-Consul-Token": token},
            verify=ssl_context(),
            # A proxy named in the environment would be sent the token
            trust_env=False,
        )

    @classmethod
    def from_config(cls, section):
        return cls(**section)

    @property
    def name(self):
        return "consul_kv"

    def cache_identity(self, salt):
        return (self.name, self._address, credential_digest(self._token, salt))

    def get_sync(self, path, key=None, *, dc=None):
        # In a URL these would lead out of the KV store
        if {".", ".."} & set(path.split("/")):
            raise SecretNotFoundError(path, self.name)
        params = {"raw": "true"}
        if dc:
            params["dc"] = dc
        try:
            url = f"/v1/kv/{quote(path)}"
            with self._http.stream("GET", url, params=params) as answer:
                # Before the body, or a refusal cut short would read as an outage
                self._refuse(answer.status_code, path)
                data = answer.read()
        except httpx2.HTTPError as e:
            reason = f"no answer: {type(e).__name__}"
            raise ProviderError(self.name, reason) from None
        if key:
            data = json_key(data, path, key, self.name)
        return SecretValue(data, datetime.now(UTC), source=self.name)

    def _refuse(self, status, path):
        if status == 404:
            raise SecretNotFoundError(path, self.name)
        if status == 403:
            raise SecretPermissionError(self.name, "read", path)
        if status != 200:
            raise ProviderError(self.name, f"HTTP {status}")

    async def close(self):
        self._http.close()
