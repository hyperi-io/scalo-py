# Project:   scalo
# File:      tests/integration/test_kafka_integration.py
# Purpose:   Integration tests for scalo.kafka with real Kafka broker
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Integration tests for scalo.kafka against the run's real broker.

The broker is the run's shared one (tests/TESTING.md). Each test makes its own
topics with ``kafka_topics`` and its own consumer groups, because the broker
refuses topic auto-create and other tests use it at the same time. The round
trip runs in core, and the rest run in full.
"""

import asyncio
import itertools
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from functools import partial

import pytest
from confluent_kafka import KafkaException, Producer
from faker import Faker

pytestmark = pytest.mark.integration


def _produce(kafka_config: dict, topic: str, events: list[dict]) -> None:
    from scalo.kafka import KafkaProducer

    with KafkaProducer(kafka_config) as producer:
        for event in events:
            producer.send(topic, value=event)
        assert producer.flush(timeout=10.0) == 0


def _recent_ms() -> int:
    """Return a record timestamp a minute old, well inside the broker's retention."""
    return int(time.time() * 1000) - 60_000


def _produce_at(kafka_config: dict, topic: str, records: list[tuple[int, int | None]]) -> None:
    """Produce one record per (partition, timestamp in ms), stamped now where the timestamp is None."""
    from confluent_kafka import Producer

    producer = Producer(dict(kafka_config))
    for n, (partition, timestamp) in enumerate(records):
        producer.produce(topic, value=str(n).encode(), partition=partition, timestamp=timestamp or 0)
    assert producer.flush(10) == 0


def _commit(kafka_config: dict, group: str, topic: str, offsets: dict[int, int]) -> None:
    from confluent_kafka import Consumer, TopicPartition

    consumer = Consumer({**kafka_config, "group.id": group})
    try:
        consumer.commit(offsets=[TopicPartition(topic, p, o) for p, o in offsets.items()], asynchronous=False)
    finally:
        consumer.close()


def _delete_before(kafka_config: dict, topic: str, partition: int, offset: int) -> None:
    """Move the partition's low watermark up to ``offset``."""
    from confluent_kafka import TopicPartition
    from confluent_kafka.admin import AdminClient

    # The client has to outlive its futures, or they never resolve.
    admin = AdminClient(dict(kafka_config))
    for future in admin.delete_records([TopicPartition(topic, partition, offset)]).values():
        future.result(timeout=30)


def _until(done: Callable[[], bool], seconds: float = 30.0) -> None:
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline, "the broker never got there"
        time.sleep(0.05)


def _next(consumer):
    """Poll until a message arrives."""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        message = consumer.poll(timeout=1.0)
        if message is not None:
            return message
    raise AssertionError("no message within 30s")


def _read(consumer, count: int) -> list:
    """Consume exactly ``count`` messages."""
    messages: list = []
    deadline = time.monotonic() + 30
    while len(messages) < count and time.monotonic() < deadline:
        messages += consumer.consume(num_messages=count - len(messages), timeout=1.0)
    assert len(messages) == count
    return messages


def _iterate(consumer, count: int) -> list:
    """Take ``count`` messages by iteration, which blocks for ever when none arrive."""
    pool = ThreadPoolExecutor(max_workers=1)
    taken = pool.submit(list, itertools.islice(consumer, count))
    pool.shutdown(wait=False)
    return taken.result(timeout=30)


_READERS = ["KafkaClient", "ReadOnlyKafkaClient"]


@pytest.mark.full
class TestKafkaClientIntegration:
    """The read calls of both admin clients against topics this test made and filled."""

    @pytest.mark.parametrize("client_class", _READERS)
    def test_reads_of_a_filled_topic(self, client_class, kafka_config, kafka_topics, kafka_group):
        import scalo.kafka

        topic = kafka_topics("client-reads", partitions=3)
        _produce_at(kafka_config, topic, [(0, None)] * 3 + [(1, None)] * 2 + [(2, None)])
        group = kafka_group("lag-part")
        _commit(kafka_config, group, topic, {0: 1, 1: 2})

        with getattr(scalo.kafka, client_class)(kafka_config) as client:
            assert client.get_consumer_lag(group, topic) == {0: 2, 1: 0, 2: 1}
            # A group that never committed lags by the whole partition.
            assert client.get_consumer_lag(kafka_group("lag-none"), topic) == {0: 3, 1: 2, 2: 1}

            listed = {t.name: t for t in client.list_topics()}
            assert listed[topic].partition_count == 3
            # Reading a group's offsets above made the broker create __consumer_offsets.
            assert "__consumer_offsets" not in listed
            assert not any(t.is_internal for t in listed.values())
            everything = {t.name: t.is_internal for t in client.list_topics(include_internal=True)}
            assert (everything[topic], everything["__consumer_offsets"]) == (False, True)

            assert client.get_watermark_offsets(topic) == {0: (0, 3), 1: (0, 2), 2: (0, 1)}
            _delete_before(kafka_config, topic, 0, 2)
            assert client.get_watermark_offsets(topic) == {0: (2, 3), 1: (0, 2), 2: (0, 1)}
            assert client.get_topic_message_count(topic) == 4

            async def read_async():
                async with scalo.kafka.AsyncKafkaClient(kafka_config) as same:
                    described = await same.describe_topic(topic)
                    marks = {p.partition: (p.low_watermark, p.high_watermark) for p in described.partitions}
                    return marks, await same.get_watermark_offsets(topic), await same.get_topic_message_count(topic)

            wanted = {0: (2, 3), 1: (0, 2), 2: (0, 1)}
            assert asyncio.run(read_async()) == (wanted, wanted, 4)

            metadata = client.describe_topic(topic)
            assert (metadata.name, metadata.partition_count, metadata.total_messages) == (topic, 3, 4)
            partitions = sorted(metadata.partitions, key=lambda p: p.partition)
            assert [(p.partition, p.low_watermark, p.high_watermark) for p in partitions] == [
                (0, 2, 3),
                (1, 0, 2),
                (2, 0, 1),
            ]
            assert all(p.leader in p.isrs and p.isrs == p.replicas for p in partitions)

    def test_offsets_for_times_by_partition(self, kafka_config, kafka_topics):
        from scalo.kafka import KafkaClient

        topic = kafka_topics("offsets-for-times", partitions=2)
        base = _recent_ms()
        _produce_at(kafka_config, topic, [(p, base + n * 1000) for p in (0, 1) for n in range(3 + p)])

        with KafkaClient(kafka_config) as client:
            assert client.get_offsets_for_times(topic, {0: base + 1000}) == {0: 1}
            assert client.get_offsets_for_times(topic, {0: base + 2000, 1: base + 3000}) == {0: 2, 1: 3}
            # No record that late.
            assert client.get_offsets_for_times(topic, {0: base + 3000}) == {0: -1}
            # Partition 2 doesn't exist, and its timestamp must not come back as an offset.
            with pytest.raises(KafkaException):
                client.get_offsets_for_times(topic, {0: base, 2: base})

    @pytest.mark.parametrize(
        ("isolation", "high"),
        [({}, 1), ({"isolation.level": "read_committed"}, 1), ({"isolation.level": "read_uncommitted"}, 2)],
        ids=["unset", "committed", "uncommitted"],
    )
    @pytest.mark.parametrize("client_class", _READERS)
    def test_an_open_transaction_counts_only_when_uncommitted_reads_are_on(
        self, client_class, isolation, high, kafka_config, kafka_topics, kafka_group
    ):
        import scalo.kafka

        topic = kafka_topics("open-transaction", partitions=1)
        _produce_at(kafka_config, topic, [(0, None)])
        producer = Producer({**kafka_config, "transactional.id": topic})
        producer.init_transactions(30)
        producer.begin_transaction()
        try:
            producer.produce(topic, b"uncommitted", partition=0)
            assert producer.flush(10) == 0
            # Committed by a consumer that reads inside the transaction.
            group = kafka_group("open-transaction")
            _commit(kafka_config, group, topic, {0: 2})
            with getattr(scalo.kafka, client_class)({**kafka_config, **isolation}) as client:
                assert client.get_watermark_offsets(topic) == {0: (0, high)}
                assert client.get_consumer_lag(group, topic) == {0: 0}
        finally:
            producer.abort_transaction(30)

    @pytest.mark.parametrize("client_class", _READERS)
    def test_a_missing_topic_is_named(self, client_class, kafka_config, shared_kafka, kafka_group):
        import scalo.kafka

        missing = shared_kafka.topic_name("absent")
        with getattr(scalo.kafka, client_class)(kafka_config) as client:
            reads = (
                client.describe_topic,
                client.get_watermark_offsets,
                client.get_topic_message_count,
                partial(client.get_consumer_lag, kafka_group("absent")),
            )
            for read in reads:
                with pytest.raises(scalo.kafka.TopicNotFoundError) as raised:
                    read(missing)
                assert raised.value.topic == missing


