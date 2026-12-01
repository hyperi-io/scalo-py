#  Project:   scalo
#  File:      tests/unit/test_cli_settings_adoption.py
#  Purpose:   Code that reads the module-level settings sees a ServiceApp's prefix and --config file
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED
"""The version check, span export, the expression profile and the Kafka health
thresholds read the module-level ``settings``. A ``ServiceApp`` loads its config
under its own ``env_prefix`` and ``--config`` file, so these run a live app and
read each of the four from inside ``run_service``.
"""

import pytest
import yaml

from scalo.cli import ServiceApp, VersionInfo
from scalo.config import ConfigReloader, adopt_config, get_config, settings
from scalo.expression import profile as expression_profile

PREFIX = "ADOPTPFX"


class _SettingsApp(ServiceApp):
    """Reads the four settings consumers while running."""

    name = "settings-adoption-app"
    env_prefix = PREFIX
    serve_observability = False

    def version_info(self) -> VersionInfo:
        return VersionInfo(self.name, "0.1.0")

    def run_service(self, config) -> None:
        from scalo.kafka.health import _get_health_config
        from scalo.otel_tracing import config_from_cascade
        from scalo.version_check.checker import VersionCheckConfig

        self.seen = {
            "settings_is_config": config is settings,
            "allow_regex": expression_profile.cascade_profile().allow_regex,
            "sample_ratio": config_from_cascade().sample_ratio,
            "api_url": VersionCheckConfig().api_url,
            "lag_threshold": _get_health_config()["lag_threshold"],
        }


DEFAULTS = {"allow_regex": False, "sample_ratio": 0.05, "api_url": None, "lag_threshold": 10000}


@pytest.fixture(autouse=True)
def _fresh_expression_latch():
    """The profile is kept for the life of the process once read, so clear it around each test."""
    expression_profile._LATCH.profile = None
    yield
    expression_profile._LATCH.profile = None


def _run(argv: list[str]) -> dict:
    app = _SettingsApp()
    with pytest.raises(SystemExit) as exc:
        app.cli(argv)
    assert exc.value.code in (0, None), f"service exited {exc.value.code}"
    return app.seen


def test_nothing_set_reads_the_defaults():
    seen = _run(["run"])

    assert {key: seen[key] for key in DEFAULTS} == DEFAULTS
    assert seen["settings_is_config"]


def test_a_config_file_reaches_all_four(tmp_path):
    path = tmp_path / "app.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "expression": {"allow_regex": True},
                "otel_tracing": {"sample_ratio": 0.5},
                "version_check": {"api_url": "https://from-file.invalid/check"},
                "kafka": {"health": {"lag_threshold": 777}},
            }
        ),
        encoding="utf-8",
        newline="\n",
    )

    seen = _run(["run", "--config", str(path)])

    assert seen["allow_regex"] is True
    assert seen["sample_ratio"] == 0.5
    assert seen["api_url"] == "https://from-file.invalid/check"
    assert seen["lag_threshold"] == 777


def test_the_apps_env_prefix_reaches_all_four(monkeypatch):
    monkeypatch.setenv(f"{PREFIX}_EXPRESSION__ALLOW_REGEX", "true")
    monkeypatch.setenv(f"{PREFIX}_OTEL_TRACING__SAMPLE_RATIO", "0.25")
    monkeypatch.setenv(f"{PREFIX}_VERSION_CHECK__API_URL", "https://from-env.invalid/check")
    monkeypatch.setenv(f"{PREFIX}_KAFKA__HEALTH__LAG_THRESHOLD", "555")

    seen = _run(["run"])

    assert seen["allow_regex"] is True
    assert seen["sample_ratio"] == 0.25
    assert seen["api_url"] == "https://from-env.invalid/check"
    assert seen["lag_threshold"] == 555


def test_bare_env_keys_no_longer_reach_an_app_with_a_prefix(monkeypatch):
    monkeypatch.setenv("EXPRESSION__ALLOW_REGEX", "true")
    monkeypatch.setenv("OTEL_TRACING__SAMPLE_RATIO", "0.25")
    monkeypatch.setenv("VERSION_CHECK__API_URL", "https://bare.invalid/check")
    monkeypatch.setenv("KAFKA__HEALTH__LAG_THRESHOLD", "555")

    seen = _run(["run"])

    assert {key: seen[key] for key in DEFAULTS} == DEFAULTS


class _WholeConfigApp(ServiceApp):
    """Records which layer each key came from while running."""

    name = "whole-config-app"
    env_prefix = PREFIX
    serve_observability = False

    def version_info(self) -> VersionInfo:
        return VersionInfo(self.name, "0.1.0")

    def run_service(self, config) -> None:
        import os

        self.seen = {key: config.get(key) for key in ("named", "base", "envfile", "defaults", "dotenv", "env")}
        self.seen["dotenv_in_environ"] = os.environ.get("WHOLE_CONFIG_DOTENV_PROBE")
        args = self._common_args
        self.seen["flags"] = (
            args.effective_log_level(config),
            args.effective_log_format(config),
            args.effective_metrics_addr(config),
        )


