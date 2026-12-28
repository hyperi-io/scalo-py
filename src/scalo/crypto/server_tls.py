# Project:   scalo
# File:      src/scalo/crypto/server_tls.py
# Purpose:   A server context that serves a renewed certificate without a restart
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""A server ``ssl.SSLContext`` that serves a renewed certificate without a restart."""

import logging
import math
import os
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

from scalo._file_stamps import read_stamps
from scalo.crypto.expiry import ExpiryWatch

logger = logging.getLogger(__name__)

# The most seconds between looks at the expiry dates while connections arrive.
_EXPIRY_INTERVAL = 3600


def reject_encrypted_key() -> str:
    """Fail a load whose key needs a passphrase, where OpenSSL would stop the process to prompt for one."""
    raise ValueError("the private key is encrypted")


_KEPT_SETTINGS = (
    "maximum_version",
    "minimum_version",
    "num_tickets",
    "options",
    "post_handshake_auth",
    "sni_callback",
    "verify_flags",
    "verify_mode",
)


class ReloadingServerContext(ssl.SSLContext):
    """A server context that wraps each new connection with the newest certificate, key and client CA.

    The files are looked at as a connection arrives, at most once per interval. A changed set is
    loaded into a fresh context, and one that fails to load leaves the context in service. A whole
    context is swapped, not a certificate, so a removed client CA stops a resumed session as well.
    """

    def watch(
        self,
        load: Callable[..., None],
        paths: Sequence[Path],
        interval: float,
        metrics: Any = None,
        listener: str | None = None,
    ) -> None:
        """Load this context, and reload when ``paths`` change.

        Args:
            load: Sets the profile, certificate, key and client CA on the context it is given.
            paths: The files ``load`` reads, the certificate first.
            interval: Seconds between looks at the files, or 0 to load them once.
            metrics: A ``MetricsManager`` to count reloads and report expiries on.
            listener: The listener's name, on the expiry gauge and warning.
        """
        self._load, self._paths, self._interval = load, paths, interval
        # Held across a reload and across each load the app makes, so neither undoes the other.
        self._lock = threading.Lock()
        self._alpn: list[str] | None = None
        self._expiry = ExpiryWatch(listener, metrics)
        self._cert_file = paths[0]
        # What the app loads into this context itself: the method's name and arguments.
        self._loaded: list[tuple[str, tuple[Any, ...]]] = []
        self._failure: str | None = None
        # Stamped before the load, so a file that changes during it is loaded again.
        self._stamps = read_stamps(paths)
        self._current: ssl.SSLContext = self
        load(self)
        # Only what the app adds after this has to be added to a fresh context.
        self._loaded.clear()
        self._due = time.monotonic() + (interval or math.inf)
        self._counts: dict[str, Any] = {}
        if metrics is not None:
            reloads = metrics.counter(
                "tls_certificate_reloads_total", "Reloads of a changed server certificate", labels=["result"]
            )
            self._counts = {result: reloads.labels(result=result) for result in ("success", "failure")}
        self._report_expiry()
        self._report_due = time.monotonic() + _EXPIRY_INTERVAL

    def set_alpn_protocols(self, alpn_protocols: Iterable[str]) -> None:
        """Offer these protocols now and after every reload."""
        self._alpn = list(alpn_protocols)
        for context in {self, self._current}:
            ssl.SSLContext.set_alpn_protocols(context, self._alpn)

    def load_verify_locations(self, cafile: Any = None, capath: Any = None, cadata: Any = None) -> None:
        """Trust these client CAs now and after every reload. A changed file is loaded again."""
        with self._lock:
            cafile, capath = self._watched(cafile), self._watched(capath)
            super().load_verify_locations(cafile, capath, cadata)
            self._keep("load_verify_locations", cafile, capath, cadata)
            self._expiry.trust(self._current.get_ca_certs(binary_form=True))

    def load_cert_chain(self, certfile: Any, keyfile: Any = None, password: Any = None) -> None:
        """Serve this certificate as well, now and after every reload. A changed file is loaded again."""
        with self._lock:
            certfile, keyfile = self._watched(certfile), self._watched(keyfile)
            super().load_cert_chain(certfile, keyfile, password)
            self._keep("load_cert_chain", certfile, keyfile, password or reject_encrypted_key)
            self._expiry.serve(certfile)

    def set_default_verify_paths(self) -> None:
        """Trust the OS store for client certificates now and after every reload."""
        with self._lock:
            super().set_default_verify_paths()
            self._keep("set_default_verify_paths")
            self._expiry.trust(self._current.get_ca_certs(binary_form=True))

    def _report_expiry(self) -> None:
        """Set the expiry gauge, and warn when a warning is due."""
        self._expiry.report(checks_clients=self.verify_mode is not ssl.CERT_NONE)

    def _watched(self, file: Any) -> Any:
        """Return ``file`` as an absolute path, looked at from now on, or None when there is none."""
        if file is None:
            return None
        path = Path(os.path.abspath(os.fsdecode(file)))
        if path not in self._stamps:
            # Stamped before the load, so a change during it is loaded again.
            self._stamps |= read_stamps([path])
            self._paths = [*self._paths, path]
        return path

    def _keep(self, method: str, *args: Any) -> None:
        """Load the same into the context in service, and note it for each fresh one."""
        if (method, args) in self._loaded:
            self._loaded.remove((method, args))
        # Of two certificates with one key type the last loaded is served.
        self._loaded.append((method, args))
        self._report_due = 0.0
        if self._current is not self:
            getattr(self._current, method)(*args)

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
        now = time.monotonic()
        if now >= min(self._due, self._report_due) and self._lock.acquire(blocking=False):
            files_due = now >= self._due
            try:
                if files_due:
                    self._reload()
                self._report_expiry()
            finally:
                now = time.monotonic()
                if files_due:
                    self._due = now + self._interval
                self._report_due = now + _EXPIRY_INTERVAL
                self._lock.release()
        current = self._current
        if current is not self:
            self._copy_settings(current)
        return current

    def _copy_settings(self, context: ssl.SSLContext) -> None:
        """Give ``context`` each setting an app has changed on this one."""
        for name in _KEPT_SETTINGS:
            wanted = getattr(self, name)
            if getattr(context, name) != wanted:
                setattr(context, name, wanted)

    def _reload(self) -> None:
        """Swap in a fresh context when the files changed, or log once why the old one stays."""
        stamps = read_stamps(self._paths)
        if stamps == self._stamps:
            self._failure = None
            return
        names = ", ".join(str(path) for path in self._paths)
        fresh = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        try:
            self._load(fresh, password=reject_encrypted_key)
            for method, args in self._loaded:
                getattr(fresh, method)(*args)
        except (OSError, ValueError) as e:
            reason = str(e)
            if reason != self._failure:
                logger.error("TLS certificate reload failed, keeping the one in service: %s: %s", names, reason)
            self._failure = reason
            self._count("failure")
            return
        if self._alpn is not None:
            fresh.set_alpn_protocols(self._alpn)
        self._copy_settings(fresh)
        self._current, self._stamps, self._failure = fresh, stamps, None
        served = [args[0] for method, args in self._loaded if method == "load_cert_chain"]
        self._expiry.serve(self._cert_file, *served, fresh=True)
        self._expiry.trust(fresh.get_ca_certs(binary_form=True))
        logger.info("TLS certificate reloaded: %s", names)
        self._count("success")

    def _count(self, result: str) -> None:
        """Count one reload, when there is a counter."""
        if self._counts:
            self._counts[result].inc()
