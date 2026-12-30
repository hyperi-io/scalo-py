# Project:   scalo
# File:      tests/unit/test_http_reply_limit.py
# Purpose:   The HTTP clients stop reading a response body at max_response_bytes
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""A hostile or broken server can't make a client hold more than ``max_response_bytes`` decoded bytes."""

import asyncio
import contextvars
import gzip
import pickle
import random
import tracemalloc
from collections.abc import Callable, Generator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Barrier, Event, Thread
from typing import Any

import httpx2
import pytest

from scalo._http_reply import read_reply
from scalo.cli.openapi.errors import report_for
from scalo.cli.openapi.transport import ScaloHttpTransport, TransportError
from scalo.config import get_config, settings
from scalo.http import AsyncHttpClient, HttpClient, ResponseTooLargeError
from scalo.version_check.checker import VersionCheckConfig, _do_http_check

_BOMB_BYTES = 50_000_000
_BOMB = gzip.compress(gzip.compress(b"\0" * _BOMB_BYTES))
_TWICE = {"Content-Encoding": "gzip, gzip"}
_CHALLENGE = {"WWW-Authenticate": 'Digest realm="r", nonce="n", qop="auth", algorithm=SHA-256'}
_LONG = random.Random(1).randbytes(300_000)
_REPLIES: dict[str, tuple[int, dict[str, str], bytes]] = {
    "/ten": (200, {}, b"0123456789"),
    "/long": (200, {"Content-Encoding": "gzip"}, gzip.compress(_LONG)),
    "/json": (200, {"Content-Type": "application/json"}, b'{"a": 1}'),
    "/moved": (302, {"Location": "/ten"}, b"moved"),
    "/cut-once": (200, {}, b"0123456789"),
    "/declares-more": (200, {"Content-Length": "5000000000"}, b"0123456789"),
    "/bomb": (200, _TWICE, _BOMB),
    "/bomb-error": (400, _TWICE, _BOMB),
    "/bomb-retryable": (503, _TWICE, _BOMB),
    "/bomb-redirect": (302, {**_TWICE, "Location": "/ten"}, _BOMB),
    "/bomb-login": (401, {**_TWICE, **_CHALLENGE}, _BOMB),
    "/bomb-after-login": (200, _TWICE, _BOMB),
}


def _digest() -> httpx2.DigestAuth:
    return httpx2.DigestAuth("user", "pass")


class _TokenFirst(httpx2.Auth):
    """An app's login flow, which asks for a token with a request it builds itself."""

    def auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response]:
        yield httpx2.Request("GET", request.url.copy_with(path="/bomb"))
        yield request