_EVERY_LAYER = {
    "named": None,
    "base": "settings",
    "envfile": "development",
    "defaults": "defaults",
    "dotenv": "dotenv",
    "env": "env",
    "dotenv_in_environ": "loaded",
    "flags": ("DEBUG", "text", "127.0.0.1:7002"),
}
_NAMED_ONLY = {**_EVERY_LAYER, "named": "named", "base": None, "envfile": None, "defaults": None, "dotenv": None}
_NAMED_ONLY["dotenv_in_environ"] = None
_NAMED_ONLY["flags"] = ("WARNING", "json", "127.0.0.1:7001")
_NAMED_FILE = "named: named\nlogger: {level: warning, format: json}\nmetrics: {address: '127.0.0.1:7001'}\n"


@pytest.mark.parametrize(
    ("argv", "env", "dotenv", "expected"),
    [
        pytest.param(["run"], {}, "", _EVERY_LAYER, id="no-file-reads-every-layer"),
        pytest.param(["run", "--config", "named.yaml"], {}, "", _NAMED_ONLY, id="flag"),
        pytest.param(["run", "--config=named.yaml"], {}, "", _NAMED_ONLY, id="flag-with-equals"),
        pytest.param(
            ["run", "-vcnamed.yaml"],
            {},
            "",
            {**_NAMED_ONLY, "flags": ("DEBUG", "json", "127.0.0.1:7001")},
            id="short-flags",
        ),
        pytest.param(["run"], {f"{PREFIX}_CONFIG": "named.yaml"}, "", _NAMED_ONLY, id="prefixed-env"),
        pytest.param(["run"], {"CLI_CONFIG": "named.yaml"}, "", _NAMED_ONLY, id="cli-config-env"),
        pytest.param(
            ["run", "--config", "named.yaml"],
            {"LOG_LEVEL": "error", "LOG_FORMAT": "text", "METRICS_ADDR": "127.0.0.1:7004"},
            "",
            {**_NAMED_ONLY, "flags": ("ERROR", "text", "127.0.0.1:7004")},
            id="real-env-beats-the-file",
        ),
        pytest.param(
            ["run", "--config", "named.yaml", "--log-level", "critical", "--metrics-addr", "127.0.0.1:7003"],
            {},
            "",
            {**_NAMED_ONLY, "flags": ("CRITICAL", "json", "127.0.0.1:7003")},
            id="flags-beat-the-file",
        ),
        pytest.param(
            ["run"], {}, f"{PREFIX}_CONFIG=named.yaml\nCLI_CONFIG=named.yaml\n", _EVERY_LAYER, id="dotenv-names-no-file"
        ),
    ],
)
def test_a_named_config_file_is_the_whole_config(tmp_path, monkeypatch, argv, env, dotenv, expected):
    """Standard locations, settings.{env}.yaml and .env are off once a file is named. Flags and env vars still apply."""
    (tmp_path / "defaults.yaml").write_text("defaults: defaults\nbase: defaults\n", encoding="utf-8")
    (tmp_path / "settings.yaml").write_text("base: settings\n", encoding="utf-8")
    (tmp_path / "settings.development.yaml").write_text("envfile: development\n", encoding="utf-8")
    (tmp_path / "named.yaml").write_text(_NAMED_FILE, encoding="utf-8")
    (tmp_path / ".env").write_text(
        f"{PREFIX}_DOTENV=dotenv\nWHOLE_CONFIG_DOTENV_PROBE=loaded\n"
        f"LOG_LEVEL=debug\nLOG_FORMAT=text\nMETRICS_ADDR=127.0.0.1:7002\n{dotenv}",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    cleared = ("APP_ENV", "ENVIRONMENT", "ENV", "CLI_CONFIG", f"{PREFIX}_CONFIG", f"{PREFIX}_DOTENV")
    for name in (*cleared, "WHOLE_CONFIG_DOTENV_PROBE", "LOG_LEVEL", "LOG_FORMAT", "METRICS_ADDR"):
        # Set first, so monkeypatch also removes a value the .env load leaves.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setenv(f"{PREFIX}_ENV", "env")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    app = _WholeConfigApp()

    with pytest.raises(SystemExit) as exc:
        app.cli(argv)

    assert exc.value.code in (0, None)
    assert app.seen == expected


def test_adopt_config_keeps_the_identity_of_settings():
    before = settings
    adopted = adopt_config(get_config(env_prefix=PREFIX, load_dotenv=False))

    assert adopted is before


def test_a_reload_keeps_the_adopted_prefix(monkeypatch):
    adopt_config(get_config(env_prefix=PREFIX, load_dotenv=False))
    assert settings.get("kafka.health.lag_threshold") is None
    monkeypatch.setenv(f"{PREFIX}_KAFKA__HEALTH__LAG_THRESHOLD", "321")
    monkeypatch.setenv("KAFKA__HEALTH__LAG_THRESHOLD", "999")

    assert ConfigReloader().reload_now()

    assert settings.get("kafka.health.lag_threshold") == 321


def test_a_reload_picks_up_an_edit_to_the_adopted_file(tmp_path):
    path = tmp_path / "app.yaml"
    path.write_text(yaml.safe_dump({"kafka": {"health": {"lag_threshold": 1}}}), encoding="utf-8", newline="\n")
    adopt_config(get_config(additional_files=[str(path)], env_prefix=PREFIX, load_dotenv=False))
    assert settings.get("kafka.health.lag_threshold") == 1

    path.write_text(yaml.safe_dump({"kafka": {"health": {"lag_threshold": 2}}}), encoding="utf-8", newline="\n")

    assert ConfigReloader().reload_now()
    assert settings.get("kafka.health.lag_threshold") == 2
