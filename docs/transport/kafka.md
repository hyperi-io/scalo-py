# Kafka

`scalo.kafka` wraps the `confluent-kafka` Python client, which runs librdkafka, with corporate defaults, a simplified API, optional async wrappers, schema-sampling helpers, and a consumer-lag health probe that does not require JMX. Defaults are at-least-once (`acks=all`, `retries=5`, manual commit). librdkafka idempotence is **not** on by default, and the module adds no retry beyond librdkafka's `retries`.

What you get over raw librdkafka:

- Production defaults for durability, batching and manual commit
- One-arg construction from a bootstrap string, and `subscribe(str)` for a single topic (librdkafka needs a list)
- JSON / str / bytes serialisation in `producer.send()`
- A `Message` dataclass with `value_as_json()` / `value_as_str()` helpers
- `KafkaAdmin` for the ops admins do (partition resize, retention,
  cleanup policy, offset reset)
- `AsyncKafka*` wrappers for asyncio call sites
- `SchemaAnalyser` + sampling utilities for "what's in this topic?"
- `KafkaConsumerHealth` watching lag / rebalances / broker state via
  `stats_cb`

## Sync clients

### KafkaProducer

```python
from scalo.kafka import KafkaProducer

with KafkaProducer("localhost:9092") as producer:
    producer.send("events", value={"event": "user_created", "user_id": 123})
    producer.send("events", value="plain text", key="user-123")
    producer.send(
        "events",
        value=b"already-bytes",
        partition=2,
        headers={"trace-id": "abc-123"},
    )
# context-manager exit calls .flush() with no timeout (blocks until drained)
```

API surface (the whole thing):

- `send(topic, value, key=None, partition=None, headers=None, on_delivery=None)` -- single message. `value` is `str`/`bytes`/`dict`/`list`, and a dict or list goes through `json.dumps`. Calls `produce()` then `poll(0)` to drain callbacks.
- `flush(timeout=None)` -- block until the queue drains, and return the count of messages still queued.
- `poll(timeout=0)` -- trigger delivery callbacks.

No `send_batch()` -- librdkafka batches via `linger.ms` and
`batch.size`. Send many by calling `send()` in a loop then `flush()`
once at the end. `on_delivery=(err, msg)` callback fires from `poll()`
-- ignore for fire-and-forget, inspect `err` for at-least-once logic.

### KafkaConsumer

Two ways to drive it -- subscribe (consumer-group rebalance) or
assign (manual partitions). Auto-commit is **off**, you commit
explicitly.

```python
from scalo.kafka import KafkaConsumer

with KafkaConsumer("localhost:9092", group_id="my-service") as consumer:
    consumer.subscribe("events")           # or ["events", "audit"]
    for msg in consumer:                   # iterator calls .poll(1.0) forever
        process(msg.value_as_json())
        consumer.commit()                  # commits ALL current offsets
```

| Group | Methods |
|-------|---------|
| Polling | `poll(timeout=1.0) -> Message\|None` returns one message, or `None` on timeout or partition EOF, and raises `KafkaConsumerError` on any other error. `consume(num_messages=1, timeout=1.0) -> list[Message]` returns a batch and skips EOF silently. `__iter__` / `__next__` blocks indefinitely with 1s polls until `close()` or `break`. |
| Subscription | `subscribe(str\|list[str])`, `unsubscribe()`, `assign(topic, partitions)`, `assignment()`. |
| Offsets | `commit(asynchronous=False)` commits **all** current offsets -- no `commit_message(msg)`. `committed(topic, partitions)`, `seek(topic, partition, offset)`, `seek_to_beginning/end(topic, partition)`, `position(topic, partition)`. |

`commit()` covers the messages `poll` and `consume` have handed over and no others: the consumer sets `enable.auto.offset.store` false and stores each partition's next offset itself as it returns messages. A `consume` batch with an error raises `KafkaConsumerError` and returns none of its messages, and each partition it read is sought back to its first message in the batch, so the next read returns them again.

A seek that fails raises `KafkaConsumerError` saying the rewind failed, and the partitions it did not reach are left past the batch. Close that consumer and start another, which resumes from the committed offsets, before anything commits again. A config that sets `enable.auto.offset.store` keeps librdkafka's store, which stores every message librdkafka returns, and then a commit after a batch error skips that batch. `AsyncKafkaConsumer` behaves the same.

