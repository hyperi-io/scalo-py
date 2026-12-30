# Project:   scalo
# File:      src/scalo/kafka/providers.py
# Purpose:   Kafka provider abstraction - normalise per-provider auth +
#            capabilities behind one open, generic identity.
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Kafka provider abstraction: one open ``KafkaProvider`` that normalises every provider quirk.

Each managed/self-hosted Kafka has its own weirdness across MANY axes - auth,
capabilities, metadata plane, schema registry, transport tuning - and this
module is the one place that combines them.

Two layers live here:

- The checkpoint-1 shape (``derive`` / ``validate`` / ``provider_config`` /
  ``DERIVATION``): a flat ``provider -> (security_protocol, sasl_mechanism)``
  table plus a librdkafka config-dict builder. Kept for backward
  compatibility - nothing below changes its behaviour.
- The full abstraction (``KafkaProvider`` Protocol + ``KnownProvider`` enum +
  ``ProviderCapabilities`` / ``AuthKind`` / ``MetadataMode`` /
  ``SchemaRegistry``): a generic, OPEN identity, not a closed set.
  ``KnownProvider`` implements it for the built-in providers via the SAME
  ``derive()`` table, so there is exactly one source of truth for the auth
  facts. A third party (e.g. AutoMQ) plugs in by implementing the
  ``KafkaProvider`` Protocol - no change to this module.

OPT-IN and self-contained. The core Kafka config in ``scalo.kafka.config`` works
without importing this module - reach for it when you want the provider to pick
the mechanism for you instead of hand-setting it.

One credential shape holds across every managed provider: SASL over TLS with a
username+password pair. Only the ``sasl.mechanism`` differs, and it is a property
of the PROVIDER, not a free choice:

- SCRAM-SHA-512 wherever the operator controls the broker or the platform offers
  SCRAM: self-hosted Apache Kafka / Strimzi, Redpanda (self-hosted AND Cloud),
  AWS MSK provisioned.
- PLAIN (API key) only where the platform mandates it - Confluent Cloud has no
  SCRAM. Always over TLS.
- IAM / OAUTHBEARER is a different credential shape and is quarantined (AWS MSK
  Serverless is IAM-only; provisioned MSK may opt into IAM). Not on the
  username+password contract.

The one hard security floor: PLAIN must ride an encrypted transport (SASL_SSL) -
never send a PLAIN password over a plaintext connection.

This table is the canonical record for this credential contract and is
MIRRORED in scalo-rs. Keep the two identical - change one, then the other.

