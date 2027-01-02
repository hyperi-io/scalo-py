# Metrics

One metric API that feeds both Prometheus and OpenTelemetry by default. Call `create_metrics(app_name)`, register counters, gauges and histograms, and the manager runs both exporters: a Prometheus scrape body and OTLP push. The standard metric groups (`scalo.metrics.groups`) and the cardinality tracker are there to wire in yourself.

```python
from scalo.metrics import create_metrics

m = create_metrics("my_service")
requests = m.counter("requests_total", "Total requests", ["method", "status"])
requests.labels(method="POST", status="200").inc()
```

In a `ServiceApp`, `run` makes the manager. Call `self.metrics()` in `run_service` rather than `create_metrics()`. If metrics could not start, the service still runs, what you count goes nowhere and `/metrics` answers 404.

Counters, gauges and histograms:

```python
# Counter -- monotonically increasing.
errors = m.counter("errors_total", "Total errors", ["component"])
errors.labels(component="parser").inc()
errors.labels(component="sink").inc(5)

# Gauge -- up and down.
queue = m.gauge("queue_size", "Items in queue")
queue.set(42); queue.inc(); queue.dec(5)

# Histogram -- distribution; bucket boundaries optional.
latency = m.histogram(
    "request_duration_seconds",
    "HTTP request latency",
    ["method"],
    buckets=(0.01, 0.05, 0.1, 0.5, 1.0, 5.0),
)
latency.labels(method="GET").observe(0.123)
```

Stick to Prometheus conventions. The OTel backend renames metrics in its `PROMETHEUS_TO_OTEL` table (such as `http_requests_total` to `http.server.request.count`), converts any label in `LABEL_MAP` to OTel semantic conventions, and leaves other names as written. `auto_convert_names: false` turns that off. `/metrics` serves the renamed series in Prometheus spelling, so `http_requests_total` scrapes as `http_server_request_count_total` and its `method` label as `http_method`.

The metric objects take prometheus_client's calls on both backends: positional `labels()`, `time()`, `count_exceptions()`, `track_inprogress()`, `set_to_current_time()`, `set_function()`, `remove()`, `remove_by_labels()` and `clear()`. OpenTelemetry can't drop a counter or histogram series, so the last three log one warning on those and the series stays. On a gauge they work, and a label set you stop setting is reported until you remove it.

| Type | Convention |
| --- | --- |
| Counter | `..._total` suffix |
| Duration | `..._seconds` suffix |
| Size | `..._bytes` suffix |
| Style | `snake_case`, lowercase |

## Backend selection

Backend resolves in this priority: explicit `backend=` arg, then the
`METRICS_BACKEND` env var, then `backend` in `backend_config`, then
`settings.metrics.backend`, then `"opentelemetry"`. Without the OTel SDK the manager uses the Prometheus backend, and logs an error only where you chose `opentelemetry`. With no `metrics` extra at all, metrics are off and one warning says so.

The env var is subject to the env prefix like every other control var:
bare `METRICS_BACKEND` by default, or `<PREFIX>_METRICS_BACKEND` when
the app sets one. There is no `HYPERI_`-prefixed form -- scalo
hard-codes no brand.

`ServiceApp` honours the same cascade and the same default.

| Backend | When chosen | What it does |
| --- | --- | --- |
| `opentelemetry` | Default, on the `[metrics]` extra | Prometheus scrape AND OTLP push |
| `prometheus` | Explicit, or OTel SDK missing | Prometheus scrape, no OTLP push |
| A name of your own | Explicit, once registered | Whatever your [plug-in](../api/plugins.md) does |

The OTel backend pushes over OTLP to a local collector by default and keeps serving `/metrics`, so a Prometheus-only estate loses nothing, and scalo-rs does the same. Span export is wired separately, by `logger.setup()` (see [tracing.md](tracing.md)).

The backend reads its settings from the `backend_config` it is given. `ServiceApp` passes the cascade's `metrics` section, so the keys below work there. A bare `create_metrics()` gets none of them and reads the OTel env vars alone, so pass `backend_config=settings.get("metrics", {})` yourself outside `ServiceApp`.

Two ways off, and neither costs the scrape endpoint:

```yaml
metrics:
  otel:
    enabled: false          # master switch
    endpoint: ""            # or blank the endpoint
```

A blank `OTEL_EXPORTER_OTLP_ENDPOINT` does the same thing, for an
operator who cannot reach the config file. The env var outranks config,
per the OTel spec.

Disable the scrape endpoint separately with `prometheus_scrape: false`.

