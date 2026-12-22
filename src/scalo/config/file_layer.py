#  Project:   scalo
#  File:      src/scalo/config/file_layer.py
#  Purpose:   The settings-file layer of get_config, and the merge every cascade layer uses
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The settings-file layer of :func:`scalo.config.get_config`, and the merge every layer uses.

Dynaconf merges a list by appending to it and has no option to replace one, so the
files are read and merged here and handed to Dynaconf as one mapping. A mapping merges
into the mapping beneath it. Any other value, a list included, replaces the one beneath.
"""

import copy
import functools
import hashlib
import io
import json
import logging
import os
import string
import sys
import tomllib
import types
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dynaconf.loaders.base import SourceMetadata
from dynaconf.utils import object_merge, upperfy
from dynaconf.utils.files import get_local_filename
from dynaconf.vendor.ruamel import yaml
from dynaconf.vendor.ruamel.yaml.error import YAMLError, YAMLFutureWarning

from scalo._yaml import hide_values

# ruamel raises a duplicate key as a YAMLFutureWarning and a sequence used as a key as a
# TypeError, not a YAMLError. All three parsers recurse per nesting level: ruamel
# overflows near 500 levels, tomllib near 1,000.
_PARSE_ERRORS = (tomllib.TOMLDecodeError, ValueError, TypeError, YAMLError, YAMLFutureWarning, RecursionError)

_log = logging.getLogger(__name__)
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
_MERGE_MARKS = ("dynaconf_merge", "dynaconf_merge_unique")
# Each pair of spellings warns once a process, however often the cascade reloads.
_warned_folds: set[tuple[str, str]] = set()


def key_fold(name: str) -> str:
    """Return ``name`` with its ASCII letters lower-cased, the case scalo-rs ignores in a key."""
    return name.translate(_ASCII_LOWER)


def forget_keys(obj: Any) -> None:
    """Drop the key spellings :func:`note_key` recorded on ``obj``, at the start of a full load."""
    object.__setattr__(obj, "_scalo_key_spellings", {})


def note_key(obj: Any, name: Any) -> None:
    """Warn when ``name`` and a key set before it become one key by non-ASCII case alone.

    Dynaconf upper-cases every top-level key, so ``STRASSE`` and the same word with a sharp s
    are one key and the later one wins. scalo-rs folds ASCII case only and keeps the two apart.

    Args:
        obj: The Dynaconf settings the key is set on.
        name: The key as its layer spells it.
    """
    spellings: dict[str, str] | None = getattr(obj, "_scalo_key_spellings", None)
    if spellings is None:
        spellings = {}
        object.__setattr__(obj, "_scalo_key_spellings", spellings)
    if not isinstance(name, str):
        return
    warn_fold(spellings.setdefault(upperfy(name), name), name)


def warn_fold(earlier: str, name: str) -> None:
    """Warn once that ``earlier`` and ``name`` are one key, when ASCII case alone does not join them."""
    pair = (earlier, name)
    if key_fold(earlier) != key_fold(name) and pair not in _warned_folds:
        _warned_folds.add(pair)
        _log.warning("config keys %r and %r are one key once upper-cased, so the later one wins", earlier, name)


def overlay(base: Any, top: Any) -> Any:
    """Return ``top`` laid over ``base``, changing neither.

    A mapping merges into a mapping, a name matching in ASCII case only as scalo-rs
    matches it, and keeping ``base``'s spelling. Any other value replaces the one
    beneath it, a list included.
    Dynaconf's ``@del``, ``@merge``, ``@insert`` and ``@reset`` tokens act on the value
    beneath them, as Dynaconf applies them. So do its ``dynaconf_merge`` and
    ``dynaconf_merge_unique`` marks: as a list's entry they append the list to the one
    beneath, and as a mapping's key set to false they replace the mapping beneath.
    """
    if getattr(top, "_dynaconf_reset", False):
        return top.unwrap()
    if getattr(top, "_dynaconf_merge", False):
        return object_merge(base, top.unwrap(), unique=top.unique)
    if getattr(top, "_dynaconf_insert", False):
        items = list(base) if isinstance(base, list) else []
        items.insert(top.index, top.unwrap())
        return items
    if isinstance(top, list) and any(mark in top for mark in _MERGE_MARKS):
        return _append(base, top)
    if not isinstance(top, Mapping):
        return top
    if any(mark in top for mark in _MERGE_MARKS):
        fields = {name: value for name, value in top.items() if name not in _MERGE_MARKS}
        mark = top.get("dynaconf_merge", top.get("dynaconf_merge_unique"))
        if mark is False:
            return overlay(None, fields)
        if mark is not True and mark is not None and not fields:
            # Dynaconf reads ``key: {dynaconf_merge: <value>}`` as <value> merged in.
            return _append(base, ["dynaconf_merge", *mark]) if isinstance(mark, list) else overlay(base, mark)
        top = fields
    if isinstance(base, dict):
        # dict.items reads a DataDict's values as stored, so a lazy value is not evaluated here.
        merged = dict(dict.items(base))
    else:
        merged = dict(base) if isinstance(base, Mapping) else {}
    spelling = {key_fold(name): name for name in merged if isinstance(name, str)}
    for name, value in top.items():
        match = spelling.setdefault(key_fold(name), name) if isinstance(name, str) else name
        if getattr(value, "_dynaconf_del", False):
            merged.pop(match, None)
        else:
            merged[match] = overlay(merged.get(match), value)
    return merged


def _append(base: Any, top: list[Any]) -> list[Any]:
    """Return ``top`` less its merge mark, after the list beneath it, as Dynaconf merges a marked list.

    ``dynaconf_merge_unique`` leaves out an item beneath that ``top`` already holds.
    """
    unique = "dynaconf_merge_unique" in top
    merged = [item for item in top if item not in _MERGE_MARKS]
    for item in reversed(base if isinstance(base, list) else []):
        if not (unique and item in merged):
            merged.insert(0, item)
    return merged


@functools.lru_cache(maxsize=16)
def _parse_yaml(text: str) -> Any:
    """Parse ``text`` once a process: ruamel takes 70 ms on 90 KB. The result is shared, so copy it."""
    # Given text itself, ruamel quotes the failing line in its error, a password included.
    return yaml.safe_load(io.StringIO(text))


def read_file(path: str) -> dict[str, Any]:
    """Return the mapping in the config file at ``path``.

    ``.toml`` reads as TOML and ``.json`` as JSON. Any other name reads as YAML, by
    the YAML 1.2 rules Dynaconf reads its own settings files with.

    Raises:
        OSError: The file can't be read.
        ValueError: The file does not parse, nests more than 128 levels, or its top
            level is not a mapping.
    """
    suffix = Path(path).suffix.lower()
    try:
        if suffix == ".toml":
            with open(path, "rb") as file:
                data = tomllib.load(file)
        else:
            with open(path, encoding="utf-8") as file:
                data = json.load(file) if suffix == ".json" else _parse_yaml(file.read())
    except _PARSE_ERRORS as exc:
        hide_values(exc)
        raise ValueError(f"config file {path} does not parse: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"config file {path} holds a {type(data).__name__}, not a mapping")
    if _nests_deeper_than(data, _MAX_NESTING):
        raise ValueError(f"config file {path} nests more than {_MAX_NESTING} levels")
    return copy.deepcopy(data)


# serde_json's nesting limit. The merge recurses once per level, so a deeper file
# would end in RecursionError.
_MAX_NESTING = 128


def _nests_deeper_than(data: Any, limit: int) -> bool:
    # A YAML alias makes one node a child many times over, so a node is walked
    # again only when reached deeper than before.
    deepest: dict[int, int] = {}
    pending = [(data, 1)]
    while pending:
        node, depth = pending.pop()
        if depth > limit:
            return True
        if deepest.get(id(node), 0) >= depth:
            continue
        deepest[id(node)] = depth
        children = node.values() if isinstance(node, dict) else node if isinstance(node, list) else ()
        pending.extend((child, depth + 1) for child in children if isinstance(child, dict | list))
    return False


def _nest_dotted(data: Mapping[Any, Any]) -> dict[Any, Any]:
    """Return ``data`` with each top-level ``a.b`` or ``a__b`` name nested, as Dynaconf nests a name it sets."""
    nested: dict[Any, Any] = {}
    dotted: dict[str, str] = {}
    for name, value in data.items():
        if isinstance(name, str) and ("." in name or "__" in name):
            path = upperfy(name).replace("__", ".")
            warn_fold(dotted.setdefault(path, name), name)
            *sections, leaf = path.split(".")
            value = {leaf: value}
            for part in reversed(sections[1:]):
                value = {part: value}
            name = sections[0]
        _place(nested, name, value)
    return nested


def _place(target: dict[Any, Any], name: Any, value: Any) -> None:
    """Set ``name`` in ``target`` to ``value``, merging a mapping into one already there.

    Merge marks and tokens are left in place, for the merge with the layers beneath.
    """
    match = name
    if isinstance(name, str):
        match = next((held for held in target if isinstance(held, str) and key_fold(held) == key_fold(name)), name)
    held = target.get(match)
    if isinstance(held, dict) and isinstance(value, Mapping):
        for inner, inner_value in value.items():
            _place(held, inner, inner_value)
    else:
        target[match] = value


@dataclass(frozen=True, slots=True)
class FileLayer:
    """The settings files get_config reads, lowest priority first.

    Attributes:
        paths: Each file to read, a later one laid over the ones before it. A file
            that does not exist when the layer loads is skipped.
        local_siblings: Also read the ``<name>.local.<ext>`` beside each file, after
            all of them, as Dynaconf reads its own settings files.
    """

    paths: tuple[str, ...] = ()
    local_siblings: bool = False

    def existing(self) -> list[str]:
        """Return the files that exist, in the order they are read."""
        candidates = list(self.paths)
        if self.local_siblings:
            candidates += [get_local_filename(path) for path in self.paths if ".local." not in Path(path).name]
        return [path for path in candidates if Path(path).is_file()]


def _load(
    layer: FileLayer,
    obj: Any,
    env: Any = None,
    silent: bool = True,
    key: str | None = None,
    validate: bool = False,
    identifier: str = "global",
) -> None:
    """Dynaconf loader entry point for ``layer``.

    Raises:
        OSError: A file can't be read.
        ValueError: A file does not parse, or holds no mapping.
    """
    if key is None:
        forget_keys(obj)
    files = layer.existing()
    data: dict[str, Any] = {}
    for path in files:
        data = overlay(data, _nest_dotted(read_file(path)))
    if key is not None:
        data = {name: value for name, value in data.items() if str(name).upper() == key.upper()}
    if obj.filter_strategy:
        data = obj.filter_strategy(data)
    metadata = SourceMetadata("settings_files", os.pathsep.join(files), "global")
    for name, value in data.items():
        note_key(obj, name)
        # A default an app set with settings.set() sits beneath the files.
        value = overlay(dict.get(obj.store, upperfy(name)), value)
        obj.set(name, value, loader_identifier=metadata, merge=False, dotted_lookup=False, validate=validate)


def loader_module(layer: FileLayer) -> str:
    """Register a Dynaconf loader for ``layer`` and return the import path to list in ``loaders``."""
    digest = hashlib.sha256(repr((layer.paths, layer.local_siblings)).encode()).hexdigest()[:16]
    name = f"{__name__}._loader_{digest}"
    if name not in sys.modules:
        module = types.ModuleType(name)
        module.__dict__["load"] = functools.partial(_load, layer)
        sys.modules[name] = module
    return name
