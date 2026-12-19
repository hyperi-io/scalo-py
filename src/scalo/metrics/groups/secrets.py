#  Project:      scalo
#  File:         secrets.py
#  Purpose:      SecretsMetrics group -- secret reads served by the cache or a backend
#  Language:     Python
#
#  License:      Apache-2.0
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""SecretsMetrics -- the secrets cache and backend counters scalo-rs emits.

Same names and help text as scalo-rs's ``secrets`` catalogue entries, so one
dashboard reads both languages.
"""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..manager import MetricsManager


class SecretsMetrics:
    """Secrets cache and backend counters.

    Registers (``{p}`` = optional metric prefix, bare by default):
        {p}_secrets_cache_hits_total counter
        {p}_secrets_cache_misses_total counter
        {p}_secrets_fetch_total counter
    """

    def __init__(self, mgr: MetricsManager, *, prefix: str = "") -> None:
        """Register the secrets counters.

        Args:
            mgr: MetricsManager instance
            prefix: Put after the manager's namespace on this group's names, so two groups share a manager.
        """
        mgr = mgr.scoped(prefix)
        self._hits: Any = mgr.counter("secrets_cache_hits_total", "Secret reads served from the cache")
        self._misses: Any = mgr.counter("secrets_cache_misses_total", "Secret reads the cache could not serve")
        self._fetches: Any = mgr.counter("secrets_fetch_total", "Secrets fetched from a backend")

    def record_cache_hit(self) -> None:
        """Count a read the memory or disk cache served."""
        self._hits.inc()

    def record_cache_miss(self) -> None:
        """Count a read neither cache tier could serve."""
        self._misses.inc()

    def record_fetch(self) -> None:
        """Count a value fetched from a backend."""
        self._fetches.inc()
