# Project:   scalo
# File:      tests/unit/test_config_typed.py
# Purpose:   load_typed binds the config cascade to a pydantic model
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""load_typed: the cascade read into a model, defaults beneath it, a bad value refused."""

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from scalo.config import load_typed


class Database(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = "localhost"
    port: int = 5432
    user: str = "app"
    password: str = "unset"


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stack: str = "default"
    database: Database = Database()
    headers: dict[str, str] = {}
    workers: list[int] = []


@pytest.fixture
def settings_file(tmp_path):
    path = tmp_path / "settings.yaml"
    path.write_text("stack: from-file\ndatabase:\n  host: file-host\nheaders:\n  X-Trace: on\nworkers: [1, 2]\n")
    return str(path)


def _load(settings_file, model=Settings, **kwargs):
    return load_typed(model, additional_files=[settings_file], load_dotenv=False, merge_existing=False, **kwargs)


def test_file_env_and_defaults_bind_in_cascade_order(monkeypatch, settings_file):
    monkeypatch.setenv("APP_DATABASE__HOST", "env-host")
    monkeypatch.setenv("APP_DATABASE__USER", "bob")
    loaded = _load(settings_file, env_prefix="APP")

    assert loaded.stack == "from-file"
    assert loaded.database == Database(host="env-host", port=5432, user="bob")
    assert loaded.headers == {"X-Trace": "on"}
    assert loaded.workers == [1, 2]


def test_an_empty_var_named_for_it_sets_the_field_empty(monkeypatch, settings_file):
    monkeypatch.setenv("APP_DATABASE__PASSWORD", "")
    monkeypatch.setenv("APP_STACK", "")
    loaded = _load(settings_file, env_prefix="APP", env_empty_as_set=["APP_DATABASE__PASSWORD"])

    assert loaded.database.password == ""
    assert loaded.stack == "from-file"


@pytest.mark.parametrize(
    ("env", "field"),
    [
        pytest.param({"APP_DATABASE__PORT": "not-a-port"}, "port", id="bad-type"),
        pytest.param({"APP_DATABASE__HOSTT": "typo"}, "hostt", id="unknown-nested-key"),
        pytest.param({"APP_EXTRA": "x"}, "extra", id="unknown-top-level-key"),
    ],
)
def test_a_value_that_does_not_fit_the_model_fails_the_load(monkeypatch, settings_file, env, field):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError, match=field):
        _load(settings_file, env_prefix="APP")


def test_an_empty_cascade_takes_every_default(tmp_path):
    empty = tmp_path / "empty.yaml"
    empty.write_text("")
    assert load_typed(Settings, additional_files=[str(empty)], load_dotenv=False, merge_existing=False) == Settings()
