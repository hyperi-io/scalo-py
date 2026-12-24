# DeploymentContract models

The models nested in `DeploymentContract`: the image profile and OCI labels, the health paths, ports and secrets, and the v4 writable paths, resources and security fields. The top-level fields, schema versioning and the round trip are in [contract.md](contract.md).

## `ImageProfile`

`StrEnum` with two members. The difference is debug tooling and the tag suffix.

| Profile | Tag suffix | APT packages |
| --- | --- | --- |
| `PRODUCTION` | none -- `:<version>`, `:latest` | none beyond base |
| `DEVELOPMENT` | `-dev` -- `:<version>-dev`, `:latest-dev` | `curl netcat-openbsd iputils-ping bash strace tcpdump procps dnsutils net-tools less jq` |

`with_dev_profile()` returns a deep-copied clone flipped to
`DEVELOPMENT`. Use it in CI matrix expansions to emit both image
variants from one contract.

## `OciLabels`

The fields, with the default of each:

- `title` -- default `""`. Falls back to `app_name` in generators.
- `description` -- default `""`
- `vendor` -- default `""`. `org.opencontainers.image.vendor`. Empty writes no label.
- `label_namespace` -- default `"io.scalo"` (`DEFAULT_LABEL_NAMESPACE`). Namespace of scalo's keys, below.
- `licenses` -- default `""`. `org.opencontainers.image.licenses` and the Dockerfile `# License` line. Empty writes neither.
- `copyright` -- default `""`. The Dockerfile `# Copyright` line. Empty writes no line.

Dynamic labels (`org.opencontainers.image.source`, `revision`, `version`, `created`) are CI-injected via `--build-arg`, and the static labels listed here come from the contract.

`vendor`, `licenses` and `copyright` name the app's distributor, licence and copyright holder. scalo names none, so an app's artefacts state the app's terms and no others.

scalo stamps a few keys beside the standard `org.opencontainers.image.*` labels, all under `label_namespace`:

The keys, where each is written and its value:

- `<namespace>.profile` -- in the Dockerfile, runtime stage, container manifest. Value: `production` or `development`
- `<namespace>.app` -- in the container manifest. Value: `app_name`
- `<namespace>.metrics_port` -- in the container manifest. Value: `metrics_port`
- `<namespace>.contract.version` / `.source-commit` / `.image-ref` -- in the Dockerfile, runtime stage, container manifest, when a `ContractIdentity` is passed. `ContractIdentity.as_yaml_annotations` renders the same keys for a chart or `Application` built elsewhere. Value: see [identity.md](identity.md)

An app with a namespace of its choosing sets `label_namespace`, and every key above moves with it.

## `HealthContract`

The fields, with the default of each:

- `liveness_path` -- default `/livez`. Used by Dockerfile `HEALTHCHECK` and Helm `livenessProbe`.
- `readiness_path` -- default `/readyz`. Helm `readinessProbe`.
- `metrics_path` -- default `/metrics`. Prometheus scrape annotation on the pod.
- `startup_budget_seconds` -- default `150`. How long the scalo-service startup probe waits for the liveness path before a restart, at least 1 (v4)

The Helm `startupProbe` points at `liveness_path`. There is no separate
startup path and no `/startupz`: Kubernetes suspends liveness until the
startup probe passes, so one path gives both a generous boot budget and a
tight liveness period without the two drifting apart.

These three paths are the whole surface. There are no aliases -- a retired
path returns 404, deliberately, because an alias that keeps answering 200
hides a probe still aimed at the old name.

## `PortContract`

`PortContract` -- additional container port beyond `metrics_port`.
`name` (e.g. `http`), `port` (1..65535), `protocol` (default `TCP`).
The Dockerfile `EXPOSE`, the container manifest and the Compose fragment
have each entry, a UDP or SCTP one as `<port>/udp` or `<port>/sctp`, and the
scalo-service chart renders a `containerPort` and a matching Service port for it.

Construction rejects a `name` Kubernetes would not take: 1 to 15 lowercase letters, digits and single inner hyphens, with at least one letter. It rejects a `protocol` other than `TCP`, `UDP` or `SCTP` in any case. It rejects a control character in a `when` condition, `bound_from` or `app_protocol`, because a generator prints each onto one line, where a newline would start a new instruction. The refusal reads `extra_ports[<name>].<field>: <reason>`, and names the port by index until its name is valid.

Four optional fields say when the listener exists, which address it serves and how clients reach it. Each is left out of the emitted contract when unset:

The fields:

