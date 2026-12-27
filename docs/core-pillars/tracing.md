# Tracing

OTLP span export, composed in at `logger.setup()`. It needs the OTel SDK, from the `metrics` or `opentelemetry` extra. Without it `setup()` skips span export and logs that at DEBUG.

`setup()` exports spans and doesn't make any. A span comes from [`scalo.logger.span()`](logging.md), from FastAPI, or from any library that uses the OpenTelemetry API:

```python
from scalo.logger import setup, span

setup(service_name="my-service")

with span("handle-order", order_id="o-7"):
    ...  # one span, with order_id as its attribute
```

Set `OTEL_TRACES_SAMPLER_ARG=1.0` while you try it, because the default keeps a small share of the traces that start in the app.

`ServiceApp` calls `setup()` for you on `run`, passing its `name` as the service name.

## On by default, and the settings

Span export is on and pointed at a local collector, as metric push is and as scalo-rs does. Opting out is a config line:

```yaml
otel_tracing:
  enabled: false        # master switch
  endpoint: ""          # or blank the endpoint
```

A blank `OTEL_EXPORTER_OTLP_ENDPOINT` does the same, for an operator who
cannot reach the config file.

Two paths deliberately do NOT dial a collector: the one-shot
subcommands (`config-check`, `version`, `generate-artefacts`), and
importing `scalo.logger` under `AUTO_LOGGER_CONFIG`. Importing a library
must not start an exporter thread.

```yaml
otel_tracing:
  enabled: true
  endpoint: http://localhost:4317       # OTEL_EXPORTER_OTLP_ENDPOINT
  protocol: grpc                        # grpc | http, OTEL_EXPORTER_OTLP_PROTOCOL
  service_name: ""                      # OTEL_SERVICE_NAME
  sample_ratio: 0.05                    # OTEL_TRACES_SAMPLER_ARG
  batch_scheduled_delay_ms: 5000
  batch_max_queue_size: 2048
  batch_max_export_batch_size: 512
  export_timeout_ms: 10000
  # tls:                                # for an https:// endpoint, below
  #   ca_paths: /etc/tls/ca.pem
```

`setup()` reads `otel_tracing` from the module-level `settings`. A `ServiceApp` adopts its loaded config as that object, so its `--config` file and `env_prefix` reach it, and the bare OTel env vars always do. Env vars outrank config, per the OTel spec. The per-signal
`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` and `OTEL_EXPORTER_OTLP_TRACES_PROTOCOL`
outrank the generic pair, and a per-signal endpoint is used as given. With no
endpoint set anywhere, the default port follows the resolved protocol (4317 for
gRPC, 4318 for http).

`service_name` has no default on purpose. A package-name default would
report every service in the fleet as "scalo". The name `setup()` is given wins over config, and `OTEL_SERVICE_NAME` wins over both.

On the `http` protocol the signal path (`/v1/traces`) is appended to a
generic or configured endpoint for you, before a query if it has one, for the same reason as metrics. An endpoint whose query ends in the signal path is sent as written.

The sampler is parent-based over a ratio well under 1.0. A request sampled upstream is always kept, so distributed traces stay whole, and the ratio governs the traces that START here and no others. A busy service creates spans at request rate and exporting all of them costs more than the traces are worth.

Turn it up for one service without a config change:

```bash
OTEL_TRACES_SAMPLER_ARG=1.0
```

## Over TLS

An `https://` endpoint on `protocol: http` runs on scalo's [TLS profiles](../api/crypto.md), `cnsa2` unless `tls` names another. `metrics.otel.tls` takes the same keys for metric push:

| Key | Takes | Default |
| --- | --- | --- |
| `profile` | `cnsa2`, `cnsa2-strict` or `public-web` | `cnsa2` |
| `trust` | `native`, `bundle`, or `platform` on Windows | `native` |
| `ca_paths` | CA PEM files, one path or a list | - |
| `client_cert_path`, `client_key_path` | the client certificate and key, for mutual TLS | - |
| `exception` | a [TLS exception](../api/crypto.md#exceptions) | - |

`native` trusts the OS store and `ca_paths`, `bundle` only `ca_paths`. An exception is held to the endpoint's host and port.

The OTel certificate variables win over the section, the per-signal form first. The section is checked before them, so `trust: bundle` still needs `ca_paths`. `OTEL_EXPORTER_OTLP_CERTIFICATE` names the only CA file trusted, in place of the OS store and `ca_paths`. `OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE` and `OTEL_EXPORTER_OTLP_CLIENT_KEY` are the client certificate and key. `REQUESTS_CA_BUNDLE` isn't read.

An http exporter reads a renewed CA or client certificate at its next export. Files that don't load leave the ones in use, with a warning. A gRPC exporter needs a restart.

A hosted collector on an RSA or P-256 certificate, or one that only takes X25519, needs an exception:

```yaml
otel_tracing:
  endpoint: https://collector.example.com
  protocol: http
  tls:
    exception: public-rest
```

On `protocol: grpc` an `https://` endpoint runs on grpcio's own TLS. It takes `trust`, `ca_paths` and the client certificate. It can't be held to a profile, so scalo logs a warning. A `profile` other than `cnsa2`, or an `exception`, turns the export off.

A section with an unknown key, a file that can't be read, or a `tls` section beside an `http://` endpoint turns the export off with a warning naming it. The service still starts. `config-check` fails on an unknown key or a `tls` section beside `http://`. It reads no file, so it passes one that can't be read.

## Bounded, so a missing collector costs telemetry and nothing else

- The queue is bounded. Once `batch_max_queue_size` fills, further spans are dropped rather than buffered, so an unreachable collector costs spans instead of growing memory without bound.
- Each export has a deadline. It goes on the exporter, not the batch processor -- `BatchSpanProcessor` accepts an `export_timeout_millis` and never uses it.
- Failures back off, through the same gate as the metric exporter: doubling to a 15-minute ceiling with jitter, one warning per outage, reset on success. See [metrics.md](metrics.md#backend-selection).
- Spans still buffered at exit are flushed, bounded at 2 seconds for the flush and the provider shutdown together. scalo registers an `atexit` hook in place of the SDK's, which would wait 30 seconds. The SDK bounds neither step -- `BatchSpanProcessor.force_flush()` ignores its timeout and `TracerProvider.shutdown()` takes none -- so both run on a daemon thread that exit stops waiting for at the bound, and spans still queued then are dropped. Call `scalo.otel_tracing.shutdown()` to flush earlier: it is the same bounded path, and a second call does nothing.
- Startup never fails on telemetry. A collector that is missing or misconfigured degrades tracing and the service still starts.
- OpenTelemetry sets one tracer provider per process. Where one is already set, by other code or by a setup since shut down, `setup_tracing()` warns and returns `False`.

## Beside FastAPI and scalo-rs

FastAPI records its request spans into scalo's provider. Leave its `auto_configure` setting off, as it is by default, and don't set `FASTAPI_OTEL_AUTO_CONFIGURE=true`. Either one adds FastAPI's http/protobuf exporters beside scalo's, and those fail against a gRPC collector.

Against scalo-rs: scalo-rs filters its export path (tonic, hyper, h2) out of the OTel
layer, because those crates emit `tracing` spans and feeding them to the
exporter makes every export generate the spans for the next one. There
is no equivalent filter here and none is needed: the Python SDK attaches
`_SUPPRESS_INSTRUMENTATION_KEY` around every export, so instrumentation
on the transport cannot re-enter.
