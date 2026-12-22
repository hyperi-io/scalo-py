"""Unit tests for .env cascade functionality."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scalo.cli.app import ServiceApp
from scalo.cli.version_info import VersionInfo

_CONFIG_CASCADE_EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "config-cascade"

# Prints every os.environ key whose value differs before and after importing the module in argv[1].
_IMPORT_PROBE = """
import importlib, json, os, sys
before = dict(os.environ)
importlib.import_module(sys.argv[1])
after = dict(os.environ)
print(json.dumps({k: [before.get(k), after.get(k)] for k in sorted(set(before) | set(after)) if before.get(k) != after.get(k)}))
"""

_IMPORT_PROBE_VARS = ("SCALO_IMPORT_PROBE_CWD", "SCALO_IMPORT_PROBE_HOME")


def _clear_env(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    """Unset each name and restore its original state at teardown, including absence."""
    for name in names:
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


def _fresh_interpreter_env(home: Path, extra: dict[str, str]) -> dict[str, str]:
    """Return a child environment without the probe, dotenv control or suite logging variables."""
    env = dict(os.environ)
    for name in (
        *_IMPORT_PROBE_VARS,
        "DOTENV_CASCADE",
        "ENV_PREFIX",
        "AUTO_LOGGER_CONFIG",
        "NO_LOGGER_CONFIG",
        "LOG_LEVEL",
        "DEBUG",
    ):
        env.pop(name, None)
    env["HOME"] = str(home)
    env.update(extra)
    return env


class TestImportLoadsNoDotenv:
    """Importing scalo leaves os.environ alone, and the .env layer loads only when the app asks."""

    @pytest.mark.parametrize("module", ["scalo", "scalo.config", "scalo.logger"])
    @pytest.mark.parametrize(
        "extra_env",
        [{}, {"DOTENV_CASCADE": "true", "AUTO_LOGGER_CONFIG": "1"}],
        ids=["defaults", "cascade-and-auto-logger"],
    )
    def test_import_leaves_environ_unchanged(self, tmp_path, module, extra_env):
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        work_dir = tmp_path / "work"
        work_dir.mkdir()
        (work_dir / ".env").write_text("SCALO_IMPORT_PROBE_CWD=planted\n", encoding="utf-8")
        (fake_home / ".env").write_text("SCALO_IMPORT_PROBE_HOME=planted\n", encoding="utf-8")

        result = subprocess.run(
            [sys.executable, "-c", _IMPORT_PROBE, module],
            cwd=work_dir,
            env=_fresh_interpreter_env(fake_home, extra_env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        changed = json.loads(result.stdout.strip().splitlines()[-1])
        assert changed == {}

    def test_get_config_loads_dotenv_from_working_directory(self, tmp_path, monkeypatch):
        (tmp_path / ".env").write_text("SCALO_GET_CONFIG_PROBE=planted\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        _clear_env(monkeypatch, "SCALO_GET_CONFIG_PROBE")

        from scalo.config import get_config

        config = get_config(load_dotenv=True, merge_existing=False, env_prefix="SCALO")

        # Bound first so a failure prints the value, not all of os.environ.
        loaded = os.environ.get("SCALO_GET_CONFIG_PROBE")
        assert loaded == "planted"
        assert config.get("GET_CONFIG_PROBE") == "planted"

    def test_get_config_honours_dotenv_cascade_flag(self, tmp_path, monkeypatch):
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        (fake_home / ".env").write_text("SCALO_HOME_DOTENV_PROBE=from-home\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.setenv("DOTENV_CASCADE", "true")
        _clear_env(monkeypatch, "SCALO_HOME_DOTENV_PROBE")

        from scalo.config import get_config

        get_config(merge_existing=False)

        loaded = os.environ.get("SCALO_HOME_DOTENV_PROBE")
        assert loaded == "from-home"

    def test_settings_read_before_the_load_sees_dotenv_after_it(self, tmp_path):
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        (tmp_path / ".env").write_text("SCALO_SETTINGS_PROBE=planted\n", encoding="utf-8")
        probe = (
            "from scalo.config import get_config, settings\n"
            "settings.get('ANY_KEY')\n"
            "get_config()\n"
            "print(settings.get('SETTINGS_PROBE'))\n"
        )

        result = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=tmp_path,
            env=_fresh_interpreter_env(fake_home, {"ENV_PREFIX": "SCALO"}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip().splitlines()[-1] == "planted"


class TestConfigCascadeExampleLoadsDotenv:
    """The config-cascade example reads its .env layer, as its README says."""

    def test_dotenv_value_reaches_the_summary(self, tmp_path):
        work_dir = tmp_path / "config-cascade"
        shutil.copytree(_CONFIG_CASCADE_EXAMPLE, work_dir, ignore=shutil.ignore_patterns("tests", ".env"))
        (work_dir / ".env").write_text("MYAPP_DATABASE__HOST=from-dotenv\n", encoding="utf-8")
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        env = _fresh_interpreter_env(fake_home, {})
        env.pop("MYAPP_DATABASE__HOST", None)

        result = subprocess.run(
            [sys.executable, "main.py"],
            cwd=work_dir,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert "Database: from-dotenv:5432" in result.stdout, result.stdout


class _DotenvApp(ServiceApp):
    """Minimal service for driving the CLI entry point."""

    name = "dotenv-probe"
    env_prefix = "DOTENV_PROBE"

    def version_info(self) -> VersionInfo:
        return VersionInfo(self.name, "0.0.1")

    def run_service(self, config: Any) -> None:
        pass


class TestServiceAppLoadsDotenv:
    """ServiceApp.cli() loads ./.env before its env-backed flags are parsed."""

    def test_dotenv_reaches_env_backed_flags(self, tmp_path, monkeypatch):
        (tmp_path / ".env").write_text("METRICS_ADDR=127.0.0.1:19097\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        _clear_env(monkeypatch, "METRICS_ADDR", "LOG_LEVEL", "LOG_FORMAT")
        app = _DotenvApp()

        # No capsys: config-check installs a logger sink on sys.stderr, which must outlive this test.
        with pytest.raises(SystemExit) as exit_info:
            app.cli(["config-check"])

        assert exit_info.value.code == 0
        assert app._common_args.metrics_addr == "127.0.0.1:19097"


class TestDotenvCascade:
    """Tests for .env cascade loading."""

    def test_load_dotenv_cascade_default_order(self, tmp_path, monkeypatch):
        """Test default cascade order: home -> project."""
        # Create fake home and project directories
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        project_dir = tmp_path / "project"
        project_dir.mkdir()

        # Create .env files
        home_env = fake_home / ".env"
        home_env.write_text("API_KEY=home-key\nDEBUG=false\nHOME_ONLY=yes\n")

        project_env = project_dir / ".env"
        project_env.write_text("DEBUG=true\nPROJECT_ONLY=yes\n")

        # Change to project directory and set home
        monkeypatch.chdir(project_dir)
        monkeypatch.setenv("HOME", str(fake_home))

        # Clear any existing env vars
        for key in ["API_KEY", "DEBUG", "HOME_ONLY", "PROJECT_ONLY"]:
            # Set first, so monkeypatch also removes the value the cascade loads.
            monkeypatch.setenv(key, "")
            monkeypatch.delenv(key)

        # Import and test
        from scalo.config.config import _load_dotenv_cascade

        _load_dotenv_cascade([str(home_env), str(project_env)])

        api_key = os.environ.get("API_KEY")
        home_only = os.environ.get("HOME_ONLY")
        debug = os.environ.get("DEBUG")
        project_only = os.environ.get("PROJECT_ONLY")

        # Home values should be loaded
        assert api_key == "home-key"
        assert home_only == "yes"

        # Project values should override home
        assert debug == "true"  # Overridden
        assert project_only == "yes"

    @pytest.mark.parametrize(
        ("home", "project", "exported", "want"),
        [
            pytest.param("BASE=/h\n", "FULL=${BASE}/x\n", {}, {"FULL": "/h/x"}, id="reads-home"),
            pytest.param(
                "BASE=/h\n", "BASE=/p\nFULL=${BASE}/x\n", {}, {"BASE": "/p", "FULL": "/p/x"}, id="own-value-first"
            ),
            pytest.param(
                "BASE=/h\n",
                "BASE=/p\nFULL=${BASE}/x\n",
                {"BASE": "/e"},
                {"BASE": "/e", "FULL": "/e/x"},
                id="exported-first",
            ),
            pytest.param(
                "BASE=/h\n", "BASE\nFULL=${NONE}x\n", {}, {"BASE": "/h", "FULL": "x"}, id="bare-name-sets-nothing"
            ),
        ],
    )
    def test_a_project_value_reads_a_home_one(self, tmp_path, monkeypatch, home, project, exported, want):
        _clear_env(monkeypatch, "BASE", "FULL", "NONE")
        for name, value in exported.items():
            monkeypatch.setenv(name, value)
        files = [tmp_path / "home.env", tmp_path / "project.env"]
        for path, text in zip(files, (home, project), strict=True):
            path.write_text(text, encoding="utf-8")

        from scalo.config.config import _load_dotenv_cascade

        _load_dotenv_cascade([str(path) for path in files])

        assert {name: os.environ.get(name) for name in want} == want

    def test_load_dotenv_cascade_missing_files(self, tmp_path, monkeypatch):
        """Test cascade handles missing files gracefully."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()

        # Only create project .env
        project_env = project_dir / ".env"
        project_env.write_text("ONLY_PROJECT=value\n")

        monkeypatch.chdir(project_dir)
        monkeypatch.delenv("ONLY_PROJECT", raising=False)

        from scalo.config.config import _load_dotenv_cascade

        # Should not raise even if home .env doesn't exist
        _load_dotenv_cascade(
            [
                str(tmp_path / "nonexistent" / ".env"),
                str(project_env),
            ]
        )

        only_project = os.environ.get("ONLY_PROJECT")
        assert only_project == "value"

    def test_load_dotenv_cascade_custom_files(self, tmp_path, monkeypatch):
        """Test custom .env file list."""
        # Create multiple config files
        system_env = tmp_path / "etc" / "app" / ".env"
        system_env.parent.mkdir(parents=True)
        system_env.write_text("LEVEL=system\nSYSTEM_VAR=yes\n")

        user_env = tmp_path / "user" / ".env"
        user_env.parent.mkdir()
        user_env.write_text("LEVEL=user\nUSER_VAR=yes\n")

        project_env = tmp_path / "project" / ".env"
        project_env.parent.mkdir()
        project_env.write_text("LEVEL=project\nPROJECT_VAR=yes\n")

        # Clear env vars
        for key in ["LEVEL", "SYSTEM_VAR", "USER_VAR", "PROJECT_VAR"]:
            # Set first, so monkeypatch also removes the value the cascade loads.
            monkeypatch.setenv(key, "")
            monkeypatch.delenv(key)

        from scalo.config.config import _load_dotenv_cascade

        # Load in order: system -> user -> project
        _load_dotenv_cascade(
            [
                str(system_env),
                str(user_env),
                str(project_env),
            ]
        )

        level = os.environ.get("LEVEL")
        system_var = os.environ.get("SYSTEM_VAR")
        user_var = os.environ.get("USER_VAR")
        project_var = os.environ.get("PROJECT_VAR")

        # Project has highest priority (loaded last)
        assert level == "project"
        # All files contribute unique vars
        assert system_var == "yes"
        assert user_var == "yes"
        assert project_var == "yes"

    def test_get_config_with_dotenv_cascade(self, tmp_path, monkeypatch):
        """Test get_config with dotenv_cascade=True."""
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        project_dir = tmp_path / "project"
        project_dir.mkdir()

        # Create .env files
        home_env = fake_home / ".env"
        home_env.write_text("CASCADE_TEST_HOME=from-home\n")

        project_env = project_dir / ".env"
        project_env.write_text("CASCADE_TEST_PROJECT=from-project\n")

        monkeypatch.chdir(project_dir)
        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.delenv("CASCADE_TEST_HOME", raising=False)
        monkeypatch.delenv("CASCADE_TEST_PROJECT", raising=False)

        from scalo.config import get_config

        # Use custom dotenv_files since we're in a test environment
        get_config(
            dotenv_files=[str(home_env), str(project_env)],
            merge_existing=False,
        )

        # Verify env vars were loaded (they're now in os.environ)
        from_home = os.environ.get("CASCADE_TEST_HOME")
        from_project = os.environ.get("CASCADE_TEST_PROJECT")
        assert from_home == "from-home"
        assert from_project == "from-project"

    def test_get_config_with_custom_dotenv_files(self, tmp_path, monkeypatch):
        """Test get_config with explicit dotenv_files list."""
        env1 = tmp_path / "env1"
        env1.write_text("CUSTOM_FILE_1=value1\nSHARED=from-file1\n")

        env2 = tmp_path / "env2"
        env2.write_text("CUSTOM_FILE_2=value2\nSHARED=from-file2\n")

        for key in ["CUSTOM_FILE_1", "CUSTOM_FILE_2", "SHARED"]:
            # Set first, so monkeypatch also removes the value the cascade loads.
            monkeypatch.setenv(key, "")
            monkeypatch.delenv(key)

        from scalo.config import get_config

        get_config(
            dotenv_files=[str(env1), str(env2)],
            merge_existing=False,
        )

        custom_file_1 = os.environ.get("CUSTOM_FILE_1")
        custom_file_2 = os.environ.get("CUSTOM_FILE_2")
        shared = os.environ.get("SHARED")

        # Both files loaded
        assert custom_file_1 == "value1"
        assert custom_file_2 == "value2"
        # Later file wins
        assert shared == "from-file2"

    def test_default_reads_no_env_above_the_working_directory(self, tmp_path, monkeypatch):
        """Only ./.env loads by default, even with .env files in every parent."""
        fake_home = tmp_path / "home"
        project_dir = fake_home / "project"
        work_dir = project_dir / "sub"
        work_dir.mkdir(parents=True)
        (fake_home / ".env").write_text("WALKUP_HOME=loaded\n")
        (project_dir / ".env").write_text("WALKUP_PARENT=loaded\n")

        monkeypatch.chdir(work_dir)
        monkeypatch.setenv("HOME", str(fake_home))
        for key in ["WALKUP_HOME", "WALKUP_PARENT"]:
            # Set first, so monkeypatch also removes the value the cascade loads.
            monkeypatch.setenv(key, "")
            monkeypatch.delenv(key)

        from scalo.config import get_config

        get_config(merge_existing=False).get("ANY_KEY")

        walkup_home = os.environ.get("WALKUP_HOME")
        walkup_parent = os.environ.get("WALKUP_PARENT")
        assert walkup_home is None
        assert walkup_parent is None

    def test_default_reads_env_in_the_working_directory(self, tmp_path, monkeypatch):
        """./.env loads by default and a real exported variable still wins."""
        (tmp_path / ".env").write_text("CWD_ONLY=from-dotenv\nCWD_SHARED=from-dotenv\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CWD_ONLY", raising=False)
        monkeypatch.setenv("CWD_SHARED", "from-env")

        from scalo.config import get_config

        config = get_config(merge_existing=False, env_prefix="CWD")

        cwd_only = os.environ.get("CWD_ONLY")
        assert cwd_only == "from-dotenv"
        assert config.get("SHARED") == "from-env"

    def test_load_dotenv_false_reads_nothing(self, tmp_path, monkeypatch):
        """load_dotenv=False skips ./.env."""
        (tmp_path / ".env").write_text("SKIPPED_DOTENV=loaded\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("SKIPPED_DOTENV", raising=False)

        from scalo.config import get_config

        get_config(merge_existing=False, load_dotenv=False).get("ANY_KEY")

        skipped = os.environ.get("SKIPPED_DOTENV")
        assert skipped is None


class TestDotenvPicksTheAppEnv:
    """get_config() finds its settings.{env} files after the .env load, so .env can name the app env."""

    @pytest.mark.parametrize(
        ("dotenv", "env", "expected"),
        [
            pytest.param("APP_ENV=staging\n", {}, "staging", id="dotenv-app-env"),
            pytest.param("ENVIRONMENT=staging\n", {}, "staging", id="dotenv-environment"),
            pytest.param(None, {}, "base", id="no-dotenv-is-development"),
            pytest.param("APP_ENV=staging\n", {"APP_ENV": "production"}, "production", id="real-env-beats-dotenv"),
            pytest.param("APP_ENV=absent\n", {}, "base", id="no-file-for-that-env"),
        ],
    )
    def test_settings_env_file(self, tmp_path, monkeypatch, dotenv, env, expected):
        (tmp_path / "settings.yaml").write_text("tier: base\n", encoding="utf-8")
        (tmp_path / "settings.staging.yaml").write_text("tier: staging\n", encoding="utf-8")
        (tmp_path / "settings.production.yaml").write_text("tier: production\n", encoding="utf-8")
        if dotenv is not None:
            (tmp_path / ".env").write_text(dotenv, encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        _clear_env(monkeypatch, "APP_ENV", "ENVIRONMENT", "ENV")
        for name, value in env.items():
            monkeypatch.setenv(name, value)

        from scalo.config import get_config

        assert get_config(env_prefix="APPENVPROBE").get("tier") == expected


class TestNamedConfigTurnsDotenvOff:
    """Once a named config file turns the .env layer off, a later get_config() loads ./.env no more."""

    @pytest.mark.parametrize(
        ("off", "kwargs", "expected"),
        [
            pytest.param(False, {}, "planted", id="on-loads-dotenv"),
            pytest.param(True, {}, None, id="off-loads-no-dotenv"),
            pytest.param(True, {"dotenv_cascade": True}, None, id="off-ignores-cascade"),
            pytest.param(True, {"dotenv_files": [".env"]}, "planted", id="off-still-loads-named-dotenv-files"),
        ],
    )
    def test_get_config_after_the_layer_is_off(self, tmp_path, monkeypatch, off, kwargs, expected):
        (tmp_path / ".env").write_text("SCALO_DOTENV_OFF_PROBE=planted\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        _clear_env(monkeypatch, "SCALO_DOTENV_OFF_PROBE")

        from scalo.config import get_config
        from scalo.config.config import _turn_off_dotenv_layer

        if off:
            _turn_off_dotenv_layer()
        get_config(merge_existing=False, **kwargs)

        loaded = os.environ.get("SCALO_DOTENV_OFF_PROBE")
        assert loaded == expected

    def test_turning_off_takes_back_what_the_layer_added(self, tmp_path, monkeypatch):
        (tmp_path / ".env").write_text("SCALO_TAKEN_BACK=dotenv\nSCALO_CHANGED_SINCE=dotenv\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("SCALO_EXPORTED", "real")
        _clear_env(monkeypatch, "SCALO_TAKEN_BACK", "SCALO_CHANGED_SINCE")

        from scalo.config.config import _load_dotenv_layer, _turn_off_dotenv_layer

        _load_dotenv_layer()
        os.environ["SCALO_CHANGED_SINCE"] = "app"
        _turn_off_dotenv_layer()

        remaining = {
            name: os.environ.get(name) for name in ("SCALO_TAKEN_BACK", "SCALO_CHANGED_SINCE", "SCALO_EXPORTED")
        }
        assert remaining == {"SCALO_TAKEN_BACK": None, "SCALO_CHANGED_SINCE": "app", "SCALO_EXPORTED": "real"}


class TestDefaultDotenvFiles:
    """The file list get_config and ServiceApp load from."""

    def test_cascade_off_is_working_directory_only(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)

        from scalo.config.config import _default_dotenv_files

        assert _default_dotenv_files(cascade=False) == [str(tmp_path / ".env")]

    def test_cascade_on_puts_home_beneath_working_directory(self, tmp_path, monkeypatch):
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HOME", str(fake_home))

        from scalo.config.config import _default_dotenv_files

        assert _default_dotenv_files(cascade=True) == [
            str(fake_home / ".env"),
            str(tmp_path / ".env"),
        ]
