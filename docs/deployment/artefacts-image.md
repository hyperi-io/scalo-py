# Image artefact generators

The generators for the image itself: `generate_dockerfile`, the builder and runtime stages, `generate_dockerignore` and `generate_container_manifest`. The Compose fragment, the Kubernetes objects, the AppProject, sync waves, identity opt-in and errors are in [artefacts.md](artefacts.md).

## `generate_dockerfile`

One-shot Dockerfile for local development and standalone container
builds -- the convenience composition of `generate_builder_stage` +
`generate_runtime_stage`, so it is multi-stage. The build toolchain
stays in the builder stage, and the runtime stage copies `/opt/python` and `/app` (including `.venv`) forward.

A `# License` and a `# Copyright` header line appear only when `oci_labels.licenses` and `oci_labels.copyright` are set.

The runtime stage writes `LABEL io.scalo.profile=...` under `oci_labels.label_namespace`, the APT block (see [native-deps.md](native-deps.md)), and an `appuser` (uid 1000) created with `useradd` and selected with `USER 1000`. Ubuntu's image has an `ubuntu` user at uid 1000, which the stage removes first. It exposes the metrics port and every `extra_ports` entry with no `when`, and lists the rest in a comment. Unless `emit_healthcheck` is off it adds an inline `HEALTHCHECK` on `health.liveness_path`. Each `addons` entry adds fetch stages ahead of it and copies its binary and licences in before `useradd` (see [addons.md](addons.md)).

`ENTRYPOINT` is `["<binary>"]`, and `entrypoint_args` becomes the trailing `CMD [...]` line when non-empty. Both are exec-form, so PID 1 receives `SIGTERM`.

## `generate_builder_stage`

The reference uv builder, emitted as `FROM <builder_image> AS builder`. On the default image it installs CA certificates and copies uv from `DEFAULT_UV_IMAGE`. A `builder_image` you name uses the uv it has.

It installs the contract's `python_version` with `uv python install` in `/opt/python`, with `UV_PYTHON_PREFERENCE=only-managed` so the virtualenv never links to a Python the runtime image lacks. It sets `UV_COMPILE_BYTECODE=1` so bytecode compiles at build time instead of on first import. It then installs in two phases, with `UV_NO_BUILD=1` on the dependency phase only, so no dependency is silently compiled from source while the project itself still installs:

```dockerfile
COPY pyproject.toml uv.lock ./
RUN UV_NO_BUILD=1 uv sync --frozen --no-dev --no-install-project
COPY src/ src/
COPY README* LICENSE* COPYING* NOTICE* ./
RUN uv sync --frozen --no-dev
```

The split makes the dependency layer cache: with `COPY src/` before a single sync, any one-character source edit reinstalls the entire dependency graph. Building the project reads the readme and the `project.license-files` the metadata names, so phase 2 copies `README*`, `LICENSE*`, `COPYING*` and `NOTICE*` from the build context root. A wildcard that matches nothing is skipped, and a readme at another path (such as `docs/pypi.md`) needs the app's own `COPY` before the sync.

It has **no credentials** and no private-index support: it emits no `ARG`, no `--mount=type=secret` and no uv index settings, so a `--build-arg` reaches nothing. An app with a private index writes its own builder stage that takes the credential as a build secret.

## `generate_runtime_stage`

The runtime stage alone, as a fragment that starts with `FROM <base_image> AS runtime`, after the stages for APT keys and add-ons where the contract has any. This is the artefact CI uses (`Dockerfile.runtime`): CI composes the full Dockerfile by prepending its builder stage that produces `/app/.venv` and `/opt/python`. A builder stage of your own needs these lines before its `uv sync`:

```dockerfile
ENV UV_PYTHON_INSTALL_DIR=/opt/python UV_PYTHON_PREFERENCE=only-managed UV_LINK_MODE=copy
RUN uv python install --no-bin 3.15
```

The fragment emits the `org.opencontainers.image.*` static labels (`vendor` and `licenses` only when the contract sets them) and the four `ARG`-fed dynamic labels, with the build args `OCI_SOURCE`, `OCI_REVISION`, `OCI_VERSION` and `OCI_CREATED` (each defaults to empty) that CI sets via `--build-arg`. It then copies Python and the uv-built virtualenv forward and puts the virtualenv on `PATH`:

