# Project:   scalo
# File:      tests/unit/deployment/test_cli_generate_artefacts.py
# Purpose:   CLI integration test for the generate-artefacts subcommand
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Test the generate-artefacts CLI subcommand wired into ServiceApp."""

import json
from pathlib import Path

import pytest

try:
    from scalo.deployment import (
        DEPLOYMENT_AVAILABLE,
        DeploymentContract,
        HealthContract,
        MemoryProfile,
    )

    deployment_importable = DEPLOYMENT_AVAILABLE
except Exception:
    deployment_importable = False


from .support import memory_profile_json

pytestmark = pytest.mark.skipif(
    not deployment_importable,
    reason="scalo.deployment requires the [deployment] extra",
)


def _build_app_class(contract_factory):
    """Build a one-off ServiceApp subclass that returns the given contract factory."""
    from scalo.cli import ServiceApp, VersionInfo

    class _TestApp(ServiceApp):
        name = "test-deploy-app"
        env_prefix = "TEST_DEPLOY"

        def version_info(self) -> VersionInfo:
            return VersionInfo(self.name, "0.1.0")

        def run_service(self, config) -> None:  # pragma: no cover - never called
            pass

        def deployment_contract(self):
            return contract_factory()

    return _TestApp


def _sample_contract() -> DeploymentContract:
    return DeploymentContract(
        app_name="test-deploy-app",
        binary_name="test-deploy-app",
        description="CLI smoke",
        metrics_port=9091,
        health=HealthContract(),
        env_prefix="TEST_DEPLOY",
        metric_prefix="test",
        config_mount_path="/etc/test/app.yaml",
        image_registry="registry.example.com",
        entrypoint_args=["--config", "/etc/test/app.yaml"],
    )


@pytest.fixture
def argocd_cascade():
    """Set the retired ArgoCD source and namespace keys in the cascade for one test."""
    from scalo.config import settings

    settings.set("deployment.argocd.repo_url", "https://git.example.com/team/test-deploy-app")
    settings.set("deployment.argocd.dest_namespace", "probes")
    yield
    settings.unset("DEPLOYMENT")


class TestGenerateArtefactsHookDefault:
    """Default ServiceApp.deployment_contract() returns None."""

    def test_default_returns_none(self):
        from scalo.cli import ServiceApp, VersionInfo

        class _Bare(ServiceApp):
            name = "bare"
            env_prefix = "BARE"

            def version_info(self):
                return VersionInfo(self.name, "0.0.1")

            def run_service(self, config):
                pass

        assert _Bare().deployment_contract() is None


class TestGenerateArtefactsCli:
    """Invoke the generate-artefacts subcommand and check output files."""

    def test_writes_all_artefacts(self, tmp_path: Path):
        AppCls = _build_app_class(_sample_contract)
        app = AppCls()
        # Typer always sys.exit()s in standalone mode -- catch the success exit.
        with pytest.raises(SystemExit) as exc_info:
            app.cli(["generate-artefacts", "--output-dir", str(tmp_path)])
        assert exc_info.value.code == 0

        # All artefacts present, and nothing else
        contract_path = tmp_path / "deployment-contract.json"
        manifest_path = tmp_path / "container-manifest.json"
        runtime_path = tmp_path / "Dockerfile.runtime"

        assert sorted(p.name for p in tmp_path.iterdir()) == [
            ".dockerignore",
            "Dockerfile.runtime",
            "container-manifest.json",
            "deployment-contract.json",
        ]

        # Contract JSON round-trips
        contract = DeploymentContract.from_json(contract_path.read_text())
        assert contract.app_name == "test-deploy-app"

        # Manifest is valid JSON with the right shape
        manifest = json.loads(manifest_path.read_text())
        assert manifest["app_name"] == "test-deploy-app"
        assert manifest["binary_name"] == "test-deploy-app"

        # Runtime Dockerfile has expected fragment markers
        runtime = runtime_path.read_text()
        assert "AS runtime" in runtime
        assert "ARG OCI_SOURCE=" in runtime

    def test_writes_no_argocd_application(self, tmp_path: Path, capsys, argocd_cascade):
        """A cascade that still names an ArgoCD repo gets no Application and no word about one."""
        AppCls = _build_app_class(_sample_contract)
        with pytest.raises(SystemExit) as exc_info:
            AppCls().cli(["generate-artefacts", "--output-dir", str(tmp_path)])
        assert exc_info.value.code == 0

        assert not (tmp_path / "argocd-application.yaml").exists()
        assert (tmp_path / "deployment-contract.json").is_file()
        err = capsys.readouterr().err
        assert "  Dockerfile.runtime" in err
        assert "argocd" not in err.lower()

    def test_help_claims_no_chart_or_application(self, capsys):
        # Issue #23: generate-artefacts emits no Helm chart or ArgoCD Application; help must not claim one.
        AppCls = _build_app_class(_sample_contract)
        with pytest.raises(SystemExit):
            AppCls().cli(["generate-artefacts", "--help"])
        out = capsys.readouterr().out
        assert "Helm" not in out
        assert "ArgoCD" not in out

    def test_warns_when_contract_is_none(self, tmp_path: Path, capsys):
        from scalo.cli import ServiceApp, VersionInfo

        class _NoContract(ServiceApp):
            name = "no-contract-app"
            env_prefix = "NCA"

            def version_info(self):
                return VersionInfo(self.name, "0.0.1")

            def run_service(self, config):
                pass

        with pytest.raises(SystemExit) as exc_info:
            _NoContract().cli(["generate-artefacts", "--output-dir", str(tmp_path)])
        assert exc_info.value.code == 0

        # Output directory was created but no artefacts written
        assert tmp_path.exists()
        assert not any(tmp_path.iterdir())

        # Warning printed to stderr
        err = capsys.readouterr().err
        assert "deployment_contract()" in err
        assert "no-contract-app" in err
        assert "argocd" not in err.lower()


class TestGenerateArtefactsMemoryProfile:
    """``--memory-profile`` is the only way a ``memory`` block reaches the contract, as in scalo-rs."""

    def _run(self, contract_factory, *args: str) -> int | str | None:
        with pytest.raises(SystemExit) as exc_info:
            _build_app_class(contract_factory)().cli(["generate-artefacts", *args])
        return exc_info.value.code

    @staticmethod
    def _stderr(capsys) -> str:
        """Return stderr with the console's line wrapping taken out."""
        return capsys.readouterr().err.replace("\n", "")

    def test_writes_the_profile_as_the_memory_block(self, tmp_path: Path):
        profile = tmp_path / "memory-profile.json"
        profile.write_text(json.dumps(memory_profile_json()), encoding="utf-8")
        out = tmp_path / "out"

        assert self._run(_sample_contract, "--output-dir", str(out), "--memory-profile", str(profile)) == 0

        written = json.loads((out / "deployment-contract.json").read_text(encoding="utf-8"))
        assert written["memory"] == memory_profile_json()
        assert DeploymentContract.from_json(json.dumps(written)).memory == MemoryProfile.model_validate(
            memory_profile_json()
        )
        assert sorted(p.name for p in out.iterdir()) == [
            ".dockerignore",
            "Dockerfile.runtime",
            "container-manifest.json",
            "deployment-contract.json",
        ]

    def test_without_the_flag_the_contract_has_no_memory_block(self, tmp_path: Path):
        assert self._run(_sample_contract, "--output-dir", str(tmp_path)) == 0
        assert "memory" not in json.loads((tmp_path / "deployment-contract.json").read_text(encoding="utf-8"))

    @pytest.mark.parametrize("with_flag", [False, True], ids=["no-flag", "flag"])
    def test_a_contract_that_sets_memory_in_code_writes_nothing(self, tmp_path: Path, capsys, with_flag: bool):
        profile = tmp_path / "memory-profile.json"
        profile.write_text(json.dumps(memory_profile_json()), encoding="utf-8")
        out = tmp_path / "out"

        def in_code() -> DeploymentContract:
            return _sample_contract().model_copy(update={"memory": MemoryProfile.model_validate(memory_profile_json())})

        flag = ["--memory-profile", str(profile)] if with_flag else []
        assert self._run(in_code, "--output-dir", str(out), *flag) == 1
        assert not out.exists()
        assert "test-deploy-app: the contract sets `memory` in code, so no artefacts were written" in self._stderr(
            capsys
        )

    def test_a_profile_with_no_contract_to_carry_it_writes_nothing(self, tmp_path: Path, capsys):
        profile = tmp_path / "memory-profile.json"
        profile.write_text(json.dumps(memory_profile_json()), encoding="utf-8")
        out = tmp_path / "out"

        assert self._run(lambda: None, "--output-dir", str(out), "--memory-profile", str(profile)) == 1
        assert not out.exists()
        assert f"--memory-profile {profile}: the app builds no deployment contract to carry it" in self._stderr(capsys)

    @pytest.mark.parametrize(
        ("content", "message"),
        [
            pytest.param(None, "No such file", id="missing"),
            pytest.param("{not json", "not a bench-memory profile", id="not-json"),
            pytest.param(json.dumps(memory_profile_json() | {"samples": 0}), "memory.samples: is 0", id="zero-figure"),
            pytest.param(json.dumps(memory_profile_json() | {"peak": 1}), "not a bench-memory profile", id="extra-key"),
            pytest.param(json.dumps({"min_bytes": 1}), "not a bench-memory profile", id="partial"),
        ],
    )
    def test_a_file_that_is_not_a_profile_writes_nothing(
        self, tmp_path: Path, capsys, content: str | None, message: str
    ):
        profile = tmp_path / "memory-profile.json"
        if content is not None:
            profile.write_text(content, encoding="utf-8")
        out = tmp_path / "out"

        assert self._run(_sample_contract, "--output-dir", str(out), "--memory-profile", str(profile)) == 1
        assert not out.exists()
        err = self._stderr(capsys)
        assert f"--memory-profile {profile}: " in err
        assert message in err


