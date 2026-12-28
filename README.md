# scalo

Python DevOps in a package

scalo pre-integrates what an enterprise app or service at scale needs into a single package: auto-configuration, best-practice logging, telemetry, CNSA 2.0 post-quantum TLS as standard and generated deployment artefacts, all integrated and opinionated. Focus on what your app needs to do, then attach scalo for the enterprise requirements you'll be asked to meet. It still falls back to local for simple use cases and testing.

<!-- BADGES:START -->
[![Build Status](https://github.com/hyperi-io/scalo-py/actions/workflows/ci.yml/badge.svg)](https://github.com/hyperi-io/scalo-py/actions)
[![PyPI](https://img.shields.io/pypi/v/scalo?logo=pypi)](https://pypi.org/project/scalo/)
[![Licence](https://img.shields.io/github/license/hyperi-io/scalo-py)](https://github.com/hyperi-io/scalo-py/blob/main/LICENSE)
[![Python Version](https://img.shields.io/python/required-version-toml?tomlFilePath=https://raw.githubusercontent.com/hyperi-io/scalo-py/main/pyproject.toml)](pyproject.toml)
<!-- BADGES:END -->

![scalo for Python showing structured logs, a config cascade, Prometheus metrics, a deployment contract and redacted secrets](https://hyperi.io/wp-content/uploads/capture/scalo-py.4cec81aa.gif)

## What scalo does

Config, logging, TLS and the service CLI are in the core package, and the rest are extras you install.

- Reads [config](docs/core-pillars/config.md) in seven layers, [secrets](docs/api/secrets.md) from files, OpenBao, Vault, AWS, GCP, Azure or Kubernetes.
- Writes [logs](docs/core-pillars/logging.md) that mask the secrets and PII it recognises, and gives [metrics](docs/core-pillars/metrics.md) to both Prometheus and OpenTelemetry out of the box, with OTLP [traces](docs/core-pillars/tracing.md).
- Gives a service [`run`, `config-check` and `generate-artefacts` commands](docs/api/cli.md), their flags layered over the config cascade.
- Applies CNSA 2.0 post-quantum [TLS](docs/api/crypto.md) as standard to every client and listener it builds.
- Generates the Dockerfile and Helm chart input from a [deployment contract](docs/deployment/contract.md) you declare.
- Asks [KEDA](docs/api/scaling.md) for more pods before memory runs out, and holds off while a [circuit breaker](docs/api/resilience.md) is open.
- Builds a whole [CLI from an OpenAPI spec](docs/api/cli.md) alone.
- Use only what you need with [extras](docs/extras-flags.md).

## Quick start

```bash
# needs Python 3.15 or later
uv add scalo
```

On an older Python, pip and uv can install an old scalo release with no warning.

```python
from scalo import logger
from scalo.config import adopt_config, get_config, settings

adopt_config(get_config(env_prefix="MYAPP"))
logger.setup()

logger.info("started", db_host=settings.get("database.host", ""))
logger.flush()
```

`MYAPP_DATABASE__HOST=db.local uv run python main.py` logs `started` with `db_host=db.local`. A `database.host` in `settings.yaml` is the fallback, and the env var overrides it. By default it logs readable text at a terminal, and JSON when piped or in a container.

```text
2026-12-18T19:54:15.283Z | INFO     | __main__:<module>:7 - started db_host=db.local
```

Saved you some time and integration? [Star it on GitHub](https://github.com/hyperi-io/scalo-py).

Every extra is listed in [docs/extras-flags.md](docs/extras-flags.md). Each secrets backend has its own extra, so pick the one you use rather than `secrets`, which installs every cloud SDK.

## Wired together

That's the bit you'd otherwise build yourself. Config and logging are global, so nothing gets passed around. A `ServiceApp` subclass gets `run`, `version` and `config-check` commands, and you parse no arguments. `run` serves health probes, and metrics with the `metrics` extra. The deployment contract you declare beside the config writes your Dockerfile and drives the scalo-service chart that renders your Kubernetes objects.

scalo-py is the control plane: APIs, UI backends, orchestrators, CLI tools and integration glue. [scalo-rs](https://github.com/hyperi-io/scalo-rs) is the data plane half in Rust, for the hot path, with the same conventions and a different API.

Opinionated about correctness -- redacted logs, post-quantum TLS and health probes on their own port are built in, and `ServiceApp` wires them together. Unopinionated about your domain -- no web framework, no ORM.

This module exists because of this -- <https://www.youtube.com/watch?v=xE9W9Ghe4Jk> -- but for the backend. And of course, no microservices.

## Docs

The index is [docs/README.md](docs/README.md). The groups most people want first:

- Config, logging, scrubbing, metrics, health and shutdown are in [docs/core-pillars/](docs/core-pillars/).
- `ServiceApp` and the OpenAPI CLI are in [docs/api/cli.md](docs/api/cli.md), and the other modules are beside it in [docs/api/](docs/api/).
- [Health](docs/core-pillars/health.md) covers `/livez`, `/readyz` and why the observability port is kept apart from your application's.
- More on the build in the [deployment contract](docs/deployment/contract.md) and [extras](docs/extras-flags.md) pages.
- The [architecture](docs/architecture.md) page shows how the modules layer.
- [Migrating from hyperi-pylib](docs/migrating-from-hyperi-pylib.md) covers the rename to `scalo`.

## Help and contributing

How to work in this repo, the commands that check a change and what tends to bite are in [CONTRIBUTING.md](CONTRIBUTING.md). A question that is not a bug goes in a new issue.

Open bugs are listed for [this repo](https://github.com/hyperi-io/scalo-py/issues?q=is%3Aopen+is%3Aissue+type%3ABug+-label%3Abacklog+-label%3Anext-minor) and for [every repo in the suite built on scalo](https://github.com/search?type=issues&q=is%3Aopen+is%3Aissue+type%3ABug+-label%3Abacklog+-label%3Anext-minor+repo%3Ahyperi-io%2Fdfe-infra+repo%3Ahyperi-io%2Fdfe-docker+repo%3Ahyperi-io%2Fdfe-deploy+repo%3Ahyperi-io%2Fdfe-engine+repo%3Ahyperi-io%2Fdfe-loader+repo%3Ahyperi-io%2Fdfe-receiver+repo%3Ahyperi-io%2Fdfe-fetcher+repo%3Ahyperi-io%2Fdfe-archiver+repo%3Ahyperi-io%2Fdfe-transform-vrl+repo%3Ahyperi-io%2Fdfe-transform-vector+repo%3Ahyperi-io%2Fdfe-transform-elastic+repo%3Ahyperi-io%2Fdfe-ui+repo%3Ahyperi-io%2Fdfe-hyperdx+repo%3Ahyperi-io%2Fscalo-rs+repo%3Ahyperi-io%2Fscalo-py+repo%3Ahyperi-io%2Flogreducer+repo%3Ahyperi-io%2Fdfe-schemas+repo%3Ahyperi-io%2Fvector-vrl+repo%3Ahyperi-io%2Fculvert+repo%3Ahyperi-io%2Fdfe-clickhouse-rs+repo%3Ahyperi-io%2Ffactbook-rs).

Licensed under [Apache-2.0](LICENSE). Third-party attributions are in [NOTICE](NOTICE).
