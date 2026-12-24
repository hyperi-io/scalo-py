#  Project:   scalo
#  File:      tests/unit/test_ignored_settings.py
#  Purpose:   A value that can't be read warns under run and fails config-check
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED
"""``run`` falls back on a value it can't read and says so, and ``config-check`` fails and names it."""

import json
import os
import subprocess
import sys

import pytest

from scalo._env_compat import control_flag
from scalo._ignored import ignored_settings
from scalo.cli import ServiceApp, VersionInfo
from scalo.kafka.health import _get_health_config
from scalo.secrets.manager import _vault_timeout


class _App(ServiceApp):
    name = "ignored-app"
    env_prefix = "IGNORED"

    def version_info(self) -> VersionInfo:
        return VersionInfo(self.name, "0.1.0")

    def run_service(self, config) -> None:
        print("service ran")


@pytest.fixture(autouse=True)
def _plain_env(monkeypatch, tmp_path):
    """Start from no log settings, in a directory with no settings file."""
    for name in ("LOG_LEVEL", "LOG_FORMAT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)


def _config_check(capsys, *flags: str) -> tuple[int, str]:
    with pytest.raises(SystemExit) as exc:
        _App().cli(["config-check", *flags])
    # The console wraps at the terminal width.
    return int(exc.value.code or 0), " ".join(capsys.readouterr().err.split())


UNREADABLE = [
    ("IGNORED_LOGGER__FORMAT", "nonsense", "logger.format"),
    ("LOG_FORMAT", "nonsense", "logger.format"),
    ("IGNORED_LOGGER__MAX_LINE_BYTES", "nonsense", "logger.max_line_bytes"),
    ("IGNORED_LOGGER__MAX_LINE_BYTES", "-1", "logger.max_line_bytes"),
    ("IGNORED_LOGGER__BUFFER__ENABLED", "nonsense", "logger.buffer.enabled"),
    ("IGNORED_LOGGER__BUFFER__MAX_RECORDS", "nonsense", "logger.buffer.max_records"),
    ("IGNORED_LOGGER__SCRUB__METRICS_TYPE_CARDINALITY_CAP", "nonsense", "logger.scrub.metrics_type_cardinality_cap"),
    ("LOG_THROTTLE_ENABLED", "nonsense", "LOG_THROTTLE_ENABLED"),
    ("LOG_THROTTLE_RATE", "nonsense", "LOG_THROTTLE_RATE"),
    ("IGNORED_OTEL_TRACING__ENABLED", "nonsense", "otel_tracing.enabled"),
    ("IGNORED_OTEL_TRACING__SAMPLE_RATIO", "nonsense", "otel_tracing.sample_ratio"),
    ("IGNORED_OTEL_TRACING__PROTOCOL", "nonsense", "otel_tracing.protocol"),
    ("IGNORED_OTEL_TRACING__EXPORT_TIMEOUT_MS", "nonsense", "otel_tracing.export_timeout_ms"),
    ("OTEL_TRACES_SAMPLER_ARG", "nonsense", "OTEL_TRACES_SAMPLER_ARG"),
    ("OTEL_EXPORTER_OTLP_PROTOCOL", "nonsense", "OTEL_EXPORTER_OTLP_PROTOCOL"),
    ("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", "nonsense", "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL"),
    ("OTEL_EXPORTER_OTLP_METRICS_PROTOCOL", "nonsense", "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL"),
    ("IGNORED_METRICS_BACKEND", "nonsense", "metrics.backend"),
    ("IGNORED_METRICS__OTEL__PROTOCOL", "nonsense", "metrics.otel.protocol"),
    ("IGNORED_METRICS__OTEL__EXPORT_INTERVAL_MILLIS", "nonsense", "metrics.otel.export_interval_millis"),
    ("OTEL_METRIC_EXPORT_TIMEOUT", "nonsense", "OTEL_METRIC_EXPORT_TIMEOUT"),
    ("IGNORED_VERSION_CHECK__ENABLED", "nonsense", "version_check.enabled"),
    ("IGNORED_VERSION_CHECK__TIMEOUT", "nonsense", "version_check.timeout"),
]


@pytest.mark.parametrize(("name", "value", "setting"), UNREADABLE, ids=[f"{n}={v}" for n, v, _ in UNREADABLE])
def test_config_check_names_a_value_run_would_ignore(monkeypatch, capsys, name, value, setting):
    monkeypatch.setenv(name, value)

    # --quiet drops the warning, and the check still fails.
    code, err = _config_check(capsys, "--quiet")

    assert code == 1
    assert f"the value of {setting} can't be read" in err
    assert value not in err


def test_config_check_names_every_unreadable_value(monkeypatch, capsys):
    monkeypatch.setenv("IGNORED_LOGGER__MAX_LINE_BYTES", "nonsense")
    monkeypatch.setenv("IGNORED_OTEL_TRACING__SAMPLE_RATIO", "nonsense")

    code, err = _config_check(capsys)

    assert code == 1
    assert "the value of logger.max_line_bytes, otel_tracing.sample_ratio can't be read" in err


@pytest.mark.parametrize(
    ("name", "value", "reason"),
    [
        ("METRICS_ADDR", "host:nonsense", "invalid port in bind address"),
        ("IGNORED_METRICS__OTEL__ENABLED", "nonsense", "metrics.otel.enabled: 'nonsense' is not a boolean"),
    ],
)
def test_config_check_rejects_what_run_rejects(monkeypatch, capsys, name, value, reason):
    monkeypatch.setenv(name, value)

    code, err = _config_check(capsys)

    assert code == 1
    assert reason in err


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("IGNORED_OTHER", os.fsdecode(b"a\xff")),
        ("IGNORED_LOGGER__BUFFER__ENABLED", "Off"),
        ("LOG_THROTTLE_ENABLED", "false"),
        ("LOG_THROTTLE_RATE", ""),
        ("IGNORED_OTEL_TRACING__ENABLED", "no"),
        ("IGNORED_METRICS_BACKEND", "prometheus"),
        ("OTEL_EXPORTER_OTLP_PROTOCOL", "http/json"),
    ],
)
def test_config_check_passes_a_readable_config(monkeypatch, capsys, name, value):
    monkeypatch.setenv(name, value)

    code, err = _config_check(capsys)

    assert code == 0, err


