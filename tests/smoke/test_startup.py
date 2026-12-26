#  Project:   scalo
#  File:      tests/smoke/test_startup.py
#  Purpose:   Startup smoke test -- catches init panics, broken imports, missing defaults
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED
"""Smoke tests for scalo core module imports and basic functionality.

These run on every push. If any of these fail, something fundamental is broken.
"""

import os
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def runtime_home(tmp_path, monkeypatch):
    """Point both container mode's base path and local mode's home at tmp_path, so either mode can write."""
    monkeypatch.setenv("CONTAINER_BASE_PATH", str(tmp_path / "container"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path


@pytest.mark.smoke
class TestCoreImports:
    """Verify all core modules import without error."""

    def test_import_root(self):
        import scalo

        assert hasattr(scalo, "__version__")

    def test_import_logger(self):
        from scalo.logger import logger

        assert logger is not None

    def test_import_config(self):
        from scalo.config import settings

        assert settings is not None

    def test_import_runtime(self, runtime_home):
        from scalo.runtime import get_runtime_paths

        assert get_runtime_paths("smoke-test") is not None

    def test_import_cli(self):
        from scalo.cli import ServiceApp, VersionInfo

        assert ServiceApp is not None
        assert VersionInfo is not None


@pytest.mark.smoke
class TestCoreDefaults:
    """Verify core components work with default configuration."""

    def test_logger_emits_without_crash(self):
        from scalo.logger import logger

        logger.debug("Smoke test log entry")

    def test_config_has_defaults(self):
        from scalo.config import settings

        assert settings is not None

    def test_runtime_paths_resolve(self, runtime_home):
        from scalo.runtime import get_runtime_paths

        paths = get_runtime_paths("smoke-test")
        assert paths.cache_dir is not None
        assert paths.config_dir is not None
        assert paths.data_dir.is_dir()

    def test_version_info_from_env(self):
        from scalo.cli import VersionInfo

        vi = VersionInfo.from_env("test-service", "0.0.1")
        assert vi.name == "test-service"
        assert vi.version == "0.0.1"


@pytest.mark.smoke
class TestOptionalExtras:
    """Verify optional extras import without error when installed.

    Each check skips ONLY when the extra's third-party dependency is absent.
    With the dependency installed, an ImportError means scalo's own module or
    the symbol named here is broken, so it is re-raised: a blanket
    ``except ImportError -> skip`` cannot tell those two cases apart and turns
    a broken module into a pass.
    """

    def test_import_metrics(self):
        try:
            from scalo.metrics import create_metrics
        except ImportError:
            pytest.importorskip("prometheus_client", reason="metrics extra not installed")
            raise
        assert callable(create_metrics)

    def test_import_http(self):
        try:
            from scalo.http import HttpClient
        except ImportError:
            pytest.importorskip("httpx2", reason="http extra not installed")
            pytest.importorskip("stamina", reason="http extra not installed")
            raise
        assert callable(HttpClient)

    def test_import_expression_needs_no_extra(self):
        from scalo.expression import evaluate

        assert evaluate("1 + 1") == 2


@pytest.mark.smoke
class TestOptionalExtraGuardsCannotHideBreakage:
    """The guards in :class:`TestOptionalExtras` must skip ONLY when the extra's
    third-party dependency is absent.

    Each case runs the real guarded check with its dependency installed. A skip
    there means the guard is reporting a broken scalo module as a missing extra,
    so a skip is a failure here.
    """

    # (import names of the third-party deps gating the extra, the guarded check)
    CASES = [
        (("prometheus_client",), TestOptionalExtras.test_import_metrics),
        (("httpx2", "stamina"), TestOptionalExtras.test_import_http),
    ]

    @pytest.mark.parametrize(("deps", "check"), CASES, ids=[c[0][0] for c in CASES])
    def test_extra_check_asserts_when_its_dependency_is_installed(self, deps, check):
        for dep in deps:
            pytest.importorskip(dep, reason=f"{dep} absent -- the extra really is not installed")
        try:
            check(TestOptionalExtras())
        except pytest.skip.Exception as exc:
            pytest.fail(
                f"{check.__name__} skipped with {str(exc)!r} even though {deps} import. "
                "The guard is reporting a broken scalo module as a missing extra."
            )


@pytest.mark.smoke
def test_a_service_starts_with_no_temp_directory():
    code = textwrap.dedent(
        """
        import tempfile

        def none():
            raise FileNotFoundError("No usable temporary directory found")

        tempfile.gettempdir = none

        from scalo.cli import ServiceApp, VersionInfo

        class App(ServiceApp):
            name = "no-temp"
            env_prefix = "NO_TEMP"

            def version_info(self):
                return VersionInfo(self.name, "0.1.0")

            def run_service(self, config):
                print("SERVING")

        App().cli(["run", "--metrics-addr", "127.0.0.1:0"])
        """
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60
    )

    assert (done.returncode, "SERVING" in done.stdout) == (0, True), done.stderr


@pytest.mark.smoke
class TestImportWithoutMetricsExtra:
    """`import scalo` must survive an ABSENT `[metrics]` extra (regression).

    The top-level package eagerly imports the metrics submodule, and its
    prometheus.py once did a BARE `import psutil`. psutil ships only in the
    optional `[metrics]` extra, so any consumer installing scalo without it (a CLI
    wanting just config/logging, say) could not `import scalo` at all -- the whole
    package was un-importable. prometheus_client was already guarded; psutil was
    not. This locks the fix in.

    Runs in a subprocess with both metrics deps blocked, so it holds even in a dev
    venv where psutil/prometheus_client are installed. If the guard is reverted,
    `import scalo` crashes here.
    """

    def _run_with_blocked(
        self, *blocked: str, backend: str | None = None, service: bool = False
    ) -> subprocess.CompletedProcess[str]:
        code = textwrap.dedent(
            f"""
            import sys
            import importlib.abc

            _BLOCKED = {blocked!r}

            class _Blocker(importlib.abc.MetaPathFinder):
                def find_spec(self, name, path=None, target=None):
                    root = name.split(".", 1)[0]
                    if root in _BLOCKED:
                        raise ImportError(root + " blocked (simulating no [metrics] extra)")
                    return None

            sys.meta_path.insert(0, _Blocker())
            for _m in _BLOCKED:
                sys.modules.pop(_m, None)

            import scalo
            assert scalo.__version__, "scalo imported but has no __version__"

            if {service}:
                from scalo.cli import ServiceApp, VersionInfo

                class App(ServiceApp):
                    name = "regression"
                    env_prefix = "REGRESSION"
                    serve_observability = False
                    def version_info(self): return VersionInfo(self.name, "0.1.0")
                    def run_service(self, config):
                        assert self._metrics.enabled is False
                        print("OK")

                # Exits the process.
                App().cli(["run"])

            # The metrics manager must degrade to disabled, never crash.
            from scalo.metrics import create_metrics
            m = create_metrics("regression", enable_auto_update=False)
            assert m.enabled is False, "metrics should be disabled without the extra"
            print("OK")
            """
        )
        return subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            env={k: v for k, v in os.environ.items() if k != "METRICS_BACKEND"}
            | ({"REGRESSION_METRICS_BACKEND" if service else "METRICS_BACKEND": backend} if backend else {}),
        )

    def test_import_scalo_without_psutil(self):
        # Block psutil specifically -- the exact dep the bare import needed.
        result = self._run_with_blocked("psutil", "prometheus_client")
        assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
        assert "OK" in result.stdout

    @pytest.mark.parametrize("service", [False, True], ids=["create_metrics", "run"])
    @pytest.mark.parametrize(("backend", "errors"), [(None, 0), ("opentelemetry", 1)], ids=["default", "chosen"])
    def test_only_a_chosen_backend_that_is_missing_logs_an_error(self, backend, errors, service):
        result = self._run_with_blocked(
            "psutil", "prometheus_client", "opentelemetry", backend=backend, service=service
        )
        logged = result.stdout + result.stderr
        assert "metrics initialisation failed" not in logged
        assert result.returncode == 0, logged
        assert "OK" in result.stdout, logged
        assert logged.count("OpenTelemetry backend not available") == errors, logged
        assert logged.count("Metrics are off") == 1, logged
        assert "Metrics initialized" not in logged


@pytest.mark.smoke
@pytest.mark.parametrize("page", ["README.md", "docs/pypi.md"])
def test_the_quick_start_names_the_oldest_supported_python(page):
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    oldest = project["requires-python"].removeprefix(">=")
    assert f"# needs Python {oldest} or later\nuv add scalo\n" in (_ROOT / page).read_text(encoding="utf-8")
