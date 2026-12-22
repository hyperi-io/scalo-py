# Project:   scalo
# File:      outbound.py
# Purpose:   Refuse a caller-chosen URL that would make the service call itself or its node
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""Check a URL a caller chose before the service connects to it.

A webhook, a feed or an identity provider URL taken from a request decides where the
service connects. :func:`confine_outbound_url` takes http and https only, and refuses a
host that names or resolves to a loopback, link-local (the cloud metadata endpoint among
them), unspecified, multicast or reserved address, or to an IPv6 metadata address. A host
holding a percent sign is refused, because some clients decode it before they connect. A
private RFC 1918 host passes, as internal services are legitimate. The check resolves the
name, so the address the client connects to can still differ when DNS changes between the
two. An async caller runs it off the event loop.
"""

import ipaddress
import socket
from collections.abc import Collection
from urllib.parse import urlsplit

__all__ = ["BlockedUrlError", "confine_outbound_url", "refuse_blocked_host"]

_BLOCKED_NAMES = frozenset({"localhost", "metadata", "metadata.google.internal"})

# AWS's and Google's IPv6 metadata servers, unique local addresses rather than link-local ones.
_METADATA_ADDRESSES = frozenset({ipaddress.ip_address("fd00:ec2::254"), ipaddress.ip_address("fd20:ce::254")})


class BlockedUrlError(ValueError):
    """A URL the service may not call. ``install_problem_handlers`` answers it with 422.

    Attributes:
        code: ``bad_url_scheme``, ``bad_url``, ``host_blocked`` or ``host_not_allowed``.
    """

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


def _blocked(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    # An IPv4-mapped IPv6 address is checked as the IPv4 address it carries.
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return (
        address.is_loopback
        or address.is_link_local
        or address.is_unspecified
        or address.is_multicast
        or address.is_reserved
        or address in _METADATA_ADDRESSES
    )


def refuse_blocked_host(host: str, field: str, *, resolve_port: int | None = None) -> None:
    """Refuse ``host`` when it names, or with ``resolve_port`` resolves to, a blocked address.

    Without ``resolve_port`` only the name as written is checked, for a host that may be a
    credential no resolver should see. A failed lookup is not a refusal, so a service with
    no DNS can still save its config.

    Raises:
        BlockedUrlError: ``host_blocked``.
    """
    name = host.strip("[]").rstrip(".").lower()
    if "%" in name or "\0" in name:
        raise BlockedUrlError(f"{field} host holds a percent sign or a null character", "host_blocked")
    if name in _BLOCKED_NAMES:
        raise BlockedUrlError(f"{field} host {name!r} is blocked", "host_blocked")
    try:
        literal = ipaddress.ip_address(name)
    except ValueError:
        literal = None
    if literal is not None:
        if _blocked(literal):
            raise BlockedUrlError(f"{field} host {name!r} is blocked ({literal})", "host_blocked")
        return
    if resolve_port is None:
        return
    try:
        infos = socket.getaddrinfo(name, resolve_port, proto=socket.IPPROTO_TCP)
    except OSError, UnicodeError:
        return
    for info in infos:
        if _blocked(ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])):
            raise BlockedUrlError(f"{field} host {name!r} resolves to a blocked address", "host_blocked")


def confine_outbound_url(url: str, field: str, *, allowed_hosts: Collection[str] = ()) -> None:
    """Refuse ``url`` unless it is http or https to a host the service may call.

    Args:
        url: The URL as the caller sent it.
        field: The request field, named in the refusal.
        allowed_hosts: Lowercase host names the URL must use, or empty for any.

    Raises:
        BlockedUrlError: ``bad_url_scheme``, ``bad_url``, ``host_blocked`` or ``host_not_allowed``.
    """
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        raise BlockedUrlError(f"{field} is not a URL", "bad_url") from None
    if parsed.scheme not in ("http", "https"):
        raise BlockedUrlError(f"{field} must be http(s)", "bad_url_scheme")
    host = (parsed.hostname or "").rstrip(".").lower()
    if not host:
        raise BlockedUrlError(f"{field} has no host", "bad_url")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise BlockedUrlError(f"{field} has an invalid port", "bad_url") from None
    refuse_blocked_host(host, field, resolve_port=port)
    if allowed_hosts and host not in allowed_hosts:
        raise BlockedUrlError(f"{field} host {host!r} is not an allowed host", "host_not_allowed")