@pytest.fixture
def server() -> Generator[tuple[str, list[str], set[int]]]:
    """Serve ``_REPLIES``, yielding the base URL, the paths asked for and the client ports used."""
    seen: list[str] = []
    ports: set[int] = set()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            seen.append(self.path)
            ports.add(self.client_address[1])
            status, headers, body = _REPLIES[self.path]
            if self.path == "/bomb-after-login" and "Authorization" not in self.headers:
                status, headers, body = 401, _CHALLENGE, b""
            self.send_response(status)
            for name, value in {"Content-Length": str(len(body)), **headers}.items():
                self.send_header(name, value)
            self.end_headers()
            if self.path == "/cut-once" and seen.count(self.path) == 1:
                body = body[:5]
                self.close_connection = True
            with suppress(ConnectionError):
                self.wfile.write(body)

        def do_HEAD(self) -> None:
            status, headers, _body = _REPLIES[self.path]
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.do_GET()

        def log_message(self, format: str, *args: Any) -> None:
            """Keep the test output clean."""

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        Thread(target=httpd.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{httpd.server_port}", seen, ports
        httpd.shutdown()


@pytest.fixture
def peak_memory() -> Generator[Callable[[], int]]:
    """Return the most Python memory taken since the test began, whether or not the run already traces it."""
    ours = not tracemalloc.is_tracing()
    if ours:
        tracemalloc.start()
    tracemalloc.reset_peak()
    before = tracemalloc.get_traced_memory()[0]
    yield lambda: tracemalloc.get_traced_memory()[1] - before
    if ours:
        tracemalloc.stop()


async def _get(asynchronous: bool, base_url: str, *paths: str, **kwargs: Any) -> list[httpx2.Response]:
    """Get each path on one client, which takes no proxy from the environment."""
    if asynchronous:
        async with AsyncHttpClient(base_url, trust_env=False, **kwargs) as client:
            return [await client.get(path) for path in paths]
    with HttpClient(base_url, trust_env=False, **kwargs) as client:
        return [client.get(path) for path in paths]


def _reading_hooks(asynchronous: bool, bodies: list[bytes]) -> dict[str, list[Any]]:
    """Return an app's own response hook, which reads each body."""

    def read(response: httpx2.Response) -> None:
        bodies.append(response.read())

    async def aread(response: httpx2.Response) -> None:
        bodies.append(await response.aread())

    return {"response": [aread if asynchronous else read]}


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("hooked", [False, True])
@pytest.mark.parametrize(
    ("path", "auth", "asked"),
    [
        ("/bomb", None, ["/bomb"]),
        ("/declares-more", None, ["/declares-more"]),
        ("/bomb-error", None, ["/bomb-error"]),
        ("/bomb-retryable", None, ["/bomb-retryable"]),
        ("/bomb-redirect", None, ["/bomb-redirect"]),
        ("/bomb-login", _digest, ["/bomb-login"]),
        ("/bomb-after-login", _digest, ["/bomb-after-login"] * 2),
        ("/ten", _TokenFirst, ["/bomb"]),
    ],
    ids=["final", "declared", "error", "retryable", "redirect", "challenge", "after-login", "auth-builds-its-own"],
)
async def test_a_reply_over_the_limit_is_refused_once(server, peak_memory, asynchronous, hooked, path, auth, asked):
    base_url, seen, _ = server
    bodies: list[bytes] = []
    hooks = {"event_hooks": _reading_hooks(asynchronous, bodies)} if hooked else {}
    with pytest.raises(ResponseTooLargeError, match="^response body over 1000000 bytes$") as caught:
        await _get(
            asynchronous,
            base_url,
            path,
            max_response_bytes=1_000_000,
            follow_redirects=True,
            auth=auth and auth(),
            **hooks,
        )
    assert caught.value.limit == 1_000_000
    assert seen == asked
    assert bodies == ([b""] if path == "/bomb-after-login" and hooked else [])
    assert peak_memory() < _BOMB_BYTES / 4


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    ("path", "limit", "body"),
    [
        ("/ten", 10, b"0123456789"),
        ("/ten", 11, b"0123456789"),
        ("/ten", 0, b"0123456789"),
        ("/long", 300_000, _LONG),
        ("/long", 0, _LONG),
        ("/moved", 10, b"0123456789"),
    ],
    ids=["exact", "under", "none", "many-chunks", "many-chunks-none", "redirect"],
)
async def test_a_reply_within_the_limit_is_read_whole(server, asynchronous, path, limit, body):
    (reply,) = await _get(asynchronous, server[0], path, max_response_bytes=limit, follow_redirects=True)
    assert (reply.content, reply.is_closed) == (body, True)
    assert reply.elapsed.total_seconds() >= 0


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("path", ["/ten", "/moved"])
async def test_the_last_byte_over_the_limit_counts(server, asynchronous, path):
    with pytest.raises(ResponseTooLargeError):
        await _get(asynchronous, server[0], path, max_response_bytes=9, follow_redirects=True)


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_a_body_cut_off_partway_is_asked_for_again(server, asynchronous):
    base_url, seen, _ = server
    (reply,) = await _get(asynchronous, base_url, "/cut-once", min_retry_interval=0.01)
    assert reply.content == b"0123456789"
    assert seen == ["/cut-once", "/cut-once"]


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_the_connection_is_reused_and_the_apps_hooks_run(server, asynchronous):
    base_url, _, ports = server
    bodies: list[bytes] = []
    hooks = _reading_hooks(asynchronous, bodies)
    _, _, reply = await _get(
        asynchronous, base_url, "/ten", "/moved", "/json", event_hooks=hooks, follow_redirects=True
    )
    assert reply.json() == {"a": 1}
    assert bodies == [b"0123456789", b"moved", b"0123456789", b'{"a": 1}']
    assert len(ports) == 1
    assert len(hooks["response"]) == 1


