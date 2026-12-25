# Project:   scalo
# File:      tests/unit/test_kafka_internal_group_ids.py
# Purpose:   Which Kafka calls build a consumer, and the group ids they use
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""scalo's Kafka calls use a consumer group only where the caller names it.

librdkafka looks up the coordinator for a consumer's ``group.id`` as soon as it
connects, whether or not it ever subscribes. A broker that grants groups by
prefix refuses any group outside it, and closing the consumer before the lookup
ends logs a ``GroupCoordinator`` error on a healthy broker.
"""

import ast
from pathlib import Path

import scalo.kafka


def _is_group_id_key(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value == "group.id"


def _group_id_values(tree: ast.Module) -> list[ast.expr]:
    """Return every expression the module writes to a ``group.id`` key."""
    values: list[ast.expr] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            subscripts = [target for target in node.targets if isinstance(target, ast.Subscript)]
            values.extend(node.value for target in subscripts if _is_group_id_key(target.slice))
        elif isinstance(node, ast.Dict):
            pairs = zip(node.keys, node.values, strict=True)
            values.extend(value for key, value in pairs if key is not None and _is_group_id_key(key))
    return values


def test_no_group_id_in_the_kafka_package_is_a_literal():
    package_dir = Path(scalo.kafka.__file__).parent
    values_seen = 0
    for source in sorted(package_dir.glob("*.py")):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for value in _group_id_values(tree):
            values_seen += 1
            assert not isinstance(value, ast.Constant | ast.JoinedStr), (
                f"{source.name}:{value.lineno} sets group.id to a literal the broker's group ACLs may refuse"
            )
    # The consumer and lag paths set a caller-named group, so an empty scan is a broken scan.
    assert values_seen


def test_only_the_lag_read_builds_a_consumer_in_the_admin_clients():
    package_dir = Path(scalo.kafka.__file__).parent
    builders = set()
    for source in sorted(package_dir.glob("*.py")):
        if source.name in ("consumer.py", "async_consumer.py"):
            continue
        tree = ast.parse(source.read_text(encoding="utf-8"))
        imported = [alias for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names]
        consumers = {"Consumer"} | {alias.asname for alias in imported if alias.name == "Consumer" and alias.asname}
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            names = {getattr(node, "id", None) or getattr(node, "attr", None) for node in ast.walk(function)}
            if names & consumers:
                builders.add((source.name, function.name))
    assert builders == {("client.py", "get_consumer_lag"), ("readonly.py", "get_consumer_lag")}
