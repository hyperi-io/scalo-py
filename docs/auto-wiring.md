# Auto-wiring

What scalo-py does automatically when you import a module or call its entry point, versus what you wire by hand. Defaults that work as they are, and an argument or a setting wherever you need to change one.

## What's automatic

Each module, where it is wired and what is automatic:

`config` -- Wired at: `import scalo.config`, or the first read of a name `scalo` takes from it (`scalo.get_environment` and the like). `import scalo` alone builds nothing. What's automatic: Dynaconf cascade construction, YAML file discovery, container detection and the `MountConfig` paths.

`.env` layer -- Wired at: `get_config()` or `ServiceApp.cli()`. What's automatic: `./.env` loaded into `os.environ` beneath any variable set before it. `get_config(load_dotenv=False)` skips it, and `ServiceApp.cli()` skips it when `--config`, `<PREFIX>_CONFIG` or `CLI_CONFIG` names a file. `DOTENV_CASCADE` (or `get_config(dotenv_cascade=True)`) adds `~/.env` beneath it. Importing scalo reads no `.env`.

`logger` -- Wired at: `logger.setup()`, which `ServiceApp` runs. What's automatic: Sinks installed and JSON/text autodetect (JSON when `OTEL_EXPORTER_OTLP_ENDPOINT` is set, text in CI, text on a TTY, else JSON). RFC 3339 timestamps. Level from `LOG_LEVEL`, then `logger.level`, then INFO. Scrubbing by grippo, built on the first record. CI mode autodetect (`CI`, GitHub Actions, GitLab CI, Jenkins, CircleCI, Travis) where scalo adds no emojis or colours. Stdlib `logging` routes through the logger. Importing the module installs nothing beyond turning off loguru's `diagnose` on its default sink (`LOGURU_DIAGNOSE` keeps loguru's choice), unless `AUTO_LOGGER_CONFIG` is set without `NO_LOGGER_CONFIG`, which runs `setup()` on import.

`runtime` -- Wired at: Each `get_runtime_paths(app_name)` call. What's automatic: Container or local detection (7 indicators), directory creation (`ensure_dirs=True`, the default), `CONTAINER_BASE_PATH` env override in a container.

## Automatic metrics and probes

`metrics` -- Wired at: Each `create_metrics(app_name)` call. What's automatic: Backend selection (OTel default, Prometheus fallback if OTel not installed), `MetricsManager.metrics` + `content_type` for the observability server or an app-served route, and on the Prometheus fallback scalo's own process and container collectors. The cardinality cap is not automatic -- see [core-pillars/metrics.md](core-pillars/metrics.md).

`health` -- Wired at: `HealthManager()`. What's automatic: `/livez` is 200 until a registered liveness check fails. `/readyz` returns 503 until `set_ready()` is called and all registered downstream checks pass. `ServiceApp` calls `set_ready()` as it hands over to `run_service`, unless `manual_readiness = True`.

scrub metrics -- Wired at: `ServiceApp` `run`, once the metrics manager exists. What's automatic: The log scrub layers emit `log_scrub_matches_total`, `log_scrub_redactions_total`, `log_scrub_errors_total`, `log_scrub_skipped_rules_total`, `log_scrub_duration_seconds`, `log_scrub_pattern_version` and `log_scrub_dropped_total`. `ServiceApp` re-runs `logger.setup(metrics=...)` after `create_metrics` to wire them. Outside `ServiceApp` pass `metrics=` to `setup()` yourself, or the layers stay no-op. Honours `logger.scrub.metrics_enabled` and `logger.scrub.metrics_type_cardinality_cap`.

resource metrics -- Wired at: `ServiceApp` `run`, once the metrics manager exists. What's automatic: `ResourceMetrics`: psutil process gauges and cgroup container gauges, read at every collection.

observability port -- Wired at: `ServiceApp` `run` (unless `serve_observability = False`). What's automatic: Binds `--metrics-addr` (default `0.0.0.0:9090`) and serves `/metrics`, `/livez` and `/readyz` -- and nothing else -- off `app.health()` and the auto-initialised metrics manager. A bind failure is fatal by design.

## Automatic version check and secrets

`version_check` -- Wired at: `check_on_startup(product, version)` call. What's automatic: Daemon thread fires-and-forgets a probe to the app's configured `version_check.api_url`, and does nothing without one. It never blocks and never raises.

`secrets` -- Wired at: `SecretsManager.from_config(config)`. What's automatic: One provider per backend key in the dict (`openbao` or `vault`, `aws`, `gcp`, `azure`, `kubernetes`), plus `file` always, and one per registered [plug-in](api/plugins.md) the dict names. Each named source picks its provider. A provider with its SDK missing is left out with a warning, unless it replaces `file`, which stops the load.

## What's manual

What you wire yourself, and why scalo doesn't:

- Health routes on your FastAPI app: add `app.include_router(create_health_router(...))` for `/livez` and `/readyz`, because scalo-py doesn't control your HTTP framework. `/metrics` there is served by the app from `MetricsManager.metrics` + `content_type` (see [core-pillars/metrics.md](core-pillars/metrics.md)). No `/config` router ships.
- Kafka producer flush on shutdown: call `producer.flush()` in your signal handler, because producer lifecycle is app-specific and we don't intercept SIGTERM.
- Circuit breaker around a downstream: create one `CircuitBreaker("name", config)` per downstream and wrap each call in `with breaker: call()` (or `async with breaker:`), because failure modes vary per downstream. The defaults are sensible, but explicit is better.
- Metric registration: call `m.counter(name, description, labels)` per metric, because metrics are app-specific: scalo supplies the metric primitives and each service registers its own series.

## What each extra adds

Each extra adds its row to the base install. Extras do not include each other, except `mcp`, which pulls in `api`.

Each install and what it adds:

| Install | Adds |
| --- | --- |
| `scalo` (base) | the base modules, plus `expression` and `rules` on grippo |
| `scalo[metrics]` | `metrics` + `prometheus-client` + `psutil` + `cryptography` + OTel |
| `scalo[opentelemetry]` | OTel SDK + exporters |
| `scalo[http]` | `http` + `httpx2` + `stamina` |
| `scalo[kafka]` | `kafka` + `confluent-kafka` + `genson` |
| `scalo[secrets-{vault,aws,gcp,azure,kubernetes}]` | one provider's SDK |
| `scalo[secrets]` | every provider's SDK |
| `scalo[deployment]` | `deployment` + `pydantic` |
| `scalo[api]` | `api` + FastAPI, Starlette and Pydantic |
| `scalo[mcp]` | `mcp` + the MCP SDK + `httpx2` + `jsonschema`, and `[api]` |
| `scalo[resilience]` | `stamina` |
| `scalo[cli]` | `cli.openapi` + `typer` + `jmespath` |

What each install wires:

`scalo` (base) adds `config`, `logger`, `runtime`, `cli`, `health`, `version_check` (which needs `httpx2` from `scalo[http]` to send its probe), `concurrency`, `resilience`, `scaling`, `crypto`, `ddl` and the `file` secrets provider. It wires the cascade, structured logs, path detection, version probe and the observability listener.

`scalo[metrics]` adds the OTel SDK and exporters beside the packages in the table. It wires the default OTel backend: OTLP push AND `MetricsManager.metrics` for the observability server or an app-served `/metrics` route, plus process gauges (cardinality cap is opt-in).

`scalo[opentelemetry]` is a subset of `[metrics]`, kept for existing pins.

`scalo[http]` wires an HTTP client with retry and jitter. A circuit breaker is yours to wrap around it.

`scalo[kafka]` wires producer, consumer and admin clients and schema sampling. Passing `metrics=` to `KafkaConsumer` or `AsyncKafkaConsumer` installs a `stats_cb` for consumer-group lag and rebalance metrics. Consumer-lag health stays manual: `KafkaConsumerHealth` and the `kafka.health.*` keys stay inert until the app wires `create_stats_callback` itself.

`scalo[secrets-{vault,aws,gcp,azure,kubernetes}]` wires that provider behind the uniform interface, imported lazily.

`scalo[deployment]` wires `DeploymentContract` and the artefact generators.

`scalo` (no extra) wires [CEL](https://github.com/cel-expr/cel-spec/blob/master/doc/langdef.md) evaluation, the same crate scalo-rs evaluates with. `scalo[expression]` still resolves and adds nothing.

`scalo[api]` wires `install(app, hierarchy)`: problem+json handlers and a spec with operation ids and `x-scalo` from the resource hierarchy. The app still passes `generate_unique_id_function=hierarchy.unique_id` itself.

`scalo[mcp]` wires `mount(app)`: MCP tools generated from the spec at startup, each call run in-process with the caller's token, writes that preview first and commit only the previewed request, and an `Origin` check. Naming an issuer adds RFC 9728 metadata and the token challenge.

`scalo[resilience]` wires the stamina retry engine without the HTTP client. `scalo.resilience` itself needs no extra.

`scalo[cli]` wires a whole CLI from an OpenAPI spec alone: the resource hierarchy as the command tree, `--output`, `--query`, pagination, input documents, problem+json exit codes.

## Lifecycle

A service reads no `.env` until it asks for config. A `ServiceApp` is ready when it hands over to `run_service`, and any other service stays out of the load balancer until it calls `set_ready()`.

```mermaid
flowchart TB
    accTitle: L4 Detail -- Service lifecycle
    accDescr: Start up imports scalo.config, loads the .env file, builds the config cascade, sets up the logger, then creates metrics, health and the observability listener. Then the service connects its downstreams, calls set_ready, serves traffic, receives SIGTERM, and flushes, closes and exits.

    subgraph s1["1 Start up"]
        direction LR
        imp["import scalo.config"] --> dotenv["Load .env"] --> cascade["Build cascade"] --> logsetup["logger.setup()"] --> init["Metrics, health,<br/>observability"]
    end
    subgraph s2["2 Run and stop"]
        direction LR
        connect["Connect<br/>downstreams"] --> ready["set_ready()"] --> serve["Serve traffic"] --> sigterm["SIGTERM"] --> flush["Flush, close<br/>and exit"]
    end
    s1 --> s2

    classDef default fill:#F8FAFC,stroke:#64748B,stroke-width:1px,color:#0F172A
    classDef group fill:none,stroke:#64748B,stroke-width:1px,stroke-dasharray:2 4
    class s1,s2 group
```

*Figure 1. L4 Detail -- Service lifecycle. Read each stage left to right, then down.* Up: [scalo docs](README.md).

`get_config()` or `ServiceApp.cli()` loads the `.env` file, and `ServiceApp` runs `logger.setup()` and creates the metrics and health managers. Connecting downstreams and the shutdown steps are the app's code, and so is `set_ready()` outside a `ServiceApp` (or under `manual_readiness = True`).

- The import-time work reads files and nothing else: the cascade's YAML, `/proc` for container detection, and a stat of each candidate mount directory. It never writes `os.environ`, so apps can `import scalo.config` from a `__init__.py` without startup latency surprises.
- Until `set_ready()` runs, `/readyz` returns 503, which is what a K8s rolling update wants. A `ServiceApp` calls it as it hands over to `run_service`, and `manual_readiness = True` leaves the call to the app.
- SIGTERM handling is the app's job. scalo has `concurrency` primitives (`Bulkhead`, `gather_with_timeouts`, `run_blocking`) but installs no SIGTERM handler. [shutdown.md](core-pillars/shutdown.md) shows the wiring.
