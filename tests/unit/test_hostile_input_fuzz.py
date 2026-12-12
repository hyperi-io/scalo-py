#  Project:   scalo
#  File:      tests/unit/test_hostile_input_fuzz.py
#  Purpose:   Property tests: every parsing entry point keeps its error contract on generated input
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Hypothesis drives each entry point in ``common.hostile_targets`` with generated input.

The entry point may return, or raise an error its contract names, and nothing else.
These run in-process so hypothesis can shrink a failure to its smallest input. Input
deep enough to kill the process is ``test_hostile_input``'s job.
"""

import json

import pytest
from common import hostile_targets
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

_SCALARS = st.none() | st.booleans() | st.integers() | st.floats() | st.text()
_JSON_VALUES = st.recursive(
    _SCALARS,
    lambda children: st.lists(children, max_size=5) | st.dictionaries(st.text(max_size=8), children, max_size=5),
    max_leaves=40,
)
_JSON_TEXT = _JSON_VALUES.map(lambda value: json.dumps(value).encode("utf-8"))
_BYTES = st.binary(max_size=512)
_TEXT = st.text(max_size=512).map(lambda text: text.encode("utf-8", errors="surrogatepass"))

# Characters CEL, TOML, YAML and env values give meaning to, so generated text reaches past the first token.
_SYNTAX = st.text(alphabet="[]{}()!-+*/%<>=&|?:,.\"'\\ \n\t#@*&|>-0123456789abexyz_", max_size=256).map(str.encode)

_INPUTS = {
    "yaml_safe_load": _TEXT | _SYNTAX | _BYTES,
    "kafka_value_as_json": _JSON_TEXT | _BYTES,
    "kafka_schema_add_message": _JSON_TEXT | _BYTES,
    "secret_json_key": _JSON_TEXT | _BYTES,
    "cache_envelope": _JSON_TEXT | _BYTES,
    "cel_to_clickhouse": _SYNTAX | _TEXT,
    "env_var_value": _SYNTAX | _TEXT,
    "settings_yaml": _SYNTAX | _TEXT,
    "settings_json": _JSON_TEXT | _BYTES,
    "settings_toml": _SYNTAX | _TEXT,
}


def test_every_contract_has_a_generator():
    assert set(_INPUTS) == set(hostile_targets.ALLOWED)


@pytest.mark.parametrize("target", sorted(_INPUTS))
def test_generated_input_stays_inside_the_contract(target: str):
    entry_point = getattr(hostile_targets, target)

    @settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    @given(_INPUTS[target])
    def keeps_contract(data: bytes) -> None:
        try:
            entry_point(data)
        except Exception as exc:
            if hostile_targets.raised_outside_contract(target, exc):
                raise

    keeps_contract()