@pytest.mark.parametrize("path", ["/ten", "/moved", "/json"])
async def test_a_stream_the_app_opens_itself_is_not_read_for_it(server, path):
    """The app streams on scalo's own client, sending again the request a limited call left behind."""
    whole = _REPLIES[path][2]
    with HttpClient(server[0], trust_env=False, max_response_bytes=9) as client:
        request = client.get("/json").request
        request.url = request.url.copy_with(path=path)
        response = client._client.send(request, stream=True)
        assert not response.is_stream_consumed
        assert b"".join(response.iter_raw()) == whole
    async with AsyncHttpClient(server[0], trust_env=False, max_response_bytes=9) as client:
        request = (await client.get("/json")).request
        request.url = request.url.copy_with(path=path)
        response = await client._client.send(request, stream=True)
        assert not response.is_stream_consumed
        assert b"".join([chunk async for chunk in response.aiter_raw()]) == whole


def _streams_of_its_own(asynchronous: bool, client: Any, seen: list[Any]) -> Any:
    """Return an app's response hook that streams a reply on another client's own httpx2 client."""

    def stream(_reply: httpx2.Response) -> None:
        with client._client.stream("GET", "/long") as reply:
            seen.append((reply.is_stream_consumed, len(b"".join(reply.iter_bytes()))))

    async def astream(_reply: httpx2.Response) -> None:
        async with client._client.stream("GET", "/long") as reply:
            seen.append((reply.is_stream_consumed, len(b"".join([chunk async for chunk in reply.aiter_bytes()]))))

    return astream if asynchronous else stream


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_a_call_leaves_another_clients_stream_alone(server, asynchronous):
    seen: list[Any] = []
    kwargs: dict[str, Any] = {"trust_env": False, "max_response_bytes": 10}
    if asynchronous:
        async with AsyncHttpClient(server[0], **kwargs) as other:
            hooks = {"response": [_streams_of_its_own(True, other, seen)]}
            await _get(True, server[0], "/ten", max_response_bytes=10, event_hooks=hooks)
    else:
        with HttpClient(server[0], **kwargs) as other:
            hooks = {"response": [_streams_of_its_own(False, other, seen)]}
            await _get(False, server[0], "/ten", max_response_bytes=10, event_hooks=hooks)
    assert seen == [(False, 300_000)]


def _refused(path: str) -> Any:
    return pytest.raises(ResponseTooLargeError) if path == "/long" else nullcontext()


@pytest.mark.parametrize("path", ["/ten", "/long"], ids=["answered", "refused"])
async def test_a_task_started_during_a_call_is_not_limited_after_it(server, path):
    ended = asyncio.Event()
    started: list[asyncio.Task[bytes]] = []

    async def stream_later() -> bytes:
        await ended.wait()
        async with client._client.stream("GET", "/long") as reply:
            assert not reply.is_stream_consumed
            return b"".join([chunk async for chunk in reply.aiter_bytes()])

    async def start(_request: httpx2.Request) -> None:
        if not started:
            started.append(asyncio.create_task(stream_later()))

    hooks = {"request": [start]}
    async with AsyncHttpClient(server[0], trust_env=False, max_response_bytes=10, event_hooks=hooks) as client:
        with _refused(path):
            await client.get(path)
        ended.set()
        assert await started[0] == _LONG


@pytest.mark.parametrize("path", ["/ten", "/long"], ids=["answered", "refused"])
def test_a_thread_given_a_calls_context_is_not_limited_after_it(server, path):
    """``asyncio.to_thread`` hands a thread its caller's context this way."""
    ended = Event()
    started: list[Future[bytes]] = []

    def stream_later() -> bytes:
        ended.wait(10)
        with client._client.stream("GET", "/long") as reply:
            assert not reply.is_stream_consumed
            return b"".join(reply.iter_bytes())

    def start(_request: httpx2.Request) -> None:
        if not started:
            started.append(pool.submit(contextvars.copy_context().run, stream_later))

    hooks = {"request": [start]}
    with (
        ThreadPoolExecutor(1) as pool,
        HttpClient(server[0], trust_env=False, max_response_bytes=10, event_hooks=hooks) as client,
    ):
        with _refused(path):
            client.get(path)
        ended.set()
        assert started[0].result(10) == _LONG


