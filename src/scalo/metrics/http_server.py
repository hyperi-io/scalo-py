#  Project:      scalo
#  File:         http_server.py
#  Purpose:      Server-side HTTP request metrics for ASGI apps
#  Language:     Python
#
#  License:      Apache-2.0
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Server-side HTTP request metrics for ASGI apps.

One histogram, ``http_server_request_duration_seconds``, labelled by method, full route
template and status code. Its count gives the request and error rates and its
buckets the latency percentiles. Over OTLP it exports as
``http.server.request.duration``.

fastapi 0.142+ records the same instrument, so pass ``"metrics": False`` in
``FastAPI(telemetry=...)`` or each request is counted twice.

Example:
    >>> app.add_middleware(HttpServerMetricsMiddleware, metrics=metrics_manager)
"""

import time
from collections.abc import Awaitable, Callable, Iterable, MutableMapping
from typing import Any

DURATION_METRIC = "http_server_request_duration_seconds"

# The OTel HTTP semantic-convention boundaries, plus 30 s and 60 s for slow admin calls.
DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1.0, 2.5, 5.0, 7.5, 10.0, 30.0, 60.0)

# Probe and scrape traffic would otherwise dominate the request rate.
DEFAULT_SKIP_PATHS = frozenset({"/healthz", "/livez", "/metrics", "/readyz"})

# A request that left no route on the scope, so a scan of random paths cannot mint one series per path.
# That is no match at all, and also anything FastAPI's router serves from a Mount or a plain Starlette route.
UNMATCHED_ROUTE = "__unmatched__"

# A matched route whose full template cannot be named without a request value, so it never mints a series per value.
UNRESOLVED_ROUTE = "__unresolved__"

# A mount chain deeper than this is labelled UNRESOLVED_ROUTE rather than walked.
_MAX_MOUNT_DEPTH = 16

_KNOWN_METHODS = frozenset({"CONNECT", "DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT", "TRACE"})

# nginx's code for a client that closed the connection before it was answered.
CLIENT_CLOSED_REQUEST = 499

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]


def _server_root(scope: Scope) -> str:
    """The root path the server set, before any mount extended it."""
    # A mount extends root_path, so the server's own root is the copy Starlette keeps in app_root_path.
    return str(scope.get("app_root_path", scope.get("root_path", "")) or "")


def _app_path(scope: Scope) -> str:
    """The request path below the server's root path, where the app's own templates start."""
    path = str(scope.get("path", ""))
    root = _server_root(scope=scope)
    if root and path.startswith(root + "/"):
        return path[len(root) :]
    return path


def _mounted_path(scope: Scope) -> str | None:
    """The request path text the mounts consumed, or None where root_path does not show it."""
    if "app_root_path" not in scope:
        return ""
    root = _server_root(scope=scope)
    mounted = str(scope.get("root_path") or "")
    return mounted[len(root) :] if mounted.startswith(root) else None


def _is_mount(route: Any) -> bool:
    """Whether ``route`` is a Starlette ``Mount``, which hands the rest of the path to the routes below it."""
    path_format = getattr(route, "path_format", None)
    has_tree = hasattr(route, "routes") and hasattr(route, "path_regex")
    return has_tree and isinstance(path_format, str) and path_format.endswith("/{path}")


def _mount_chain(scope: Scope, app_path: str, mounted: str) -> tuple[list[Any], set[str]] | None:
    """The mounts that consumed ``mounted``, walked from the router, with their parameter names.

    Each level takes the first mount whose pattern matches, as Starlette's router does. A
    mount it cannot see, such as one inside FastAPI's included-router wrapper, leaves the
    text unaccounted for, and the chain is None.
    """
    routes = getattr(scope.get("router"), "routes", None)
    remaining, consumed = app_path, 0
    chain: list[Any] = []
    names: set[str] = set()
    while consumed < len(mounted):
        if routes is None or len(chain) >= _MAX_MOUNT_DEPTH:
            return None
        mount = next((r for r in routes if _is_mount(r) and r.path_regex.match(remaining)), None)
        if mount is None:
            return None
        matched = mount.path_regex.match(remaining).groupdict()
        rest = "/" + matched.pop("path", "")
        text = remaining[: len(remaining) - len(rest)]
        if not mounted.startswith(text, consumed):
            return None
        names.update(matched)
        chain.append(mount)
        routes, remaining, consumed = getattr(mount, "routes", None), rest, consumed + len(text)
    return chain, names


def _render(route: Any, template: str, params: dict[str, Any]) -> str | None:
    """``route``'s own template with its matched values, popping each from ``params``, or None."""
    convertors = getattr(route, "param_convertors", None) or {}
    path_format = getattr(route, "path_format", None)
    rendered = path_format if isinstance(path_format, str) and path_format else template
    for name in [key for key in params if "{" + key + "}" in rendered]:
        try:
            text = convertors[name].to_string(params.pop(name))
        except KeyError, AttributeError, TypeError, ValueError, AssertionError:
            return None
        rendered = rendered.replace("{" + name + "}", text)
    return rendered