For seek-by-timestamp use `KafkaAdmin.reset_offsets_to_timestamp()` or `KafkaAdmin.reset_offsets_to_time()` -- there is no `seek_to_timestamp()` on the consumer. `KafkaConsumerError` has librdkafka's `.error_code`.

### KafkaClient and KafkaAdmin

Two admin classes with different scopes. `KafkaClient` reads: it lists and describes topics, and reads watermarks, consumer-group lag and offsets for times. `KafkaAdmin` changes things: it increases partitions, sets retention and cleanup policy, alters config, and resets consumer-group offsets to the earliest, the latest, a timestamp or a datetime.

```python
from scalo.kafka import KafkaAdmin
from datetime import datetime, timezone

admin = KafkaAdmin("localhost:9092")
admin.increase_partitions("events", new_total_count=12)
admin.set_retention("events", days=7)
admin.set_cleanup_policy("events", "compact,delete")

admin.reset_offsets_to_earliest("my-group", "events")
admin.reset_offsets_to_time(
    "my-group", "events",
    datetime(2026, 1, 1, tzinfo=timezone.utc),
)
```

`alter_config()` uses `incremental_alter_configs` so unspecified keys
keep their current values rather than reverting to broker defaults.
`KafkaAdminError` wraps the exception of a failed admin future.

## Async clients

`AsyncKafkaProducer`, `AsyncKafkaConsumer` and `AsyncKafkaClient` are thin wrappers that run each blocking librdkafka call in a worker thread through `scalo.concurrency.run_blocking` (see [../api/concurrency.md](../api/concurrency.md)). `__aexit__` flushes the producer and closes the consumer and the client. `AsyncKafkaProducer.send()` is fire-and-forget, and `send_and_wait()` returns a `DeliveryReport` once the broker acknowledges.

```python
from scalo.kafka import AsyncKafkaProducer, AsyncKafkaConsumer

async with AsyncKafkaProducer("localhost:9092") as producer:
    await producer.send("events", {"event": "x"})
    await producer.flush()

async with AsyncKafkaConsumer("localhost:9092", "my-group") as consumer:
    consumer.subscribe("events")           # subscribe stays sync (fast)
    async for msg in consumer:
        await handle(msg.value_as_json())
        await consumer.commit()
```

Which one to pick:

| Use sync when | Use async when |
|---------------|----------------|
| CLI, batch job, scheduled worker | FastAPI / Starlette handlers |
| Throughput-bound consumer loop | Event loop running |
| `confluent-kafka` is your one blocking call | Mixing with `httpx.AsyncClient`, asyncpg, etc. |
| You want one fewer thread | Per-request produce inside an async handler |

Async wrappers are *not* faster than sync -- they exist to let you
call Kafka from an event loop without blocking it. `AsyncKafkaClient`
covers `list_topics`, `describe_topic`, `get_watermark_offsets`,
`get_topic_message_count`. It does **not** expose `get_consumer_lag` or `get_offsets_for_times`. Use the sync `KafkaClient`, through `run_blocking`, for those.

## Configuration

