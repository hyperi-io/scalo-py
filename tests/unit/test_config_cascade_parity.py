"""Parity tests for config cascade alignment with scalo-rs.

These tests verify that scalo's config cascade behaviour matches
scalo-rs's implementation per the unified spec.
"""

import json
import os
import subprocess
import sys
import types
from importlib.machinery import ModuleSpec
from pathlib import Path
from unittest.mock import patch

import pytest

# env vars, the settings' app_env and how it gets there, get_app_env(), is_production(), whether it warns
APP_ENV_CASES = [
    ("APP_ENV", {"APP_ENV": "production"}, None, "production", True, False),
    ("ENVIRONMENT", {"ENVIRONMENT": "staging"}, None, "staging", False, False),
    ("ENV", {"ENV": "testing"}, None, "testing", False, False),
    ("default", {}, None, "development", False, True),
    (
        "APP_ENV over ENVIRONMENT and ENV",
        {"APP_ENV": "production", "ENVIRONMENT": "staging", "ENV": "testing"},
        None,
        "production",
        True,
        False,
    ),
    ("leading space trimmed", {"APP_ENV": " production"}, None, "production", True, False),
    ("trailing newline trimmed", {"APP_ENV": "production\n"}, None, "production", True, False),
    ("blank APP_ENV falls through", {"APP_ENV": "", "ENVIRONMENT": "production"}, None, "production", True, False),
    (
        "whitespace APP_ENV falls through",
        {"APP_ENV": "   ", "ENVIRONMENT": "production"},
        None,
        "production",
        True,
        False,
    ),
    ("all blank", {"APP_ENV": "", "ENVIRONMENT": "  ", "ENV": ""}, None, "development", False, True),
    ("settings file app_env", {}, ("file", "production"), "production", True, False),
    ("prefixed DFE_APP_ENV", {"DFE_APP_ENV": "prod"}, ("prefix", None), "prod", True, False),
    ("settings app_env trimmed", {}, ("file", " staging "), "staging", False, False),
    ("blank settings app_env", {}, ("file", "  "), "development", False, True),
    ("ENV over settings app_env", {"ENV": "staging"}, ("file", "production"), "staging", False, False),
    ("non-ASCII is not production", {"APP_ENV": "PRODUCT\u0130ON"}, None, "PRODUCT\u0130ON", False, False),
]


