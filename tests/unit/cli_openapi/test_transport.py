#  Project:   scalo
#  File:      tests/unit/cli_openapi/test_transport.py
#  Purpose:   The stdlib and scalo.http transports against a real HTTP server on loopback
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Both transports, over real sockets: statuses, bodies, redirects, retries and refusals."""

import socketserver
import threading

import pytest
import stamina

from scalo.cli.openapi import ScaloHttpTransport, TransportError, UrllibTransport
from scalo.cli.openapi.errors import ExitCode, report_for, report_for_response


def _send(transport, method: str, url: str, *, credentials=None, content=None):
    return transport.send(
        method, url, headers={"Accept": "application/json"}, credentials=credentials or {}, content=content, timeout=5
    )


def _report(error: TransportError) -> tuple[str, ExitCode, bool, str]:
    """Return the CLI report's type, exit code, whether to retry, and which known phrase its suggestion holds."""
    report = report_for(error)
    assert report is not None
    assert report.suggestion is not None
    phrases = ("check what it did", "then retry", "check the endpoint URL")
    found = next(phrase for phrase in phrases if phrase in report.suggestion)
    return report.error_type, ExitCode(report.exit_code), report.retryable, found


@pytest.fixture
def raw_server():
    """Serve fixed bytes to each connection once it has sent something, then close it."""
    servers = []

    def serve(reply: bytes) -> str:
        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                self.request.recv(65536)
                self.request.sendall(reply)

        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_address[1]}/thing"

    yield serve
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture(autouse=True)
def _no_backoff():
    """Retries happen, but without stamina's waits between them."""
    with stamina.set_testing(True, attempts=3, cap=True):
        yield


@pytest.fixture(params=["urllib", "scalo-http"])
def transport(request):
    return UrllibTransport() if request.param == "urllib" else ScaloHttpTransport(retries=3)


class TestBothTransports:
    """What every transport must do the same way."""

    def test_a_success_and_its_headers(self, transport, http_server):
        server = http_server()
        server.route("GET", "/thing", (200, {"Content-Type": "application/json", "ETag": '"abc"'}, b'{"ok": true}'))

        reply = _send(transport, "GET", f"{server.url}/thing")

        assert (reply.status, reply.ok, reply.json()) == (200, True, {"ok": True})
        assert reply.headers["etag"] == '"abc"'

    def test_an_error_status_is_an_answer_not_an_exception(self, transport, http_server):
        server = http_server()
        server.route("GET", "/thing", (404, {"Content-Type": "application/problem+json"}, b'{"status": 404}'))

        reply = _send(transport, "GET", f"{server.url}/thing")

        assert (reply.status, reply.ok, reply.json()) == (404, False, {"status": 404})

    def test_body_and_credentials_arrive(self, transport, http_server):
        server = http_server()
        server.route("POST", "/thing", (201, {}, b""))

        reply = _send(transport, "POST", f"{server.url}/thing", credentials={"X-API-Key": "k"}, content=b'{"a": 1}')

        assert reply.status == 201
        assert reply.json() is None
        assert server.seen[0]["body"] == b'{"a": 1}'
        assert server.seen[0]["headers"]["x-api-key"] == "k"

    @pytest.mark.parametrize("method", ["GET", "POST"])
    def test_an_unreachable_api(self, transport, closed_port, method):
        """Nothing was sent, so even a write can be sent again."""
        with pytest.raises(TransportError, match="could not reach") as caught:
            _send(transport, method, f"http://127.0.0.1:{closed_port}/thing")
        assert _report(caught.value) == ("connection", ExitCode.GENERAL, True, "then retry")

    @pytest.mark.parametrize(
        "url",
        ["file:///etc/hostname", "ftp://u:hunter2@host/x", "http://", "http://[u:hunter2@bad/x", "http://h:x/", "/x"],
    )
    def test_a_url_it_cannot_send_is_reported_without_quoting_it(self, transport, url):
        with pytest.raises(TransportError) as caught:
            _send(transport, "GET", url)
        assert _report(caught.value) == ("not_sent", ExitCode.USAGE, False, "check the endpoint URL")
        assert "hunter2" not in str(caught.value)

    @pytest.mark.parametrize(("method", "retryable"), [("GET", True), ("POST", False), ("DELETE", False)])
    def test_no_answer_to_a_write_is_not_retried(self, transport, raw_server, method, retryable):
        """The connection closes with nothing sent back, so the API may have acted on it."""
        with pytest.raises(TransportError) as caught:
            _send(transport, method, raw_server(b""))
        suggestion = "then retry" if retryable else "check what it did"
        assert _report(caught.value) == ("connection", ExitCode.GENERAL, retryable, suggestion)

    @pytest.mark.parametrize("follows", [UrllibTransport(), ScaloHttpTransport(follow_redirects=True)], ids=type)
    def test_a_write_redirected_to_a_dead_host_is_not_retried(self, follows, http_server, closed_port):
        server = http_server()
        server.route("POST", "/moved", (303, {"Location": f"http://127.0.0.1:{closed_port}/x"}, b""))
        with pytest.raises(TransportError) as caught:
            _send(follows, "POST", f"{server.url}/moved")
        assert _report(caught.value) == ("connection", ExitCode.GENERAL, False, "check what it did")

    @pytest.mark.parametrize("follows", [UrllibTransport(), ScaloHttpTransport(follow_redirects=True)], ids=type)
    def test_a_write_redirected_to_a_busy_page_is_not_retried(self, follows, http_server):
        """The API answered the write before it sent the client on."""
        server = http_server()
        server.route("POST", "/done", (303, {"Location": "/busy"}, b""))
        server.route("GET", "/busy", (503, {}, b""))
        reply = _send(follows, "POST", f"{server.url}/done")
        assert (reply.status, reply.redirected) == (503, True)
        assert report_for_response(reply, method="POST").retryable is False

    @pytest.mark.parametrize("status", ["200 OK", "502 Bad Gateway"])
    def test_a_body_cut_short_is_not_retried_after_a_write(self, transport, raw_server, status):
        cut_short = f"HTTP/1.1 {status}\r\nContent-Length: 100\r\n\r\n{{".encode()
        with pytest.raises(TransportError) as caught:
            _send(transport, "POST", raw_server(cut_short))
        assert _report(caught.value)[1:] == (ExitCode.GENERAL, False, "check what it did")

    @pytest.mark.parametrize(
        ("path", "headers"), [("/a b\n", {}), ("/x", {"X-A": "hunter2\n"}), ("/x", {"X-A": "hunter2\u2713"})]
    )
    def test_a_request_that_is_not_valid_http_is_not_sent(self, transport, http_server, path, headers):
        server = http_server()
        with pytest.raises(TransportError) as caught:
            transport.send("POST", f"{server.url}{path}", headers=headers, credentials={}, content=None, timeout=5)
        assert _report(caught.value) == ("not_sent", ExitCode.USAGE, False, "check the endpoint URL")
        assert "hunter2" not in f"{caught.value} {caught.value.__cause__}"
        assert server.seen == []