_LIMITS = [9, 10, 0, 9, 300_000]
_GOT = [9, b"0123456789", b"0123456789", 9, b"0123456789"]


async def _body_or_limit(asynchronous: bool, base_url: str, limit: int, meet: Callable[..., Any]) -> bytes | int:
    hooks = {"request": [meet]}
    try:
        (reply,) = await _get(asynchronous, base_url, "/ten", max_response_bytes=limit, event_hooks=hooks)
    except ResponseTooLargeError as error:
        return error.limit
    return reply.content


async def test_tasks_calling_at_the_same_time_keep_their_limits(server):
    """No request goes out until every call is in progress."""
    together = asyncio.Barrier(len(_LIMITS))

    async def meet(_request: httpx2.Request) -> None:
        async with asyncio.timeout(10):
            await together.wait()

    calls = (_body_or_limit(True, server[0], limit, meet) for limit in _LIMITS)
    assert await asyncio.gather(*calls) == _GOT


def test_threads_calling_at_the_same_time_keep_their_limits(server):
    """No request goes out until every call is in progress."""
    together = Barrier(len(_LIMITS), timeout=10)

    def call(limit: int) -> bytes | int:
        return asyncio.run(_body_or_limit(False, server[0], limit, lambda _request: together.wait()))

    with ThreadPoolExecutor(len(_LIMITS)) as pool:
        assert list(pool.map(call, _LIMITS)) == _GOT


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_a_call_inside_a_call_keeps_both_limits(server, asynchronous):
    """The outer reply is read after the inner call has ended."""
    inner: list[bytes] = []

    def nest(_request: httpx2.Request) -> None:
        with HttpClient(server[0], trust_env=False, max_response_bytes=0) as client:
            inner.append(client.get("/ten").content)

    async def anest(_request: httpx2.Request) -> None:
        inner.extend(reply.content for reply in await _get(True, server[0], "/ten", max_response_bytes=0))

    hooks = {"request": [anest if asynchronous else nest]}
    with pytest.raises(ResponseTooLargeError, match="over 9 bytes"):
        await _get(asynchronous, server[0], "/ten", max_response_bytes=9, event_hooks=hooks)
    assert inner == [b"0123456789"]


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_a_client_still_works_after_a_refused_reply(server, asynchronous):
    """The one connection the pool allows is given back."""
    kwargs: dict[str, Any] = {
        "trust_env": False,
        "max_response_bytes": 1000,
        "timeout": 5,
        "retries": 0,
        "limits": httpx2.Limits(max_connections=1),
    }
    if asynchronous:
        async with AsyncHttpClient(server[0], **kwargs) as client:
            with pytest.raises(ResponseTooLargeError):
                await client.get("/bomb")
            assert (await client.get("/ten")).content == b"0123456789"
    else:
        with HttpClient(server[0], **kwargs) as client:
            with pytest.raises(ResponseTooLargeError):
                client.get("/bomb")
            assert client.get("/ten").content == b"0123456789"


def test_many_tiny_chunks_take_about_their_own_size(peak_memory):
    reply = httpx2.Response(200, content=(number.to_bytes(2) for number in range(50_000)))
    read_reply(reply, 100_000)
    assert len(reply.content) == 100_000
    assert peak_memory() < 600_000


def test_the_error_is_rebuilt_whole():
    """A process pool hands an error back this way."""
    sent = pickle.dumps(ResponseTooLargeError(9, request=httpx2.Request("GET", "http://a.test")))
    error = pickle.loads(sent)  # noqa: S301
    assert (str(error), error.limit) == ("response body over 9 bytes", 9)
    assert isinstance(error, httpx2.RequestError)