@pytest.mark.full
class TestReadOnlyMetricsIntegration:
    """Integration tests for read-only admin with Prometheus metrics collection."""

    def test_readonly_admin_stats_collection(self, kafka_config, kafka_topics, kafka_group):
        """
        Connect as admin in read-only mode, retrieve stats, expose to Prometheus.

        This test verifies:
        1. ReadOnlyKafkaClient connects without write access
        2. librdkafka stats callback collects real metrics
        3. Metrics are exposed in Prometheus-scrape format
        4. Key metrics have expected values from real broker
        """
        import time

        from confluent_kafka import Consumer

        from scalo.kafka.config import CONSUMER_DEFAULTS, merge_config
        from scalo.kafka.metrics import KafkaMetricsCollector, create_stats_callback
        from scalo.kafka.readonly import ReadOnlyKafkaClient

        # 1. Create metrics collector
        collector = KafkaMetricsCollector()
        callback = create_stats_callback(collector)

        # 2. Create consumer with stats callback enabled (for metrics)
        consumer_config = merge_config(
            kafka_config.copy(),
            CONSUMER_DEFAULTS,
        )
        consumer_config["group.id"] = kafka_group("metrics")
        topic = kafka_topics("metrics")
        consumer_config["statistics.interval.ms"] = 1000  # Collect every 1s
        consumer_config["stats_cb"] = callback

        consumer = Consumer(consumer_config)

        try:
            # Subscribe to any topic to trigger stats
            with ReadOnlyKafkaClient(kafka_config) as readonly_client:
                assert topic in {t.name for t in readonly_client.list_topics()}
            consumer.subscribe([topic])

            # 3. Poll to trigger stats callbacks
            for _ in range(5):
                consumer.poll(timeout=0.5)
                time.sleep(0.3)

            # 4. Verify we got metrics
            metrics = collector.get_metrics()

            # === PROMETHEUS SCRAPE VERIFICATION ===
            # Verify key metrics exist and have reasonable values
            assert "kafka_client_name" in metrics, "Missing kafka_client_name"
            assert "kafka_client_id" in metrics, "Missing kafka_client_id"
            assert "kafka_client_type" in metrics, "Missing kafka_client_type"
            assert "kafka_messages_queued" in metrics, "Missing kafka_messages_queued"
            assert "kafka_requests_total" in metrics, "Missing kafka_requests_total"
            assert "kafka_responses_total" in metrics, "Missing kafka_responses_total"

            # librdkafka names the handle "<client.id>#consumer-<n>".
            assert metrics["kafka_client_name"].startswith(f"{consumer_config['client.id']}#consumer-")

            # Client type should be consumer
            assert metrics["kafka_client_type"] == "consumer"

            # Should have made some requests
            assert metrics["kafka_requests_total"] >= 0

            print("\n=== PROMETHEUS METRICS ===")
            for key, value in sorted(metrics.items()):
                print(f"  {key}: {value}")

            # 5. Verify broker metrics exist
            broker_metrics = collector.get_broker_metrics()
            print(f"\n=== BROKER METRICS ({len(broker_metrics)} brokers) ===")

            # Should have at least one broker
            assert len(broker_metrics) >= 1, "Expected at least 1 broker"

            for broker_name, broker_stats in broker_metrics.items():
                print(f"\n  Broker: {broker_name}")
                # Verify key broker metrics
                assert "state" in broker_stats, f"Missing state for {broker_name}"
                assert "tx" in broker_stats, f"Missing tx for {broker_name}"
                assert "rx" in broker_stats, f"Missing rx for {broker_name}"

                for key, value in sorted(broker_stats.items()):
                    print(f"    {key}: {value}")

            # 6. Verify consumer group stats if available
            cgrp_metrics = collector.get_cgrp_metrics()
            if cgrp_metrics:
                print("\n=== CONSUMER GROUP METRICS ===")
                for key, value in sorted(cgrp_metrics.items()):
                    print(f"  {key}: {value}")

                # Verify expected cgrp metrics
                if "state" in cgrp_metrics:
                    assert cgrp_metrics["state"] in ["", "up", "joining", "syncing", "assigned"]

            # 7. Verify all_metrics structure (what Prometheus would scrape)
            all_metrics = collector.get_all_metrics()
            assert "client" in all_metrics
            assert "brokers" in all_metrics
            assert "topics" in all_metrics
            assert "consumer_lag" in all_metrics
            assert "cgrp" in all_metrics

            print("\n=== COMPLETE METRICS STRUCTURE ===")
            print(f"  client: {len(all_metrics['client'])} metrics")
            print(f"  brokers: {len(all_metrics['brokers'])} brokers")
            print(f"  topics: {len(all_metrics['topics'])} topics")
            print(f"  consumer_lag: {len(all_metrics['consumer_lag'])} topics")
            print(f"  cgrp: {len(all_metrics['cgrp'])} metrics")

        finally:
            consumer.close()

    def test_readonly_client_cannot_modify_data(self, kafka_config):
        """Verify ReadOnlyKafkaClient has no produce methods."""
        from scalo.kafka.readonly import ReadOnlyKafkaClient

        with ReadOnlyKafkaClient(kafka_config) as client:
            # Should NOT have these methods
            assert not hasattr(client, "send")
            assert not hasattr(client, "produce")
            assert not hasattr(client, "create_topic")
            assert not hasattr(client, "delete_topic")

            # Should have read-only methods
            assert hasattr(client, "list_topics")
            assert hasattr(client, "describe_topic")
            assert hasattr(client, "get_watermark_offsets")
            assert hasattr(client, "get_consumer_lag")
            assert hasattr(client, "get_topic_message_count")

            print("\n=== READ-ONLY CLIENT VERIFICATION ===")
            print("  ✓ No send() method")
            print("  ✓ No produce() method")
            print("  ✓ No create_topic() method")
            print("  ✓ No delete_topic() method")
            print("  ✓ Has list_topics()")
            print("  ✓ Has describe_topic()")
            print("  ✓ Has get_watermark_offsets()")
            print("  ✓ Has get_consumer_lag()")
            print("  ✓ Has get_topic_message_count()")

    def test_prometheus_format_output(self, kafka_config, kafka_topics, kafka_group):
        """
        Verify metrics can be formatted for Prometheus scraping.

        This simulates what a Prometheus exporter would do.
        """
        import time

        from confluent_kafka import Consumer

        from scalo.kafka.config import CONSUMER_DEFAULTS, merge_config
        from scalo.kafka.metrics import KafkaMetricsCollector, create_stats_callback
        from scalo.kafka.readonly import ReadOnlyKafkaClient

        collector = KafkaMetricsCollector()
        callback = create_stats_callback(collector)

        consumer_config = merge_config(
            kafka_config.copy(),
            CONSUMER_DEFAULTS,
        )
        consumer_config["group.id"] = kafka_group("prometheus")
        topic = kafka_topics("prometheus")
        consumer_config["statistics.interval.ms"] = 1000
        consumer_config["stats_cb"] = callback

        consumer = Consumer(consumer_config)

        try:
            # Subscribe and poll to get stats
            with ReadOnlyKafkaClient(kafka_config) as readonly_client:
                assert topic in {t.name for t in readonly_client.list_topics()}
            consumer.subscribe([topic])

            for _ in range(3):
                consumer.poll(timeout=0.5)
                time.sleep(0.3)

            # Format metrics in Prometheus exposition format
            def format_prometheus(collector: KafkaMetricsCollector) -> str:
                """Format metrics in Prometheus text exposition format."""
                lines = []

                # Client metrics
                metrics = collector.get_metrics()
                for key, value in metrics.items():
                    if isinstance(value, (int, float)):
                        lines.append(f"{key} {value}")

                # Broker metrics with labels
                for broker_name, broker_stats in collector.get_broker_metrics().items():
                    broker_label = f'broker="{broker_name}"'
                    for key, value in broker_stats.items():
                        if isinstance(value, (int, float)):
                            lines.append(f"kafka_broker_{key}{{{broker_label}}} {value}")

                # Consumer lag metrics with labels
                for topic, partitions in collector.get_consumer_lag().items():
                    for partition, lag in partitions.items():
                        labels = f'topic="{topic}",partition="{partition}"'
                        lines.append(f"kafka_consumer_lag{{{labels}}} {lag}")

                return "\n".join(lines)

            prometheus_output = format_prometheus(collector)

            print("\n=== PROMETHEUS EXPOSITION FORMAT ===")
            print(prometheus_output)

            # Verify format is correct
            assert "kafka_requests_total" in prometheus_output
            assert "kafka_responses_total" in prometheus_output

            # Verify broker metrics have labels
            if collector.get_broker_metrics():
                assert "kafka_broker_" in prometheus_output
                assert 'broker="' in prometheus_output

        finally:
            consumer.close()


