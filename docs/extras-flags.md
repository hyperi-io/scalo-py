# Extras flags

Python equivalent of scalo-rs's [feature flags page](https://github.com/hyperi-io/scalo-rs/blob/main/docs/feature-flags.md). Where scalo-rs uses cargo features, scalo-py uses [PEP 631 extras](https://peps.python.org/pep-0631/): install what you need, pay nothing for what you don't. This page covers the base install, which extras pull in which deps, native deps and recommended bundles. For what an extra does, see the subsystem doc linked in each row.

Installing an extra adds its dependencies, and the code that is already wired uses them when that part runs. The config and listener conditions in [auto-wiring.md](auto-wiring.md) still apply. `ServiceApp`'s `run` builds the metrics manager and serves `/metrics` on the observability listener when the `metrics` extra is installed, unless `serve_observability` is `False`. `create_metrics` picks OTel when it is installed and falls back to Prometheus. `SecretsManager.from_config` loads a backend when its key is in the config and its SDK is installed, and leaves a missing SDK out with a warning. The core package (config and logging) pulls in no cloud SDK and no Kafka client.

## Base install

```toml
[project]
dependencies = ["scalo"]
```

That gives you:

- 7-layer config cascade (`from scalo import config`)
- Structured logger with autodetect format + secret scrubbing (`from scalo import logger`, then `logger.setup()`)
- Container-aware runtime paths (`from scalo import runtime`)
- Health probe state and the observability listener (`from scalo import health`). `create_health_router` needs FastAPI as well
- CLI framework (`from scalo.cli import ServiceApp`)
- Concurrency and resilience primitives: bulkheads, the circuit breaker and the reconnecting wrapper (`from scalo import concurrency, resilience`)
- Version-check probe (`from scalo.version_check import check_on_startup`)
- `ContractIdentity`, which needs no pydantic

Base runtime dependencies: anyio, asyncer, dulwich, dynaconf, grippo, loguru, mergedeep, python-dotenv, pyyaml, rich, tomli-w, typer. If that is all you need, stop here.

## The extras

Feature extras, with the packages each adds, any native dependency and the page that covers it:

