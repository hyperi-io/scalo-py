# Project:   scalo
# File:      tests/unit/test_cli_app.py
# Purpose:   Unit tests for the ServiceApp CLI framework
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Unit tests for the ServiceApp CLI framework.

Tests CommonArgs, VersionInfo, error types, and ServiceApp lifecycle
using Typer's CliRunner for CLI integration testing.
"""

import asyncio
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from common.fake_secrets import opaque_secret
from common.log_capture import plain
from typer.testing import CliRunner

from scalo.cli.app import CommonArgs, ServiceApp, _build_typer_app, _is_async_overridden
from scalo.cli.error import (
    CliError,
    ConfigError,
    InvalidArgumentError,
    LoggerError,
    ServiceError,
)
from scalo.cli.version_info import VersionInfo
from scalo.logger import flush, logger
from scalo.logger.scrub import NoOpScrubber
from scalo.plugins import Plugins

runner = CliRunner()

EPHEMERAL_ADDR = "127.0.0.1:0"
"""Bind address for tests that invoke ``run`` with observability served.

``run`` binds the port for real, and the default ``0.0.0.0:9090`` collides with
anything already holding 9090 -- a wildcard bind conflicts with a loopback-only
listener too, so a local Prometheus is enough to fail the test.
"""


class _Settings:
    """Minimal stand-in for a loaded Dynaconf object."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)


def _settings(data: dict[str, Any]) -> _Settings:
    return _Settings(data)


# --- CommonArgs tests ---


