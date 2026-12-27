# Project:   scalo
# File:      tests/unit/deployment/test_container_standard.py
# Purpose:   Container-standard conformance for the generated artefacts
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Conformance tests for the HyperI container standard (scalo-py#4).

Package names that exist in the target suite, a cached dependency layer, a
pinned builder image, one default base image, the health check and the ignore file.
"""

import http.server
import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
import yaml

from scalo.deployment import (
    DEFAULT_BASE_IMAGE,
    DEFAULT_BUILDER_IMAGE,
    DEFAULT_DISTRO_CODENAME,
    DEFAULT_UV_IMAGE,
    AptRepoContract,
    DeploymentContract,
    HealthContract,
    ImageProfile,
    NativeDepsContract,
    generate_builder_stage,
    generate_compose_fragment,
    generate_dockerignore,
    generate_runtime_stage,
    libgit2_runtime_package,
    validate_base_image,
)

from .support import VENDOR_FINGERPRINT, deps_with_repo, py_contract

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "deployment"

# two-keys.asc holds all three, other-key.asc the second alone.
_PINNED_FINGERPRINT = "8E9182F4256BED5CBEC62D21CEABA32127480BF8"
_OTHER_FINGERPRINT = "B05685C8DB1AF67EBA5DA2EA58D1135B1E104FBD"
_SUBKEY_FINGERPRINT = "30706322627DF5AFEA3A4DAA54F29AF3F43509EF"

# Packages that do NOT exist in a given suite. Soname-versioned libraries are
# the case where Debian's `Provides:` aliasing does not save you, so a wrong
# name here is an outright build failure (`Unable to locate package`).
ABSENT_FROM_SUITE = {
    "trixie": {"libgit2-1.7"},
    "bookworm": {"libgit2-1.7", "libgit2-1.9"},
    "jammy": {"libgit2-1.7"},
    "focal": {"libgit2-1.7"},
}

LIBGIT2_BY_SUITE = {
    "resolute": "libgit2-1.9",
    "trixie": "libgit2-1.9",
    "bookworm": "libgit2-1.5",
    "noble": "libgit2-1.7",
    "jammy": "libgit2-1.1",
    "focal": "libgit2-28",
}


class TestLibgit2SuiteResolution:
    """Each release carries a different libgit2 soname package, and none aliases another."""

    @pytest.mark.parametrize(("codename", "package"), sorted(LIBGIT2_BY_SUITE.items()))
    def test_each_suite_gets_its_own_package(self, codename: str, package: str):
        assert libgit2_runtime_package(codename) == package

    @pytest.mark.parametrize("codename", ["", "sid", "stable", "Trixie", "24.04"])
    def test_unknown_suite_is_rejected(self, codename: str):
        with pytest.raises(ValueError, match="No libgit2 package is known"):
            libgit2_runtime_package(codename)

    def test_default_codename_is_the_default_image_s_release(self):
        assert re.fullmatch(r"ubuntu:26\.04@sha256:[0-9a-f]{64}", DEFAULT_BASE_IMAGE)
        assert DEFAULT_DISTRO_CODENAME == "resolute"

    def test_git_feature_emits_the_default_release_s_package(self):
        deps = NativeDepsContract.for_scalo_features(["directory-config-git"], DEFAULT_BASE_IMAGE)
        assert "libgit2-1.9" in deps.apt_packages
        assert "libgit2-1.7" not in deps.apt_packages

    def test_explicit_codename_overrides(self):
        deps = NativeDepsContract.for_scalo_features(
            ["directory-config-git"],
            "python:3.12-slim",
            distro_codename="bookworm",
        )
        assert deps.apt_packages == ["libgit2-1.5"]
        assert deps.distro_codename == "bookworm"

    def test_codename_is_not_sniffed_from_base_image(self):
        # The regression this guards: deriving the suite by substring-matching
        # the base image breaks on debian:13-slim / stable-slim / digest pins.
        for base in ("debian:13-slim", "debian:stable-slim", "python:3.12-slim@sha256:abc"):
            deps = NativeDepsContract.for_scalo_features(["directory-config-git"], base)
            assert "libgit2-1.9" in deps.apt_packages, base


class TestNoPackageAbsentFromTargetSuite:
    """No emitted apt package may be absent from the target suite."""

    @pytest.mark.parametrize("codename", sorted(ABSENT_FROM_SUITE))
    def test_scalo_rs_features_emit_nothing_absent_from_suite(self, codename: str):
        features = [
            "directory-config-git",
            "transport-kafka",
            "spool",
            "tiered-sink",
            "http",
            "secrets-vault",
            "config-postgres",
            "otel",
        ]
        deps = NativeDepsContract.for_scalo_features(features, DEFAULT_BASE_IMAGE, distro_codename=codename)
        emitted = set(deps.apt_packages)
        for repo in deps.apt_repos:
            emitted.update(repo.packages)
        assert not (emitted & ABSENT_FROM_SUITE[codename]), (
            f"emitted a package absent from {codename}: {emitted & ABSENT_FROM_SUITE[codename]}"
        )

    @pytest.mark.parametrize("codename", sorted(ABSENT_FROM_SUITE))
    def test_scalo_py_extras_emit_nothing_absent_from_suite(self, codename: str):
        deps = NativeDepsContract.for_scalo_extras(
            ["kafka", "opentelemetry", "http", "secrets-vault"],
            DEFAULT_BASE_IMAGE,
            distro_codename=codename,
        )
        emitted = set(deps.apt_packages)
        for repo in deps.apt_repos:
            emitted.update(repo.packages)
        assert not (emitted & ABSENT_FROM_SUITE[codename])


class TestBuilderStageLayerCache:
    """The builder stage must not defeat its own layer cache."""

    def test_project_source_is_copied_after_the_dependency_sync(self):
        text = generate_builder_stage(py_contract())
        first_sync = text.index("uv sync --frozen --no-dev --no-install-project")
        copy_src = text.index("COPY src/ src/")
        assert first_sync < copy_src, (
            "COPY src/ must come AFTER the dependency-only sync, or any source "
            "edit invalidates the whole dependency layer"
        )

    def test_two_phase_sync(self):
        text = generate_builder_stage(py_contract())
        # Phase 1 installs deps without the project; phase 2 installs the project.
        assert "uv sync --frozen --no-dev --no-install-project" in text
        assert text.rstrip().endswith("RUN uv sync --frozen --no-dev")

    def test_manifests_copied_before_first_sync(self):
        text = generate_builder_stage(py_contract())
        assert text.index("COPY pyproject.toml uv.lock ./") < text.index("uv sync")


class TestBuilderStageUvPosture:
    """Never source-build a DEPENDENCY; bytecode at build time."""

    def test_no_build_covers_the_dependency_phase(self):
        text = generate_builder_stage(py_contract())
        assert "RUN UV_NO_BUILD=1 uv sync --frozen --no-dev --no-install-project" in text

    def test_no_build_is_not_stage_wide(self):
        # Stage-wide it would block building the project, a source tree with no wheel.
        text = generate_builder_stage(py_contract())
        assert "ENV UV_NO_BUILD" not in text

    def test_project_phase_has_no_build_restriction(self):
        text = generate_builder_stage(py_contract())
        project_phase = text.split("COPY src/ src/", 1)[1]
        assert "UV_NO_BUILD" not in project_phase

    def test_compile_bytecode_is_set(self):
        assert "ENV UV_COMPILE_BYTECODE=1" in generate_builder_stage(py_contract())

    def test_uv_env_precedes_the_sync(self):
        text = generate_builder_stage(py_contract())
        assert text.index("UV_COMPILE_BYTECODE") < text.index("uv sync")


class TestBuilderImageContractField:
    """The builder image is overridable and pinned deliberately."""

    def test_default_builder_copies_a_digest_pinned_uv(self):
        assert re.fullmatch(r"ghcr\.io/astral-sh/uv:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}", DEFAULT_UV_IMAGE)
        assert f"COPY --from={DEFAULT_UV_IMAGE} /uv /usr/local/bin/uv" in generate_builder_stage(py_contract())

    def test_named_builder_image_uses_the_uv_it_has(self):
        c = py_contract().model_copy(update={"builder_image": "internal/uv:pinned"})
        assert c.effective_builder_image() == "internal/uv:pinned"
        text = generate_builder_stage(c)
        assert "FROM internal/uv:pinned AS builder" in text
        assert DEFAULT_UV_IMAGE not in text
        assert "apt-get" not in text

    def test_builder_and_runtime_share_a_release(self):
        # glibc(runtime) >= glibc(build)
        c = py_contract()
        assert c.effective_builder_image() == c.effective_base_image()


class TestSingleSourcedImageDefaults:
    """The default base and builder image literals are single-sourced."""

    def test_contract_default_matches_registry_default(self):
        c = DeploymentContract(
            app_name="x",
            metrics_port=9090,
            env_prefix="X",
            metric_prefix="x",
            config_mount_path="/etc/x.yaml",
            image_registry="registry.example.com",
        )
        assert c.effective_base_image() == DEFAULT_BASE_IMAGE
        assert c.effective_builder_image() == DEFAULT_BUILDER_IMAGE


class TestHealthcheckIsContractGated:
    """K8s ignores HEALTHCHECK, so a cluster-only image can drop it."""

    def test_emitted_by_default(self):
        assert "HEALTHCHECK" in generate_runtime_stage(py_contract())

    def test_suppressed_when_disabled(self):
        c = py_contract().model_copy(update={"emit_healthcheck": False})
        text = generate_runtime_stage(c)
        assert "HEALTHCHECK" not in text
        # The entrypoint must still be intact after removing the block.
        assert 'ENTRYPOINT ["dfe-api"]' in text

    @pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
    @pytest.mark.parametrize("path", ["/livez", "/a%20b?c=%s&d='$(id)'\"\\"])
    @pytest.mark.parametrize(
        ("status", "healthy"),
        [(200, True), (204, True), (302, True), (400, False), (503, False), (None, False)],
    )
    def test_the_check_reads_the_status_in_bash(self, path, status, healthy):
        class Liveness(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                asked = (self.path, self.request_version, self.headers["Host"])
                self.send_response(status if asked == (path, "HTTP/1.1", f"localhost:{port}") else 404)
                self.end_headers()

            def log_message(self, format, *args):
                """Write nothing."""

        with http.server.HTTPServer(("localhost", 0), Liveness, bind_and_activate=False) as server:
            # Bound and not listening, the port refuses a connection and no other process can take it.
            server.server_bind()
            port = server.server_port
            contract = py_contract().model_copy(
                update={"metrics_port": port, "health": HealthContract(liveness_path=path)}
            )
            image = re.search(r'^    CMD (\["bash".*)$', generate_runtime_stage(contract), re.MULTILINE)
            assert image is not None
            command = json.loads(image[1])
            service = yaml.safe_load(generate_compose_fragment(contract))["services"][contract.app_name]
            assert service["healthcheck"]["test"] == ["CMD", *(part.replace("$", "$$") for part in command)]
            if status is None:
                result = subprocess.run(command, capture_output=True, timeout=10)
            else:
                server.server_activate()
                threading.Thread(target=server.serve_forever, daemon=True).start()
                try:
                    result = subprocess.run(command, capture_output=True, timeout=10)
                finally:
                    server.shutdown()

        # Docker reserves every code but 0 and 1.
        assert result.returncode == (0 if healthy else 1)


class TestComposeFragment:
    """The fragment is YAML Compose accepts, whatever the contract leaves out or holds."""

    def test_an_app_with_no_config_file_mounts_none(self):
        contract = py_contract().model_copy(update={"config_mount_path": ""})
        assert "volumes" not in yaml.safe_load(generate_compose_fragment(contract))["services"]["dfe-api"]

    def test_arguments_reach_the_app_as_written(self):
        written = ["run", '--filter={"a": 1}', "C:\\data", "$HOME", "caf\u00e9"]
        contract = py_contract().model_copy(update={"entrypoint_args": written})
        command = yaml.safe_load(generate_compose_fragment(contract))["services"]["dfe-api"]["command"]
        # Compose reads `$$` as `$`.
        assert command == [arg.replace("$", "$$") for arg in written]
        cmd = re.search(r"^CMD (.*)$", generate_runtime_stage(contract), re.MULTILINE)
        assert cmd is not None
        assert json.loads(cmd[1]) == written


class TestNoFetchToolsInProduction:
    """Every package in a production image is one more to patch, and curl or netcat helps an intruder."""

    @staticmethod
    def _installed(text: str) -> set[str]:
        commands = re.findall(r"apt-get install ([^&]*)", text)
        packages = {re.split("[=:/]", word)[0] for command in commands for word in command.split()}
        return packages & {"curl", "netcat-openbsd", "iputils-ping", "gnupg"}

    def test_a_production_image_installs_none(self):
        assert self._installed(generate_runtime_stage(py_contract())) == set()

    def test_a_development_image_keeps_the_network_tools(self):
        contract = py_contract().model_copy(update={"image_profile": ImageProfile.DEVELOPMENT})
        assert self._installed(generate_runtime_stage(contract)) == {"curl", "netcat-openbsd", "iputils-ping"}

    @pytest.mark.parametrize("profile", list(ImageProfile))
    def test_a_repos_key_is_fetched_in_a_stage_of_its_own(self, profile):
        base = "debian:trixie-slim"
        contract = py_contract().model_copy(update={"image_profile": profile, "base_image": base})
        plain = self._installed(generate_runtime_stage(contract))
        deps = deps_with_repo(base)
        deps.apt_repos.append(
            AptRepoContract(
                key_url="https://apt.gated.example/key",
                keyring="/opt/gated/gated.gpg",
                url="https://apt.gated.example/deb",
                packages=["gated"],
                install_env={"ACCEPT_EULA": "Y"},
            )
        )
        text = generate_runtime_stage(contract.model_copy(update={"native_deps": deps}))
        keys, runtime = text.split(f"FROM {base} AS runtime\n")
        assert keys.startswith(
            "# The APT repositories' signing keys. curl and gnupg stay in this stage.\n"
            f"FROM {base} AS apt-keys\n"
            "RUN apt-get update && apt-get install -y --no-install-recommends \\\n"
            "    ca-certificates curl gnupg \\\n"
            "    && mkdir -p /usr/share/keyrings /opt/gated \\\n"
            "    && curl -fsSL https://apt.vendor.example/archive.key -o /tmp/repo-key.asc \\\n"
            '    && GNUPGHOME="$(mktemp -d)" && export GNUPGHOME \\\n'
            "    && gpg --batch --import /tmp/repo-key.asc \\\n"
            f"    && gpg --batch --output /usr/share/keyrings/vendor.gpg --export {VENDOR_FINGERPRINT} \\\n"
            "    && gpg --show-keys --with-colons /usr/share/keyrings/vendor.gpg > /tmp/repo-key.info \\\n"
            '    && test "$(awk -F: \'/^(pub|sub):/ { kind = $1 } /^fpr:/ && kind == "pub" { print $10 }\''
            f' /tmp/repo-key.info)" = "{VENDOR_FINGERPRINT}" \\\n'
            "    && curl -fsSL https://apt.gated.example/key -o /tmp/repo-key.asc \\\n"
            "    && gpg --dearmor -o /opt/gated/gated.gpg /tmp/repo-key.asc \\\n"
            "    && rm -rf /var/lib/apt/lists/*\n\n"
        )
        before_install = runtime.split("RUN apt-get update")[0]
        for repo in deps.apt_repos:
            assert f"COPY --from=apt-keys {repo.keyring} {repo.keyring}\n" in before_install
            assert f"/etc/apt/sources.list.d/{Path(repo.keyring).stem}.list" in runtime
        assert self._installed(runtime) == plain

    @pytest.mark.parametrize("package", ["curl", "gnupg=2.4.8-2"])
    @pytest.mark.parametrize("from_the_repo", [True, False])
    def test_a_tool_the_contract_lists_is_installed(self, package, from_the_repo):
        deps = deps_with_repo(DEFAULT_BASE_IMAGE)
        (deps.apt_repos[0].packages if from_the_repo else deps.apt_packages).append(package)
        text = generate_runtime_stage(py_contract().model_copy(update={"native_deps": deps}))
        assert self._installed(text.split(" AS runtime\n")[1]) == {package.split("=")[0]}

    def test_a_contract_with_no_repo_has_no_key_stage(self):
        deps = NativeDepsContract(apt_packages=["libpq5"])
        assert "apt-keys" not in generate_runtime_stage(py_contract().model_copy(update={"native_deps": deps}))


class TestDockerignore:
    """The whole context transfers to the daemon on every build."""

    def test_excludes_the_heavy(self):
        assert {".git", "**/__pycache__", "dist"} <= set(generate_dockerignore(py_contract()).splitlines())

    def test_a_secret_is_excluded_at_any_depth_and_the_env_template_kept(self):
        lines = generate_dockerignore(py_contract()).splitlines()
        assert {"**/.env", "**/*.pem", "**/*.key"} <= set(lines)
        # The last line that matches a path decides.
        assert lines.index("**/.env.*") < min(lines.index("!**/.env.example"), lines.index("!**/.env.sample"))

    def test_the_files_the_build_backend_reads_are_kept(self):
        lines = generate_dockerignore(py_contract()).splitlines()
        for name in ("README", "LICENSE", "COPYING", "NOTICE"):
            assert lines.index("*.md") < lines.index(f"!{name}*.md")

    def test_a_package_named_venv_is_kept(self):
        lines = generate_dockerignore(py_contract()).splitlines()
        assert {"venv", "**/.venv"} <= set(lines)
        assert "**/venv" not in lines


class TestAptRepoKeyIsPinned:
    """The generated build must not re-establish trust in an APT key every build.

    Without a pin the key is downloaded fresh and whatever comes back is
    trusted: a compromised mirror serves its own key, ``signed-by`` validates
    the attacker's repo, and the image installs the attacker's packages.
    """

    @pytest.mark.skipif(not (shutil.which("gpg") and shutil.which("curl")), reason="needs gpg and curl")
    @pytest.mark.parametrize(
        ("repos", "keyrings"),
        [
            pytest.param([("two-keys", _PINNED_FINGERPRINT)], [[_PINNED_FINGERPRINT]], id="pinned"),
            pytest.param(
                [("two-keys", _OTHER_FINGERPRINT)],
                [[_OTHER_FINGERPRINT, _SUBKEY_FINGERPRINT]],
                id="pinned-with-its-subkey",
            ),
            pytest.param([("two-keys", _SUBKEY_FINGERPRINT)], None, id="a-pin-that-names-a-subkey"),
            # rebound-key.asc holds the pinned key, and another with the pinned one bound as its subkey.
            pytest.param([("rebound-key", _PINNED_FINGERPRINT)], None, id="the-pinned-key-as-anothers-subkey"),
            pytest.param(
                [("two-keys", "")], [[_PINNED_FINGERPRINT, _OTHER_FINGERPRINT, _SUBKEY_FINGERPRINT]], id="no-pin"
            ),
            pytest.param([("two-keys", "F" * 40)], None, id="key-not-in-the-file"),
            pytest.param(
                [("two-keys", _PINNED_FINGERPRINT), ("other-key", _OTHER_FINGERPRINT)],
                [[_PINNED_FINGERPRINT], [_OTHER_FINGERPRINT]],
                id="a-subkey-in-another-repos-file",
            ),
        ],
    )
    def test_the_keys_each_repo_trusts(
        self, tmp_path: Path, repos: list[tuple[str, str]], keyrings: list[list[str]] | None
    ):
        """Runs the stage's commands, bar the last, which would clear this machine's package lists."""
        deps = NativeDepsContract(
            apt_repos=[
                AptRepoContract(
                    key_url=(_FIXTURES / f"{file}.asc").as_uri(),
                    key_fingerprint=fingerprint,
                    keyring=f"/new/keys/{n}.gpg",
                    url="https://apt.vendor.example/deb",
                )
                for n, (file, fingerprint) in enumerate(repos)
            ]
        )
        stage = generate_runtime_stage(py_contract().model_copy(update={"native_deps": deps})).split("\n\n", 1)[0]
        script = stage.split("ca-certificates curl gnupg \\\n    && ", 1)[1].replace("/tmp/repo-key", "repo-key")
        script = script.replace("/new/keys", "new/keys")
        script, cleanup = script.rsplit(" \\\n    && ", 1)
        assert cleanup == "rm -rf /var/lib/apt/lists/*"
        assert script.startswith("mkdir -p new/keys \\\n")
        assert not re.search(r"\brm\b", script)
        env = {**os.environ, "LC_ALL": "C", "LANGUAGE": ""}
        env |= dict.fromkeys(("HOME", "CURL_HOME", "GNUPGHOME", "TMPDIR"), str(tmp_path))

        def run(*command: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                command,
                cwd=tmp_path,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )

        built = run("sh", "-c", script)

        if keyrings is None:
            assert "gpg: Total number processed: 2" in built.stderr
            assert built.returncode != 0
            return
        assert built.returncode == 0, built.stderr
        for n, trusted in enumerate(keyrings):
            shown = run("gpg", "--show-keys", "--with-colons", f"new/keys/{n}.gpg")
            assert re.findall(r"^fpr:+(\w+):", shown.stdout, re.MULTILINE) == trusted

    def test_the_manifest_has_what_the_dockerfile_installs_with(self):
        """An image built from the manifest needs the pin, the release and the install environment."""
        from scalo.deployment import generate_container_manifest

        deps = deps_with_repo("debian:trixie-slim", distro_codename="trixie")
        gated = {"keyring": "/opt/gated.gpg", "codename": "noble", "install_env": {"NOTE": "n", "ACCEPT_EULA": "Y"}}
        deps.apt_repos.append(deps.apt_repos[0].model_copy(update=gated))
        contract = py_contract().model_copy(update={"native_deps": deps})
        manifest = json.loads(generate_container_manifest(contract))
        repos = manifest["runtime_packages"]["apt_repos"]
        assert [repo["key_fingerprint"] for repo in repos] == [VENDOR_FINGERPRINT] * 2
        assert "install_env" not in repos[0]
        assert list(repos[1])[-2:] == ["packages", "install_env"]
        assert list(repos[1]["install_env"].items()) == [("ACCEPT_EULA", "Y"), ("NOTE", "n")]
        assert [repo["codename"] for repo in repos] == ["trixie", "noble"]


class TestAlpineGuard:
    """musl/Alpine bases are flagged; a glibc base is the supported one."""

    def test_clean_on_the_default_base(self):
        assert validate_base_image(py_contract()) == []

    def test_flags_alpine_runtime(self):
        c = py_contract().model_copy(update={"base_image": "python:3.12-alpine"})
        issues = validate_base_image(c)
        assert len(issues) == 1
        assert issues[0].field == "base_image"

    def test_flags_musl_builder(self):
        c = py_contract().model_copy(update={"builder_image": "some/uv:musl"})
        issues = validate_base_image(c)
        assert len(issues) == 1
        assert issues[0].field == "builder_image"