# =============================================================================
# Test Data Generation and Topic Setup
# =============================================================================

fake = Faker()
Faker.seed(42)  # Reproducible test data


def generate_user_event() -> dict:
    """Generate a fake user event for testing."""
    return {
        "event_id": str(uuid.uuid4()),
        "event_type": fake.random_element(["login", "logout", "purchase", "view"]),
        "timestamp": datetime.now(UTC).isoformat(),
        "user": {
            "id": fake.uuid4(),
            "name": fake.name(),
            "email": fake.email(),
            "country": fake.country_code(),
        },
        "metadata": {
            "ip_address": fake.ipv4(),
            "user_agent": fake.user_agent(),
            "session_id": fake.uuid4(),
        },
    }


def generate_order_event() -> dict:
    """Generate a fake order event for testing."""
    return {
        "order_id": str(uuid.uuid4()),
        "customer_id": fake.uuid4(),
        "created_at": datetime.now(UTC).isoformat(),
        "status": fake.random_element(["pending", "confirmed", "shipped", "delivered"]),
        "items": [
            {
                "sku": fake.bothify("???-#####"),
                "name": fake.word(),
                "quantity": fake.random_int(1, 5),
                "price": float(fake.pydecimal(min_value=10, max_value=500, left_digits=3)),
            }
            for _ in range(fake.random_int(1, 3))
        ],
        "shipping": {
            "address": fake.address().replace("\n", ", "),
            "city": fake.city(),
            "country": fake.country(),
        },
        "total": float(fake.pydecimal(min_value=50, max_value=2000, left_digits=4)),
    }


class TestKafkaProducerConsumerIntegration:
    """Integration tests for producer and consumer with real test data."""

    @pytest.fixture
    def test_topic(self, kafka_topics):
        """A topic of this test's own."""
        return kafka_topics()

    def test_produce_and_consume_user_events(self, kafka_config, test_topic, kafka_group):
        """Should produce and consume user events with JSON payloads."""
        from scalo.kafka import KafkaConsumer, KafkaProducer

        num_messages = 10

        # 1. Produce test messages
        print(f"\n=== Producing {num_messages} user events to {test_topic} ===")
        produced_messages = []

        with KafkaProducer(kafka_config) as producer:
            for i in range(num_messages):
                event = generate_user_event()
                produced_messages.append(event)
                producer.send(
                    test_topic,
                    value=event,
                    key=event["user"]["id"],
                )
                print(f"  Produced: {event['event_type']} for {event['user']['name']}")

            # Ensure all messages are sent
            remaining = producer.flush(timeout=10.0)
            assert remaining == 0, f"Failed to flush {remaining} messages"

        print(f"  All {num_messages} messages produced")

        # 2. Consume and verify messages
        print(f"\n=== Consuming messages from {test_topic} ===")
        consumed_messages: list[dict] = []

        with KafkaConsumer(kafka_config, kafka_group("consume")) as consumer:
            consumer.subscribe([test_topic])

            # Poll for messages with timeout
            start_time = time.time()
            timeout = 30.0

            while len(consumed_messages) < num_messages and (time.time() - start_time) < timeout:
                msg = consumer.poll(timeout=1.0)
                if msg:
                    event = msg.value_as_json()
                    assert isinstance(event, dict), f"message is not a JSON object: {event!r}"
                    consumed_messages.append(event)
                    print(f"  Consumed: {event['event_type']} for {event['user']['name']}")
                    consumer.commit()

        print(f"  Consumed {len(consumed_messages)} messages")

        # 3. Verify
        assert len(consumed_messages) == num_messages
        event_ids = {e["event_id"] for e in consumed_messages}
        expected_ids = {e["event_id"] for e in produced_messages}
        assert event_ids == expected_ids, "Message content mismatch"

    @pytest.mark.full
    def test_an_error_in_a_batch_rewinds_so_no_message_is_skipped(self, kafka_config, kafka_topics, kafka_group):
        """Partition 0 holds 5 messages, partition 1 a committed offset past its end, which errors.

        One ``consume`` call returns both and raises. A commit then must cover only what earlier
        calls handed over, and the next read must return partition 0's messages again.
        """
        from confluent_kafka import Consumer, KafkaError, KafkaException, Producer, TopicPartition

        from scalo.kafka import KafkaConsumer, KafkaConsumerError

        topic = kafka_topics("batch-error", partitions=2)
        group = kafka_group("batch-error")
        producer = Producer(dict(kafka_config))
        for n in range(5):
            producer.produce(topic, value=str(n).encode(), partition=0)
        assert producer.flush(10) == 0
        seeder = Consumer({**kafka_config, "group.id": group})
        seeder.commit(offsets=[TopicPartition(topic, 0, 0), TopicPartition(topic, 1, 1000)], asynchronous=False)
        seeder.close()

        config = {**kafka_config, "auto.offset.reset": "error"}
        with KafkaConsumer(config, group) as consumer:
            consumer.assign(topic, [0, 1])
            delivered: list[int] = []
            with pytest.raises(KafkaConsumerError, match="Offset out of range"):
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    delivered += [m.offset for m in consumer.consume(num_messages=100, timeout=5.0)]
            # A commit straight after the error moves the group past what was handed over, and no further.
            try:
                consumer.commit()
            except KafkaException as exc:
                assert exc.args[0].code() == KafkaError._NO_OFFSET, "only 'nothing to commit' is expected"
            assert consumer.committed(topic, [0]) == {0: len(delivered)}

            # librdkafka reports partition 1's reset error once, then the same consumer reads on.
            for _ in range(10):
                delivered += [m.offset for m in consumer.consume(num_messages=100, timeout=1.0)]
                if len(delivered) >= 5:
                    break
            assert sorted(delivered) == [0, 1, 2, 3, 4]

    @pytest.mark.full
    def test_a_consumer_given_metrics_reports_its_groups_lag_and_rebalances(
        self, kafka_config, kafka_topics, kafka_group
    ):
        """Each partition holds 3 records and the group's committed offset is 0, so the lag is 3 each until a commit."""
        from confluent_kafka import Consumer, Producer, TopicPartition
        from prometheus_client.parser import text_string_to_metric_families

        from scalo.kafka import KafkaConsumer
        from scalo.metrics import create_metrics

        topic = kafka_topics("group-series", partitions=2)
        group = kafka_group("group-series")
        producer = Producer(dict(kafka_config))
        for partition in (0, 1):
            for n in range(3):
                producer.produce(topic, value=str(n).encode(), partition=partition)
        assert producer.flush(10) == 0
        seeder = Consumer({**kafka_config, "group.id": group})
        seeder.commit(offsets=[TopicPartition(topic, 0, 0), TopicPartition(topic, 1, 0)], asynchronous=False)
        seeder.close()

        metrics = create_metrics(f"group_series_{time.monotonic_ns()}", backend="prometheus", enable_auto_update=False)

        def written(family: str) -> dict[str, float]:
            """This group's samples of ``family``, keyed by partition where there is one."""
            families = {f.name: f for f in text_string_to_metric_families(metrics.metrics_text)}
            samples = families[family].samples if family in families else []
            return {
                s.labels.get("partition", ""): s.value
                for s in samples
                if s.labels.get("group_id") == group and not s.name.endswith("_created")
            }

        config = {**kafka_config, "statistics.interval.ms": 100}
        with KafkaConsumer(config, group, metrics=metrics) as consumer:
            consumer.subscribe(topic)
            read = 0
            deadline = time.monotonic() + 30
            while (read < 6 or written("consumer_lag") != {"0": 3.0, "1": 3.0}) and time.monotonic() < deadline:
                read += len(consumer.consume(num_messages=10, timeout=0.5))
            assert read == 6
            assert written("consumer_lag") == {"0": 3.0, "1": 3.0}
            assert written("consumer_partitions_assigned") == {"": 2.0}
            assert written("consumer_rebalance")[""] >= 1

            consumer.commit()
            deadline = time.monotonic() + 30
            while written("consumer_lag") != {"0": 0.0, "1": 0.0} and time.monotonic() < deadline:
                consumer.poll(timeout=0.2)
            assert written("consumer_lag") == {"0": 0.0, "1": 0.0}

    @pytest.mark.full
    def test_produce_order_events_with_headers(self, kafka_config, test_topic, kafka_group):
        """Should produce order events with custom headers."""
        from scalo.kafka import KafkaConsumer, KafkaProducer

        num_messages = 5

        # 1. Produce with headers
        print(f"\n=== Producing {num_messages} order events with headers ===")

        with KafkaProducer(kafka_config) as producer:
            for i in range(num_messages):
                order = generate_order_event()
                headers = {
                    "content-type": "application/json",
                    "x-order-id": order["order_id"],
                    "x-customer-id": order["customer_id"],
                }
                producer.send(
                    test_topic,
                    value=order,
                    key=order["order_id"],
                    headers=headers,
                )
                print(f"  Order {order['order_id'][:8]}... status={order['status']}")

            producer.flush(timeout=10.0)

        print("  All orders produced with headers")

        # 2. Consume and verify headers
        consumed = 0
        with KafkaConsumer(kafka_config, kafka_group("consume")) as consumer:
            consumer.subscribe([test_topic])

            start = time.time()
            while consumed < num_messages and (time.time() - start) < 30:
                msg = consumer.poll(timeout=1.0)
                if msg:
                    consumed += 1
                    # Verify headers exist
                    if msg.headers:
                        header_keys = [k for k, v in msg.headers]
                        assert "content-type" in header_keys
                    consumer.commit()

        assert consumed == num_messages


