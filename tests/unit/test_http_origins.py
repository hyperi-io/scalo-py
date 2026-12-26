#  Project:   scalo
#  File:      tests/unit/test_http_origins.py
#  Purpose:   An HTTP client's origins: scalo-rs's vectors, and requests and redirects against real listeners
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The origins an HTTP client reaches, checked against scalo-rs's ``http_origins`` vectors and two listeners."""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

import httpx2
import pytest

from scalo.config import settings
from scalo.crypto import TlsException
from scalo.crypto.iana import data_text
from scalo.http import AsyncHttpClient, HttpClient, OriginError
from scalo.http.origins import Origins, origin

VECTORS = json.loads(data_text("crypto_profiles_parity.json"))["http_origins"]


@pytest.mark.parametrize("case", VECTORS["cases"], ids=[c["url"] for c in VECTORS["cases"]])
def test_a_url_is_admitted_on_its_origin_as_scalo_rs_admits_it(case):
    assert origin(case["url"]) == case["origin"]
    request = httpx2.Request("GET", case["url"])
    if case["admitted"]:
        Origins(case["origins"]).check(request)
        return
    refused = VECTORS["refused"].replace("<origin>", case["origin"])
    with pytest.raises(OriginError, match=f"^{refused}$"):
        Origins(case["origins"]).check(request)


@pytest.mark.parametrize("entry", VECTORS["invalid_cases"])
def test_an_origin_that_is_not_an_http_url_fails_the_load(entry):
    with pytest.raises(ValueError) as raised:
        Origins([entry])
    assert str(raised.value) == VECTORS["invalid"].replace("<url>", entry)


class _Server(ThreadingHTTPServer):
    """A listener that counts the requests it answers."""

    hits = 0
    away = ""


class _Answer(BaseHTTPRequestHandler):
    """``/away`` redirects to the server's ``away`` URL, ``/stay`` to ``/``, anything else answers 200."""

    def do_GET(self) -> None:
        server = cast("_Server", self.server)
        server.hits += 1
        location = {"/away": server.away, "/stay": "/"}.get(self.path)
        self.send_response(302 if location else 200)
        if location:
            self.send_header("location", location)
        self.send_header("content-length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        return None


@pytest.fixture
def listeners() -> Iterator[tuple[_Server, _Server]]:
    """A home listener whose ``/away`` redirects to a second one."""
    home, other = _Server(("127.0.0.1", 0), _Answer), _Server(("127.0.0.1", 0), _Answer)
    for server in (home, other):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    home.away = f"http://127.0.0.1:{other.server_port}/"
    yield home, other
    for server in (home, other):
        server.shutdown()
        server.server_close()


def _url(server: ThreadingHTTPServer, path: str = "/") -> str:
    return f"http://127.0.0.1:{server.server_port}{path}"


def test_a_client_reaches_only_its_origins(listeners):
    """A request elsewhere fails unsent, a redirect elsewhere fails unfollowed, a same-origin redirect is followed."""
    home, other = listeners
    with HttpClient(retries=0, origins=[_url(home)], follow_redirects=True) as client:
        with pytest.raises(
            OriginError, match=rf"^http://127.0.0.1:{other.server_port} is not one of the client's origins$"
        ):
            client.get(_url(other, "/?token=t"))
        with pytest.raises(OriginError):
            client.get(_url(home, "/away"))
        assert client.get(_url(home, "/stay")).status_code == 200
    assert other.hits == 0


async def test_an_async_client_reaches_only_its_origins(listeners):
    home, other = listeners
    async with AsyncHttpClient(retries=0, origins=[_url(home)], follow_redirects=True) as client:
        with pytest.raises(OriginError):
            await client.get(_url(home, "/away"))
        assert (await client.get(_url(home, "/stay"))).status_code == 200
    assert other.hits == 0


@pytest.mark.parametrize(
    ("origins", "message"),
    [
        (None, "tls.exception `old-api` needs `origins`, the URLs this client reaches"),
        ([], "tls.exception `old-api` needs `origins`, the URLs this client reaches"),
        (["api.example.com"], "origins: `api.example.com` is not an http or https URL"),
    ],
    ids=["none", "empty", "not-a-url"],
)
@pytest.mark.parametrize("client_class", [HttpClient, AsyncHttpClient])
def test_an_exception_needs_origins(client_class, origins, message):
    exception = TlsException("old-api", "TLS 1.2 only", versions="tls12")
    with pytest.raises(ValueError, match=message):
        client_class(tls_exception=exception, origins=origins)


@pytest.fixture
def http_client_section():
    """Set the cascade's ``http_client`` section for one test."""
    yield lambda section: settings.set("http_client", section)
    settings.unset("http_client", force=True)


@pytest.mark.parametrize(
    "value",
    ["https://a.example,https://b.example", " https://a.example , https://b.example, "],
    ids=["plain", "spaced-and-trailing"],
)
def test_a_comma_separated_origins_setting_names_each_origin(http_client_section, value):
    http_client_section({"origins": value})

    with HttpClient.from_cascade() as client:
        hook = client._client.event_hooks["request"][0]
        for allowed in ("https://a.example/x", "https://b.example/y"):
            hook(httpx2.Request("GET", allowed))
        with pytest.raises(OriginError):
            hook(httpx2.Request("GET", "https://c.example/"))


def test_an_origins_setting_of_separators_alone_fails_the_load(http_client_section):
    http_client_section({"origins": " , "})
    with pytest.raises(ValueError, match="not an http or https URL"):
        HttpClient.from_cascade()
