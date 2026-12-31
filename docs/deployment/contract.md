# DeploymentContract

The Pydantic model an app builds once from its `Config.default()`. `validate_dockerfile` checks a committed Dockerfile against it, generators emit the image artefacts from it, and the [scalo-service](https://github.com/hyperi-io/scalo-rs/blob/main/charts/scalo-service/README.md) library chart renders the Kubernetes objects from its JSON. scalo-py parses every field scalo-rs's `scalo::deployment::contract` writes, under the same name and JSON type, and writes it back unchanged. Only scalo-py has `builder_image`, `python_version`, `emit_healthcheck` and `native_deps.distro_codename`, which scalo-rs ignores.

`tests/fixtures/contract-parity/deployment-contract.json` is a contract scalo-rs emitted with every optional field set, copied from scalo-rs's `crates/scalo/tests/fixtures/contract-parity/`. `tests/unit/deployment/test_contract_parity.py` parses it, re-emits it and checks nothing changed, so a field scalo-rs adds fails here until scalo-py has it.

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

The fields, grouped by what they configure. Each line gives the field, its type and its default. `model_config = ConfigDict(extra="forbid")` is set on every nested model, so a typo fails at construction.

### Identity and naming

- `schema_version` -- `int`, default `4` (`DEFAULT_SCHEMA_VERSION`). A reader rejects a version it does not support. The v4 schema accepts only 4.
- `app_name` -- `str`, required. Matches `Chart.yaml` `name` and the image repo segment. A Kubernetes Service name: 1 to 63 lowercase letters, digits and inner hyphens, starting with a letter. Anything else is refused at construction.
- `binary_name` -- `str`, default `""`. Falls back to `app_name` via `.binary()`.
- `description` -- `str`, default `""`. Chart description.
- `env_prefix` -- `str`, required. Dynaconf prefix. Env keys read as `<PREFIX>_<SECTION>__<KEY>`, one `_` after the prefix and `__` between levels.
- `metric_prefix` -- `str`, required. Prometheus namespace.

### Ports, health and config

- `metrics_port` -- `int` (1..65535), required. Metrics + health listen port.
- `health` -- `HealthContract`, defaults to `HealthContract()`. Probe paths -- see [`HealthContract`](contract-models.md#healthcontract).
- `extra_ports` -- `list[PortContract]`, default `[]`. HTTP / gRPC / data ports beyond metrics, see [`PortContract`](contract-models.md#portcontract).
- `unbound_listen_paths` -- `list[str]`, default `[]`, left out when empty. `default_config` listen paths that need no port, e.g. a send-only client's bind address.
- `config_mount_path` -- `str`, default `""`. E.g. `/etc/event-loader/config.yaml`. Empty means the app reads no config file (v4)
- `default_config` -- `Any | None`, default `None`. Embedded `values.yaml` `config:` block.
- `hot_paths` -- `list[str]`, default `[]`, left out when empty. Dotted paths in the app config that reload without a pod restart, so the chart leaves them out of the config checksum. Needs `config_mount_path`.
- `config_schema` -- `dict | None`, default `None`. JSON Schema of the app's `Config` (v3). Dials have `x-scalo-dial` (v4) -- see [Dials](#dials). `config_schema_json` marks secrets with `x-scalo-secret`. A secret's `default`, on its own subschema and inside every ancestor's `default` object, is `""` (each string in it, for a list). A field is secret when its subschema, through `$ref`, `anyOf` or `items`, carries `x-scalo-secret`. No default carries the redaction mask or the value.

### Secrets and dependencies

- `secrets` -- `list[SecretGroupContract]`, default `[]`. K8s secret groups, see [`SecretGroupContract`](contract-models.md#secretgroupcontract-and-secretenvcontract).
- `depends_on` -- `list[str]`, default `[]`. Compose-only service deps.
- `keda` -- `KedaContract | None`, default `None`. See [keda.md](keda.md)
- `native_deps` -- `NativeDepsContract`, defaults to `NativeDepsContract()`. See [native-deps.md](native-deps.md)
- `capabilities` -- `list[Capability]`, default `[]`. Runtime-surface catalogue (v3)

## Image fields

The image fields and the registry, base and builder images they resolve:

- `image_registry` -- `str`, required. Container registry base. A blank value is refused at construction.
- `base_image` -- `str`, default `""` -> `DEFAULT_BASE_IMAGE` (`ubuntu:26.04`, pinned by digest). Runtime base for the Dockerfile, read via `effective_base_image()`. It needs no Python.
- `builder_image` -- `str`, default `""` -> `DEFAULT_BUILDER_IMAGE`, the same image with uv copied in. Builder stage, read via `effective_builder_image()`. An image named here needs uv and CA certificates in it.
- `python_version` -- `str`, default `DEFAULT_PYTHON_VERSION` (`scalo.deployment.registry`). The Python the builder stage installs with uv, whatever the images are.
- `image_profile` -- `ImageProfile`, default `PRODUCTION`. See [`ImageProfile`](contract-models.md#imageprofile).
- `emit_healthcheck` -- `bool`, default `True`. A Dockerfile `HEALTHCHECK` on the liveness path. Kubernetes ignores it and Compose uses it, so set False for a cluster-only image. scalo-py only.
- `oci_labels` -- `OciLabels`, defaults to `OciLabels()`. Static OCI labels and the namespace of scalo's keys -- see [`OciLabels`](contract-models.md#ocilabels)
- `entrypoint_args` -- `list[str]`, default `[]`. Default `CMD` args.
- `addons` -- `list[AddonBinary]`, default `[]`, left out when empty. Binaries the image downloads at build time, each pinned to a SHA-256 per architecture -- see [addons.md](addons.md)

`image_registry` has no default, and scalo-py rejects a missing or blank one when the contract is built. scalo-rs rejects it later, in `validate()`. Read an organisation-wide value from the cascade:

```python
image_registry=image_registry_from_cascade() or "registry.example.com/team"
```

Python comes from uv, not from the image. The builder stage installs `python_version` in `/opt/python`, and the runtime stage copies that directory to the same path, because the virtualenv's `python` is a link into it.

uv's version picks the Python patch release and the OpenSSL compiled into it, so `apt upgrade` patches neither. The default builder stage copies uv from `DEFAULT_UV_IMAGE`, pinned by tag and digest, and a newer scalo brings a newer uv. A `builder_image` you name uses its own uv.

Both stages are on one Ubuntu release. The rule is `glibc(runtime) >= glibc(build)` -- a binary built against older glibc runs on newer. Break it by overriding one stage and the container fails at start with `version 'GLIBC_x.yz' not found`.

### Pin a digest for anything you ship

Bare tags are fine while iterating. Anything shipped should pin a digest, because a tag is a moving pointer. `ubuntu:26.04` is rebuilt regularly, so an unpinned contract can produce a different image tomorrow. A build you cannot reproduce is a build you cannot bisect.

The defaults have a digest already, which a newer scalo moves. Both fields take a digest-suffixed reference. The builder here is an image of your own with uv in it:

```python
DeploymentContract(
    ...,
    image_registry="registry.example.com/team",
    base_image="ubuntu:26.04@sha256:<digest>",
    builder_image="registry.example.com/team/uv-builder:1.4.0@sha256:<digest>",
)
```

Renovate updates digest pins the same way it updates versions, so this
costs nothing ongoing. `python_version` applies whether the images are pinned or not.

## Pod fields

The fields that describe how the pod runs the image:

- `writable_paths` -- `list[WritablePath]`, default `[]`, left out when empty. Directories the app writes, so the root filesystem stays read-only (v4) -- see [Writable paths, resources and security](contract-models.md#writable-paths-resources-and-security)
- `termination_grace_seconds` -- `int` (0..2^32-1), default `45`. Seconds between SIGTERM and SIGKILL (v4)
- `resources` -- `ResourcesContract`, default empty, left out when empty. The app's requests and limits. Empty leaves the chart default (v4). See [Writable paths, resources and security](contract-models.md#writable-paths-resources-and-security)
- `memory` -- `MemoryProfile | None`, default `None`, left out when unset. Memory the service held under the standard load. Only `generate-artefacts --memory-profile` sets it -- see [Service account, memory and validation](contract-models.md#service-account-memory-and-validation)
- `security` -- `SecurityContract`, default uid/gid/fsGroup 1000, read-only root. Identity and capabilities the image runs with (v4). See [Writable paths, resources and security](contract-models.md#writable-paths-resources-and-security)
- `singleton` -- `bool`, default `False`. Exactly one pod: nothing autoscales it, and a new pod starts only after the old one stops (v4)
- `service_account` -- `ServiceAccount`, default `OWN`, left out while `own`. `NONE` for an app that calls no Kubernetes API: the scalo-service chart creates no ServiceAccount and the pod names none (v4). See [Service account, memory and validation](contract-models.md#service-account-memory-and-validation)
- `openssl_conf` -- `str`, default `""`, always emitted. The file `OPENSSL_CONF` names in the pod, and empty sets none. It is always emitted because the scalo-service chart points `OPENSSL_CONF` at `/tmp/scalo-openssl.cnf` when the key is missing. It must be empty or an absolute path with no space, quote, `$` or `\`, because it is written into a Dockerfile ENV line.

## Dials

A dial is a config setting an operator tunes per deployment.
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
the one committed in the repo. Fields that scalo-rs leaves out when unset are left out here too. At the top level they are `unbound_listen_paths`, `hot_paths`, `writable_paths`, `resources` with its empty halves, `memory`, `service_account` while it is `own`, and `addons`. Inside nested models they are a port's `when`, `bound_from`, `public` and `app_protocol`, a secret group's `optional`, a writable path's `size_limit`, `persistent` and `when`, `security.capabilities_add`, and `native_deps.distro`, `unresolved_base_image` and `contradicted_base_image`.

## Building a contract from your `Config`

Build a `DeploymentContract` from your app's `Config.default()` rather than building artefacts ad hoc. CI runs `<your-binary> generate-artefacts` to write the JSON and the image artefacts, and a chart assembler renders the Kubernetes objects from the same JSON. The running app and its deployment artefacts then share one set of defaults.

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
            base_image=DEFAULT_BASE_IMAGE,   # no extra maps to a package, see native-deps.md
        ),
    )
```