class TestUrllib:
    """The stdlib transport's own guarantees."""

    def test_credentials_never_follow_a_redirect(self, http_server):
        first, second = http_server(), http_server()
        first.route("GET", "/moved", (302, {"Location": f"{second.url}/landed"}, b""))
        second.route("GET", "/landed", (200, {}, b"{}"))

        reply = _send(UrllibTransport(), "GET", f"{first.url}/moved", credentials={"Authorization": "Bearer t"})

        assert reply.status == 200
        assert first.seen[0]["headers"]["authorization"] == "Bearer t"
        assert "authorization" not in second.seen[0]["headers"]
        assert second.seen[0]["headers"]["accept"] == "application/json"

    def test_a_reply_that_is_not_http_is_not_retried(self, raw_server):
        with pytest.raises(TransportError) as caught:
            _send(UrllibTransport(), "POST", raw_server(b"hello\r\n\r\n"))
        assert _report(caught.value) == ("bad_reply", ExitCode.GENERAL, False, "check what it did")

    @pytest.mark.parametrize(
        "location",
        ["ftp://u:hunter2@localhost/x", "gopher://u:hunter2@localhost/x", "http://[u:hunter2@bad/x"],
        ids=["ftp", "gopher", "malformed"],
    )
    @pytest.mark.parametrize("code", [301, 302, 303])
    def test_a_redirect_it_cannot_follow_is_a_bad_reply(self, http_server, code, location):
        server = http_server()
        server.route("POST", "/moved", (code, {"Location": location}, b""))
        with pytest.raises(TransportError) as caught:
            _send(UrllibTransport(), "POST", f"{server.url}/moved")
        assert _report(caught.value) == ("bad_reply", ExitCode.GENERAL, False, "check what it did")
        assert "hunter2" not in str(caught.value)

    def test_an_endpoint_with_a_password_is_not_sent(self, http_server):
        """The standard library looks the whole ``user:password@host`` up as a host name."""
        server = http_server()
        with pytest.raises(TransportError) as caught:
            _send(UrllibTransport(), "GET", server.url.replace("//", "//u:hunter2@"))
        assert _report(caught.value) == ("not_sent", ExitCode.USAGE, False, "check the endpoint URL")
        assert "hunter2" not in str(caught.value)


