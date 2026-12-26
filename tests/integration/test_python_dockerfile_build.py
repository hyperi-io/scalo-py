# Project:   scalo
# File:      tests/integration/test_python_dockerfile_build.py
# Purpose:   Docker build smoke test for generated Python Dockerfiles (issue #22)
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Build smoke test for the generated Python deployment Dockerfile.

Lays down a minimal real ``uv`` app, writes the composed Dockerfile
(``generate_dockerfile`` = uv builder + venv runtime), runs ``docker build``,
and runs the entrypoint as a pod would: UID 1000 on a read-only root.

Skipped unless docker + uv are available (release CI provides both).
"""

import json
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from scalo.deployment import (
    DEFAULT_DISTRO_CODENAME,
    AptRepoContract,
    DeploymentContract,
    HealthContract,
    NativeDepsContract,
    generate_compose_fragment,
    generate_dockerfile,
    generate_dockerignore,
)
from scalo.deployment.test_support import (
    docker_build_cmd,
    docker_empty_creds_json,
    docker_env,
    docker_unreachable_reason,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.full,
    pytest.mark.skipif(shutil.which("uv") is None, reason="requires uv"),
]


@pytest.fixture(autouse=True)
def _require_docker_daemon() -> None:
    """Ask for the daemon when the test runs, not while every xdist worker is still collecting."""
    reason = docker_unreachable_reason()
    if reason is not None:
        pytest.skip(f"requires a running docker daemon: {reason}")


# A signed repo with a release for the default base image, and one small library from it.
_POSTGRES_REPO = AptRepoContract(
    key_url="https://www.postgresql.org/media/keys/ACCC4CF8.asc",
    key_fingerprint="B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8",
    keyring="/usr/share/keyrings/pgdg.gpg",
    url="https://apt.postgresql.org/pub/repos/apt",
    codename=f"{DEFAULT_DISTRO_CODENAME}-pgdg",
    packages=["libpq5"],
)

# Serves /livez on the port until the check has read it.
_CHECKED_WHILE_SERVING = """
cd "$(mktemp -d)" && touch livez && python -m http.server 8000 &
for _ in {1..200}; do (exec 3<>/dev/tcp/localhost/8000) 2>/dev/null && break; sleep 0.1; done
"$@"
"""


def _write_minimal_uv_app(root: Path, binary: str) -> None:
    """Lay down a buildable zero-dependency uv app with a console script."""
    pkg = binary.replace("-", "_")
    pkg_dir = root / "src" / pkg
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text(
        "import os, ssl, sys\n\n\n"
        "def main() -> None:\n"
        "    print('ok', os.getuid(), sys.base_prefix, bool(os.listdir(ssl.get_default_verify_paths().capath)))\n",
        encoding="utf-8",
        newline="\n",
    )
    (root / "pyproject.toml").write_text(
        f"[project]\n"
        f'name = "{binary}"\n'
        f'version = "0.0.0"\n'
        f'requires-python = ">=3.15"\n'
        f"dependencies = []\n"
        f"\n"
        f"[project.scripts]\n"
        f'{binary} = "{pkg}:main"\n'
        f"\n"
        f"[build-system]\n"
        f'requires = ["uv_build>=0.8.0,<1"]\n'
        f'build-backend = "uv_build"\n',
        encoding="utf-8",
        newline="\n",
    )
    subprocess.run(["uv", "lock"], cwd=root, check=True, capture_output=True, text=True, encoding="utf-8")


def test_generated_python_dockerfile_builds(tmp_path: Path) -> None:
    binary = "smoke-app"
    _write_minimal_uv_app(tmp_path, binary)

    contract = DeploymentContract(
        app_name=binary,
        binary_name=binary,
        metrics_port=8000,
        health=HealthContract(),
        env_prefix="SMOKE",
        metric_prefix="smoke",
        config_mount_path="/etc/smoke/app.yaml",
        image_registry="registry.example.com",
        entrypoint_args=["run"],
        native_deps=NativeDepsContract(apt_repos=[_POSTGRES_REPO]),
    )
    (tmp_path / "Dockerfile").write_text(generate_dockerfile(contract), encoding="utf-8", newline="\n")
    (tmp_path / ".dockerignore").write_text(generate_dockerignore(contract), encoding="utf-8", newline="\n")
    names = {".env", ".env.local", ".env.example", ".env.sample", "server.key", "server.pem"}
    for name in names:
        (tmp_path / "src" / "smoke_app" / name).touch()

    # Clean docker config so the public base images pull anonymously,
    # regardless of any credential helper configured on the host.
    docker_cfg = tmp_path / "dockercfg"
    docker_cfg.mkdir()
    (docker_cfg / "config.json").write_text(docker_empty_creds_json(), encoding="utf-8", newline="\n")
    env = docker_env(docker_cfg)

    tag = f"scalo-smoke-py:{uuid.uuid4().hex[:8]}"
    build = subprocess.run(
        docker_build_cmd(tag),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        env=env,
    )
    try:
        assert build.returncode == 0, f"docker build failed:\n{build.stdout}\n{build.stderr}"

        def docker(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["docker", *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                env=env,
            )

        locked_down = ("run", "--rm", "--read-only", "--cap-drop", "ALL")
        run = docker(*locked_down, "--entrypoint", binary, tag)
        assert run.returncode == 0, f"entrypoint failed:\n{run.stdout}\n{run.stderr}"
        status, uid, python_dir, has_ca_certs = run.stdout.split()
        assert (status, uid, has_ca_certs) == ("ok", "1000", "True")
        assert python_dir.startswith("/opt/python/")

        tools = docker("run", "--rm", "--entrypoint", "bash", tag, "-c", "command -v curl nc ping gpg; dpkg -s libpq5")
        assert tools.returncode == 0, tools.stderr
        assert tools.stdout.startswith("Package: libpq5\nStatus: install ok installed\n")

        found = docker(
            "run", "--rm", "--entrypoint", "bash", tag, "-c", "shopt -s globstar dotglob; echo /app/**/smoke_app/*"
        )
        kept = names & {Path(path).name for path in found.stdout.split()}
        assert kept == {".env.example", ".env.sample"}, found.stdout

        stored = docker("inspect", "--format", "{{json .Config.Healthcheck.Test}}", tag)
        kind, *check = json.loads(stored.stdout)
        assert kind == "CMD"
        in_bash = (*locked_down, "--tmpfs", "/tmp", "--entrypoint", "bash", tag, "-c")
        served = docker(*in_bash, _CHECKED_WHILE_SERVING, "serve", *check)
        assert served.returncode == 0, served.stderr
        assert docker(*in_bash, '"$@"', "check", *check).returncode == 1
    finally:
        subprocess.run(["docker", "rmi", "-f", tag], capture_output=True, env=env)


@pytest.mark.parametrize("config_mount_path", ["", "/etc/smoke/app.yaml"])
def test_compose_reads_the_fragment_back_as_the_contract_has_it(tmp_path: Path, config_mount_path: str) -> None:
    args = ["run", "--name=$HOME", 'a "quoted" \\ word', "$$twice"]
    contract = DeploymentContract(
        app_name="smoke-app",
        metrics_port=8000,
        env_prefix="SMOKE",
        metric_prefix="smoke",
        config_mount_path=config_mount_path,
        image_registry="registry.example.com",
        entrypoint_args=args,
    )
    fragment = tmp_path / "compose.yaml"
    fragment.write_text(generate_compose_fragment(contract), encoding="utf-8", newline="\n")

    read = subprocess.run(
        ["docker", "compose", "-f", str(fragment), "config", "--format", "json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )

    assert read.returncode == 0, read.stderr
    service = json.loads(read.stdout)["services"]["smoke-app"]
    # config writes a literal $ as $$ again.
    assert [arg.replace("$$", "$") for arg in service["command"]] == args
    assert "[[ $code = [23]?? ]]" in service["healthcheck"]["test"][3].replace("$$", "$")
    mounts = [(volume["target"], volume.get("read_only")) for volume in service.get("volumes", [])]
    assert mounts == [(path, True) for path in [config_mount_path] if path]