@pytest.mark.parametrize(
    ("env", "cascade", "expected", "production", "warned"),
    [c[1:] for c in APP_ENV_CASES],
    ids=[c[0] for c in APP_ENV_CASES],
)
def test_app_env_resolves_as_scalo_rs_does(monkeypatch, tmp_path, caplog, env, cascade, expected, production, warned):
    """The variables, then the loaded settings' app_env, then development with one warning."""
    from scalo.config import config as config_module

    for name in ("APP_ENV", "ENVIRONMENT", "ENV", "DFE_APP_ENV"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(config_module, "_default_app_env_warned", False)
    if cascade is None:
        loaded = config_module.get_config(load_dotenv=False, merge_existing=False)
    elif cascade[0] == "file":
        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text(json.dumps({"app_env": cascade[1]}), encoding="utf-8")
        loaded = config_module.get_config(
            additional_files=[str(settings_file)], load_dotenv=False, merge_existing=False
        )
    else:
        loaded = config_module.get_config(env_prefix="DFE", load_dotenv=False, merge_existing=False)
    loaded.configure()
    monkeypatch.setattr(config_module.settings, "_wrapped", loaded._wrapped)

    with caplog.at_level("WARNING", logger="scalo.config.config"):
        assert config_module.get_app_env() == expected
        assert config_module.is_production() is production
    defaults = [r for r in caplog.records if "defaults to development" in r.getMessage()]
    assert len(defaults) == (1 if warned else 0)


def test_development_default_is_silent_without_a_log_handler(tmp_path):
    """A process with no logging set up gets no stderr line, as scalo-rs logs only to a live subscriber."""
    probe = "from scalo.config.config import get_app_env\nprint(get_app_env())\n"
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=tmp_path,
        env={"HOME": str(tmp_path), "PATH": os.defpath},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip() == "development"
    assert "defaults to development" not in result.stderr


def _set_invocation(monkeypatch, argv, orig_argv=None, main_spec_name=None):
    """Make the interpreter look as if it was started with ``argv``."""
    main = types.ModuleType("__main__")
    main.__spec__ = ModuleSpec(main_spec_name, None) if main_spec_name else None
    monkeypatch.setitem(sys.modules, "__main__", main)
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(sys, "orig_argv", orig_argv if orig_argv is not None else ["/usr/bin/python3", *argv])


class TestAppNameDetection:
    """Test get_app_name(): explicit name first, then the program name, never an import scan."""

    @pytest.fixture(autouse=True)
    def _no_app_name(self, monkeypatch):
        monkeypatch.delenv("APP_NAME", raising=False)

    def test_app_name_from_env(self, monkeypatch):
        """APP_NAME takes highest priority."""
        monkeypatch.setenv("APP_NAME", "myapp")
        _set_invocation(monkeypatch, ["/opt/tools/other_tool.py"])

        from scalo.config.config import get_app_name

        assert get_app_name() == "myapp"

    def test_prefixed_app_name(self, monkeypatch):
        """<PREFIX>_APP_NAME is used when APP_NAME is unset."""
        from scalo._env_compat import set_env_prefix
        from scalo.config.config import get_app_name

        set_env_prefix("MYAPP")
        monkeypatch.setenv("MYAPP_APP_NAME", "prefixed")
        _set_invocation(monkeypatch, ["/opt/tools/other_tool.py"])

        assert get_app_name() == "prefixed"

    def test_python_dash_c_gives_default(self, monkeypatch):
        """``python -c`` names no program, so the default applies and ``-c`` never becomes a name."""
        _set_invocation(monkeypatch, ["-c"])

        from scalo.config.config import get_app_name

        assert get_app_name() == "app"

    def test_empty_argv0_gives_default(self, monkeypatch):
        """An interactive or embedded interpreter has an empty argv[0]."""
        _set_invocation(monkeypatch, [""])

        from scalo.config.config import get_app_name

        assert get_app_name() == "app"

    def test_dash_m_while_the_package_imports(self, monkeypatch):
        """While ``python -m my_pkg.cli`` locates the module, argv[0] is ``-m`` and argv holds only user args."""
        _set_invocation(
            monkeypatch,
            ["-m", "serve", "--port", "1"],
            orig_argv=["/usr/bin/python3", "-X", "utf8", "-m", "my_pkg.cli", "serve", "--port", "1"],
        )

        from scalo.config.config import get_app_name

        assert get_app_name() == "my-pkg"

    def test_dash_m_joined_form(self, monkeypatch):
        """``-Bmmy_pkg`` names the module in the same token as the flag."""
        _set_invocation(monkeypatch, ["-m", "serve"], orig_argv=["/usr/bin/python3", "-Bmmy_pkg", "serve"])

        from scalo.config.config import get_app_name

        assert get_app_name() == "my-pkg"

    def test_dash_m_while_main_runs(self, monkeypatch):
        """Once ``__main__.py`` runs, argv[0] is its path and ``__main__.__spec__`` names the package."""
        _set_invocation(
            monkeypatch,
            ["/srv/my_pkg/__main__.py", "serve"],
            orig_argv=["/usr/bin/python3", "-m", "my_pkg", "serve"],
            main_spec_name="my_pkg.__main__",
        )

        from scalo.config.config import get_app_name

        assert get_app_name() == "my-pkg"

    def test_script_path_gives_stem(self, monkeypatch):
        """A script or console entry point is named by its stem."""
        _set_invocation(monkeypatch, ["/opt/tools/data_sync.py", "--once"])

        from scalo.config.config import get_app_name

        assert get_app_name() == "data-sync"

    def test_pytest_is_not_an_app_name(self, monkeypatch):
        """Test runners and the bare interpreter are skipped."""
        _set_invocation(monkeypatch, ["/venv/bin/pytest", "tests/"])

        from scalo.config.config import get_app_name

        assert get_app_name() == "app"

    def test_imports_nothing_to_guess_a_name(self, monkeypatch):
        """No installed distribution is listed or imported to guess a name."""
        import importlib.metadata

        def _refuse(*args, **kwargs):
            raise AssertionError("get_app_name() must not list installed distributions")

        monkeypatch.setattr(importlib.metadata, "distributions", _refuse)
        _set_invocation(monkeypatch, ["-c"])

        from scalo.config.config import get_app_name

        before = set(sys.modules)
        assert get_app_name() == "app"
        assert set(sys.modules) - before == set()


class TestAppNameFromRealInterpreter:
    """Run a real interpreter, so argv, orig_argv and __main__ are what CPython sets."""

    @staticmethod
    def _minimal_env(home: Path, extra_path: Path | None = None) -> dict[str, str]:
        env = {"HOME": str(home), "PATH": os.defpath}
        if extra_path is not None:
            env["PYTHONPATH"] = str(extra_path)
        return env

    def test_python_dash_m_package(self, tmp_path):
        """``python -m my_pkg`` resolves to my-pkg from the package import and from __main__."""
        pkg = tmp_path / "src" / "my_pkg"
        pkg.mkdir(parents=True)
        probe = "from scalo.config.config import get_app_name\nprint(get_app_name())\n"
        (pkg / "__init__.py").write_text(probe, encoding="utf-8")
        (pkg / "__main__.py").write_text(probe, encoding="utf-8")
        home = tmp_path / "home"
        home.mkdir()

        result = subprocess.run(
            [sys.executable, "-m", "my_pkg", "serve"],
            cwd=home,
            env=self._minimal_env(home, tmp_path / "src"),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )

        assert result.returncode == 0, result.stderr[-2000:]
        assert result.stdout.split() == ["my-pkg", "my-pkg"]

    def test_import_with_dash_c_writes_nothing_under_home(self, tmp_path):
        """``python -c 'import scalo.config'`` with no APP_NAME names the app "app" and leaves HOME empty."""
        home = tmp_path / "home"
        home.mkdir()

        result = subprocess.run(
            [sys.executable, "-c", "import scalo.config.config as c; print(c.APP_NAME)"],
            cwd=home,
            env=self._minimal_env(home),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )

        assert result.returncode == 0, result.stderr[-2000:]
        assert result.stdout.strip() == "app"
        assert sorted(p.name for p in home.iterdir()) == []


class TestLogFormatDefault:
    """Test log_format default matches scalo-rs's 'auto'."""

    def test_log_format_default_is_auto(self, monkeypatch):
        """Default log_format should be 'auto' (matches scalo-rs)."""
        monkeypatch.delenv("LOG_FORMAT", raising=False)

        from scalo.config.config import get_logging_config

        config = get_logging_config()
        assert config["format"] == "auto"

    def test_log_format_env_override(self, monkeypatch):
        """LOG_FORMAT env var overrides default."""
        monkeypatch.setenv("LOG_FORMAT", "json")

        from scalo.config.config import get_logging_config

        config = get_logging_config()
        assert config["format"] == "json"


class TestLogLevelDefault:
    """Test log_level default matches scalo-rs's 'info'."""

    def test_log_level_default_is_info(self, monkeypatch):
        """Default log_level should be 'INFO' (matches scalo-rs 'info')."""
        monkeypatch.delenv("LOG_LEVEL", raising=False)

        from scalo.config.config import get_logging_config

        config = get_logging_config()
        assert config["level"].lower() == "info"


class TestDotenvCascadeDefault:
    """Test .env cascade is opt-in (disabled by default)."""

    def test_dotenv_cascade_disabled_by_default(self, tmp_path, monkeypatch):
        """Home .env loading must be opt-in (matches scalo-rs load_home_dotenv=false)."""
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        (fake_home / ".env").write_text("PARITY_HOME_DOTENV_PROBE=from-home\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.delenv("DOTENV_CASCADE", raising=False)
        monkeypatch.setenv("PARITY_HOME_DOTENV_PROBE", "")
        monkeypatch.delenv("PARITY_HOME_DOTENV_PROBE")

        from scalo.config import get_config

        get_config(merge_existing=False)

        # Bound first so a failure prints the value, not all of os.environ.
        loaded = os.environ.get("PARITY_HOME_DOTENV_PROBE")
        assert loaded is None


class TestMultiLayerFileDiscovery:
    """Test that config file discovery searches multiple locations."""

    def test_find_config_files_searches_cwd(self, tmp_path, monkeypatch):
        """Should find config files in current directory."""
        monkeypatch.chdir(tmp_path)
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text("key: value\n")

        from scalo.config.config import _find_config_files

        found = _find_config_files("defaults")
        assert str(defaults_file.resolve()) in found

    def test_find_config_files_searches_config_subdir(self, tmp_path, monkeypatch):
        """Should find config files in ./config/ subdirectory."""
        monkeypatch.chdir(tmp_path)
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        settings_file = config_dir / "settings.yaml"
        settings_file.write_text("key: value\n")

        from scalo.config.config import _find_config_files

        found = _find_config_files("settings")
        assert str(settings_file.resolve()) in found

    def test_find_config_files_checks_both_extensions(self, tmp_path, monkeypatch):
        """Should check both .yaml and .yml extensions."""
        monkeypatch.chdir(tmp_path)
        yml_file = tmp_path / "defaults.yml"
        yml_file.write_text("key: value\n")

        from scalo.config.config import _find_config_files

        found = _find_config_files("defaults")
        assert str(yml_file.resolve()) in found

    @pytest.mark.parametrize(
        ("xdg", "found_in"),
        [
            pytest.param("xdg", "xdg", id="absolute-xdg-config-home"),
            pytest.param("", "home", id="empty-falls-back-to-home"),
            pytest.param(None, "home", id="unset-falls-back-to-home"),
            pytest.param("relative/xdg", "home", id="relative-is-ignored"),
        ],
    )
    def test_user_config_dir_follows_xdg_config_home(self, tmp_path, monkeypatch, xdg, found_in):
        """The user location is $XDG_CONFIG_HOME/<app> when that is an absolute path, else ~/.config/<app>."""
        from scalo.config import config as config_module

        work, home, xdg_dir = tmp_path / "work", tmp_path / "home", tmp_path / "xdg"
        work.mkdir()
        for base in (home / ".config", xdg_dir):
            (base / "xdg-probe").mkdir(parents=True)
            (base / "xdg-probe" / "settings.yaml").write_text("k: v\n", encoding="utf-8")
        monkeypatch.chdir(work)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setattr(config_module, "APP_NAME", "xdg-probe")
        if xdg is None:
            monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        else:
            monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir) if xdg == "xdg" else xdg)

        found = config_module._find_config_files("settings")

        expected = (xdg_dir if found_in == "xdg" else home / ".config") / "xdg-probe" / "settings.yaml"
        user_files = [path for path in found if "xdg-probe" in path]
        assert user_files == [str(expected.resolve())]

    def test_find_config_files_no_duplicates(self, tmp_path, monkeypatch):
        """Should not include duplicate paths."""
        monkeypatch.chdir(tmp_path)
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text("key: value\n")

        from scalo.config.config import _find_config_files

        found = _find_config_files("defaults")
        assert len(found) == len(set(found))

    def test_a_symlinked_file_is_found_by_its_own_path(self, tmp_path, monkeypatch):
        """A ConfigMap mounts each file as a symlink through ..data, which a reload must follow when it is swapped."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "..data").mkdir()
        (tmp_path / "..data" / "settings.yaml").write_text("key: value\n", encoding="utf-8")
        (tmp_path / "settings.yaml").symlink_to(Path("..data") / "settings.yaml")

        from scalo.config.config import _find_config_files

        found = _find_config_files("settings")
        assert str(tmp_path / "settings.yaml") in found
        assert str(tmp_path / "..data" / "settings.yaml") not in found

    def test_one_file_reached_from_two_locations_is_found_once(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "defaults.yaml").write_text("key: value\n", encoding="utf-8")
        (tmp_path / "config").symlink_to(".")

        from scalo.config.config import _find_config_files

        found = _find_config_files("defaults")
        assert [path for path in found if path.startswith(str(tmp_path))] == [str(tmp_path / "defaults.yaml")]


_DEFAULTS_YAML = "lst: [1, 2]\ndb:\n  host: d-host\n  port: 1\n  opts: {a: 1, tags: [x]}\n"
_SETTINGS_YAML = "lst: [3]\ndb:\n  port: 2\n  opts: {b: 2, tags: [y]}\n"


def _cascade_files(tmp_path):
    (tmp_path / "defaults.yaml").write_text(_DEFAULTS_YAML, encoding="utf-8")
    (tmp_path / "settings.yaml").write_text(_SETTINGS_YAML, encoding="utf-8")
    return [str(tmp_path / "defaults.yaml"), str(tmp_path / "settings.yaml")]


class TestCascadeMerge:
    """A mapping merges into the layer beneath it, and a list or scalar replaces, across files and env."""

    @pytest.mark.parametrize(
        ("env", "key", "expected"),
        [
            pytest.param({}, "lst", [3], id="file-list-replaces-file-list"),
            pytest.param({"CASC_LST": "[9]"}, "lst", [9], id="env-list-replaces-files"),
            pytest.param({"CASC_LST": "[]"}, "lst", [], id="empty-env-list-replaces"),
            pytest.param({}, "db", {"host": "d-host", "port": 2, "opts": {"a": 1, "b": 2, "tags": ["y"]}}, id="files"),
            pytest.param({"CASC_DB__OPTS__TAGS": '["z"]'}, "db.opts", {"a": 1, "b": 2, "tags": ["z"]}, id="nested-env"),
            pytest.param({"CASC_DB": "{port=3}"}, "db.host", "d-host", id="env-mapping-merges"),
            pytest.param(
                {"CASC_DB": "{port=3}", "CASC_DB__HOST": "e"},
                "db",
                {"host": "e", "port": 3, "opts": {"a": 1, "b": 2, "tags": ["y"]}},
                id="deeper-env-name-wins",
            ),
            pytest.param({"CASC_DB": "5"}, "db", 5, id="env-scalar-replaces-mapping"),
            pytest.param({"CASC_LST": "@merge [9]"}, "lst", [3, 9], id="merge-token-appends"),
            pytest.param({"CASC_DB__PORT": "@del"}, "db.port", None, id="del-token-removes"),
        ],
    )
    def test_get_config(self, tmp_path, monkeypatch, env, key, expected):
        for name, value in env.items():
            monkeypatch.setenv(name, value)

        from scalo.config import get_config

        config = get_config(
            additional_files=_cascade_files(tmp_path), env_prefix="CASC", load_dotenv=False, merge_existing=False
        )

        assert config.get(key) == expected

    @pytest.mark.parametrize(
        ("settings_yaml", "key", "expected"),
        [
            pytest.param("lst: [dynaconf_merge, 3]\n", "lst", [1, 2, 3], id="list-mark-appends"),
            pytest.param("lst: [dynaconf_merge_unique, 2, 3]\n", "lst", [1, 2, 3], id="unique-list-mark"),
            pytest.param(
                "db:\n  opts:\n    tags: [dynaconf_merge, y]\n", "db.opts.tags", ["x", "y"], id="nested-list-mark"
            ),
            pytest.param("db.opts.tags: [dynaconf_merge, y]\n", "db.opts.tags", ["x", "y"], id="dotted-name-list-mark"),
            pytest.param(
                "db:\n  dynaconf_merge: false\n  port: 2\n", "db", {"port": 2}, id="mapping-mark-false-replaces"
            ),
            pytest.param("lst: [3]\n", "lst", [3], id="unmarked-list-replaces"),
        ],
    )
    def test_a_merge_mark_in_a_file_merges_with_the_file_beneath(self, tmp_path, settings_yaml, key, expected):
        files = _cascade_files(tmp_path)
        (tmp_path / "settings.yaml").write_text(settings_yaml, encoding="utf-8")

        from scalo.config import get_config

        config = get_config(additional_files=files, env_prefix="CASC", load_dotenv=False, merge_existing=False)

        assert config.get(key) == expected

    @pytest.mark.parametrize(
        ("merge_existing", "expected"),
        [
            pytest.param(True, "local", id="discovery-reads-local-siblings"),
            pytest.param(False, "named", id="named-alone"),
        ],
    )
    def test_local_siblings_follow_merge_existing(self, tmp_path, monkeypatch, merge_existing, expected):
        named = tmp_path / "named"
        named.mkdir()
        (named / "app.yaml").write_text("tier: named\n", encoding="utf-8")
        (named / "app.local.yaml").write_text("tier: local\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)

        from scalo.config import get_config

        config = get_config(
            additional_files=[str(named / "app.yaml")], load_dotenv=False, merge_existing=merge_existing
        )

        assert config.get("tier") == expected

    def test_a_reload_merges_the_same_way(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CASC_LST", "[9]")

        from scalo.config import get_config

        config = get_config(
            additional_files=_cascade_files(tmp_path), env_prefix="CASC", load_dotenv=False, merge_existing=False
        )
        config.get("lst")
        config.reload()

        assert config.get("lst") == [9]
        assert config.get("db.opts") == {"a": 1, "b": 2, "tags": ["y"]}

    def test_the_module_settings_merge_as_get_config_does(self, tmp_path):
        """The import-time ``settings`` deep-merges mappings and replaces lists, from ./defaults.yaml up."""
        _cascade_files(tmp_path)
        probe = "import json\nfrom scalo.config import settings\nprint(json.dumps([settings.lst, settings.db]))\n"
        env = {
            "HOME": str(tmp_path),
            "PATH": os.defpath,
            "ENV_PREFIX": "CASC",
            "CASC_LST": "[9]",
            "AUTO_DETECT": "false",
        }

        result = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )

        assert result.returncode == 0, result.stderr[-2000:]
        lst, db = json.loads(result.stdout.strip().splitlines()[-1])
        assert lst == [9]
        assert db == {"host": "d-host", "port": 2, "opts": {"a": 1, "b": 2, "tags": ["y"]}}

    def test_files_merge_over_a_default_the_app_set(self, tmp_path):
        """A value set with settings.set() is a default, so a reload lays the files over it."""
        from scalo.config.config import _cascade
        from scalo.config.env_layer import EnvLayer
        from scalo.config.file_layer import FileLayer

        config = _cascade("CASC", FileLayer(tuple(_cascade_files(tmp_path))), EnvLayer("CASC"))
        config.set("db", {"extra": 1, "port": 0})
        config.reload()

        assert config.get("db") == {"extra": 1, "port": 2, "host": "d-host", "opts": {"a": 1, "b": 2, "tags": ["y"]}}


@pytest.mark.parametrize(
    ("yaml_text", "env", "warned"),
    [
        pytest.param("Stra\u00dfe: 1\nSTRASSE: 2\n", {}, ("Stra\u00dfe", "STRASSE"), id="two-file-keys"),
        pytest.param("STRASSE: 1\n", {"CASC_STRA\u00dfE": "2"}, ("STRASSE", "STRA\u00dfE"), id="file-then-env"),
        pytest.param("\u01c4: 1\n\u01c5: 2\n", {}, ("\u01c4", "\u01c5"), id="titlecase-digraph"),
        pytest.param("db.Stra\u00dfe: 1\ndb.STRASSE: 2\n", {}, ("db.Stra\u00dfe", "db.STRASSE"), id="dotted-keys"),
        pytest.param("port: 1\nPORT: 2\n", {}, None, id="ascii-case-folds-quietly"),
        pytest.param("Stra\u00dfe: 1\n", {"CASC_STRA\u00dfE": "2"}, None, id="same-ascii-fold"),
        pytest.param("Stra\u00dfe: 1\nStrasse: 2\n", {}, ("Stra\u00dfe", "Strasse"), id="sharp-s-upper-cases-to-ss"),
    ],
)
def test_keys_one_by_non_ascii_case_warn_naming_both(tmp_path, monkeypatch, caplog, yaml_text, env, warned):
    """Dynaconf upper-cases keys, so a pair scalo-rs keeps apart becomes one: say so, once."""
    import scalo.config.file_layer as file_layer
    from scalo.config.config import _cascade
    from scalo.config.env_layer import EnvLayer
    from scalo.config.file_layer import FileLayer

    monkeypatch.setattr(file_layer, "_warned_folds", set())
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    path = tmp_path / "app.yaml"
    path.write_text(yaml_text, "utf-8")
    caplog.set_level("WARNING", logger=file_layer.__name__)

    config = _cascade("CASC", FileLayer((str(path),)), EnvLayer("CASC"))
    config.reload()

    folds = [record.args for record in caplog.records if record.name == file_layer.__name__]
    assert folds == ([warned] if warned else [])


def test_env_map_keys_one_by_non_ascii_case_warn(monkeypatch, caplog):
    """Two env_map destinations upper-casing to one would overwrite each other, so say so."""
    import scalo.config.file_layer as file_layer
    from scalo.config.env_layer import EnvLayer

    monkeypatch.setattr(file_layer, "_warned_folds", set())
    caplog.set_level("WARNING", logger=file_layer.__name__)

    EnvLayer("CASC", env_map={"A": "db.Stra\u00dfe", "B": "db.STRASSE", "C": "db.strasse"})

    folds = [record.args for record in caplog.records if record.name == file_layer.__name__]
    assert folds == [("db.Stra\u00dfe", "db.STRASSE"), ("db.Stra\u00dfe", "db.strasse")]


class TestGetAppEnvExport:
    """Test that get_app_env is properly exported."""

    def test_get_app_env_importable(self):
        """get_app_env should be importable from scalo.config."""
        from scalo.config import get_app_env

        assert callable(get_app_env)