| Extra | Adds | Native deps | Doc |
| --- | --- | --- | --- |
| `metrics` | `prometheus-client`, `psutil`, the four OTel packages | - | [core-pillars/metrics.md](core-pillars/metrics.md) |
| `opentelemetry` | the four OTel packages | - | [core-pillars/metrics.md](core-pillars/metrics.md) |
| `resilience` | `stamina` | - | [api/resilience.md](api/resilience.md) |
| `http` | `httpx`, `stamina` | - | [api/http-client.md](api/http-client.md) |
| `api` | `fastapi`, `starlette`, `pydantic`, `pydantic-core` | - | [api/api-conventions.md](api/api-conventions.md) |
| `mcp` | `mcp`, `httpx2`, `jsonschema`, and the `api` extra | - | [api/mcp.md](api/mcp.md) |
| `cli` | `typer`, `jmespath` | - | [api/cli.md](api/cli.md#generated-from-an-openapi-spec) |
| `kafka` | `confluent-kafka`, `genson` | `librdkafka` (bundled in confluent-kafka wheels) | [transport/kafka.md](transport/kafka.md) |
| `deployment` | `pydantic` | - | [deployment/contract.md](deployment/contract.md) |
| `expression` | nothing | - | [api/expression.md](api/expression.md) |
| `version-check` | nothing | - | [api/version-check.md](api/version-check.md) |
| `enhanced` | nothing | - | - |

Secrets extras, one per backend plus the `secrets` meta-extra:

| Extra | Adds | Native deps | Doc |
| --- | --- | --- | --- |
| `secrets-vault` | `httpx` | - | [api/secrets.md](api/secrets.md) |
| `secrets-aws` | `boto3`, `botocore`, `aiobotocore` | - | [api/secrets.md](api/secrets.md) |
| `secrets-gcp` | `google-cloud-secret-manager` | - | [api/secrets.md](api/secrets.md) |
| `secrets-azure` | `azure-keyvault-secrets`, `azure-identity` | - | [api/secrets.md](api/secrets.md) |
| `secrets-kubernetes` | `httpx`, `stamina` | - | [api/secrets.md](api/secrets.md#kubernetes-secret) |
| `secrets` | every `secrets-*` package above | - | [api/secrets.md](api/secrets.md) |

Extras for working on scalo-py itself:

| Extra | Adds | Native deps | Doc |
| --- | --- | --- | --- |
| `dev` | the test and lint tools | - | for contributing to scalo-py |
| `docs` | sphinx, sphinx-rtd-theme, myst-parser, sphinx-autobuild | - | for building docs |

## Extras that overlap

Several extras install every package of another, so list the broader one rather than both. Figure 1 shows the four main cases.

```mermaid
flowchart LR
    accTitle: L4 Detail -- Extras that include another
    accDescr: mcp installs the api extra. http installs stamina, the one package of resilience. metrics installs every opentelemetry package. secrets installs every secrets backend extra.

    mcp["mcp"]
    http["http"]
    api["api"]
    resil["resilience"]
    metrics["metrics"]
    secrets["secrets"]
    otel["opentelemetry"]
    backends["Each secrets-*<br/>backend extra"]

    mcp --> api
    http --> resil
    metrics --> otel
    secrets --> backends
    api ~~~ metrics
    resil ~~~ secrets

    classDef default fill:#F8FAFC,stroke:#64748B,stroke-width:1px,color:#0F172A
```

*Figure 1. L4 Detail -- Extras that include another. An arrow points at the extra whose packages the left one installs.* Up: [scalo docs](README.md).

`api` also covers `deployment`, whose one package is `pydantic`. `http` and `secrets-kubernetes` carry the same two packages (`httpx` and `stamina`), so each covers `secrets-vault` and `resilience`. `secrets` covers `http`, `secrets-kubernetes`, `secrets-vault` and `resilience` as well.

The four OTel packages are `opentelemetry-api`, `opentelemetry-sdk`, `opentelemetry-exporter-otlp` and `opentelemetry-exporter-prometheus`. `dev` installs pytest, ruff, ty, pip-audit, vulture, moto, faker, pre-commit and the rest of the test and lint tools. The `version-check` extra adds nothing: the check uses httpx when it is installed and is skipped without it.

`metrics` is the one to install for metrics: it has the OTel SDK, so the default dual-export backend (OTLP push plus `/metrics`) works on that install alone. `opentelemetry` is a subset of it, kept so existing `scalo[metrics,opentelemetry]` pins resolve.

## Per-extra notes

`scalo.api` holds a FastAPI service to the API conventions: operation ids from one resource hierarchy, the `x-scalo` OpenAPI extension, ETag and If-Match, `dry_run`, problem+json, signed-token pagination, long-running operations and the conformance check. Base `import scalo` never imports it or FastAPI, and `import scalo.api` without the extra raises an `ImportError` naming `scalo[api]`. `scalo.health.create_health_router` uses FastAPI as well, imported when called.

`scalo.mcp` serves MCP tools generated from the app's OpenAPI spec on the same app, over the stateless MCP revision, which `PROTOCOL_VERSION` in `src/scalo/mcp/server.py` names. Base `import scalo` never imports it, and `import scalo.mcp` without the extra raises an `ImportError` naming `scalo[mcp]`. The MCP SDK brings `uvicorn` and `sse-starlette` as its dependencies.

`scalo.cli.openapi` builds a whole CLI from an OpenAPI spec: a file or a server's `/openapi.json`, with no import of the app. It imports no FastAPI, uvicorn or mcp. `import scalo.cli.openapi` without the extra raises an `ImportError` naming `scalo[cli]`. `ServiceApp` and the rest of `scalo.cli` stay in the base install, which has `typer`.

`scalo.expression` evaluates [CEL](https://github.com/cel-expr/cel-spec/blob/master/doc/langdef.md) on grippo, whose fallback is the `cel` crate scalo-rs's `expression` feature compiles against, so an expression means the same thing in either language. `scalo.rules`, the ordered rule sets scalo-rs builds behind its `rules` feature, runs on it too. Both are in the base install, and the `expression` extra adds nothing. CEL runs on grippo, a core dependency, and the extra is kept so `scalo[expression]` pins resolve. See [api/expression.md](api/expression.md) and [api/rules.md](api/rules.md).

`deployment` adds the `DeploymentContract` model and the generators. `scalo.deployment.test_support` needs no pydantic but imports pytest, so it loads where the test dependencies are installed. The fixture under `tests/fixtures/contract-parity/` is a test fixture.

Pick the secrets backends you use: the meta-extra `secrets` installs every cloud SDK. An installed SDK adds disk use and no import time: `import scalo.secrets` loads none, and each loads when its provider is configured.

## Recommended bundles

The base install already covers config, logger, runtime and the CLI framework, so a tooling CLI or one-shot script needs only `scalo`. Each line below is an alternative `dependencies` value for one kind of service:

```toml
# Tooling CLI or one-shot script
dependencies = ["scalo"]

# FastAPI service with metrics and the API conventions
dependencies = ["scalo[api,metrics]"]

# Kafka consumer
dependencies = ["scalo[kafka,metrics,http,deployment]"]

# Service with Vault secrets: http already installs httpx and stamina
dependencies = ["scalo[kafka,metrics,http,deployment]"]

# Multi-cloud service, Vault primary and AWS fallback
dependencies = ["scalo[kafka,metrics,secrets-aws,http,deployment]"]

# Everything, for a CI test runner or integration suites
dependencies = ["scalo[kafka,metrics,secrets,deployment,dev]"]
```

## Native deps and pinning

No extra needs an apt package. The wheels hold their C libraries (confluent-kafka bundles librdkafka, and grippo, a base dependency, ships a compiled Rust wheel), and the Dockerfile scalo generates always installs `ca-certificates`. `NativeDepsContract.for_scalo_extras(extras, base_image)` therefore maps no extra to a package and records the distro release alone. `for_scalo_features`, for an app that re-binds a scalo-rs core, adds libgit2 for `directory-config-git`. See [deployment/native-deps.md](deployment/native-deps.md).

scalo-py pins minimum versions and no maximum, except where a dependency has a known breaking boundary: `grippo<0.6` in the base install and `sphinx<10` in the `docs` extra. `pyproject.toml` holds the current bounds.
