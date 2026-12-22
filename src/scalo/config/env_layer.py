#  Project:   scalo
#  File:      src/scalo/config/env_layer.py
#  Purpose:   The env var layer of get_config: prefix rule, env map, raw values
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The env var layer of :func:`scalo.config.get_config`.

``<PREFIX>_SECTION__KEY`` and ``<PREFIX>__SECTION__KEY`` both land at
``section.key``. An env map names any other variable and the dotted key it
sets, so an app with established env names reaches the cascade without renaming
them. With no prefix only the env map is read, as scalo-rs reads no env var then.
A value is typed as scalo-rs types it (:mod:`scalo.config.env_value`), one
starting ``@`` goes to Dynaconf's markers, a raw layer keeps the text, and an
empty value counts as unset unless the layer says otherwise. A value merges into
the layers beneath as a settings file does: into a mapping key by key, and over
anything else, a list included, by replacing it.
"""

import functools
import hashlib
import logging
import os
import sys
import types
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from dynaconf.loaders.base import SourceMetadata
from dynaconf.loaders.env_loader import IDENTIFIER_PREFIX
from dynaconf.utils import missing, upperfy
from dynaconf.utils.parse_conf import boolean_fix, parse_conf_data

from scalo._env_compat import is_utf8
from scalo.config.env_value import env_value
from scalo.config.file_layer import note_key, overlay, warn_fold

_log = logging.getLogger(__name__)

# Process-wide: the warning goes out once, on the first call a handler records.
_no_prefix_warned = False


def warn_no_prefix() -> None:
    """Warn once per process, in scalo-rs's words, that a config reads no env var."""
    global _no_prefix_warned
    # Logged only where a handler records it, as scalo-rs logs only to a live subscriber.
    if not _no_prefix_warned and _log.hasHandlers():
        _no_prefix_warned = True
        _log.warning("env_prefix is empty, so no environment variable reaches the config -- set it to the app's name")


@dataclass(frozen=True, slots=True)
class EnvLayer:
    """How get_config reads env vars.

    Attributes:
        prefix: Env var prefix, upper-cased. Empty reads only the ``env_map`` names, as scalo-rs reads none.
        env_map: Env var name to dotted config key, read whatever the prefix.
        raw: Keep every value as the string the env holds.
        empty_as_unset: Skip a variable set to the empty string, as scalo-rs does.
        empty_as_set: Variable names whose empty value sets the key to "" whatever ``empty_as_unset`` says.
    """

    prefix: str = ""
    env_map: Mapping[str, str] = field(default_factory=dict)
    raw: bool = False
    empty_as_unset: bool = True
    empty_as_set: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        keys: dict[str, str] = {}
        for name, key in self.env_map.items():
            parts = key.split(".")
            if not name or not key or any(not part for part in parts):
                raise ValueError(f"env_map entry {name!r}: {key!r} is not a dotted config key")
            warn_fold(keys.setdefault(key.upper(), key), key)

    def items(self, environ: Mapping[str, str]) -> dict[str, str]:
        """Return ``{KEY__PATH: value}`` for every env var this layer reads from ``environ``.

        A value that is not UTF-8 reads as unset, with a warning naming the variable.
        """
        data: dict[str, str] = {}
        if self.prefix:
            head = f"{self.prefix.upper()}_"
            for name, value in environ.items():
                if not name.startswith(head) or name in self.env_map or self._skipped(name, value):
                    continue
                key = name.removeprefix(head)
                key = key.removeprefix("_")
                if key and is_utf8(name, value):
                    data[key] = value
        for name, dotted in self.env_map.items():
            if name in environ and not self._skipped(name, environ[name]) and is_utf8(name, environ[name]):
                data[dotted.upper().replace(".", "__")] = environ[name]
        return data

    def reads_empty(self, name: str) -> bool:
        """Return True when ``name`` set to the empty string holds a value."""
        return not self.empty_as_unset or name in self.empty_as_set

    def _skipped(self, name: str, value: str) -> bool:
        """Return True for an empty value this layer reads as unset."""
        return value == "" and not self.reads_empty(name)


@dataclass(frozen=True, slots=True)
class _Literal:
    """A raw env value, held where Dynaconf's parser would turn ``@int 5`` into 5."""

    text: str


