# Project:   scalo
# File:      src/scalo/kafka/consumer.py
# Purpose:   Kafka consumer with corporate defaults
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Kafka consumer with corporate defaults.

Provides a high-level consumer that wraps confluent-kafka
with sensible defaults for enterprise use.
"""

import heapq
import json
import logging
import threading
import weakref
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any, Iterator

from confluent_kafka import Consumer, KafkaError, KafkaException, TopicPartition

from .config import CONSUMER_DEFAULTS, broker_call, call_timeout, merge_config
from .types import Message

if TYPE_CHECKING:
    from scalo.metrics.manager import MetricsManager

logger = logging.getLogger(__name__)

# Most partitions one consumer writes `consumer_lag` for, the lowest by topic then partition.
_MAX_LAG_SERIES = 256


def _held_partition_lag(partition: dict[str, Any], read_committed: bool) -> int | None:
    """Return a held partition's records left to read, from librdkafka's statistics for it.

    The count runs from the committed offset, which is librdkafka's own
    ``consumer_lag``. Without one it runs from the read position (the
    application's offset, else the committed one, else the fetch position) to
    the last stable offset under ``read_committed``, else the high watermark.

    Returns:
        The lag, or None while the statistics give no end or position.
    """
    lag = partition.get("consumer_lag", -1)
    if lag >= 0:
        return lag
    offsets = (partition.get("app_offset", -1), partition.get("committed_offset", -1), partition.get("next_offset", -1))
    position = next((offset for offset in offsets if offset >= 0), None)
    end = partition.get("ls_offset" if read_committed else "hi_offset", -1)
    if position is None or end < 0:
        return None
    return max(end - position, 0)


class _GroupAssignment:
    """The partitions the consumers of one group hold in this process, under one metrics manager.

    ``consumer_partitions_assigned`` carries only ``group_id``, so two consumers
    of a group sharing a manager write one series. It holds every partition
    either holds, written under this lock so a stale count never lands last.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._members: weakref.WeakKeyDictionary[_GroupSeries, frozenset[tuple[str, int]]] = weakref.WeakKeyDictionary()

    def hold(self, member: _GroupSeries, held: frozenset[tuple[str, int]]) -> None:
        """Record the partitions ``member`` holds now, and write the group's count."""
        with self._lock:
            self._members[member] = held
            member.write_assigned(len(frozenset().union(*self._members.values())))

    def leave(self, member: _GroupSeries) -> None:
        """Drop ``member``'s partitions from the group's count, and write it if ``member`` ever held any."""
        with self._lock:
            if self._members.pop(member, None) is not None:
                member.write_assigned(len(frozenset().union(*self._members.values())))


# Each manager's groups, dropped with the manager.
_ASSIGNMENTS: weakref.WeakKeyDictionary[Any, dict[str, _GroupAssignment]] = weakref.WeakKeyDictionary()
_ASSIGNMENTS_LOCK = threading.Lock()


def _group_assignment(metrics: MetricsManager, group_id: str) -> _GroupAssignment:
    """Return the assignment every consumer of ``group_id`` writing to ``metrics`` shares."""
    with _ASSIGNMENTS_LOCK:
        groups = _ASSIGNMENTS.setdefault(metrics, {})
        return groups.setdefault(group_id, _GroupAssignment())


class _GroupSeries:
    """Writes one consumer's ``consumer_lag``, ``consumer_partitions_assigned`` and ``consumer_rebalance_total``.

    Each series carries the consumer's ``group_id``. Rebalances give the
    assignment and the count, one for each assign and each revoke, and
    librdkafka's statistics give each held partition's lag. The assignment
    is the group's, every partition the group's consumers on the same manager
    hold. A consumer given partitions by ``assign()`` has no rebalances, so it
    writes none of them.

    The callbacks run inside a poll, so they never raise: a write that fails
    is logged once and the consumer carries on.
    """

    def __init__(self, metrics: MetricsManager, group_id: str, config: dict[str, Any]) -> None:
        from scalo.metrics.groups.consumer import ConsumerMetrics

        self._series = ConsumerMetrics(metrics)
        self._group = _group_assignment(metrics, group_id)
        self._group_id = group_id
        self._read_committed = str(config.get("isolation.level", "read_committed")).lower() != "read_uncommitted"
        self._lock = threading.Lock()
        self._held: set[tuple[str, int]] = set()
        self._rebalanced = False
        self._failure_logged = False

    @classmethod
    def attach(cls, metrics: MetricsManager | None, group_id: str, config: dict[str, Any]) -> _GroupSeries | None:
        """Return the series for a consumer built from ``config``, its statistics routed to them, or None without ``metrics``."""
        if metrics is None:
            return None
        series = cls(metrics, group_id, config)
        series.route_statistics(config)
        return series

    def route_statistics(self, config: dict[str, Any]) -> None:
        """Send librdkafka's statistics through this, every second unless ``config`` sets an interval.

        A ``stats_cb`` already in ``config`` still gets every report.
        """
        theirs: Callable[[str], Any] | None = config.get("stats_cb")

        def stats_cb(stats_json: str) -> None:
            self.on_statistics(stats_json)
            if theirs is not None:
                theirs(stats_json)

        config["stats_cb"] = stats_cb
        config.setdefault("statistics.interval.ms", 1000)

    def on_assign(self, _consumer: Any, partitions: list[TopicPartition]) -> None:
        """Add the partitions a rebalance gave this consumer, and count the rebalance."""
        with self._lock:
            self._rebalanced = True
            self._held.update((p.topic, p.partition) for p in partitions)
            held = frozenset(self._held)
        self._write_rebalance(held, ())

    def on_revoke(self, _consumer: Any, partitions: list[TopicPartition]) -> None:
        """Drop the partitions a rebalance took, set their lag to 0, and count the rebalance."""
        taken = [(p.topic, p.partition) for p in partitions]
        with self._lock:
            self._rebalanced = True
            self._held.difference_update(taken)
            held = frozenset(self._held)
        self._write_rebalance(held, taken)

    def close(self) -> None:
        """Take this consumer's partitions out of the group's count, and set their lag to 0."""
        with self._lock:
            held, self._held = self._held, set()
            self._rebalanced = False
        try:
            self._group.leave(self)
            for topic, partition in held:
                self._series.set_lag(topic, partition, 0, self._group_id)
        except Exception:
            self._log_failure()

    def write_assigned(self, count: int) -> None:
        """Write ``count`` as the group's ``consumer_partitions_assigned``."""
        self._series.set_partitions_assigned(count, self._group_id)

    def on_statistics(self, stats_json: str) -> None:
        """Set ``consumer_lag`` for each held partition the statistics give a lag for."""
        with self._lock:
            if not self._rebalanced:
                return
            held = set(self._held)
        try:
            lags = self._lags(json.loads(stats_json), held)
            for topic, partition in heapq.nsmallest(_MAX_LAG_SERIES, lags):
                self._series.set_lag(topic, partition, lags[(topic, partition)], self._group_id)
        except Exception:
            self._log_failure()

    def _write_rebalance(self, held: frozenset[tuple[str, int]], revoked: Iterable[tuple[str, int]]) -> None:
        try:
            self._series.record_rebalance(self._group_id)
            self._group.hold(self, held)
            # A lost partition must not keep reporting the lag it had here.
            for topic, partition in revoked:
                self._series.set_lag(topic, partition, 0, self._group_id)
        except Exception:
            self._log_failure()

    def _log_failure(self) -> None:
        if not self._failure_logged:
            self._failure_logged = True
            logger.warning("Kafka consumer group metrics not written for group %s", self._group_id, exc_info=True)

    def _lags(self, stats: dict[str, Any], held: set[tuple[str, int]]) -> dict[tuple[str, int], int]:
        lags: dict[tuple[str, int], int] = {}
        for topic, entry in (stats.get("topics") or {}).items():
            for partition_id, partition in (entry.get("partitions") or {}).items():
                key = (topic, int(partition_id))
                if key not in held:
                    continue
                lag = _held_partition_lag(partition, self._read_committed)
                if lag is not None:
                    lags[key] = lag
        return lags


def _subscribe(consumer: Consumer, topics: list[str], group_series: _GroupSeries | None) -> None:
    """Subscribe ``consumer`` to ``topics``, with ``group_series`` told of each rebalance when there is one.

    A partition lost without a revoke reaches ``on_revoke`` too, as confluent-kafka
    does when no ``on_lost`` is given.
    """
    if group_series is None:
        consumer.subscribe(topics)
    else:
        consumer.subscribe(topics, on_assign=group_series.on_assign, on_revoke=group_series.on_revoke)


class KafkaConsumerError(Exception):
    """Kafka consumer error."""

    def __init__(self, message: str, error_code: int | None = None):
        self.error_code = error_code
        super().__init__(message)


def _to_message(msg: Any) -> Message:
    """Convert a confluent-kafka message to a :class:`Message`."""
    _, timestamp = msg.timestamp()
    return Message(
        topic=msg.topic(),
        partition=msg.partition(),
        offset=msg.offset(),
        key=msg.key(),
        value=msg.value(),
        timestamp=timestamp,
        headers=msg.headers(),
    )


def _hand_over(consumer: Consumer, msgs: list[Any], stores_offsets: bool) -> list[Message]:
    """Return the messages a ``poll`` or ``consume`` read, skipping partition EOF.

    With ``stores_offsets`` the wrapper, not librdkafka, stores each partition's
    next offset, and only once its messages are handed over, so a ``commit`` never
    moves the group past a message the caller did not get. Any other error raises,
    and none of the batch's messages reach the caller. Each partition is then
    sought back to the first message of it the batch read, so the next read
    returns them again.

    Raises:
        KafkaConsumerError: A message carried an error other than partition EOF.
    """
    messages: list[Message] = []
    error = None
    for msg in msgs:
        fault = msg.error()
        if fault is None:
            messages.append(_to_message(msg))
        elif fault.code() != KafkaError._PARTITION_EOF and error is None:
            error = fault

    if error is None:
        if stores_offsets and messages:
            following: dict[tuple[str, int], int] = {}
            for message in messages:
                following[(message.topic, message.partition)] = message.offset + 1
            try:
                consumer.store_offsets(offsets=[TopicPartition(t, p, o) for (t, p), o in following.items()])
            except KafkaException:
                # Only a partition revoked since the read refuses its store, and its new owner reads it again.
                logger.debug("Kafka offset store refused for a revoked partition", exc_info=True)
        return messages

    first: dict[tuple[str, int], int] = {}
    for message in messages:
        first.setdefault((message.topic, message.partition), message.offset)
    try:
        for (topic, partition), offset in first.items():
            consumer.seek(TopicPartition(topic, partition, offset))
    except KafkaException as exc:
        raise KafkaConsumerError(
            f"Kafka error: {error.str()}, and rewinding past the batch failed: {exc}",
            error_code=error.code(),
        ) from exc
    raise KafkaConsumerError(f"Kafka error: {error.str()}", error_code=error.code())


class KafkaConsumer:
    """Kafka consumer with corporate defaults.

    Wraps confluent-kafka Consumer with sensible defaults
    and a simplified API.

    Args:
        config: Either bootstrap.servers string or full config dict
        group_id: Consumer group ID (required)
        verify_ssl: If False, disable SSL certificate verification
        metrics: A manager to write ``consumer_lag``,
            ``consumer_partitions_assigned`` and ``consumer_rebalance_total``
            to, labelled ``group_id``, once ``subscribe`` has given the
            consumer partitions. Lag comes from librdkafka's statistics, every
            second unless ``statistics.interval.ms`` says otherwise.

    Example:
        with KafkaConsumer("localhost:9092", "my-group") as consumer:
            consumer.subscribe("my-topic")
            for msg in consumer:
                print(msg.value_as_json())
                consumer.commit()
    """

    def __init__(
        self,
        config: str | dict[str, Any],
        group_id: str,
        verify_ssl: bool = True,
        metrics: MetricsManager | None = None,
    ):
        # Normalize config to dict
        if isinstance(config, str):
            config = {"bootstrap.servers": config}

        # Add group.id
        config = config.copy()
        config["group.id"] = group_id

        # Merge with defaults
        self._config = merge_config(config, CONSUMER_DEFAULTS, verify_ssl=verify_ssl)
        self._timeout = call_timeout(self._config)
        # Offsets are stored as messages are handed over (see _hand_over), unless the caller chose librdkafka's store.
        self._stores_offsets = "enable.auto.offset.store" not in config
        if self._stores_offsets:
            self._config["enable.auto.offset.store"] = False
        self._group_series = _GroupSeries.attach(metrics, group_id, self._config)

        self._consumer = Consumer(self._config)
        self._closed = False

    def __repr__(self) -> str:
        from .config import mask_credentials

        return f"KafkaConsumer(config={mask_credentials(self._config)!r})"

    def __enter__(self) -> KafkaConsumer:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def close(self) -> None:
        """Close the consumer."""
        if not self._closed:
            self._consumer.close()
            self._closed = True
            if self._group_series is not None:
                self._group_series.close()

    # =========================================================================
    # Subscription
    # =========================================================================

    def subscribe(self, topics: str | list[str]) -> None:
        """Subscribe to topics.

        Args:
            topics: Single topic name or list of topic names
        """
        if isinstance(topics, str):
            topics = [topics]
        _subscribe(self._consumer, topics, self._group_series)

    def unsubscribe(self) -> None:
        """Unsubscribe from all topics."""
        self._consumer.unsubscribe()

    # =========================================================================
    # Manual Assignment
    # =========================================================================

    def assign(self, topic: str, partitions: list[int]) -> None:
        """Manually assign partitions.

        Args:
            topic: Topic name
            partitions: List of partition numbers to assign
        """
        tps = [TopicPartition(topic, p) for p in partitions]
        self._consumer.assign(tps)

    def assignment(self) -> list[tuple[str, int]]:
        """Get current partition assignment.

        Returns:
            List of (topic, partition) tuples
        """
        tps = self._consumer.assignment()
        return [(tp.topic, tp.partition) for tp in tps]

    # =========================================================================
    # Polling
    # =========================================================================

    def poll(self, timeout: float = 1.0) -> Message | None:
        """Poll for a single message.

        Args:
            timeout: Maximum time to wait in seconds

        Returns:
            Message object, or None if timeout/partition EOF

        Raises:
            KafkaConsumerError: On fatal Kafka error
        """
        msg = self._consumer.poll(timeout)
        handed = _hand_over(self._consumer, [] if msg is None else [msg], self._stores_offsets)
        return handed[0] if handed else None

    def consume(
        self,
        num_messages: int = 1,
        timeout: float = 1.0,
    ) -> list[Message]:
        """Consume a batch of messages.

        Args:
            num_messages: Maximum number of messages to return
            timeout: Maximum time to wait in seconds

        Returns:
            List of Message objects (may be empty)

        Raises:
            KafkaConsumerError: The batch carried a Kafka error. Every partition it
                read from is sought back first, so the next read returns its
                messages again.
        """
        return _hand_over(self._consumer, self._consumer.consume(num_messages, timeout), self._stores_offsets)

    # =========================================================================
    # Seek Operations
    # =========================================================================

    def seek(self, topic: str, partition: int, offset: int) -> None:
        """Seek to specific offset.

        Args:
            topic: Topic name
            partition: Partition number
            offset: Offset to seek to
        """
        tp = TopicPartition(topic, partition, offset)
        self._consumer.seek(tp)

    def seek_to_beginning(self, topic: str, partition: int) -> None:
        """Seek to beginning of partition.

        Args:
            topic: Topic name
            partition: Partition number
        """
        tp = TopicPartition(topic, partition)
        low, _ = broker_call(self._timeout, self._consumer.get_watermark_offsets, tp)
        self.seek(topic, partition, low)

    def seek_to_end(self, topic: str, partition: int) -> None:
        """Seek to end of partition.

        Args:
            topic: Topic name
            partition: Partition number
        """
        tp = TopicPartition(topic, partition)
        _, high = broker_call(self._timeout, self._consumer.get_watermark_offsets, tp)
        self.seek(topic, partition, high)

    def position(self, topic: str, partition: int) -> int:
        """Get current position (next offset to read).

        Args:
            topic: Topic name
            partition: Partition number

        Returns:
            Current offset position
        """
        tp = TopicPartition(topic, partition)
        result = self._consumer.position([tp])
        return result[0].offset

    # =========================================================================
    # Commit Operations
    # =========================================================================

    def commit(self, asynchronous: bool = False) -> None:
        """Commit current offsets.

        Args:
            asynchronous: If True, commit asynchronously
        """
        self._consumer.commit(asynchronous=asynchronous)

    def committed(self, topic: str, partitions: list[int]) -> dict[int, int]:
        """Get committed offsets.

        Args:
            topic: Topic name
            partitions: List of partition numbers

        Returns:
            Dict of partition -> committed offset
        """
        tps = [TopicPartition(topic, p) for p in partitions]
        result = broker_call(self._timeout, self._consumer.committed, tps)
        return {tp.partition: tp.offset for tp in result}

    # =========================================================================
    # Iterator Interface
    # =========================================================================

    def __iter__(self) -> Iterator[Message]:
        return self

    def __next__(self) -> Message:
        """Get next message from consumer."""
        while not self._closed:
            msg = self.poll(timeout=1.0)
            if msg is not None:
                return msg
        raise StopIteration
