# Project:   scalo
# File:      tests/unit/test_outbound.py
# Purpose:   confine_outbound_url refuses URLs that would make the service call itself or its node
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""The outbound URL guard: schemes, blocked names and addresses, resolution, and the 422."""

import socket

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from scalo import outbound
from scalo.api import install_problem_handlers
from scalo.outbound import BlockedUrlError, confine_outbound_url, refuse_blocked_host


@pytest.fixture
def resolves_to(monkeypatch):
    """Make every name resolve to the given addresses, so no test reaches DNS."""

    def answer(*addresses: str) -> None:
        def getaddrinfo(host, port, *args, **kwargs):
            return [
                (socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port))
                for a in addresses
            ]

        monkeypatch.setattr(outbound.socket, "getaddrinfo", getaddrinfo)

    return answer


@pytest.mark.parametrize(
    ("url", "code"),
    [
        pytest.param("ftp://feeds.example.com/x", "bad_url_scheme", id="ftp"),
        pytest.param("file:///etc/passwd", "bad_url_scheme", id="file"),
        pytest.param("gopher://example.com", "bad_url_scheme", id="gopher"),
        pytest.param("http:///path", "bad_url", id="no-host"),
        pytest.param("http://example.com:99999/", "bad_url", id="bad-port"),
        pytest.param("http://localhost/", "host_blocked", id="localhost"),
        pytest.param("http://LOCALHOST./", "host_blocked", id="localhost-case-dot"),
        pytest.param("http://metadata.google.internal/", "host_blocked", id="gcp-metadata-name"),
        pytest.param("http://169.254.169.254/latest/meta-data", "host_blocked", id="aws-metadata"),
        pytest.param("http://127.0.0.2/", "host_blocked", id="loopback-range"),
        pytest.param("http://[::1]/", "host_blocked", id="ipv6-loopback"),
        pytest.param("http://[::ffff:127.0.0.1]/", "host_blocked", id="ipv4-mapped-loopback"),
        pytest.param("http://[fe80::1]/", "host_blocked", id="ipv6-link-local"),
        pytest.param("http://0.0.0.0/", "host_blocked", id="unspecified"),
        pytest.param("http://224.0.0.1/", "host_blocked", id="multicast"),
        pytest.param("http://240.0.0.1/", "host_blocked", id="reserved"),
        pytest.param("http://[fd00:ec2::254]/latest/meta-data", "host_blocked", id="aws-metadata-ipv6"),
        pytest.param("http://[FD20:CE:0::254]/computeMetadata/v1/", "host_blocked", id="gcp-metadata-ipv6"),
        pytest.param("http://%31%32%37.0.0.1/", "host_blocked", id="percent-encoded-loopback"),
        pytest.param("http://%6c%6fcalhost/", "host_blocked", id="percent-encoded-name"),
        pytest.param("http://a%40127.0.0.1/", "host_blocked", id="percent-encoded-at"),
        pytest.param("http://a\x00b/", "host_blocked", id="null-in-host"),
        pytest.param("http://[", "bad_url", id="unclosed-bracket"),
        pytest.param("http://[example.com]/", "bad_url", id="bracketed-name"),
        pytest.param("http://example.com\u2100/", "bad_url", id="netloc-changes-under-nfkc"),
    ],
)
def test_a_url_the_service_may_not_call_is_refused(url, code):
    with pytest.raises(BlockedUrlError) as raised:
        confine_outbound_url(url, "webhook")
    assert raised.value.code == code
    assert "webhook" in str(raised.value)


@pytest.mark.parametrize(
    ("addresses", "blocked"),
    [
        pytest.param(("93.184.215.14",), False, id="public"),
        pytest.param(("10.1.2.3",), False, id="private-allowed"),
        pytest.param(("93.184.215.14", "127.0.0.1"), True, id="any-blocked-answer"),
        pytest.param(("169.254.169.254",), True, id="rebinds-to-metadata"),
        pytest.param(("fe80::1%eth0",), True, id="scoped-link-local"),
        pytest.param(("fd00:ec2::254",), True, id="rebinds-to-ipv6-metadata"),
        pytest.param(("fd00:ec2::253",), False, id="neighbouring-unique-local"),
        pytest.param((), False, id="lookup-fails"),
    ],
)
def test_a_name_is_checked_by_what_it_resolves_to(resolves_to, addresses, blocked):
    resolves_to(*addresses)
    if blocked:
        with pytest.raises(BlockedUrlError, match="resolves to a blocked address"):
            confine_outbound_url("https://feeds.example.com/rules", "feed")
    else:
        confine_outbound_url("https://feeds.example.com/rules", "feed")


def test_a_lookup_error_is_not_a_refusal(monkeypatch):
    def fail(*args, **kwargs):
        raise socket.gaierror("no DNS")

    monkeypatch.setattr(outbound.socket, "getaddrinfo", fail)
    confine_outbound_url("https://feeds.example.com/", "feed")


@pytest.mark.parametrize(("host", "refused"), [("idp.example.com", False), ("other.example.com", True)])
def test_an_allow_list_confines_the_host(resolves_to, host, refused):
    resolves_to("93.184.215.14")
    if refused:
        with pytest.raises(BlockedUrlError) as raised:
            confine_outbound_url(f"https://{host}/", "issuer", allowed_hosts={"idp.example.com"})
        assert raised.value.code == "host_not_allowed"
    else:
        confine_outbound_url(f"https://{host}/", "issuer", allowed_hosts={"idp.example.com"})


def test_without_a_port_only_the_written_name_is_checked(monkeypatch):
    monkeypatch.setattr(outbound.socket, "getaddrinfo", pytest.fail)
    refuse_blocked_host("token-not-a-host", "url")
    with pytest.raises(BlockedUrlError):
        refuse_blocked_host("127.0.0.1", "url")


@pytest.mark.parametrize(
    "url",
    ["http://user%40corp:p%25w@feeds.example.com/", "https://feeds.example.com/a%20b?q=%31"],
    ids=["userinfo", "path-and-query"],
)
def test_a_percent_sign_outside_the_host_passes(resolves_to, url):
    resolves_to("93.184.215.14")
    confine_outbound_url(url, "feed")


def test_a_route_that_raises_it_answers_422_with_its_code():
    app = FastAPI()
    install_problem_handlers(app)

    @app.post("/webhooks")
    async def create(url: str) -> None:
        confine_outbound_url(url, "url")

    response = TestClient(app).post("/webhooks", params={"url": "http://169.254.169.254/"})
    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == "host_blocked"
