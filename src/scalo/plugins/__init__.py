#  Project:   scalo
#  File:      src/scalo/plugins/__init__.py
#  Purpose:   The parts an app adds to scalo or swaps for its own
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Add a part to scalo from your own project, under a name config picks it by.

    from scalo.config import settings
    from scalo.metrics import create_metrics
    from scalo.plugins import Plugins
    from scalo.secrets import SecretsManager

    plugins = Plugins()
    plugins.register_secrets("acme_vault", AcmeVault.from_config)
    plugins.register_metrics("acme_push", AcmePush)
    secrets = SecretsManager.from_config(settings.get("secrets"), plugins=plugins)
    metrics = create_metrics("orders", backend_config=settings.get("metrics"), plugins=plugins)

``scalo.plugins.check`` tests a plug-in, as ``<app> plugins check`` does. Installed packages are never
searched for plug-ins, so a dependency can't add one unseen.
"""

import functools
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from scalo.secrets import ProviderType, SecretProvider
from scalo.secrets.types import SECRETS_SETTINGS

if TYPE_CHECKING:
    # Loading the metrics package doubles this one's import time, and most apps add no backend.
    from scalo.kafka import KafkaProvider
    from scalo.logger.scrub import Scrubber
    from scalo.metrics import MetricsBackend

__all__ = ["MetricsConstructor", "Plugins", "ScrubberConstructor", "SecretsConstructor"]

type SecretsConstructor = Callable[[Mapping[str, Any]], SecretProvider]
"""Builds a secrets provider from its config section, its keys in lower case, ``{}`` when it is empty."""

type MetricsConstructor = Callable[[str, dict[str, Any]], MetricsBackend]
"""Builds a metrics backend from the app's name and its config section, its keys in lower case.

