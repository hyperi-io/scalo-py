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

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from scalo.deployment import (
    DeploymentContract,
    HealthContract,
    generate_dockerfile,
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
    )
    (tmp_path / "Dockerfile").write_text(generate_dockerfile(contract), encoding="utf-8", newline="\n")

    # Clean docker config so the public base images pull anonymously,
    # regardless of any credential helper configured on the host.
    docker_cfg = tmp_path / "dockercfg"
    docker_cfg.mkdir()
    (docker_cfg / "config.json").write_text(docker_empty_creds_json(), encoding="utf-8", newline="\n")
    env = docker_env(docker_cfg)

    tag = "scalo-smoke-py:test"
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
        run = subprocess.run(
            ["docker", "run", "--rm", "--read-only", "--cap-drop", "ALL", "--entrypoint", binary, tag],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            env=env,
        )
        assert run.returncode == 0, f"entrypoint failed:\n{run.stdout}\n{run.stderr}"
        status, uid, python_dir, has_ca_certs = run.stdout.split()
        assert (status, uid, has_ca_certs) == ("ok", "1000", "True")
        assert python_dir.startswith("/opt/python/")
    finally:
        subprocess.run(["docker", "rmi", "-f", tag], capture_output=True, env=env)