class TestCommonArgs:
    def test_effective_log_level_default(self):
        args = CommonArgs()
        assert args.effective_log_level() == "INFO"

    def test_effective_log_level_verbose(self):
        args = CommonArgs(verbose=True)
        assert args.effective_log_level() == "DEBUG"

    def test_effective_log_level_quiet(self):
        args = CommonArgs(quiet=True)
        assert args.effective_log_level() == "ERROR"

    def test_effective_log_level_custom(self):
        args = CommonArgs(log_level="warning")
        assert args.effective_log_level() == "WARNING"

    @pytest.mark.parametrize(
        ("spelling", "level"),
        [
            pytest.param("warn", "WARNING", id="warn"),
            pytest.param("WARNING", "WARNING", id="warning"),
            pytest.param("fatal", "CRITICAL", id="fatal"),
            pytest.param("Critical", "CRITICAL", id="critical"),
            pytest.param(" debug ", "DEBUG", id="padded"),
            pytest.param("1", "ERROR", id="one"),
            pytest.param("5", "TRACE", id="five"),
            pytest.param("success", "SUCCESS", id="loguru-success"),
        ],
    )
    def test_log_level_spellings_scalo_rs_reads(self, spelling, level):
        assert CommonArgs(log_level=spelling).effective_log_level() == level
        assert CommonArgs().effective_log_level(_settings({"logging": {"level": spelling}})) == level

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_blank_log_level_is_unset(self, blank):
        assert CommonArgs(log_level=blank).effective_log_level(_settings({"logging": {"level": "error"}})) == "ERROR"
        assert CommonArgs().effective_log_level(_settings({"logging": {"level": blank}})) == "INFO"

    def test_numeric_config_level(self):
        assert CommonArgs().effective_log_level(_settings({"logging": {"level": 4}})) == "DEBUG"

    @pytest.mark.parametrize("unknown", ["loud", "6", "0"])
    def test_unknown_log_level_fails_logger_start(self, unknown):
        with pytest.raises(LoggerError, match="unknown log level"):
            CommonArgs(log_level=unknown).init_logger()

    def test_verbose_takes_precedence_over_log_level(self):
        args = CommonArgs(log_level="error", verbose=True)
        assert args.effective_log_level() == "DEBUG"

    def test_quiet_takes_precedence_over_log_level(self):
        args = CommonArgs(log_level="debug", quiet=True)
        assert args.effective_log_level() == "ERROR"

    def test_defaults(self):
        args = CommonArgs()
        assert args.config is None
        # None, not "info"/"auto": a default here is indistinguishable from an
        # explicit flag, and would outrank the config cascade permanently.
        assert args.log_level is None
        assert args.log_format is None
        assert args.metrics_addr is None
        assert args.effective_metrics_addr() == "0.0.0.0:9090"
        assert args.verbose is False
        assert args.quiet is False

    @pytest.mark.parametrize(
        ("flag", "config", "expected"),
        [
            pytest.param("127.0.0.1:1", {"metrics": {"address": "127.0.0.1:2"}}, "127.0.0.1:1", id="flag-wins"),
            pytest.param(None, {"metrics": {"address": "127.0.0.1:2"}}, "127.0.0.1:2", id="config"),
            pytest.param("  ", {"metrics": {"address": "127.0.0.1:2"}}, "127.0.0.1:2", id="blank-flag-is-unset"),
            pytest.param(None, {"metrics": {"address": " "}}, "0.0.0.0:9090", id="blank-config-is-unset"),
            pytest.param(None, {}, "0.0.0.0:9090", id="default"),
        ],
    )
    def test_effective_metrics_addr(self, flag, config, expected):
        assert CommonArgs(metrics_addr=flag).effective_metrics_addr(_settings(config)) == expected

    @pytest.mark.parametrize(
        ("flag", "env", "expected"),
        [
            pytest.param("/flag.yaml", {"APP_CONFIG": "/p.yaml", "CLI_CONFIG": "/c.yaml"}, "/flag.yaml", id="flag"),
            pytest.param(None, {"APP_CONFIG": "/p.yaml", "CLI_CONFIG": "/c.yaml"}, "/p.yaml", id="prefixed"),
            pytest.param(None, {"CLI_CONFIG": "/c.yaml"}, "/c.yaml", id="cli-config-fallback"),
            pytest.param(None, {"APP_CONFIG": " ", "CLI_CONFIG": "/c.yaml"}, "/c.yaml", id="blank-prefixed"),
            pytest.param(None, {"OTHER_CONFIG": "/o.yaml"}, None, id="other-prefix"),
            pytest.param(None, {}, None, id="none"),
        ],
    )
    def test_config_path(self, monkeypatch, flag, env, expected):
        for name in ("APP_CONFIG", "CLI_CONFIG", "OTHER_CONFIG"):
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        assert CommonArgs(config=flag).config_path("APP") == expected

    def test_config_path_without_a_prefix_reads_cli_config(self, monkeypatch):
        monkeypatch.setenv("CLI_CONFIG", "/c.yaml")
        monkeypatch.setenv("_CONFIG", "/odd.yaml")
        assert CommonArgs().config_path("") == "/c.yaml"

    def test_unset_level_resolves_to_info(self):
        assert CommonArgs().effective_log_level() == "INFO"
        assert CommonArgs().effective_log_format() == "auto"

    def test_config_supplies_the_level_when_no_flag_is_given(self):
        config = {"logging": {"level": "warning", "format": "json"}}
        args = CommonArgs()
        assert args.effective_log_level(_settings(config)) == "WARNING"
        assert args.effective_log_format(_settings(config)) == "json"

    def test_flag_beats_config(self):
        config = {"logging": {"level": "warning", "format": "json"}}
        args = CommonArgs(log_level="error", log_format="text")
        assert args.effective_log_level(_settings(config)) == "ERROR"
        assert args.effective_log_format(_settings(config)) == "text"

    def test_verbose_beats_config(self):
        config = {"logging": {"level": "error"}}
        assert CommonArgs(verbose=True).effective_log_level(_settings(config)) == "DEBUG"

    def test_quiet_beats_config(self):
        config = {"logging": {"level": "debug"}}
        assert CommonArgs(quiet=True).effective_log_level(_settings(config)) == "ERROR"

    def test_unreadable_config_falls_back_rather_than_raising(self):
        class _Exploding:
            def get(self, *args, **kwargs):
                raise RuntimeError("settings unavailable")

        assert CommonArgs().effective_log_level(_Exploding()) == "INFO"


