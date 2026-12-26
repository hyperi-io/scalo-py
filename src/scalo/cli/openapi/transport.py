#  Project:   scalo
#  File:      src/scalo/cli/openapi/transport.py
#  Purpose:   The HTTP layer the generated CLI sends through: stdlib by default, scalo.http on request
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The one place the generated CLI touches the network.

:class:`UrllibTransport` is the default and needs nothing beyond the standard
library, so ``scalo[cli]`` stays Typer and JMESPath. :class:`ScaloHttpTransport`
sends through :mod:`scalo.http` instead, retrying GET and HEAD, for a consumer that
has the ``http`` extra. A test hands in its own :class:`Transport`, such as one
backed by an in-process ASGI app.
"""

import http.client
import json
import re
import socket
import ssl
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urljoin, urlsplit

# Methods a retry cannot turn into a second write.
_IDEMPOTENT = frozenset({"GET", "HEAD"})

# What the standard library gives when the connection was never made.
_NEVER_CONNECTED = (socket.gaierror, ConnectionRefusedError, ssl.SSLCertVerificationError)


@dataclass(frozen=True, slots=True)
class Response:
    """One HTTP response, whatever sent it.

    Attributes:
        status: The status code.
        headers: Response headers, names lower-cased.
        content: The body as sent.
        reason: The reason phrase, when the transport reports one.
        redirected: Whether a redirect led to it, so another request was answered first.
    """

    status: int
    headers: Mapping[str, str] = field(default_factory=dict)
    content: bytes = b""
    reason: str = ""
    redirected: bool = False

    @property
    def ok(self) -> bool:
        """Whether the status is 2xx."""
        return 200 <= self.status < 300

    def json(self) -> Any:
        """The body parsed as JSON, ``None`` when it is empty.

        Raises:
            ValueError: When the body is not JSON.
        """
        if not self.content:
            return None
        return json.loads(self.content)


class TransportError(Exception):
    """The request got no usable HTTP answer.

    Args:
        *args: What went wrong.
        method: The request's HTTP method. The client fills it in where a transport leaves it out.
    """

    error_type = "connection"
    # A subclass whose __init__ skips this one still has a method.
    method = ""

    def __init__(self, *args: object, method: str = "") -> None:
        super().__init__(*args)
        self.method = method


class UnreachableError(TransportError):
    """No connection was made, so nothing was sent and any request can be sent again."""


class NotSentError(TransportError):
    """The request could not be sent as it stands, so sending it again fails the same way."""

    error_type = "not_sent"


class OriginRefusedError(NotSentError):
    """The request named an origin outside the client's ``origins``."""

    error_type = "origin_refused"


class BadReplyError(TransportError):
    """The API answered with something unusable."""

    error_type = "bad_reply"


class ReplyTooLargeError(BadReplyError):
    """The API answered with a body over the client's limit."""

    error_type = "reply_too_large"


class Transport(Protocol):
    """Sends one request and returns the response, whatever its status."""

    def send(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        credentials: Mapping[str, str],
        content: bytes | None,
        timeout: float,
    ) -> Response:
        """Send one request.

        Args:
            method: The HTTP method.
            url: The absolute URL, query string included.
            headers: Request headers.
            credentials: Authentication headers, never sent on to another host by a redirect.
            content: The request body, if any.
            timeout: Seconds to wait for the answer.

        Returns:
            The response, 4xx and 5xx included.

        Raises:
            TransportError: No usable HTTP answer arrived. A write that raises it is reported as not to be repeated,
                unless it is an :class:`UnreachableError`.
        """
        ...


def _lower(headers: Any) -> dict[str, str]:
    return {str(name).lower(): str(value) for name, value in headers.items()}


