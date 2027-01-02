#  Project:   scalo
#  File:      src/scalo/config/yaml12.py
#  Purpose:   Parse a settings file by YAML 1.2 rules, through libyaml where it can't read one differently
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Parse YAML 1.2, the version Dynaconf reads its settings files with.

ruamel is pure Python and decides what every document means. libyaml scans about ten
times faster, so it goes first and builds only text, booleans, null and plain decimal
numbers. Anything else, an error included, goes to ruamel from the start, so its types and
messages are the ones a caller sees.
"""

import io
import re
from collections.abc import Hashable
from typing import Any

import yaml
from dynaconf.vendor.ruamel import yaml as ruamel
from dynaconf.vendor.ruamel.yaml.constructor import ConstructorError
from dynaconf.vendor.ruamel.yaml.resolver import implicit_resolvers

from scalo._yaml import name_bad_values

# What libyaml reads differently from ruamel, or may: a match sends the document to ruamel.
_RUAMEL_ONLY = re.compile(
    r"""
    (?:^|[\s\[{,:?-])!                        # a tag
    | ^%                                      # a directive
    | (?:^|[\s\[{,:?-])[&*][^\s,\[\]{}]*\s*:  # a colon in an anchor's name or after it
    | (?:^|[\s\[{,:-])\?(?:\s|$)              # an explicit key
    | ['"]:[^\s]                              # a quoted key against its value
    | [|>][-+0-9]*[#]                         # a comment against a block marker
    | [\t\r\x85\u2028\u2029\ufeff]            # a tab, a line break beside \n, a byte order mark
    """,
    re.MULTILINE | re.VERBOSE,
)
_DECIMAL = re.compile(r"[-+]?(?:0|[1-9][0-9]*)")
_FRACTION = re.compile(r"[-+]?[0-9]+\.[0-9]+")
_TAG = "tag:yaml.org,2002:"


class _UnsureError(Exception):
    """The document holds something ruamel has to read."""


def _build_loader() -> Any:
    """Return a libyaml loader with ruamel's YAML 1.2 rules, or None when PyYAML has no libyaml."""
    base = getattr(yaml, "CSafeLoader", None)
    if base is None:
        return None

    class Loader(base):
        yaml_implicit_resolvers: dict[str, list[Any]] = {}
        yaml_constructors: dict[str | None, Any] = {}

    for versions, tag, regexp, first in implicit_resolvers:
        if (1, 2) in versions:
            Loader.add_implicit_resolver(tag, regexp, first)
    Loader.add_constructor(f"{_TAG}str", lambda _loader, node: node.value)
    Loader.add_constructor(f"{_TAG}null", lambda _loader, _node: None)
    Loader.add_constructor(f"{_TAG}bool", lambda _loader, node: node.value.lower() == "true")
    Loader.add_constructor(f"{_TAG}int", lambda _loader, node: int(_plain(_DECIMAL, node.value)))
    Loader.add_constructor(f"{_TAG}float", lambda _loader, node: float(_plain(_FRACTION, node.value)))
    Loader.add_constructor(f"{_TAG}seq", base.construct_yaml_seq)
    Loader.add_constructor(f"{_TAG}map", _mapping)
    Loader.add_constructor(None, _unsure)
    return Loader


def _plain(form: re.Pattern[str], text: str) -> str:
    if form.fullmatch(text) is None:
        raise _UnsureError
    return text


def _unsure(_loader: Any, _node: Any) -> None:
    raise _UnsureError


def _mapping(loader: Any, node: Any) -> Any:
    data: dict[Any, Any] = {}
    yield data
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        if not isinstance(key, Hashable) or key in data:
            raise _UnsureError
        data[key] = loader.construct_object(value_node)


_LOADER = _build_loader()


class _RuamelLoader(ruamel.SafeLoader):
    """ruamel's safe loader, which names a value its tag can't read by line and column."""


name_bad_values(_RuamelLoader, ConstructorError)


def parse(text: str) -> Any:
    """Return the one YAML document in ``text``.

    Raises:
        ruamel.YAMLError: ``text`` is not one YAML document. ruamel raises a duplicate
            key as a ``YAMLFutureWarning`` and a list used as a key as a ``TypeError``.
    """
    if _LOADER is not None and _RUAMEL_ONLY.search(text) is None:
        try:
            document = yaml.load(text, Loader=_LOADER)  # noqa: S506
        except yaml.YAMLError, _UnsureError, ValueError, RecursionError:
            document = None
        if isinstance(document, dict):
            return document
    # Given text itself, ruamel quotes the failing line in its error, a password included.
    return ruamel.load(io.StringIO(text), Loader=_RuamelLoader)
