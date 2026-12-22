# Project:   scalo
# File:      api/body_limits.py
# Purpose:   Refuse an oversized request body with 413 before anything buffers it
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""Cap request bodies: a limit for the app, and a route's own limit where it takes an upload.

:class:`RequestBodyCapMiddleware` reads a write's body before the rest of the app does. It
refuses a declared ``Content-Length`` over the limit unread, then a running total as chunks
arrive, and hands the body on whole. The 413 names the setting that raises the limit, and
its env var where an env prefix is set.

Example:
    >>> from fastapi import FastAPI
    >>> from scalo.api import RequestBodyCapMiddleware, body_limit
    >>> app = FastAPI()
    >>> app.add_middleware(RequestBodyCapMiddleware, max_bytes=1_048_576)
    >>> @app.post("/uploads")
    ... @body_limit(64 * 1_048_576, setting="uploads.max_bytes")
    ... async def upload() -> None: ...
"""

from collections.abc import Callable
from typing import Any

from fastapi.routing import iter_route_contexts
from starlette.routing import Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from scalo._env_compat import env_prefix
from scalo.api.problems import ProblemError, problem_response

__all__ = [
    "DEFAULT_BODY_SETTING",
    "TOO_LARGE_CODE",
    "ClientDisconnectedError",
    "RequestBodyCapMiddleware",
    "body_limit",
    "read_body_capped",
    "replay_body",
]

TOO_LARGE_CODE = "payload_too_large"
"""The ``code`` of every 413 a capped body answers with."""

DEFAULT_BODY_SETTING = "api.max_request_body_bytes"
"""The setting the 413 names when a route has no limit of its own."""

_BODY_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_OWN_LIMIT = "__scalo_body_limit__"

type Limit = int | Callable[[], int]
"""A byte limit, or a function read on each request so a config reload takes effect."""


class ClientDisconnectedError(Exception):
    """The client disconnected before its request body was complete."""


def body_limit[F: Callable[..., Any]](limit: Limit, *, setting: str) -> Callable[[F], F]:
    """Bound a route by its own limit instead of the app's, such as a route that takes an upload.

    Args:
        limit: The most the route accepts, in bytes.
        setting: The dotted setting an operator raises to accept a larger body, named in the 413.

    Returns:
        A decorator that marks the endpoint and returns it unchanged.
    """

    def mark(endpoint: F) -> F:
        setattr(endpoint, _OWN_LIMIT, (limit, setting))
        return endpoint

    return mark


async def read_body_capped(receive: Receive, limit: int, declared: int | None = None) -> bytes | None:
    """Return the request body, or None once it, or its declared length, runs past ``limit`` bytes.

    Raises:
        ClientDisconnectedError: The client disconnected before the last chunk.
    """
    if declared is not None and declared > limit:
        return None
    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] != "http.request":
            raise ClientDisconnectedError
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
        if not message.get("more_body", False):
            return b"".join(chunks)


def replay_body(body: bytes, receive: Receive) -> Receive:
    """Return a ``receive`` that hands over ``body`` whole, then defers to the client's."""
    delivered = False

    async def replay() -> Message:
        nonlocal delivered
        if delivered:
            return await receive()
        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    return replay


def declared_length(scope: Scope) -> int | None:
    """Return the request's ``Content-Length``, or None when it is missing or not a whole number."""
    for name, value in scope.get("headers", ()):
        if name == b"content-length":
            text = value.decode("latin-1").strip()
            return int(text) if text.isascii() and text.isdigit() else None
    return None


def _resolve(limit: Limit) -> int:
    """The byte limit ``limit`` holds, calling it when it is a function."""
    return limit if isinstance(limit, int) else limit()


def _env_name(setting: str) -> str | None:
    """The env var that sets ``setting``, or None with no prefix, when no env var reaches the config cascade."""
    prefix = env_prefix()
    return f"{prefix}_{setting.upper().replace('.', '__')}" if prefix else None


class RequestBodyCapMiddleware:
    """Answer 413 to a request body over its limit, before anything downstream buffers it.

    Add it outside any middleware that reads the body. Its 413 is built here, because the
    app's exception handlers sit inside the middleware stack.
    """

    def __init__(self, app: ASGIApp, *, max_bytes: Limit, setting: str = DEFAULT_BODY_SETTING) -> None:
        """Wrap ``app``.

        Args:
            app: The rest of the middleware stack.
            max_bytes: The app's limit, in bytes.
            setting: The dotted setting that raises ``max_bytes``, named in the 413.
        """
        self.app = app
        self._max_bytes = max_bytes
        self._setting = setting

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Read a write's body up to its limit and pass it on, or answer 413."""
        if scope["type"] != "http" or scope["method"] not in _BODY_METHODS:
            await self.app(scope, receive, send)
            return
        limit, setting = self._limit(scope)
        try:
            body = await read_body_capped(receive, limit, declared_length(scope))
        except ClientDisconnectedError:
            return
        if body is None:
            env_name = _env_name(setting)
            named = f"{setting} ({env_name})" if env_name else setting
            message = f"The request body is larger than the {limit}-byte limit. Raise {named} to accept a larger one."
            error = ProblemError(413, message, code=TOO_LARGE_CODE, setting=setting, limit=limit)
            await problem_response(error.problem, error.headers)(scope, receive, send)
            return
        await self.app(scope, replay_body(body, receive), send)

    def _limit(self, scope: Scope) -> tuple[int, str]:
        """The byte limit on this request's body, and the setting that raises it."""
        routes = getattr(scope.get("app"), "routes", ())
        for route in iter_route_contexts(routes):
            own = getattr(getattr(route, "endpoint", None), _OWN_LIMIT, None)
            if own is not None and route.matches(scope)[0] is Match.FULL:
                limit, setting = own
                return _resolve(limit), setting
        return _resolve(self._max_bytes), self._setting
