#  Project:   scalo
#  File:      tests/unit/test_config_renames.py
#  Purpose:   Renamed config sections and keys read under both names for one release
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Tests for the ``logger``, ``metrics.otel`` and ``otel_tracing.*_ms`` renames."""

import pytest

from scalo import _aliases
from scalo._aliases import renamed_key, renamed_section
from scalo.cli.app import CommonArgs
from scalo.metrics.opentelemetry_backend import otel_section
from scalo.otel_tracing import config_from_cascade


@pytest.fixture
def warnings_seen(monkeypatch, caplog):
    """Return a function that lists the rename warnings logged so far."""
    monkeypatch.setattr(_aliases, "_warned", set())
    caplog.set_level("WARNING", logger=_aliases.__name__)
    return lambda: [record.getMessage() for record in caplog.records if record.name == _aliases.__name__]


class _Settings(dict):
    """A settings stand-in: a dict with Dynaconf's ``get``."""


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        pytest.param({"logger": {"level": "error"}}, "ERROR", id="new-name"),
        pytest.param({"logging": {"level": "error"}}, "ERROR", id="old-name"),
        pytest.param({"logger": {"level": "debug"}, "logging": {"level": "error"}}, "DEBUG", id="new-wins"),
        pytest.param({"logger": {}, "logging": {"LEVEL": "error"}}, "ERROR", id="old-upper-case-key"),
    ],
)
def test_logger_section(config, expected):
    assert CommonArgs().effective_log_level(_Settings(config)) == expected


def test_the_old_name_warns_once(warnings_seen):
    for _ in range(3):
        renamed_section({}, {"level": "info"}, "logger", "logging")
    assert len([w for w in warnings_seen() if "`logging` is renamed `logger`" in w]) == 1


def test_the_new_name_alone_warns_nothing_and_comes_back_as_is(warnings_seen):
    section = {"level": "info"}
    assert renamed_section(section, None, "logger", "logging") is section
    assert warnings_seen() == []


@pytest.mark.parametrize(
    ("metrics", "expected"),
    [
        pytest.param({"otel": {"export_interval_secs": 30, "export_timeout_secs": 5}}, (30_000, 5_000), id="seconds"),
        pytest.param({"otel": {"export_interval_secs": 0.5}}, (500, None), id="fraction"),
        pytest.param({"opentelemetry": {"export_interval_millis": 20_000}}, (20_000, None), id="old-millis"),
        pytest.param(
            {"otel": {"export_interval_secs": 30}, "opentelemetry": {"export_interval_millis": 20_000}},
            (30_000, None),
            id="new-wins",
        ),
    ],
)
def test_metrics_otel_section(metrics, expected):
    section = otel_section(metrics)
    assert (section.get("export_interval_millis"), section.get("export_timeout_millis")) == expected


@pytest.mark.parametrize(
    ("tracing", "expected"),
    [
        pytest.param({"batch_scheduled_delay_ms": 100, "export_timeout_ms": 200}, (100, 200), id="new-keys"),
        pytest.param({"batch_scheduled_delay_millis": 300, "export_timeout_millis": 400}, (300, 400), id="old-keys"),
        pytest.param({"export_timeout_ms": 1, "export_timeout_millis": 2}, (5_000, 1), id="new-wins"),
    ],
)
def test_otel_tracing_keys(tracing, expected):
    config = config_from_cascade(_Settings({"otel_tracing": tracing}))
    assert (config.batch_scheduled_delay_millis, config.export_timeout_millis) == expected


def test_renamed_key_returns_none_when_neither_is_set():
    assert renamed_key({}, "a_ms", "a_millis", "x") is None


def test_nested_sections_merge_key_by_key():
    merged = renamed_section(
        {"scrub": {"observe_only": True}},
        {"scrub": {"enabled": False, "pii": {"email": False}}, "level": "info"},
        "logger",
        "logging",
    )
    assert merged == {"scrub": {"observe_only": True, "enabled": False, "pii": {"email": False}}, "level": "info"}
