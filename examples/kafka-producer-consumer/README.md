# Kafka Producer/Consumer Example

`producer.py` sends JSON events with a delivery callback. `consumer.py` reads them back and commits each one.

## Quick Start

```bash
# Start Kafka
docker compose up -d

# Install dependencies
uv sync

# Run the producer
uv run python producer.py

# Run the consumer (in another terminal)
uv run python consumer.py

# Run tests
uv run pytest

# Clean up
docker compose down -v
```

## Components

### Producer (`producer.py`)

```python
from scalo.kafka import KafkaProducer

producer = KafkaProducer({"bootstrap.servers": "localhost:9092"})
producer.send("my-topic", {"event": "created"}, key="key1")
producer.flush()
```

### Consumer (`consumer.py`)

```python
from scalo.kafka import KafkaConsumer

consumer = KafkaConsumer({"bootstrap.servers": "localhost:9092"}, group_id="my-consumer-group")
consumer.subscribe(["my-topic"])

for message in consumer:
    print(f"Received: {message.value}")
    consumer.commit()
```

### Admin Client

```python
from scalo.kafka import KafkaClient

client = KafkaClient({"bootstrap.servers": "localhost:9092"})
topics = client.list_topics()
```

## Defaults

The producer waits for every in-sync replica (`acks=all`). The consumer starts at the earliest offset and commits only when you call `commit()`. The rest are in [config.py](../../src/scalo/kafka/config.py).

## Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `KAFKA_BOOTSTRAP_SERVERS` | Kafka broker addresses | localhost:9092 |

## Docker Compose

[docker-compose.yml](docker-compose.yml) starts Kafka in KRaft mode (no ZooKeeper) on `127.0.0.1:9092`.

## See Also

- [scalo Kafka Documentation](../../src/scalo/kafka/__init__.py)
- [Kafka Client Tests](../../tests/integration/test_kafka_integration.py)
