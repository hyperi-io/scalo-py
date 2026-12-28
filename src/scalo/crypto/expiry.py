# Project:   scalo
# File:      src/scalo/crypto/expiry.py
# Purpose:   When a listener's certificates expire, as a gauge and a daily warning
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""When a listener's certificates expire, with scalo-rs's metric name, labels and warning times.

The gauge has one series for the chain served and one for the client CAs, each the earliest expiry
among them. A series for each certificate would outlive a renewal and report the old one as expired.
"""

import logging
import math
import os
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_DAY = 24 * 60 * 60
# scalo-rs's times: a warning a day, from 30 days before the expiry.
_WARN_FROM = 30 * _DAY


class Role(StrEnum):
    """What a certificate does for the listener, as the gauge's ``certificate`` label."""

    SERVER = "server"
    CLIENT_CA = "client_ca"


_IN_WORDS = {Role.SERVER: "certificate", Role.CLIENT_CA: "client CA"}


@dataclass(frozen=True, slots=True, order=True)
class _Expiry:
    """One certificate's expiry in Unix seconds, its subject and the start of its SHA-256."""

    at: float
    subject: str
    sha256: str


@dataclass(slots=True)
class _Held:
    """The certificates in one role, the first to expire first, and when a warning last named one."""

    expiries: list[_Expiry] = field(default_factory=list)
    warned: float | None = None

    def due(self, now: float) -> int:
        """Return how many to warn about: those near or past their expiry, or 0 inside a day of the last warning."""
        near = sum(expiry.at - now < _WARN_FROM for expiry in self.expiries)
        # A clock set back leaves the last warning in the future, which counts for nothing.
        if not near or (self.warned is not None and 0 <= now - self.warned < _DAY):
            return 0
        self.warned = now
        return near


def _expiry(cert: Any) -> _Expiry:
    """Return when ``cert``, a ``cryptography`` certificate, expires."""
    from cryptography.hazmat.primitives.hashes import SHA256

    return _Expiry(
        cert.not_valid_after_utc.timestamp(), cert.subject.rfc4514_string(), cert.fingerprint(SHA256()).hex()[:8]
    )


class ExpiryWatch:
    """The expiries of one listener's certificates. Its context calls each method under one lock."""

    def __init__(self, listener: str | None, metrics: Any = None) -> None:
        """Report on ``listener``, with a gauge on the ``MetricsManager`` ``metrics`` when there is one."""
        self._listener = listener or ""
        # One chain for each key type, because a context serves the last it loaded of each.
        self._chains: dict[str, list[_Expiry]] = {}
        self._held = {role: _Held() for role in Role}
        self._gauge: Any = None
        self._published: set[Role] = set()
        self._x509: Any = None
        try:
            from cryptography import x509
        except ImportError:
            logger.log(
                logging.INFO if metrics is None else logging.WARNING,
                "Can't report when the TLS certificates of listener `%s` expire without the `cryptography` package, "
                "which the scalo[metrics] extra installs",
                self._listener,
            )
            return
        self._x509 = x509
        if metrics is not None:
            self._gauge = metrics.gauge(
                "tls_certificate_expiry_timestamp_seconds",
                "Unix time the first of a listener's certificates expires, for the chain it serves (server) and its "
                "client CAs (client_ca)",
                labels=["listener", "certificate"],
            )

    def serve(self, *cert_files: str | os.PathLike[str], fresh: bool = False) -> None:
        """Hold the chains in these PEM files, beside the ones held or, with ``fresh``, in place of them."""
        if self._x509 is None:
            return
        chains: dict[str, list[_Expiry]] = {}
        for path in cert_files:
            try:
                chain = self._x509.load_pem_x509_certificates(Path(path).read_bytes())
                chains[chain[0].public_key_algorithm_oid.dotted_string] = [_expiry(cert) for cert in chain]
            except Exception as e:  # An unread date never stops a listener, whatever an older package raises.
                logger.warning("Can't read when the TLS certificate in %s expires: %s", path, e)
        self._chains = chains if fresh else self._chains | chains
        self._hold(Role.SERVER, [expiry for chain in self._chains.values() for expiry in chain])

    def trust(self, cas: Iterable[bytes]) -> None:
        """Hold these DER client CAs in place of the ones held."""
        if self._x509 is None:
            return
        expiries: list[_Expiry] = []
        for der in cas:
            try:
                expiries.append(_expiry(self._x509.load_der_x509_certificate(der)))
            except Exception as e:
                logger.warning("Can't read when a client CA of listener `%s` expires: %s", self._listener, e)
        self._hold(Role.CLIENT_CA, expiries)

    def _hold(self, role: Role, expiries: list[_Expiry]) -> None:
        """Swap in ``expiries``. The last warning still counts while the first to expire is the same."""
        held, expiries = self._held[role], sorted(expiries)
        if expiries[:1] != held.expiries[:1]:
            held.warned = None
        held.expiries = expiries

    def report(self, *, checks_clients: bool, now: float | None = None) -> None:
        """Set the gauge, and warn once a day about a certificate within 30 days of its expiry or past it.

        Args:
            checks_clients: Whether the listener asks for a client certificate. When it doesn't, its
                client CAs have no expiry to report.
            now: The time in Unix seconds, or the clock's when None.
        """
        now = time.time() if now is None else now
        for role, held in self._held.items():
            if not held.expiries or (role is Role.CLIENT_CA and not checks_clients):
                # A series can't be taken back, and the last date would go on alerting.
                if role in self._published:
                    self._publish(role, math.nan)
                continue
            first = held.expiries[0]
            self._publish(role, first.at)
            if near := held.due(now):
                self._warn(role, first, near, now)

    def _publish(self, role: Role, at: float) -> None:
        """Set the gauge's series for ``role``, when there is a gauge."""
        if self._gauge is not None:
            self._gauge.labels(listener=self._listener, certificate=role.value).set(at)
            self._published.add(role)

    def _warn(self, role: Role, first: _Expiry, near: int, now: float) -> None:
        """Log which certificate expires first, and how many are near or past their expiry."""
        days = math.floor((first.at - now) / _DAY)
        when = "has expired" if days < 0 else f"expires in {days} days"
        # Never as `certificate=...`, which the log scrubber masks.
        logger.warning(
            "TLS %s of listener `%s` %s: %s, SHA-256 %s (%d expired or within 30 days of it)",
            _IN_WORDS[role],
            self._listener,
            when,
            first.subject,
            first.sha256,
            near,
        )