```dockerfile
COPY --from=builder /opt/python /opt/python
COPY --from=builder /app /app
ENV PATH="/app/.venv/bin:$PATH"
```

The stage runs `python --version` as uid 1000 last, so a virtualenv linked to a Python the image lacks fails the build.

The copy lands before `useradd`, so `/app` (and the venv in it) stays root-owned and `appuser` gets read-only access. An app that expects to write under `/app` needs a `--chown` or its writable path.

The apt packages it installs have no version pins, so hadolint's DL3008 is off in `.hadolint.yaml`. Ubuntu drops superseded package versions from its archive, so a pinned build fails once a package is replaced, and a pin holds the image on a version with a known CVE. A digest-pinned base image holds the base layers fixed, but a reproducible build also needs the lock file (`uv sync --frozen`), a pinned uv (the default builder stage's is) and fixed timestamps (bytecode compile and `OCI_CREATED`). hadolint's DL3022 is off as well, because the runtime stage is linted alone and can't see the `builder` alias the builder stage defines, which CI joins to it.

A `HEALTHCHECK` is emitted by default. Kubernetes ignores it (it uses the pod spec's probes) but Compose honours it, so set `emit_healthcheck=False` for an image that only ever runs in a cluster. The check uses bash builtins, and any 2xx or 3xx status is healthy.

scalo installs no `curl`, `netcat` or `ping` in a production image, but the base image or `apt_packages` can add one. An APT repo's key is fetched in a stage of its own, so the fetch adds no `curl` or `gnupg`. Debug a running container from another one on its network or build with `ImageProfile.DEVELOPMENT`, which has the tools.

## `generate_dockerignore`

Returns a `.dockerignore` string for the build context. The builder copies named paths rather than `COPY . .`, so a stray file outside them can't land in an image layer. It copies all of `src/`, so a file there is in the image unless this file excludes it. The legacy builder sends the whole context to the daemon on every build, `.venv` and `.git` included. BuildKit sends what a `COPY` reads. The file excludes `.git`, local virtualenvs and caches, build outputs, editor files, `docs` and `*.md` (but `README*.md`, `LICENSE*.md`, `COPYING*.md` and `NOTICE*.md`), and the secret files `.env`, `.env.*` (but `.env.example` and `.env.sample`), `*.pem` and `*.key` in any directory. A secret in `src/` under any other name is in the image.

`generate-artefacts` writes the file to its output directory (`docs` by default). Copy it to the root of the build context, where Docker reads it. To ship a certificate as package data, copy the file beside the Dockerfile under that file's name plus `.dockerignore`, such as `Dockerfile.dockerignore`, and add `!src/my_app/certs/ca.pem` at its end. BuildKit reads that copy instead.

## `generate_container_manifest`

A JSON document hyperi-ci reads to plan the build. It holds the subset of the contract CI needs: no secrets, no K8s probes. Its `schema_version` is independent of the parent contract's. The keys:

```json
{
  "schema_version": "1",
  "app_name": "...",
  "binary_name": "...",
  "base_image": "ubuntu:26.04@sha256:...",
  "image_registry": "registry.example.com/team",
  "image_profile": "production",
  "runtime_packages": { "apt_repos": [...], "apt_packages": [...] },
  "expose_ports": [9090, 8080],
  "healthcheck": { "path": "/livez", "port": 9090, "interval": "30s", ... },
  "entrypoint": ["..."],
  "cmd": [...],
  "user": "appuser",
  "uid": 1000,
  "labels": { "io.scalo.profile": "...", "io.scalo.app": "...", "io.scalo.metrics_port": "...", "org.opencontainers.image.*": "...", ... }
}
```

The `io.scalo.*` keys follow `oci_labels.label_namespace`, and the `vendor` and `licenses` labels appear only when the contract sets them. When `identity` is passed the three Contract Identity Annotation Scheme v1 keys (`io.scalo.contract.version`, `.source-commit`, `.image-ref`) land in the `labels` dict.