def test_the_version_check_stops_reading_a_huge_reply(server, peak_memory, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    config = VersionCheckConfig(product="p", current_version="1", api_url=f"{server[0]}/bomb")
    with pytest.raises(ResponseTooLargeError, match="over 65536 bytes"):
        _do_http_check(config)
    assert peak_memory() < _BOMB_BYTES / 4


@pytest.fixture
def own_settings(monkeypatch):
    """A throwaway settings store, because Dynaconf replays a ``set`` on a later ``reload``."""
    throwaway = get_config(load_dotenv=False)
    throwaway.configure()
    monkeypatch.setattr(settings, "_wrapped", throwaway._wrapped)
    return settings


@pytest.mark.parametrize("client", [HttpClient, AsyncHttpClient])
@pytest.mark.parametrize(
    ("section", "kwargs", "limit"),
    [
        ({}, {}, 104_857_600),
        ({"max_response_bytes": 2000}, {}, 2000),
        ({"max_response_bytes": 0}, {}, 0),
        ({"max_response_bytes": 2000}, {"max_response_bytes": 0}, 0),
    ],
    ids=["default", "cascade", "cascade-none", "argument-wins"],
)
async def test_where_the_limit_comes_from(own_settings, client, section, kwargs, limit):
    own_settings.set("http_client", section)
    made = client.from_cascade(**kwargs)
    assert made._reply_limit.max_bytes == limit
    await made.aclose() if client is AsyncHttpClient else made.close()


@pytest.mark.parametrize("client", [HttpClient, AsyncHttpClient])
@pytest.mark.parametrize("limit", [-1, True, False, 0.5, "1MB", None])
def test_a_limit_that_is_not_a_whole_number_of_bytes_is_refused(own_settings, client, limit):
    with pytest.raises(ValueError, match=f"max_response_bytes={limit!r}"):
        client(max_response_bytes=limit)
    own_settings.set("http_client", {"max_response_bytes": limit})
    with pytest.raises(ValueError, match=f"max_response_bytes={limit!r}") if limit is not None else nullcontext():
        client.from_cascade()


def test_the_openapi_cli_names_the_reason_no_password_and_no_retry(server):
    transport = ScaloHttpTransport(max_response_bytes=9, trust_env=False)
    url = server[0].replace("http://", "http://user:hunter2@")
    with pytest.raises(TransportError) as caught:
        transport.send("GET", f"{url}/ten", headers={}, credentials={}, content=None, timeout=5)
    assert str(caught.value) == f"{server[0]} sent a response body over 9 bytes"
    assert server[1] == ["/ten"]
    report = report_for(caught.value)
    assert report is not None
    assert (report.error_type, report.retryable) == ("reply_too_large", False)


def test_a_declared_length_with_no_body_is_not_a_body(server):
    base_url, _seen, _ports = server
    with HttpClient(base_url, trust_env=False, max_response_bytes=100) as client:
        response = client.head("/declares-more")
    assert (response.headers["Content-Length"], response.content) == ("5000000000", b"")


class _NeverRead(httpx2.ByteStream):
    def __iter__(self):
        raise AssertionError("the body was read")


@pytest.mark.parametrize(
    ("status", "headers", "over"),
    [
        (200, {"Content-Length": "101"}, True),
        (200, {"Content-Length": "9" * 5000}, True),
        (200, {"Content-Length": "0" * 20 + "101"}, True),
        (200, {"Content-Length": "0" * 20 + "100"}, False),
        (200, {"Content-Length": "100"}, False),
        (200, {"Content-Length": "-101"}, False),
        (200, {"Content-Length": "ten"}, False),
        (200, {"Content-Length": "101", "Content-Encoding": "identity"}, False),
        (200, {"Content-Length": "101", "Transfer-Encoding": "chunked"}, False),
        (204, {"Content-Length": "101"}, False),
        (304, {"Content-Length": "101"}, False),
    ],
)
def test_a_declared_length_over_the_limit_is_refused_unread(status, headers, over):
    request = httpx2.Request("GET", "http://x")
    stream = (_NeverRead if over else httpx2.ByteStream)(b"hi")
    response = httpx2.Response(status, headers=headers, stream=stream, request=request)
    with pytest.raises(ResponseTooLargeError) if over else nullcontext():
        read_reply(response, 100)


@pytest.mark.parametrize("limit", [9, 10])
def test_a_body_with_no_declared_length_is_counted(limit):
    response = httpx2.Response(200, stream=httpx2.ByteStream(b"0123456789"), request=httpx2.Request("GET", "http://x"))
    with pytest.raises(ResponseTooLargeError) if limit < 10 else nullcontext():
        read_reply(response, limit)