# value, key, headers, partition, then the value, key and headers the broker then holds.
_SENDS = [
    (
        "hello world",
        "my-key",
        {"trace-id": "abc123", "source": "test"},
        2,
        b"hello world",
        b"my-key",
        [("trace-id", b"abc123"), ("source", b"test")],
    ),
    (b"raw bytes", b"bytes-key", None, 1, b"raw bytes", b"bytes-key", None),
    ({"name": "test", "count": 42}, None, None, 0, b'{"name": "test", "count": 42}', None, None),
    ([1, 2], None, None, 1, b"[1, 2]", None, None),
]


@pytest.mark.full
class TestKafkaSendIntegration:
    """What the producers put on the broker, and when their callbacks and retries run."""

    @pytest.mark.parametrize("producer_class", ["KafkaProducer", "AsyncKafkaProducer"])
    async def test_what_was_sent_is_what_the_broker_holds(
        self, producer_class, kafka_config, kafka_topics, kafka_group
    ):
        from scalo.kafka import AsyncKafkaProducer, KafkaClient, KafkaConsumer, KafkaProducer

        topic = kafka_topics("sends", partitions=3)
        # Inside this linger nothing leaves before the flush on the way out of the block.
        config = {**kafka_config, "linger.ms": 60000}
        if producer_class == "KafkaProducer":
            with KafkaProducer(config) as producer:
                for value, key, headers, partition, *_ in _SENDS:
                    producer.send(topic, value, key=key, partition=partition, headers=headers)
        else:
            async with AsyncKafkaProducer(config) as producer:
                for value, key, headers, partition, *_ in _SENDS:
                    await producer.send(topic, value, key=key, partition=partition, headers=headers)

        with KafkaClient(kafka_config) as client:
            assert client.get_topic_message_count(topic) == len(_SENDS)
        with KafkaConsumer(kafka_config, kafka_group("sends")) as consumer:
            consumer.assign(topic, [0, 1, 2])
            read = _read(consumer, len(_SENDS))

        assert {m.value: (m.partition, m.key, m.headers) for m in read} == {
            value: (partition, key, headers) for _, _, _, partition, value, key, headers in _SENDS
        }
        assert sorted((m.partition, m.offset) for m in read) == [(0, 0), (1, 0), (1, 1), (2, 0)]
        assert all(m.topic == topic and m.timestamp > 0 for m in read)

    def test_send_and_poll_serve_delivery_reports(self, kafka_config, kafka_topics):
        from scalo.kafka import KafkaProducer

        topic = kafka_topics("callbacks", partitions=1)
        reports: list = []

        def report(err, msg) -> None:
            reports.append((err, msg.value()))

        # The linger holds a record back past the poll inside its own send().
        with KafkaProducer({**kafka_config, "linger.ms": 200}) as producer:
            producer.send(topic, "polled", on_delivery=report)
            assert reports == []
            served = 0
            deadline = time.monotonic() + 30
            while not reports and time.monotonic() < deadline:
                served += producer.poll(0.1)
            assert reports == [(None, b"polled")]
            assert served >= 1

            producer.send(topic, "sent", on_delivery=report)
            deadline = time.monotonic() + 30
            while len(reports) < 2 and time.monotonic() < deadline:
                time.sleep(0.05)
                producer.send(topic, "next")
            assert reports[1:] == [(None, b"sent")]

    async def test_send_and_wait_reports_where_the_record_landed(self, kafka_config, kafka_topics):
        from scalo.kafka.async_producer import AsyncKafkaProducer, DeliveryReport

        topic = kafka_topics("delivery", partitions=3)
        async with AsyncKafkaProducer(kafka_config) as producer:
            first = await producer.send_and_wait(topic, {"event": "hi"}, partition=2, timeout=30)
            second = await producer.send_and_wait(topic, "again", partition=2, timeout=30)

        assert first == DeliveryReport(topic=topic, partition=2, offset=0, error=None)
        assert second == DeliveryReport(topic=topic, partition=2, offset=1, error=None)

    async def test_send_and_wait_raises_what_the_broker_refused(self, kafka_config, shared_kafka):
        from scalo.kafka import AsyncKafkaProducer, KafkaAdmin

        topic = shared_kafka.topic_name("refused")
        with KafkaAdmin(kafka_config) as admin:
            admin.create_topic(topic, partitions=1, replication_factor=1, config={"max.message.bytes": "200"})
            try:
                _until(lambda: topic in admin.list_topic_names())
                async with AsyncKafkaProducer({**kafka_config, "compression.type": "none"}) as producer:
                    with pytest.raises(RuntimeError, match="Kafka delivery failed.*Message size too large"):
                        await producer.send_and_wait(topic, b"x" * 2000, timeout=30)
            finally:
                admin.delete_topic(topic)

    async def test_a_full_queue_is_drained_and_the_send_retried(self, kafka_config, kafka_topics, kafka_group):
        from scalo.kafka import AsyncKafkaProducer, KafkaClient, KafkaConsumer

        topic = kafka_topics("queue-full", partitions=1)
        # A queue of one, and a linger that holds the record past the poll inside its own send().
        config = {**kafka_config, "queue.buffering.max.messages": 1, "linger.ms": 100}
        async with AsyncKafkaProducer(config) as producer:
            with KafkaClient(kafka_config) as client:
                await producer.send(topic, "queued")
                # The broker holds it, and the queue counts it until a poll serves its delivery report.
                _until(lambda: client.get_topic_message_count(topic) == 1)
            # Not yet served, so the queue is still full. The length counts the record and its waiting report.
            assert len(producer._producer) > 0
            await producer.send(topic, "retried")

        with KafkaConsumer(kafka_config, kafka_group("queue-full")) as consumer:
            consumer.assign(topic, [0])
            assert [m.value for m in _read(consumer, 2)] == [b"queued", b"retried"]