def without_password(url: str) -> str:
    """Return ``url`` without anything ahead of its last ``@``, its scheme apart.

    A password can hold a ``/``, ``?`` or ``#`` that ends the host for a URL parser, or make the URL one it rejects.
    """
    return re.sub(r"\A((?:[a-zA-Z][-+.a-zA-Z0-9]*:)?//)?.*@", r"\1", url, flags=re.DOTALL)


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"


def _check_url(url: str) -> None:
    """Refuse a URL no transport can send, never quoting it, because it can hold a password.

    Raises:
        NotSentError: Not an absolute http or https URL.
    """
    try:
        parts = urlsplit(url)
        usable = parts.scheme in ("http", "https") and bool(parts.hostname) and parts.port != 0
    except ValueError:
        usable = False
    if not usable:
        raise NotSentError("the endpoint is not an http or https URL with a host")


class _Redirects(urllib.request.HTTPRedirectHandler):
    """Follows redirects to http and https URLs, and notes that the API answered."""

    followed = False

    def http_error_302(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        self.followed = True
        location = headers.get("location") or headers.get("uri")
        try:
            usable = location is None or urlsplit(urljoin(req.full_url, location)).scheme in ("http", "https")
        except ValueError:
            usable = False
        if not usable:
            fp.close()
            # The standard library's own refusal quotes the URL.
            raise BadReplyError(f"{_origin(req.full_url)} sent a redirect to a URL that is not http or https")
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


class UrllibTransport:
    """Standard-library transport with scalo's TLS posture and no retries.

    Credentials go on as unredirected headers, so a redirect never carries them
    to another host.

    Args:
        context: TLS context. ``None`` uses :func:`scalo.crypto.ssl_context`.
    """

    def __init__(self, *, context: ssl.SSLContext | None = None) -> None:
        self._context = context

    def send(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        credentials: Mapping[str, str],
        content: bytes | None,
        timeout: float,
    ) -> Response:
        """See :meth:`Transport.send`."""
        _check_url(url)
        if "@" in urlsplit(url).netloc:
            raise NotSentError("the endpoint holds a user and password, which UrllibTransport can't send")
        request = urllib.request.Request(url, data=content, method=method.upper())  # noqa: S310
        for name, value in headers.items():
            request.add_header(name, value)
        for name, value in credentials.items():
            request.add_unredirected_header(name, value)
        if self._context is None:
            from scalo.crypto import ssl_context

            self._context = ssl_context()
        redirects = _Redirects()
        opener = urllib.request.build_opener(redirects, urllib.request.HTTPSHandler(context=self._context))
        try:
            try:
                reply = opener.open(request, timeout=timeout)
            except urllib.error.HTTPError as error:
                reply = error
            with reply:
                return Response(
                    int(reply.status or 0),
                    _lower(reply.headers),
                    reply.read(),
                    str(reply.reason or ""),
                    redirected=redirects.followed,
                )
        except (http.client.InvalidURL, ValueError) as error:
            if redirects.followed:
                raise BadReplyError(f"{_origin(url)} sent a redirect that can't be followed") from error
            # The error can quote the header or URL it refused.
            raise NotSentError(f"the request to {_origin(url)} is not valid HTTP") from None
        # A connection closed with no answer is both of these errors, and it is not a reply.
        except OSError as error:
            reason = getattr(error, "reason", None) or error
            opening = isinstance(error, urllib.error.URLError) and not redirects.followed
            kind = UnreachableError if opening and isinstance(reason, _NEVER_CONNECTED) else TransportError
            raise kind(f"could not reach {_origin(url)}: {reason}", method=method.upper()) from error
        except http.client.HTTPException as error:
            raise BadReplyError(f"{_origin(url)} sent an unusable reply: {type(error).__name__}") from error


class ScaloHttpTransport:
    """Transport over :class:`scalo.http.HttpClient`, retrying only GET and HEAD.

    A retried POST, PUT, PATCH or DELETE could write twice, so those get one attempt.

    Args:
        retries: Attempts for a GET or HEAD.
        **client_kwargs: Passed to ``HttpClient``, such as ``crypto_profile`` or ``cafile``. A redirect is followed
            with ``follow_redirects=True``, and one to another origin doesn't get the credentials. ``timeout`` is
            each request's own.

    Raises:
        ImportError: Without the ``http`` extra.
        TypeError: ``timeout`` is given.
    """

    def __init__(self, *, retries: int = 3, **client_kwargs: Any) -> None:
        try:
            import httpx2

            from scalo.http import HttpClient, OriginError, ResponseTooLargeError
            from scalo.http.origins import origin
        except ImportError as exc:
            raise ImportError("ScaloHttpTransport needs the 'http' extra: pip install 'scalo[http]'") from exc
        if "timeout" in client_kwargs:
            raise TypeError("ScaloHttpTransport takes no timeout, because each request has its own")
        self._httpx = httpx2
        self._client_class = HttpClient
        self._too_large = ResponseTooLargeError
        self._origin_error = OriginError
        self._origin_of = origin
        self._retries = retries
        self._client_kwargs = client_kwargs

    def send(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        credentials: Mapping[str, str],
        content: bytes | None,
        timeout: float,
    ) -> Response:
        """See :meth:`Transport.send`."""
        _check_url(url)
        verb = method.upper()
        attempts = self._retries if verb in _IDEMPOTENT else 1
        httpx2 = self._httpx
        answers: list[int] = []
        kwargs: dict[str, Any] = {**self._client_kwargs, "event_hooks": self._hooks(url, credentials, answers)}
        # HttpClient counts the retries after the first attempt, and resends a PUT or DELETE if it has any.
        with self._client_class(timeout=timeout, retries=max(attempts - 1, 0), **kwargs) as client:
            send = getattr(client, verb.lower())
            try:
                reply = send(url, headers={**headers, **credentials}, content=content)
            except httpx2.HTTPStatusError as error:
                reply = error.response
            except self._too_large as error:
                raise ReplyTooLargeError(f"{_origin(url)} sent a {error}") from error
            except self._origin_error as error:
                if answers:
                    raise BadReplyError(f"{_origin(url)} sent a redirect not followed: {error}") from error
                raise OriginRefusedError(str(error)) from error
            except (httpx2.TooManyRedirects, httpx2.DecodingError, httpx2.UnsupportedProtocol) as error:
                raise BadReplyError(f"{_origin(url)} sent an unusable reply: {type(error).__name__}") from error
            except (httpx2.LocalProtocolError, httpx2.InvalidURL, ValueError) as error:
                if answers:
                    raise BadReplyError(f"{_origin(url)} sent a redirect that can't be followed") from error
                # The error can quote the header or URL it refused.
                raise NotSentError(f"the request to {_origin(url)} is not valid HTTP") from None
            except httpx2.TransportError as error:
                connecting = isinstance(error, httpx2.ConnectError | httpx2.ConnectTimeout | httpx2.PoolTimeout)
                kind = UnreachableError if connecting and not answers else TransportError
                raise kind(f"could not reach {_origin(url)}: {type(error).__name__}", method=verb) from error
        return Response(
            reply.status_code,
            _lower(reply.headers),
            reply.content,
            reply.reason_phrase,
            redirected=bool(reply.history),
        )

    def _hooks(self, url: str, credentials: Mapping[str, str], answers: list[int]) -> dict[str, list[Any]]:
        """Return the caller's event hooks with two more: one keeps credentials to ``url``'s origin, one notes each answer."""
        home = self._origin_of(url)

        def keep_credentials_home(request: Any) -> None:
            if self._origin_of(request.url) != home:
                for name in credentials:
                    request.headers.pop(name, None)

        def note(response: Any) -> None:
            answers.append(response.status_code)

        hooks = self._client_kwargs.get("event_hooks") or {}
        return {
            "request": [*hooks.get("request", []), keep_credentials_home],
            "response": [note, *hooks.get("response", [])],
        }
