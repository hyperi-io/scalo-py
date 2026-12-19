# Project:   scalo
# File:      api/access_log.py
# Purpose:   One scrubbed access line per HTTP request, with the route template in place of the path
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""Write one INFO line per HTTP request once it has been answered.

The line names the route's template, so a value in the path, such as a login in
``/accounts/{username}``, never reaches the log. It goes through scalo's logger, which
scrubs it. Probe and scrape paths are skipped, as the request histogram skips them.
"""

import time
from collections.abc import Iterable
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from scalo.logger import logger
from scalo.metrics.http_server import DEFAULT_SKIP_PATHS, route_template

__all__ = ["ACCESS_LINE", "AccessLogMiddleware"]

ACCESS_LINE = "HTTP request served"
"""The message every access line carries."""


class AccessLogMiddleware:
    """Pure ASGI middleware that logs method, route template, status, time taken and client address."""

    def __init__(self, app: ASGIApp, *, skip_paths: Iterable[str] = DEFAULT_SKIP_PATHS) -> None:
        """Wrap ``app``.

        Args:
            app: The ASGI app to wrap.
            skip_paths: Request paths that write no line.
        """
        self._app = app
        self._skip = frozenset(skip_paths)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve the request through the app, then write its access line."""
        if scope["type"] != "http" or scope["path"] in self._skip:
            await self._app(scope, receive, send)
            return

        # A handler that raises before responding is logged as the 500 the server sends.
        status = {"code": 500}

        async def recording_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        started = time.perf_counter()
        try:
            await self._app(scope, receive, recording_send)
        finally:
            client: Any = scope.get("client")
            logger.info(
                ACCESS_LINE,
                method=scope.get("method", ""),
                route=route_template(scope),
                status=status["code"],
                duration_ms=round((time.perf_counter() - started) * 1000, 1),
                client=client[0] if client else "",
            )