@pytest.mark.full
class TestKafkaConsumerIntegration:
    """Each way the consumers read, move and commit, on records the broker holds."""

    def test_assign_position_and_seek(self, kafka_config, kafka_topics, kafka_group):
        from scalo.kafka import KafkaConsumer

        topic = kafka_topics("seek", partitions=2)
        _produce_at(kafka_config, topic, [(0, None)] * 6)

        with KafkaConsumer(kafka_config, kafka_group("seek")) as consumer:
            consumer.assign(topic, [0, 1])
            assert sorted(consumer.assignment()) == [(topic, 0), (topic, 1)]
            assert [m.offset for m in _iterate(consumer, 2)] == [0, 1]
            assert consumer.position(topic, 0) == 2

            consumer.seek(topic, 0, 4)
            assert _next(consumer).offset == 4

            _delete_before(kafka_config, topic, 0, 1)
            consumer.seek_to_beginning(topic, 0)
            assert _next(consumer).offset == 1

            consumer.seek_to_end(topic, 0)
            assert consumer.poll(timeout=1.0) is None
            _produce_at(kafka_config, topic, [(0, None)])
            assert _next(consumer).offset == 6

    def test_subscribe_to_one_topic_or_several_and_unsubscribe(self, kafka_config, kafka_topics, kafka_group):
        from scalo.kafka import KafkaConsumer

        topics = [kafka_topics(label, partitions=1) for label in ("sub-one", "sub-two", "sub-three")]
        for topic in topics:
            _produce(kafka_config, topic, [{"topic": topic}])

        with KafkaConsumer(kafka_config, kafka_group("sub-single")) as consumer:
            consumer.subscribe(topics[0])
            assert _next(consumer).topic == topics[0]
            assert consumer.assignment() == [(topics[0], 0)]
            consumer.unsubscribe()
            _until(lambda: consumer.poll(timeout=0.2) is None and consumer.assignment() == [])

        with KafkaConsumer(kafka_config, kafka_group("sub-list")) as consumer:
            consumer.subscribe(topics)
            assert sorted(m.topic for m in _read(consumer, 3)) == sorted(topics)

    def test_commit_now_or_in_the_background(self, kafka_config, kafka_topics, kafka_group):
        from confluent_kafka import KafkaError, KafkaException

        from scalo.kafka import KafkaConsumer

        topic = kafka_topics("commit", partitions=1)
        _produce_at(kafka_config, topic, [(0, None)] * 4)

        with KafkaConsumer(kafka_config, kafka_group("commit")) as consumer:
            consumer.assign(topic, [0])
            # A synchronous commit waits for the outcome, so it raises that there is nothing to commit.
            with pytest.raises(KafkaException) as raised:
                consumer.commit()
            assert raised.value.args[0].code() == KafkaError._NO_OFFSET

            _read(consumer, 2)
            consumer.commit()
            assert consumer.committed(topic, [0]) == {0: 2}

            _read(consumer, 2)
            consumer.commit(asynchronous=True)
            _until(lambda: consumer.committed(topic, [0]) == {0: 4})

    def test_a_timeout_and_the_end_of_a_partition_both_read_as_none(self, kafka_config, kafka_topics, kafka_group):
        from scalo.kafka import KafkaConsumer

        topic = kafka_topics("eof", partitions=1)
        _produce_at(kafka_config, topic, [(0, None)])

        with KafkaConsumer({**kafka_config, "enable.partition.eof": True}, kafka_group("eof")) as consumer:
            consumer.assign(topic, [0])
            assert _next(consumer).offset == 0
            started = time.monotonic()
            assert consumer.poll(timeout=20) is None
            # The end of the partition arrives as an event, long before the timeout.
            assert time.monotonic() - started < 10
            assert consumer.poll(timeout=0.5) is None

    @pytest.mark.parametrize("consumer_class", ["KafkaConsumer", "AsyncKafkaConsumer"])
    async def test_a_missing_topic_fails_the_poll(self, consumer_class, kafka_config, shared_kafka, kafka_group):
        from confluent_kafka import KafkaError

        import scalo.kafka

        consumer = getattr(scalo.kafka, consumer_class)(kafka_config, kafka_group("absent"))
        consumer.subscribe(shared_kafka.topic_name("never-made"))
        try:
            with pytest.raises(scalo.kafka.KafkaConsumerError, match="Unknown topic") as raised:
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    polled = consumer.poll(timeout=1.0)
                    if consumer_class == "AsyncKafkaConsumer":
                        await polled
            assert raised.value.error_code == KafkaError.UNKNOWN_TOPIC_OR_PART
        finally:
            closed = consumer.close()
            if consumer_class == "AsyncKafkaConsumer":
                await closed

    async def test_the_async_consumer_polls_iterates_and_commits(self, kafka_config, kafka_topics, kafka_group):
        from scalo.kafka import AsyncKafkaConsumer, KafkaAdmin

        topic = kafka_topics("async-consume", partitions=1)
        _produce_at(kafka_config, topic, [(0, None)] * 3)
        group = kafka_group("async-consume")

        values: list[bytes | None] = []
        async with AsyncKafkaConsumer(kafka_config, group) as consumer:
            consumer.subscribe(topic)
            async with asyncio.timeout(30):
                while not values:
                    message = await consumer.poll(timeout=1.0)
                    if message is not None:
                        values.append(message.value)
                async for message in consumer:
                    values.append(message.value)
                    if len(values) == 3:
                        break
            await consumer.commit()

        assert values == [b"0", b"1", b"2"]
        with KafkaAdmin(kafka_config) as admin:
            assert admin.group_offsets(group, topic, [0]) == {0: 3}

    def test_time_bounded_consume(self, kafka_config, kafka_topics, kafka_group):
        from scalo.kafka import KafkaConsumer, time_bounded_consume

        topic = kafka_topics("bounded", partitions=1)
        base = _recent_ms()
        _produce_at(kafka_config, topic, [(0, base + n * 1000) for n in range(5)])

        # start and end relative to the first record, limit, the offsets returned
        cases = [
            (0, 4000, 3, [0, 1, 2]),
            (0, 2500, None, [0, 1, 2]),
            (2000, 4000, None, [2, 3, 4]),
            (-5000, -1000, None, []),
            (5000, 9000, None, []),
        ]
        for start, end, limit, expected in cases:
            with KafkaConsumer(kafka_config, kafka_group("bounded")) as consumer:
                consumer.assign(topic, [0])
                found = time_bounded_consume(consumer, base + start, base + end, limit=limit, timeout=1.5)
            assert [m.offset for m in found] == expected, (start, end, limit)