CONFIG_ARTEFACTS = ["capability-catalog.json", "capability-catalog.yaml", "config-schema.json", "config-schema.yaml"]
DEPLOYMENT_ARTEFACTS = [".dockerignore", "Dockerfile.runtime", "container-manifest.json", "deployment-contract.json"]


def _reflectable_contract() -> DeploymentContract:
    from scalo.deployment import Capability, FieldSpec

    return _sample_contract().model_copy(
        update={
            "config_schema": {"type": "object", "properties": {"rows": {"type": "integer"}}},
            "capabilities": [Capability(kind="source", name="file", fields=[FieldSpec(name="rows")])],
        }
    )


class TestConfigArtefacts:
    """``generate-artefacts`` and ``config-schema`` write the config artefacts scalo-rs writes, into ``docs`` by default."""

    @staticmethod
    def _run(contract_factory, *args: str) -> int | str | None:
        with pytest.raises(SystemExit) as exc_info:
            _build_app_class(contract_factory)().cli(list(args))
        return exc_info.value.code

    @pytest.mark.parametrize(
        ("contract_factory", "args", "where", "files"),
        [
            pytest.param(
                _reflectable_contract,
                ["generate-artefacts"],
                "docs",
                sorted(DEPLOYMENT_ARTEFACTS + CONFIG_ARTEFACTS),
                id="generate-default-dir",
            ),
            pytest.param(
                _reflectable_contract,
                ["generate-artefacts", "-o", "ci"],
                "ci",
                sorted(DEPLOYMENT_ARTEFACTS + CONFIG_ARTEFACTS),
                id="generate-short-flag",
            ),
            pytest.param(
                _sample_contract, ["generate-artefacts"], "docs", DEPLOYMENT_ARTEFACTS, id="generate-no-schema"
            ),
            pytest.param(_reflectable_contract, ["config-schema"], "docs", CONFIG_ARTEFACTS, id="schema-default-dir"),
            pytest.param(
                _reflectable_contract, ["config-schema", "--dir", "out"], "out", CONFIG_ARTEFACTS, id="schema-dir"
            ),
        ],
    )
    def test_writes_where_scalo_rs_writes(self, tmp_path, monkeypatch, contract_factory, args, where, files):
        monkeypatch.chdir(tmp_path)

        assert self._run(contract_factory, *args) == 0

        assert [p.name for p in tmp_path.iterdir()] == [where]
        assert sorted(p.name for p in (tmp_path / where).iterdir()) == files

    def test_config_schema_matches_generate_artefacts(self, tmp_path):
        """Both commands write the same bytes, so a committed copy drift-checks against either."""
        assert self._run(_reflectable_contract, "generate-artefacts", "-o", str(tmp_path / "a")) == 0
        assert self._run(_reflectable_contract, "config-schema", "--dir", str(tmp_path / "b")) == 0

        for name in CONFIG_ARTEFACTS:
            assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes()

    @pytest.mark.parametrize(
        ("contract_factory", "message"),
        [
            (lambda: None, "deployment_contract() returned None for `test-deploy-app` -- no config artefacts"),
            (_sample_contract, "contract carries no config_schema or capabilities -- no config artefacts"),
        ],
    )
    def test_config_schema_warns_when_there_is_nothing_to_write(
        self, tmp_path, monkeypatch, capsys, contract_factory, message
    ):
        monkeypatch.chdir(tmp_path)

        assert self._run(contract_factory, "config-schema") == 0

        assert not any(tmp_path.iterdir())
        assert message in capsys.readouterr().err.replace("\n", "")
