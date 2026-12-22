#  Project:   scalo
#  File:      tests/unit/test_config_env_layer.py
#  Purpose:   get_config's env layer: prefix rule, env map, raw values, empty as unset
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Tests for the env var layer of ``get_config``."""

import json
from pathlib import Path

import pytest

from scalo.config import env_layer, get_config
from scalo.config.env_layer import EnvLayer, warn_no_prefix

_FIXTURE = Path(__file__).parents[1] / "fixtures" / "contract-parity" / "deployment-contract.json"
# scalo-rs's table of env text to the value the cascade holds.
_TYPING = json.loads((Path(__file__).parents[1] / "fixtures" / "env_typing_parity.json").read_text("utf-8"))
# Which env vars reach the cascade, shared with scalo-rs.
_LAYER = json.loads((Path(__file__).parents[1] / "fixtures" / "env_layer_parity.json").read_text("utf-8"))


@pytest.fixture
def settings_file(tmp_path):
    path = tmp_path / "settings.yaml"
    path.write_text("stack: from-file\nhunts:\n  hunt_dir: /file\ndatabase:\n  host: file-host\n  port: 5432\n")
    return str(path)


def _config(settings_file, **kwargs):
    return get_config(additional_files=[settings_file], load_dotenv=False, merge_existing=False, **kwargs)


@pytest.mark.parametrize(
    ("env", "key", "expected"),
    [
        pytest.param({"P_DATABASE__PORT": "6543"}, "database.port", 6543, id="parsed-number"),
        pytest.param({"P_STACK": "2.2"}, "stack", 2.2, id="numeric-looking-parses-by-default"),
    ],
)
def test_prefix_rule(monkeypatch, settings_file, env, key, expected):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert _config(settings_file, env_prefix="P").get(key) == expected


@pytest.mark.parametrize("case", _LAYER["cases"], ids=lambda case: case["name"])
def test_env_reaches_the_config_as_scalo_rs_reads_it(monkeypatch, settings_file, case):
    monkeypatch.setattr("scalo.config.config.ENV_PREFIX", "")
    for name, value in case["env"].items():
        monkeypatch.setenv(name, value)
    assert _config(settings_file, env_prefix=case["env_prefix"]).get("database.host") == case["value"]


@pytest.mark.parametrize(
    ("kwargs", "warns"),
    [
        pytest.param({}, True, id="no-prefix"),
        pytest.param({"env_map": {"MYAPP_HOST": "database.host"}}, False, id="no-prefix-with-map"),
        pytest.param({"env_prefix": "P"}, False, id="prefix"),
    ],
)
def test_no_prefix_warns_once(monkeypatch, caplog, settings_file, kwargs, warns):
    monkeypatch.setattr("scalo.config.config.ENV_PREFIX", "")
    monkeypatch.setattr(env_layer, "_no_prefix_warned", False)
    _config(settings_file, **kwargs)
    _config(settings_file, **kwargs)
    found = [record for record in caplog.records if "env_prefix is empty" in record.getMessage()]
    assert len(found) == (1 if warns else 0)


def test_no_prefix_waits_for_a_handler(monkeypatch, caplog, capfd):
    """Before logging is set up the warning prints nothing, so a JSON-lines stderr stays JSON."""
    monkeypatch.setattr(env_layer, "_no_prefix_warned", False)
    monkeypatch.setattr(env_layer._log, "propagate", False)
    warn_no_prefix()
    assert capfd.readouterr().err == ""

    monkeypatch.setattr(env_layer._log, "propagate", True)
    warn_no_prefix()
    warn_no_prefix()
    found = [record for record in caplog.records if "env_prefix is empty" in record.getMessage()]
    assert len(found) == 1


# scalo-rs keeps text nested past 128 levels as text, and parses 128.
_NESTING = [
    {"env": "[" * 128 + "]" * 128, "value": json.loads("[" * 128 + "]" * 128)},
    {"env": "[" * 129 + "]" * 129, "value": "[" * 129 + "]" * 129},
    {"env": '"' + "{" * 129 + '"', "value": '"' + "{" * 129 + '"'},
]


@pytest.mark.parametrize("case", _TYPING["cases"] + _NESTING, ids=lambda case: repr(case["env"])[:40])
def test_env_text_is_typed_as_scalo_rs_types_it(monkeypatch, settings_file, case):
    monkeypatch.setenv("P_VALUE", case["env"])
    value = _config(settings_file, env_prefix="P").get("value")

    # JSON text tells 1 from 1.0 and True, which == does not.
    assert json.dumps(value) == json.dumps(case["value"])


@pytest.mark.parametrize(("text", "expected"), [("@int 5", 5), ("@json [1]", [1]), ("@bool true", True)])
def test_a_dynaconf_marker_still_parses(monkeypatch, settings_file, text, expected):
    monkeypatch.setenv("P_STACK", text)
    assert _config(settings_file, env_prefix="P").get("stack") == expected


def test_double_underscore_never_lands_under_an_underscore_key(monkeypatch, settings_file):
    monkeypatch.setenv("P__SOURCE__PASSWORD", "s")
    config = _config(settings_file, env_prefix="P")
    assert config.get("source.password") == "s"
    assert config.get("_source") is None


def test_the_contract_fixture_secret_env_var_lands_at_its_key(monkeypatch, settings_file):
    contract = json.loads(_FIXTURE.read_text())
    env_vars = [
        entry["env_var"]
        for group in contract["secrets"]
        for entry in group["env_vars"]
        if entry["env_var"].startswith("PARITY_APP__")
    ]
    assert env_vars, "the parity fixture names a PARITY_APP__ secret env var"
    name = env_vars[0]
    monkeypatch.setenv(name, "s3cret")
    dotted = name.removeprefix("PARITY_APP__").lower().replace("__", ".")
    assert _config(settings_file, env_prefix="PARITY_APP").get(dotted) == "s3cret"


@pytest.mark.parametrize(
    ("kwargs", "env", "key", "expected"),
    [
        pytest.param(
            {"env_map": {"MYAPP_HUNTS_DIR": "hunts.hunt_dir"}},
            {"MYAPP_HUNTS_DIR": "/env"},
            "hunts.hunt_dir",
            "/env",
            id="mapped-nested-key",
        ),
        pytest.param(
            {"env_map": {"P_HUNTS_DIR": "hunts.hunt_dir"}},
            {"P_HUNTS_DIR": "/env"},
            "hunts_dir",
            None,
            id="mapped-name-not-also-read-by-prefix",
        ),
        pytest.param(
            {"env_map": {"STACK_VERSION": "stack"}, "env_raw": True},
            {"STACK_VERSION": "2.2"},
            "stack",
            "2.2",
            id="raw-keeps-numeric-text",
        ),
        pytest.param({"env_raw": True}, {"P_DATABASE__PORT": "6543"}, "database.port", "6543", id="raw-prefixed"),
        pytest.param({"env_raw": True}, {"P_STACK": "true"}, "stack", "true", id="raw-keeps-bool-text"),
        pytest.param({"env_empty_as_unset": False}, {"P_STACK": ""}, "stack", "", id="empty-overrides-when-asked"),
        pytest.param(
            {"env_map": {"MYAPP_HUNTS_DIR": "hunts.hunt_dir"}},
            {"MYAPP_HUNTS_DIR": ""},
            "hunts.hunt_dir",
            "/file",
            id="empty-mapped-as-unset",
        ),
        pytest.param({"env_map": {"MYAPP_HUNTS_DIR": "hunts.hunt_dir"}}, {}, "hunts.hunt_dir", "/file", id="map-unset"),
        pytest.param({"env_empty_as_set": ["P_STACK"]}, {"P_STACK": ""}, "stack", "", id="empty-set-per-var"),
        pytest.param(
            {"env_empty_as_set": ["P_STACK"]},
            {"P_DATABASE__HOST": ""},
            "database.host",
            "file-host",
            id="empty-set-other-var",
        ),
        pytest.param(
            {"env_map": {"MYAPP_HUNTS_DIR": "hunts.hunt_dir"}, "env_empty_as_set": ["MYAPP_HUNTS_DIR"]},
            {"MYAPP_HUNTS_DIR": ""},
            "hunts.hunt_dir",
            "",
            id="empty-set-mapped-var",
        ),
        pytest.param(
            {"env_map": {"MYAPP_HUNTS_DIR": "hunts.hunt_dir"}},
            {"MYAPP_HUNTS_DIR": "/env"},
            "hunts.extra",
            None,
            id="map-keeps-sibling-file-keys-absent",
        ),
    ],
)
def test_env_options(monkeypatch, settings_file, kwargs, env, key, expected):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert _config(settings_file, env_prefix="P", **kwargs).get(key) == expected


@pytest.mark.parametrize("name", ["P_STACK", "P_DATABASE__HOST"], ids=["top-level", "nested"])
@pytest.mark.parametrize(
    "text",
    ["@int 5", "@json [1]", "@format {this}", "@bool true", "@none", "@", "@@", "@del", "@json [", "@str x"],
)
def test_raw_keeps_the_text_dynaconf_would_parse(monkeypatch, settings_file, name, text):
    monkeypatch.setenv(name, text)
    config = _config(settings_file, env_prefix="P", env_raw=True)
    key = name.removeprefix("P_").lower().replace("__", ".")

    assert config.get(key) == text
    assert config.get("database.port") == 5432


def test_raw_keeps_the_text_across_a_reload(monkeypatch, settings_file):
    monkeypatch.setenv("P_DATABASE__HOST", "@int 5")
    config = _config(settings_file, env_prefix="P", env_raw=True)
    config.get("stack")
    config.reload()

    assert config.get("database.host") == "@int 5"


@pytest.mark.parametrize(
    ("env", "key", "expected"),
    [
        pytest.param({"P_STACKS": '["a"]'}, "stacks", ["a"], id="list-replaces-file-list"),
        pytest.param({"P_DATABASE__REPLICAS": '["b"]'}, "database.replicas", ["b"], id="nested-list-replaces"),
        pytest.param({"P_DATABASE__REPLICAS": '["b"]'}, "database.port", 5432, id="nested-list-keeps-siblings"),
        pytest.param({"DYNACONF_STACKS": '["a"]'}, "stacks", ["a"], id="dynaconf-list-replaces"),
        pytest.param({"DYNACONF_DATABASE__REPLICAS": '["b"]'}, "database.replicas", ["b"], id="dynaconf-nested-list"),
        pytest.param({"DYNACONF_DATABASE__REPLICAS": '["b"]'}, "database.port", 5432, id="dynaconf-keeps-siblings"),
        pytest.param({"DYNACONF_STACKS": '@merge ["a"]'}, "stacks", ["x", "y", "a"], id="dynaconf-merge-token-adds"),
        pytest.param({"DYNACONF_STACKS": "[1]", "P_STACKS": "[2]"}, "stacks", [2], id="the-prefix-beats-dynaconf"),
    ],
)
def test_an_env_list_replaces_the_file_list(monkeypatch, tmp_path, env, key, expected):
    path = tmp_path / "settings.yaml"
    path.write_text("stacks: [x, y]\ndatabase:\n  port: 5432\n  replicas: [r1, r2]\n", encoding="utf-8")
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    assert _config(str(path), env_prefix="P").get(key) == expected


def test_a_mapped_key_merges_with_its_section(monkeypatch, settings_file):
    monkeypatch.setenv("MYAPP_DB_HOST", "env-host")
    config = _config(settings_file, env_prefix="P", env_map={"MYAPP_DB_HOST": "database.host"})
    assert config.get("database.host") == "env-host"
    assert config.get("database.port") == 5432


@pytest.mark.parametrize("key", ["", ".a", "a.", "a..b"])
def test_refuses_a_bad_map_key(key):
    with pytest.raises(ValueError, match="not a dotted config key"):
        EnvLayer(env_map={"X": key})


def test_refuses_an_empty_map_name():
    with pytest.raises(ValueError, match="not a dotted config key"):
        EnvLayer(env_map={"": "a.b"})


@pytest.mark.parametrize(
    ("layer", "environ", "expected"),
    [
        pytest.param(EnvLayer(prefix="P"), {"P_": "x"}, {}, id="prefix-alone-is-no-key"),
        pytest.param(EnvLayer(prefix="P"), {"P__": "x"}, {}, id="prefix-and-separator-alone"),
        pytest.param(EnvLayer(prefix="P"), {"PX_A": "x"}, {}, id="prefix-must-end-at-underscore"),
        pytest.param(EnvLayer(), {"A__B": "x"}, {}, id="no-prefix-reads-nothing"),
        pytest.param(EnvLayer(env_map={"A": "x.y"}), {"A": "1", "B": "2"}, {"X__Y": "1"}, id="no-prefix-reads-the-map"),
        pytest.param(EnvLayer(prefix="P"), {"P_A": "", "P_B": "x"}, {"B": "x"}, id="empty-is-unset"),
        pytest.param(EnvLayer(prefix="P", empty_as_unset=False), {"P_A": ""}, {"A": ""}, id="empty-kept-when-asked"),
        pytest.param(
            EnvLayer(prefix="P", empty_as_set=frozenset({"P_A"})),
            {"P_A": "", "P_B": ""},
            {"A": ""},
            id="empty-set-per-var",
        ),
        pytest.param(
            EnvLayer(prefix="P", env_map={"M": "a"}), {"P_A": "x", "M": ""}, {"A": "x"}, id="empty-map-keeps-prefixed"
        ),
    ],
)
def test_items(layer, environ, expected):
    assert layer.items(environ) == expected