@pytest.mark.full
class TestKafkaHealthIntegration:
    """KafkaConsumerHealth on the statistics librdkafka reports for a real group."""

    def test_the_issues_of_a_real_group(self, kafka_config, kafka_topics, kafka_group):
        from scalo.kafka import (
            HealthIssue,
            KafkaConsumer,
            KafkaConsumerHealth,
            KafkaMetricsCollector,
            create_stats_callback,
        )

        topic = kafka_topics("health", partitions=2)
        group = kafka_group("health")
        _produce_at(kafka_config, topic, [(0, None)] * 3 + [(1, None)] * 3)
        _commit(kafka_config, group, topic, {0: 0, 1: 3})

        consumers: list[KafkaConsumer] = []
        collectors: list[KafkaMetricsCollector] = []

        def join() -> None:
            collectors.append(KafkaMetricsCollector())
            stats = {"statistics.interval.ms": 100, "stats_cb": create_stats_callback(collectors[-1])}
            consumers.append(KafkaConsumer({**kafka_config, **stats}, group))
            consumers[-1].subscribe(topic)

        def held() -> list[int]:
            return sorted(c.get_cgrp_metrics().get("assignment_size", 0) for c in collectors)

        def poll_until(done: Callable[[], bool]) -> None:
            deadline = time.monotonic() + 60
            while not done():
                assert time.monotonic() < deadline, f"held {held()}"
                for consumer in consumers:
                    consumer.poll(timeout=0.1)

        try:
            join()
            first = collectors[0]
            poll_until(lambda: held() == [2] and first.get_consumer_lag().get(topic) == {0: 3, 1: 0})
            health = KafkaConsumerHealth(
                collector=first,
                consumer_count=5,
                warning_rate_limit_sec=3600,
                lag_threshold=2,
                rebalance_threshold=2,
            )

            found = {result.issue: result for result in health.check_health()}
            assert {HealthIssue.HIGH_LAG, HealthIssue.INSUFFICIENT_PARTITIONS} <= found.keys()
            assert not {HealthIssue.NO_PARTITIONS, HealthIssue.FREQUENT_REBALANCES} & found.keys()
            lagging = found[HealthIssue.HIGH_LAG].details
            assert (lagging["topic"], lagging["partition"], lagging["lag"]) == (topic, 0, 3)

            # The second pass finds the same issues, and the rate limit counts neither again.
            assert HealthIssue.HIGH_LAG in {result.issue for result in health.check_health()}
            reported = health.get_health_metrics()
            assert reported["kafka_consumer_issue_high_consumer_lag_total"] == 1
            assert reported["kafka_consumer_healthy"] == 0
            assert reported["kafka_consumer_partitions_assigned"] == 2
            assert reported["kafka_consumer_lag_total"] == 3
            assert reported["kafka_consumer_rebalance_total"] >= 1
            assert (reported["kafka_consumer_state"], reported["kafka_consumer_count_expected"]) == ("up", 5)

            # Three members on two partitions: one is left with none, and the first has rebalanced again.
            rebalances = first.get_cgrp_metrics()["rebalance_cnt"]
            join()
            join()
            poll_until(lambda: held() == [0, 1, 1] and first.get_cgrp_metrics()["rebalance_cnt"] > rebalances)
            assert HealthIssue.FREQUENT_REBALANCES in {result.issue for result in health.check_health()}

            # The statistics still hold the partition another member took.
            def desired(collector: KafkaMetricsCollector) -> int:
                return sum(1 for p in collector.get_partition_metrics().get(topic, {}).values() if p["desired"])

            poll_until(lambda: sorted(desired(c) for c in collectors) == [0, 1, 1])
            assert len(first.get_partition_metrics()[topic]) == 2
            held_now = health.get_health_metrics()["kafka_consumer_partitions_assigned"]
            assert held_now == first.get_cgrp_metrics()["assignment_size"] < 2

            idle = next(c for c in collectors if c.get_cgrp_metrics()["assignment_size"] == 0)
            starved = {r.issue: r.severity for r in KafkaConsumerHealth(collector=idle).check_health()}
            assert starved[HealthIssue.NO_PARTITIONS] == "critical"
        finally:
            for consumer in consumers:
                consumer.close()


@pytest.mark.full
class TestKafkaAdminIntegration:
    """Integration tests for KafkaAdmin operations."""

    def test_get_topic_config(self, kafka_config, kafka_topics):
        """Should retrieve topic configuration."""
        from scalo.kafka import KafkaAdmin

        topic_name = kafka_topics("config")

        with KafkaAdmin(kafka_config) as admin:
            config = admin.get_topic_config(topic_name)

            print(f"\n=== Topic Config for {topic_name} ===")
            # Show key configs
            key_configs = [
                "retention.ms",
                "cleanup.policy",
                "segment.bytes",
                "max.message.bytes",
                "min.insync.replicas",
            ]
            for key in key_configs:
                if key in config:
                    print(f"  {key}: {config[key]}")

            assert "retention.ms" in config
            assert "cleanup.policy" in config

    def test_partitions_grow_and_never_shrink(self, kafka_config, kafka_topics, shared_kafka):
        from scalo.kafka import KafkaAdmin, KafkaAdminError, KafkaClient

        topic = kafka_topics("admin-grow", partitions=3)
        with KafkaAdmin(kafka_config) as admin, KafkaClient(kafka_config) as client:
            admin.increase_partitions(topic, 6)
            # The listing reads metadata only, and a new partition may not have a leader to answer for its offsets yet.
            _until(lambda: {t.name: t.partition_count for t in client.list_topics()}[topic] == 6)

            for name, code in ((topic, "INVALID_PARTITIONS"), ("admin-absent", "UNKNOWN_TOPIC_OR_PART")):
                target = name if name == topic else shared_kafka.topic_name(name)
                with pytest.raises(KafkaAdminError) as raised:
                    admin.increase_partitions(target, 2)
                assert raised.value.code == code

    def test_config_changes_reach_the_topic(self, kafka_config, kafka_topics, shared_kafka):
        from scalo.kafka import KafkaAdmin, KafkaAdminError

        topic = kafka_topics("admin-alter", partitions=3)
        with KafkaAdmin(kafka_config) as admin:

            def now_holds(expected: dict[str, str]) -> None:
                _until(lambda: expected.items() <= admin.get_topic_config(topic).items())

            admin.set_retention(topic, hours=24)
            now_holds({"retention.ms": "86400000"})
            admin.set_retention(topic, ms=3_600_000)
            now_holds({"retention.ms": "3600000"})
            # Each change is incremental, so the ones before it stay.
            admin.set_cleanup_policy(topic, "compact")
            now_holds({"cleanup.policy": "compact", "retention.ms": "3600000"})
            admin.alter_config(topic, {"max.message.bytes": "1048576"})
            now_holds({"max.message.bytes": "1048576", "cleanup.policy": "compact", "retention.ms": "3600000"})

            with pytest.raises(KafkaAdminError) as raised:
                admin.alter_config(shared_kafka.topic_name("admin-absent"), {"retention.ms": "1000"})
            assert raised.value.code == "UNKNOWN_TOPIC_OR_PART"

    def test_create_describe_and_delete_a_topic(self, kafka_config, shared_kafka):
        from scalo.kafka import KafkaAdmin, KafkaAdminError

        topic = shared_kafka.topic_name("admin-crud")
        with KafkaAdmin(kafka_config) as admin:
            assert admin.broker_count() >= 1
            admin.create_topic(topic, partitions=2, replication_factor=1, config={"retention.ms": "60000"})
            try:
                # A broker answers create before its metadata lists the topic.
                deadline = time.monotonic() + 5
                while topic not in admin.list_topic_names() and time.monotonic() < deadline:
                    time.sleep(0.1)
                assert topic in admin.list_topic_names()
                assert admin.get_topic_config(topic)["retention.ms"] == "60000"
                with pytest.raises(KafkaAdminError) as raised:
                    admin.create_topic(topic, partitions=2, replication_factor=1)
                assert raised.value.code == "TOPIC_ALREADY_EXISTS"
            finally:
                admin.delete_topic(topic)
            with pytest.raises(KafkaAdminError) as raised:
                admin.delete_topic(shared_kafka.topic_name("admin-never"))
            assert raised.value.code == "UNKNOWN_TOPIC_OR_PART"

    def test_a_group_with_committed_offsets_is_reported(self, kafka_config, kafka_topics, shared_kafka):
        from confluent_kafka import Consumer, TopicPartition

        from scalo.kafka import KafkaAdmin

        topic = kafka_topics("admin-groups")
        group = shared_kafka.group_name("admin-groups")
        consumer = Consumer({**kafka_config, "group.id": group, "enable.auto.commit": False})
        try:
            consumer.commit(offsets=[TopicPartition(topic, 0, 0)], asynchronous=False)
        finally:
            consumer.close()
        with KafkaAdmin(kafka_config) as admin:
            assert admin.committed_offsets(topic).get(group) == {0: 0}
            assert admin.group_offsets(group, topic, [0]) == {0: 0}
            state, members = admin.describe_group(group)
            assert (state, members) == ("empty", 0)

    def test_admin_operations_context_manager(self, kafka_config):
        """Admin should work as context manager."""
        from scalo.kafka import KafkaAdmin

        with KafkaAdmin(kafka_config) as admin:
            assert admin is not None
            # Just verify we can connect
            print("\n=== KafkaAdmin Context Manager ===")
            print("  Connected successfully")


