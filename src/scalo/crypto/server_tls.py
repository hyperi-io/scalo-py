# Project:   scalo
# File:      src/scalo/crypto/server_tls.py
# Purpose:   A server context that serves a renewed certificate without a restart
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""A server ``ssl.SSLContext`` that serves a renewed certificate without a restart."""

import logging
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

from scalo._file_stamps import read_stamps

logger = logging.getLogger(__name__)


def _reject_encrypted_key() -> str:
    """Fail a reload whose key needs a passphrase, where OpenSSL would stop the server to prompt for one."""
    raise ValueError("the private key is encrypted")


class ReloadingServerContext(ssl.SSLContext):
    """A server context that wraps each new connection with the newest certificate, key and client CA.

    The files are looked at as a connection arrives, at most once per interval. A changed set is
    loaded into a fresh context, and one that fails to load leaves the context in service. A whole
    context is swapped, not a certificate, so a removed client CA stops a resumed session as well.
    """

    def watch(self, load: Callable[..., None], paths: Sequence[Path], interval: float, metrics: Any = None) -> None:
        """Load this context, and reload when ``paths`` change.

        Args:
            load: Sets the profile, certificate, key and client CA on the context it is given.
            paths: The files ``load`` reads.
            interval: Seconds between looks at the files.
            metrics: A ``MetricsManager`` to count reloads on.
        """
        self._load, self._paths, self._interval = load, paths, interval
        self._lock = threading.Lock()
        self._alpn: list[str] | None = None
        self._failure: str | None = None
        # Stamped before the load, so a file that changes during it is loaded again.
        self._stamps = read_stamps(paths)
        load(self)
        self._current: ssl.SSLContext = self
        self._due = time.monotonic() + interval
        self._counts: dict[str, Any] = {}
        if metrics is not None:
            reloads = metrics.counter(
                "tls_certificate_reloads_total", "Reloads of a changed server certificate", labels=["result"]
            )
            self._counts = {result: reloads.labels(result=result) for result in ("success", "failure")}

    def set_alpn_protocols(self, alpn_protocols: Iterable[str]) -> None:
        """Offer these protocols now and after every reload."""
        self._alpn = list(alpn_protocols)
        for context in {self, self._current}:
            ssl.SSLContext.set_alpn_protocols(context, self._alpn)

    def wrap_bio(self, *args: Any, **kwargs: Any) -> ssl.SSLObject:
        """Wrap a connection's buffers with the newest context, as asyncio does for each connection."""
        return ssl.SSLContext.wrap_bio(self._newest(), *args, **kwargs)

    def wrap_socket(self, sock: socket.socket, *args: Any, **kwargs: Any) -> ssl.SSLSocket:
        """Wrap a connection's socket with the newest context, and a listening one with this context.

        A listening socket wraps each connection it accepts with the context it holds.
        """
        try:
            sock.getpeername()
        except OSError:
            return ssl.SSLContext.wrap_socket(self, sock, *args, **kwargs)
        return ssl.SSLContext.wrap_socket(self._newest(), sock, *args, **kwargs)

    def _newest(self) -> ssl.SSLContext:
        """Return the context to serve, reloaded first when a look is due and the files changed."""
        if time.monotonic() >= self._due and self._lock.acquire(blocking=False):
            try:
                self._reload()
            finally:
                self._due = time.monotonic() + self._interval
                self._lock.release()
        return self._current

    def _reload(self) -> None:
        """Swap in a fresh context when the files changed, or log once why the old one stays."""
        stamps = read_stamps(self._paths)
        if stamps == self._stamps:
            self._failure = None
            return
        names = ", ".join(str(path) for path in self._paths)
        fresh = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        try:
            self._load(fresh, password=_reject_encrypted_key)
        except (OSError, ValueError) as e:
            reason = str(e)
            if reason != self._failure:
                logger.error("TLS certificate reload failed, keeping the one in service: %s: %s", names, reason)
            self._failure = reason
            self._count("failure")
            return
        if self._alpn is not None:
            fresh.set_alpn_protocols(self._alpn)
        # An app may have asked for a client certificate or a CRL check on the context it was given.
        fresh.options = self.options
        fresh.verify_flags = self.verify_flags
        fresh.verify_mode = self.verify_mode
        self._current, self._stamps, self._failure = fresh, stamps, None
        logger.info("TLS certificate reloaded: %s", names)
        self._count("success")

    def _count(self, result: str) -> None:
        """Count one reload, when there is a counter."""
        if self._counts:
            self._counts[result].inc()