# --- VersionInfo tests ---


class TestVersionInfo:
    def test_new(self):
        v = VersionInfo("dfe-loader", "1.9.7")
        assert v.name == "dfe-loader"
        assert v.version == "1.9.7"
        assert v.commit is None
        assert v.build_date is None
        assert v.python_version is None
        assert v.platform is None
        assert isinstance(v.scalo_version, str)

    def test_builder_with_commit(self):
        v = VersionInfo("dfe-loader", "1.9.7").with_commit("abc1234")
        assert v.commit == "abc1234"

    def test_builder_with_build_date(self):
        v = VersionInfo("dfe-loader", "1.9.7").with_build_date("2026-03-04")
        assert v.build_date == "2026-03-04"

    def test_builder_with_python_version(self):
        v = VersionInfo("dfe-loader", "1.9.7").with_python_version("3.12.1")
        assert v.python_version == "3.12.1"

    def test_builder_with_python_version_auto(self):
        v = VersionInfo("dfe-loader", "1.9.7").with_python_version()
        assert v.python_version is not None
        assert "." in v.python_version

    def test_builder_with_platform(self):
        v = VersionInfo("dfe-loader", "1.9.7").with_platform("Linux-6.1")
        assert v.platform == "Linux-6.1"

    def test_builder_with_platform_auto(self):
        v = VersionInfo("dfe-loader", "1.9.7").with_platform()
        assert v.platform is not None

    def test_builder_chaining(self):
        v = (
            VersionInfo("dfe-loader", "1.9.7")
            .with_commit("abc1234")
            .with_build_date("2026-03-04")
            .with_python_version("3.12.1")
            .with_platform("Linux-6.1")
        )
        assert v.commit == "abc1234"
        assert v.build_date == "2026-03-04"
        assert v.python_version == "3.12.1"
        assert v.platform == "Linux-6.1"

    def test_short_with_commit(self):
        v = VersionInfo("dfe-loader", "1.9.7").with_commit("abc1234")
        assert v.short() == "dfe-loader 1.9.7 (abc1234)"

    def test_short_without_commit(self):
        v = VersionInfo("dfe-loader", "1.9.7")
        assert v.short() == "dfe-loader 1.9.7"

    def test_display_minimal(self):
        v = VersionInfo("dfe-loader", "1.9.7")
        output = str(v)
        assert "dfe-loader 1.9.7" in output
        assert "scalo:" in output

    def test_display_full(self):
        v = (
            VersionInfo("dfe-loader", "1.9.7")
            .with_commit("abc1234")
            .with_build_date("2026-03-04")
            .with_python_version("3.12.1")
            .with_platform("Linux-6.1")
        )
        output = str(v)
        assert "dfe-loader 1.9.7" in output
        assert "commit:  abc1234" in output
        assert "built:   2026-03-04" in output
        assert "python:  3.12.1" in output
        assert "target:  Linux-6.1" in output
        assert "scalo:" in output


# --- Error type tests ---


class TestCliErrors:
    def test_cli_error_is_exception(self):
        assert issubclass(CliError, Exception)

    def test_config_error_is_cli_error(self):
        assert issubclass(ConfigError, CliError)

    def test_logger_error_is_cli_error(self):
        assert issubclass(LoggerError, CliError)

    def test_service_error_is_cli_error(self):
        assert issubclass(ServiceError, CliError)

    def test_invalid_argument_error_is_cli_error(self):
        assert issubclass(InvalidArgumentError, CliError)

    def test_error_message(self):
        err = ConfigError("missing database.host")
        assert str(err) == "missing database.host"

    def test_catch_cli_error_catches_subtypes(self):
        with pytest.raises(CliError):
            raise ServiceError("boom")


# --- ServiceApp tests ---


