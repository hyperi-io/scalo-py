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
import re
import shutil
import subprocess
import time
import tomllib
import uuid
from collections.abc import Generator
from contextlib import contextmanager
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
# No base image has the keyring's directory.
_POSTGRES_REPO = AptRepoContract(
    key_url="https://www.postgresql.org/media/keys/ACCC4CF8.asc",
    key_fingerprint="B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8",
    keyring="/opt/pgdg/keys/pgdg.gpg",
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


_ROOT = Path(__file__).resolve().parents[2]


def _command(*args: str, cwd: Path | None = None, env: dict[str, str] | None = None, timeout: int = 60):
    return subprocess.run(
        args, cwd=cwd, env=env, timeout=timeout, capture_output=True, encoding="utf-8", errors="replace"
    )


class _Image:
    """A built image, with a docker command that reads no host credentials."""

    def __init__(self, env: dict[str, str]) -> None:
        self.tag = f"scalo-smoke-py:{uuid.uuid4().hex[:8]}"
        self.env = env

    def docker(self, *args: str) -> subprocess.CompletedProcess[str]:
        return _command("docker", *args, env=self.env)


@contextmanager
def _built(context: Path, docker_config: Path) -> Generator[_Image]:
    """Build the image in ``context`` and remove it afterwards.

    The empty docker config lets the public base images pull whatever credential helper the host has.
    """
    docker_config.mkdir()
    (docker_config / "config.json").write_text(docker_empty_creds_json(), encoding="utf-8", newline="\n")
    image = _Image(docker_env(docker_config))
    try:
        build = _command(*docker_build_cmd(image.tag), cwd=context, env=image.env, timeout=600)
        assert build.returncode == 0, f"docker build failed:\n{build.stdout}\n{build.stderr}"
        yield image
    finally:
        image.docker("rmi", "-f", image.tag)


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

    with _built(tmp_path, tmp_path / "dockercfg") as image:
        tag, docker = image.tag, image.docker
        locked_down = ("run", "--rm", "--read-only", "--cap-drop", "ALL")
        run = docker(*locked_down, "--entrypoint", binary, tag)
        assert run.returncode == 0, f"entrypoint failed:\n{run.stdout}\n{run.stderr}"
        status, uid, python_dir, has_ca_certs = run.stdout.split()
        assert (status, uid, has_ca_certs) == ("ok", "1000", "True")
        assert python_dir.startswith("/opt/python/")

        tools = docker("run", "--rm", "--entrypoint", "bash", tag, "-c", "command -v curl nc ping gpg; dpkg -s libpq5")
        assert tools.returncode == 0, tools.stderr
        assert tools.stdout.startswith("Package: libpq5\nStatus: install ok installed\n")
        assert re.search(r"^Version: .*pgdg", tools.stdout, re.MULTILINE), tools.stdout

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


# Prints what a GET of the port and path answers, from inside the container.
_ASK = """
import http.client, sys
connection = http.client.HTTPConnection("127.0.0.1", int(sys.argv[1]), timeout=5)
connection.request("GET", sys.argv[2])
print(connection.getresponse().read().decode())
"""


def test_the_greeter_examples_image_serves_as_a_pod_runs_it(tmp_path: Path) -> None:
    """The README's steps, with the scalo of this checkout in place of the published one."""
    app = tmp_path / "greeter"
    ours = shutil.ignore_patterns(".venv", "uv.lock", "Dockerfile", ".dockerignore", "docs")
    shutil.copytree(_ROOT / "examples" / "greeter", app, ignore=ours)
    wheel = _command("uv", "build", "--wheel", "--out-dir", str(app), str(_ROOT), timeout=300)
    assert wheel.returncode == 0, wheel.stderr
    [scalo] = app.glob("scalo-*.whl")
    project = app / "pyproject.toml"
    unpinned = re.sub(r"(scalo\[[\w,]+\])>=[\d.]+", r"\1", project.read_text(encoding="utf-8"))
    source = f'\n[tool.uv.sources]\nscalo = {{ path = "{scalo.name}" }}\n'
    project.write_text(unpinned + source, encoding="utf-8", newline="\n")
    cutoff = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["uv"]["exclude-newer"]
    lock = ("lock", "--exclude-newer", cutoff, "--exclude-newer-package", "grippo=P0D")
    for step in (lock, ("run", "--frozen", "greeter", "dockerfile")):
        done = _command("uv", *step, cwd=app, timeout=300)
        assert done.returncode == 0, done.stderr
    assert scalo.name in (app / "uv.lock").read_text(encoding="utf-8")
    dockerfile = app / "Dockerfile"
    manifests = "COPY pyproject.toml uv.lock "
    text = dockerfile.read_text(encoding="utf-8")
    assert manifests in text
    text = text.replace(manifests, f"{manifests}{scalo.name} ")
    # A layer in place of the mount, because a remote daemon can't see this machine's files.
    dockerfile.write_text(f"{text}\nCOPY settings.yaml /etc/greeter/settings.yaml\n", encoding="utf-8", newline="\n")
    (app / "settings.yaml").write_text("greeting: Kia-ora\n", encoding="utf-8")

    with _built(app, tmp_path / "dockercfg") as image:
        container = image.tag.replace(":", "-")

        def inspect(what: str, field: str):
            return json.loads(image.docker("inspect", "--format", f"{{{{json {field}}}}}", what).stdout)

        def ask(port: int, path: str) -> str:
            return image.docker("exec", container, "python", "-c", _ASK, str(port), path).stdout

        def logs() -> str:
            done = image.docker("logs", container)
            return done.stdout + done.stderr

        assert set(inspect(image.tag, ".Config.ExposedPorts")) == {"8080/tcp", "9090/tcp"}
        kind, *check = inspect(image.tag, ".Config.Healthcheck.Test")
        assert kind == "CMD"
        try:
            started = image.docker("run", "-d", "--name", container, "--read-only", "--cap-drop", "ALL", image.tag)
            assert started.returncode == 0, started.stderr
            deadline = time.monotonic() + 60
            while '"ready"' not in (ready := ask(9090, "/readyz")):
                assert time.monotonic() < deadline, logs()
                time.sleep(0.2)
            assert json.loads(ready) == {"status": "ready"}
            assert json.loads(ask(9090, "/livez")) == {"status": "alive"}
            assert image.docker("exec", container, *check).returncode == 0, logs()
            assert json.loads(ask(8080, "/hello/Kay")) == {"message": "Kia-ora, Kay"}
            assert re.search(r"^greetings_total(\{.*\})? 1\.0$", ask(9090, "/metrics"), re.MULTILINE)
            assert inspect(container, ".State.Running") is True
            assert image.docker("stop", container).returncode == 0
            assert inspect(container, ".State.ExitCode") == 0, logs()
        finally:
            image.docker("rm", "-f", container)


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
