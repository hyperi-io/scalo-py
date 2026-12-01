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
them. Values parse as TOML unless the layer is raw, and an empty value can count
as unset.
"""

import functools
import hashlib
import os
import sys
import types
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from dynaconf.loaders import env_loader
from dynaconf.loaders.base import SourceMetadata
from dynaconf.utils import missing
from dynaconf.utils.parse_conf import boolean_fix, parse_conf_data


@dataclass(frozen=True, slots=True)
class EnvLayer:
    """How get_config reads env vars.

    Attributes:
        prefix: Env var prefix, upper-cased. Empty reads every env var as a key.
        env_map: Env var name to dotted config key, read whatever the prefix.
        raw: Keep every value as the string the env holds.
        empty_as_unset: Skip a variable set to the empty string.
    """

    prefix: str = ""
    env_map: Mapping[str, str] = field(default_factory=dict)
    raw: bool = False
    empty_as_unset: bool = False

    def __post_init__(self) -> None:
        for name, key in self.env_map.items():
            parts = key.split(".")
            if not name or not key or any(not part for part in parts):
                raise ValueError(f"env_map entry {name!r}: {key!r} is not a dotted config key")

    def items(self, environ: Mapping[str, str]) -> dict[str, str]:
        """Return ``{KEY__PATH: value}`` for every env var this layer reads from ``environ``."""
        data: dict[str, str] = {}
        if self.prefix:
            head = f"{self.prefix.upper()}_"
            for name, value in environ.items():
                if not name.startswith(head) or name in self.env_map:
                    continue
                key = name.removeprefix(head)
                key = key.removeprefix("_")
                if key:
                    data[key] = value
        else:
            data.update((name, value) for name, value in environ.items() if name not in self.env_map)
        for name, dotted in self.env_map.items():
            if name in environ:
                data[dotted.upper().replace(".", "__")] = environ[name]
        if self.empty_as_unset:
            data = {key: value for key, value in data.items() if value != ""}
        return data


def _load(
    layer: EnvLayer,
    obj: Any,
    env: Any = None,
    silent: bool = True,
    key: str | None = None,
    validate: bool = False,
    identifier: str = "global",
) -> None:
    """Dynaconf loader entry point for ``layer``."""
    # DYNACONF_* variables set Dynaconf's own options, as the stock loader reads them.
    env_loader.load_from_env(
        obj, "DYNACONF", key, silent, f"{env_loader.IDENTIFIER_PREFIX}_{identifier}", validate=validate
    )
    data = layer.items(os.environ)
    if key is not None:
        wanted = key.upper().replace(".", "__")
        data = {name: value for name, value in data.items() if name.upper() == wanted}
    ignore_unknown = obj.get("IGNORE_UNKNOWN_ENVVARS_FOR_DYNACONF")
    parsed: dict[str, Any] = {}
    for name, value in data.items():
        if ignore_unknown and obj.get(name, default=missing) is missing:
            continue
        parsed[name] = value if layer.raw else parse_conf_data(boolean_fix(value), tomlfy=True, box_settings=obj)
    if not parsed:
        return
    if obj.filter_strategy:
        parsed = obj.filter_strategy(parsed)
    metadata = SourceMetadata(f"{env_loader.IDENTIFIER_PREFIX}_{identifier}", layer.prefix, "global")
    obj.update(parsed, loader_identifier=metadata, validate=validate)


def loader_module(layer: EnvLayer) -> str:
    """Register a Dynaconf loader for ``layer`` and return the import path to list in ``loaders``."""
    digest = hashlib.sha256(
        repr((layer.prefix, sorted(layer.env_map.items()), layer.raw, layer.empty_as_unset)).encode()
    ).hexdigest()[:16]
    name = f"{__name__}._loader_{digest}"
    if name not in sys.modules:
        module = types.ModuleType(name)
        module.__dict__["load"] = functools.partial(_load, layer)
        sys.modules[name] = module
    return name
