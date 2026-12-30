# Project:   scalo
# File:      _http_reply.py
# Purpose:   Read an HTTP response body under a byte limit
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""A response body read under a limit, so a hostile server can't fill the app's memory.

The limit counts decoded bytes, because a few hundred compressed bytes can unpack to gigabytes.
"""

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import httpx2

DEFAULT_MAX_RESPONSE_BYTES = 100 * 1024 * 1024
"""100 MiB, the last resort when neither the caller nor the cascade sets a limit."""


class ResponseTooLargeError(httpx2.RequestError):
    """A response body ran past the client's ``max_response_bytes``.

    Attributes:
        limit: The limit, in decoded bytes.
    """

    def __init__(self, limit: int, *, request: httpx2.Request | None = None) -> None:
        """Name the limit, and never the URL."""
        super().__init__(f"response body over {limit} bytes", request=request)
        self.limit = limit

    def __reduce__(self) -> tuple[type[ResponseTooLargeError], tuple[int]]:
        """Pickle by the limit, because the message is made from it."""
        return type(self), (self.limit,)


def _declares_over(response: httpx2.Response, limit: int) -> bool:
    """Whether ``Content-Length`` already puts the decoded body over ``limit``."""
    length = response.headers.get("content-length", "")
    if not length.isdecimal() or response.headers.keys() & {"content-encoding", "transfer-encoding"}:
        return False
    # The reply to a HEAD, a 204 and a 304 can give a length and send no body.
    return (
        int(length.lstrip("0")[:20] or 0) > limit
        and response.status_code not in (204, 304)
        and response.request.method != "HEAD"
    )


class _Body:
    """The decoded chunks of one response, refused once they pass the limit."""

    def __init__(self, response: httpx2.Response, limit: int) -> None:
        self._response = response
        self._limit = limit
        # One buffer, because a list of many tiny chunks takes far more memory than their bytes.
        self._data = bytearray()
        if _declares_over(response, limit):
            raise ResponseTooLargeError(limit, request=response.request)

    def add(self, chunk: bytes) -> None:
        if len(self._data) + len(chunk) > self._limit:
            raise ResponseTooLargeError(self._limit, request=self._response.request)
        self._data += chunk

    def store(self) -> None:
        # httpx2 has no public way to give a streamed response its body, and `content` reads this.
        self._response._content = bytes(self._data)


def read_reply(response: httpx2.Response, limit: int) -> None:
    """Read ``response``'s body into it, up to ``limit`` decoded bytes.

    Raises:
        ResponseTooLargeError: The decoded body is over ``limit``.
    """
    body = _Body(response, limit)
    for chunk in response.iter_bytes():
        body.add(chunk)
    body.store()


async def read_reply_async(response: httpx2.Response, limit: int) -> None:
    """Read ``response``'s body into it, as :func:`read_reply` does."""
    body = _Body(response, limit)
    async for chunk in response.aiter_bytes():
        body.add(chunk)
    body.store()


def check_limit(value: Any) -> int:
    """Return ``value`` as a reply limit in bytes, 0 for none.

    Raises:
        ValueError: Not a whole number of bytes. ``False`` and 0.5 would otherwise turn the limit off.
    """
    if isinstance(value, str) and value.strip().isdecimal():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"max_response_bytes={value!r}: give a whole number of bytes, or 0 for no limit")
    return value


@dataclass(slots=True)
class _Call:
    """One call in progress. A task or thread started during it keeps this object, so ending the call reaches them."""

    limit: ReplyLimit | None


_CALL: ContextVar[_Call | None] = ContextVar("scalo_http_call", default=None)


class ReplyLimit:
    """One HTTP client's limit on the replies to its calls.

    Args:
        max_bytes: The limit in decoded bytes, 0 for none.

    Raises:
        ValueError: ``max_bytes`` is not a whole number of bytes.
    """

    def __init__(self, max_bytes: Any) -> None:
        self.max_bytes = check_limit(max_bytes)

    @contextmanager
    def call(self) -> Generator[None]:
        """Limit the replies this client reads inside the block, redirects and logins included."""
        call = _Call(self)
        token = _CALL.set(call)
        try:
            yield
        finally:
            call.limit = None
            _CALL.reset(token)

    def hook(self, client_kwargs: dict[str, Any], *, asynchronous: bool) -> None:
        """Read each reply to a :meth:`call` ahead of anything else that could read it.

        httpx2 runs response hooks before it follows a redirect or carries on a login, and the app's own hooks come
        after this one.
        """
        hooks = dict(client_kwargs.get("event_hooks") or {})
        hooks["response"] = [self._read_async if asynchronous else self._read, *hooks.get("response", [])]
        client_kwargs["event_hooks"] = hooks

    def _applies(self) -> bool:
        call = _CALL.get()
        return self.max_bytes > 0 and call is not None and call.limit is self

    def _read(self, response: httpx2.Response) -> None:
        if self._applies():
            read_reply(response, self.max_bytes)

    async def _read_async(self, response: httpx2.Response) -> None:
        if self._applies():
            await read_reply_async(response, self.max_bytes)
