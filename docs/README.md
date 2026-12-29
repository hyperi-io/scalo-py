# scalo docs

Python services from config file to container image. Import the modules you need and configure them once. You get a 7-layer config cascade, structured logs, metrics for both Prometheus and OpenTelemetry, K8s health probes, secrets management, resilience primitives, a Kafka client, and deployment-artefact generation. The package is [scalo](https://pypi.org/project/scalo/) on PyPI. The supported Python is `requires-python` in `pyproject.toml`, and the Rust sibling is [scalo-rs](https://github.com/hyperi-io/scalo-rs), with the same docs layout where a concept maps one to one.

This is the index. Read [architecture.md](architecture.md) for the module map, [integration.md](integration.md) for a recipe to build a scalo-based service, [auto-wiring.md](auto-wiring.md) for what wires itself, and [extras-flags.md](extras-flags.md) for which Python extras pull in which deps.

## What you get for free

Each import below brings what follows it, so you skip the work after it. Core modules first:

`from scalo import config` brings a 7-layer cascade, env-var nesting, `.env`, YAML discovery, hot reload. You don't need to wire dynaconf or write a settings loader.

`from scalo import logger` brings Loguru-backed structured logs once `logger.setup()` has run. `ServiceApp` runs it and the import alone does not. You get JSON unless stderr is a TTY, keyword fields in every format, RFC 3339 timestamps, gitleaks-based secret scrubbing, a token bucket throttle and emoji-to-text for CI. You don't need to install loguru, format JSON or hand-roll a scrubber.

`from scalo import metrics` brings a Prometheus and OpenTelemetry dual backend, `MetricsManager.metrics` and `.content_type` for an app-served `/metrics` route, and a process collector. It also brings an opt-in cardinality cap and metric groups such as consumer, buffer, sink and circuit breaker. You don't need to stand up an exporter, wire a process collector or hand-roll a cardinality limiter.

`from scalo import health` brings `/livez` and `/readyz` router, named readiness checks, the status codes K8s probes read. You don't need to write probe handlers or manage dependency state.

`from scalo import runtime` brings K8s / Docker / bare-metal autodetect, container-aware paths (config_dir, data_dir, cache_dir, run_dir), `CONTAINER_BASE_PATH` override. You don't need to read `/.dockerenv`, parse cgroups or pick path defaults.

`from scalo import secrets` brings OpenBao / Vault / AWS / GCP / Azure / Kubernetes Secret / file providers behind one interface. You don't need to pick a provider SDK or wrap each behind a uniform API.

## What the higher modules add

The modules that sit on top of the core:

`from scalo.deployment import DeploymentContract` brings a Pydantic contract and generators for a Dockerfile and container manifest carrying [Contract Identity v1](deployment/identity.md) labels. It also generates a Compose fragment and the `deployment-contract.json` the scalo-service chart renders the Kubernetes objects from. You don't need to write the generators and the chart yourself, keep them in sync or stamp identity by hand.

`from scalo.api import Hierarchy, install` brings operation ids from one resource hierarchy, the `x-scalo` spec extension, ETag/If-Match, `dry_run`, problem+json, pagination, a conformance check. You don't need to name operations by hand or hand-roll error envelopes and list paging per router.

`from scalo.mcp import mount` brings MCP tools generated from the spec and called in-process with the caller's token. Writes preview before they commit, the transport is stateless (the revision is in [api/mcp.md](api/mcp.md)) and RFC 9728 metadata is served. You don't need to hand-write a tool per route, re-implement RBAC in a second server or pin MCP clients to one replica.

`from scalo.kafka import KafkaProducer, KafkaConsumer` brings confluent-kafka clients with at-least-once producer defaults, schema sampling, consumer lag health, async wrappers. You don't need to configure librdkafka or write a lag probe.

## What scalo-py talks to

scalo-py is a library inside your process, so every arrow out of it is your service talking.

```mermaid
flowchart LR
    accTitle: L1 Context -- scalo-py
    accDescr: Your service imports scalo-py. scalo-py calls secrets backends, Kafka and the OTLP collector, serves Prometheus and the kubelet on its observability port, and writes a Dockerfile and the contract JSON. The scalo-service chart renders the Kubernetes objects from the contract JSON.

    app["Your service"]
    scalo[["scalo-py"]]
    deps["Secrets, Kafka,<br/>OTLP collector"]
    ops["Prometheus,<br/>kubelet"]
    build["Dockerfile,<br/>contract JSON"]
    chart["scalo-service<br/>chart"]

    app -->|imports| scalo
    scalo -->|calls| deps
    scalo -->|serves| ops
    scalo -->|writes| build
    build --> chart

    classDef default fill:#F8FAFC,stroke:#64748B,stroke-width:1px,color:#0F172A
    classDef core fill:#DCEBF7,stroke:#0072B2,stroke-width:2px,color:#0B2A3F
    classDef store fill:#DDF3EC,stroke:#00785A,stroke-width:1px,color:#0B3327
    classDef ext fill:#EEF0F2,stroke:#6B7280,stroke-width:1px,stroke-dasharray:4 3,color:#1F2937
    class app,deps,ops,chart ext
    class scalo core
    class build store
```

*Figure 1. L1 Context -- scalo-py. Only scalo-py and the files it writes belong to scalo.* Up: top of scalo-py. Down: [L3 Components -- scalo-py layers](architecture.md).

The scalo-service chart ships in scalo-rs. The Dockerfile and the container manifest have the `io.scalo.contract.*` identity labels.

## Where to read what

Config, logger and health need no extra. Metrics and tracing need the `metrics` extra. Pages are grouped by area.

### Start here

- [architecture.md](architecture.md) -- module map, dependency graph, layering
- [integration.md](integration.md) -- "I'm building a scalo service" recipe
- [auto-wiring.md](auto-wiring.md) -- what's wired automatically, what's manual
- [extras-flags.md](extras-flags.md) -- extras tree, recommended bundles, native deps
- [migrations.md](migrations.md) -- behaviour and API changes a consumer adjusts for, by release

### Config and logging

- [core-pillars/config.md](core-pillars/config.md) -- 7-layer cascade, YAML discovery, hot reload, container-aware paths
- [core-pillars/managed-config.md](core-pillars/managed-config.md) -- opt-in Group Policy and MDM layer, precedence, secret refusal
- [core-pillars/logging.md](core-pillars/logging.md) -- loguru setup, JSON/text autodetect, fields, the JSON record's keys, levels, stdlib bridging
- [core-pillars/logging-output.md](core-pillars/logging-output.md) -- rate-limit, buffered writes, CI mode
- [core-pillars/scrubbing.md](core-pillars/scrubbing.md) -- the three scrub layers and what each masks
- [core-pillars/scrubbing-layers.md](core-pillars/scrubbing-layers.md) -- the Layer 2 field-name and Layer 3 email rules

### Metrics, health and shutdown

- [core-pillars/metrics.md](core-pillars/metrics.md) -- Prometheus and OpenTelemetry together, metric groups, cardinality cap
- [core-pillars/tracing.md](core-pillars/tracing.md) -- OTLP span export, sampling, backoff when the collector is absent
- [core-pillars/health.md](core-pillars/health.md) -- `HealthManager`, `/livez` / `/readyz`
- [core-pillars/shutdown.md](core-pillars/shutdown.md) -- the K8s shutdown sequence, parallel drain, OTel and log flush

### Runtime and transport

- [runtime/runtime-context.md](runtime/runtime-context.md) -- K8s/Docker/BareMetal detection, container-aware paths
- [transport/kafka.md](transport/kafka.md) -- producer, consumer, admin, async wrappers, schema sampling, lag health
- [transport/kafka-security.md](transport/kafka-security.md) -- the `tls` section, the TLS floor and the broker grants clients need

## Where to read the rest

### Deployment

- [deployment/contract.md](deployment/contract.md) -- `DeploymentContract` Pydantic model, schema versioning
- [deployment/contract-models.md](deployment/contract-models.md) -- image profile, OCI labels, health, ports, secrets, writable paths, resources and security
- [deployment/artefacts.md](deployment/artefacts.md) -- Compose fragment, the Kubernetes objects, `AppProject`, sync waves
- [deployment/artefacts-image.md](deployment/artefacts-image.md) -- Dockerfile, builder and runtime stages, `.dockerignore`, container manifest
- [deployment/native-deps.md](deployment/native-deps.md) -- `NativeDepsContract`, the Dockerfile APT block
- [deployment/addons.md](deployment/addons.md) -- `AddonBinary`, binaries the image downloads against a pinned SHA-256
- [deployment/keda.md](deployment/keda.md) -- `KedaContract`, scaler triggers, fallback HPA
- [deployment/identity.md](deployment/identity.md) -- Contract Identity Annotation Scheme v1
- [deployment/test-support.md](deployment/test-support.md) -- e2e probes, skip helper, shared test services
- [deployment/test-support-e2e.md](deployment/test-support-e2e.md) -- `KindClusterGuard`, the e2e template, markers

### Secrets, HTTP and TLS

- [api/secrets.md](api/secrets.md) -- OpenBao / Vault / AWS / GCP / Azure / Kubernetes Secret / file
- [api/secrets-providers.md](api/secrets-providers.md) -- provider configuration and the env fallback
- [api/secrets-operations.md](api/secrets-operations.md) -- failures, caching, rotation, health, exceptions
- [api/plugins.md](api/plugins.md) -- add a secrets provider, a metrics backend, a Kafka provider or a log scrubber from your own project, and check it
- [api/http-client.md](api/http-client.md) -- `HttpClient` + `AsyncHttpClient` with retries
- [api/crypto.md](api/crypto.md) -- TLS profiles `cnsa2`, `cnsa2-strict` and `public-web`, and per-connection TLS exceptions

### API modules

- [api/concurrency.md](api/concurrency.md) -- `run_blocking`, `Bulkhead`, `gather_with_timeouts`
- [api/directory-config.md](api/directory-config.md) -- YAML directory store with optional git tracking
- [api/expression.md](api/expression.md) -- [CEL](https://github.com/cel-expr/cel-spec/blob/master/doc/langdef.md) via Rust/PyO3 (Python/Rust evaluation parity)
- [api/rules.md](api/rules.md) -- ordered first-match rules setting target fields, with a per-call clamp and hit counters
- [api/resilience.md](api/resilience.md) -- `CircuitBreaker` Closed/Open/HalfOpen, `ReconnectingResilience` for pooled connections
- [api/version-check.md](api/version-check.md) -- non-blocking startup version probe
- [api/scaling.md](api/scaling.md) -- `ScalingPressure` composite score for KEDA

### CLI, API conventions and MCP

- [api/cli.md](api/cli.md) -- Typer-based CLI framework, `ServiceApp`, standard options
- [api/cli-openapi.md](api/cli-openapi.md) -- a whole CLI generated from an OpenAPI spec
- [api/api-conventions.md](api/api-conventions.md) -- `scalo.api` (the `api` extra): resource hierarchy and operation ids, `x-scalo`, preconditions, problem+json, pagination, conformance check
- [api/mcp.md](api/mcp.md) -- `scalo.mcp` (the `mcp` extra): MCP tools from the spec, in-process calls, preview and commit, stateless transport, RFC 9728