def _full_template(scope: Scope, route: Any, template: str) -> str | None:
    """The route's template from the app root, or None where it cannot be named without a value."""
    app_path, mounted = _app_path(scope=scope), _mounted_path(scope=scope)
    if mounted is None or not app_path.startswith(mounted):
        return None
    walked = _mount_chain(scope=scope, app_path=app_path, mounted=mounted) if mounted else ([], {})
    if walked is None:
        return None
    chain, mount_names = walked
    mount_template = "".join(str(mount.path) for mount in chain)
    params = dict(scope.get("path_params") or {})
    # A Starlette router leaves a mount as the route when nothing below it matched, and FastAPI's leaves none.
    ends_at_mount = _is_mount(route)
    if ends_at_mount and (not chain or chain[-1] is not route):
        return None
    rendered = "" if ends_at_mount else _render(route=route, template=template, params=params)
    if rendered is None:
        return None
    # A matched value that is neither the route's nor a mount's came from a router prefix or a Host.
    if any(key not in mount_names for key in params):
        return None
    if ends_at_mount:
        return mount_template
    route_path = app_path[len(mounted) :]
    if not route_path.endswith(rendered):
        return None
    between = route_path[: len(route_path) - len(rendered)]
    # Request text is labelled only when every matched value is the route's own, which proves it holds none.
    if between and params:
        return None
    return mount_template + between + template


def route_template(scope: Scope, *, unresolved: str | None = None) -> str:
    """Return the matched route's full template (``/api/items/{item_id}``), never the raw path.

    FastAPI matches an included router lazily, so the route on the scope carries only its
    own router's prefix. Mount paths come from the mounts' own templates, walked from the
    router, because a route parameter of the same name overwrites a mount's value on the
    scope. Router prefixes between the last mount and the route are read off the request
    path, as the part before the route rendered with its matched values, and only when
    every matched value is the route's own. The label is built from templates and that
    static text, so the route table bounds its values.

    Args:
        scope: The ASGI scope, after the router has matched.
        unresolved: Returned where the full template can't be named without a request value.
            None returns the route's own template there, which lacks the prefixes above it.

    Returns:
        The template, ``UNMATCHED_ROUTE`` when no route matched.
    """
    route = scope.get("route")
    template = getattr(route, "path", None)
    if not isinstance(template, str):
        return UNMATCHED_ROUTE
    label = _full_template(scope=scope, route=route, template=template)
    if label is not None:
        return label
    return template if unresolved is None else unresolved


def _is_event_stream(message: Message) -> bool:
    """Whether a response's headers say it is a server-sent event stream."""
    return any(
        name.lower() == b"content-type" and value.partition(b";")[0].strip().lower() == b"text/event-stream"
        for name, value in message.get("headers", ())
    )


def _method(scope: Scope) -> str:
    """The request method, with anything non-standard folded into ``_OTHER``."""
    method = str(scope.get("method", "")).upper()
    return method if method in _KNOWN_METHODS else "_OTHER"


class HttpServerMetricsMiddleware:
    """Pure ASGI middleware recording one duration per HTTP request.

    Register it last so it is outermost and times the whole stack. The route
    template runs from the app root: the route the router leaves on the scope, with
    the router prefixes and mount paths above it. A request that leaves no route
    records ``UNMATCHED_ROUTE``. Under a FastAPI app that includes a 404 or 307
    inside a mount, ``/docs``, ``/openapi.json`` and ``add_route`` routes, whatever
    status they return, because FastAPI's router records only its own API routes.
    One whose full template cannot be named without a request value records
    ``UNRESOLVED_ROUTE``: a parameter in an included router's prefix, a mount
    inside an included router, a router prefix below a parameterised mount, or a
    value its convertor rewrites.

    A ``text/event-stream`` response is timed up to its headers, because the stream lasts
    as long as the client listens. A client that disconnects before the response starts is
    recorded as ``CLIENT_CLOSED_REQUEST``.

    Args:
        app: The ASGI app to wrap.
        metrics: MetricsManager to register the histogram with.
        skip_paths: Request paths that are not recorded.
    """

    def __init__(
        self, app: Callable[..., Awaitable[None]], *, metrics: Any, skip_paths: Iterable[str] = DEFAULT_SKIP_PATHS
    ) -> None:
        self._app = app
        self._skip_paths = frozenset(skip_paths)
        self._duration = metrics.histogram(
            buckets=DURATION_BUCKETS,
            description="HTTP server request duration in seconds",
            labels=["method", "endpoint", "status_code"],
            name=DURATION_METRIC,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Run the wrapped app, recording the request's duration unless its path is skipped."""
        # Under a server root path the request path carries it, and the app's own path does not.
        if (scope["type"] != "http") or not self._skip_paths.isdisjoint((scope["path"], _app_path(scope=scope))):
            await self._app(scope, receive, send)
            return

        status: int | None = None
        elapsed: float | None = None
        disconnected = False

        async def recording_receive() -> Message:
            nonlocal disconnected
            message = await receive()
            if message["type"] == "http.disconnect":
                disconnected = True
            return message

        async def recording_send(message: Message) -> None:
            nonlocal status, elapsed
            if message["type"] == "http.response.start":
                # FastAPI answers a client that left during its upload with a 400 nobody reads.
                status = CLIENT_CLOSED_REQUEST if disconnected else message["status"]
                # ASGI allows any iterable, and reading one that runs once would lose the headers.
                message = {**message, "headers": list(message.get("headers", ()))}
                if _is_event_stream(message):
                    elapsed = time.perf_counter() - started
            await send(message)

        started = time.perf_counter()
        try:
            await self._app(scope, recording_receive, recording_send)
        finally:
            if elapsed is None:
                elapsed = time.perf_counter() - started
            if status is None:
                # A handler that raises before responding is recorded as the 500 the server sends.
                status = CLIENT_CLOSED_REQUEST if disconnected else 500
            try:
                endpoint = route_template(scope, unresolved=UNRESOLVED_ROUTE)
            except Exception:
                # A route tree the label cannot be read from still records the sample.
                endpoint = UNRESOLVED_ROUTE
            labelled = self._duration.labels(
                endpoint=endpoint,
                method=_method(scope=scope),
                status_code=str(status),
            )
            labelled.observe(elapsed)
