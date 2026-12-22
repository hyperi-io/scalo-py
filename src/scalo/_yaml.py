# Project:   scalo
# File:      _yaml.py
# Purpose:   The safe YAML loader every scalo reader parses with: libyaml where PyYAML has it
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""Parse YAML with PyYAML's safe loader, through libyaml when PyYAML was built with it.

libyaml builds the same documents as the pure-Python loader about nine times faster,
which is what a directory of a few thousand files waits on at startup. A PyYAML with
no libyaml falls back to the pure-Python loader.
"""

import io
import re
from typing import IO, Any

import yaml

SafeLoader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
"""``yaml.CSafeLoader`` where PyYAML carries libyaml, else ``yaml.SafeLoader``."""


MAX_ALIAS_REPLAY = 1_000_000
"""Most nodes alias references may add to one document, serde-saphyr's default in scalo-rs."""


# The parts of a PyYAML or ruamel message that repeat text from the document.
_QUOTED = re.compile(
    r""" with value ".*" \(original value: ".*"\)|(?<=for the tag) '.*'|(?<=undefined alias) '.*'""", re.DOTALL
)


def hide_values(error: BaseException) -> None:
    """Take the document's own text out of a YAML error: ``password: !abc`` reads as a tag, which the error names."""
    problem = getattr(error, "problem", None)
    if isinstance(problem, str):
        error.problem = _QUOTED.sub("", problem)  # ty: ignore[missing-attribute]
        error.args = ()


def safe_load(stream: str | bytes | IO[str] | IO[bytes]) -> Any:
    """The first YAML document in *stream*, as ``yaml.safe_load`` reads it.

    Raises:
        yaml.YAMLError: The stream is not valid YAML, holds an integer over 4,300
            digits, nests past the recursion limit, holds a recursive alias, or its
            aliases would expand past ``MAX_ALIAS_REPLAY`` nodes.
    """
    # PyYAML's int constructor raises ValueError past 4,300 digits, and its
    # pure-Python loader recurses once per nesting level.
    # Given text itself, the pure-Python loader quotes the failing line in its error.
    source = io.StringIO(stream) if isinstance(stream, str) else stream
    try:
        document = yaml.load(source, Loader=SafeLoader)  # noqa: S506
    except yaml.YAMLError as e:
        hide_values(e)
        raise
    except (ValueError, RecursionError) as e:
        raise yaml.YAMLError(str(e)) from None
    if _may_hold_alias(stream):
        _check_alias_replay(document)
    return document


def _may_hold_alias(stream: str | bytes | IO[str] | IO[bytes]) -> bool:
    """False only for text with no ``*``, which every alias starts with."""
    if isinstance(stream, str):
        return "*" in stream
    if isinstance(stream, bytes):
        return b"*" in stream
    return True


def _check_alias_replay(document: Any) -> None:
    """Raise when *document* has a cycle or its shared containers replay past ``MAX_ALIAS_REPLAY`` nodes.

    PyYAML loads an alias as a second reference to one object, so loading is cheap, but
    a copy or a ``json.dumps`` walks every reference in full.
    """
    sizes: dict[int, int] = {}
    open_ids: set[int] = set()
    replayed = 0
    stack: list[tuple[Any, bool]] = [(document, False)]
    while stack:
        node, closing = stack.pop()
        if not isinstance(node, dict | list):
            continue
        children = list(node.values()) if isinstance(node, dict) else node
        node_id = id(node)
        if closing:
            open_ids.discard(node_id)
            nested = sum(sizes[id(child)] for child in children if isinstance(child, dict | list))
            scalars = sum(1 for child in children if not isinstance(child, dict | list))
            sizes[node_id] = 1 + len(node if isinstance(node, dict) else ()) + nested + scalars
        elif node_id in open_ids:
            raise yaml.YAMLError("YAML holds a recursive alias")
        elif node_id in sizes:
            replayed += sizes[node_id]
            if replayed > MAX_ALIAS_REPLAY:
                raise yaml.YAMLError(f"YAML aliases expand past {MAX_ALIAS_REPLAY} nodes")
        else:
            open_ids.add(node_id)
            stack.append((node, True))
            stack.extend((child, False) for child in children)