class _SyncApp(ServiceApp):
    """Test app with sync run_service."""

    name = "test-sync"
    env_prefix = "TEST_SYNC"

    def __init__(self):
        super().__init__()
        self.ran = False
        self.received_config = None

    def version_info(self) -> VersionInfo:
        return VersionInfo(self.name, "0.1.0").with_commit("test123")

    def run_service(self, config: Any) -> None:
        self.ran = True
        self.received_config = config


class _AsyncApp(ServiceApp):
    """Test app with async run_service_async."""

    name = "test-async"
    env_prefix = "TEST_ASYNC"

    def __init__(self):
        super().__init__()
        self.ran_async = False

    def version_info(self) -> VersionInfo:
        return VersionInfo(self.name, "0.2.0")

    def run_service(self, config: Any) -> None:
        pass

    async def run_service_async(self, config: Any) -> None:
        self.ran_async = True


class _RefusingApp(ServiceApp):
    """Test app whose own validation rejects the loaded settings."""

    name = "test-refusing"
    env_prefix = "TEST_REFUSING"

    def __init__(self):
        super().__init__()
        self.ran = False

    def version_info(self) -> VersionInfo:
        return VersionInfo(self.name, "0.4.0")

    def check_config(self, config: Any) -> None:
        raise ValueError("api.jwt_secret is the known dev placeholder")

    def run_service(self, config: Any) -> None:
        self.ran = True


class _CustomCommandApp(ServiceApp):
    """Test app with custom subcommands."""

    name = "test-custom"
    env_prefix = "TEST_CUSTOM"

    def __init__(self):
        super().__init__()
        self.custom_ran = False

    def version_info(self) -> VersionInfo:
        return VersionInfo(self.name, "0.3.0")

    def run_service(self, config: Any) -> None:
        pass

    def register_commands(self, app: Any) -> None:
        from typer import Argument

        @app.command()
        def greet(name: str = Argument("world", help="Name to greet")):
            """Say hello."""
            print(f"hello {name}")
            self.custom_ran = True


