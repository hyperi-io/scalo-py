#  Project:   scalo
#  File:      src/scalo/plugins/__init__.py
#  Purpose:   The parts an app adds to scalo or swaps for its own
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Add a part to scalo from your own project, under a name config picks it by.

    from scalo.plugins import Plugins
    from scalo.secrets import SecretsManager

    plugins = Plugins()
    plugins.register_secrets("acme_vault", AcmeVault.from_config)
    secrets = SecretsManager.from_config(settings.get("secrets"), plugins=plugins)

``scalo.plugins.check`` tests a plug-in, as ``<app> plugins check`` does. Installed packages are never
searched for plug-ins, so a dependency can't add one unseen.
"""

import functools
import re
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any

from scalo.secrets import ProviderType, SecretProvider
from scalo.secrets.types import SECRETS_SETTINGS

__all__ = ["Plugins", "SecretsConstructor"]

type SecretsConstructor = Callable[[Mapping[str, Any]], SecretProvider]
"""Builds a secrets provider from its config section, its keys in lower case, ``{}`` when it is empty."""

# A double _ separates the parts of an env var, so no name can have one.
_NAME = re.compile(r"[a-z0-9]+(_[a-z0-9]+)*")


def _build_secrets(name: str, constructor: SecretsConstructor, section: Mapping[str, Any]) -> SecretProvider:
    """Build a plug-in from its section.

    Raises:
        TypeError: The constructor returned something other than a ``SecretProvider``.
    """
    provider = constructor(section)
    if not isinstance(provider, SecretProvider):
        raise TypeError(f"the constructor of secrets plug-in {name!r} returned a {type(provider).__name__}")
    return provider


class Plugins:
    """The plug-ins one app registers. Each app builds its own, and nothing is shared across the process."""

    def __init__(self) -> None:
        self._secrets: dict[str, SecretsConstructor] = {}

    @property
    def secrets(self) -> Mapping[str, SecretsConstructor]:
        """The registered secrets constructors by name, read-only."""
        return MappingProxyType(self._secrets)

    def register_secrets(self, name: str, constructor: SecretsConstructor) -> None:
        """Add a secrets provider, which config picks as ``secrets.<name>`` and a source as ``provider: <name>``.

        Args:
            name: Lowercase letters and digits with single ``_`` between them, so an env var can set its section.
            constructor: Called with the ``secrets.<name>`` section.

        Raises:
            ValueError: The name is malformed, built in, registered already or a setting of the ``secrets`` section.
        """
        if not _NAME.fullmatch(name):
            raise ValueError(f"plug-in name {name!r} must be lowercase letters and digits, with single _ between them")
        if name in SECRETS_SETTINGS:
            raise ValueError(f"secrets.{name} is a setting, so no plug-in can have that name")
        if name in set(ProviderType):
            raise ValueError(f"{name!r} is a built-in secrets provider: replace_secrets swaps it for yours")
        if name in self._secrets:
            raise ValueError(f"a secrets plug-in is already registered as {name!r}")
        self._secrets[name] = functools.partial(_build_secrets, name, constructor)

    def replace_secrets(self, name: str, constructor: SecretsConstructor) -> None:
        """Swap a built-in secrets provider for your own, which reads the same config section.

        Args:
            name: The built-in's name. ``openbao`` covers ``vault``, its deprecated spelling.
            constructor: Called with the ``secrets.<name>`` section. ``file`` is always built, section or not.

        Raises:
            ValueError: No built-in has the name, or it is replaced already.
        """
        replaceable = sorted(set(ProviderType) - {ProviderType.VAULT})
        if name not in replaceable:
            raise ValueError(f"no built-in secrets provider {name!r} to replace: {', '.join(replaceable)}")
        if name in self._secrets:
            raise ValueError(f"the secrets provider {name!r} is already replaced")
        self._secrets[name] = functools.partial(_build_secrets, name, constructor)