- `when` -- `EnabledCondition | EqualsCondition | OneOfCondition | None`. The values condition under which the listener exists. None means it always listens.
- `bound_from` -- `str | None`. Dotted `default_config` path of the listen address, e.g. `grpc.listen`.
- `public` -- `bool`. Clients outside the cluster connect here. The scalo-service chart puts such ports on a load balancer when the deployment asks for one (v4)
- `app_protocol` -- `str`. Written to the Service port's `appProtocol`, e.g. `kubernetes.io/h2c` so a proxy speaks HTTP/2 to a plain-text gRPC port (v4)

The condition is tagged by `kind`, as scalo-rs's `PortCondition` serialises it. `path` is dotted and `.Values`-relative, e.g. `config.grpc.enabled`:

The models and the JSON each writes:

- `EnabledCondition(path=...)` -- `{"kind": "enabled", "path": ...}` -- true is anything but false, null, zero or empty
- `EqualsCondition(path=..., value=...)` -- `{"kind": "equals", "path": ..., "value": ...}`
- `OneOfCondition(path=..., values=[...])` -- `{"kind": "one_of", "path": ..., "values": [...]}`

What each artefact does with a port that has a `when`:

- the Dockerfile leaves it out of `EXPOSE` and names it in a comment under the line
- the container manifest lists it under `conditional_ports`, a key present only when there is one
- the Compose fragment publishes it when `default_config` turns its listener on, and otherwise writes it commented out
- the scalo-service chart renders it while its condition holds

The generators don't read `bound_from`, `public` or `app_protocol`.

## `SecretGroupContract` and `SecretEnvContract`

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

`WritablePath`, with the default of each field:

- `name` -- required. 1 to 50 lowercase letters, digits and inner hyphens. A persistent path's claim is `<chart name>-<name>`.
- `path` -- required. Absolute mount path starting with `/`.
- `size_limit` -- default `""`. Cap on an ephemeral path, a Kubernetes quantity. Empty is no cap.
- `persistent` -- default `False`. A claim that outlives the pod instead of an `emptyDir`.
- `size` -- default `"1Gi"`. The claim's requested size.
- `when` -- default `None`. A port condition, read as for ports. None is always.

`ResourcesContract`:

- `requests`, `limits` -- default empty. Each a `ResourceList` of `cpu` and `memory` quantities. Empty is unset and left out.

`SecurityContract`:

- `run_as_user`, `run_as_group`, `fs_group` -- default `1000`. 0 to 2^32-1. uid 0 lets the process run as root.
- `read_only_root_filesystem` -- default `True`. Writes go to `writable_paths`.
- `capabilities_add` -- default `[]`. Upper-case Linux capability names without `CAP_`, added after every other one is dropped.

A chart always adds a scratch `/tmp` beside the declared paths.

## Service account, memory and validation

`service_account=ServiceAccount.NONE` (`"none"` in the JSON) is for an app with no Kubernetes client and no use for a token. The scalo-service chart then creates no ServiceAccount and leaves `serviceAccountName` off the pod, so it runs as the namespace's `default` account with the token still unmounted. Construction rejects any value other than `own` or `none`.

Construction rejects what scalo-rs's `validate()` rejects here:

- A writable path name or path outside the rules above, a control character in a writable path's `path`, `size`, `size_limit` or `when`, two writable paths with one name or one mount path (a trailing `/` ignored), or a persistent path with a blank `size`.
- A capability that is not an upper-case name.
- A `singleton` with KEDA on, or KEDA on with nothing to scale on (see [keda.md](keda.md)).
- A `hot_paths` entry that is not a dotted path of letters, digits, `_` and `-` segments or is listed twice, and `hot_paths` with no `config_mount_path`.
- An add-on [addons.md](addons.md) refuses, or one named after the app's binary or another add-on.

`memory` holds one `bench-memory` run: `min_bytes`, `avg_bytes` and `max_bytes`, the `load` it ran under, `warmup_seconds`, `window_seconds`, `samples`, and the `reading` each sample took (`cgroup-v2`, `cgroup-v1`, `proc-status`, `working-set` or `task-info`). It also holds `sustained_records_per_second`, the rate the pipeline kept up, and `process_rss_bytes`, the bench process alone, which a cgroup reading can't separate. Both are left out of an older profile, and `src/scalo/deployment/memory_profile.py` names the scalo-rs release that added them. The scalo-service chart requests `avg_bytes` and limits `MemoryProfile.limit_bytes()`, `max_bytes` plus 25 percent rounded up. The contract's and the deployment's `resources` still win. The compose fragment takes the same limit, and 1G without a profile.

The profile file is its only source. `generate-artefacts --memory-profile <file>` reads it in, and writes nothing when the app's `deployment_contract()` sets `memory` itself. scalo-rs's `bench-memory` writes the file, and scalo-py has none yet. Construction rejects a zero `min_bytes`, `window_seconds`, `samples`, `load`, `sustained_records_per_second` or `process_rss_bytes` figure, and min, average and max bytes that do not rise in that order, as scalo-rs's `validate()` does.
