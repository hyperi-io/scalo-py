"""Tests for scalo._env_compat -- bare-by-default, app-configurable env prefix.

The library hard-codes no brand into env vars: names are bare by default and
gain a single app-supplied prefix (``DFE`` -> ``DFE_DEBUG``). There is no
legacy ``HYPERI_*`` fallback.
"""

import logging
import os
import sys

import pytest

import scalo._env_compat as ec
from scalo._env_compat import control_flag, control_var, env_prefix, lower_keys, set_control_var, set_env_prefix
from scalo.config import get_config


@pytest.fixture(autouse=True)
def _reset_prefix(monkeypatch):
    """Reset the programmatic prefix override and the bare ENV_PREFIX var."""
    monkeypatch.setattr(ec, "_prefix_override", None)
    monkeypatch.delenv("ENV_PREFIX", raising=False)
    yield
    monkeypatch.setattr(ec, "_prefix_override", None)


def test_bare_by_default(monkeypatch):
    monkeypatch.setenv("DEBUG", "1")
    assert env_prefix() == ""
    assert control_var("DEBUG") == "1"


def test_default_when_unset(monkeypatch):
    monkeypatch.delenv("METRICS_BACKEND", raising=False)
    assert control_var("METRICS_BACKEND") is None
    assert control_var("METRICS_BACKEND", default="otel") == "otel"


def test_app_prefix_via_set_env_prefix(monkeypatch):
    set_env_prefix("DFE")
    monkeypatch.setenv("DFE_DEBUG", "1")
    monkeypatch.setenv("DEBUG", "should-be-ignored")
    assert env_prefix() == "DFE"
    # Prefixed name wins; the bare name is NOT consulted once a prefix is set.
    assert control_var("DEBUG") == "1"


def test_app_prefix_via_bare_env_var(monkeypatch):
    monkeypatch.setenv("ENV_PREFIX", "DFE")
    monkeypatch.setenv("DFE_LOG_ENQUEUE", "0")
    assert env_prefix() == "DFE"
    assert control_var("LOG_ENQUEUE") == "0"


def test_trailing_underscore_stripped(monkeypatch):
    set_env_prefix("DFE_")
    monkeypatch.setenv("DFE_DEBUG", "1")
    assert control_var("DEBUG") == "1"


def test_legacy_hyperi_is_not_read(monkeypatch):
    # HYPERI_* is REMOVED -- no fallback, no deprecation.
    monkeypatch.setenv("HYPERI_DEBUG", "1")
    monkeypatch.setenv("HYPERI_LIB_DEBUG", "1")
    monkeypatch.delenv("DEBUG", raising=False)
    assert control_var("DEBUG") is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [("yes", True), ("on", True), (" ON ", True), ("1", True), ("0", False), ("off", False), ("maybe", False)],
)
def test_control_flag(monkeypatch, value, expected):
    monkeypatch.setenv("AUTO_DETECT", value)
    assert control_flag("AUTO_DETECT") is expected


def test_control_flag_unset_takes_the_default(monkeypatch):
    monkeypatch.delenv("AUTO_DETECT", raising=False)
    assert control_flag("AUTO_DETECT", default=True) is True


def test_set_control_var_bare_and_prefixed(monkeypatch):
    monkeypatch.delenv("DEBUG", raising=False)
    set_control_var("DEBUG", "1")
    assert control_var("DEBUG") == "1"

    set_env_prefix("DFE")
    set_control_var("DEBUG", "2")
    assert control_var("DEBUG") == "2"


# The byte 0xE4 of a Latin-1 env value, as Python hands it over (surrogateescape).
_NOT_UTF8 = "p\udce4ss"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows env values are UTF-16 text")
def test_a_value_that_is_not_utf8_reads_as_unset_on_every_reader(monkeypatch, caplog):
    from scalo.cli.app import CommonArgs
    from scalo.config.env_layer import EnvLayer
    from scalo.secrets.exceptions import MissingEnvVarError
    from scalo.secrets.resolver import resolve_sync

    monkeypatch.setattr(ec, "_warned_not_utf8", set())
    for name in ("NONUTF_KNOB", "NONUTF_SECRET", "APP_CONFIG", "APP_NONUTF_KEY", "NONUTF_MAPPED"):
        monkeypatch.setenv(name, _NOT_UTF8)
    monkeypatch.setenv("APP_GOOD", "ok")
    monkeypatch.delenv("CLI_CONFIG", raising=False)

    with caplog.at_level(logging.WARNING, logger="scalo._env_compat"):
        assert control_var("NONUTF_KNOB", default="d") == "d"
        assert control_var("NONUTF_KNOB") is None
        with pytest.raises(MissingEnvVarError):
            resolve_sync("env:NONUTF_SECRET")
        assert CommonArgs().config_path("APP") is None
        layer = EnvLayer(prefix="APP", env_map={"NONUTF_MAPPED": "a.b"})
        environ = {name: os.environ[name] for name in ("APP_NONUTF_KEY", "APP_GOOD", "NONUTF_MAPPED")}
        assert layer.items(environ) == {"GOOD": "ok"}

    warned = [record.getMessage() for record in caplog.records]
    assert warned == [
        f"environment variable {name} is not UTF-8, so it is ignored"
        for name in ("NONUTF_KNOB", "NONUTF_SECRET", "APP_CONFIG", "APP_NONUTF_KEY", "NONUTF_MAPPED")
    ]
    assert not any("\udce4" in message or "pss" in message for message in warned)


@pytest.mark.parametrize(
    ("section", "lowered"),
    [
        (None, {}),
        ({"ROOT": "a", "Nested": {"KEY": 1}}, {"root": "a", "nested": {"KEY": 1}}),
        ({"root": "a", "ROOT": "b"}, {"root": "a"}),
        ({"ROOT": "b", "root": "a"}, {"root": "a"}),
        ({1: "a"}, {"1": "a"}),
    ],
)
def test_lower_keys(section, lowered):
    assert lower_keys(section) == lowered


def test_lower_keys_reads_an_interpolated_value(tmp_path):
    settings = tmp_path / "settings.yaml"
    settings.write_text("base: /srv\nfile: {root: '@format {this.BASE}/secrets'}\n", encoding="utf-8")
    config = get_config(additional_files=[str(settings)], load_dotenv=False, merge_existing=False)
    assert lower_keys(config.get("file")) == {"root": "/srv/secrets"}
