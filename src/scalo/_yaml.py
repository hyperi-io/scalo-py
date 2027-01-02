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

scalo merges ``<<`` blocks itself, because PyYAML 6.0.4 and 6.0.5 each give one form of
nested merge the wrong value.
"""

import io
import re
from typing import IO, Any

import yaml
from yaml.constructor import ConstructorError

MAX_ALIAS_REPLAY = 1_000_000
"""Most nodes alias references may add to one document, serde-saphyr's default in scalo-rs."""

_TAG = "tag:yaml.org,2002:"
_MERGE = f"{_TAG}merge"


def name_bad_values(loader: Any, error: type[Exception]) -> None:
    """Have ``loader`` raise ``error`` for a value its tag can't read, such as ``!!bool maybe``.

    PyYAML and ruamel let out whatever the constructor raised, a KeyError or an OverflowError among others,
    and some repeat the value. This one gives the line and column.

    Args:
        loader: A PyYAML or ruamel loader class.
        error: That library's ``ConstructorError``.
    """

    def guard(name: str, construct: Any) -> Any:
        def run(self: Any, node: Any) -> Any:
            try:
                return construct(self, node)
            except error:
                raise
            except Exception:
                # Raised below, because an error raised here keeps the value in its context.
                failed = error(None, None, f"a value can't be read as {name}", node.start_mark)
            raise failed

        return run

    for name in ("bool", "int", "float", "timestamp"):
        loader.add_constructor(f"{_TAG}{name}", guard(name, loader.yaml_constructors[f"{_TAG}{name}"]))


class SafeLoader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """``yaml.CSafeLoader`` where PyYAML carries libyaml, else ``yaml.SafeLoader``, with scalo's own ``<<`` merge."""

    _merged = 0

    def flatten_mapping(self, node: Any) -> None:
        """Put each pair a ``<<`` merges in before the block's own, the nearest block's last, so it wins.

        Raises:
            yaml.YAMLError: ``<<`` names something other than mappings, or merges past ``MAX_ALIAS_REPLAY`` pairs.
        """
        merges = [value for key, value in node.value if key.tag == _MERGE]
        if merges:
            # Taken out first, so a block that merges itself ends.
            node.value = [pair for pair in node.value if pair[0].tag != _MERGE]
            # A key keeps the place it first has and takes the value it last has.
            first: dict[tuple[int, int], tuple[Any, Any]] = {}
            last: dict[tuple[int, int], tuple[Any, Any]] = {}
            for value in merges:
                blocks = value.value if isinstance(value, yaml.SequenceNode) else [value]
                for block in reversed(blocks):
                    if not isinstance(block, yaml.MappingNode):
                        raise ConstructorError(
                            "while constructing a mapping",
                            node.start_mark,
                            f"expected a mapping or a list of mappings to merge, but found {block.id}",
                            block.start_mark,
                        )
                    self.flatten_mapping(block)
                    self._merged += 1 + len(block.value)
                    if self._merged > MAX_ALIAS_REPLAY:
                        raise yaml.YAMLError(f"YAML aliases expand past {MAX_ALIAS_REPLAY} nodes")
                    for pair in block.value:
                        nodes = (id(pair[0]), id(pair[1]))
                        first.setdefault(nodes, pair)
                        last.pop(nodes, None)
                        last[nodes] = pair
            moved = next((n for n, pair in enumerate(zip(first, last, strict=True)) if pair[0] != pair[1]), len(last))
            node.value = [*first.values(), *list(last.values())[moved:], *node.value]
        super().flatten_mapping(node)


name_bad_values(SafeLoader, ConstructorError)

# The parts of a PyYAML or ruamel message that repeat text from the document.
_QUOTED = re.compile(
    r""" with value ".*" \(original value: ".*"\)|(?<=construct timestamp) from ".*"|(?<=for the tag) '.*'"""
    r"""|(?<=undefined alias) '.*'""",
    re.DOTALL,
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
        yaml.YAMLError: The stream is not valid YAML, holds a value its tag can't
            read or an integer over 4,300 digits, nests past the recursion limit,
            holds a recursive alias, or its aliases would expand past
            ``MAX_ALIAS_REPLAY`` nodes.
    """
    # PyYAML's pure-Python loader recurses once per nesting level.
    # Given text or bytes, the pure-Python loader quotes the failing line in its error.
    source = io.StringIO(stream) if isinstance(stream, str) else stream
    source = io.BytesIO(source) if isinstance(source, bytes) else source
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
        if not isinstance(node, dict | list | tuple):
            continue
        children = list(node.values()) if isinstance(node, dict) else node
        node_id = id(node)
        if closing:
            open_ids.discard(node_id)
            nested = sum(sizes[id(child)] for child in children if isinstance(child, dict | list | tuple))
            scalars = sum(1 for child in children if not isinstance(child, dict | list | tuple))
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
