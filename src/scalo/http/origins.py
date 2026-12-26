# Project:   scalo
# File:      src/scalo/http/origins.py
# Purpose:   The origins an HTTP client may reach, checked on every request and redirect
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""The origins an HTTP client may reach, as scalo-rs binds them.

An origin is ``scheme://host[:port]``: scheme and host in lower case, the host IDNA-encoded, an IPv6
host in brackets, a trailing dot kept, and the scheme's default port left out. A client with a TLS
exception names its origins, so the widened handshake reaches no other host.
"""

from collections.abc import Iterable

import httpx2


class OriginError(httpx2.RequestError):
    """A request or redirect to an origin outside the client's ``origins``, never sent and never retried."""


def origin(url: httpx2.URL | str) -> str | None:
    """Return ``url``'s origin, or None when it isn't an http or https URL with a host."""
    try:
        parsed = httpx2.URL(url)
    except httpx2.InvalidURL:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.raw_host:
        return None
    host = parsed.raw_host.decode("ascii")
    if ":" in host:
        host = f"[{host}]"
    port = "" if parsed.port is None else f":{parsed.port}"
    return f"{parsed.scheme}://{host}{port}"


class Origins:
    """The origins one client may reach.

    Args:
        urls: Each origin as a URL. Its path, query and credentials are ignored.

    Raises:
        ValueError: A URL that isn't http or https, or has no host.
    """

    def __init__(self, urls: Iterable[str]) -> None:
        allowed = set()
        for url in urls:
            found = origin(url)
            if found is None:
                raise ValueError(f"origins: `{url}` is not an http or https URL")
            allowed.add(found)
        self._allowed = frozenset(allowed)

    def check(self, request: httpx2.Request) -> None:
        """Refuse ``request`` unless its origin is one of these, before it connects.

        Raises:
            OriginError: Any other origin, named without the URL's path or query.
        """
        found = origin(request.url) or f"{request.url.scheme}://{request.url.host}"
        if found not in self._allowed:
            raise OriginError(f"{found} is not one of the client's origins", request=request)

    async def check_async(self, request: httpx2.Request) -> None:
        """:meth:`check` as an httpx2 async event hook."""
        self.check(request)


__all__ = ["OriginError", "Origins", "origin"]