A :class:`~scalo.metrics.MetricsBackend` subclass that keeps the base ``__init__`` is one.
"""

type ScrubberConstructor = Callable[[Mapping[str, Any]], Scrubber]
"""Builds a log scrubber from its config section, its keys in lower case, ``{}`` when it is empty."""

# The keys of ``logger.scrub``, named here because loading the scrubber loads grippo.
_SCRUB_SETTINGS = frozenset(
    {
        "allow",
        "allow_marker",
        "allow_rules",
        "enabled",
        "except_fields",
        "fields",
        "hash_redaction",
        "log_fp",
        "log_levels",
        "metrics_enabled",
        "metrics_type_cardinality_cap",
        "observe_only",
        "observe_rules",
        "pii",
        "secrets",
        "settings",
        "skip_log_fp",
        "type",
    }
)
# Keys of the ``metrics`` section that are no backend's settings.
_METRICS_SETTINGS = frozenset({"address", "backend", "namespace", "otel"})
_METRICS_BACKENDS = frozenset({"opentelemetry", "prometheus"})
# Named here because loading scalo.kafka needs the kafka extra.
_KAFKA_PROVIDERS = frozenset(
    {
        "confluent-cloud",
        "msk",
        "msk_iam",
        "plaintext",
        "redpanda",
        "redpanda-cloud",
        "redpanda-no-tls",
        "strimzi",
        "strimzi-no-tls",
    }
)

# A double _ separates the parts of an env var, so no name can have one, and config reads a bare number as one.
_NAME = re.compile(r"[a-z][a-z0-9]*(_[a-z0-9]+)*")


def _build_secrets(name: str, constructor: SecretsConstructor, section: Mapping[str, Any]) -> SecretProvider:
    """Build a plug-in from its section.

    Raises:
        TypeError: The constructor returned something other than a ``SecretProvider``.
    """
    provider = constructor(section)
    if not isinstance(provider, SecretProvider):
        raise TypeError(f"the constructor of secrets plug-in {name!r} returned a {type(provider).__name__}")
    return provider


def _build_metrics(
    name: str, constructor: MetricsConstructor, app_name: str, section: dict[str, Any]
) -> MetricsBackend:
    """Build a backend from its section.

    Raises:
        TypeError: The constructor returned something other than a ``MetricsBackend``.
    """
    from scalo.metrics import MetricsBackend

    backend = constructor(app_name, section)
    if not isinstance(backend, MetricsBackend):
        raise TypeError(f"the constructor of metrics plug-in {name!r} returned a {type(backend).__name__}")
    return backend


def _build_scrubber(name: str, constructor: ScrubberConstructor, section: Mapping[str, Any]) -> Scrubber:
    """Build a scrubber from its section.

    Raises:
        TypeError: The constructor returned something with no ``scrub``.
    """
    from scalo.logger.scrub import Scrubber

    scrubber = constructor(section)
    if not isinstance(scrubber, Scrubber):
        raise TypeError(f"the constructor of scrubber plug-in {name!r} returned a {type(scrubber).__name__}")
    return scrubber


_NO_NAMES: Mapping[str, str] = MappingProxyType({})


class _Part[T]:
    """One part of scalo that takes plug-ins, and those registered, by the name config picks them by."""

    def __init__(
        self, part: str, built_in: Iterable[str], *, settings: Collection[str] = (), old: Mapping[str, str] = _NO_NAMES
    ):
        self._part = part
        self._built_in = frozenset(built_in)
        self._settings = settings
        self._old = old
        """Deprecated spellings of a built-in, each with the name that replaces it."""
        self.held: dict[str, T] = {}

    def add(self, name: str, constructor: T) -> None:
        if not _NAME.fullmatch(name):
            raise ValueError(
                f"plug-in name {name!r} must be lowercase letters and digits, a letter first, with single _ between them"
            )
        if name in self._settings:
            raise ValueError(f"{self._part}.{name} is a setting, so no plug-in can have that name")
        if name in self._built_in or name in self._old:
            built_in = self._old.get(name, name)
            raise ValueError(
                f"{name!r} is built in to {self._part}: replace_{self._part}({built_in!r}, ...) swaps it for yours"
            )
        if name in self.held:
            raise ValueError(f"a {self._part} plug-in is already registered as {name!r}")
        self.held[name] = constructor

    def swap(self, name: str, constructor: T) -> None:
        if name not in self._built_in:
            raise ValueError(f"no built-in called {name!r} in {self._part}: {', '.join(sorted(self._built_in))}")
        if name in self.held:
            raise ValueError(f"{name!r} is already replaced in {self._part}")
        self.held[name] = constructor


class Plugins:
    """The plug-ins one app registers. Each app builds its own, and nothing is shared across the process."""

    def __init__(self) -> None:
        self._secrets = _Part[SecretsConstructor](
            "secrets",
            set(ProviderType) - {ProviderType.VAULT},
            settings=SECRETS_SETTINGS,
            old={ProviderType.VAULT: ProviderType.OPENBAO.value},
        )
        self._kafka: _Part[KafkaProvider] = _Part("kafka", _KAFKA_PROVIDERS)
        self._metrics = _Part[MetricsConstructor]("metrics", _METRICS_BACKENDS, settings=_METRICS_SETTINGS)
        self._scrubber: _Part[ScrubberConstructor] = _Part("logger.scrub", (), settings=_SCRUB_SETTINGS)

    @property
    def secrets(self) -> Mapping[str, SecretsConstructor]:
        """The registered secrets constructors by name, read-only."""
        return MappingProxyType(self._secrets.held)

    @property
    def metrics(self) -> Mapping[str, MetricsConstructor]:
        """The registered metrics constructors by name, read-only."""
        return MappingProxyType(self._metrics.held)

    @property
    def kafka(self) -> Mapping[str, KafkaProvider]:
        """The registered Kafka providers by name, read-only."""
        return MappingProxyType(self._kafka.held)

    @property
    def scrubber(self) -> Mapping[str, ScrubberConstructor]:
        """The registered scrubber constructors by name, read-only."""
        return MappingProxyType(self._scrubber.held)

    def register_kafka(self, name: str, provider: KafkaProvider) -> None:
        """Add a Kafka provider, which ``provider_config`` and the tool configs find by name.

        Args:
            name: Lowercase letters and digits with single ``_`` between them, and what ``provider.name()`` returns.
            provider: The provider, which holds facts and no connection.

        Raises:
            ValueError: The name is malformed, built in or registered already, or isn't the provider's own.
        """
        if provider.name() != name:
            raise ValueError(f"the Kafka provider registered as {name!r} calls itself {provider.name()!r}")
        self._kafka.add(name, provider)

    def replace_kafka(self, name: str, provider: KafkaProvider) -> None:
        """Swap a built-in Kafka provider for your own.

        Raises:
            ValueError: No built-in has the name, it is replaced already, or it isn't the provider's own.
        """
        if provider.name() != name:
            raise ValueError(f"the Kafka provider replacing {name!r} calls itself {provider.name()!r}")
        self._kafka.swap(name, provider)

    def register_secrets(self, name: str, constructor: SecretsConstructor) -> None:
        """Add a secrets provider, which config picks as ``secrets.<name>`` and a source as ``provider: <name>``.

        Args:
            name: Lowercase letters and digits with single ``_`` between them, so an env var can set its section.
            constructor: Called with the ``secrets.<name>`` section.

        Raises:
            ValueError: The name is malformed, built in, registered already or a setting of the ``secrets`` section.
        """
        self._secrets.add(name, functools.partial(_build_secrets, name, constructor))

    def replace_secrets(self, name: str, constructor: SecretsConstructor) -> None:
        """Swap a built-in secrets provider for your own, which reads the same config section.

        Args:
            name: The built-in's name. ``openbao`` covers ``vault``, its deprecated spelling.
            constructor: Called with the ``secrets.<name>`` section. ``file`` is always built, section or not.

        Raises:
            ValueError: No built-in has the name, or it is replaced already.
        """
        self._secrets.swap(name, functools.partial(_build_secrets, name, constructor))

    def register_metrics(self, name: str, constructor: MetricsConstructor) -> None:
        """Add a metrics backend, which config picks as ``metrics.backend: <name>``.

        Args:
            name: Lowercase letters and digits with single ``_`` between them, so an env var can set its section.
            constructor: Called with the app's name and the ``metrics.<name>`` section, ``{}`` when it is empty.

        Raises:
            ValueError: The name is malformed, built in, registered already or a setting of the ``metrics`` section.
        """
        self._metrics.add(name, functools.partial(_build_metrics, name, constructor))

    def replace_metrics(self, name: str, constructor: MetricsConstructor) -> None:
        """Swap a built-in metrics backend for your own.

        Args:
            name: ``opentelemetry`` or ``prometheus``.
            constructor: Called with the app's name and the section: ``metrics.otel`` for ``opentelemetry``,
                ``metrics.prometheus`` for ``prometheus``.

        Raises:
            ValueError: No built-in has the name, or it is replaced already.
        """
        self._metrics.swap(name, functools.partial(_build_metrics, name, constructor))

    def register_scrubber(self, name: str, constructor: ScrubberConstructor) -> None:
        """Add a log scrubber, which config picks as ``logger.scrub.type: <name>``.

        It runs on the text scalo's own scrubber leaves, so it can't unmask anything.

        Args:
            name: Lowercase letters and digits with single ``_`` between them, so an env var can set its section.
            constructor: Called with the ``logger.scrub.<name>`` section, each time the logger is set up.

        Raises:
            ValueError: The name is malformed, registered already or a setting of the ``logger.scrub`` section.
        """
        self._scrubber.add(name, functools.partial(_build_scrubber, name, constructor))
