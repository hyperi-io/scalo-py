# Project:   scalo
# File:      deployment/generate.py
# Purpose:   Generate deployment artefacts from DeploymentContract
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Generate Python-native deployment artefacts from a ``DeploymentContract``.

An app gives its ports, secrets and config. This module writes the rest for a
Python/uv app: the runtime-stage fragment
(``Dockerfile.runtime``, the canonical artefact), a reference uv builder
stage, an optional composed full Dockerfile, the container manifest JSON and
the Compose fragment. The Kubernetes objects come from the scalo-service
library chart, which renders the serialised contract.

Generation is Python-specific (uv venv, console-script entrypoint,
Ubuntu base with uv's Python) -- it does not produce Rust artefacts. The container
manifest JSON stays schema-compatible with scalo-rs's so CI tooling reads
either uniformly. Artefact text is built with deterministic f-strings (no
timestamps/random ids) so golden snapshots and CI drift-diffs are stable.
"""

import json
from pathlib import PurePosixPath

from scalo.deployment.addon import ADDON_ARCHES

from .contract import DeploymentContract, ImageProfile, OciLabels, PortContract, condition_holds, condition_text
from .contract_identity import ContractIdentity
from .native_deps import NativeDepsContract, sources_list_stem
from .registry import DEFAULT_UV_IMAGE

# ============================================================================
# Helpers
# ============================================================================


# Diagnostic tools installed in development images.
_DEV_TOOLS = (
    "bash",
    "strace",
    "tcpdump",
    "procps",
    "dnsutils",
    "net-tools",
    "less",
    "jq",
)

# Where uv installs Python, in both stages.
_PYTHON_DIR = "/opt/python"

_UV_SETUP = f"""\
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates \\
    && rm -rf /var/lib/apt/lists/*
# This pin picks the Python patch release and the OpenSSL compiled into it.
COPY --from={DEFAULT_UV_IMAGE} /uv /usr/local/bin/uv

"""


def _profile_label(profile: ImageProfile) -> str:
    """Map ImageProfile to its lowercase string label."""
    return "production" if profile == ImageProfile.PRODUCTION else "development"


def _protocol_suffix(port: PortContract) -> str:
    """Return ``/udp`` or ``/sctp``, or nothing for TCP, which Docker and Compose read a bare port as."""
    protocol = port.protocol.lower()
    return "" if protocol == "tcp" else f"/{protocol}"


def _expose_ports(contract: DeploymentContract) -> str:
    """Build the ``EXPOSE`` line's ports, then a comment naming each port whose listener is conditional."""
    ports = [str(contract.metrics_port)]
    ports += [f"{p.port}{_protocol_suffix(p)}" for p in contract.extra_ports if p.when is None]
    conditional = [
        f"#   {p.port}/{p.protocol.lower()} {p.name} -- when {condition_text(p.when)}\n"
        for p in contract.extra_ports
        if p.when is not None
    ]
    exposed = " ".join(ports)
    if conditional:
        exposed += "\n# Conditional listeners, not EXPOSEd -- publish explicitly when enabled:\n"
        exposed += "".join(conditional).rstrip("\n")
    return exposed


def _published_ports(contract: DeploymentContract) -> str:
    """Build the Compose ``ports`` list, with a port whose listener ``default_config`` leaves off commented out."""
    lines: list[str] = []
    for p in contract.extra_ports:
        entry = f'- "{p.port}:{p.port}{_protocol_suffix(p)}"'
        if p.when is None or condition_holds(p.when, contract.default_config):
            lines.append(f"      {entry}\n")
        else:
            lines.append(f"      # {entry}  # only when {condition_text(p.when)}; uncomment to publish\n")
    if not lines:
        return ""
    # A `ports:` key with nothing under it is null, which Compose refuses, so it is commented out with its ports.
    key = "    # ports:\n" if all(line.lstrip().startswith("#") for line in lines) else "    ports:\n"
    return key + "".join(lines)


def _label_line(key: str, value: str) -> str:
    """A ``LABEL key="value"`` line, or nothing for an empty value, so an unset field writes no label."""
    return f'LABEL {key}="{value}"\n' if value else ""


def _ip_header(labels: OciLabels) -> str:
    """The header's ``# License`` and ``# Copyright`` lines and the ``#`` closing them, each only when set."""
    lines = ""
    if labels.licenses:
        lines += f"# License:   {labels.licenses}\n"
    if labels.copyright:
        lines += f"# Copyright: {labels.copyright}\n"
    return f"{lines}#\n" if lines else ""


def _cmd_line(contract: DeploymentContract) -> str:
    """Build the ``CMD [...]`` line, or empty string when no args."""
    if not contract.entrypoint_args:
        return ""
    return f"\nCMD {json.dumps(contract.entrypoint_args, ensure_ascii=False)}"


def _addon_stages(contract: DeploymentContract) -> str:
    """Return the stages that fetch each add-on, one per architecture and one picking by ``TARGETARCH``.

    The fetch is ``ADD --checksum``, so BuildKit refuses a file whose SHA-256 differs, and an architecture with no
    pinned digest gets a stage that fails the build. Empty when the contract has no add-on.
    """
    base = contract.effective_base_image()
    out: list[str] = []
    for addon in contract.addons:
        name = addon.name
        out.append(f"# Add-on {name}: BuildKit checks each download against its pinned SHA-256.\n")
        for arch in ADDON_ARCHES:
            out.append(f"FROM {base} AS addon-{name}-{arch}\n")
            digest = addon.sha256.get(arch)
            url = addon.url_for(arch)
            if digest is not None and url is not None:
                out.append(f"ADD --checksum=sha256:{digest} {url} /download\n")
            else:
                out.append(f'RUN echo "add-on {name} pins no SHA-256 for {arch}" >&2 && exit 1\n')
        out.append(f"FROM addon-{name}-${{TARGETARCH}} AS addon-{name}\n")
        if not addon.binary_path:
            out.append(f"RUN install -D -m 0755 /download /out/bin/{name}\n\n")
            continue
        out.append("RUN mkdir /x \\\n    && tar --extract --gzip --file /download --directory /x --no-same-owner")
        out.append(f" \\\n    && install -D -m 0755 /x/{addon.binary_path} /out/bin/{name}")
        for licence in addon.licence_paths:
            out.append(f" \\\n    && install -D -m 0644 /x/{licence} /out/licences/{name}/{licence}")
        out.append("\n\n")
    return "".join(out)


def _addon_copies(contract: DeploymentContract) -> str:
    """Return the ``COPY --from`` lines that put each add-on and its licences in the image, or empty with none."""
    out: list[str] = []
    for addon in contract.addons:
        name = addon.name
        out.append(f"COPY --from=addon-{name} /out/bin/{name} /usr/local/bin/{name}\n")
        if addon.licence_paths:
            out.append(f"COPY --from=addon-{name} /out/licences/{name} /usr/share/licenses/{name}\n")
    if out:
        out.append("\n")
    return "".join(out)


def _shell_quote(value: str) -> str:
    """Single-quote ``value`` for ``sh`` as scalo-rs does: always quoted, an embedded quote closed, escaped, reopened."""
    return "'" + value.replace("'", "'\\''") + "'"


# Network tools a development image keeps for debugging.
_DEV_NETWORK_TOOLS = ("curl", "netcat-openbsd", "iputils-ping")


# Prints the fingerprint of each primary key in gpg's colon listing.
_PRIMARY_KEYS = "awk -F: '/^(pub|sub):/ { kind = $1 } /^fpr:/ && kind == \"pub\" { print $10 }'"


def _apt_key_stage(contract: DeploymentContract) -> str:
    """Return the stage that fetches and checks each APT repo's signing key, or empty with no repo.

    A stage of its own, so the fetch adds no curl or gnupg to the runtime image.
    """
    repos = contract.native_deps.apt_repos
    if not repos:
        return ""
    keyring_dirs = dict.fromkeys(str(PurePosixPath(repo.keyring).parent) for repo in repos)
    parts = [
        "# The APT repositories' signing keys. curl and gnupg stay in this stage.\n",
        f"FROM {contract.effective_base_image()} AS apt-keys\n",
        "RUN apt-get update && apt-get install -y --no-install-recommends \\\n",
        "    ca-certificates curl gnupg",
        f" \\\n    && mkdir -p {' '.join(keyring_dirs)}",
    ]
    for repo in repos:
        # Download to a file rather than piping into gpg: `sh` has no pipefail,
        # so `curl ... | gpg` discards curl's exit status and a failed fetch
        # leaves an empty keyring instead of failing the build (hadolint DL4006).
        parts.append(f" \\\n    && curl -fsSL {repo.key_url} -o /tmp/repo-key.asc")
        if repo.key_fingerprint:
            # APT trusts every key in the keyring, so its one primary key must be the pinned one.
            # The file may hold other keys, or another key with the pinned one bound as its subkey.
            # A gpg home for each repo, because an import merges a key's subkeys into the copy there.
            parts.append(
                ' \\\n    && GNUPGHOME="$(mktemp -d)" && export GNUPGHOME \\\n'
                "    && gpg --batch --import /tmp/repo-key.asc \\\n"
                f"    && gpg --batch --output {repo.keyring} --export {repo.key_fingerprint} \\\n"
                f"    && gpg --show-keys --with-colons {repo.keyring} > /tmp/repo-key.info \\\n"
                f'    && test "$({_PRIMARY_KEYS} /tmp/repo-key.info)" = "{repo.key_fingerprint}"'
            )
        else:
            parts.append(f" \\\n    && gpg --dearmor -o {repo.keyring} /tmp/repo-key.asc")
    parts.append(" \\\n    && rm -rf /var/lib/apt/lists/*\n\n")
    return "".join(parts)


def _build_apt_block(deps: NativeDepsContract, profile: ImageProfile) -> str:
    """Build the apt-get RUN block from native deps contract and image profile.

    When the contract names custom APT repos, emits the copy of each signing key
    from the ``apt-keys`` stage, the sources list entry, and the repo's packages.
    A repo with no codename takes the contract's distro release. The development
    profile adds diagnostic tools.
    """
    base_pkgs = ["ca-certificates"]
    if profile == ImageProfile.DEVELOPMENT:
        base_pkgs.extend((*_DEV_NETWORK_TOOLS, *_DEV_TOOLS))

    if deps.is_empty():
        return (
            "RUN apt-get update && apt-get install -y --no-install-recommends \\\n"
            f"    {' '.join(base_pkgs)} \\\n"
            "    && rm -rf /var/lib/apt/lists/*\n"
        )

    runtime_pkgs: list[str] = []
    for repo in deps.apt_repos:
        if not repo.install_env:
            runtime_pkgs.extend(repo.packages)
    runtime_pkgs.extend(deps.apt_packages)

    parts = [f"COPY --from=apt-keys {repo.keyring} {repo.keyring}\n" for repo in deps.apt_repos]
    parts.append("# Runtime shared libraries for dynamically-linked extensions.\n")
    parts.append("RUN apt-get update && apt-get install -y --no-install-recommends \\\n")
    parts.append(f"    {' '.join(base_pkgs)} \\\n")

    for repo in deps.apt_repos:
        parts.append(
            f'    && echo "deb [signed-by={repo.keyring}] \\\n'
            f'       {repo.url} {repo.codename or deps.distro_codename} main" \\\n'
            f"       > /etc/apt/sources.list.d/{sources_list_stem(repo)}.list \\\n"
        )

    parts.append("    && apt-get update")
    if runtime_pkgs:
        parts.append(" && apt-get install -y --no-install-recommends \\\n")
        parts.append(f"       {' '.join(runtime_pkgs)} \\\n")
    else:
        parts.append(" \\\n")
    # A repo with install-time environment gets its own install, so the variables reach its packages only.
    for repo in deps.apt_repos:
        if repo.install_env:
            env = " ".join(f"{key}={_shell_quote(value)}" for key, value in sorted(repo.install_env.items()))
            parts.append(f"    && {env} apt-get install -y --no-install-recommends \\\n")
            parts.append(f"       {' '.join(repo.packages)} \\\n")
    parts.append("    && rm -rf /var/lib/apt/lists/*\n")
    return "".join(parts)


# ============================================================================
# Dockerfile
# ============================================================================


def generate_dockerfile(
    contract: DeploymentContract,
    *,
    identity: ContractIdentity | None = None,
) -> str:
    """Generate a complete multi-stage Python Dockerfile (uv builder + venv runtime).

    Convenience/example artefact = :func:`generate_builder_stage` +
    :func:`generate_runtime_stage`. The canonical CI artefact is the runtime
    stage alone (``Dockerfile.runtime``); CI composes its own builder. This full
    Dockerfile is what the build smoke test exercises.

    When ``identity`` is provided, the Contract Identity Annotation Scheme v1
    keys are emitted in the runtime stage.

    The header carries a ``# License`` line and a ``# Copyright`` line only when
    ``oci_labels.licenses`` and ``oci_labels.copyright`` are set.
    """
    profile_label = _profile_label(contract.image_profile)

    header = (
        f"# Project:   {contract.app_name}\n"
        f"# File:      Dockerfile\n"
        f"# Purpose:   {profile_label} container image\n"
        f"#\n"
        f"{_ip_header(contract.oci_labels)}"
        f"# AUTOGENERATED -- do not edit by hand.\n"
        f"# Generated by scalo.deployment.generate_dockerfile()\n"
        f"# Schema version: {contract.schema_version}\n"
        f"# Source contract: {contract.app_name}::deployment::contract()\n"
        f"# Regenerate by calling scalo.deployment.generate_dockerfile() on that contract\n"
        f"\n"
    )

    return f"{header}{generate_builder_stage(contract)}\n{generate_runtime_stage(contract, identity=identity)}"


# ============================================================================
# Container manifest (CI-consumable JSON)
# ============================================================================


def generate_container_manifest(
    contract: DeploymentContract,
    *,
    identity: ContractIdentity | None = None,
) -> str:
    """Generate a container manifest JSON for CI consumption.

    Mirrors scalo-rs's ``generate_container_manifest``. Output is the minimal
    subset of the deployment contract that CI needs to build the container
    image -- no secrets, no K8s-specific config.

    When ``identity`` is provided, the three Contract Identity Annotation
    Scheme v1 keys are added to the ``labels`` dict. Pass ``None`` (the
    default) to preserve pre-identity output.

    scalo's own label keys sit under ``oci_labels.label_namespace``, and an
    unset vendor or licence writes no label.
    """
    binary = contract.binary()
    profile_str = _profile_label(contract.image_profile)
    title = contract.oci_labels.title or contract.app_name
    namespace = contract.oci_labels.label_namespace

    labels = {
        f"{namespace}.profile": profile_str,
        f"{namespace}.app": contract.app_name,
        f"{namespace}.metrics_port": str(contract.metrics_port),
        "org.opencontainers.image.title": title,
        "org.opencontainers.image.description": contract.oci_labels.description,
    }
    for key, value in (
        ("org.opencontainers.image.vendor", contract.oci_labels.vendor),
        ("org.opencontainers.image.licenses", contract.oci_labels.licenses),
    ):
        if value:
            labels[key] = value
    if identity is not None:
        labels.update(identity.as_labels(namespace))

    apt_repos = [
        {
            "key_url": r.key_url,
            "key_fingerprint": r.key_fingerprint,
            "keyring": r.keyring,
            "url": r.url,
            "codename": r.codename or contract.native_deps.distro_codename,
            "packages": list(r.packages),
            **({"install_env": dict(sorted(r.install_env.items()))} if r.install_env else {}),
        }
        for r in contract.native_deps.apt_repos
    ]

    expose_ports: list[int | str] = [contract.metrics_port]
    conditional_ports: list[dict[str, object]] = []
    for p in contract.extra_ports:
        if p.when is not None:
            conditional_ports.append(
                {"name": p.name, "port": p.port, "protocol": p.protocol, "when": p.when.model_dump(mode="json")}
            )
        else:
            suffix = _protocol_suffix(p)
            expose_ports.append(f"{p.port}{suffix}" if suffix else p.port)

    manifest = {
        "schema_version": "1",
        "app_name": contract.app_name,
        "binary_name": binary,
        "base_image": contract.effective_base_image(),
        "image_registry": contract.image_registry,
        "image_profile": profile_str,
        "runtime_packages": {
            "apt_repos": apt_repos,
            "apt_packages": list(contract.native_deps.apt_packages),
        },
        "expose_ports": expose_ports,
        "healthcheck": {
            "path": contract.health.liveness_path,
            "port": contract.metrics_port,
            "interval": "30s",
            "timeout": "3s",
            "start_period": "5s",
            "retries": 3,
        },
        "entrypoint": [binary],
        "cmd": list(contract.entrypoint_args),
        "user": "appuser",
        "uid": 1000,
        "labels": labels,
    }
    if conditional_ports:
        manifest["conditional_ports"] = conditional_ports

    return json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=False)


# ============================================================================
# Runtime stage fragment (for CI Dockerfile composition)
# ============================================================================


def _liveness_check(contract: DeploymentContract) -> list[str]:
    """Return the command the image and the compose fragment both check liveness with.

    bash builtins only, because a production image has no HTTP client. Any
    status but a 2xx or 3xx exits 1. The path is an argument, so the shell
    and printf never read what is in it.
    """
    port = contract.metrics_port
    script = (
        f"exec 3<>/dev/tcp/localhost/{port}"
        f" && printf 'GET %s HTTP/1.1\\r\\nHost: localhost:{port}\\r\\nConnection: close\\r\\n\\r\\n' \"$1\" >&3"
        " && read -r _ code _ <&3 && [[ $code = [23]?? ]]"
    )
    return ["bash", "-c", script, "health", contract.health.liveness_path]


def generate_runtime_stage(
    contract: DeploymentContract,
    *,
    identity: ContractIdentity | None = None,
) -> str:
    """Generate only the runtime stage of a Dockerfile as a fragment.

    The canonical artefact scalo-py owns. CI (or the app) composes the full
    Dockerfile by prepending a uv builder stage (see
    :func:`generate_builder_stage`) that produces ``/app/.venv`` and the
    Python it links to in ``/opt/python``. This stage copies both and puts the
    venv's ``bin/`` on ``PATH``.

    When ``identity`` is provided, the Contract Identity Annotation Scheme v1
    keys are emitted as ``LABEL`` directives directly after the profile
    label. Pass ``None`` (the default) to preserve pre-identity output.

    The profile and identity labels sit under ``oci_labels.label_namespace``,
    and an unset vendor or licence writes no label.
    """
    binary = contract.binary()
    apt_block = _build_apt_block(contract.native_deps, contract.image_profile)
    profile_label = _profile_label(contract.image_profile)
    title = contract.oci_labels.title or contract.app_name
    namespace = contract.oci_labels.label_namespace
    vendor = _label_line("org.opencontainers.image.vendor", contract.oci_labels.vendor)
    licenses = _label_line("org.opencontainers.image.licenses", contract.oci_labels.licenses)
    expose = _expose_ports(contract)
    cmd = _cmd_line(contract)
    identity_block = "" if identity is None else f"{identity.as_dockerfile_labels(namespace)}\n"
    healthcheck = ""
    if contract.emit_healthcheck:
        # Kubernetes ignores HEALTHCHECK (it uses the pod spec's probes);
        # Compose honours it. Contract-gated so a cluster-only image can drop
        # the dead weight.
        healthcheck = (
            f"HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \\\n"
            f"    CMD {json.dumps(_liveness_check(contract))}\n"
            f"\n"
        )

    return (
        f"{_apt_key_stage(contract)}"
        f"{_addon_stages(contract)}"
        f"# --- Runtime stage (generated by scalo deployment contract) ---\n"
        f"FROM {contract.effective_base_image()} AS runtime\n"
        f"\n"
        f"# Static OCI labels (from contract)\n"
        f'LABEL org.opencontainers.image.title="{title}"\n'
        f'LABEL org.opencontainers.image.description="{contract.oci_labels.description}"\n'
        f"{vendor}"
        f"{licenses}"
        f'LABEL {namespace}.profile="{profile_label}"\n'
        f"{identity_block}"
        f"\n"
        f"{apt_block}"
        f"# Dynamic OCI labels (injected by CI at build time)\n"
        f'ARG OCI_SOURCE=""\n'
        f'ARG OCI_REVISION=""\n'
        f'ARG OCI_VERSION=""\n'
        f'ARG OCI_CREATED=""\n'
        f'LABEL org.opencontainers.image.source="${{OCI_SOURCE}}"\n'
        f'LABEL org.opencontainers.image.revision="${{OCI_REVISION}}"\n'
        f'LABEL org.opencontainers.image.version="${{OCI_VERSION}}"\n'
        f'LABEL org.opencontainers.image.created="${{OCI_CREATED}}"\n'
        f"\n"
        f"# The virtualenv's python is a link into {_PYTHON_DIR}, so both stages hold it at one path.\n"
        f"COPY --from=builder {_PYTHON_DIR} {_PYTHON_DIR}\n"
        f"COPY --from=builder /app /app\n"
        f'ENV PATH="/app/.venv/bin:$PATH"\n'
        f"\n"
        f"{_addon_copies(contract)}"
        f"# Ubuntu's image has a user at UID 1000 already.\n"
        f"RUN if id ubuntu >/dev/null 2>&1; then userdel -r ubuntu; fi && useradd --create-home --uid 1000 appuser\n"
        f"# Numeric, so Kubernetes runAsNonRoot can verify it without reading /etc/passwd.\n"
        f"USER 1000\n"
        f"# Fails the build, not the container, when the virtualenv links to a Python this image lacks.\n"
        f"RUN python --version\n"
        f"\n"
        f"EXPOSE {expose}\n"
        f"\n"
        f"{healthcheck}"
        f'ENTRYPOINT ["{binary}"]{cmd}\n'
    )


# ============================================================================
# Builder stage (reference; composed before the runtime stage)
# ============================================================================


def generate_builder_stage(contract: DeploymentContract) -> str:
    """Generate the reference uv builder stage.

    Apps/CI compose this before :func:`generate_runtime_stage`. It builds
    ``/app/.venv`` from the locked dependencies with uv, on the Python uv
    installs in ``/opt/python``. It carries no credentials and no
    private-index configuration, so an app that installs from a private index
    adds its own build secret and uv index settings.

    The default image gets uv copied in. One the contract names in
    ``builder_image`` uses the uv it has.

    The dependency install is split in two: the manifests are copied and
    synced without the project first, so an edit under ``src/`` reuses the
    cached dependency layer. Phase 2 also copies ``README*``, ``LICENSE*``,
    ``COPYING*`` and ``NOTICE*``, because building the project reads the
    readme and ``project.license-files``. A wildcard that matches nothing is
    skipped, and a readme at another path needs the app's own ``COPY``.
    """
    uv = "" if contract.builder_image else _UV_SETUP
    return (
        f"# --- Builder stage (reference; compose before the runtime stage) ---\n"
        f"FROM {contract.effective_builder_image()} AS builder\n"
        f"\n"
        f"{uv}"
        f"WORKDIR /app\n"
        f"\n"
        f"# uv's own directory for Python is under root's home, which the runtime user can't read.\n"
        f"ENV UV_PYTHON_INSTALL_DIR={_PYTHON_DIR} UV_PYTHON_PREFERENCE=only-managed UV_LINK_MODE=copy\n"
        f"# Compile bytecode at build time rather than on first import (startup).\n"
        f"ENV UV_COMPILE_BYTECODE=1\n"
        f"RUN uv python install --no-bin {contract.python_version}\n"
        f"\n"
        f"# Phase 1: dependency manifests only, so this layer caches independently\n"
        f"# of source changes.\n"
        f"#\n"
        f"# UV_NO_BUILD is set on THIS command only, not as a stage-wide ENV:\n"
        f"# it must cover dependencies (a silent source build is invisible --\n"
        f"# green build, permanently slower service) but NOT the project, which\n"
        f"# is a local source tree with no wheel to install and would fail with\n"
        f'# "marked as --no-build but has no binary distribution". Note uv\'s\n'
        f"# naming trap: --no-build requires a wheel, --no-binary is the inverse.\n"
        f"COPY pyproject.toml uv.lock ./\n"
        f"RUN UV_NO_BUILD=1 uv sync --frozen --no-dev --no-install-project\n"
        f"\n"
        f"# Phase 2: the project itself -- only this layer rebuilds on a source edit.\n"
        f"# The build backend reads the readme and license files the metadata names.\n"
        f"COPY src/ src/\n"
        f"COPY README* LICENSE* COPYING* NOTICE* ./\n"
        f"RUN uv sync --frozen --no-dev\n"
    )


# ============================================================================
# .dockerignore
# ============================================================================


def generate_dockerignore(contract: DeploymentContract) -> str:
    """Generate a ``.dockerignore`` for the build context.

    The builder copies all of ``src/``, so a secret there is in the image unless
    this excludes it. The legacy builder also sends the whole context to the
    daemon on every build, ``.venv`` and ``.git`` included.
    """
    _ = contract  # uniform generator signature; output is contract-independent
    return (
        "# AUTOGENERATED -- do not edit by hand.\n"
        "# Generated by scalo.deployment.generate_dockerignore()\n"
        "#\n"
        "# The builder COPYs all of src/, so a file there is in the image unless\n"
        "# a line below excludes it.\n"
        "\n"
        "# VCS\n"
        ".git\n"
        ".gitignore\n"
        ".gitattributes\n"
        "\n"
        "# Local Python environments and caches\n"
        "**/.venv\n"
        "venv\n"
        "**/__pycache__\n"
        "**/*.py[cod]\n"
        "**/.mypy_cache\n"
        "**/.ruff_cache\n"
        "**/.pytest_cache\n"
        ".coverage\n"
        "coverage.xml\n"
        "htmlcov\n"
        "\n"
        "# Build outputs\n"
        "dist\n"
        "build\n"
        "*.egg-info\n"
        "\n"
        "# Secrets and local overrides -- must never reach the daemon\n"
        "# A pattern with no **/ matches at the context root only.\n"
        "**/.env\n"
        "**/.env.*\n"
        "!**/.env.example\n"
        "!**/.env.sample\n"
        "**/*.pem\n"
        "**/*.key\n"
        "\n"
        "# Editor / OS noise\n"
        ".idea\n"
        ".vscode\n"
        ".DS_Store\n"
        "\n"
        "# Docs and CI are not needed to build the wheel\n"
        "docs\n"
        "*.md\n"
        "!README*.md\n"
        "!LICENSE*.md\n"
        "!COPYING*.md\n"
        "!NOTICE*.md\n"
    )