class TestServiceApp:
    def test_subclass_requires_name(self):
        with pytest.raises(TypeError, match="must define 'name'"):

            class _BadApp(ServiceApp):
                env_prefix = "BAD"

                def version_info(self):
                    return VersionInfo("bad", "0.0.0")

                def run_service(self, config):
                    pass

    def test_subclass_requires_env_prefix(self):
        with pytest.raises(TypeError, match="must define 'env_prefix'"):

            class _BadApp(ServiceApp):
                name = "bad"

                def version_info(self):
                    return VersionInfo("bad", "0.0.0")

                def run_service(self, config):
                    pass

    def test_version_command(self):
        app = _SyncApp()
        typer_app = _build_typer_app(app)
        result = runner.invoke(typer_app, ["version"])
        assert result.exit_code == 0
        assert "test-sync 0.1.0" in result.output
        assert "commit:  test123" in result.output
        assert "scalo:" in result.output

    def test_help_shows_subcommands(self):
        app = _SyncApp()
        typer_app = _build_typer_app(app)
        result = runner.invoke(typer_app, ["--help"])
        assert result.exit_code == 0
        assert "run" in result.output
        assert "version" in result.output
        assert "config-check" in result.output

    def test_no_args_shows_help(self):
        app = _SyncApp()
        typer_app = _build_typer_app(app)
        result = runner.invoke(typer_app, [])
        # Typer 0.12+ exits cleanly (0) when no_args_is_help=True and no args given.
        # Older versions (<0.12) returned 2. Accept both for forward compatibility.
        assert result.exit_code in (0, 2)
        assert "run" in result.output

    def test_verbose_and_quiet_mutually_exclusive(self):
        app = _SyncApp()
        typer_app = _build_typer_app(app)
        result = runner.invoke(typer_app, ["run", "--verbose", "--quiet"])
        assert result.exit_code == 1

    def test_custom_subcommands(self):
        app = _CustomCommandApp()
        typer_app = _build_typer_app(app)
        result = runner.invoke(typer_app, ["greet", "derek"])
        assert result.exit_code == 0
        assert "hello derek" in result.output

    def test_is_async_overridden_sync_app(self):
        app = _SyncApp()
        assert _is_async_overridden(app) is False

    def test_is_async_overridden_async_app(self):
        app = _AsyncApp()
        assert _is_async_overridden(app) is True

    def test_metrics_attributes_initialised_on_dfeapp(self):
        """ServiceApp.__init__ sets _metrics and _app_metrics to None."""
        app = _SyncApp()
        assert app._metrics is None
        assert app._app_metrics is None

    def test_metrics_auto_init_after_run(self):
        """After run, _metrics and _app_metrics are set when metrics extra is available."""
        pytest.importorskip("scalo.metrics", reason="metrics extra not installed")

        app = _SyncApp()
        typer_app = _build_typer_app(app)
        result = runner.invoke(typer_app, ["run", "--metrics-addr", EPHEMERAL_ADDR])
        assert result.exit_code == 0
        assert app._metrics is not None
        assert app._app_metrics is not None

    def test_metrics_resource_carries_the_app_name_and_version(self, monkeypatch):
        pytest.importorskip("opentelemetry.sdk", reason="opentelemetry extra not installed")
        for name in ("OTEL_SERVICE_NAME", "SERVICE_VERSION", "METRICS_BACKEND"):
            monkeypatch.delenv(name, raising=False)
        app = _SyncApp()
        result = runner.invoke(_build_typer_app(app), ["run", "--metrics-addr", EPHEMERAL_ADDR])
        assert result.exit_code == 0
        backend = app._metrics._backend
        try:
            attributes = backend._provider._sdk_config.resource.attributes
            assert attributes["service.name"] == "test-sync"
            assert attributes["service.version"] == "0.1.0"
        finally:
            backend.stop_auto_update()

    def test_a_legacy_service_version_is_not_overridden(self, monkeypatch):
        pytest.importorskip("opentelemetry.sdk", reason="opentelemetry extra not installed")
        monkeypatch.setenv("TEST_SYNC_METRICS__OPENTELEMETRY__SERVICE_VERSION", "7.7.7")
        for name in ("SERVICE_VERSION", "OTEL_SERVICE_NAME", "METRICS_BACKEND"):
            monkeypatch.delenv(name, raising=False)
        app = _SyncApp()
        result = runner.invoke(_build_typer_app(app), ["run", "--metrics-addr", EPHEMERAL_ADDR])
        assert result.exit_code == 0, result.output
        backend = app._metrics._backend
        try:
            assert backend._provider._sdk_config.resource.attributes["service.version"] == "7.7.7"
        finally:
            backend.stop_auto_update()

    @pytest.mark.parametrize("names", [[], ["settings.yaml"], ["defaults.yaml", "settings.yaml"]])
    def test_config_check_names_the_settings_files_it_read(self, monkeypatch, tmp_path, names):
        for name in names:
            (tmp_path / name).write_text("currency: AUD\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        for name in ("TEST_SYNC_CONFIG", "CLI_CONFIG"):
            monkeypatch.delenv(name, raising=False)
        result = runner.invoke(_build_typer_app(_SyncApp()), ["config-check"])
        assert result.exit_code == 0
        shown = next(line for line in result.output.splitlines() if line.split()[:1] == ["config"])
        assert [Path(part).name for part in shown.split(maxsplit=1)[1].split(", ")] == (names or ["(defaults)"])

    def test_check_config_can_fail_config_check(self):
        app = _RefusingApp()
        typer_app = _build_typer_app(app)
        result = runner.invoke(typer_app, ["config-check"])
        assert result.exit_code == 1
        assert "jwt_secret is the known dev placeholder" in result.output
        assert "configuration is valid" not in result.output

    def test_check_config_stops_run_before_the_service_starts(self):
        app = _RefusingApp()
        typer_app = _build_typer_app(app)
        result = runner.invoke(typer_app, ["run", "--metrics-addr", EPHEMERAL_ADDR])
        assert result.exit_code == 1
        assert "jwt_secret is the known dev placeholder" in result.output
        assert app.ran is False

    @pytest.mark.parametrize("command", [["config-check"], ["run", "--metrics-addr", EPHEMERAL_ADDR]])
    @pytest.mark.parametrize("failure", ["check_config", "run_service"])
    def test_a_fatal_error_printed_to_stderr_is_scrubbed(self, command, failure):
        password = opaque_secret("dsn")
        dsn = f"postgresql://app:{password}@db.example.com/orders"

        class _LeakyApp(_RefusingApp):
            def check_config(self, config: Any) -> None:
                if failure == "check_config":
                    raise ValueError(f"database.url {dsn} is unreachable")

            def run_service(self, config: Any) -> None:
                raise RuntimeError(f"cannot connect to {dsn}")

        result = runner.invoke(_build_typer_app(_LeakyApp()), command)
        if failure == "run_service" and command[0] == "config-check":
            assert result.exit_code == 0
            return
        assert result.exit_code == 1
        assert "postgresql://app:[CREDENTIAL_FIELD_REDACTED]@" in result.output
        assert password not in result.output

    @pytest.mark.usefixtures("own_logger")
    @pytest.mark.parametrize("where", ["service", "thread", "async", "group", "cancelled"])
    def test_an_uncaught_error_is_logged_with_a_scrubbed_traceback(self, where, monkeypatch, capfd):
        password = opaque_secret("dsn")
        message = f"cannot connect to postgresql://app:{password}@db.example.com/orders"
        # pytest installs a hook of its own, and scalo replaces only Python's.
        monkeypatch.setattr(threading, "excepthook", threading.__excepthook__)
        monkeypatch.setenv("LOG_FORMAT", "json")
        # Only a thread's error is under CRITICAL.
        monkeypatch.setenv("LOG_LEVEL", "ERROR" if where == "thread" else "CRITICAL")
        error = {
            "group": BaseExceptionGroup("stopped", [RuntimeError(message), asyncio.CancelledError()]),
            "cancelled": asyncio.CancelledError(message),
        }.get(where, RuntimeError(message))

        def crash() -> None:
            raise error

        class _Crashes(_SyncApp):
            def run_service(self, config: Any) -> None:
                if where == "service":
                    crash()
                worker = threading.Thread(target=crash, name="refresher")
                worker.start()
                worker.join()

        class _CrashesAsync(_SyncApp):
            async def run_service_async(self, config: Any) -> None:
                crash()

        app = _Crashes() if where in {"service", "thread"} else _CrashesAsync()
        with pytest.raises(SystemExit) as ended:
            app.cli(["run", "--metrics-addr", EPHEMERAL_ADDR])

        assert ended.value.code == (0 if where == "thread" else 1)
        printed = capfd.readouterr().err
        assert password not in printed
        [record] = [json.loads(line) for line in printed.splitlines() if "uncaught error" in line]
        assert record["level"] == "ERROR"
        assert "in crash\n" in record["fields"]["exception"]
        assert "Error: cannot connect to postgresql://app:[" in record["fields"]["exception"]
        assert record["fields"].get("thread_name") == ("refresher" if where == "thread" else None)
        # The record is out before the line that repeats its message.
        after = printed.partition("uncaught error")[2]
        repeated = "thread refresher ended: cannot connect" if where == "thread" else "fatal: "
        assert (printed.count(repeated), after.count(repeated)) == (1, 1)

    @pytest.mark.usefixtures("own_logger")
    def test_a_threads_error_is_reported_where_no_sink_takes_it(self, monkeypatch, capfd):
        password = opaque_secret("dsn")
        monkeypatch.setattr(threading, "excepthook", threading.__excepthook__)

        def crash() -> None:
            raise RuntimeError(f"cannot reach postgresql://app:{password}@db.example.com/orders")

        class _LosesAThread(_SyncApp):
            def run_service(self, config: Any) -> None:
                worker = threading.Thread(target=crash, name="refresher")
                worker.start()
                worker.join()

        with pytest.raises(SystemExit):
            _LosesAThread().cli(["run", "--log-level", "critical", "--metrics-addr", EPHEMERAL_ADDR])
        printed = plain(capfd.readouterr().err)
        assert "thread refresher ended: cannot reach postgresql://app:[" in " ".join(printed.split())
        assert password not in printed

    @pytest.mark.usefixtures("own_logger")
    @pytest.mark.parametrize("command", [["config-check"], ["run", "--metrics-addr", EPHEMERAL_ADDR]])
    @pytest.mark.parametrize(
        ("taken", "says"),
        [
            pytest.param("instance", None, id="set-on-the-instance"),
            pytest.param([], "must return a scalo.plugins.Plugins, not a list", id="a-class-attribute"),
            pytest.param(lambda _self: ["mine"], "must return a scalo.plugins.Plugins, not a list", id="a-method"),
        ],
    )
    def test_an_app_with_a_plugins_of_its_own(self, command, taken, says):
        class _App(_SyncApp):
            def __init__(self) -> None:
                super().__init__()
                if taken == "instance":
                    self.__dict__["plugins"] = ["mine"]

        if taken != "instance":
            setattr(_App, "plugins", taken)  # noqa: B010 -- ty refuses the assignment, which is the point
        result = runner.invoke(_build_typer_app(_App()), command)
        assert result.exit_code == (1 if says else 0), result.output
        assert (says or "") in " ".join(plain(result.output).split())

    @pytest.mark.usefixtures("own_logger")
    @pytest.mark.parametrize(
        "command", [["config-check"], ["run", "--metrics-addr", EPHEMERAL_ADDR], ["plugins", "check"]]
    )
    def test_the_plugins_hook_runs_once_a_command(self, command):
        class _KeepsOneRegistry(_SyncApp):
            held = Plugins()

            def plugins(self) -> Plugins:
                self.held.register_scrubber("staff_names", lambda _section: NoOpScrubber())
                return self.held

        result = runner.invoke(_build_typer_app(_KeepsOneRegistry()), [*command, "--log-level", "error"])
        assert "staff_names" in _KeepsOneRegistry.held.scrubber
        assert "already registered" not in result.output
        # This scrubber masks nothing, which the check fails it for.
        assert result.exit_code == (1 if command[0] == "plugins" else 0), result.output
        assert os.environ["LOG_LEVEL"] == "ERROR"

    @pytest.mark.usefixtures("own_logger")
    @pytest.mark.parametrize("before_run", [True, False], ids=["set-before-run", "set-while-running"])
    def test_an_apps_own_thread_hook_gets_the_error(self, before_run, monkeypatch):
        seen = []
        monkeypatch.setattr(threading, "excepthook", threading.__excepthook__)

        def own_hook(args: threading.ExceptHookArgs) -> None:
            seen.append(args.exc_type)

        class _HasAHook(_SyncApp):
            def run_service(self, config: Any) -> None:
                if not before_run:
                    monkeypatch.setattr(threading, "excepthook", own_hook)
                crash_a_thread()

        def crash_a_thread() -> None:
            worker = threading.Thread(target=lambda: 1 / 0)
            worker.start()
            worker.join()

        if before_run:
            monkeypatch.setattr(threading, "excepthook", own_hook)
        with pytest.raises(SystemExit):
            _HasAHook().cli(["run", "--metrics-addr", EPHEMERAL_ADDR])

        crash_a_thread()
        assert seen == [ZeroDivisionError] * 2

    @pytest.mark.usefixtures("own_logger")
    def test_a_thread_that_outlives_the_run_is_still_scrubbed(self, monkeypatch, capfd):
        password = opaque_secret("dsn")
        monkeypatch.setattr(threading, "excepthook", threading.__excepthook__)
        ended = threading.Event()

        def crash() -> None:
            assert ended.wait(timeout=60)
            raise RuntimeError(f"cannot reach postgresql://app:{password}@db.example.com/orders")

        worker = threading.Thread(target=crash)

        class _LeavesAThread(_SyncApp):
            def run_service(self, config: Any) -> None:
                worker.start()

        with pytest.raises(SystemExit):
            _LeavesAThread().cli(["run", "--metrics-addr", EPHEMERAL_ADDR])
        ended.set()
        worker.join()
        flush()
        printed = capfd.readouterr().err
        assert "a thread ended on an uncaught error" in printed
        assert password not in printed

    @pytest.mark.usefixtures("own_logger")
    def test_an_error_with_no_message_is_named(self, capfd):
        class _SaysNothing(_SyncApp):
            def run_service(self, config: Any) -> None:
                raise RuntimeError

        with pytest.raises(SystemExit):
            _SaysNothing().cli(["run", "--metrics-addr", EPHEMERAL_ADDR])
        assert "fatal: RuntimeError" in capfd.readouterr().err

    @pytest.mark.usefixtures("own_logger")
    def test_a_thread_that_exits_on_purpose_logs_nothing(self, monkeypatch, capfd):
        monkeypatch.setattr(threading, "excepthook", threading.__excepthook__)

        class _Exits(_SyncApp):
            def run_service(self, config: Any) -> None:
                worker = threading.Thread(target=sys.exit)
                worker.start()
                worker.join()

        with pytest.raises(SystemExit, match="^0$"):
            _Exits().cli(["run", "--metrics-addr", EPHEMERAL_ADDR])
        flush()
        assert "uncaught" not in capfd.readouterr().err

    @pytest.mark.usefixtures("own_logger")
    def test_an_error_before_the_logger_is_up_is_one_scrubbed_line(self, capfd):
        password = opaque_secret("dsn")

        class _NoVersion(_SyncApp):
            def version_info(self) -> VersionInfo:
                raise RuntimeError(f"cannot read postgresql://app:{password}@db.example.com/orders")

        logged = []
        sink = logger.add(logged.append)
        try:
            with pytest.raises(SystemExit) as ended:
                _NoVersion().cli(["run"])
        finally:
            logger.remove(sink)
        printed = plain(capfd.readouterr().err)
        assert ended.value.code == 1
        assert "fatal: cannot read postgresql://app:[" in " ".join(printed.split())
        assert password not in printed
        assert not [line for line in logged if "uncaught" in line]

    def test_default_check_config_accepts_anything(self):
        app = _SyncApp()
        typer_app = _build_typer_app(app)
        result = runner.invoke(typer_app, ["config-check"])
        assert result.exit_code == 0
        assert "configuration is valid" in result.output

    def test_config_check_reports_the_address_run_would_bind(self):
        app = _SyncApp()
        typer_app = _build_typer_app(app)
        result = runner.invoke(typer_app, ["config-check", "--metrics-addr", "127.0.0.1:19099"])
        assert result.exit_code == 0
        assert "127.0.0.1:19099" in result.output
        assert "0.0.0.0:9090" not in result.output

    def test_config_check_reads_the_prefixed_config_file_and_its_metrics_address(self, monkeypatch, tmp_path):
        config_file = tmp_path / "service.yaml"
        config_file.write_text("metrics:\n  address: 127.0.0.1:19096\n")
        for name in ("METRICS_ADDR", "CLI_CONFIG"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("TEST_SYNC_CONFIG", str(config_file))
        result = runner.invoke(_build_typer_app(_SyncApp()), ["config-check"])
        assert result.exit_code == 0
        assert str(config_file) in result.output
        assert "127.0.0.1:19096" in result.output

    def test_config_check_reads_metrics_addr_from_the_env(self, monkeypatch):
        monkeypatch.setenv("METRICS_ADDR", "127.0.0.1:19098")
        app = _SyncApp()
        typer_app = _build_typer_app(app)
        result = runner.invoke(typer_app, ["config-check"])
        assert result.exit_code == 0
        assert "127.0.0.1:19098" in result.output