def test_a_later_check_in_the_process_starts_clean(monkeypatch, capsys):
    monkeypatch.setenv("IGNORED_LOGGER__MAX_LINE_BYTES", "nonsense")
    assert _config_check(capsys)[0] == 1
    assert _config_check(capsys)[0] == 1, "the second check has to see it too"

    monkeypatch.delenv("IGNORED_LOGGER__MAX_LINE_BYTES")
    assert _config_check(capsys)[0] == 0


@pytest.mark.parametrize(
    ("name", "read", "used"),
    [
        ("IGNORED_FLAG", lambda: control_flag("IGNORED_FLAG", default=True), False),
        ("VAULT_CLIENT_TIMEOUT", _vault_timeout, 60),
        ("KAFKA_HEALTH_LAG_THRESHOLD", lambda: _get_health_config()["lag_threshold"], 10000),
        ("KAFKA_HEALTH_IMBALANCE_RATIO", lambda: _get_health_config()["imbalance_ratio"], 3.0),
    ],
)
def test_a_value_read_outside_the_check_warns_once(monkeypatch, caplog, name, read, used):
    monkeypatch.setenv(name, "nonsense")

    assert read() == used
    assert read() == used

    assert ignored_settings() == [name]
    assert [r.getMessage() for r in caplog.records if name in r.getMessage()] == [
        next(m for m in caplog.messages if m.startswith(f"{name}: 'nonsense' is not ") and m.endswith(f"using {used}"))
    ]


SCRIPT = """
from scalo.cli import ServiceApp, VersionInfo

class App(ServiceApp):
    name = "held-app"
    env_prefix = "HELD"
    serve_observability = False
    def version_info(self): return VersionInfo("held-app", "0.1.0")
    def run_service(self, config): print("service ran")

App().cli(["run", *__import__("sys").argv[1:]])
"""


def _run_in_a_new_process(tmp_path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    """Run the app in a process with no logging set up, which pytest's never is."""
    return subprocess.run(
        [sys.executable, "-c", SCRIPT, *args],
        env={
            **{name: value for name, value in os.environ.items() if name in ("PATH", "HOME", "SYSTEMROOT")},
            "PYTHONPATH": os.pathsep.join(sys.path),
            "APP_ENV": "development",
            "OTEL_EXPORTER_OTLP_ENDPOINT": " ",
            "HELD_VERSION_CHECK__ENABLED": "false",
            "LOG_FORMAT": "json",
            **env,
        },
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def test_run_logs_what_it_warned_about_before_the_logger(tmp_path):
    done = _run_in_a_new_process(
        tmp_path,
        HELD_OTHER=os.fsdecode(b"a\xff"),
        HELD_LOGGING__MAX_LINE_BYTES="nonsense",
    )

    assert done.returncode == 0, done.stderr
    assert "service ran" in done.stdout
    warnings = [line for line in map(json.loads, done.stderr.splitlines()) if line["level"] == "WARN"]
    messages = [line["fields"]["message"] for line in warnings]
    for part in ("HELD_OTHER is not UTF-8", "`logging` is renamed `logger`", "logger.max_line_bytes: 'nonsense'"):
        assert len([m for m in messages if part in m]) == 1, messages


def test_a_config_that_fails_to_load_still_shows_its_warnings(tmp_path):
    done = _run_in_a_new_process(tmp_path, HELD_CONFIG=os.fsdecode(b"a\xff"), CLI_CONFIG="missing.yaml")

    assert done.returncode == 1
    assert "HELD_CONFIG is not UTF-8" in done.stderr
    assert "config file not found" in done.stderr
    assert "service ran" not in done.stdout