An `https://` endpoint on `protocol: http` runs on scalo's TLS profiles, from `metrics.otel.tls`. Over gRPC, the default protocol, it runs on grpcio's TLS. The keys and the OTel certificate variables are in [tracing.md](tracing.md#over-tls).

Laptops and CI runners have no collector, and neither does a service during a collector outage. `scalo.otel_backoff` wraps both exporters in a backoff gate. The first failure logs one warning and starts a wait that doubles up to 15 minutes. A 20% jitter spreads retries, so a fleet that lost its collector together does not come back in lockstep. One success resets it and logs what the outage cost. Suppressed exports report success to the SDK -- OTLP metrics are cumulative, so the next export that lands has the full value.

The exit flush caps at 2 seconds for the meter provider and 2 seconds for spans. That stays inside a Kubernetes termination grace period, so an unreachable collector cannot hold a pod open until SIGKILL.

## Built-in metric groups

Composable metric structs that mirror scalo-rs's `groups`. Wire the groups your app needs. Each registers a fixed set of metrics with standard names and labels, the same in both languages.

| Group | For |
| --- | --- |
| `AppMetrics` | Every app |
| `ConsumerMetrics` | Kafka consumer apps |
| `BufferMetrics` | Apps that batch before a sink |
| `SinkMetrics` | Apps writing to downstream |
| `BackpressureMetrics` | Pipelines that pause |
| `CircuitBreakerMetrics` | Apps with circuit-protected downstreams |
| `SecretsMetrics` | Apps reading secrets |

What each group registers:

- `AppMetrics` registers `info`, `start_time_seconds`, `records_{received,processed,error}_total`, `bytes_{received,written}_total`, `memory_{used,limit}_bytes`, `config_reloads_total`
- `ConsumerMetrics` registers `consumer_lag`, `consumer_partitions_assigned`, `consumer_rebalance_total`, `consumer_poll_duration_seconds`, `offsets_committed_total`
- `BufferMetrics` registers `buffer_bytes`, `buffer_records`, `buffer_flush_total`, `buffer_flush_duration_seconds`, `buffer_flush_trigger_total`
- `SinkMetrics` registers `sink_duration_seconds`, `sink_errors_total`, `bytes_sent_total`, `concurrent_inserts`
- `BackpressureMetrics` registers `backpressure_events_total`, `backpressure_duration_seconds_total`
- `CircuitBreakerMetrics` registers `circuit_breaker_state` (gauge: 0=closed, 1=open, 2=half_open), `circuit_breaker_transitions_total`
- `SecretsMetrics` registers `secrets_cache_hits_total`, `secrets_cache_misses_total`, `secrets_fetch_total`

`consumer_lag` is labelled `group_id`, `topic` and `partition`, and `consumer_partitions_assigned` and `consumer_rebalance_total` are labelled `group_id`. A `KafkaConsumer` or `AsyncKafkaConsumer` given `metrics=` fills all three itself, as scalo-rs's Kafka transport does, once `subscribe` has partitions for it:

- `consumer_rebalance_total` counts each assign and each revoke.
- `consumer_partitions_assigned` is the partitions the group holds in this process after each one, summed over every consumer of the group given the same `metrics`. Closing a consumer takes its partitions out.
- `consumer_lag` comes from librdkafka's statistics, every second unless `statistics.interval.ms` says otherwise. It counts from the committed offset, or with nothing committed from the read position, to the last stable offset (the high watermark under `read_uncommitted`). A revoked partition's lag goes to 0, as does each partition a closing consumer held, and only the lowest 256 partitions get a series.

A consumer given partitions by `assign()` writes none of them. An app that runs its own consumer passes the group to `set_lag`, `set_partitions_assigned` and `record_rebalance`: without one the label is empty, which Prometheus reads as no label. Poll time and offset commits stay the app's to record.

A `KafkaProducer` or `AsyncKafkaProducer` given `metrics=` registers `transport_producer_rebuilds_total`, labelled `transport="kafka"`, which the OpenTelemetry backend's `LABEL_MAP` writes as `rpc.transport`. It counts [clients replaced after a fatal error](../transport/kafka.md#kafkaproducer).

```python
from scalo.kafka import KafkaConsumer
from scalo.metrics import create_metrics

m = create_metrics("ingest-loader")
with KafkaConsumer("localhost:9092", "loaders", metrics=m) as consumer:
    consumer.subscribe("events")
```

```python
from scalo.metrics import create_metrics
from scalo.metrics.groups import (
    AppMetrics, ConsumerMetrics, BufferMetrics, SinkMetrics,
)

m = create_metrics("ingest-loader")
app = AppMetrics(m, version="1.0.0", commit="abc123")
consumer = ConsumerMetrics(m)
buffer = BufferMetrics(m)
sink = SinkMetrics(m)

app.record_received(100)
consumer.set_lag(topic="events", partition=0, lag=42)
buffer.record_flush(duration_seconds=0.01, trigger="size")
sink.record_duration(backend="clickhouse", duration_seconds=0.05)
```

Every group prefixes its metrics with the manager's **metric prefix**
-- not its `app_name`. That prefix resolves from `set_metric_prefix()`,
`METRIC_PREFIX` or `metrics.namespace`. It defaults to empty, so
unprefixed names collide across apps on
name alone. That is deliberate: differentiation is meant to come from
scrape labels (`job`, `instance`, `pod`, `namespace`), the same as
scalo-rs.

If you want the names themselves namespaced, set it explicitly:

```python
create_metrics("ingest-loader", metric_prefix="ingest_loader")
```

`app_name` names the meter and is the OTel resource's `service.name` unless `OTEL_SERVICE_NAME` is set. The `AppMetrics` `info` gauge carries `version` and `commit` only, as scalo-rs's does, so tell apps apart by their scrape labels (`job`, `pod`).

A group's `prefix=` goes after the namespace, so two groups of one kind share a manager: `AppMetrics(mgr, version=v, commit=c, prefix="hunt")` on a `dfe` manager exports `dfe_hunt_info`. Without it the names stay as above. `mgr.scoped("hunt")` gives the same view for an app's own metrics.

When metrics are off, build on `NullMetricsManager()`. Its instruments are `NoOpMetric`, so groups and the app's own metric classes register on it unchanged and record nothing.

## Names and label text

Prometheus exposes a name with every character outside `[a-zA-Z0-9_:]` as `_`, so `queue.depth` and `queue_depth` would be one series. A counter also writes `_total` and `_created`, and a histogram `_bucket`, `_count` and `_sum`, so a gauge named `queue_depth_total` meets the counter `queue.depth`. The Prometheus backend raises `ValueError` for a new metric that writes any series name another metric writes, the built-in process, container and HTTP groups included. A label value holding a lone surrogate is escaped as `\udcXX` and logs a warning. Two distinct surrogates stay separate series instead of failing every scrape.

## Cardinality cap

`CardinalityTracker` tracks unique label combinations per metric and
logs a single warning when the count exceeds the cap (default 50).
This guards against the classic Prometheus blow-up where a user ID or
request path becomes a label and the time-series count explodes.

**It is opt-in, and you must call `track()` yourself.** Nothing in
`MetricsManager` or either backend calls it, so creating metrics the
normal way gets you no cardinality warnings. Wire it into whatever
code chooses the label values.

```python
from scalo.metrics import CardinalityTracker

tracker = CardinalityTracker(max_cardinality=50)
tracker.track("requests_total", {"method": "GET", "status": "200"})
tracker.track("requests_total", {"method": "POST", "status": "201"})
tracker.get_cardinality("requests_total")    # 2
```

The cap does not block anything: the metric still records, and the warning surfaces the issue so you can drop the offending label. `tracker.reset()` clears it, and is meant for test fixtures.

## OpenTelemetry config

```yaml
metrics:
  backend: opentelemetry
  otel:
    enabled: true                           # master switch for OTLP push
    endpoint: http://otel-collector:4317    # or OTEL_EXPORTER_OTLP_ENDPOINT
    protocol: grpc                          # grpc | http
    export_interval_secs: 60
    export_timeout_secs: 10                 # per-attempt deadline
    headers: {}                             # commonly a backend API key
    resource_attributes: {}                 # applied last, so they win
    prometheus_scrape: true                 # also expose /metrics (default)
```

Standard OTel env vars outrank config: `OTEL_EXPORTER_OTLP_ENDPOINT`,
`OTEL_EXPORTER_OTLP_PROTOCOL`, `OTEL_SERVICE_NAME`,
`OTEL_METRIC_EXPORT_INTERVAL`, `OTEL_METRIC_EXPORT_TIMEOUT`. The
per-signal `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` and
`OTEL_EXPORTER_OTLP_METRICS_PROTOCOL` outrank the generic pair. A
per-signal endpoint is used as given, where the generic one is a base URL
that takes `/v1/metrics` on the `http` protocol.

The resource has `service.name`, `service.version`,
`service.instance.id` and `deployment.environment.name` -- the stable
semconv key, sourced from scalo's env detection
(`APP_ENV` / `ENVIRONMENT` / `ENV` / `app_env`), so telemetry is tagged with the
tier without per-app wiring. `service.instance.id` is the first of
`OTEL_RESOURCE_ATTRIBUTES`, `POD_NAME` and the hostname. `service.name` is
`OTEL_SERVICE_NAME`, else the app's name as written, dashes kept.
`service.version` is `metrics.otel.service_version`, else
`SERVICE_VERSION`, and absent when neither is set. A `ServiceApp` fills
`service_version` from its version info. Anything in
`resource_attributes` is applied last and wins.

`export_timeout_secs` is the per-attempt deadline. Without it an
endpoint that accepts the connection and never answers holds the
exporter open past the next interval and the attempts overlap.

On the `http` protocol the OTLP signal path (`/v1/metrics`) is appended to the endpoint for you, before a query if it has one. The SDK does that for an endpoint it reads from the environment, and uses one passed in verbatim, so a base URL would POST to the collector's root. An endpoint whose query ends in the signal path forwards to that URL, so it is sent as written.

At shutdown, the backend's `atexit` hook flushes pending metrics, with the SDK's hook turned off. See [shutdown.md](shutdown.md#otel-and-log-flush).

## HTTP exposition

```python
from fastapi import FastAPI, Response
from scalo.metrics import create_metrics

app = FastAPI()
m = create_metrics("my_service")

@app.get("/metrics")
def metrics_endpoint() -> Response:
    return Response(content=m.metrics, media_type=m.content_type)
```

`m.metrics` returns bytes in the backend's native format, and `m.metrics_text` is the same as a decoded string. `m.content_type` matches what Prometheus expects.

In OTLP-only mode (`prometheus_scrape: false`, no Prometheus reader),
the endpoint returns an informational message -- scraping is
unnecessary because metrics push to the collector.

`HttpServerMetricsMiddleware` records one histogram, `http_server_request_duration_seconds` (`http.server.request.duration` over OTLP), labelled `method`, `endpoint` (the route template) and `status_code`. The OTel backend names those `http.method`, `http.route` and `http.response.status_code`. It skips `/healthz`, `/livez`, `/metrics` and `/readyz`. A `text/event-stream` response is timed up to its headers. A client that disconnects before the response starts is recorded as 499, even when the framework then answers it, as FastAPI does with a 400 for a cut-off upload.

The route label is the full template from the app root, with every router prefix and mount path above the route: `/api/v1/accounts/{username}`, never `/api/v1/accounts/alice`. A mount keeps its template, so `/orgs/{org}` is one label for every org. A request that leaves no route on the scope is labelled `__unmatched__`. Under a FastAPI app that includes a 404 or 307 inside a mount, `/docs`, `/openapi.json` and `add_route` routes, because FastAPI's router records its API routes and no others.

A request with a template that cannot be written without a request value is labelled `__unresolved__`, so a scan of values never mints a series per value. That covers a parameter in an included router's prefix, a mount inside an included router, a Host route with a parameter, and an included router's prefix below a parameterised mount, even when the prefix is static text that happens to equal the mount's value.

Two cases stay inside the route table's bound but are not exact. A typed value written in a non-canonical form (`/items/007` on `{x:int}`, `1.50` on a float, an uppercase UUID) is `__unresolved__`, so one route can show under two labels. A mount inside an included router that shares its path with a mount outside it takes the outside mount's template, or `__unresolved__` where their parameter names differ.

FastAPI records the same instrument itself, so turn its copy off or every request is counted twice:

```python
from scalo.metrics.http_server import HttpServerMetricsMiddleware

app = FastAPI(telemetry={"metrics": False})
app.add_middleware(HttpServerMetricsMiddleware, metrics=m)
```

## Process and container collectors

The two backends register different sets.

**Prometheus backend.** A psutil collector, on the backend's private registry:

- `process_info` (app name, pid, Python version, platform, container detection)
- `process_cpu_percent`, `process_cpu_seconds_total`
- `process_memory_rss_bytes`, `process_memory_vms_bytes`, `process_memory_percent`
- `process_threads_total`, `process_fds_open`, `process_uptime_seconds`

In a container, or a systemd service with a memory or CPU limit, it adds `container_memory_limit_bytes`, `container_memory_usage_bytes`,
`container_memory_available_bytes`, `container_memory_pressure_percent`,
`container_oom_kills_total`, `container_cpu_quota` and
`container_cpu_throttled_seconds_total`, read from the cgroups v2 files under `/sys/fs/cgroup/`. Each
comes from the cgroup with the lowest limit, the service's own or a slice above it. A service with only one
of the two limits as it starts has that one's metrics alone.

**OpenTelemetry backend.** `ResourceMetrics` (`scalo.metrics.groups`), which `ServiceApp`
registers automatically. It reads each value fresh at every collection and pushes it over OTLP
as a gauge, under the bare names scalo-rs uses:

- `process_cpu_seconds_total`, `process_resident_memory_bytes`, `process_virtual_memory_bytes`
- `process_open_fds` (Linux only), `process_start_time_seconds`
- in a cgroup, from the one with the lowest limit: `container_memory_usage_bytes`, `container_memory_limit_bytes` (unlimited is
  2^64 - 1, as scalo-rs reports it), `container_cpu_limit_cores`

Registering them unregisters prometheus_client's default process collector, so `/metrics`
on this backend serves each `process_*` name once. There, `process_cpu_seconds_total` is a gauge
rather than prometheus_client's counter.