class TestScaloHttp:
    """The scalo.http transport retries reads and never writes."""

    def test_a_get_is_retried_after_a_server_error(self, http_server):
        server = http_server()
        server.route("GET", "/flaky", (503, {}, b""), (200, {}, b"{}"))

        reply = _send(ScaloHttpTransport(retries=3), "GET", f"{server.url}/flaky")

        assert reply.status == 200
        assert len(server.seen) == 2

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_a_write_is_sent_once(self, http_server, method):
        server = http_server()
        server.route(method, "/flaky", (503, {}, b""), (200, {}, b"{}"))

        reply = _send(ScaloHttpTransport(retries=3), method, f"{server.url}/flaky")

        assert reply.status == 503
        assert len(server.seen) == 1

    @pytest.mark.parametrize("method", ["GET", "POST"])
    @pytest.mark.parametrize(
        ("path", "message", "asked"),
        [
            ("/elsewhere", "sent a redirect not followed: http://localhost:1 is not one of", 1),
            ("/loop", "sent an unusable reply: TooManyRedirects", 4),
            ("/garbled", "sent an unusable reply: DecodingError", 1),
            ("/ftp", "sent an unusable reply: UnsupportedProtocol", 1),
        ],
    )
    def test_a_reply_it_cannot_use_is_not_retried(self, http_server, method, path, message, asked):
        server = http_server()
        for verb in {method, "GET"}:
            server.route(verb, "/elsewhere", (307, {"Location": "http://localhost:1/x?token=hunter2"}, b""))
            server.route(verb, "/loop", (307, {"Location": "/loop"}, b""))
            server.route(verb, "/garbled", (200, {"Content-Encoding": "gzip"}, b"not gzip"))
            server.route(verb, "/ftp", (307, {"Location": "ftp://localhost/x"}, b""))
        origins = None if path == "/ftp" else [server.url]
        transport = ScaloHttpTransport(retries=3, follow_redirects=True, max_redirects=3, origins=origins)

        with pytest.raises(TransportError) as caught:
            _send(transport, method, f"{server.url}{path}")

        assert _report(caught.value) == ("bad_reply", ExitCode.GENERAL, False, "check what it did")
        assert message in str(caught.value)
        assert "hunter2" not in str(caught.value)
        assert len(server.seen) == asked

    def test_an_origin_not_allowed_is_not_sent(self, http_server):
        server = http_server()
        with pytest.raises(TransportError) as caught:
            _send(ScaloHttpTransport(origins=["https://api.example.com"]), "POST", f"{server.url}/x?token=hunter2")
        assert _report(caught.value) == ("origin_refused", ExitCode.USAGE, False, "check the endpoint URL")
        assert "hunter2" not in str(caught.value)
        assert server.seen == []

    @pytest.mark.parametrize("home", [True, False], ids=["same-origin", "another-origin"])
    def test_a_redirect_carries_credentials_to_the_same_origin_alone(self, http_server, home):
        first, second = http_server(), http_server()
        target = first if home else second
        first.route("GET", "/moved", (302, {"Location": f"{target.url}/landed"}, b""))
        target.route("GET", "/landed", (200, {}, b"{}"))
        seen = []
        hooks = {"request": [lambda request: seen.append(request.url.path)]}
        transport = ScaloHttpTransport(follow_redirects=True, event_hooks=hooks)

        reply = _send(transport, "GET", f"{first.url}/moved", credentials={"X-API-Key": "k", "Authorization": "t"})

        assert reply.status == 200
        landed = target.seen[-1]["headers"]
        assert (landed.get("x-api-key"), landed.get("authorization")) == (("k", "t") if home else (None, None))
        assert seen == ["/moved", "/landed"]

    def test_a_timeout_of_its_own_is_refused_at_once(self):
        with pytest.raises(TypeError, match="each request has its own"):
            ScaloHttpTransport(timeout=5)

    @pytest.mark.parametrize("attempts", [1, 2])
    def test_retries_counts_the_attempts_a_read_gets(self, http_server, attempts):
        server = http_server()
        server.route("GET", "/down", (503, {}, b""))

        reply = _send(ScaloHttpTransport(retries=attempts), "GET", f"{server.url}/down")

        assert reply.status == 503
        assert len(server.seen) == attempts