@pytest.mark.full
class TestKafkaConsumerOffsetReset:
    """Integration tests for consumer offset reset operations."""

    @pytest.fixture
    def populated_topic(self, kafka_config, kafka_topics):
        """A topic of three partitions, with 7 records each a second apart from ``base``."""
        topic = kafka_topics("offset")
        base = _recent_ms()
        _produce_at(kafka_config, topic, [(p, base + n * 1000) for n in range(7) for p in range(3)])
        return topic, base

    def test_reset_offsets_to_earliest(self, kafka_config, populated_topic, kafka_group):
        """Should reset a group that has read on back to the low watermarks."""
        from scalo.kafka import KafkaAdmin, KafkaConsumer

        topic, _ = populated_topic
        group_id = kafka_group("reset-earliest")
        with KafkaConsumer(kafka_config, group_id) as consumer:
            consumer.subscribe([topic])
            _read(consumer, 10)
            consumer.commit()
        _delete_before(kafka_config, topic, 0, 2)

        with KafkaAdmin(kafka_config) as admin:
            assert admin.reset_offsets_to_earliest(group_id, topic) == {0: 2, 1: 0, 2: 0}
            assert admin.group_offsets(group_id, topic, [0, 1, 2]) == {0: 2, 1: 0, 2: 0}

    def test_reset_offsets_to_latest(self, kafka_config, populated_topic, kafka_group):
        """Should reset consumer group offsets to the high watermarks."""
        from scalo.kafka import KafkaAdmin

        topic, _ = populated_topic
        group_id = kafka_group("reset-latest")

        with KafkaAdmin(kafka_config) as admin:
            assert admin.reset_offsets_to_latest(group_id, topic) == {0: 7, 1: 7, 2: 7}
            assert admin.group_offsets(group_id, topic, [0, 1, 2]) == {0: 7, 1: 7, 2: 7}

    def test_a_message_that_arrives_during_a_reset_to_a_time_is_not_skipped(
        self, kafka_config, populated_topic, kafka_group, monkeypatch
    ):
        from scalo.kafka import KafkaAdmin
        from scalo.kafka import admin as module

        topic, base = populated_topic
        _produce_at(kafka_config, topic, [(1, base + 30_000)])
        arrived = []

        def then_one_arrives(read):
            def reading(*args):
                found = read(*args)
                if not arrived:
                    arrived.append(True)
                    _produce_at(kafka_config, topic, [(0, base + 30_000)])
                return found

            return reading

        for name in ("watermarks", "offsets_for_times"):
            monkeypatch.setattr(module, name, then_one_arrives(getattr(module, name)))
        with KafkaAdmin(kafka_config) as admin:
            reset = admin.reset_offsets_to_timestamp(kafka_group("reset-race"), topic, base + 20_000)
        assert reset == {0: 7, 1: 7, 2: 7}

    def test_reset_offsets_to_a_time(self, kafka_config, populated_topic, kafka_group, shared_kafka):
        from scalo.kafka import KafkaAdmin, KafkaAdminError

        topic, base = populated_topic
        group_id = kafka_group("reset-time")

        with KafkaAdmin(kafka_config) as admin:
            assert admin.reset_offsets_to_timestamp(group_id, topic, base + 2000) == {0: 2, 1: 2, 2: 2}
            assert admin.group_offsets(group_id, topic, [0, 1, 2]) == {0: 2, 1: 2, 2: 2}
            when = datetime.fromtimestamp((base + 5000) / 1000, UTC)
            assert admin.reset_offsets_to_time(group_id, topic, when) == {0: 5, 1: 5, 2: 5}
            assert admin.group_offsets(group_id, topic, [0, 1, 2]) == {0: 5, 1: 5, 2: 5}

            # Only partition 1 has a message this late, so the others go to their end.
            _produce_at(kafka_config, topic, [(1, base + 30_000)])
            assert admin.reset_offsets_to_timestamp(group_id, topic, base + 20_000) == {0: 7, 1: 7, 2: 7}
            assert admin.group_offsets(group_id, topic, [0, 1, 2]) == {0: 7, 1: 7, 2: 7}

            with pytest.raises(KafkaAdminError, match=r"partitions \[99\]") as rejected:
                admin._reset_offsets(group_id, topic, 30, lambda _: {0: 7, 99: 0})
            assert rejected.value.code == "UNKNOWN_TOPIC_OR_PART"
            with pytest.raises(KafkaAdminError, match="No valid offsets"):
                admin.reset_offsets_to_timestamp(group_id, topic, base + 120_000)
            with pytest.raises(KafkaAdminError, match="not found"):
                admin.reset_offsets_to_earliest(group_id, shared_kafka.topic_name("reset-absent"))
            assert admin.group_offsets(group_id, topic, [0, 1, 2]) == {0: 7, 1: 7, 2: 7}


@pytest.mark.full
class TestSchemaAnalyserIntegration:
    """Integration tests for schema analysis with real Kafka data."""

    def test_analyse_topic_schema(self, kafka_config, kafka_topics, kafka_group):
        """Should analyse JSON schema from topic messages."""
        from scalo.kafka import KafkaConsumer, KafkaProducer, SchemaAnalyser

        topic = kafka_topics("schema")
        group_id = kafka_group("schema-analyser")

        # Produce mixed events
        with KafkaProducer(kafka_config) as producer:
            for _ in range(5):
                producer.send(topic, value=generate_user_event())
            for _ in range(5):
                producer.send(topic, value=generate_order_event())
            producer.flush(timeout=10.0)

        print(f"\n=== Schema Analysis for {topic} ===")

        # Consume and analyse
        analyser = SchemaAnalyser()

        with KafkaConsumer(kafka_config, group_id) as consumer:
            consumer.subscribe([topic])
            consumed = 0
            start = time.time()

            while consumed < 10 and (time.time() - start) < 30:
                msg = consumer.poll(timeout=1.0)
                if msg:
                    analyser.add_message(msg)
                    consumed += 1

        result = analyser.analyse()

        print(f"  Messages analysed: {result.total_messages}")
        print(f"  Fields discovered: {len(result.field_stats)}")

        # Should have found common fields
        assert result.total_messages == 10
        assert len(result.field_stats) > 0

        # Print discovered schema
        print("\n  Discovered fields:")
        for field_name, stats in list(result.field_stats.items())[:10]:
            print(f"    {field_name}: {stats['types']} (seen {stats['count']}x)")

        print("  Schema analysis complete")


@pytest.mark.full
class TestAsyncKafkaIntegration:
    """Integration tests for async Kafka clients."""

    @pytest.mark.asyncio
    async def test_async_client_list_topics(self, kafka_config, kafka_topics):
        """Async client should list a topic with its partitions, and no internal ones."""
        from scalo.kafka import AsyncKafkaClient

        topic = kafka_topics("async-list", partitions=3)
        async with AsyncKafkaClient(kafka_config) as client:
            listed = {t.name: t for t in await client.list_topics()}

        assert (listed[topic].partition_count, listed[topic].is_internal) == (3, False)
        assert not any(t.is_internal for t in listed.values())


@pytest.mark.full
class TestSamplingIntegration:
    """Integration tests for sampling utilities."""

    def test_reservoir_sample_from_topic(self, kafka_config, kafka_topics, kafka_group):
        """Should sample k of the messages a topic holds, by reservoir sampling."""
        from scalo.kafka import KafkaConsumer, reservoir_sample

        topic = kafka_topics("sampling")
        _produce(kafka_config, topic, [{"n": n} for n in range(20)])
        group_id = kafka_group("sampler")

        with KafkaConsumer(kafka_config, group_id) as consumer:
            consumer.subscribe([topic])

            def message_iterator():
                deadline = time.monotonic() + 30
                seen = 0
                while seen < 20 and time.monotonic() < deadline:
                    msg = consumer.poll(timeout=0.5)
                    if msg:
                        seen += 1
                        yield msg

            sample = reservoir_sample(message_iterator(), k=5, seed=42)

        assert len(sample) == 5
        assert len({(msg.partition, msg.offset) for msg in sample}) == 5


