# Artefact generators

These generators turn a `DeploymentContract` into the files CI builds and ships the image from. Every generator builds its output with Python f-strings. The identity labels match scalo-rs's byte for byte, which `tests/fixtures/contract-parity/v1-output.txt` pins, but the Dockerfiles differ because each library builds its language.

```python
from scalo.deployment import (
    generate_dockerfile,
    generate_builder_stage,
    generate_runtime_stage,
    generate_dockerignore,
    generate_container_manifest,
    generate_compose_fragment,
    generate_argocd_app_project,
    AppProjectContract, AppProjectDestination,
    WAVE_APPS, WAVE_CRDS, WAVE_OPERATORS, WAVE_POST, WAVE_TOPICS,
)
```

scalo-py writes no Helm chart. The Kubernetes objects come from the
scalo-service library chart -- see [Kubernetes objects](#kubernetes-objects).

Every generator that emits a Dockerfile or the container manifest takes an opt-in `identity: ContractIdentity | None = None` keyword argument. See [identity.md](identity.md) for the wiring.

## At-a-glance

The generators, what each outputs, who consumes it and whether it takes an identity:

| Function | Output | Consumer | Identity-aware |
| --- | --- | --- | --- |
| `generate_dockerfile` | one-shot `Dockerfile` (string) | dev / local build | yes |
| `generate_builder_stage` | uv builder stage (string) | CI multi-stage compose | no |
| `generate_runtime_stage` | runtime stage fragment (string) | CI multi-stage compose | yes |
| `generate_dockerignore` | `.dockerignore` (string) | docker build context | no |
| `generate_container_manifest` | manifest JSON (string) | hyperi-ci build planner | yes |
| `generate_compose_fragment` | `services:` block (string) | local `docker-compose.yml` | no |
| `generate_argocd_app_project` | `AppProject` CR (string) | bootstrap repo | no |

The Dockerfile, builder and runtime stages, `.dockerignore` and container manifest generators are in [artefacts-image.md](artefacts-image.md).

## `generate_compose_fragment`

A `services:\n  <app_name>:\n ...` snippet suitable for inlining into a local `docker-compose.yml`. It uses the image registry plus a `${<ENV>_VERSION:-latest}` interpolation so a developer pins a version with one env var. `depends_on` becomes `condition: service_healthy` deps. The Compose healthcheck is tighter than the Dockerfile's (10s interval, 5 retries) because compose deps wait on it.

The limits are 2 CPUs and 1G, or the memory profile's limit, and `<ENV>_CPU_LIMIT` and `<ENV>_MEM_LIMIT` override them. `metrics_port` is reachable inside the compose network and is not published to the host.

It has no identity labels.

## Kubernetes objects

The [scalo-service](https://github.com/hyperi-io/scalo-rs/blob/main/charts/scalo-service/README.md)
library chart in scalo-rs renders them from `deployment-contract.json`:
the Deployment, Services, ConfigMaps, ServiceAccount, claims, disruption
budget, KEDA ScaledObject and TriggerAuthentication, fallback HPA and
NetworkPolicy. Its README lists what each contract field and value
renders, and how to assemble the thin chart a service ships.

`generate-artefacts` writes the contract (see [../api/cli.md](../api/cli.md)), and a chart assembler turns it into that thin chart. To preview a service's chart locally, run `hyperi-ci chart assemble --image <repo>:<tag>@sha256:<digest>`, then `helm dependency build` and `helm template` on the directory it prints.

## `AppProjectContract` + `generate_argocd_app_project`

A separate generator for the per-team `AppProject` CR. Each consumer Application references the project in its `spec.project` field, and the project restricts which `sourceRepos`, `destinations` and resource kinds it may use.

```python
@dataclass
class AppProjectContract:
    name: str = ""
    argocd_namespace: str = "argocd"
    description: str = ""
    source_repos: list[str] = field(default_factory=lambda: ["*"])
    destinations: list[AppProjectDestination] = field(
        default_factory=lambda: [
            AppProjectDestination(server="https://kubernetes.default.svc", namespace="*")
        ]
    )
    cluster_resource_allow: list[str] = field(default_factory=lambda: ["*:*"])
    namespace_resource_allow: list[str] = field(default_factory=lambda: ["*:*"])
```

`AppProjectDestination(server, namespace)`. Resource entries are `"<group>:<kind>"` (e.g. `"kafka.strimzi.io:KafkaTopic"`), and `"*:*"` means unrestricted. The YAML has no identity stamp, because a project is not one contract's artefact.

## Sync-wave constants

Lower wave runs first. The gaps leave room for custom waves between the bands.

| Constant | Value | Use for |
| --- | --- | --- |
| `WAVE_OPERATORS` | `-20` | Operators (Strimzi, ESO) whose CRDs others need |
| `WAVE_CRDS` | `-10` | Standalone CRDs that aren't operator-shipped |
| `WAVE_TOPICS` | `-5` | KafkaTopic, KafkaUser, cross-app topology |
| `WAVE_APPS` | `0` | Application services -- the default |
| `WAVE_POST` | `10` | Smoke tests, webhook registrations, alerts |

Values mirror scalo-rs's `scalo::deployment::waves` numerically.

## Identity opt-in

The generators that take `identity` default it to `None`. Pass `ContractIdentity.detect(image_ref=...)`, or a constructed instance, to stamp the three `io.scalo.contract.*` keys. See [identity.md](identity.md).

## Errors

The generators here return strings, so none of them raises a file error. The deployment error types mirror scalo-rs's `DeploymentError`, and all subclass `DeploymentError`:

- `CreateDirError(path, source)`, `WriteFileError(path, source)`, `ReadFileError(path, source)`, `NotFoundError(path)` (in `scalo.deployment.errors`, where `source` is an `Exception`) -- available to code that writes or reads artefact files. `emit_config_artifacts` raises `DeploymentError`, and `validate_dockerfile` lets a raw `OSError` through
- `IdentityError` -- a `ContractIdentity` field failed validation

`ContractMismatch` is not an exception: it is one drift finding in the lists `validate_dockerfile` and `validate_base_image` return.

Catch `DeploymentError` for the broad case, or a subclass for one failure.