def _nest(flat: Mapping[str, Any]) -> dict[str, Any]:
    """Turn ``{"A__B": value}`` into ``{"A": {"B": value}}``, keeping each value as it is.

    A deeper name goes in after a shallower one, so ``A__B`` lands inside the mapping ``A`` sets.
    """
    tree: dict[str, Any] = {}
    for name, value in sorted(flat.items(), key=lambda item: item[0].count("__")):
        *sections, leaf = name.split("__")
        node = tree
        for part in sections:
            child = node.get(part)
            if not isinstance(child, dict):
                child = node[part] = {}
            node = child
        node[leaf] = value
    return tree


def _restore(node: Any) -> Any:
    """Return ``node`` with each ``_Literal`` in it, at any mapping depth, swapped for its text."""
    if isinstance(node, _Literal):
        return node.text
    if isinstance(node, dict):
        for name, value in list(dict.items(node)):
            dict.__setitem__(node, name, _restore(value))
    return node


def _load(
    layer: EnvLayer,
    obj: Any,
    *_args: Any,
    key: str | None = None,
    validate: bool = False,
    identifier: str = "global",
    **_kwargs: Any,
) -> None:
    """Dynaconf loader entry point for ``layer``."""

    def dynaconf_typed(value: str) -> Any:
        return parse_conf_data(boolean_fix(value), tomlfy=True, box_settings=obj)

    def typed(value: str) -> Any:
        if layer.raw:
            return _Literal(value)
        return parse_conf_data(value, tomlfy=True, box_settings=obj) if value.startswith("@") else env_value(value)

    # DYNACONF_* sets Dynaconf's own options, typed as Dynaconf types them, beneath the app's prefix.
    head = "DYNACONF_"
    options = {name.removeprefix(head): value for name, value in os.environ.items() if name.startswith(head)}
    source = f"{IDENTIFIER_PREFIX}_{identifier}"
    found = _set(obj, options, dynaconf_typed, key, SourceMetadata(source, "DYNACONF", "global"))
    metadata = SourceMetadata(source, layer.prefix, "global")
    found = _set(obj, layer.items(os.environ), typed, key, metadata) or found
    if layer.raw:
        _restore(obj.loaded_by_loaders.get(metadata))
    if found and validate is True:
        obj.validators.validate()
    elif found and validate == "all":
        obj.validators.validate_all()


def _set(
    obj: Any, data: Mapping[str, str], typed: Callable[[str], Any], key: str | None, metadata: SourceMetadata
) -> bool:
    """Lay each ``{KEY__PATH: text}`` over the settings in ``obj``, and return whether there was any."""
    if key is not None:
        wanted = key.upper().replace(".", "__")
        data = {name: value for name, value in data.items() if name.upper() == wanted}
    ignore_unknown = obj.get("IGNORE_UNKNOWN_ENVVARS_FOR_DYNACONF")
    parsed = {
        name: typed(value)
        for name, value in data.items()
        if not (ignore_unknown and obj.get(name, default=missing) is missing)
    }
    raw = any(isinstance(value, _Literal) for value in parsed.values())
    if parsed and obj.filter_strategy:
        parsed = obj.filter_strategy(parsed)
    for name, value in _nest(parsed).items():
        note_key(obj, name)
        # Dynaconf's set unsets a key for a top-level @del, which an overlay can't express.
        if not getattr(value, "_dynaconf_del", False):
            value = overlay(dict.get(obj.store, upperfy(name)), value)
        obj.set(name, value, loader_identifier=metadata, merge=False, dotted_lookup=False, validate=False)
        stored = upperfy(name)
        if raw:
            dict.__setitem__(obj.store, stored, _restore(dict.__getitem__(obj.store, stored)))
    return bool(parsed)


def loader_module(layer: EnvLayer) -> str:
    """Register a Dynaconf loader for ``layer`` and return the import path to list in ``loaders``."""
    digest = hashlib.sha256(
        repr(
            (layer.prefix, sorted(layer.env_map.items()), layer.raw, layer.empty_as_unset, sorted(layer.empty_as_set))
        ).encode()
    ).hexdigest()[:16]
    name = f"{__name__}._loader_{digest}"
    if name not in sys.modules:
        module = types.ModuleType(name)
        module.__dict__["load"] = functools.partial(_load, layer)
        sys.modules[name] = module
    return name
