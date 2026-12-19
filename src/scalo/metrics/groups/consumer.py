#  Project:      scalo
#  File:         consumer.py
#  Purpose:      ConsumerMetrics group -- for Kafka consumer services
#  Language:     Python
#
#  License:      Apache-2.0
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""ConsumerMetrics -- composable metric group for Kafka consumer services.

Mirrors scalo-rs's groups::ConsumerMetrics. Tracks consumer lag,
partition assignment, rebalances, poll timing, and offset commits.

Lag, assigned partitions and rebalances carry ``group_id``, as scalo-rs
labels them. A setter called without one writes ``group_id=""``, which
Prometheus reads as no label, the series scalo-rs writes for a consumer it
does not own.
"""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..manager import MetricsManager

# Tuned defaults matching scalo-rs
DEFAULT_POLL_DURATION_BUCKETS = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 5.0)


class ConsumerMetrics:
    """Kafka consumer metrics for any service.

    Registers (``{p}`` = optional metric prefix, bare by default):
        {p}_consumer_lag gauge (labels: group_id, topic, partition)
        {p}_consumer_partitions_assigned gauge (labels: group_id)
        {p}_consumer_rebalance_total counter (labels: group_id)
        {p}_consumer_poll_duration_seconds histogram
        {p}_offsets_committed_total counter
    """

    def __init__(
        self,
        mgr: MetricsManager,
        poll_duration_buckets: tuple[float, ...] | None = None,
        *,
        prefix: str = "",
    ) -> None:
        """Register all consumer metrics.

        Args:
            mgr: MetricsManager instance
            poll_duration_buckets: Custom histogram buckets for poll duration
            prefix: Put after the manager's namespace on this group's names, so two groups share a manager.
        """
        mgr = mgr.scoped(prefix)
        buckets = poll_duration_buckets or DEFAULT_POLL_DURATION_BUCKETS

        self._consumer_lag: Any = mgr.gauge(
            "consumer_lag", "Kafka consumer lag per group/topic/partition", labels=["group_id", "topic", "partition"]
        )
        self._partitions_assigned: Any = mgr.gauge(
            "consumer_partitions_assigned", "Current assigned partition count per group", labels=["group_id"]
        )
        self._rebalance_total: Any = mgr.counter(
            "consumer_rebalance_total", "Consumer group rebalance events per group", labels=["group_id"]
        )
        self._poll_duration: Any = mgr.histogram(
            "consumer_poll_duration_seconds",
            "Time per poll/recv call",
            buckets=tuple(buckets),
        )
        self._offsets_committed: Any = mgr.counter("offsets_committed_total", "Kafka offsets committed")

    def set_lag(self, topic: str, partition: int, lag: int, group_id: str = "") -> None:
        """Set consumer lag for one topic-partition of the consumer group ``group_id``."""
        self._consumer_lag.labels(group_id=group_id, topic=topic, partition=str(partition)).set(lag)

    def set_partitions_assigned(self, count: int, group_id: str = "") -> None:
        """Set the number of partitions the consumer group ``group_id`` has assigned."""
        self._partitions_assigned.labels(group_id=group_id).set(count)

    def record_rebalance(self, group_id: str = "") -> None:
        """Increment the rebalance counter of the consumer group ``group_id``."""
        self._rebalance_total.labels(group_id=group_id).inc()

    def record_poll_duration(self, duration_seconds: float) -> None:
        """Record a poll/recv call duration."""
        self._poll_duration.observe(duration_seconds)

    def record_offsets_committed(self, count: int = 1) -> None:
        """Increment offsets committed counter."""
        self._offsets_committed.inc(count)