This module is pure, generic FACT - it holds NO deployment policy. An app that
wants an opinionated contract ("SCRAM mandatory on brokers we own, never
weakened; only this blessed set is allowed") layers that ON TOP, opt-in, via
``scalo.kafka.contract``. The vanilla core here works irrespective of any such
opinion.
"""

import re
from dataclasses import dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from scalo.plugins import Plugins

# (security_protocol, sasl_mechanism) pairs.
_SCRAM = ("SASL_SSL", "SCRAM-SHA-512")
_SCRAM_NO_TLS = ("SASL_PLAINTEXT", "SCRAM-SHA-512")
_PLAIN = ("SASL_SSL", "PLAIN")

# Local dev with no auth.
PLAINTEXT = "plaintext"
# Quarantined: IAM auth (OAUTHBEARER token via the AWS MSK IAM callback) - a
# different credential shape AND client-lib requirement, not username+password.
# MANDATORY for MSK Serverless (IAM is its only auth); optional on provisioned MSK.
MSK_IAM = "msk_iam"

# provider -> (security_protocol, sasl_mechanism). The username+password contract.
DERIVATION: dict[str, tuple[str, str]] = {
    "strimzi": _SCRAM,  # self-hosted Apache Kafka / Strimzi
    "redpanda": _SCRAM,  # self-hosted Redpanda
    # The same brokers on a TLS-off listener. SCRAM is challenge-response, so the
    # password never crosses it. No PLAIN or OAUTHBEARER provider has such a key.
    "strimzi-no-tls": _SCRAM_NO_TLS,
    "redpanda-no-tls": _SCRAM_NO_TLS,
    "msk": _SCRAM,  # AWS MSK provisioned (SCRAM; serverless = msk_iam)
    "redpanda-cloud": _SCRAM,  # Redpanda Cloud (SASL_SSL + SCRAM-256/512)
    "confluent-cloud": _PLAIN,  # Confluent Cloud: no SCRAM -> API-key PLAIN over TLS
}

# Everything the presets know how to derive (for error messages).
KNOWN_PROVIDERS = sorted(DERIVATION) + [PLAINTEXT, MSK_IAM]


class KafkaProviderError(ValueError):
    """A Kafka provider/credential configuration that violates the presets."""


def derive(provider: str) -> tuple[str, str]:
    """Return ``(security_protocol, sasl_mechanism)`` for a provider.

    ``plaintext`` -> ``("PLAINTEXT", "")`` (local dev, no auth).
    ``*-no-tls``  -> ``("SASL_PLAINTEXT", "SCRAM-SHA-512")`` (a self-hosted
                     broker's TLS-off listener).
    ``msk_iam``   -> ``("SASL_SSL", "OAUTHBEARER")`` (quarantined IAM token path;
                     the caller wires the AWS MSK IAM callback, not user/pass).
    unknown       -> ``KafkaProviderError``.
    """
    if provider == PLAINTEXT:
        return ("PLAINTEXT", "")
    if provider == MSK_IAM:
        return ("SASL_SSL", "OAUTHBEARER")
    try:
        return DERIVATION[provider]
    except KeyError:
        raise KafkaProviderError(f"unknown kafka provider {provider!r}; expected one of {KNOWN_PROVIDERS}") from None


def validate(*, security_protocol: str, sasl_mechanism: str) -> None:
    """Refuse configurations that break the security floor. Raises ``KafkaProviderError``.

    - PLAIN credentials MUST ride SASL_SSL (never PLAIN over a plaintext transport).
    - A SASL protocol requires a mechanism, because librdkafka falls back to GSSAPI without one.
    - OAUTHBEARER rides SASL_SSL only, so the bearer token never crosses a plaintext transport.
    - A mechanism needs a SASL protocol (SASL_SSL or SASL_PLAINTEXT), where the client sends it.
    """
    # librdkafka reads a protocol in any case.
    protocol, mechanism = security_protocol.upper(), sasl_mechanism.upper()
    if mechanism == "OAUTHBEARER" and protocol != "SASL_SSL":
        raise KafkaProviderError("OAUTHBEARER requires security_protocol=SASL_SSL (never send a token over plaintext)")
    if mechanism == "PLAIN" and protocol != "SASL_SSL":
        raise KafkaProviderError(
            "PLAIN credentials require security_protocol=SASL_SSL (never send PLAIN over a plaintext transport)"
        )
    if protocol.startswith("SASL_") and not mechanism:
        raise KafkaProviderError(f"security_protocol={protocol} requires a sasl.mechanism")
    if mechanism and not protocol.startswith("SASL_"):
        raise KafkaProviderError(
            f"sasl.mechanism {sasl_mechanism} needs a SASL security_protocol, got {security_protocol or 'none'}"
        )


def login(provider: KafkaProvider) -> tuple[str, str]:
    """Return a provider's ``auth()`` in upper case, which every client takes.

    Raises:
        KafkaProviderError: It breaks the security floor (see :func:`validate`).
    """
    protocol, mechanism = provider.auth()
    validate(security_protocol=protocol, sasl_mechanism=mechanism)
    return protocol.upper(), mechanism.upper()


def provider_config(
    provider: str,
    brokers: str,
    username: str = "",
    password: str = "",
    *,
    plugins: Plugins | None = None,
) -> dict[str, Any]:
    """Build a librdkafka/confluent-kafka client config dict for a provider.

    The provider DERIVES ``security.protocol`` + ``sasl.mechanisms``; the caller
    supplies brokers + credentials. Merge the result with
    ``PRODUCER_DEFAULTS`` / ``CONSUMER_DEFAULTS`` / ``ADMIN_DEFAULTS`` as needed.

    ``plaintext`` yields an auth-free config (no SASL keys); every other provider
    (except the quarantined ``msk_iam``) needs a username + password.

    ``provider`` may also name one of the app's own in ``plugins``, whose
    ``transport_overrides()`` join the config beneath the keys set here.
    """
    found = find_provider(provider, plugins)
    proto, mech = login(found)

    config: dict[str, Any] = {
        **tuning(found),
        "bootstrap.servers": brokers,
        "security.protocol": proto,
    }
    if mech:
        config["sasl.mechanisms"] = mech
        config["sasl.username"] = username
        config["sasl.password"] = password
    return config


# =============================================================================
# Full provider abstraction (mirrors scalo-rs's `KafkaProvider` trait)
# =============================================================================
#
# Everything above (DERIVATION / derive / validate / provider_config) is the
# checkpoint-1 shape: a flat provider -> (protocol, mechanism) mapping. This
# section is the FULL abstraction: one open `KafkaProvider` behind which
# every provider-specific concern (auth, capabilities, metadata plane, schema
# registry, transport tuning) is normalised. `KnownProvider` implements it
# for the built-in providers using the SAME `derive()` table above, so
# there is exactly one source of truth for the auth facts.


class AuthKind(Enum):
    """The credential family a provider authenticates with."""

    USER_PASSWORD = "user_password"  # noqa: S105 -- credential FAMILY label, not a secret; SASL user+pass (SCRAM or PLAIN)
    IAM = "iam"  # AWS IAM (OAUTHBEARER token via the MSK IAM callback) - quarantined
    NONE = "none"  # No auth (local dev plaintext)


class MetadataMode(Enum):
    """The cluster metadata plane, a version-implication FACT.

    It shapes deployment and admin tooling (which admin features light up, how
    the cluster is stood up).
    """

    KRAFT = "kraft"  # KRaft (KIP-500) - no ZooKeeper. The modern default.
    ZOOKEEPER = "zookeeper"  # ZooKeeper-backed (legacy self-hosted)
    MANAGED = "managed"  # The platform hides the metadata plane (Confluent Cloud, MSK Serverless)


class SchemaRegistry(Enum):
    """A schema registry bundled with the provider, if any.

    The endpoint is a runtime connection detail. This is only which KIND, so a
    config emitter knows to wire it.
    """

    NONE = "none"  # No bundled registry - bring your own
    CONFLUENT = "confluent"  # Confluent Schema Registry (Confluent Cloud, or self-hosted)
    REDPANDA = "redpanda"  # Redpanda's built-in schema registry


@dataclass(frozen=True)
class ProviderCapabilities:
    """Provider-specific behaviour flags, the "weirdness" of each Kafka provider behind one type.

    Static data (no I/O). The cluster-control lifecycle that ACTS on these
    reads them from the opt-in lifecycle layer.
    """

    managed: bool  # Managed SaaS/cloud (vs a self-hosted broker you run in-cluster)
    always_on: bool  # Bills continuously while it exists - only DELETE stops spend (no pause)
    has_billable_side_resources: bool  # Cluster-create auto-provisions a billable side resource to sweep
    serverless: bool  # A serverless / elastic (pay-per-use) tier is available for this identity
    requires_tls: bool  # TLS is mandatory (managed clouds) vs optional (in-cluster dev / mesh TLS)
    auth_kind: AuthKind  # The credential family


@runtime_checkable
class KafkaProvider(Protocol):
    """The generic, open Kafka provider abstraction.

    Implement this for any provider - built-in or your own - to teach scalo
    its auth shape, capabilities, and transport tuning (``transport_overrides``).
    Mirrors scalo-rs's ``KafkaProvider`` trait. A third party (e.g. AutoMQ)
    plugs in by implementing this Protocol - no change to scalo required.
    ``KnownProvider`` (below) implements it via ordinary duck typing (no
    inheritance needed) - that is what makes the abstraction OPEN.
    """

    def name(self) -> str:
        """A stable identifier (e.g. ``"confluent-cloud"``). Used in config + logs."""
        ...

    def auth(self) -> tuple[str, str]:
        """The auth shape: ``(security_protocol, sasl_mechanism)``.

        An empty mechanism means no SASL (the plaintext dev case). Values are
        librdkafka strings.
        """
        ...

    def capabilities(self) -> ProviderCapabilities:
        """Behaviour flags that drive cost + lifecycle handling."""
        ...

    def metadata_mode(self) -> MetadataMode:
        """The metadata plane (KRaft / ZooKeeper / managed-hidden).

        Default: KRaft, the modern default. Self-hosted providers may run
        either; this is the recommended default.
        """
        return MetadataMode.KRAFT

    def schema_registry(self) -> SchemaRegistry:
        """A bundled schema registry, if the provider ships one. Default: none."""
        return SchemaRegistry.NONE

    def transport_overrides(self) -> dict[str, str]:
        """Provider-specific librdkafka overrides (transport tuning). Default: none."""
        return {}


class KnownProvider(Enum):
    """The built-in, generic providers, implementing ``KafkaProvider``.

    The canonical facts, mirrored from scalo-rs's ``KnownProvider`` enum.
    """

    STRIMZI = "strimzi"  # Self-hosted Apache Kafka / Strimzi - SCRAM-SHA-512
    REDPANDA = "redpanda"  # Self-hosted Redpanda - SCRAM-SHA-512
    STRIMZI_NO_TLS = "strimzi-no-tls"  # Strimzi's TLS-off listener - SASL_PLAINTEXT + SCRAM-SHA-512
    REDPANDA_NO_TLS = "redpanda-no-tls"  # Redpanda's TLS-off listener - SASL_PLAINTEXT + SCRAM-SHA-512
    MSK = "msk"  # AWS MSK provisioned - SCRAM-SHA-512 (serverless is IAM-only: MSK_IAM)
    REDPANDA_CLOUD = "redpanda-cloud"  # Redpanda Cloud - SASL_SSL + SCRAM-SHA-512
    CONFLUENT_CLOUD = "confluent-cloud"  # Confluent Cloud - no SCRAM, API-key PLAIN over TLS
    PLAINTEXT = "plaintext"  # Local dev broker with no auth
    MSK_IAM = "msk_iam"  # Quarantined: IAM auth (OAUTHBEARER). MANDATORY for MSK Serverless.

    @classmethod
    def parse(cls, value: str) -> KnownProvider:
        """Parse a provider key. The string keys match scalo-rs + dfe-engine.

        Raises ``KafkaProviderError`` with the list of known providers for an
        unknown key.
        """
        try:
            return cls(value)
        except ValueError:
            raise KafkaProviderError(f"unknown kafka provider {value!r}; expected one of {KNOWN_PROVIDERS}") from None

    def name(self) -> str:  # ty: ignore[incompatible-property-override]  # KafkaProvider.name() is a method, Enum.name a property
        """A stable identifier - the provider key itself (e.g. ``"strimzi"``).

        Deliberately shadows ``Enum.name`` (typeshed types it as a plain
        ``str`` property, hence the override waiver) so ``KnownProvider``
        satisfies ``KafkaProvider.name() -> str`` like every other provider -
        the enum's own member name is still reachable via ``self._name_``.
        """
        return self.value

    def auth(self) -> tuple[str, str]:
        """The auth shape, from the SAME table ``derive()`` uses above."""
        return derive(self.value)

    def capabilities(self) -> ProviderCapabilities:
        """Return this provider's behaviour flags."""
        # Self-hosted: you run the broker - no managed billing, TLS is the
        # operator's choice (in-cluster mesh often terminates it).
        self_hosted = ProviderCapabilities(
            managed=False,
            always_on=False,
            has_billable_side_resources=False,
            serverless=False,
            requires_tls=False,
            auth_kind=AuthKind.USER_PASSWORD,
        )
        # Managed base: SaaS/cloud, always-on billing, TLS mandatory, elastic tier.
        managed = ProviderCapabilities(
            managed=True,
            always_on=True,
            has_billable_side_resources=False,
            serverless=True,
            requires_tls=True,
            auth_kind=AuthKind.USER_PASSWORD,
        )
        if self in _SELF_HOSTED:
            return self_hosted
        if self is KnownProvider.MSK:
            # Provisioned MSK: fixed broker-hour capacity (MSK Serverless is
            # the separate MSK_IAM identity).
            return replace(managed, serverless=False)
        if self is KnownProvider.REDPANDA_CLOUD:
            return managed
        if self is KnownProvider.CONFLUENT_CLOUD:
            # Cluster-create auto-provisions a billable Flink compute pool to sweep.
            return replace(managed, has_billable_side_resources=True)
        if self is KnownProvider.PLAINTEXT:
            return replace(self_hosted, requires_tls=False, auth_kind=AuthKind.NONE)
        # MSK_IAM: MSK Serverless / IAM-auth - managed, IAM credential family.
        return replace(managed, auth_kind=AuthKind.IAM)

    def metadata_mode(self) -> MetadataMode:
        """Return this provider's metadata plane."""
        # Redpanda is KRaft-native (no ZooKeeper); Strimzi + local dev default
        # to KRaft on modern Kafka; provisioned MSK is KRaft-forward.
        if self in _SELF_HOSTED or self in (KnownProvider.PLAINTEXT, KnownProvider.MSK):
            return MetadataMode.KRAFT
        # The clouds hide their metadata plane entirely.
        return MetadataMode.MANAGED

    def schema_registry(self) -> SchemaRegistry:
        """Return the schema registry this provider bundles, if any."""
        if self is KnownProvider.CONFLUENT_CLOUD:
            return SchemaRegistry.CONFLUENT
        if self in (KnownProvider.REDPANDA, KnownProvider.REDPANDA_NO_TLS, KnownProvider.REDPANDA_CLOUD):
            return SchemaRegistry.REDPANDA
        return SchemaRegistry.NONE

    def transport_overrides(self) -> dict[str, str]:
        """Return no overrides, because no built-in provider needs transport tuning."""
        return {}


def find_provider(name: str, plugins: Plugins | None = None) -> KafkaProvider:
    """Return the provider ``name`` picks: one of the app's own in ``plugins``, or a built-in.

    Raises:
        KafkaProviderError: Neither has that name.
    """
    registered = plugins.kafka if plugins else {}
    if name in registered:
        return registered[name]
    if name not in KNOWN_PROVIDERS:
        expected = [*KNOWN_PROVIDERS, *sorted(registered.keys() - set(KNOWN_PROVIDERS))]
        raise KafkaProviderError(f"unknown kafka provider {name!r}; expected one of {expected}")
    return KnownProvider(name)


# Brokers, login and TLS, under every name librdkafka or scalo has for one.
_NOT_TUNING = re.compile(r"bootstrap|broker\.list|security|sasl|ssl|tls|oauth|https")
_SETTING = re.compile(r"[a-z0-9._]+")


def tuning(provider: KafkaProvider) -> dict[str, str]:
    """Return a provider's ``transport_overrides()``.

    Raises:
        KafkaProviderError: One of them is about the brokers, the login or TLS, isn't a librdkafka name,
            or has a value that isn't one line of text.
    """
    overrides = provider.transport_overrides()
    named = f"kafka provider {provider.name()!r}"
    if not isinstance(overrides, dict) or not all(isinstance(text, str) for pair in overrides.items() for text in pair):
        raise KafkaProviderError(f"{named} must give its overrides as a dict of strings")
    if taken := sorted(key for key in overrides if _NOT_TUNING.search(key.lower())):
        raise KafkaProviderError(f"{named} overrides {', '.join(taken)}, which its auth and the TLS profile decide")
    # A properties file has one setting a line, so a line break would add another.
    if odd := sorted(key for key, value in overrides.items() if not _SETTING.fullmatch(key) or not value.isprintable()):
        raise KafkaProviderError(f"{named} overrides {odd!r}, and a setting is a librdkafka name and one line of text")
    return overrides


# Brokers the operator runs, on either listener.
_SELF_HOSTED = frozenset(
    {KnownProvider.STRIMZI, KnownProvider.REDPANDA, KnownProvider.STRIMZI_NO_TLS, KnownProvider.REDPANDA_NO_TLS}
)
