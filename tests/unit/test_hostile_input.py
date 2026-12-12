#  Project:   scalo
#  File:      tests/unit/test_hostile_input.py
#  Purpose:   Every parsing entry point survives hostile corpora and generated worst cases
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Each entry point that parses untrusted bytes or config text, fed hostile input.

Every case runs in a child process. The entry point must not kill it, must finish
each case inside the time bound, must keep its peak memory inside the growth bound,
and may raise only the errors its contract names.
"""

import sys
from collections.abc import Callable

import pytest
from common import hostile, hostile_targets

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the child caps memory with resource")

type Corpus = Callable[[], dict[str, bytes]]

_DEEP = (1_000, 100_000)


def _json_generated() -> dict[str, bytes]:
    cases: dict[str, bytes] = {}
    for depth in _DEEP:
        cases[f"array{depth}"] = hostile.nested_json(depth)
        cases[f"object{depth}"] = hostile.nested_json_objects(depth)
    cases["digits100k"] = b"1" * 100_000
    cases["string1m"] = b'"' + b"a" * 1_000_000 + b'"'
    cases["keyed_array"] = b'{"a":' + hostile.nested_json(100_000) + b"}"
    cases["object2000"] = hostile.nested_json_objects(2_000)
    cases["int5k"] = b'{"a": ' + b"9" * 5_000 + b"}"
    cases["lone_surrogate"] = b'{"a": "\\ud800"}'
    return cases


def _yaml_generated() -> dict[str, bytes]:
    cases = {f"flow{depth}": hostile.nested_yaml_flow(depth) for depth in _DEEP}
    cases["block2000"] = hostile.nested_yaml_block(2_000)
    cases["alias_bomb"] = hostile.yaml_alias_bomb(9)
    cases["int5k"] = b"a: " + b"9" * 5_000
    cases["zeros5k"] = b"a: " + b"0" * 5_000
    return cases


def _toml_generated() -> dict[str, bytes]:
    cases: dict[str, bytes] = {}
    for depth in _DEEP:
        cases[f"array{depth}"] = b"a = " + b"[" * depth + b"]" * depth + b"\n"
        cases[f"inline{depth}"] = b"a = " + b"{b = " * depth + b"1" + b"}" * depth + b"\n"
    cases["dotted10k"] = b".".join([b"k"] * 10_000) + b" = 1\n"
    return cases


def _cel_generated() -> dict[str, bytes]:
    cases: dict[str, bytes] = {}
    for depth in (500, 5_000, 100_000):
        cases[f"not{depth}"] = b"!" * depth + b"x"
        cases[f"minus{depth}"] = b"-" * depth + b"1 > 0"
        cases[f"parens{depth}"] = b"(" * depth + b"x" + b")" * depth
        cases[f"list{depth}"] = b"x in " + b"[" * depth + b"]" * depth
    cases["or_chain"] = b" || ".join([b"x"] * 10_000)
    cases["string1m"] = b'x == "' + b"a" * 1_000_000 + b'"'
    cases["zeros5k"] = b"0" * 5_000 + b" == 0"
    cases["int5k"] = b"9" * 5_000 + b" == 0"
    return cases


def _env_generated() -> dict[str, bytes]:
    cases: dict[str, bytes] = {}
    for depth in _DEEP:
        cases[f"list{depth}"] = b"[" * depth
        cases[f"table{depth}"] = b"{a=" * depth
        cases[f"closed{depth}"] = b"[" * depth + b"]" * depth
    cases["digits5k"] = b"9" * 5_000
    cases["zeros"] = b"0" * 30 + b"1"
    cases["zeros5k"] = b"0" * 5_000 + b"1"
    cases["minus_zeros5k"] = b"-" + b"0" * 5_000
    cases["string1m"] = b'"' + b"a" * 1_000_000 + b'"'
    return cases


def _json() -> dict[str, bytes]:
    return hostile.json_test_suite() | hostile.naughty_strings() | _json_generated()


def _yaml() -> dict[str, bytes]:
    return hostile.yaml_test_suite() | hostile.naughty_strings() | _yaml_generated()


def _toml() -> dict[str, bytes]:
    return hostile.naughty_strings() | _toml_generated()


def _cel() -> dict[str, bytes]:
    return hostile.naughty_strings() | _cel_generated()


def _env() -> dict[str, bytes]:
    return hostile.naughty_strings() | _env_generated()


ROWS = [
    pytest.param("yaml_safe_load", _yaml, id="O4-yaml-loader"),
    pytest.param("kafka_value_as_json", _json, id="R7-kafka-value"),
    pytest.param("kafka_schema_add_message", _json, id="R8-kafka-schema"),
    pytest.param("secret_json_key", _json, id="R13-secret-key"),
    pytest.param("cache_envelope", _json, id="O11-cache-envelope"),
    pytest.param("cel_to_clickhouse", _cel, id="R20-cel-transpile"),
    pytest.param("env_var_value", _env, id="O2-env-value"),
    pytest.param("settings_yaml", _yaml, id="O1-settings-yaml"),
    pytest.param("settings_json", _json, id="O1-settings-json"),
    pytest.param("settings_toml", _toml, id="O1-settings-toml"),
]


# A deep value can parse under one stack limit and fail later under another.
@pytest.mark.skipif(sys.platform != "linux", reason="the stack limit is set with setrlimit")
@pytest.mark.parametrize("stack_mib", [2, 8, 16, 64])
@pytest.mark.parametrize(("target", "corpus"), ROWS)
def test_the_entry_point_survives_every_hostile_case(target: str, corpus: Corpus, stack_mib: int):
    cases = corpus()

    run = hostile.run_cases(f"common.hostile_targets:{target}", cases, stack_mib=stack_mib)

    allowed = hostile_targets.ALLOWED[target]
    assert hostile.failures(run, expected=len(cases), allowed=allowed, max_case_seconds=10.0, max_growth_mib=512) == []
