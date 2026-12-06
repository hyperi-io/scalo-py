# DeploymentContract

The Pydantic model an app builds once from its `Config.default()`. `validate_dockerfile` checks a committed Dockerfile against it, generators emit the image artefacts from it, and the [scalo-service](https://github.com/hyperi-io/scalo-rs/blob/main/charts/scalo-service/README.md) library chart renders the Kubernetes objects from its JSON. scalo-py parses every field scalo-rs's `scalo::deployment::contract` writes, under the same name and JSON type, and writes it back unchanged. Only scalo-py has `builder_image`, `python_version`, `emit_healthcheck` and `native_deps.distro_codename`, which scalo-rs ignores.

`tests/fixtures/contract-parity/deployment-contract.json` is a contract scalo-rs emitted with every optional field set, copied from scalo-rs's `tests/fixtures/contract-parity/`. `tests/unit/deployment/test_contract_parity.py` parses it, re-emits it and checks nothing changed, so a field scalo-rs adds fails here until scalo-py has it.

`src/scalo/deployment/data/contract.schema.json` ships in the wheel. It is scalo-rs's `charts/scalo-service/schema/deployment-contract.v4.schema.json`, the JSON Schema a chart assembler validates every contract against, copied byte for byte. `.hyperi-ci-vendor.lock` records the source repo, path, ref and sha256 of the copy. `tests/unit/deployment/test_contract_schema.py` checks the copy against the lock and validates what scalo-py emits against it. Update the copy from scalo-rs, never by hand: move `ref` in the `vendor:` block of `.hyperi-ci.yaml` and run `hyperi-ci vendor sync`.

`.github/workflows/scalo-rs-vendor.yml` does both when scalo-rs releases, and opens the PR. `tests/unit/test_vendor_freshness.py` runs in the full tier before every release and fails one whose pin predates scalo-rs's latest release.

Import surface, gated on the `[deployment]` extra. Without `pydantic` the import succeeds, and the first use of a model raises `ProviderNotAvailableError`:

```python
from scalo.deployment import (
    DeploymentContract, HealthContract, OciLabels,
    PortContract, SecretGroupContract, SecretEnvContract,
    EnabledCondition, EqualsCondition, OneOfCondition,
    WritablePath, ResourcesContract, ResourceList, SecurityContract,
    ServiceAccount, ImageProfile, DIAL_KEYWORD, DIAL_TIERS,
)
```

## Top-level fields

| Field | Type | Default | Purpose |
|---|---|---|---|
| `schema_version` | `int` | `4` (`DEFAULT_SCHEMA_VERSION`) | A reader rejects a version it does not support. The v4 schema accepts only 4 |
| `app_name` | `str` | required | Matches `Chart.yaml` `name` and the image repo segment. A Kubernetes Service name: 1 to 63 lowercase letters, digits and inner hyphens, starting with a letter. Anything else is refused at construction |
| `binary_name` | `str` | `""` | Falls back to `app_name` via `.binary()` |
| `description` | `str` | `""` | Chart description |
| `metrics_port` | `int` (1..65535) | required | Metrics + health listen port |
| `health` | `HealthContract` | factory | Probe paths -- see below |
| `env_prefix` | `str` | required | Dynaconf prefix. Env keys read as `<PREFIX>_<SECTION>__<KEY>`, one `_` after the prefix and `__` between levels |
| `metric_prefix` | `str` | required | Prometheus namespace |
| `config_mount_path` | `str` | `""` | E.g. `/etc/event-loader/config.yaml`. Empty means the app reads no config file (v4) |
| `image_registry` | `str` | required | Container registry base. A blank value is refused at construction |
| `extra_ports` | `list[PortContract]` | `[]` | HTTP / gRPC / data ports beyond metrics |
| `unbound_listen_paths` | `list[str]` | `[]`, left out when empty | `default_config` listen paths that need no port, e.g. a send-only client's bind address |
| `entrypoint_args` | `list[str]` | `[]` | Default `CMD` args |
| `secrets` | `list[SecretGroupContract]` | `[]` | K8s secret groups |
| `default_config` | `Any \| None` | `None` | Embedded `values.yaml` `config:` block |
| `depends_on` | `list[str]` | `[]` | Compose-only service deps |
| `keda` | `KedaContract \| None` | `None` | See [keda.md](keda.md) |
| `base_image` | `str` | `""` -> `python:{python_version}-slim` | Runtime base for the Dockerfile, read via `effective_base_image()` |
| `builder_image` | `str` | `""` -> uv image for `python_version` | Builder stage, read via `effective_builder_image()` |
| `python_version` | `str` | `DEFAULT_PYTHON_VERSION` (`scalo.deployment.registry`) | Drives BOTH default images |
| `native_deps` | `NativeDepsContract` | factory | See [native-deps.md](native-deps.md) |
| `image_profile` | `ImageProfile` | `PRODUCTION` | See below |
| `emit_healthcheck` | `bool` | `True` | A Dockerfile `HEALTHCHECK` on the liveness path. Kubernetes ignores it and Compose uses it, so set False for a cluster-only image. scalo-py only |
| `oci_labels` | `OciLabels` | factory | Static OCI labels and the namespace of scalo's keys -- see [`OciLabels`](#ocilabels) |
| `config_schema` | `dict \| None` | `None` | JSON Schema of the app's `Config` (v3). Dials have `x-scalo-dial` (v4) -- see [Dials](#dials) |
| `capabilities` | `list[Capability]` | `[]` | Runtime-surface catalogue (v3) |
| `writable_paths` | `list[WritablePath]` | `[]`, left out when empty | Directories the app writes, so the root filesystem stays read-only (v4) -- see [Writable paths, resources and security](#writable-paths-resources-and-security) |
| `termination_grace_seconds` | `int` (0..2^32-1) | `45` | Seconds between SIGTERM and SIGKILL (v4) |
| `resources` | `ResourcesContract` | empty, left out when empty | The app's requests and limits. Empty leaves the chart default (v4) |
| `memory` | `MemoryProfile \| None` | `None`, left out when unset | Memory the service held under the standard load. Only `generate-artefacts --memory-profile` sets it -- see [Writable paths, resources and security](#writable-paths-resources-and-security) |
| `security` | `SecurityContract` | uid/gid/fsGroup 1000, read-only root | Identity and capabilities the image runs with (v4) |
| `singleton` | `bool` | `False` | Exactly one pod: nothing autoscales it, and a new pod starts only after the old one stops (v4) |
| `service_account` | `ServiceAccount` | `OWN`, left out while `own` | `NONE` for an app that calls no Kubernetes API: the scalo-service chart creates no ServiceAccount and the pod names none (v4) |
| `hot_paths` | `list[str]` | `[]`, left out when empty | Dotted paths in the app config that reload without a pod restart, so the chart leaves them out of the config checksum. Needs `config_mount_path` |

`image_registry` has no default, and scalo-py rejects a missing or blank one when the contract is built. scalo-rs rejects it later, in `validate()`. Read an organisation-wide value from the cascade:

```python
image_registry=image_registry_from_cascade() or "registry.example.com/team"
```

`base_image` and `builder_image` both default to empty and resolve
through their accessors, so `python_version` is the single knob: bump it
and both images move together. Set either field to override (a digest
pin belongs here).

Both ends are on Debian 13 trixie. The runtime is `python:{python_version}-slim`, and the builder names `-trixie-slim`, as Astral publishes no bookworm image for Python 3.15. The rule is `glibc(runtime) >= glibc(build)` -- a binary built against older glibc runs on newer, never the reverse. If that ever inverts, the failure is `version 'GLIBC_x.yz' not found` at container exec, in the target environment rather than at build time.

### Pin a digest for anything you ship

Bare tags are fine while iterating. Anything shipped should pin a
digest, because a tag is a moving pointer -- `python:3.15-slim` is
rebuilt regularly, so the "same" contract can produce a different image
tomorrow, and a build you cannot reproduce is a build you cannot
bisect.

Both fields take a digest-suffixed reference:

```python
DeploymentContract(
    ...,
    image_registry="registry.example.com/team",
    base_image="python:3.15-slim@sha256:<digest>",
    builder_image="ghcr.io/astral-sh/uv:python3.15-trixie-slim@sha256:<digest>",
)
```

Renovate updates digest pins the same way it updates versions, so this
costs nothing ongoing. Note that pinning `base_image` opts out of the
`python_version` derivation -- pin both ends or neither, or a
`python_version` bump will move only the unpinned one.

`model_config = ConfigDict(extra="forbid")` on every nested model --
typos fail at construction, not at deploy.

## `ImageProfile`

`StrEnum` with two members. The difference is debug tooling and the tag suffix.

| Profile | Tag suffix | Adds these APT packages |
|---|---|---|
| `PRODUCTION` | none -- `:<version>`, `:latest` | none beyond base |
| `DEVELOPMENT` | `-dev` -- `:<version>-dev`, `:latest-dev` | `bash strace tcpdump procps dnsutils net-tools less jq` |

`with_dev_profile()` returns a deep-copied clone flipped to
`DEVELOPMENT`. Use it in CI matrix expansions to emit both image
variants from one contract.

## `OciLabels`

| Field | Default | Notes |
|---|---|---|
| `title` | `""` | Falls back to `app_name` in generators |
| `description` | `""` | |
| `vendor` | `""` | `org.opencontainers.image.vendor`. Empty writes no label |
| `label_namespace` | `"io.scalo"` (`DEFAULT_LABEL_NAMESPACE`) | Namespace of scalo's keys, below |
| `licenses` | `""` | `org.opencontainers.image.licenses` and the Dockerfile `# License` line. Empty writes neither |
| `copyright` | `""` | The Dockerfile `# Copyright` line. Empty writes no line |

Dynamic labels (`org.opencontainers.image.source`, `revision`, `version`, `created`) are CI-injected via `--build-arg`, and the static labels listed here come from the contract.

`vendor`, `licenses` and `copyright` name the app's distributor, licence and copyright holder. scalo names none, so an app's artefacts state the app's terms and no others.

scalo stamps a few keys beside the standard `org.opencontainers.image.*` labels, all under `label_namespace`:

| Key | Where | Value |
| --- | --- | --- |
| `<namespace>.profile` | Dockerfile, runtime stage, container manifest | `production` or `development` |
| `<namespace>.app` | container manifest | `app_name` |
| `<namespace>.metrics_port` | container manifest | `metrics_port` |
| `<namespace>.contract.version` / `.source-commit` / `.image-ref` | Dockerfile, runtime stage, container manifest, when a `ContractIdentity` is passed. `ContractIdentity.as_yaml_annotations` renders the same keys for a chart or `Application` built elsewhere | see [identity.md](identity.md) |

An app with a namespace of its choosing sets `label_namespace`, and every key above moves with it.

## `HealthContract`

| Field | Default | Purpose |
|---|---|---|
| `liveness_path` | `/livez` | Used by Dockerfile `HEALTHCHECK` and Helm `livenessProbe` |
| `readiness_path` | `/readyz` | Helm `readinessProbe` |
| `metrics_path` | `/metrics` | Prometheus scrape annotation on the pod |
| `startup_budget_seconds` | `150` | How long the scalo-service startup probe waits for the liveness path before a restart, at least 1 (v4) |

The Helm `startupProbe` points at `liveness_path`. There is no separate
startup path and no `/startupz`: Kubernetes suspends liveness until the
startup probe passes, so one path gives both a generous boot budget and a
tight liveness period without the two drifting apart.

These three paths are the whole surface. There are no aliases -- a retired
path returns 404, deliberately, because an alias that keeps answering 200
hides a probe still aimed at the old name.

## `PortContract` / `SecretGroupContract` / `SecretEnvContract`

`PortContract` -- additional container port beyond `metrics_port`.
`name` (e.g. `http`), `port` (1..65535), `protocol` (default `TCP`).
The Dockerfile `EXPOSE`, the container manifest and the Compose fragment
have each entry, and the scalo-service chart renders a `containerPort`
and a matching Service port for it.

Construction rejects a `name` Kubernetes would not take: 1 to 15 lowercase letters, digits and single inner hyphens, with at least one letter. It rejects a `protocol` other than `TCP`, `UDP` or `SCTP` in any case. It rejects a control character in a `when` condition, `bound_from` or `app_protocol`, because a generator prints each onto one line and a newline there starts an instruction of its. The refusal reads `extra_ports[<name>].<field>: <reason>`, and names the port by index until its name is valid.

Four optional fields say when the listener exists, which address it serves and how clients reach it. Each is left out of the emitted contract when unset:

| Field | Type | Meaning |
| --- | --- | --- |
| `when` | `EnabledCondition \| EqualsCondition \| OneOfCondition \| None` | The values condition under which the listener exists. None means it always listens |
| `bound_from` | `str \| None` | Dotted `default_config` path of the listen address, e.g. `grpc.listen` |
| `public` | `bool` | Clients outside the cluster connect here. The scalo-service chart puts such ports on a load balancer when the deployment asks for one (v4) |
| `app_protocol` | `str` | Written to the Service port's `appProtocol`, e.g. `kubernetes.io/h2c` so a proxy speaks HTTP/2 to a plain-text gRPC port (v4) |

The condition is tagged by `kind`, as scalo-rs's `PortCondition` serialises it. `path` is dotted and `.Values`-relative, e.g. `config.grpc.enabled`:

| Model | JSON |
| --- | --- |
| `EnabledCondition(path=...)` | `{"kind": "enabled", "path": ...}` -- true is anything but false, null, zero or empty |
| `EqualsCondition(path=..., value=...)` | `{"kind": "equals", "path": ..., "value": ...}` |
| `OneOfCondition(path=..., values=[...])` | `{"kind": "one_of", "path": ..., "values": [...]}` |

scalo-py's generators read none of the four yet: the Dockerfile `EXPOSE`, the container manifest and the Compose fragment have every port unconditionally, where scalo-rs's keep a gated port out of `EXPOSE`. The scalo-service chart renders a gated port only while its condition holds.

`SecretEnvContract` -- one env var fed from a K8s Secret:

- `env_var` -- full env-var name. For a scalo-py app it is the cascade key the app reads, `<PREFIX>_<SECTION>__<KEY>` (e.g. `EVENT_LOADER_KAFKA__PASSWORD` for `kafka.password` under prefix `EVENT_LOADER`)
- `key_name` -- the values key `secrets.<group>.keys.<key_name>` that overrides the data key
- `secret_key` -- default K8s Secret key (e.g. `kafka-password`)

`SecretGroupContract` -- a group of secrets from the same K8s Secret, one `SecretEnvContract` per variable in `env_vars`. `group_name` names the scalo-service chart's `secrets.<group>` values section, and the Secret defaults to `<fullname>-<group>`. The chart's KEDA
`TriggerAuthentication` takes its credentials from
`keda.triggerAuthentication.secretTargetRef`, not from a group -- see
[keda.md](keda.md). `optional=True` (v4) lets the app start without the group,
so a missing Secret or key leaves the variable unset. It is left out of the
emitted contract when false.

## Writable paths, resources and security

These v4 fields describe what the container needs from the pod. The
scalo-service library chart in scalo-rs renders them.

```python
DeploymentContract(
    ...,
    writable_paths=[
        WritablePath(
            name="spool",
            path="/var/lib/event-loader/spool",
            size_limit="2Gi",
            when=EnabledCondition(path="config.spool.enabled"),
        ),
        WritablePath(name="state", path="/var/lib/event-loader/state", persistent=True, size="5Gi"),
    ],
    security=SecurityContract(capabilities_add=["NET_BIND_SERVICE"]),
    singleton=True,
)
```

| Model | Field | Default | Notes |
| --- | --- | --- | --- |
| `WritablePath` | `name` | required | 1 to 50 lowercase letters, digits and inner hyphens. A persistent path's claim is `<chart name>-<name>` |
| | `path` | required | Absolute mount path, starting with `/` |
| | `size_limit` | `""` | Cap on an ephemeral path, a Kubernetes quantity. Empty is no cap |
| | `persistent` | `False` | A claim that outlives the pod instead of an `emptyDir` |
| | `size` | `"1Gi"` | The claim's requested size |
| | `when` | `None` | A port condition, read as for ports. None is always |
| `ResourcesContract` | `requests`, `limits` | empty | Each a `ResourceList` of `cpu` and `memory` quantities. Empty is unset and left out |
| `SecurityContract` | `run_as_user`, `run_as_group`, `fs_group` | `1000` | 0 to 2^32-1. uid 0 lets the process run as root |
| | `read_only_root_filesystem` | `True` | Writes go to `writable_paths` |
| | `capabilities_add` | `[]` | Upper-case Linux capability names without `CAP_`, added after every other one is dropped |

A chart always adds a scratch `/tmp` beside the declared paths.

`service_account=ServiceAccount.NONE` (`"none"` in the JSON) is for an app with no Kubernetes client and no use for a token. The scalo-service chart then creates no ServiceAccount and leaves `serviceAccountName` off the pod, so it runs as the namespace's `default` account with the token still unmounted. Construction rejects any value other than `own` or `none`.

Construction rejects what scalo-rs's `validate()` rejects here: a writable path name or path outside the rules above, a control character in a writable path's `path`, `size`, `size_limit` or `when`, two writable paths with one name or one mount path (a trailing `/` ignored), a persistent path with a blank `size`, a capability that is not an upper-case name, a `singleton` with KEDA on, a `hot_paths` entry that is not a dotted path of letters, digits, `_` and `-` segments or is listed twice, `hot_paths` with no `config_mount_path`, and KEDA on with nothing to scale on (see [keda.md](keda.md)).

`memory` holds one `bench-memory` run: `min_bytes`, `avg_bytes` and `max_bytes`, the `load` it ran under, `warmup_seconds`, `window_seconds`, `samples`, and the `reading` each sample took (`cgroup-v2`, `cgroup-v1`, `proc-status`, `working-set` or `task-info`). From scalo-rs 2.14.70 it also holds `sustained_records_per_second`, the rate the pipeline kept up, and `process_rss_bytes`, the bench process alone, which a cgroup reading can't separate. Both are left out of an older profile. The scalo-service chart requests `avg_bytes` and limits `MemoryProfile.limit_bytes()`, `max_bytes` plus 25 percent rounded up. The contract's and the deployment's `resources` still win. The compose fragment takes the same limit and reserves `avg_bytes`, where it was 1G and 256M.

The profile file is its only source. `generate-artefacts --memory-profile <file>` reads it in, and writes nothing when the app's `deployment_contract()` sets `memory` itself. scalo-rs's `bench-memory` writes the file, and scalo-py has none yet. Construction rejects a zero `min_bytes`, `window_seconds`, `samples`, `load`, `sustained_records_per_second` or `process_rss_bytes` figure, and min, average and max bytes that do not rise in that order, as scalo-rs's `validate()` does.

## Dials

A dial is a config setting an operator is expected to tune per deployment.
Mark it in the app's config model with the `x-scalo-dial` keyword
(`DIAL_KEYWORD`) through `json_schema_extra`, the way `x-scalo-secret` is set,
with `big` (most deployments tune it) or `small` (a few do). Constraints stay
plain JSON Schema:

```python
class Buffer(BaseModel):
    flush_rows: int = Field(default=20_000, ge=1, le=10_000_000, json_schema_extra={DIAL_KEYWORD: "big"})
    level: str | None = Field(default=None, json_schema_extra={DIAL_KEYWORD: "small"})
```

`config_schema_json` passes the marker through to `config_schema`. On an
`int | None` dial pydantic puts `minimum` inside `anyOf` while the marker
stays on the field. A chart assembler copies each marked node into the
chart's `values.schema.json` under `config`, so an operator gets a typed,
bounded value for each dial. `DeploymentContract` rejects an `x-scalo-dial`
other than `big` or `small` anywhere in `config_schema`.

It rejects a `$ref` that the search for dials follows and that is not local, points at nothing, or loops back through a dial. The search takes `properties`, `allOf`, `anyOf`, `oneOf` and each `$ref` once, and reads a marked node whole. A broken `$ref` anywhere else in the schema is left alone.

## Convenience accessors

- `binary()` -- effective binary name (`binary_name` or `app_name`).
- `config_filename()` -- basename of `config_mount_path`
  (e.g. `loader.yaml`).
- `config_dir()` -- parent directory (e.g. `/etc/event-loader`). Used for the
  K8s `volumeMounts.mountPath`.
- `to_json()` -- pretty-printed JSON, the `deployment-contract.json` that `generate-artefacts` writes.
- `from_json(raw)` -- inverse. Round-trips losslessly.
- `with_dev_profile()` -- deep-copied clone with development profile.

## Schema versioning

```python
DEFAULT_SCHEMA_VERSION = 4
MAX_SUPPORTED_SCHEMA_VERSION = 4
```

`schema_version` is the handshake between whatever writes a contract and
whatever reads it, and it equals scalo-rs's `CONTRACT_SCHEMA_VERSION`. The
JSON Schema copied from scalo-rs pins it to 4, so a chart assembler rejects any other
version. `DeploymentContract` itself reads a v3 contract with every v4 field at
its default, as scalo-rs's types do.

scalo-rs owns the contract's fields. A new field lands there first, with a new
parity fixture and, for a breaking change, a new schema version. scalo-py then
mirrors the field, copies the fixture and the schema, and bumps both
constants.

## Round-trip

```python
contract = DeploymentContract(
    app_name="event-loader",
    metrics_port=9090,
    env_prefix="EVENT_LOADER",
    metric_prefix="loader",
    config_mount_path="/etc/event-loader/config.yaml",
    image_registry="registry.example.com/team",
)
raw = contract.to_json()
restored = DeploymentContract.from_json(raw)
assert restored == contract
```

`exclude_none=False` so a parsed contract round-trips byte-equal to the
emitted JSON. CI uses this to diff a freshly emitted contract against
the one committed in the repo. The fields scalo-rs leaves out when unset are
left out here as well: `unbound_listen_paths`, a port's `when`, `bound_from`,
`public` and `app_protocol`, a secret group's `optional`, `writable_paths`
and a writable path's `size_limit`, `persistent` and `when`, `resources` and
its empty halves, `memory`, `security.capabilities_add`, and `native_deps.distro`,
`unresolved_base_image` and `contradicted_base_image`.

## Building a contract from your `Config`

The opinionated path: have your app's `Config.default()` build a
`DeploymentContract` rather than building artefacts ad-hoc. CI invokes
`<your-binary> generate-artefacts` to write the JSON and the image
artefacts, and a chart assembler renders the Kubernetes objects from the
same JSON -- so the same defaults flow into both the running app and the
deployment artefacts.

```python
def deployment_contract(cfg: AppConfig) -> DeploymentContract:
    return DeploymentContract(
        app_name="event-loader",
        metrics_port=cfg.metrics.port,
        env_prefix="EVENT_LOADER",
        metric_prefix="loader",
        config_mount_path=cfg.config_path,
        image_registry=image_registry_from_cascade() or "registry.example.com/team",
        secrets=[
            SecretGroupContract(
                group_name="kafka",
                env_vars=[
                    SecretEnvContract(
                        env_var="EVENT_LOADER_KAFKA__USERNAME",
                        key_name="username",
                        secret_key="kafka-username",
                    ),
                    SecretEnvContract(
                        env_var="EVENT_LOADER_KAFKA__PASSWORD",
                        key_name="password",
                        secret_key="kafka-password",
                    ),
                ],
            ),
        ],
        keda=KedaContract.from_config(cfg.keda),
        native_deps=NativeDepsContract.for_scalo_extras(
            ["kafka", "metrics", "opentelemetry", "secrets-vault"],
            base_image="python:3.15-slim",   # no extra maps to a package, see native-deps.md
        ),
    )
```
