# Project:   scalo
# File:      src/scalo/kafka/offsets.py
# Purpose:   Read partition offsets through an admin client, with no consumer or group
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Partition offsets read through an ``AdminClient``.

A consumer asks for its group's coordinator as soon as it connects. Closing it before
that connection is up logs ``GroupCoordinator`` transport errors on a healthy broker,
and a broker that grants groups by prefix may refuse the group.
"""

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from confluent_kafka import IsolationLevel, TopicPartition
from confluent_kafka.admin import AdminClient, OffsetSpec

from scalo.kafka.config import broker_call


def _isolation(config: Mapping[str, Any]) -> IsolationLevel:
    """Return the config's ``isolation.level``, ``read_committed`` when unset as for a librdkafka consumer."""
    level = str(config.get("isolation.level", "read_committed")).lower()
    return IsolationLevel.READ_UNCOMMITTED if level == "read_uncommitted" else IsolationLevel.READ_COMMITTED


def _query(
    admin: AdminClient,
    config: Mapping[str, Any],
    topic: str,
    queries: Sequence[Mapping[int, OffsetSpec]],
    timeout: float,
) -> list[dict[int, int]]:
    """Send every query at once and return each one's partition -> offset."""
    isolation = _isolation(config)

    def list_offsets(timeout: float) -> list[dict[int, int]]:
        asked = [
            admin.list_offsets(
                {TopicPartition(topic, partition): spec for partition, spec in query.items()},
                isolation_level=isolation,
                request_timeout=timeout,
            )
            for query in queries
        ]
        return [{tp.partition: future.result().offset for tp, future in answer.items()} for answer in asked]

    return broker_call(timeout, list_offsets)


def watermarks(
    admin: AdminClient, config: Mapping[str, Any], topic: str, partitions: Iterable[int], timeout: float
) -> dict[int, tuple[int, int]]:
    """Return each partition's low and high watermark.

    Args:
        admin: The client to ask through.
        config: Its config, read for ``isolation.level``. Under ``read_committed`` the high
            watermark stops at the first open transaction.
        topic: Topic name.
        partitions: The partitions to read.
        timeout: Seconds to wait for the broker.

    Returns:
        Dict of partition -> (low watermark, high watermark).

    Raises:
        KafkaTimeoutError: No broker answered in time.
        KafkaException: The broker or librdkafka refused the query.
    """
    wanted = list(partitions)
    if not wanted:
        return {}
    ends = (OffsetSpec.earliest(), OffsetSpec.latest())
    low, high = _query(admin, config, topic, [dict.fromkeys(wanted, end) for end in ends], timeout)
    return {partition: (low[partition], high[partition]) for partition in wanted}


def lag_by_partition(marks: Mapping[int, tuple[int, int]], committed: Mapping[int, int]) -> dict[int, int]:
    """Return how far each partition's committed offset is behind its high watermark.

    A partition with no committed offset lags by the whole high watermark. A commit from inside
    an open transaction is past the watermark ``read_committed`` sees, and its lag is 0.
    """
    return {partition: max(high - max(committed.get(partition, -1), 0), 0) for partition, (_, high) in marks.items()}


def offsets_for_times(
    admin: AdminClient, config: Mapping[str, Any], topic: str, timestamps: Mapping[int, int], timeout: float
) -> dict[int, int]:
    """Return each partition's first offset at or after its timestamp.

    Args:
        admin: The client to ask through.
        config: Its config, read for ``isolation.level``.
        topic: Topic name.
        timestamps: Partition -> timestamp in milliseconds.
        timeout: Seconds to wait for the broker.

    Returns:
        Dict of partition -> offset, -1 where every message is older.

    Raises:
        KafkaTimeoutError: No broker answered in time.
        KafkaException: The broker or librdkafka refused the query, as for an unknown partition.
    """
    if not timestamps:
        # librdkafka never finishes an empty query, and the process then hangs at exit.
        return {}
    query = {partition: OffsetSpec.for_timestamp(timestamp) for partition, timestamp in timestamps.items()}
    return _query(admin, config, topic, [query], timeout)[0]
