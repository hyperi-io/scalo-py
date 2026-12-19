# Project:   scalo
# File:      tests/unit/api/test_forwarded.py
# Purpose:   TrustedProxies and ForwardedHeadersMiddleware take the client only from a trusted peer
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""The trust list, the right-to-left walk, and the scope the middleware rewrites."""

import pytest
from fastapi import FastAPI, Request
from starlette.testclient import TestClient

from scalo.api import ForwardedHeadersMiddleware, TrustedProxies


@pytest.mark.parametrize(
    ("value", "trusted", "untrusted"),
    [
        pytest.param(
            "10.0.0.0/8, 192.168.1.5",
            ["10.9.9.9", "192.168.1.5", "::ffff:10.1.1.1"],
            ["192.168.1.6"],
            id="cidr-and-address",
        ),
        pytest.param("*", ["8.8.8.8", "not-an-ip"], [], id="star"),
        pytest.param("", [], ["10.0.0.1", "127.0.0.1"], id="empty-trusts-none"),
        pytest.param("fd00::/8", ["fd12::1"], ["fe80::1", "garbage"], id="ipv6"),
    ],
)
def test_the_trust_list(value, trusted, untrusted):
    proxies = TrustedProxies.parse(value)
    assert all(proxies.trusts(host) for host in trusted)
    assert not any(proxies.trusts(host) for host in untrusted)


@pytest.mark.parametrize("value", ["10.0.0.0/33", "proxy.internal", "10.0.0.1, nonsense"])
def test_a_bad_entry_fails_at_startup(value):
    with pytest.raises(ValueError, match="not an IP address or CIDR network"):
        TrustedProxies.parse(value)


@pytest.mark.parametrize(
    ("forwarded_for", "client"),
    [
        pytest.param("203.0.113.7, 10.0.0.2", ("203.0.113.7", 0), id="rightmost-untrusted"),
        pytest.param("6.6.6.6, 203.0.113.7, 10.0.0.2", ("203.0.113.7", 0), id="spoofed-left-ignored"),
        pytest.param("10.0.0.3, 10.0.0.2", ("10.0.0.3", 0), id="all-trusted-leftmost"),
        pytest.param("203.0.113.7:4321", ("203.0.113.7", 4321), id="ipv4-port"),
        pytest.param("[2001:db8::1]:443, 10.0.0.2", ("2001:db8::1", 443), id="ipv6-port"),
        pytest.param("unknown, 10.0.0.2", ("10.0.0.2", 0), id="non-ip-skipped"),
        pytest.param("garbage, ,", None, id="no-ip"),
        pytest.param("203.0.113.7:99999", None, id="bad-port"),
    ],
)
def test_the_client_is_the_rightmost_untrusted_hop(forwarded_for, client):
    assert TrustedProxies.parse("10.0.0.0/8").client(forwarded_for) == client


@pytest.mark.parametrize(
    ("peer", "headers", "seen"),
    [
        pytest.param(
            "10.0.0.2",
            {"x-forwarded-for": "203.0.113.7", "x-forwarded-proto": "https"},
            ["203.0.113.7", "https"],
            id="trusted-peer",
        ),
        pytest.param("::ffff:10.0.0.2", {"x-forwarded-for": "203.0.113.7"}, ["203.0.113.7", "http"], id="mapped-peer"),
        pytest.param(
            "198.51.100.9",
            {"x-forwarded-for": "203.0.113.7", "x-forwarded-proto": "https"},
            ["198.51.100.9", "http"],
            id="untrusted-peer",
        ),
        pytest.param("10.0.0.2", {"x-forwarded-proto": "gopher"}, ["10.0.0.2", "http"], id="unknown-scheme"),
    ],
)
def test_the_middleware_rewrites_only_for_a_trusted_peer(peer, headers, seen):
    app = FastAPI()
    app.add_middleware(ForwardedHeadersMiddleware, trusted=TrustedProxies.parse("10.0.0.0/8"))

    @app.get("/who")
    async def who(request: Request) -> list[str]:
        return [request.client.host if request.client else "", request.url.scheme]

    client = TestClient(app, client=(peer, 50000))
    assert client.get("/who", headers=headers).json() == seen