# ============================================================================
# Docker Compose fragment
# ============================================================================


def generate_compose_fragment(contract: DeploymentContract) -> str:
    """Generate a Docker Compose service fragment from the deployment contract.

    Mirrors scalo-rs's ``generate_compose_fragment``.
    """
    parts: list[str] = []

    parts.append("# Generated by scalo deployment module\n")
    parts.append(f"services:\n  {contract.app_name}:\n")

    env_var = contract.env_prefix.replace("__", "_")
    parts.append(f"    image: {contract.image_registry}/{contract.app_name}:${{{env_var}_VERSION:-latest}}\n")

    if contract.depends_on:
        parts.append("    depends_on:\n")
        for dep in contract.depends_on:
            parts.append(f"      {dep}:\n        condition: service_healthy\n")

    # The observability port is deliberately NOT published to the host. The
    # whole point of a separate port is that operators reach it and users do
    # not; publishing it on a single-box deployment gives that away. It stays
    # reachable from inside the compose network (and from the healthcheck,
    # which runs in the container), which is where a scrape belongs.
    parts.append(f'    expose:\n      - "{contract.metrics_port}"\n')
    parts.append(_published_ports(contract))

    if contract.config_mount_path:
        parts.append("    volumes:\n")
        parts.append(f"      - ./config/{contract.config_filename()}:{contract.config_mount_path}:ro\n")

    # The image's own check. `$$` keeps compose from interpolating the shell's `$code`.
    check = json.dumps(["CMD", *_liveness_check(contract)]).replace("$", "$$")
    parts.append(f"    healthcheck:\n      test: {check}\n      interval: 10s\n      timeout: 3s\n      retries: 5\n")

    # Compose is a supported production target for small environments, and an
    # unlimited service on a single box is how one container takes the host
    # down. A memory profile sizes memory as the scalo-service chart does.
    # No reservation: Docker refuses a container whose limit is overridden below one.
    limit = "1G" if contract.memory is None else f"{contract.memory.limit_bytes()}b"
    parts.append(
        "    deploy:\n"
        "      resources:\n"
        "        limits:\n"
        f'          cpus: "${{{env_var}_CPU_LIMIT:-2}}"\n'
        f"          memory: ${{{env_var}_MEM_LIMIT:-{limit}}}\n"
    )

    if contract.entrypoint_args:
        # Appended to the image's ENTRYPOINT, which names the binary.
        args = json.dumps(contract.entrypoint_args, ensure_ascii=False).replace("$", "$$")
        parts.append(f"    command: {args}\n")

    return "".join(parts)


__all__ = [
    "generate_builder_stage",
    "generate_compose_fragment",
    "generate_container_manifest",
    "generate_dockerfile",
    "generate_dockerignore",
    "generate_runtime_stage",
]
