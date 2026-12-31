# Architecture

How the pieces fit: the layering, which module imports which, and what each module exports. See the [docs overview](README.md) for what scalo does for a service and the [integration guide](integration.md) for building one.

```mermaid
flowchart LR
    accTitle: L3 Components -- scalo-py layers
    accDescr: The clients and top layer (cli, mcp, kafka, plugins, deployment) import from the feature modules. The feature modules import from the runtime layer and the core. The runtime layer imports from the core, which holds config, logger, concurrency and crypto.

    subgraph scalo["scalo-py"]
        direction LR
        top["Clients and top layer"]
        feat["Feature modules"]
        rt["Runtime"]
        core["Core"]
        top --> feat --> rt --> core
    end

    classDef default fill:#F8FAFC,stroke:#64748B,stroke-width:1px,color:#0F172A
    classDef group fill:none,stroke:#64748B,stroke-width:1px,stroke-dasharray:2 4
    class scalo group
```

*Figure 1. L3 Components -- scalo-py layers. An arrow points at the layer the module imports from, and a module may import from any layer to its right.* Up: [L1 Context -- scalo-py](README.md#what-scalo-py-talks-to). Down: [L4 Detail -- scalo-py module tiers](#module-import-graph).

## Components

Each layer in Figure 1 groups modules by what they import.

| Box | What it holds |
| --- | --- |
| Clients and top layer | `cli`, `mcp`, `kafka`, `plugins` and `deployment` |
| Feature modules | the modules an app wires as it needs them |
| Runtime | environment detection and container-aware paths |
| Core | `config`, `logger`, `concurrency` and `crypto` |

## Layering

Four layers, top to bottom:

- Clients and top layer: the Kafka producer, consumer (sync and async) and admin (sync) clients, the deployment generators (the `DeploymentContract` Pydantic model and the Dockerfile, container manifest, Compose and ArgoCD AppProject generators), `mcp`, `plugins` and `cli`. `plugins` imports `secrets` and, once it checks one of theirs, `metrics`, `kafka` and `logger`. The scalo-service chart renders the Kubernetes objects from the serialised contract.
- Feature modules, which an app wires as it needs them: `api`, `ddl`, `expression`, `health`, `http`, `metrics`, `resilience`, `rules`, `scaling`, `secrets` and `version_check`. Most import only the core. `rules` imports `expression`, `secrets` imports `health` and `metrics`, and `metrics` imports `runtime`.
- Runtime: environment detection (K8s / Docker / BareMetal) and container-aware paths. `config` runs its container detection at import, which `runtime` reuses, and `metrics` reads `RuntimeEnvironment` for its container gauges.
- Core: `config` and `logger`, importing each other, with `concurrency` and `crypto`. Nearly every other module imports `config` or `logger`.

`health` needs no extra: `HealthManager` and the observability listener run on the base install, and `create_health_router` alone needs FastAPI.

## Module import graph

`cli` sits on top and pulls in most of the library, and `config`, `logger`, `concurrency`, `crypto` and `scaling` import nothing outside the base tier.

```mermaid
flowchart LR
    accTitle: L4 Detail -- scalo-py module tiers
    accDescr: cli, plugins and deployment import secrets and kafka, which import metrics, mcp and rules. Those import runtime, health, http and five more, which import only from the base tier. The base tier holds config, logger, concurrency, crypto and scaling, shown as config, logger and 3 more.

    top["cli, plugins,<br/>deployment"] --> tier2["secrets, kafka"] --> tier1["metrics, mcp,<br/>rules"] --> tier0["runtime, health,<br/>http, 5 more"] --> base["config, logger,<br/>and 3 more"]

    classDef default fill:#F8FAFC,stroke:#64748B,stroke-width:1px,color:#0F172A
```

*Figure 2. L4 Detail -- scalo-py module tiers.* Up: [L3 Components -- scalo-py layers](#components).

An arrow means some module in the box imports one in the next box, and a module may import from any box to its right. The last box is the base tier: `config`, `logger`, `concurrency`, `crypto` and `scaling`. The table has every edge, counting imports at module level and inside a function. Private helpers (`_aliases`, `_bools`, `_env_compat`, `_http_reply`, `_loguru`, `_openapi`, `_retry_after`, `_text`, `_yaml`, `otel_backoff`, `otel_tracing`) are left out.

<details>
<summary>Every import edge, by module</summary>

| Module | Imports from scalo |
| --- | --- |
| `cli` | most of the library, see below |
| `metrics` | `config`, `logger`, `runtime` |
| `deployment` | `config`, `secrets` |
| `plugins` | `kafka`, `logger`, `metrics`, `secrets` |
| `rules` | `expression` |
| `mcp` | `api`, `logger` |
| `secrets` | `config`, `concurrency`, `crypto`, `health`, `metrics` |
| `kafka` | `config`, `logger`, `concurrency`, `crypto`, `metrics` |
| `health` | `logger`, `concurrency` |
| `http` | `config`, `logger`, `crypto` |
| `runtime` | `config`, `logger` |
| `api` | `config`, `logger` |
| `expression` | `config` |
| `version_check` | `config`, `crypto` |
| `resilience`, `ddl` | `logger` |
| `config` / `logger` | each other |
| `crypto` | `config` |
| `concurrency`, `scaling` | nothing |

</details>

`cli` imports `config`, `logger`, `metrics`, `health`, `http`, `deployment`, `plugins` and `crypto`.

`resilience` is a hand-rolled `CircuitBreaker` and `ReconnectingResilience` that nothing else in scalo imports, so wrap a call in one yourself. The HTTP client retries with stamina and has no breaker.

## Module map

Each module under `src/scalo/` and what you import from it.

### Core

- `concurrency` exports `run_blocking`, `make_async`, `Bulkhead` and `gather_with_timeouts`.
- `config` exports `settings`, `get_config`, `get_environment`, `get_app_name`, `init_config_directory`, `ConfigReloader` and `DirectoryConfigStore`.
- `crypto` exports `CryptoProfile`, `TlsException`, `ssl_context` and `server_ssl_context`: the TLS profiles and per-connection exceptions every scalo TLS client and listener shares.
- `logger` exports `logger`, convenience fns and the `scrub/` package.

### Runtime

- `runtime` exports `get_runtime_paths`, `RuntimePaths` and `RuntimeEnvironment`.

### Feature modules for services

- `health` exports `HealthManager`, `create_health_router` and `serve_observability`.
- `http` exports `HttpClient` and `AsyncHttpClient`.
- `metrics` exports `create_metrics`, `groups/*` and `CardinalityTracker`.
- `resilience` exports `CircuitBreaker`, `CircuitBreakerConfig` and `ReconnectingResilience`.
- `scaling` exports `ScalingPressure`, `ScalingPressureConfig` and `PressureSnapshot`.
- `secrets` exports `SecretsManager` and the providers (file/openbao/aws/gcp/azure/kubernetes).
- `version_check` exports `check_on_startup` and `VersionCheckConfig`.

### Feature modules for data and APIs

- `api` exports `Hierarchy`, `install`, `scalo_extra`, `permission`, `PreconditionHeaders`, `ListParams`, `Page`, `ProblemError` and `assert_conformant` (the `api` extra).
- `ddl` exports `EngineResolver` and `parse_engine`, ClickHouse table-engine selection, and `is_cloud`, `cluster_name` and `require_replication`, which refuses a self-hosted server a Replicated database can't run on.
- `expression` exports `evaluate`, `evaluate_condition`, `validate` and `compile_expression`.
- `grippo` re-exports grippo's public names.
- `rules` exports `RuleSet`, `Clamp` and `RuleUsage`.

### Clients, generators and the top layer

- `cli` exports `ServiceApp`, `CommonArgs`, `VersionInfo` and re-exported Typer types (core package), plus `cli.openapi`, a CLI built from a spec (needs the `cli` extra).
- `deployment` exports `DeploymentContract`, `generate_*`, `ContractIdentity` and `test_support`.
- `kafka` exports `KafkaProducer`, `KafkaConsumer`, `AsyncKafka*`, `KafkaAdmin` and `SchemaAnalyser`.
- `mcp` exports `mount`, `McpServer` and `tools_from_spec` (the `mcp` extra).
- `plugins` exports `Plugins`, which holds an app's own secrets providers, metrics backends, Kafka providers and log scrubbers, and `check`, which tests them.

## Against scalo-rs

scalo-rs has pieces scalo-py does not, by design. It has a transport layer, with Kafka, gRPC, HTTP, File, Pipe and Memory transports behind its `TransportSender` and `TransportReceiver` traits, where scalo-py has Kafka clients and no transport abstraction. It has the pieces its `docs/pipeline/` covers: `BatchEngine`, `WorkerPool`, `TieredSink`, `Spool`, DLQ and STRmatch. Python's async model and the GIL make the hot-path concurrency story different, so scalo-py has `concurrency.gather_with_timeouts` for the simple cases. scalo-py has pieces scalo-rs does not: `api` (FastAPI conventions), `mcp`, and `cli.openapi`.

| Concept | scalo-rs | scalo-py |
| --- | --- | --- |
| Runtime entry point | `ServiceApp` trait + `ServiceRuntime` | `ServiceApp` base class |
| HTTP client | `reqwest` + `backon` retry | `httpx2` + stamina retry |
| Circuit breaker | hand-rolled `tiered_sink::CircuitBreaker` | hand-rolled `resilience.CircuitBreaker` |
| Config | `figment` 7-layer | `dynaconf` 7-layer |
| Logger | `tracing` | `loguru` |
| Metrics | `metrics` crate + `metrics-exporter-prometheus` + OTel | `prometheus-client` + `opentelemetry-*` |
| CLI | `clap` + `crates/scalo/src/sub/cli/app.rs` | `typer` + `src/scalo/cli/app.py` |
| Expression | grippo and the `cel` crate (cel-rust) | grippo's Python binding, with cel-rust as its fallback |

The doc subdirs match where the concept maps one to one. Where scalo-py lacks the concept, the subdir is absent: there is no `pipeline/`, and `transport/` covers Kafka alone.
