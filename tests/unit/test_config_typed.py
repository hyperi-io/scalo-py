# Project:   scalo
# File:      tests/unit/test_config_typed.py
# Purpose:   load_typed binds the config cascade to a pydantic model
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""load_typed: the cascade read into a model, defaults beneath it, a bad value refused."""

import traceback
from typing import Literal

import pytest
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator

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


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str
    password: SecretStr = SecretStr("")
    port: int = 5432


class OnDisk(BaseModel):
    kind: Literal["disk"]


class InMemory(BaseModel):
    kind: Literal["memory"]


class Account(BaseModel):
    db: Credentials = Credentials(host="h")
    mode: Literal["on", "off"] = "on"
    store: OnDisk | InMemory = Field(default=InMemory(kind="memory"), discriminator="kind")

    @field_validator("db")
    @classmethod
    def _host_is_named(cls, db: Credentials) -> Credentials:
        if db.host == "{none}":
            raise ValueError("db.host is {none}")
        return db


@pytest.mark.parametrize(
    ("text", "field", "kind", "message"),
    [
        ("db: {password: Zq9xSECRETv7}", ("db", "host"), "missing", "Field required"),
        ("db: {host: h, passwrod: Zq9xSECRETv7}", ("db", "passwrod"), "extra_forbidden", "not permitted"),
        ("db: {host: h, password: [Zq9xSECRETv7]}", ("db", "password"), "string_type", "valid string"),
        ("db: {host: h, port: Zq9xSECRETv7}", ("db", "port"), "int_parsing", "valid integer"),
        ("db: Zq9xSECRETv7", ("db",), "model_type", "valid dictionary"),
        ("mode: Zq9xSECRETv7", ("mode",), "literal_error", "'on' or 'off'"),
        ("store: {kind: Zq9xSECRETv7}", ("store",), "union_tag_invalid", "'disk', 'memory'"),
        ("db: {host: '{none}', password: Zq9xSECRETv7}", ("db",), "value_error", "db.host is {none}"),
    ],
)
def test_a_failed_load_names_the_field_and_not_the_value(tmp_path, text, field, kind, message):
    path = tmp_path / "leak.yaml"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(ValidationError) as caught:
        load_typed(Account, additional_files=[str(path)], load_dotenv=False)

    (line,) = caught.value.errors()
    assert (line["loc"], line["type"]) == (field, kind)
    assert message in line["msg"]
    assert message in str(caught.value)
    assert caught.value.__context__ is None
    assert "Zq9xSECRETv7" not in "".join(traceback.format_exception(caught.value)) + repr(caught.value.errors())


def test_an_empty_cascade_takes_every_default(tmp_path):
    empty = tmp_path / "empty.yaml"
    empty.write_text("")
    assert load_typed(Settings, additional_files=[str(empty)], load_dotenv=False, merge_existing=False) == Settings()
