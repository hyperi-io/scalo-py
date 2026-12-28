# scalo

Python DevOps in a package

scalo pre-integrates what an enterprise app or service at scale needs into a single package: auto-configuration, best-practice logging, telemetry, CNSA 2.0 post-quantum TLS as standard and generated deployment artefacts, all integrated and opinionated. Focus on what your app needs to do, then attach scalo for the enterprise requirements you'll be asked to meet. It still falls back to local for simple use cases and testing.

scalo-py is the control plane half. For the hot path there is a Rust sister library, [scalo-rs](https://github.com/hyperi-io/scalo-rs), with the same conventions and a different API.

## What scalo does

Config, logging, TLS and the service CLI are in the core package, and the rest are extras you install.

- Reads config in seven layers, secrets from files, OpenBao, Vault, AWS, GCP, Azure or Kubernetes.
- Writes logs that mask the secrets and PII it recognises, and gives metrics to both Prometheus and OpenTelemetry out of the box, with OTLP traces.
- Applies CNSA 2.0 post-quantum TLS as standard to every client and listener it builds.
- Gives a service `run`, `config-check` and `generate-artefacts` commands, their flags layered over the config cascade.
- Generates the Dockerfile and Helm chart input from a deployment contract you declare.
- Asks KEDA for more pods before memory runs out, and holds off while a circuit breaker is open.
- Builds a whole CLI from an OpenAPI spec alone.
- Installs and wires in only the extras you pick.

A service is one subclass:

```console
# needs Python 3.15 or later
uv add scalo
```

On an older Python, pip and uv can install an old scalo release with no warning.

```python
from scalo.cli import ServiceApp, VersionInfo
from scalo.logger import logger

class Greeter(ServiceApp):
    name = "greeter"
    env_prefix = "GREETER"

    def version_info(self) -> VersionInfo:
        return VersionInfo(self.name, "1.0.0")

    def run_service(self, config) -> None:
        logger.info("hello", target=config.get("target", "world"))

if __name__ == "__main__":
    Greeter().cli()
```

`GREETER_TARGET=team uv run python greeter.py run` logs `hello` with `target=team`, and `uv run python greeter.py config-check` validates the config without starting anything.

Saved you some time and integration? [Star it on GitHub](https://github.com/hyperi-io/scalo-py).

Each extra adds one capability:

| Extra | Adds |
|---|---|
| `api` | FastAPI conventions, listed below the table |
| `cli` | A whole CLI generated from an OpenAPI spec |
| `mcp` | MCP tools generated from a `scalo.api` app's spec |
| `http` | An httpx2 client with jittered retry |
| `metrics` | Prometheus and OpenTelemetry by default, OTLP traces |
| `opentelemetry` | The four OpenTelemetry packages of `metrics` |
| `expression` | CEL expressions |
| `kafka` | Produce, consume and schema inference |
| `deployment` | The deployment contract and its generators |
| `secrets-<backend>` | One secrets backend |
| `secrets` | Every secrets backend |

The `api` conventions are operation ids, ETag and If-Match, problem+json errors and pagination. The `mcp` tools are served on the same app. The `deployment` generators write the Dockerfile and manifest. The `<backend>` in `secrets-<backend>` is `vault`, `aws`, `gcp`, `azure` or `kubernetes`.

Pick the secrets backend you use rather than `secrets`, since the AWS, GCP and Azure backends each bring a cloud SDK.

Docs and source are at <https://github.com/hyperi-io/scalo-py>. Licensed Apache-2.0: <https://github.com/hyperi-io/scalo-py/blob/main/LICENSE>.