Two layers stack: corporate defaults from `kafka.config`, then your user config (user wins). `merge_config(user, defaults)` does the overlay, and turns the config's `tls` section into librdkafka's `ssl.*` keys ([TLS](#tls)). Certificate verification is always on.

librdkafka accepts some settings under two names, and scalo-py knows the same ten pairs as scalo-rs: `bootstrap.servers`/`metadata.broker.list`, `max.in.flight`/`max.in.flight.requests.per.connection`, `sasl.mechanism`/`sasl.mechanisms`, the `sasl.oauthbearer.client.credentials.client.id` and `.client.secret` pairs with their short forms, `max.partition.fetch.bytes`/`fetch.message.max.bytes`, `linger.ms`/`queue.buffering.max.ms`, `retries`/`message.send.max.retries`, `compression.type`/`compression.codec` and `acks`/`request.required.acks`. A user setting under either name replaces the default under the other, so your value alone reaches librdkafka. The codec name is matched without regard to case.

### Producer defaults (`PRODUCER_DEFAULTS`)

| Key | Value | Why |
|-----|-------|-----|
| `acks` | `"all"` | Wait for all in-sync replicas -- durability. |
| `retries` | `5` | librdkafka retries transient errors. |
| `retry.backoff.ms` | `100` | Backoff between retries. |
| `delivery.timeout.ms` | `120000` | 2-minute upper bound on delivery. |
| `request.timeout.ms` | `30000` | Per-request timeout. |
| `linger.ms` | `5` | Small wait to batch. |
| `compression.type` | `"zstd"` | Corporate default codec. |
| `compression.level` | `3` | zstd tuning. `merge_config` drops it when you override the codec without setting a level. |
| `batch.size` | `16384` | 16 KiB batches. |

`enable.idempotence` is **not** set by the defaults. Opt in when a retried send must not write a duplicate:

```python
producer = KafkaProducer({
    "bootstrap.servers": "localhost:9092",
    "enable.idempotence": True,
})
```

A retry around a whole call is yours to add, for example with `stamina`, which the `resilience` extra installs.

### Consumer defaults (`CONSUMER_DEFAULTS`)

| Key | Value | Why |
|-----|-------|-----|
| `auto.offset.reset` | `"earliest"` | A group with no committed offset starts at the beginning. |
| `enable.auto.commit` | `False` | Manual commit -- at-least-once. |
| `session.timeout.ms` | `45000` | Tolerates 45s of pause before kicked out. |
| `heartbeat.interval.ms` | `3000` | Heartbeat every 3s, well inside the session timeout. |
| `max.poll.interval.ms` | `300000` | Up to 5 minutes between polls before the consumer leaves the group. |
| `fetch.min.bytes` | `1` | Return immediately with whatever arrives. |
| `fetch.wait.max.ms` | `500` | Cap on the wait. |

### Admin defaults (`ADMIN_DEFAULTS`)

`ADMIN_DEFAULTS` sets `request.timeout.ms: 30000`. Every blocking metadata, watermark, committed-offset and offsets-for-times call in `KafkaClient`, `AsyncKafkaClient`, `ReadOnlyKafkaClient` and `KafkaConsumer` waits at most the config's `socket.timeout.ms`, or 30 s where it is unset. `KafkaAdmin` bounds the same calls by each method's `timeout` argument. A call that gets no broker answer in time raises `KafkaTimeoutError`, a `TimeoutError` naming the call. A per-partition read makes one call per partition, so `describe_topic` on 12 partitions can wait up to 13 bounds. A `socket.timeout.ms` that is not a positive number fails the client's constructor with `ValueError`.

### Loading from elsewhere

| Helper | Source |
|--------|--------|
| `config_from_env(prefix="KAFKA_")` | `KAFKA_BOOTSTRAP_SERVERS`, `KAFKA_SASL_USERNAME`, etc. Maps to librdkafka keys. |
| `config_from_file(path)` | `.properties` / `.json` / `.yaml` / `.yml` / `.ini` (the `[kafka]` section). |
| `external_sasl_scram(brokers, user, pw)` | SASL_SSL + SCRAM-SHA-512 (production-facing brokers). |
| `internal_sasl_scram(brokers, user, pw)` | SASL_PLAINTEXT + SCRAM-SHA-512 (in-cluster, TLS-terminated upstream). |
| `get_default_config()` | `config_from_env()` + `ADMIN_DEFAULTS`. |

`scalo.kafka.providers.provider_config(provider, brokers, user, pw)` derives the protocol and mechanism from a provider key, so neither is hand-set:

| Provider | `security.protocol` | `sasl.mechanisms` |
|---|---|---|
| `strimzi`, `redpanda`, `msk`, `redpanda-cloud` | `SASL_SSL` | `SCRAM-SHA-512` |
| `strimzi-no-tls`, `redpanda-no-tls` | `SASL_PLAINTEXT` | `SCRAM-SHA-512` |
| `confluent-cloud` | `SASL_SSL` | `PLAIN` |
| `msk_iam` | `SASL_SSL` | `OAUTHBEARER` |
| `plaintext` | `PLAINTEXT` | none |

A `-no-tls` key names a self-hosted broker's TLS-off listener. SCRAM alone gets one, because its challenge-response never sends the password. `scalo.kafka.contract.DEFAULT_ALLOWED` leaves both out.

Headers hold whatever you pass to `producer.send(headers=...)`. The
kafka module does **not** inject W3C `traceparent` or any identity
headers automatically. For cross-service trace context,
populate `headers` from the active OTel span yourself.

## TLS

The `tls` section is scalo-rs's, with its keys and refusals. It sits under `tls` in the config a client takes, else under `kafka.tls` in the config cascade, so `<PREFIX>_KAFKA__TLS__PROFILE` sets it from the environment.

```python
producer = KafkaProducer({
    "bootstrap.servers": "kafka.internal:9093",
    "security.protocol": "SSL",
    "tls": {"profile": "cnsa2", "trust": "bundle", "ca_paths": ["/etc/tls/kafka-ca.pem"]},
})
```

| Key | librdkafka |
| --- | --- |
| `profile` | `cnsa2` (default) or `cnsa2-strict`. `public-web` raises `ValueError`, being for clients only. Over `ssl` or `sasl_ssl` it sets `ssl.cipher.suites`, `ssl.curves.list` and `ssl.sigalgs.list`. |
| `exception` | A TLS exception ([api/crypto.md](../api/crypto.md#exceptions)). It appends to `ssl.curves.list` and `ssl.sigalgs.list`, and its TLS 1.2 suites replace `ssl.cipher.suites`. |
| `trust` | `native` (default) trusts the OS store and `ca_paths`, `bundle` trusts `ca_paths` alone, and `platform` is Windows only. |
| `ca_paths` | One path or a list. One `bundle` file is `ssl.ca.location`, and any other set is one `ssl.ca.pem`. An unreadable file goes to `ssl.ca.location`, so librdkafka names it. |
| `client_cert_path`, `client_key_path` | `ssl.certificate.location` and `ssl.key.location`, both or neither. |

With TLS on and no CA named, `ssl.ca.location` is `SSL_CERT_FILE`, else `SSL_CERT_DIR`, else `probe`. Another raw `ssl.*` key wins over the section's. `pin_sha256`, `server_name`, a `classical` `key_share`, `bundle` with no CA file and half an identity raise `ValueError`, and so do the keys scalo-rs removed, naming their replacement.

The profile owns the three TLS lists, so a config or a client's defaults that set `ssl.cipher.suites`, `ssl.curves.list` or `ssl.sigalgs.list` raise `ValueError` naming the exception axis to use. An exception with a TLS 1.3 suite raises too, because librdkafka takes those only from the floor file, and so does `extends`, since every entry adds one: name the entry's TLS 1.2 suites, groups and signatures instead. A broker on a public CA chain, Amazon MSK among them, takes `public_pki`:

```python
"tls": {
    "exception": {"name": "msk-public-ca", "reason": "the brokers serve an Amazon RSA chain", "signatures": "public_pki"},
}
```

`librdkafka_tls_settings(profile, exception=None)` returns the three lists, scalo-rs's byte for byte, for an app that configures librdkafka itself.

## TLS floor

librdkafka has no setting for the version floor or the TLS 1.3 suites, so they reach its OpenSSL through a floor file, scalo-rs's text byte for byte. The confluent-kafka wheel bundles its own OpenSSL, which reads `OPENSSL_CONF` once, at the process's first librdkafka client. So before the first `ssl` or `sasl_ssl` client, scalo starts Python's OpenSSL, writes the file and points `OPENSSL_CONF` at it. Once librdkafka has read it, scalo unsets it, so Python's own TLS and child processes never see it. An `OPENSSL_CONF` already set is handled as in scalo-rs:

| `OPENSSL_CONF` | What scalo does |
| --- | --- |
| unset | writes a temporary file, unset and deleted again after the first client |
| names a missing file, or one starting with scalo's marker line | rewrites it for the first client's profile |
| names an operator's file, owned by this user or root and closed to others | leaves it alone, logs once that the floor is the operator's, probes it as below, and only warns a later client that needs more |
| names a file scalo can't read, can't write, or that another user owns or can write, or that sits in such a directory | raises `ProfileUnavailableError` for every Kafka TLS client, naming the path and why |

A probe then reads what librdkafka offers, once per process: one producer connects to a loopback listener, which reads its ClientHello and hangs up. No ClientHello inside 5 s, or a TLS 1.3 suite outside the profile, raises `ProfileUnavailableError` for every Kafka TLS client. TLS 1.2 on offer raises it for a client with no exception enabling TLS 1.2.

A floor file there when the process starts holds Python's own OpenSSL too, which reads `OPENSSL_CONF` at its first context. Its default contexts then take `cnsa2`'s lists and refuse an RSA server.

The file holds TLS 1.3, so a client whose exception enables TLS 1.2 loads only under an operator's file, which sets the TLS 1.3 suites for every Kafka client in the process:

| `OPENSSL_CONF` | A TLS 1.2 exception |
| --- | --- |
| unset | raises `ProfileUnavailableError`, naming the TLS 1.3 suites OpenSSL would add, `TLS_CHACHA20_POLY1305_SHA256` and `TLS_AES_128_GCM_SHA256` |
| names an operator's file | builds, logging an info line when librdkafka offers TLS 1.2 and a warning when it doesn't |
| names a file scalo writes | raises `ProfileUnavailableError`, naming an operator's file as the way through |

A TLS 1.2 broker needs `openssl_conf` in the deployment contract, or `extraEnv.OPENSSL_CONF`, pointed at an OpenSSL config of your own mounted into the pod. scalo-rs refuses a client with `OPENSSL_CONF` unset whatever its exception, where scalo-py writes a floor file of its own.

OpenSSL takes one floor per process. Where scalo holds it, a later client raises when its floor would change the TLS 1.3 `Ciphersuites`. Otherwise it keeps the first floor, with a warning when its own differs. Groups and signature algorithms don't count, because each client's `ssl.curves.list` and `ssl.sigalgs.list` override the file's, so a `cnsa2` client after a `cnsa2-strict` one still offers `cnsa2`'s groups. Any Kafka client built before the first TLS one, a plaintext one included, starts librdkafka's OpenSSL without the floor, so the TLS client then fails closed: build TLS clients first. A config from `merge_config` passed to confluent-kafka directly gets no floor.

## Internal consumer groups and broker ACLs

librdkafka will not build a consumer without a `group.id`, and a consumer asks the broker for its group's coordinator as soon as it connects, whether or not it ever subscribes. A broker that grants groups by prefix rejects that lookup for any group outside the prefix, and logs it as `GroupAuthorizationFailed`. So the consumer each read client builds for its offset queries takes a group id derived from the config you pass, never a fixed literal:

| Client | Methods that build the offset-query consumer | Group id | Joins or commits |
|---|---|---|---|
| `KafkaClient` | `describe_topic`, `get_watermark_offsets`, `get_topic_message_count`, `get_offsets_for_times` | `<group.id>-admin`, or `<client.id>-admin` when `group.id` is unset or empty | Never |
| `AsyncKafkaClient` | `describe_topic`, `get_watermark_offsets`, `get_topic_message_count` | as above | Never |
| `ReadOnlyKafkaClient` | `describe_topic`, `get_watermark_offsets`, `get_topic_message_count` | as above | Never |

A client given `group.id: orders-api` gets `orders-api-admin`, and one given `client.id: orders-api` alone gets the same, both inside an `orders-` grant. With neither set the anchor is `scalo`, and `scalo-admin` sits outside any app prefix, so set one of the two on a client that talks to a broker enforcing group ACLs. The anchor order and the `-admin` suffix match scalo-rs's `KafkaAdmin`.

The group you pass to `get_consumer_lag` or a `KafkaAdmin` offset reset is used as given, so the grant has to cover it as well. The lag read fetches that group's committed offsets, and the resets commit to it. librdkafka keeps retrying a refused coordinator lookup, so a group outside the grant ends a lag read in `KafkaTimeoutError`. A topic the credentials may not describe raises `KafkaException` carrying `TOPIC_AUTHORIZATION_FAILED`, never an empty answer.

## Schema sampling

For "what's in this topic?" discovery -- inferring a JSON schema and
field statistics from a sample of messages.

```python
from scalo.kafka import (
    KafkaConsumer, SchemaAnalyser,
    partition_sample, time_bounded_consume, reservoir_sample,
)

analyser = SchemaAnalyser()

with KafkaConsumer("localhost:9092", "schema-sample") as consumer:
    consumer.subscribe("events")
    for msg in consumer.consume(num_messages=1000, timeout=5.0):
        analyser.add_message(msg)

result = analyser.analyse()
print(result.schema)               # GenSON-merged JSON Schema
print(result.field_stats)          # per-field types, null_count, samples
print(result.total_messages, result.skipped_messages)
```

`SchemaAnalyser` uses GenSON to merge schemas across the sample and
tracks per-field stats (types seen, null count, up to 5 sample values,
occurrence count). Non-JSON messages count as `skipped`, not raised.
Nested objects recurse with dotted field names.

Sampling helpers:

| Function | Use case |
|----------|----------|
| `reservoir_sample(messages, k, seed=None)` | Uniform random `k` from a stream of unknown length (Vitter's Algorithm R). |
| `partition_sample(messages, n_per_partition, seed=None)` | Independent reservoir per partition -- representative across partitions. |
| `time_bounded_consume(consumer, start_time, end_time, limit=None, timeout=1.0)` | Poll until 3 consecutive empty polls, a message past `end_time`, or `limit` messages. Collects the messages with timestamps in `[start_time, end_time]` (both millis since epoch). Consumer must be subscribed or assigned first. |

`time_bounded_consume()` reads messages but does **not** seek -- pair
with `consumer.seek()` or `KafkaAdmin.reset_offsets_to_timestamp()`
first if you want the read to start at a specific point in time.

## Consumer-lag health

`KafkaConsumerHealth` watches librdkafka stats (via `stats_cb`) for
the issues that cause production pain: no partitions assigned,
insufficient partitions, frequent rebalances, lag growing, high lag,
partition imbalance, broker disconnects, fetch errors. Warnings are
rate-limited (default 60s) so a stuck consumer does not flood logs.

```python
from scalo.kafka import (
    KafkaConsumerHealth, KafkaMetricsCollector, create_stats_callback,
)
from scalo.health import HealthManager

collector = KafkaMetricsCollector()
kafka_health = KafkaConsumerHealth.from_config(collector, consumer_count=3)

consumer_config = {
    "bootstrap.servers": "localhost:9092",
    "group.id": "my-service",
    "statistics.interval.ms": 5000,
    "stats_cb": create_stats_callback(collector),
}

# Wire into the pillar HealthManager as a readiness check
health_manager = HealthManager()
async def kafka_ok() -> bool:
    issues = kafka_health.check_health()
    return not any(i.severity == "critical" for i in issues)

health_manager.register_ready_check("kafka", kafka_ok)
```

Thresholds come from the config cascade (`kafka.health.*` in
`settings.yaml`, or `KAFKA_HEALTH_*` env vars):

| Key | Default | Meaning |
|-----|---------|---------|
| `warning_rate_limit_sec` | 60 | Seconds between identical warnings. |
| `lag_threshold` | 10000 | Per-partition lag flagged as `HIGH_LAG`. |
| `lag_growth_threshold` | 1000 | Lag-delta per check flagged as `LAG_GROWING`. |
| `rebalance_threshold` | 3 | Rebalances in window before flagging `FREQUENT_REBALANCES`. |
| `rebalance_window_sec` | 300 | Window for the rebalance count. |
| `imbalance_ratio` | 3.0 | This consumer's largest per-topic partition count over its smallest, across two or more topics. Imbalance across consumers is not visible from one consumer. |

`get_health_metrics()` returns a dict keyed by Prometheus-style metric names
(`kafka_consumer_healthy`, `kafka_consumer_lag_total`,
`kafka_consumer_rebalance_total`, plus per-`HealthIssue` counters) --
feed into the metrics pillar via a custom collector for `/metrics`.

## Read-only client (for tools)

`ReadOnlyKafkaClient` reads topics, watermarks, message counts and consumer lag, and has no method that writes. Use it for a metrics scraper or monitoring tool that holds credentials with write access.

```python
from scalo.kafka import ReadOnlyKafkaClient, config_from_env

with ReadOnlyKafkaClient(config_from_env()) as client:
    for topic in client.list_topics():
        count = client.get_topic_message_count(topic.name)
        lag = client.get_consumer_lag("my-group", topic.name)
        print(topic.name, count, sum(lag.values()))
```

Methods available: `list_topics`, `describe_topic`,
`get_watermark_offsets`, `get_topic_message_count`,
`get_consumer_lag`. No `send`, no `alter_config`, no offset reset.
