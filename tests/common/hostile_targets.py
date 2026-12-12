#  Project:   scalo
#  File:      tests/common/hostile_targets.py
#  Purpose:   scalo's parsing entry points, each taking one hostile input as bytes
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Each function feeds one input to one scalo entry point, as a peer or a file would.

:func:`common.hostile.run_cases` calls these by ``common.hostile_targets:<name>`` in
its child process. The row names match the hostile-input inventory.
"""

import atexit
import shutil
import tempfile
from pathlib import Path

from scalo import _yaml
from scalo.config.env_value import env_value
from scalo.config.file_layer import _nest_dotted, overlay, read_file
from scalo.expression.transpiler import transpile_to_clickhouse
from scalo.kafka.schema import SchemaAnalyser
from scalo.kafka.types import Message
from scalo.secrets.crypto import open_envelope
from scalo.secrets.providers.base import json_key

_SCRATCH = Path(tempfile.mkdtemp(prefix="scalo-hostile-"))
atexit.register(shutil.rmtree, _SCRATCH, ignore_errors=True)


_VALUE_ERROR = frozenset({"builtins.ValueError", "builtins.OSError"})

ALLOWED: dict[str, frozenset[str]] = {
    "yaml_safe_load": frozenset({"yaml.error.YAMLError"}),
    "kafka_value_as_json": frozenset(),
    "kafka_schema_add_message": frozenset(),
    "secret_json_key": frozenset({"scalo.secrets.exceptions.SecretsError"}),
    "cache_envelope": frozenset({"scalo.secrets.exceptions.CacheError"}),
    "cel_to_clickhouse": frozenset(
        {"scalo.expression.cel.ExpressionError", "scalo.expression.transpiler.TranspileError"}
    ),
    "env_var_value": frozenset(),
    "settings_yaml": _VALUE_ERROR,
    "settings_json": _VALUE_ERROR,
    "settings_toml": _VALUE_ERROR,
}
"""Each target's contract: the errors (``module.qualname``, subclasses count) bad input may raise."""


def raised_outside_contract(target: str, exc: BaseException) -> bool:
    """Whether ``exc`` is outside the errors ``ALLOWED`` grants ``target``."""
    names = {f"{c.__module__}.{c.__qualname__}" for c in type(exc).__mro__}
    return not ALLOWED[target] & names


def yaml_safe_load(data: bytes) -> None:
    """O4: YAML text through scalo's libyaml loader."""
    _yaml.safe_load(data)


def _message(data: bytes) -> Message:
    return Message(topic="t", partition=0, offset=0, key=None, value=data, timestamp=0, headers=None)


def kafka_value_as_json(data: bytes) -> None:
    """R7: a Kafka message value from any producer."""
    _message(data).value_as_json()


def kafka_schema_add_message(data: bytes) -> None:
    """R8: the same value through schema inference."""
    SchemaAnalyser().add_message(_message(data))


def secret_json_key(data: bytes) -> None:
    """R13, O12: a stored secret read with ``key=``, as every provider does."""
    json_key(data, "path", "a", "test")


def cache_envelope(data: bytes) -> None:
    """O11: a secrets cache file, tampered or truncated."""
    open_envelope(bytes(32), data, b"aad")


def cel_to_clickhouse(data: bytes) -> None:
    """R20: CEL filter text from an API caller."""
    transpile_to_clickhouse(data.decode("utf-8", errors="replace"))


def env_var_value(data: bytes) -> None:
    """O2: an env var value under the app's prefix."""
    env_value(data.decode("utf-8", errors="replace"))


def _settings_file(suffix: str, data: bytes) -> None:
    path = _SCRATCH / f"settings{suffix}"
    path.write_bytes(data)
    # The merge get_config runs on each file, which recurses once per nesting level.
    overlay({}, _nest_dotted(read_file(str(path))))


def settings_yaml(data: bytes) -> None:
    """O1: a YAML settings file."""
    _settings_file(".yaml", data)


def settings_json(data: bytes) -> None:
    """O1: a JSON settings file."""
    _settings_file(".json", data)


def settings_toml(data: bytes) -> None:
    """O1: a TOML settings file."""
    _settings_file(".toml", data)