# =============================================================================
# TLS to a broker on a private CA
# =============================================================================

_TLS_SECRETS = "/etc/kafka/secrets"
_TLS_START_SCRIPT = "/opt/kafka/hyperi_start.sh"
_TLS_PASSWORD = b"scalo-test-keystore"


def _private_ca_and_keystore(host: str) -> tuple[bytes, bytes]:
    """Return a P-384 CA's PEM and a PKCS12 keystore for a broker certificate it signed for ``host``."""
    import datetime
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import NameOID

    now = datetime.datetime.now(datetime.UTC)
    ca_key = ec.generate_private_key(ec.SECP384R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "scalo test Kafka CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(ca_key, hashes.SHA384())
    )
    try:
        names: list[x509.GeneralName] = [x509.IPAddress(ipaddress.ip_address(host))]
    except ValueError:
        names = [x509.DNSName(host)]
    key = ec.generate_private_key(ec.SECP384R1())
    leaf = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([*names, x509.DNSName("localhost")]), critical=False)
        .sign(ca_key, hashes.SHA384())
    )
    encryption = serialization.BestAvailableEncryption(_TLS_PASSWORD)
    keystore = pkcs12.serialize_key_and_certificates(b"broker", key, leaf, [ca], encryption)
    return ca.public_bytes(serialization.Encoding.PEM), keystore


@pytest.fixture(scope="module")
def tls_broker(pytestconfig, tmp_path_factory):
    """Yield (bootstrap, CA file) of a broker this module holds alone, with an SSL listener on a private CA."""
    import dataclasses
    import shutil

    from scalo.deployment.test_support import services
    from scalo.deployment.test_support.pytest_plugin import suite_for, unavailable
    from scalo.deployment.test_support.shared_service import (
        SharedServiceError,
        container_name,
        docker,
        start_alone,
    )

    if shutil.which("docker") is None or docker("info", "--format", "{{.ServerVersion}}").returncode != 0:
        unavailable("no Docker daemon answers for the TLS Kafka broker")
    ca_file = tmp_path_factory.mktemp("kafka-tls") / "ca.pem"

    def files(host: str) -> list[tuple[str, bytes]]:
        ca_pem, keystore = _private_ca_and_keystore(host)
        ca_file.write_bytes(ca_pem)
        return [
            (f"{_TLS_SECRETS}/", b""),
            (f"{_TLS_SECRETS}/broker.p12", keystore),
            (f"{_TLS_SECRETS}/keystore_creds", _TLS_PASSWORD),
            (f"{_TLS_SECRETS}/key_creds", _TLS_PASSWORD),
        ]

    def advertise(container) -> None:
        advertised = f"SSL://{container.host}:{container.port(services.KAFKA_PORT)},BROKER://localhost:9093"
        script = f"#!/usr/bin/env bash\nexport KAFKA_ADVERTISED_LISTENERS={advertised}\nexec /etc/kafka/docker/run\n"
        container.exec("sh", "-c", f"printf '%s' '{script}' > {_TLS_START_SCRIPT}")

    base = services.kafka_spec()
    env = {
        **base.env,
        "KAFKA_LISTENERS": "SSL://0.0.0.0:9092,BROKER://0.0.0.0:9093,CONTROLLER://0.0.0.0:9094",
        "KAFKA_LISTENER_SECURITY_PROTOCOL_MAP": "BROKER:PLAINTEXT,SSL:SSL,CONTROLLER:PLAINTEXT",
        "KAFKA_SSL_KEYSTORE_FILENAME": "broker.p12",
        "KAFKA_SSL_KEYSTORE_TYPE": "PKCS12",
        "KAFKA_SSL_KEYSTORE_CREDENTIALS": "keystore_creds",
        "KAFKA_SSL_KEY_CREDENTIALS": "key_creds",
        "KAFKA_SSL_CLIENT_AUTH": "none",
        "KAFKA_AUTO_CREATE_TOPICS_ENABLE": "true",
    }
    spec = dataclasses.replace(base, service="kafka-tls", env=env, files=files, after_start=advertise)
    suite = suite_for(pytestconfig)
    try:
        held = start_alone(suite, spec, container_name(suite, None, "kafka-tls"))
    except SharedServiceError as exc:
        unavailable(f"the TLS Kafka broker did not start: {exc}")
        raise
    with held:
        yield held.container.addr(services.KAFKA_PORT), str(ca_file)


# Runs in a fresh interpreter, because librdkafka's OpenSSL takes the TLS floor of the process's first Kafka client.
_TLS_CLIENT = r"""
import json, sys, time, uuid

from confluent_kafka import KafkaException

from scalo.crypto import ProfileUnavailableError
from scalo.kafka import KafkaClient, KafkaConsumer, KafkaProducer
from scalo.kafka.config import KafkaTimeoutError

bootstrap, tls = sys.argv[1], json.loads(sys.argv[2])
config = {"bootstrap.servers": bootstrap, "security.protocol": "SSL", "socket.timeout.ms": 20000, "tls": tls}
topic = f"tls-{uuid.uuid4().hex[:8]}"
try:
    # A refused broker shows here, before a producer would wait out its delivery timeout.
    with KafkaClient(config) as client:
        client.list_topics()
    with KafkaProducer(config) as producer:
        producer.send(topic, value={"profile": tls.get("profile")})
        undelivered = producer.flush(timeout=30.0)
    with KafkaClient(config) as client:
        listed = topic in {t.name for t in client.list_topics()}
    message = None
    with KafkaConsumer(config, f"tls-{uuid.uuid4().hex[:8]}") as consumer:
        consumer.subscribe([topic])
        deadline = time.monotonic() + 60
        while message is None and time.monotonic() < deadline:
            message = consumer.poll(timeout=1.0)
    print(json.dumps({"undelivered": undelivered, "listed": listed, "value": message and message.value_as_json()}))
except (KafkaTimeoutError, KafkaException, ProfileUnavailableError) as e:
    print(json.dumps({"refused": type(e).__name__}))
"""


def _tls_client(bootstrap: str, tls: dict) -> dict:
    """Run :data:`_TLS_CLIENT` in a fresh interpreter, returning what it printed."""
    import json
    import os
    import subprocess
    import sys
    from pathlib import Path

    env = {key: value for key, value in os.environ.items() if key != "OPENSSL_CONF"}
    env["PYTHONPATH"] = str(Path(__file__).parents[2] / "src")
    env["APP_ENV"] = "test"
    result = subprocess.run(
        [sys.executable, "-c", _TLS_CLIENT, bootstrap, json.dumps(tls)],
        capture_output=True,
        check=False,
        encoding="utf-8",
        env=env,
        errors="replace",
        timeout=240,
    )
    assert result.returncode == 0, f"the TLS client failed:\n{result.stderr}"
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.full
class TestKafkaTls:
    """A client reaches a broker on a private CA through the tls section and its TLS floor, each in its own process."""

    @pytest.mark.parametrize(
        "exception",
        [None, {"name": "x25519", "reason": "an X25519 peer", "groups": "x25519", "signatures": "public_pki"}],
        ids=["cnsa2", "cnsa2-with-an-exception"],
    )
    def test_a_message_round_trips_over_tls(self, tls_broker, exception):
        bootstrap, ca_file = tls_broker
        tls = {"profile": "cnsa2", "trust": "bundle", "ca_paths": ca_file}
        seen = _tls_client(bootstrap, tls if exception is None else {**tls, "exception": exception})
        assert seen == {"undelivered": 0, "listed": True, "value": {"profile": "cnsa2"}}

    @pytest.mark.parametrize(
        "tls",
        [{"profile": "cnsa2"}, {"profile": "cnsa2-strict", "trust": "bundle", "ca_paths": "<ca>"}],
        ids=["no-private-ca", "cnsa2-strict-on-a-p384-broker"],
    )
    def test_a_broker_the_profile_cant_verify_or_agree_with_is_refused(self, tls_broker, tls):
        bootstrap, ca_file = tls_broker
        seen = _tls_client(bootstrap, {key: ca_file if value == "<ca>" else value for key, value in tls.items()})
        assert seen["refused"] in ("KafkaTimeoutError", "KafkaException")
