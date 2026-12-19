# Project:   scalo
# File:      tests/unit/test_kafka.py
# Purpose:   Unit tests for scalo.kafka module
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Unit tests for scalo.kafka module.

TDD approach: Write failing tests first, then implement to make them pass.
"""

import json
import time
from pathlib import Path

import pytest
from confluent_kafka import TopicPartition

from scalo.crypto import CryptoProfile, TlsException
from scalo.crypto.iana import data_text
from scalo.kafka.config import ADMIN_DEFAULTS, librdkafka_tls_settings, merge_config
from scalo.kafka.openssl_floor import Floor

# =============================================================================
# Types and Config (Foundation)
# =============================================================================


class TestDefaults:
    """Tests for corporate default configurations."""

    def test_producer_defaults_has_acks_all(self):
        """Producer defaults should require all replicas to acknowledge."""
        from scalo.kafka.config import PRODUCER_DEFAULTS

        assert PRODUCER_DEFAULTS["acks"] == "all"

    def test_producer_defaults_are_idempotent(self):
        """Producer defaults turn idempotence on with acks=all, as scalo-rs does."""
        from scalo.kafka.config import PRODUCER_DEFAULTS

        assert PRODUCER_DEFAULTS["enable.idempotence"] is True
        assert PRODUCER_DEFAULTS["acks"] == "all"
        assert PRODUCER_DEFAULTS["retries"] >= 1

    def test_consumer_defaults_use_cooperative_sticky(self):
        """A group mixing scalo-py and scalo-rs members agrees on one assignor."""
        from scalo.kafka.config import CONSUMER_DEFAULTS

        assert CONSUMER_DEFAULTS["partition.assignment.strategy"] == "cooperative-sticky"

    @pytest.mark.parametrize("user_key", ["message.timeout.ms", "delivery.timeout.ms"])
    def test_a_user_delivery_timeout_replaces_the_default_under_either_name(self, user_key):
        """librdkafka takes whichever of the pair it applies last, so only the user's may survive."""
        from scalo.kafka.config import PRODUCER_DEFAULTS, merge_config

        merged = merge_config({user_key: 5000}, PRODUCER_DEFAULTS)
        assert merged[user_key] == 5000
        other = "delivery.timeout.ms" if user_key == "message.timeout.ms" else "message.timeout.ms"
        assert other not in merged

    def test_producer_defaults_has_zstd_compression(self):
        """Producer defaults should use zstd compression at level 3."""
        from scalo.kafka.config import PRODUCER_DEFAULTS

        assert PRODUCER_DEFAULTS["compression.type"] == "zstd"
        assert PRODUCER_DEFAULTS["compression.level"] == 3

    def test_producer_defaults_has_retries(self):
        """Producer defaults should have retry configuration."""
        from scalo.kafka.config import PRODUCER_DEFAULTS

        assert PRODUCER_DEFAULTS["retries"] >= 3

    def test_consumer_defaults_has_earliest_offset(self):
        """Consumer defaults should start from earliest offset."""
        from scalo.kafka.config import CONSUMER_DEFAULTS

        assert CONSUMER_DEFAULTS["auto.offset.reset"] == "earliest"

    def test_consumer_defaults_has_auto_commit_disabled(self):
        """Consumer defaults should disable auto commit for manual control."""
        from scalo.kafka.config import CONSUMER_DEFAULTS

        assert CONSUMER_DEFAULTS["enable.auto.commit"] is False

    def test_consumer_defaults_has_session_timeout(self):
        """Consumer defaults should have reasonable session timeout."""
        from scalo.kafka.config import CONSUMER_DEFAULTS

        assert CONSUMER_DEFAULTS["session.timeout.ms"] >= 30000

    def test_admin_defaults_exist(self):
        """Admin defaults should exist."""
        from scalo.kafka.config import ADMIN_DEFAULTS

        assert isinstance(ADMIN_DEFAULTS, dict)


class TestConfigMerge:
    """Tests for configuration merge logic."""

    def test_merge_config_applies_defaults(self):
        """Merge should apply defaults when no user config provided."""
        from scalo.kafka.config import PRODUCER_DEFAULTS, merge_config

        user_config = {"bootstrap.servers": "localhost:9092"}
        merged = merge_config(user_config, PRODUCER_DEFAULTS)

        assert merged["bootstrap.servers"] == "localhost:9092"
        assert merged["acks"] == "all"
        assert merged["retries"] >= 1  # At-least-once delivery

    def test_merge_config_user_overrides_defaults(self):
        """User config should override defaults."""
        from scalo.kafka.config import PRODUCER_DEFAULTS, merge_config

        user_config = {
            "bootstrap.servers": "localhost:9092",
            "acks": "1",  # Override default
        }
        merged = merge_config(user_config, PRODUCER_DEFAULTS)

        assert merged["acks"] == "1"  # User override wins
        assert merged["retries"] >= 1  # Default preserved

    def test_merge_config_preserves_user_keys(self):
        """Merge should preserve user-specific keys not in defaults."""
        from scalo.kafka.config import PRODUCER_DEFAULTS, merge_config

        user_config = {
            "bootstrap.servers": "localhost:9092",
            "client.id": "my-producer",  # Not in defaults
        }
        merged = merge_config(user_config, PRODUCER_DEFAULTS)

        assert merged["client.id"] == "my-producer"

    def test_merge_config_default_zstd_keeps_level(self):
        """The default codec keeps its paired compression.level."""
        from scalo.kafka.config import PRODUCER_DEFAULTS, merge_config

        user_config = {"bootstrap.servers": "localhost:9092"}
        merged = merge_config(user_config, PRODUCER_DEFAULTS)

        assert merged["compression.type"] == "zstd"
        assert merged["compression.level"] == 3

    def test_merge_config_codec_override_drops_level(self):
        """Switching the codec without a level must not inherit zstd's level 3.

        lz4 treats any level above 0 as its slow high-compression mode, so
        carrying the zstd tuning value across an override would silently
        change lz4's behaviour.
        """
        from scalo.kafka.config import PRODUCER_DEFAULTS, merge_config

        user_config = {
            "bootstrap.servers": "localhost:9092",
            "compression.type": "lz4",
        }
        merged = merge_config(user_config, PRODUCER_DEFAULTS)

        assert merged["compression.type"] == "lz4"
        assert "compression.level" not in merged

    def test_merge_config_codec_override_with_explicit_level_wins(self):
        """A user-supplied compression.level survives a codec override."""
        from scalo.kafka.config import PRODUCER_DEFAULTS, merge_config

        user_config = {
            "bootstrap.servers": "localhost:9092",
            "compression.type": "lz4",
            "compression.level": 8,
        }
        merged = merge_config(user_config, PRODUCER_DEFAULTS)

        assert merged["compression.type"] == "lz4"
        assert merged["compression.level"] == 8

    def test_merge_config_codec_override_by_alias_replaces_default(self):
        """compression.codec is librdkafka's other name for the codec, so it replaces ours."""
        from scalo.kafka.config import PRODUCER_DEFAULTS, merge_config

        user_config = {
            "bootstrap.servers": "localhost:9092",
            "compression.codec": "lz4",
        }
        merged = merge_config(user_config, PRODUCER_DEFAULTS)

        assert merged["compression.codec"] == "lz4"
        assert "compression.type" not in merged
        assert "compression.level" not in merged

    def test_merge_config_codec_match_ignores_case(self):
        """librdkafka reads the codec name case-insensitively, so ZSTD keeps the level."""
        from scalo.kafka.config import PRODUCER_DEFAULTS, merge_config

        user_config = {
            "bootstrap.servers": "localhost:9092",
            "compression.type": "ZSTD",
        }
        merged = merge_config(user_config, PRODUCER_DEFAULTS)

        assert merged["compression.level"] == 3

    def test_merge_config_alias_replaces_any_default(self):
        """Every aliased default gives way to the user's other name for it."""
        from scalo.kafka.config import PRODUCER_DEFAULTS, merge_config

        user_config = {
            "bootstrap.servers": "localhost:9092",
            "request.required.acks": "1",
            "queue.buffering.max.ms": 20,
            "message.send.max.retries": 9,
        }
        merged = merge_config(user_config, PRODUCER_DEFAULTS)

        assert "acks" not in merged
        assert "linger.ms" not in merged
        assert "retries" not in merged
        assert merged["request.required.acks"] == "1"

    def test_verify_ssl_true_by_default(self):
        """SSL verification should be enabled by default (not set explicitly)."""
        from scalo.kafka.config import PRODUCER_DEFAULTS, merge_config

        user_config = {"bootstrap.servers": "localhost:9092"}
        merged = merge_config(user_config, PRODUCER_DEFAULTS)

        # Should not be set, letting librdkafka use its default (true)
        assert "enable.ssl.certificate.verification" not in merged


# =============================================================================
# The tls section
# =============================================================================

_PARITY = json.loads(data_text("crypto_profiles_parity.json"))
_CNSA2_KAFKA = next(case["kafka"] for case in _PARITY["cases"] if case["name"] == "cnsa2")
_CA_ONE = "-----BEGIN CERTIFICATE-----\nONE\n-----END CERTIFICATE-----\n"
_CA_TWO = "-----BEGIN CERTIFICATE-----\nTWO\n-----END CERTIFICATE-----\n"


@pytest.fixture
def clean_settings(monkeypatch):
    """A throwaway settings store with no kafka or tls section, and no CA variables."""
    from scalo.config import get_config, settings
    from scalo.crypto import exception

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setattr(exception, "_logged", set())
    throwaway = get_config(load_dotenv=False, merge_existing=False)
    throwaway.configure()
    monkeypatch.setattr(settings, "_wrapped", throwaway._wrapped)
    return settings


@pytest.fixture
def ca_files(tmp_path):
    """Two CA PEM files, returned as their paths."""
    one, two = tmp_path / "one.pem", tmp_path / "two.pem"
    one.write_text(_CA_ONE, encoding="utf-8")
    two.write_text(_CA_TWO, encoding="utf-8")
    return str(one), str(two)


def _merged(user_config: dict) -> dict:
    from scalo.kafka.config import ADMIN_DEFAULTS, merge_config

    return merge_config({"bootstrap.servers": "localhost:9092", **user_config}, ADMIN_DEFAULTS)


def _ssl(merged: dict) -> dict:
    return {key: value for key, value in merged.items() if key.startswith("ssl.")}


@pytest.mark.parametrize("case", _PARITY["cases"], ids=[c["name"] for c in _PARITY["cases"]])
def test_kafka_sets_the_lists_scalo_rs_sets(clean_settings, case):
    """A client-only profile, whose Kafka lists the fixture leaves null, fails the tls section's load."""
    profile = CryptoProfile(case["name"])
    tls = {"security.protocol": "SSL", "tls": {"profile": case["name"]}}
    if case["kafka"] is None:
        with pytest.raises(ValueError) as raised:
            librdkafka_tls_settings(profile)
        assert str(raised.value) == _PARITY["rules"]["client_only_error"]
        with pytest.raises(ValueError) as raised:
            _merged(tls)
        assert str(raised.value) == "kafka: tls.profile: " + _PARITY["rules"]["client_only_error"]
        return
    assert librdkafka_tls_settings(profile) == case["kafka"]
    merged = _merged(tls)
    assert {key: merged[key] for key in case["kafka"]} == case["kafka"]


@pytest.mark.parametrize("case", _PARITY["kafka_exceptions"], ids=[c["case"] for c in _PARITY["kafka_exceptions"]])
def test_kafka_widens_the_lists_as_scalo_rs_does(clean_settings, case):
    """Each exception's Kafka lists, or its refusal, are scalo-rs's, through the function and the tls section."""
    axes = {"versions": case["versions"], "ciphers": case["ciphers"]}
    exception = TlsException("fixture", "a fixture broker", **axes)
    tls = {"profile": case["profile"], "exception": {"name": "fixture", "reason": "a fixture broker", **axes}}
    outcome = case["outcome"]
    if "refused" in outcome:
        with pytest.raises(ValueError) as raised:
            librdkafka_tls_settings(CryptoProfile(case["profile"]), exception)
        assert str(raised.value) == outcome["refused"]
        with pytest.raises(ValueError) as raised:
            _merged({"security.protocol": "SSL", "tls": tls})
        assert str(raised.value) == "kafka: tls: " + outcome["refused"]
        return
    assert librdkafka_tls_settings(CryptoProfile(case["profile"]), exception) == outcome["kafka"]
    merged = merge_config({"bootstrap.servers": "b:9093", "security.protocol": "SSL", "tls": tls}, ADMIN_DEFAULTS)
    assert {key: merged[key] for key in outcome["kafka"]} == outcome["kafka"]
    assert merged.tls_floor == Floor(CryptoProfile.CNSA2, "fixture" if outcome["enables_tls12"] else None)


# The schemes public_pki adds to cnsa2.
_PUBLIC_PKI = {
    "ecdsa_secp256r1_sha256",
    "ecdsa_secp521r1_sha512",
    "rsa_pss_rsae_sha512",
    "rsa_pss_rsae_sha384",
    "rsa_pss_rsae_sha256",
    "rsa_pkcs1_sha512",
    "rsa_pkcs1_sha384",
    "rsa_pkcs1_sha256",
}


@pytest.mark.parametrize(
    "exception",
    [
        {
            "name": "msk",
            "reason": "the brokers present a public CA chain",
            "groups": "x25519",
            "signatures": "public_pki",
        },
        "public-rest",
    ],
    ids=["spelt out", "public-rest"],
)
def test_a_kafka_exception_widens_groups_and_signatures(clean_settings, exception):
    """The sigalgs compare as a set, since scalo-rs takes their order from rustls."""
    tls = {"exception": exception}
    merged = merge_config({"bootstrap.servers": "b:9093", "security.protocol": "SSL", "tls": tls}, ADMIN_DEFAULTS)
    assert merged["ssl.cipher.suites"] == _CNSA2_KAFKA["ssl.cipher.suites"]
    assert merged["ssl.curves.list"] == "MLKEM1024:SecP384r1MLKEM1024:secp384r1:x25519"
    sigalgs = merged["ssl.sigalgs.list"].split(":")
    assert sigalgs[:2] == _CNSA2_KAFKA["ssl.sigalgs.list"].split(":")
    assert len(sigalgs) == 10
    assert set(sigalgs[2:]) == _PUBLIC_PKI
    assert merged.tls_floor == Floor(CryptoProfile.CNSA2)


def test_a_kafka_exception_refuses_extends(clean_settings):
    """Every entry adds a TLS 1.3 suite, which librdkafka can't set per client."""
    tls = {"exception": {"name": "msk", "reason": "r", "extends": "mozilla-intermediate"}}
    with pytest.raises(ValueError) as raised:
        _merged({"security.protocol": "SSL", "tls": tls})
    assert str(raised.value) == (
        "kafka: tls: TLS exception `msk` extends `mozilla-intermediate`: every entry adds a TLS 1.3 suite, which a "
        "Kafka connection takes only from the OPENSSL_CONF floor file: name the entry's TLS 1.2 suites, groups and "
        "signatures instead"
    )


# security.protocol, the tls section (a callable of the CA paths), the env, the ssl.* keys merged
_SSL_PROPERTY_CASES = [
    ("plaintext sets nothing", "PLAINTEXT", None, {}, {}),
    ("ssl takes probe", "SSL", None, {}, {"ssl.ca.location": "probe", **_CNSA2_KAFKA}),
    ("sasl_ssl any case", " sasl_SSL ", None, {}, {"ssl.ca.location": "probe", **_CNSA2_KAFKA}),
    (
        "SSL_CERT_FILE",
        "SSL",
        None,
        {"SSL_CERT_FILE": "/etc/ca.pem", "SSL_CERT_DIR": "/etc/certs"},
        {"ssl.ca.location": "/etc/ca.pem", **_CNSA2_KAFKA},
    ),
    (
        "blank SSL_CERT_FILE, SSL_CERT_DIR",
        "SSL",
        None,
        {"SSL_CERT_FILE": " ", "SSL_CERT_DIR": "/etc/certs"},
        {"ssl.ca.location": "/etc/certs", **_CNSA2_KAFKA},
    ),
    (
        "bundle of one",
        "SSL",
        lambda one, _two: {"trust": "bundle", "ca_paths": one},
        {},
        {"ssl.ca.location": "<one>", **_CNSA2_KAFKA},
    ),
    (
        "bundle of two",
        "SSL",
        lambda one, two: {"trust": "bundle", "ca_paths": [one, two]},
        {},
        {"ssl.ca.pem": _CA_ONE + "\n" + _CA_TWO + "\n", **_CNSA2_KAFKA},
    ),
    (
        "unreadable CA named",
        "SSL",
        lambda one, two: {"trust": "bundle", "ca_paths": [one, two + ".missing"]},
        {},
        {"ssl.ca.location": "<two>.missing", **_CNSA2_KAFKA},
    ),
    (
        "client identity on plaintext",
        "PLAINTEXT",
        lambda one, two: {"client_cert_path": one, "client_key_path": two},
        {},
        {"ssl.certificate.location": "<one>", "ssl.key.location": "<two>"},
    ),
    (
        "profile key in any case",
        "SSL",
        lambda one, _two: {"PROFILE": "cnsa2-strict", "trust": "bundle", "ca_paths": [one]},
        {},
        {
            "ssl.ca.location": "<one>",
            "ssl.cipher.suites": _CNSA2_KAFKA["ssl.cipher.suites"],
            "ssl.curves.list": "MLKEM1024",
            "ssl.sigalgs.list": "mldsa87",
        },
    ),
]


@pytest.mark.parametrize(
    ("protocol", "tls", "env", "expected"),
    [c[1:] for c in _SSL_PROPERTY_CASES],
    ids=[c[0] for c in _SSL_PROPERTY_CASES],
)
def test_the_tls_section_becomes_librdkafkas_ssl_properties(
    clean_settings, monkeypatch, ca_files, protocol, tls, env, expected
):
    """CA files, identity and the profile's lists land on librdkafka's keys as scalo-rs sets them."""
    one, two = ca_files
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    user = {"security.protocol": protocol} | ({} if tls is None else {"tls": tls(one, two)})
    expected = {key: value.replace("<one>", one).replace("<two>", two) for key, value in expected.items()}
    merged = _merged(user)
    assert _ssl(merged) == expected
    assert "tls" not in merged
    assert "enable.ssl.certificate.verification" not in merged


def test_native_trust_puts_the_os_store_before_the_files(clean_settings, ca_files):
    import ssl

    one, two = ca_files
    merged = _merged({"security.protocol": "SSL", "tls": {"ca_paths": [one, two]}})
    store = ssl.create_default_context().get_ca_certs(binary_form=True)
    os_pem = "".join(ssl.DER_cert_to_PEM_cert(der) for der in store)
    assert merged["ssl.ca.pem"] == os_pem + _CA_ONE + "\n" + _CA_TWO + "\n"
    assert "ssl.ca.location" not in merged


def test_a_raw_ssl_key_wins_over_the_tls_section(clean_settings, ca_files):
    merged = _merged(
        {
            "security.protocol": "SSL",
            "ssl.ca.location": "/raw/ca.pem",
            "tls": {"profile": "cnsa2", "trust": "bundle", "ca_paths": ca_files[0]},
        }
    )
    assert merged["ssl.ca.location"] == "/raw/ca.pem"
    assert merged["ssl.curves.list"] == _CNSA2_KAFKA["ssl.curves.list"]


@pytest.mark.parametrize(
    ("key", "axis"),
    [("ssl.cipher.suites", "ciphers"), ("SSL.Curves.List", "groups"), ("ssl.sigalgs.list", "signatures")],
)
@pytest.mark.parametrize("layer", ["config", "defaults"])
def test_a_raw_tls_list_is_refused(clean_settings, key, axis, layer):
    """The profile owns the TLS lists, so a config or a default naming one is pointed at the exception axis."""
    user = {"bootstrap.servers": "b:9093", "security.protocol": "SSL"}
    defaults = dict(ADMIN_DEFAULTS)
    (user if layer == "config" else defaults)[key] = "X25519"
    with pytest.raises(ValueError) as raised:
        merge_config(user, defaults)
    assert str(raised.value) == (
        f"kafka: `{key}` sets a TLS list scalo derives from tls.profile: widen the profile with tls.exception "
        f"`{axis}` instead"
    )


@pytest.mark.parametrize("source", ["settings file", "prefixed env"])
def test_the_cascade_kafka_tls_section_applies_when_the_config_has_none(clean_settings, monkeypatch, tmp_path, source):
    from scalo.config import get_config, settings

    if source == "settings file":
        clean_settings.set("kafka", {"tls": {"profile": "cnsa2-strict"}})
    else:
        monkeypatch.setenv("DFE_KAFKA__TLS__PROFILE", "cnsa2-strict")
        loaded = get_config(env_prefix="DFE", load_dotenv=False, merge_existing=False)
        loaded.configure()
        monkeypatch.setattr(settings, "_wrapped", loaded._wrapped)
    assert _merged({"security.protocol": "SSL"})["ssl.sigalgs.list"] == "mldsa87"
    assert _merged({"security.protocol": "SSL", "tls": {}})["ssl.sigalgs.list"] == _CNSA2_KAFKA["ssl.sigalgs.list"]


# the tls section, or a tls.profiles cascade section under "profiles", and the refusal
_TLS_REFUSALS = [
    ({"ca_path": "/ca.pem"}, "`ca_path` is removed: set ca_paths, one path or a list (docs/migrations.md)"),
    ({"native_roots": True}, "`native_roots` is removed: set trust: native, or trust: bundle"),
    ({"extra_roots": ["/ca.pem"]}, "`extra_roots` is removed: set ca_paths"),
    ({"exclusive": True}, "`exclusive` is removed: set trust: bundle"),
    ({"domain": "kafka"}, "`domain` is removed: set server_name"),
    ({"client_cert": "/c.pem"}, "`client_cert` is removed: set client_cert_path"),
    ({"client_key": "/k.pem"}, "`client_key` is removed: set client_key_path"),
    ({"skip_verify": True}, "unknown field `skip_verify`"),
    ({"pin_sha256": ["abc"]}, "tls.pin_sha256 is not taken: librdkafka checks the broker's chain and name"),
    ({"server_name": "kafka"}, "tls.server_name is not taken: librdkafka checks each broker's own name"),
    ({"key_share": "classical"}, "tls.key_share classical is not taken"),
    ({"key_share": "hybrid"}, "tls.key_share: unknown `hybrid`, expected profile or classical"),
    ({"profile": "strongest"}, "tls.profile: unknown TLS profile `strongest`"),
    ({"profile": "fips"}, "tls.profile: TLS profile `fips` needs a FIPS 140-3 build"),
    ({"profile": "standard"}, "tls.profile: TLS profile `standard` is retired: name cnsa2"),
    ({"profile": "highsec"}, "tls.profile: TLS profile `highsec` is retired: name cnsa2"),
    (
        {"profile": "cnsa2-strict", "exception": {"name": "a", "reason": "r", "groups": "x25519"}},
        "tls: TLS exception `a`: profile cnsa2-strict takes no exception",
    ),
    ({"exception": {"name": "a", "reason": "r", "curves": "x25519"}}, "tls: TLS exception: unknown field `curves`"),
    ({"exception": {"name": "a", "reason": "r", "groups": "x9"}}, "TLS exception `a` groups: `x9` is not one"),
    ({"profile": "cnsa2-strict", "exception": "public-rest"}, "tls: TLS exception `public-rest`: profile cnsa2-strict"),
    ({"exception": "Public-Rest"}, "tls: TLS exception `Public-Rest` is not a built-in one: name `public-rest`"),
    ({"exception": ["public-rest"]}, "tls: TLS exception: `exception` is neither a built-in exception's name nor"),
    ({"trust": "system"}, "tls.trust: unknown `system`, expected native, platform or bundle"),
    ({"trust": "platform"}, "tls.trust platform is Windows only for Kafka"),
    ({"trust": "bundle"}, "tls.trust bundle needs a CA file in ca_paths"),
    ({"client_cert_path": "/c.pem"}, "mutual TLS needs both client_cert_path and client_key_path"),
    ({"client_key_path": "/k.pem"}, "mutual TLS needs both client_cert_path and client_key_path"),
    ("not a mapping", "kafka: tls is not a mapping"),
    ({"profiles": {"cnsa2": {"allow_tls12": True}}}, "kafka: TLS profiles: cnsa2 is TLS 1.3 only"),
]


@pytest.mark.parametrize(("tls", "refusal"), _TLS_REFUSALS, ids=[r[1][:48] for r in _TLS_REFUSALS])
def test_a_tls_section_librdkafka_cant_honour_is_refused(clean_settings, tls, refusal):
    """Every client refuses it, whatever its protocol, with scalo-rs's validate_tls wording."""
    if isinstance(tls, dict) and "profiles" in tls:
        clean_settings.set("tls", tls)
        tls = {}
    with pytest.raises(ValueError, match="^kafka: ") as raised:
        _merged({"security.protocol": "PLAINTEXT", "tls": tls})
    assert refusal in str(raised.value)


def test_no_scalo_kafka_entry_point_takes_verify_ssl():
    """Certificate verification is always on, as scalo-rs's removed ssl_skip_verify leaves it."""
    import inspect
    from annotationlib import Format

    from scalo.kafka import config, providers

    FORWARDREF = Format.FORWARDREF
    from scalo.kafka.admin import KafkaAdmin
    from scalo.kafka.async_client import AsyncKafkaClient
    from scalo.kafka.async_consumer import AsyncKafkaConsumer
    from scalo.kafka.async_producer import AsyncKafkaProducer
    from scalo.kafka.client import KafkaClient
    from scalo.kafka.consumer import KafkaConsumer
    from scalo.kafka.producer import KafkaProducer
    from scalo.kafka.readonly import ReadOnlyKafkaClient

    entry_points = [
        config.merge_config,
        config.get_default_config,
        config.external_sasl_scram,
        config._offset_query_consumer_config,
        providers.provider_config,
        KafkaAdmin,
        AsyncKafkaClient,
        AsyncKafkaConsumer,
        AsyncKafkaProducer,
        KafkaClient,
        KafkaConsumer,
        KafkaProducer,
        ReadOnlyKafkaClient,
    ]
    # FORWARDREF, because the consumers annotate metrics with a name imported only for type checking.
    takes = [f for f in entry_points if "verify_ssl" in inspect.signature(f, annotation_format=FORWARDREF).parameters]
    assert takes == []


import os


class TestConfigFromEnv:
    """Tests for environment-based configuration."""

    def test_config_from_env_reads_bootstrap_servers(self, monkeypatch):
        """config_from_env should read KAFKA_BOOTSTRAP_SERVERS."""
        from scalo.kafka.config import config_from_env

        monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "kafka.example.com:9092")
        config = config_from_env()

        assert config["bootstrap.servers"] == "kafka.example.com:9092"

    def test_config_from_env_reads_sasl_config(self, monkeypatch):
        """config_from_env should read SASL configuration."""
        from scalo.kafka.config import config_from_env

        monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")
        monkeypatch.setenv("KAFKA_SECURITY_PROTOCOL", "SASL_PLAINTEXT")
        monkeypatch.setenv("KAFKA_SASL_MECHANISM", "SCRAM-SHA-256")
        monkeypatch.setenv("KAFKA_SASL_USERNAME", "admin")
        monkeypatch.setenv("KAFKA_SASL_PASSWORD", "secret123")

        config = config_from_env()

        assert config["security.protocol"] == "SASL_PLAINTEXT"
        assert config["sasl.mechanism"] == "SCRAM-SHA-256"
        assert config["sasl.username"] == "admin"
        assert config["sasl.password"] == "secret123"

    @pytest.mark.parametrize(
        ("options", "expected"),
        [
            pytest.param(None, None, id="default-empty-is-unset"),
            pytest.param({}, None, id="adopted-default-empty-is-unset"),
            pytest.param(
                {"env_empty_as_set": ["KAFKA_SSL_ENDPOINT_IDENTIFICATION_ALGORITHM"]}, "", id="named-empty-is-set"
            ),
            pytest.param({"env_empty_as_set": ["KAFKA_SASL_PASSWORD"]}, None, id="other-name-empty-is-unset"),
            pytest.param(
                {"env_empty_as_set": ["kafka_ssl_endpoint_identification_algorithm"]}, None, id="case-differs-is-unset"
            ),
            pytest.param({"env_empty_as_unset": False}, "", id="switch-off-empty-is-set"),
        ],
    )
    def test_config_from_env_reads_an_empty_value_per_the_cascade(self, monkeypatch, options, expected):
        """An empty flat Kafka var is unset unless the adopted config's env rule reads it as set."""
        from scalo.config import adopt_config, get_config
        from scalo.kafka.config import config_from_env

        if options is not None:
            adopt_config(get_config(env_prefix="FLATEMPTY", load_dotenv=False, merge_existing=False, **options))
        monkeypatch.setenv("KAFKA_SECURITY_PROTOCOL", "SASL_SSL")
        monkeypatch.setenv("KAFKA_SSL_ENDPOINT_IDENTIFICATION_ALGORITHM", "")

        config = config_from_env()

        assert config["security.protocol"] == "SASL_SSL"
        assert config.get("ssl.endpoint.identification.algorithm") == expected

    def test_config_from_env_ignores_missing_vars(self, monkeypatch):
        """config_from_env should ignore unset environment variables."""
        from scalo.kafka.config import config_from_env

        # Clear any existing KAFKA_ vars
        for key in list(os.environ.keys()):
            if key.startswith("KAFKA_"):
                monkeypatch.delenv(key, raising=False)

        monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")

        config = config_from_env()

        assert config == {"bootstrap.servers": "kafka:9092"}

    def test_config_from_env_custom_prefix(self, monkeypatch):
        """config_from_env should support custom prefix."""
        from scalo.kafka.config import config_from_env

        monkeypatch.setenv("MY_KAFKA_BOOTSTRAP_SERVERS", "custom:9092")

        config = config_from_env(prefix="MY_KAFKA_")

        assert config["bootstrap.servers"] == "custom:9092"


class TestMessage:
    """Tests for Message dataclass."""

    def test_message_dataclass_fields(self):
        """Message should have expected fields."""
        from scalo.kafka.types import Message

        msg = Message(
            topic="test-topic",
            partition=0,
            offset=100,
            key=b"key1",
            value=b'{"data": "test"}',
            timestamp=1234567890,
            headers=[("header1", b"value1")],
        )

        assert msg.topic == "test-topic"
        assert msg.partition == 0
        assert msg.offset == 100
        assert msg.key == b"key1"
        assert msg.value == b'{"data": "test"}'
        assert msg.timestamp == 1234567890
        assert msg.headers == [("header1", b"value1")]

    def test_message_value_as_json(self):
        """Message should parse JSON value."""
        from scalo.kafka.types import Message

        msg = Message(
            topic="test",
            partition=0,
            offset=0,
            key=None,
            value=b'{"name": "test", "count": 42}',
            timestamp=0,
            headers=None,
        )

        data = msg.value_as_json()
        assert data == {"name": "test", "count": 42}

    def test_message_value_as_json_returns_none_for_invalid(self):
        """Message should return None for invalid JSON."""
        from scalo.kafka.types import Message

        msg = Message(
            topic="test",
            partition=0,
            offset=0,
            key=None,
            value=b"not valid json",
            timestamp=0,
            headers=None,
        )

        assert msg.value_as_json() is None

    def test_message_value_as_str(self):
        """Message should decode value as string."""
        from scalo.kafka.types import Message

        msg = Message(
            topic="test",
            partition=0,
            offset=0,
            key=None,
            value=b"hello world",
            timestamp=0,
            headers=None,
        )

        assert msg.value_as_str() == "hello world"


class TestTopicTypes:
    """Tests for topic-related types."""

    def test_topic_info_dataclass(self):
        """TopicInfo should have name and partition count."""
        from scalo.kafka.types import TopicInfo

        info = TopicInfo(name="my-topic", partition_count=3, is_internal=False)

        assert info.name == "my-topic"
        assert info.partition_count == 3
        assert info.is_internal is False

    def test_partition_info_dataclass(self):
        """PartitionInfo should have partition details."""
        from scalo.kafka.types import PartitionInfo

        info = PartitionInfo(
            partition=0,
            leader=1,
            replicas=[1, 2, 3],
            isrs=[1, 2, 3],
            low_watermark=0,
            high_watermark=1000,
        )

        assert info.partition == 0
        assert info.leader == 1
        assert info.replicas == [1, 2, 3]
        assert info.low_watermark == 0
        assert info.high_watermark == 1000

    def test_topic_metadata_dataclass(self):
        """TopicMetadata should have full topic information."""
        from scalo.kafka.types import PartitionInfo, TopicMetadata

        partitions = [
            PartitionInfo(
                partition=0,
                leader=1,
                replicas=[1, 2],
                isrs=[1, 2],
                low_watermark=0,
                high_watermark=500,
            ),
        ]
        metadata = TopicMetadata(
            name="my-topic",
            partitions=partitions,
            config={"retention.ms": "604800000"},
        )

        assert metadata.name == "my-topic"
        assert len(metadata.partitions) == 1
        assert metadata.config["retention.ms"] == "604800000"

    def test_consumer_group_info_dataclass(self):
        """ConsumerGroupInfo should have group details."""
        from scalo.kafka.types import ConsumerGroupInfo

        info = ConsumerGroupInfo(
            group_id="my-group",
            state="Stable",
            protocol_type="consumer",
            members_count=3,
        )

        assert info.group_id == "my-group"
        assert info.state == "Stable"
        assert info.members_count == 3


# =============================================================================
# KafkaClient (Admin Operations)
# =============================================================================

from datetime import UTC
from unittest.mock import MagicMock, Mock, patch


@pytest.fixture
def mock_admin_client():
    """Mock confluent_kafka AdminClient."""
    with patch("scalo.kafka.client.AdminClient") as mock:
        yield mock


@pytest.fixture
def mock_consumer_for_watermarks():
    """Mock confluent_kafka Consumer for watermark operations."""
    with patch("scalo.kafka.client.Consumer") as mock:
        yield mock


class TestKafkaClientInit:
    """Tests for KafkaClient initialization."""

    def test_client_init_with_bootstrap_servers_string(self, mock_admin_client):
        """Client should accept bootstrap.servers as string."""
        from scalo.kafka.client import KafkaClient

        KafkaClient("localhost:9092")

        mock_admin_client.assert_called_once()
        call_config = mock_admin_client.call_args[0][0]
        assert call_config["bootstrap.servers"] == "localhost:9092"

    def test_client_init_with_dict_config(self, mock_admin_client):
        """Client should accept full config dict."""
        from scalo.kafka.client import KafkaClient

        config = {
            "bootstrap.servers": "kafka1:9092,kafka2:9092",
            "client.id": "my-admin",
        }
        KafkaClient(config)

        call_config = mock_admin_client.call_args[0][0]
        assert call_config["bootstrap.servers"] == "kafka1:9092,kafka2:9092"
        assert call_config["client.id"] == "my-admin"

    def test_client_init_merges_admin_defaults(self, mock_admin_client):
        """Client should merge admin defaults."""
        from scalo.kafka.client import KafkaClient
        from scalo.kafka.config import ADMIN_DEFAULTS

        KafkaClient("localhost:9092")

        call_config = mock_admin_client.call_args[0][0]
        # Should have admin defaults applied
        assert call_config["request.timeout.ms"] == ADMIN_DEFAULTS["request.timeout.ms"]

    def test_client_context_manager(self, mock_admin_client):
        """Client should work as context manager."""
        from scalo.kafka.client import KafkaClient

        with KafkaClient("localhost:9092") as client:
            assert client is not None


class TestKafkaClientListTopics:
    """Tests for listing topics."""

    def test_list_topics_returns_topic_info_list(self, mock_admin_client):
        """list_topics should return list of TopicInfo."""
        from scalo.kafka.client import KafkaClient
        from scalo.kafka.types import TopicInfo

        # Setup mock
        mock_topic = Mock()
        mock_topic.topic = "test-topic"
        mock_topic.partitions = {0: Mock(), 1: Mock(), 2: Mock()}
        mock_topic.error = None

        mock_metadata = Mock()
        mock_metadata.topics = {"test-topic": mock_topic}

        mock_admin_client.return_value.list_topics.return_value = mock_metadata

        client = KafkaClient("localhost:9092")
        topics = client.list_topics()

        assert len(topics) == 1
        assert isinstance(topics[0], TopicInfo)
        assert topics[0].name == "test-topic"
        assert topics[0].partition_count == 3

    def test_list_topics_excludes_internal_by_default(self, mock_admin_client):
        """list_topics should exclude internal topics by default."""
        from scalo.kafka.client import KafkaClient

        # Setup mock with internal topic
        mock_internal = Mock()
        mock_internal.topic = "__consumer_offsets"
        mock_internal.partitions = {0: Mock()}
        mock_internal.error = None

        mock_user = Mock()
        mock_user.topic = "user-topic"
        mock_user.partitions = {0: Mock()}
        mock_user.error = None

        mock_metadata = Mock()
        mock_metadata.topics = {
            "__consumer_offsets": mock_internal,
            "user-topic": mock_user,
        }

        mock_admin_client.return_value.list_topics.return_value = mock_metadata

        client = KafkaClient("localhost:9092")
        topics = client.list_topics()

        assert len(topics) == 1
        assert topics[0].name == "user-topic"

    def test_list_topics_includes_internal_when_requested(self, mock_admin_client):
        """list_topics should include internal topics when include_internal=True."""
        from scalo.kafka.client import KafkaClient

        # Setup mock with internal topic
        mock_internal = Mock()
        mock_internal.topic = "__consumer_offsets"
        mock_internal.partitions = {0: Mock()}
        mock_internal.error = None

        mock_user = Mock()
        mock_user.topic = "user-topic"
        mock_user.partitions = {0: Mock()}
        mock_user.error = None

        mock_metadata = Mock()
        mock_metadata.topics = {
            "__consumer_offsets": mock_internal,
            "user-topic": mock_user,
        }

        mock_admin_client.return_value.list_topics.return_value = mock_metadata

        client = KafkaClient("localhost:9092")
        topics = client.list_topics(include_internal=True)

        assert len(topics) == 2
        topic_names = [t.name for t in topics]
        assert "__consumer_offsets" in topic_names
        assert "user-topic" in topic_names

    def test_list_topics_empty_cluster(self, mock_admin_client):
        """list_topics should handle empty cluster."""
        from scalo.kafka.client import KafkaClient

        mock_metadata = Mock()
        mock_metadata.topics = {}

        mock_admin_client.return_value.list_topics.return_value = mock_metadata

        client = KafkaClient("localhost:9092")
        topics = client.list_topics()

        assert topics == []


class TestKafkaClientDescribeTopic:
    """Tests for describing topics."""

    def test_describe_topic_returns_metadata(self, mock_admin_client, mock_consumer_for_watermarks):
        """describe_topic should return TopicMetadata."""
        from scalo.kafka.client import KafkaClient
        from scalo.kafka.types import TopicMetadata

        # Setup topic metadata mock
        mock_partition = Mock()
        mock_partition.id = 0
        mock_partition.leader = 1
        mock_partition.replicas = [1, 2]
        mock_partition.isrs = [1, 2]

        mock_topic = Mock()
        mock_topic.topic = "test-topic"
        mock_topic.partitions = {0: mock_partition}
        mock_topic.error = None

        mock_metadata = Mock()
        mock_metadata.topics = {"test-topic": mock_topic}

        mock_admin_client.return_value.list_topics.return_value = mock_metadata

        # Setup watermarks mock
        mock_consumer_for_watermarks.return_value.get_watermark_offsets.return_value = (0, 1000)
        mock_consumer_for_watermarks.return_value.close = Mock()

        client = KafkaClient("localhost:9092")
        metadata = client.describe_topic("test-topic")

        assert isinstance(metadata, TopicMetadata)
        assert metadata.name == "test-topic"
        assert len(metadata.partitions) == 1
        assert metadata.partitions[0].partition == 0

    def test_describe_topic_includes_watermarks(self, mock_admin_client, mock_consumer_for_watermarks):
        """describe_topic should include watermark offsets."""
        from scalo.kafka.client import KafkaClient

        # Setup topic metadata mock
        mock_partition = Mock()
        mock_partition.id = 0
        mock_partition.leader = 1
        mock_partition.replicas = [1]
        mock_partition.isrs = [1]

        mock_topic = Mock()
        mock_topic.topic = "test-topic"
        mock_topic.partitions = {0: mock_partition}
        mock_topic.error = None

        mock_metadata = Mock()
        mock_metadata.topics = {"test-topic": mock_topic}

        mock_admin_client.return_value.list_topics.return_value = mock_metadata

        # Setup watermarks
        mock_consumer_for_watermarks.return_value.get_watermark_offsets.return_value = (100, 5000)
        mock_consumer_for_watermarks.return_value.close = Mock()

        client = KafkaClient("localhost:9092")
        metadata = client.describe_topic("test-topic")

        assert metadata.partitions[0].low_watermark == 100
        assert metadata.partitions[0].high_watermark == 5000

    def test_describe_topic_not_found_raises(self, mock_admin_client):
        """describe_topic should raise for non-existent topic."""
        from scalo.kafka.client import KafkaClient, TopicNotFoundError

        mock_metadata = Mock()
        mock_metadata.topics = {}

        mock_admin_client.return_value.list_topics.return_value = mock_metadata

        client = KafkaClient("localhost:9092")

        with pytest.raises(TopicNotFoundError):
            client.describe_topic("nonexistent-topic")


class TestKafkaClientOffsets:
    """Tests for offset operations."""

    def test_get_offsets_for_times_single_partition(self, mock_admin_client, mock_consumer_for_watermarks):
        """get_offsets_for_times should return offset for timestamp."""
        from scalo.kafka.client import KafkaClient

        # Mock offsets_for_times
        mock_tp = Mock()
        mock_tp.partition = 0
        mock_tp.offset = 500

        mock_consumer_for_watermarks.return_value.offsets_for_times.return_value = [mock_tp]
        mock_consumer_for_watermarks.return_value.close = Mock()

        client = KafkaClient("localhost:9092")
        offsets = client.get_offsets_for_times("test-topic", {0: 1234567890000})

        assert offsets[0] == 500

    def test_get_offsets_for_times_all_partitions(self, mock_admin_client, mock_consumer_for_watermarks):
        """get_offsets_for_times should work for multiple partitions."""
        from scalo.kafka.client import KafkaClient

        # Mock for multiple partitions
        mock_tp0 = Mock()
        mock_tp0.partition = 0
        mock_tp0.offset = 100

        mock_tp1 = Mock()
        mock_tp1.partition = 1
        mock_tp1.offset = 200

        mock_consumer_for_watermarks.return_value.offsets_for_times.return_value = [mock_tp0, mock_tp1]
        mock_consumer_for_watermarks.return_value.close = Mock()

        client = KafkaClient("localhost:9092")
        offsets = client.get_offsets_for_times("test-topic", {0: 1000, 1: 1000})

        assert offsets[0] == 100
        assert offsets[1] == 200


class TestKafkaClientConsumerLag:
    """Tests for consumer group lag (no JMX required)."""

    def test_get_consumer_lag_returns_partition_dict(self, mock_admin_client, mock_consumer_for_watermarks):
        """get_consumer_lag should return dict of partition -> lag."""
        from scalo.kafka.client import KafkaClient

        # Setup list_topics for partition count
        mock_partition = Mock()
        mock_partition.id = 0

        mock_topic = Mock()
        mock_topic.topic = "test-topic"
        mock_topic.partitions = {0: mock_partition}
        mock_topic.error = None

        mock_metadata = Mock()
        mock_metadata.topics = {"test-topic": mock_topic}
        mock_admin_client.return_value.list_topics.return_value = mock_metadata

        # Setup committed offsets
        mock_tp = Mock()
        mock_tp.partition = 0
        mock_tp.offset = 800

        mock_consumer_for_watermarks.return_value.committed.return_value = [mock_tp]
        mock_consumer_for_watermarks.return_value.get_watermark_offsets.return_value = (0, 1000)
        mock_consumer_for_watermarks.return_value.close = Mock()

        client = KafkaClient("localhost:9092")
        lag = client.get_consumer_lag("my-group", "test-topic")

        assert isinstance(lag, dict)
        assert 0 in lag
        assert lag[0] == 200  # 1000 - 800 = 200 messages behind

    def test_get_consumer_lag_calculates_correctly(self, mock_admin_client, mock_consumer_for_watermarks):
        """Lag calculation: high_watermark - committed_offset."""
        from scalo.kafka.client import KafkaClient

        # Setup
        mock_partition = Mock()
        mock_partition.id = 0

        mock_topic = Mock()
        mock_topic.topic = "test-topic"
        mock_topic.partitions = {0: mock_partition}
        mock_topic.error = None

        mock_metadata = Mock()
        mock_metadata.topics = {"test-topic": mock_topic}
        mock_admin_client.return_value.list_topics.return_value = mock_metadata

        # Committed at 500, high watermark at 750
        mock_tp = Mock()
        mock_tp.partition = 0
        mock_tp.offset = 500

        mock_consumer_for_watermarks.return_value.committed.return_value = [mock_tp]
        mock_consumer_for_watermarks.return_value.get_watermark_offsets.return_value = (0, 750)
        mock_consumer_for_watermarks.return_value.close = Mock()

        client = KafkaClient("localhost:9092")
        lag = client.get_consumer_lag("my-group", "test-topic")

        assert lag[0] == 250  # 750 - 500

    def test_get_consumer_lag_no_commits_returns_full_lag(self, mock_admin_client, mock_consumer_for_watermarks):
        """No committed offset should return full partition size as lag."""
        from scalo.kafka.client import KafkaClient

        # Setup
        mock_partition = Mock()
        mock_partition.id = 0

        mock_topic = Mock()
        mock_topic.topic = "test-topic"
        mock_topic.partitions = {0: mock_partition}
        mock_topic.error = None

        mock_metadata = Mock()
        mock_metadata.topics = {"test-topic": mock_topic}
        mock_admin_client.return_value.list_topics.return_value = mock_metadata

        # No committed offset (-1001 is OFFSET_INVALID)
        mock_tp = Mock()
        mock_tp.partition = 0
        mock_tp.offset = -1001

        mock_consumer_for_watermarks.return_value.committed.return_value = [mock_tp]
        mock_consumer_for_watermarks.return_value.get_watermark_offsets.return_value = (0, 1000)
        mock_consumer_for_watermarks.return_value.close = Mock()

        client = KafkaClient("localhost:9092")
        lag = client.get_consumer_lag("my-group", "test-topic")

        assert lag[0] == 1000  # Full partition size


class TestKafkaClientTopicStats:
    """Tests for topic statistics."""

    def test_get_watermark_offsets(self, mock_admin_client, mock_consumer_for_watermarks):
        """get_watermark_offsets should return (low, high) for each partition."""
        from scalo.kafka.client import KafkaClient

        # Setup topic metadata
        mock_partition0 = Mock()
        mock_partition0.id = 0
        mock_partition1 = Mock()
        mock_partition1.id = 1

        mock_topic = Mock()
        mock_topic.topic = "test-topic"
        mock_topic.partitions = {0: mock_partition0, 1: mock_partition1}
        mock_topic.error = None

        mock_metadata = Mock()
        mock_metadata.topics = {"test-topic": mock_topic}
        mock_admin_client.return_value.list_topics.return_value = mock_metadata

        # Setup watermarks - called per partition
        mock_consumer_for_watermarks.return_value.get_watermark_offsets.side_effect = [
            (0, 500),  # Partition 0
            (100, 800),  # Partition 1
        ]
        mock_consumer_for_watermarks.return_value.close = Mock()

        client = KafkaClient("localhost:9092")
        watermarks = client.get_watermark_offsets("test-topic")

        assert watermarks[0] == (0, 500)
        assert watermarks[1] == (100, 800)

    def test_get_topic_message_count(self, mock_admin_client, mock_consumer_for_watermarks):
        """get_topic_message_count should sum partition sizes."""
        from scalo.kafka.client import KafkaClient

        # Setup topic metadata
        mock_partition0 = Mock()
        mock_partition0.id = 0
        mock_partition1 = Mock()
        mock_partition1.id = 1

        mock_topic = Mock()
        mock_topic.topic = "test-topic"
        mock_topic.partitions = {0: mock_partition0, 1: mock_partition1}
        mock_topic.error = None

        mock_metadata = Mock()
        mock_metadata.topics = {"test-topic": mock_topic}
        mock_admin_client.return_value.list_topics.return_value = mock_metadata

        # Partition 0: 500 messages (0-500), Partition 1: 700 messages (100-800)
        mock_consumer_for_watermarks.return_value.get_watermark_offsets.side_effect = [
            (0, 500),
            (100, 800),
        ]
        mock_consumer_for_watermarks.return_value.close = Mock()

        client = KafkaClient("localhost:9092")
        count = client.get_topic_message_count("test-topic")

        assert count == 1200  # 500 + 700


# =============================================================================
# KafkaConsumer
# =============================================================================


@pytest.fixture
def mock_consumer():
    """Mock confluent_kafka Consumer."""
    with patch("scalo.kafka.consumer.Consumer") as mock:
        yield mock


class TestKafkaConsumerInit:
    """Tests for KafkaConsumer initialization."""

    def test_consumer_init_with_group_id(self, mock_consumer):
        """Consumer should require group.id."""
        from scalo.kafka.consumer import KafkaConsumer

        KafkaConsumer("localhost:9092", "my-group")

        mock_consumer.assert_called_once()
        call_config = mock_consumer.call_args[0][0]
        assert call_config["bootstrap.servers"] == "localhost:9092"
        assert call_config["group.id"] == "my-group"

    def test_consumer_init_with_dict_config(self, mock_consumer):
        """Consumer should accept full config dict."""
        from scalo.kafka.consumer import KafkaConsumer

        config = {
            "bootstrap.servers": "kafka1:9092,kafka2:9092",
            "client.id": "my-consumer",
        }
        KafkaConsumer(config, "my-group")

        call_config = mock_consumer.call_args[0][0]
        assert call_config["bootstrap.servers"] == "kafka1:9092,kafka2:9092"
        assert call_config["client.id"] == "my-consumer"
        assert call_config["group.id"] == "my-group"

    def test_consumer_init_merges_defaults(self, mock_consumer):
        """Consumer should merge consumer defaults."""
        from scalo.kafka.config import CONSUMER_DEFAULTS
        from scalo.kafka.consumer import KafkaConsumer

        KafkaConsumer("localhost:9092", "my-group")

        call_config = mock_consumer.call_args[0][0]
        assert call_config["auto.offset.reset"] == CONSUMER_DEFAULTS["auto.offset.reset"]
        assert call_config["enable.auto.commit"] == CONSUMER_DEFAULTS["enable.auto.commit"]

    def test_consumer_context_manager(self, mock_consumer):
        """Consumer should work as context manager."""
        from scalo.kafka.consumer import KafkaConsumer

        mock_consumer.return_value.close = Mock()

        with KafkaConsumer("localhost:9092", "my-group") as consumer:
            assert consumer is not None

        mock_consumer.return_value.close.assert_called_once()


class TestKafkaConsumerSubscribe:
    """Tests for consumer subscription."""

    def test_consumer_subscribe_single_topic(self, mock_consumer):
        """Consumer should subscribe to single topic."""
        from scalo.kafka.consumer import KafkaConsumer

        consumer = KafkaConsumer("localhost:9092", "my-group")
        consumer.subscribe("test-topic")

        mock_consumer.return_value.subscribe.assert_called_once_with(["test-topic"])

    def test_consumer_subscribe_multiple_topics(self, mock_consumer):
        """Consumer should subscribe to multiple topics."""
        from scalo.kafka.consumer import KafkaConsumer

        consumer = KafkaConsumer("localhost:9092", "my-group")
        consumer.subscribe(["topic1", "topic2", "topic3"])

        mock_consumer.return_value.subscribe.assert_called_once_with(["topic1", "topic2", "topic3"])

    def test_consumer_unsubscribe(self, mock_consumer):
        """Consumer should support unsubscribe."""
        from scalo.kafka.consumer import KafkaConsumer

        consumer = KafkaConsumer("localhost:9092", "my-group")
        consumer.unsubscribe()

        mock_consumer.return_value.unsubscribe.assert_called_once()


class TestKafkaConsumerPoll:
    """Tests for polling messages."""

    def test_consumer_poll_returns_message(self, mock_consumer):
        """poll should return Message object."""
        from scalo.kafka.consumer import KafkaConsumer
        from scalo.kafka.types import Message

        # Setup mock message
        mock_msg = Mock()
        mock_msg.error.return_value = None
        mock_msg.topic.return_value = "test-topic"
        mock_msg.partition.return_value = 0
        mock_msg.offset.return_value = 100
        mock_msg.key.return_value = b"key1"
        mock_msg.value.return_value = b'{"data": "test"}'
        mock_msg.timestamp.return_value = (1, 1234567890000)  # (type, timestamp)
        mock_msg.headers.return_value = [("h1", b"v1")]

        mock_consumer.return_value.poll.return_value = mock_msg

        consumer = KafkaConsumer("localhost:9092", "my-group")
        msg = consumer.poll(timeout=1.0)

        assert isinstance(msg, Message)
        assert msg.topic == "test-topic"
        assert msg.partition == 0
        assert msg.offset == 100
        assert msg.key == b"key1"
        assert msg.value == b'{"data": "test"}'
        assert msg.headers == [("h1", b"v1")]

    def test_consumer_poll_timeout_returns_none(self, mock_consumer):
        """poll should return None on timeout."""
        from scalo.kafka.consumer import KafkaConsumer

        mock_consumer.return_value.poll.return_value = None

        consumer = KafkaConsumer("localhost:9092", "my-group")
        msg = consumer.poll(timeout=0.1)

        assert msg is None

    def test_consumer_poll_error_raises(self, mock_consumer):
        """poll should raise on message error."""
        from confluent_kafka import KafkaError, KafkaException

        from scalo.kafka.consumer import KafkaConsumer

        # Setup mock message with error
        mock_msg = Mock()
        mock_error = Mock()
        mock_error.code.return_value = KafkaError._PARTITION_EOF
        mock_msg.error.return_value = mock_error

        mock_consumer.return_value.poll.return_value = mock_msg

        consumer = KafkaConsumer("localhost:9092", "my-group")

        # Partition EOF is not an error, should return None
        msg = consumer.poll(timeout=1.0)
        assert msg is None

    def test_consumer_poll_fatal_error_raises(self, mock_consumer):
        """poll should raise on fatal error."""
        from confluent_kafka import KafkaError, KafkaException

        from scalo.kafka.consumer import KafkaConsumer, KafkaConsumerError

        # Setup mock message with fatal error
        mock_msg = Mock()
        mock_error = Mock()
        mock_error.code.return_value = KafkaError._ALL_BROKERS_DOWN
        mock_error.str.return_value = "All brokers down"
        mock_msg.error.return_value = mock_error

        mock_consumer.return_value.poll.return_value = mock_msg

        consumer = KafkaConsumer("localhost:9092", "my-group")

        with pytest.raises(KafkaConsumerError):
            consumer.poll(timeout=1.0)


class TestKafkaConsumerSeek:
    """Tests for seek operations."""

    def test_consumer_seek_to_offset(self, mock_consumer):
        """Consumer should seek to specific offset."""
        from scalo.kafka.consumer import KafkaConsumer

        consumer = KafkaConsumer("localhost:9092", "my-group")
        consumer.seek("test-topic", 0, 500)

        mock_consumer.return_value.seek.assert_called_once()

    def test_consumer_seek_to_beginning(self, mock_consumer):
        """Consumer should seek to beginning of partition."""
        from scalo.kafka.consumer import KafkaConsumer

        mock_consumer.return_value.get_watermark_offsets.return_value = (100, 1000)

        consumer = KafkaConsumer("localhost:9092", "my-group")
        consumer.seek_to_beginning("test-topic", 0)

        # Should seek to low watermark
        mock_consumer.return_value.seek.assert_called_once()

    def test_consumer_seek_to_end(self, mock_consumer):
        """Consumer should seek to end of partition."""
        from scalo.kafka.consumer import KafkaConsumer

        mock_consumer.return_value.get_watermark_offsets.return_value = (100, 1000)

        consumer = KafkaConsumer("localhost:9092", "my-group")
        consumer.seek_to_end("test-topic", 0)

        # Should seek to high watermark
        mock_consumer.return_value.seek.assert_called_once()

    def test_consumer_position_returns_offset(self, mock_consumer):
        """position should return current offset."""
        from confluent_kafka import TopicPartition

        from scalo.kafka.consumer import KafkaConsumer

        mock_tp = Mock()
        mock_tp.offset = 500
        mock_consumer.return_value.position.return_value = [mock_tp]

        consumer = KafkaConsumer("localhost:9092", "my-group")
        offset = consumer.position("test-topic", 0)

        assert offset == 500


class TestKafkaConsumerCommit:
    """Tests for commit operations."""

    def test_consumer_commit_sync(self, mock_consumer):
        """Consumer should commit synchronously."""
        from scalo.kafka.consumer import KafkaConsumer

        consumer = KafkaConsumer("localhost:9092", "my-group")
        consumer.commit()

        mock_consumer.return_value.commit.assert_called_once_with(asynchronous=False)

    def test_consumer_commit_async(self, mock_consumer):
        """Consumer should commit asynchronously."""
        from scalo.kafka.consumer import KafkaConsumer

        consumer = KafkaConsumer("localhost:9092", "my-group")
        consumer.commit(asynchronous=True)

        mock_consumer.return_value.commit.assert_called_once_with(asynchronous=True)

    def test_consumer_committed_returns_offsets(self, mock_consumer):
        """committed should return committed offsets."""
        from scalo.kafka.consumer import KafkaConsumer

        mock_tp = Mock()
        mock_tp.partition = 0
        mock_tp.offset = 500
        mock_consumer.return_value.committed.return_value = [mock_tp]

        consumer = KafkaConsumer("localhost:9092", "my-group")
        offsets = consumer.committed("test-topic", [0])

        assert offsets[0] == 500


class TestKafkaConsumerAssign:
    """Tests for manual partition assignment."""

    def test_consumer_assign_partitions(self, mock_consumer):
        """Consumer should manually assign partitions."""
        from scalo.kafka.consumer import KafkaConsumer

        consumer = KafkaConsumer("localhost:9092", "my-group")
        consumer.assign("test-topic", [0, 1, 2])

        mock_consumer.return_value.assign.assert_called_once()

    def test_consumer_assignment_returns_partitions(self, mock_consumer):
        """assignment should return assigned partitions."""
        from scalo.kafka.consumer import KafkaConsumer

        mock_tp0 = Mock()
        mock_tp0.topic = "test-topic"
        mock_tp0.partition = 0

        mock_tp1 = Mock()
        mock_tp1.topic = "test-topic"
        mock_tp1.partition = 1

        mock_consumer.return_value.assignment.return_value = [mock_tp0, mock_tp1]

        consumer = KafkaConsumer("localhost:9092", "my-group")
        assignment = consumer.assignment()

        assert len(assignment) == 2
        assert ("test-topic", 0) in assignment
        assert ("test-topic", 1) in assignment


class TestKafkaConsumerIterator:
    """Tests for iterator interface."""

    def test_consumer_iter_yields_messages(self, mock_consumer):
        """Iterator should yield messages."""
        from scalo.kafka.consumer import KafkaConsumer
        from scalo.kafka.types import Message

        # Setup mock messages
        mock_msg1 = Mock()
        mock_msg1.error.return_value = None
        mock_msg1.topic.return_value = "test-topic"
        mock_msg1.partition.return_value = 0
        mock_msg1.offset.return_value = 0
        mock_msg1.key.return_value = None
        mock_msg1.value.return_value = b"msg1"
        mock_msg1.timestamp.return_value = (1, 1000)
        mock_msg1.headers.return_value = None

        mock_msg2 = Mock()
        mock_msg2.error.return_value = None
        mock_msg2.topic.return_value = "test-topic"
        mock_msg2.partition.return_value = 0
        mock_msg2.offset.return_value = 1
        mock_msg2.key.return_value = None
        mock_msg2.value.return_value = b"msg2"
        mock_msg2.timestamp.return_value = (1, 2000)
        mock_msg2.headers.return_value = None

        # Return messages then None to stop
        mock_consumer.return_value.poll.side_effect = [mock_msg1, mock_msg2, None]

        consumer = KafkaConsumer("localhost:9092", "my-group")
        messages = []
        for msg in consumer:
            messages.append(msg)
            if len(messages) >= 2:
                break

        assert len(messages) == 2
        assert messages[0].value == b"msg1"
        assert messages[1].value == b"msg2"

    def test_consumer_consume_batch(self, mock_consumer):
        """consume should return batch of messages."""
        from scalo.kafka.consumer import KafkaConsumer

        # Setup mock messages
        mock_msg1 = Mock()
        mock_msg1.error.return_value = None
        mock_msg1.topic.return_value = "test-topic"
        mock_msg1.partition.return_value = 0
        mock_msg1.offset.return_value = 0
        mock_msg1.key.return_value = None
        mock_msg1.value.return_value = b"msg1"
        mock_msg1.timestamp.return_value = (1, 1000)
        mock_msg1.headers.return_value = None

        mock_msg2 = Mock()
        mock_msg2.error.return_value = None
        mock_msg2.topic.return_value = "test-topic"
        mock_msg2.partition.return_value = 0
        mock_msg2.offset.return_value = 1
        mock_msg2.key.return_value = None
        mock_msg2.value.return_value = b"msg2"
        mock_msg2.timestamp.return_value = (1, 2000)
        mock_msg2.headers.return_value = None

        mock_consumer.return_value.consume.return_value = [mock_msg1, mock_msg2]

        consumer = KafkaConsumer("localhost:9092", "my-group")
        messages = consumer.consume(num_messages=10, timeout=1.0)

        assert len(messages) == 2
        assert messages[0].value == b"msg1"
        assert messages[1].value == b"msg2"


# =============================================================================
# Consumer group series, on a real confluent-kafka Consumer with no broker
# =============================================================================

# Nothing listens here, and librdkafka's refused connects are not logged.
_NO_BROKER = {"bootstrap.servers": "127.0.0.1:1", "log_level": 0}


@pytest.fixture
def group_metrics():
    from scalo.metrics import create_metrics

    return create_metrics(f"consumer_{time.monotonic_ns()}", backend="prometheus", enable_auto_update=False)


def _samples(manager, family: str) -> dict[tuple, float]:
    """Return the family's samples keyed by their sorted label pairs."""
    from prometheus_client.parser import text_string_to_metric_families

    families = {f.name: f for f in text_string_to_metric_families(manager.metrics_text)}
    if family not in families:
        return {}
    samples = families[family].samples
    return {tuple(sorted(s.labels.items())): s.value for s in samples if not s.name.endswith("_created")}


def _lag(group: str, topic: str, partition: int) -> tuple:
    return (("group_id", group), ("partition", str(partition)), ("topic", topic))


def _statistics(partitions: dict[tuple[str, int], dict]) -> str:
    """Return librdkafka statistics JSON holding ``partitions``, keyed by (topic, partition)."""
    topics: dict[str, dict] = {}
    for (topic, partition), fields in partitions.items():
        topics.setdefault(topic, {"partitions": {}})["partitions"][str(partition)] = fields
    return json.dumps({"topics": topics})


class TestConsumerGroupSeries:
    """A consumer given a metrics manager writes lag, assignment and rebalances under its group_id."""

    @pytest.mark.parametrize(
        ("partition", "read_committed", "expected"),
        [
            pytest.param({"consumer_lag": 7, "app_offset": 1, "ls_offset": 100}, True, 7, id="committed-lag-wins"),
            pytest.param({"consumer_lag": 0}, True, 0, id="caught-up"),
            pytest.param({"consumer_lag": -1, "app_offset": 5, "ls_offset": 12}, True, 7, id="app-offset-to-ls"),
            pytest.param(
                {"consumer_lag": -1, "app_offset": -1, "committed_offset": -1, "next_offset": 3, "ls_offset": 10},
                True,
                7,
                id="fetch-position-to-ls",
            ),
            pytest.param(
                {"consumer_lag": -1, "next_offset": 3, "ls_offset": 10, "hi_offset": 20},
                False,
                17,
                id="read-uncommitted-to-hi",
            ),
            pytest.param({"consumer_lag": -1, "app_offset": 15, "ls_offset": 10}, True, 0, id="past-the-end-is-0"),
            pytest.param({"consumer_lag": -1, "next_offset": -1, "ls_offset": 10}, True, None, id="no-position"),
            pytest.param({"consumer_lag": -1, "next_offset": 3, "ls_offset": -1}, True, None, id="no-end"),
            pytest.param({}, True, None, id="nothing-reported"),
        ],
    )
    def test_lag_of_a_held_partition(self, partition, read_committed, expected):
        from scalo.kafka.consumer import _held_partition_lag

        assert _held_partition_lag(partition, read_committed) == expected

    @pytest.mark.parametrize("consumer_class", ["KafkaConsumer", "AsyncKafkaConsumer"])
    @pytest.mark.parametrize(
        ("interval", "expected_interval"),
        [pytest.param(None, 1000, id="every-second-by-default"), pytest.param(5000, 5000, id="callers-interval-kept")],
    )
    def test_statistics_reach_the_series_and_the_callers_callback(
        self, group_metrics, consumer_class, interval, expected_interval
    ):
        import scalo.kafka

        theirs: list[str] = []
        config = {**_NO_BROKER, "stats_cb": theirs.append}
        if interval is not None:
            config["statistics.interval.ms"] = interval
        consumer = getattr(scalo.kafka, consumer_class)(config, "loaders", metrics=group_metrics)

        assert consumer._config["statistics.interval.ms"] == expected_interval
        consumer._group_series.on_assign(None, [TopicPartition("events", 0)])
        for report in (_statistics({("events", 0): {"consumer_lag": 4}}), "not json", '{"topics": {"events": 1}}'):
            consumer._config["stats_cb"](report)

        assert len(theirs) == 3
        assert _samples(group_metrics, "consumer_lag") == {_lag("loaders", "events", 0): 4.0}

    @pytest.mark.parametrize("consumer_class", ["KafkaConsumer", "AsyncKafkaConsumer"])
    def test_without_metrics_nothing_is_routed(self, consumer_class):
        import scalo.kafka

        consumer = getattr(scalo.kafka, consumer_class)(dict(_NO_BROKER), "loaders")
        assert consumer._group_series is None
        assert "stats_cb" not in consumer._config
        assert "statistics.interval.ms" not in consumer._config

    def test_rebalances_set_the_assignment_and_lag_follows_it(self, group_metrics):
        from scalo.kafka import KafkaConsumer

        consumer = KafkaConsumer(dict(_NO_BROKER), "loaders", metrics=group_metrics)
        series = consumer._group_series
        assert series is not None
        group = (("group_id", "loaders"),)

        series.on_assign(None, [TopicPartition("events", 0), TopicPartition("events", 1)])
        assert _samples(group_metrics, "consumer_partitions_assigned") == {group: 2.0}
        assert _samples(group_metrics, "consumer_rebalance") == {group: 1.0}

        series.on_statistics(
            _statistics(
                {
                    ("events", 0): {"consumer_lag": 5},
                    ("events", 1): {"consumer_lag": -1, "next_offset": 2, "ls_offset": 10},
                    ("events", 2): {"consumer_lag": 99},
                    ("events", -1): {"consumer_lag": -1},
                }
            )
        )
        assert _samples(group_metrics, "consumer_lag") == {
            _lag("loaders", "events", 0): 5.0,
            _lag("loaders", "events", 1): 8.0,
        }

        series.on_revoke(None, [TopicPartition("events", 1)])
        series.on_statistics(_statistics({("events", 0): {"consumer_lag": 3}, ("events", 1): {"consumer_lag": 50}}))
        assert _samples(group_metrics, "consumer_partitions_assigned") == {group: 1.0}
        assert _samples(group_metrics, "consumer_rebalance") == {group: 2.0}
        assert _samples(group_metrics, "consumer_lag") == {
            _lag("loaders", "events", 0): 3.0,
            _lag("loaders", "events", 1): 0.0,
        }

    @pytest.mark.parametrize("consumer_class", ["KafkaConsumer", "AsyncKafkaConsumer"])
    def test_consumers_of_one_group_on_one_manager_report_the_partitions_they_hold_between_them(
        self, group_metrics, consumer_class
    ):
        import asyncio

        import scalo.kafka
        from scalo.metrics import create_metrics

        make = getattr(scalo.kafka, consumer_class)
        first, second = (make(dict(_NO_BROKER), "loaders", metrics=group_metrics) for _ in range(2))
        other_group = make(dict(_NO_BROKER), "indexers", metrics=group_metrics)
        other_metrics = create_metrics(
            f"consumer_{time.monotonic_ns()}", backend="prometheus", enable_auto_update=False
        )
        other_manager = make(dict(_NO_BROKER), "loaders", metrics=other_metrics)

        def assigned() -> dict[str, float]:
            return {dict(k)["group_id"]: v for k, v in _samples(group_metrics, "consumer_partitions_assigned").items()}

        first._group_series.on_assign(None, [TopicPartition("events", 0), TopicPartition("events", 1)])
        second._group_series.on_assign(None, [TopicPartition("events", 2)])
        other_group._group_series.on_assign(None, [TopicPartition("events", 0)])
        other_manager._group_series.on_assign(None, [TopicPartition("events", 5)])
        assert assigned() == {"loaders": 3.0, "indexers": 1.0}

        first._group_series.on_revoke(None, [TopicPartition("events", 1)])
        assert assigned() == {"loaders": 2.0, "indexers": 1.0}

        close = second.close()
        if asyncio.iscoroutine(close):
            asyncio.run(close)
        assert assigned() == {"loaders": 1.0, "indexers": 1.0}
        assert _samples(group_metrics, "consumer_lag").get(_lag("loaders", "events", 2)) == 0.0

        first._group_series.on_revoke(None, [TopicPartition("events", 0)])
        assert assigned() == {"loaders": 0.0, "indexers": 1.0}
        assert _samples(other_metrics, "consumer_partitions_assigned") == {(("group_id", "loaders"),): 1.0}

    def test_closing_a_consumer_that_never_rebalanced_writes_no_assignment(self, group_metrics):
        from scalo.kafka import KafkaConsumer

        KafkaConsumer(dict(_NO_BROKER), "loaders", metrics=group_metrics).close()
        assert _samples(group_metrics, "consumer_partitions_assigned") == {}

    def test_statistics_before_any_rebalance_write_nothing(self, group_metrics):
        from scalo.kafka import KafkaConsumer

        series = KafkaConsumer(dict(_NO_BROKER), "loaders", metrics=group_metrics)._group_series
        assert series is not None
        series.on_statistics(_statistics({("events", 0): {"consumer_lag": 5}}))
        assert _samples(group_metrics, "consumer_lag") == {}

    def test_read_uncommitted_counts_to_the_high_watermark(self, group_metrics):
        from scalo.kafka import KafkaConsumer

        config = {**_NO_BROKER, "isolation.level": "READ_UNCOMMITTED"}
        series = KafkaConsumer(config, "loaders", metrics=group_metrics)._group_series
        assert series is not None
        series.on_assign(None, [TopicPartition("events", 0)])
        series.on_statistics(
            _statistics({("events", 0): {"consumer_lag": -1, "next_offset": 2, "ls_offset": 10, "hi_offset": 20}})
        )
        assert _samples(group_metrics, "consumer_lag") == {_lag("loaders", "events", 0): 18.0}

    def test_a_write_that_fails_never_fails_the_poll_and_is_logged_once(self, group_metrics, caplog):
        """An app's own ``consumer_lag`` without ``group_id`` refuses the consumer's writes."""
        import logging

        from scalo.kafka import KafkaConsumer

        group_metrics.gauge("consumer_lag", "app's own lag", labels=["topic", "partition"])
        series = KafkaConsumer(dict(_NO_BROKER), "loaders", metrics=group_metrics)._group_series
        assert series is not None

        with caplog.at_level(logging.WARNING, logger="scalo.kafka.consumer"):
            series.on_assign(None, [TopicPartition("events", 0)])
            series.on_statistics(_statistics({("events", 0): {"consumer_lag": 5}}))
            series.on_revoke(None, [TopicPartition("events", 0)])
            series.on_statistics(_statistics({("events", 0): {"consumer_lag": 5}}))

        assert [r.getMessage() for r in caplog.records] == [
            "Kafka consumer group metrics not written for group loaders"
        ]
        assert _samples(group_metrics, "consumer_rebalance") == {(("group_id", "loaders"),): 2.0}

    def test_lag_series_stop_at_the_lowest_256_partitions(self, group_metrics):
        from scalo.kafka import KafkaConsumer

        series = KafkaConsumer(dict(_NO_BROKER), "loaders", metrics=group_metrics)._group_series
        assert series is not None
        series.on_assign(None, [TopicPartition("events", p) for p in range(300)])
        series.on_statistics(_statistics({("events", p): {"consumer_lag": 1} for p in range(300)}))
        written = {int(dict(labels)["partition"]) for labels in _samples(group_metrics, "consumer_lag")}
        assert written == set(range(256))


# =============================================================================
# KafkaProducer
# =============================================================================


@pytest.fixture
def mock_producer():
    """Mock confluent_kafka Producer."""
    with patch("scalo.kafka.producer.Producer") as mock:
        yield mock


class TestKafkaProducerInit:
    """Tests for KafkaProducer initialization."""

    def test_producer_init_with_bootstrap_servers(self, mock_producer):
        """Producer should accept bootstrap.servers string."""
        from scalo.kafka.producer import KafkaProducer

        KafkaProducer("localhost:9092")

        mock_producer.assert_called_once()
        call_config = mock_producer.call_args[0][0]
        assert call_config["bootstrap.servers"] == "localhost:9092"

    def test_producer_init_with_dict_config(self, mock_producer):
        """Producer should accept full config dict."""
        from scalo.kafka.producer import KafkaProducer

        config = {
            "bootstrap.servers": "kafka1:9092,kafka2:9092",
            "client.id": "my-producer",
        }
        KafkaProducer(config)

        call_config = mock_producer.call_args[0][0]
        assert call_config["bootstrap.servers"] == "kafka1:9092,kafka2:9092"
        assert call_config["client.id"] == "my-producer"

    def test_producer_init_merges_defaults(self, mock_producer):
        """Producer should merge producer defaults."""
        from scalo.kafka.config import PRODUCER_DEFAULTS
        from scalo.kafka.producer import KafkaProducer

        KafkaProducer("localhost:9092")

        call_config = mock_producer.call_args[0][0]
        assert call_config["acks"] == PRODUCER_DEFAULTS["acks"]
        assert call_config["retries"] == PRODUCER_DEFAULTS["retries"]
        assert call_config["compression.type"] == PRODUCER_DEFAULTS["compression.type"]

    def test_producer_context_manager(self, mock_producer):
        """Producer should work as context manager."""
        from scalo.kafka.producer import KafkaProducer

        mock_producer.return_value.flush = Mock(return_value=0)

        with KafkaProducer("localhost:9092") as producer:
            assert producer is not None

        mock_producer.return_value.flush.assert_called_once()


class TestKafkaProducerSend:
    """Tests for sending messages."""

    def test_producer_send_string_value(self, mock_producer):
        """Producer should send string values."""
        from scalo.kafka.producer import KafkaProducer

        producer = KafkaProducer("localhost:9092")
        producer.send("test-topic", "hello world")

        mock_producer.return_value.produce.assert_called_once()
        call_kwargs = mock_producer.return_value.produce.call_args[1]
        assert call_kwargs["topic"] == "test-topic"
        assert call_kwargs["value"] == b"hello world"

    def test_producer_send_bytes_value(self, mock_producer):
        """Producer should send bytes values."""
        from scalo.kafka.producer import KafkaProducer

        producer = KafkaProducer("localhost:9092")
        producer.send("test-topic", b"raw bytes")

        call_kwargs = mock_producer.return_value.produce.call_args[1]
        assert call_kwargs["value"] == b"raw bytes"

    def test_producer_send_json_value(self, mock_producer):
        """Producer should serialize dict to JSON."""
        from scalo.kafka.producer import KafkaProducer

        producer = KafkaProducer("localhost:9092")
        producer.send("test-topic", {"name": "test", "count": 42})

        call_kwargs = mock_producer.return_value.produce.call_args[1]
        assert call_kwargs["value"] == b'{"name": "test", "count": 42}'

    def test_producer_send_with_key(self, mock_producer):
        """Producer should send with key."""
        from scalo.kafka.producer import KafkaProducer

        producer = KafkaProducer("localhost:9092")
        producer.send("test-topic", "value", key="my-key")

        call_kwargs = mock_producer.return_value.produce.call_args[1]
        assert call_kwargs["key"] == b"my-key"

    def test_producer_send_with_bytes_key(self, mock_producer):
        """Producer should send with bytes key."""
        from scalo.kafka.producer import KafkaProducer

        producer = KafkaProducer("localhost:9092")
        producer.send("test-topic", "value", key=b"bytes-key")

        call_kwargs = mock_producer.return_value.produce.call_args[1]
        assert call_kwargs["key"] == b"bytes-key"

    def test_producer_send_with_headers(self, mock_producer):
        """Producer should send with headers."""
        from scalo.kafka.producer import KafkaProducer

        producer = KafkaProducer("localhost:9092")
        headers = {"trace-id": "abc123", "source": "test"}
        producer.send("test-topic", "value", headers=headers)

        call_kwargs = mock_producer.return_value.produce.call_args[1]
        # Headers converted to list of tuples with bytes values
        assert ("trace-id", b"abc123") in call_kwargs["headers"]
        assert ("source", b"test") in call_kwargs["headers"]

    def test_producer_send_with_partition(self, mock_producer):
        """Producer should send to specific partition."""
        from scalo.kafka.producer import KafkaProducer

        producer = KafkaProducer("localhost:9092")
        producer.send("test-topic", "value", partition=2)

        call_kwargs = mock_producer.return_value.produce.call_args[1]
        assert call_kwargs["partition"] == 2

    def test_producer_send_triggers_poll(self, mock_producer):
        """Producer should poll to trigger callbacks."""
        from scalo.kafka.producer import KafkaProducer

        producer = KafkaProducer("localhost:9092")
        producer.send("test-topic", "value")

        mock_producer.return_value.poll.assert_called_once_with(0)


class TestKafkaProducerFlush:
    """Tests for flushing messages."""

    def test_producer_flush_all_messages(self, mock_producer):
        """flush should wait for all messages."""
        from scalo.kafka.producer import KafkaProducer

        mock_producer.return_value.flush.return_value = 0

        producer = KafkaProducer("localhost:9092")
        unflushed = producer.flush()

        mock_producer.return_value.flush.assert_called_once()
        assert unflushed == 0

    def test_producer_flush_with_timeout(self, mock_producer):
        """flush should accept timeout."""
        from scalo.kafka.producer import KafkaProducer

        mock_producer.return_value.flush.return_value = 0

        producer = KafkaProducer("localhost:9092")
        producer.flush(timeout=5.0)

        mock_producer.return_value.flush.assert_called_once_with(5.0)

    def test_producer_flush_returns_unflushed_count(self, mock_producer):
        """flush should return count of unflushed messages."""
        from scalo.kafka.producer import KafkaProducer

        mock_producer.return_value.flush.return_value = 3

        producer = KafkaProducer("localhost:9092")
        unflushed = producer.flush()

        assert unflushed == 3


class TestKafkaProducerPoll:
    """Tests for poll operation."""

    def test_producer_poll_triggers_callbacks(self, mock_producer):
        """poll should trigger delivery callbacks."""
        from scalo.kafka.producer import KafkaProducer

        mock_producer.return_value.poll.return_value = 5

        producer = KafkaProducer("localhost:9092")
        events = producer.poll(timeout=1.0)

        mock_producer.return_value.poll.assert_called_with(1.0)
        assert events == 5


# =============================================================================
# Sampling Utilities
# =============================================================================


class TestReservoirSample:
    """Tests for reservoir sampling."""

    def test_reservoir_sample_returns_k_messages(self):
        """Reservoir sample should return exactly k messages."""
        from scalo.kafka.sampling import reservoir_sample
        from scalo.kafka.types import Message

        # Create 100 messages
        messages = [
            Message(
                topic="test",
                partition=0,
                offset=i,
                key=None,
                value=f"msg{i}".encode(),
                timestamp=i * 1000,
                headers=None,
            )
            for i in range(100)
        ]

        result = reservoir_sample(iter(messages), k=10)

        assert len(result) == 10

    def test_reservoir_sample_less_than_k_available(self):
        """Reservoir sample should return all if fewer than k available."""
        from scalo.kafka.sampling import reservoir_sample
        from scalo.kafka.types import Message

        messages = [
            Message(
                topic="test",
                partition=0,
                offset=i,
                key=None,
                value=f"msg{i}".encode(),
                timestamp=i * 1000,
                headers=None,
            )
            for i in range(5)
        ]

        result = reservoir_sample(iter(messages), k=10)

        assert len(result) == 5

    def test_reservoir_sample_deterministic_with_seed(self):
        """Reservoir sample should be deterministic with seed."""
        from scalo.kafka.sampling import reservoir_sample
        from scalo.kafka.types import Message

        messages = [
            Message(
                topic="test",
                partition=0,
                offset=i,
                key=None,
                value=f"msg{i}".encode(),
                timestamp=i * 1000,
                headers=None,
            )
            for i in range(100)
        ]

        result1 = reservoir_sample(iter(messages), k=10, seed=42)
        result2 = reservoir_sample(iter(messages), k=10, seed=42)

        # Same seed = same sample
        assert [m.offset for m in result1] == [m.offset for m in result2]

    def test_reservoir_sample_empty_iterator(self):
        """Reservoir sample should handle empty iterator."""
        from scalo.kafka.sampling import reservoir_sample

        result = reservoir_sample(iter([]), k=10)

        assert result == []


class TestTimeBoundedConsume:
    """Tests for time-bounded consumption."""

    def test_time_bounded_consume_respects_limit(self, mock_consumer):
        """Time-bounded consume should respect message limit."""
        from scalo.kafka.consumer import KafkaConsumer
        from scalo.kafka.sampling import time_bounded_consume

        # Setup mock messages with timestamps
        def make_mock_msg(offset, ts):
            msg = Mock()
            msg.error.return_value = None
            msg.topic.return_value = "test-topic"
            msg.partition.return_value = 0
            msg.offset.return_value = offset
            msg.key.return_value = None
            msg.value.return_value = f"msg{offset}".encode()
            msg.timestamp.return_value = (1, ts)
            msg.headers.return_value = None
            return msg

        mock_consumer.return_value.poll.side_effect = [
            make_mock_msg(0, 1000),
            make_mock_msg(1, 2000),
            make_mock_msg(2, 3000),
            make_mock_msg(3, 4000),
            make_mock_msg(4, 5000),
        ]
        mock_consumer.return_value.close = Mock()

        consumer = KafkaConsumer("localhost:9092", "my-group")
        messages = time_bounded_consume(
            consumer,
            start_time=1000,
            end_time=10000,
            limit=3,
        )

        assert len(messages) == 3

    def test_time_bounded_consume_filters_by_time(self, mock_consumer):
        """Time-bounded consume should filter by timestamp."""
        from scalo.kafka.consumer import KafkaConsumer
        from scalo.kafka.sampling import time_bounded_consume

        def make_mock_msg(offset, ts):
            msg = Mock()
            msg.error.return_value = None
            msg.topic.return_value = "test-topic"
            msg.partition.return_value = 0
            msg.offset.return_value = offset
            msg.key.return_value = None
            msg.value.return_value = f"msg{offset}".encode()
            msg.timestamp.return_value = (1, ts)
            msg.headers.return_value = None
            return msg

        # Messages at timestamps 1000, 2000, 3000, 4000, 5000
        mock_consumer.return_value.poll.side_effect = [
            make_mock_msg(0, 1000),
            make_mock_msg(1, 2000),
            make_mock_msg(2, 3000),
            make_mock_msg(3, 4000),  # Beyond end_time
            None,  # End
        ]
        mock_consumer.return_value.close = Mock()

        consumer = KafkaConsumer("localhost:9092", "my-group")
        messages = time_bounded_consume(
            consumer,
            start_time=1000,
            end_time=3500,  # Should stop before ts=4000
        )

        assert len(messages) == 3
        assert all(m.timestamp <= 3500 for m in messages)

    def test_time_bounded_consume_empty_range(self, mock_consumer):
        """Time-bounded consume should handle empty time range."""
        from scalo.kafka.consumer import KafkaConsumer
        from scalo.kafka.sampling import time_bounded_consume

        mock_consumer.return_value.poll.return_value = None
        mock_consumer.return_value.close = Mock()

        consumer = KafkaConsumer("localhost:9092", "my-group")
        messages = time_bounded_consume(
            consumer,
            start_time=1000,
            end_time=2000,
        )

        assert messages == []


class TestPartitionSample:
    """Tests for partition-based sampling."""

    def test_partition_sample_returns_dict(self):
        """Partition sample should return dict of partition -> messages."""
        from scalo.kafka.sampling import partition_sample
        from scalo.kafka.types import Message

        messages = [
            Message(
                topic="test",
                partition=p,
                offset=i,
                key=None,
                value=f"msg{i}".encode(),
                timestamp=i * 1000,
                headers=None,
            )
            for i in range(30)
            for p in range(3)
        ]

        result = partition_sample(iter(messages), n_per_partition=5)

        assert isinstance(result, dict)
        # Should have keys 0, 1, 2
        assert set(result.keys()) == {0, 1, 2}
        # Each partition should have at most 5 messages
        for partition, msgs in result.items():
            assert len(msgs) <= 5

    def test_partition_sample_uniform_per_partition(self):
        """Partition sample should sample uniformly per partition."""
        from scalo.kafka.sampling import partition_sample
        from scalo.kafka.types import Message

        # Create 100 messages per partition
        messages = []
        for p in range(3):
            for i in range(100):
                messages.append(
                    Message(
                        topic="test",
                        partition=p,
                        offset=i,
                        key=None,
                        value=f"p{p}msg{i}".encode(),
                        timestamp=i * 1000,
                        headers=None,
                    )
                )

        result = partition_sample(iter(messages), n_per_partition=10, seed=42)

        for partition, msgs in result.items():
            assert len(msgs) == 10

    def test_partition_sample_sparse_partition(self):
        """Partition sample should handle partitions with fewer messages."""
        from scalo.kafka.sampling import partition_sample
        from scalo.kafka.types import Message

        messages = [
            # Partition 0: 100 messages
            *[
                Message(
                    topic="test",
                    partition=0,
                    offset=i,
                    key=None,
                    value=f"msg{i}".encode(),
                    timestamp=i * 1000,
                    headers=None,
                )
                for i in range(100)
            ],
            # Partition 1: only 3 messages
            *[
                Message(
                    topic="test",
                    partition=1,
                    offset=i,
                    key=None,
                    value=f"msg{i}".encode(),
                    timestamp=i * 1000,
                    headers=None,
                )
                for i in range(3)
            ],
        ]

        result = partition_sample(iter(messages), n_per_partition=10)

        assert len(result[0]) == 10
        assert len(result[1]) == 3  # Only had 3 messages


# =============================================================================
# Schema Analyser
# =============================================================================


class TestSchemaAnalyser:
    """Tests for JSON schema inference."""

    def test_analyser_init(self):
        """SchemaAnalyser should initialize."""
        from scalo.kafka.schema import SchemaAnalyser

        analyser = SchemaAnalyser()
        assert analyser is not None

    def test_analyser_single_message_schema(self):
        """SchemaAnalyser should infer schema from single message."""
        from scalo.kafka.schema import SchemaAnalyser
        from scalo.kafka.types import Message

        analyser = SchemaAnalyser()

        msg = Message(
            topic="test",
            partition=0,
            offset=0,
            key=None,
            value=b'{"name": "test", "count": 42}',
            timestamp=1000,
            headers=None,
        )
        analyser.add_message(msg)

        schema = analyser.get_schema()
        assert schema["type"] == "object"
        assert "name" in schema["properties"]
        assert "count" in schema["properties"]

    def test_analyser_multiple_same_schema(self):
        """SchemaAnalyser should handle multiple messages with same schema."""
        from scalo.kafka.schema import SchemaAnalyser
        from scalo.kafka.types import Message

        analyser = SchemaAnalyser()

        for i in range(10):
            msg = Message(
                topic="test",
                partition=0,
                offset=i,
                key=None,
                value=f'{{"name": "test{i}", "count": {i}}}'.encode(),
                timestamp=i * 1000,
                headers=None,
            )
            analyser.add_message(msg)

        schema = analyser.get_schema()
        assert schema["type"] == "object"
        assert analyser.message_count == 10

    def test_analyser_merged_schema(self):
        """SchemaAnalyser should merge schemas with different fields."""
        from scalo.kafka.schema import SchemaAnalyser
        from scalo.kafka.types import Message

        analyser = SchemaAnalyser()

        # Message with field A
        msg1 = Message(
            topic="test",
            partition=0,
            offset=0,
            key=None,
            value=b'{"name": "test", "field_a": 1}',
            timestamp=1000,
            headers=None,
        )
        analyser.add_message(msg1)

        # Message with field B
        msg2 = Message(
            topic="test",
            partition=0,
            offset=1,
            key=None,
            value=b'{"name": "test", "field_b": 2}',
            timestamp=2000,
            headers=None,
        )
        analyser.add_message(msg2)

        schema = analyser.get_schema()
        # Should have all fields
        assert "name" in schema["properties"]
        assert "field_a" in schema["properties"]
        assert "field_b" in schema["properties"]

    def test_analyser_non_json_skipped(self):
        """SchemaAnalyser should skip non-JSON messages."""
        from scalo.kafka.schema import SchemaAnalyser
        from scalo.kafka.types import Message

        analyser = SchemaAnalyser()

        msg = Message(
            topic="test",
            partition=0,
            offset=0,
            key=None,
            value=b"not json",
            timestamp=1000,
            headers=None,
        )
        analyser.add_message(msg)

        assert analyser.message_count == 0
        assert analyser.skipped_count == 1


class TestSchemaAnalyserFieldStats:
    """Tests for field statistics."""

    def test_analyser_tracks_field_types(self):
        """SchemaAnalyser should track field types."""
        from scalo.kafka.schema import SchemaAnalyser
        from scalo.kafka.types import Message

        analyser = SchemaAnalyser()

        # String value
        msg1 = Message(
            topic="test",
            partition=0,
            offset=0,
            key=None,
            value=b'{"value": "hello"}',
            timestamp=1000,
            headers=None,
        )
        analyser.add_message(msg1)

        # Integer value
        msg2 = Message(
            topic="test",
            partition=0,
            offset=1,
            key=None,
            value=b'{"value": 42}',
            timestamp=2000,
            headers=None,
        )
        analyser.add_message(msg2)

        stats = analyser.get_field_stats()
        assert "value" in stats
        assert "string" in stats["value"]["types"]
        assert "integer" in stats["value"]["types"]

    def test_analyser_tracks_null_count(self):
        """SchemaAnalyser should track null values."""
        from scalo.kafka.schema import SchemaAnalyser
        from scalo.kafka.types import Message

        analyser = SchemaAnalyser()

        for i in range(5):
            value = "null" if i % 2 == 0 else f'"{i}"'
            msg = Message(
                topic="test",
                partition=0,
                offset=i,
                key=None,
                value=f'{{"value": {value}}}'.encode(),
                timestamp=i * 1000,
                headers=None,
            )
            analyser.add_message(msg)

        stats = analyser.get_field_stats()
        assert stats["value"]["null_count"] == 3  # i=0, 2, 4

    def test_analyser_tracks_sample_values(self):
        """SchemaAnalyser should track sample values."""
        from scalo.kafka.schema import SchemaAnalyser
        from scalo.kafka.types import Message

        analyser = SchemaAnalyser()

        for i in range(10):
            msg = Message(
                topic="test",
                partition=0,
                offset=i,
                key=None,
                value=f'{{"name": "user{i}"}}'.encode(),
                timestamp=i * 1000,
                headers=None,
            )
            analyser.add_message(msg)

        stats = analyser.get_field_stats()
        assert len(stats["name"]["sample_values"]) > 0
        assert len(stats["name"]["sample_values"]) <= 5  # Max 5 samples


class TestSchemaAnalysisResult:
    """Tests for analysis result."""

    def test_analyse_returns_result(self):
        """analyse should return AnalysisResult."""
        from scalo.kafka.schema import SchemaAnalyser
        from scalo.kafka.types import Message

        analyser = SchemaAnalyser()

        for i in range(10):
            msg = Message(
                topic="test",
                partition=0,
                offset=i,
                key=None,
                value=f'{{"name": "test{i}", "count": {i}}}'.encode(),
                timestamp=i * 1000,
                headers=None,
            )
            analyser.add_message(msg)

        result = analyser.analyse()

        assert result.total_messages == 10
        assert result.skipped_messages == 0
        assert result.schema is not None
        assert result.field_stats is not None

    def test_analyse_with_skipped_messages(self):
        """analyse should report skipped messages."""
        from scalo.kafka.schema import SchemaAnalyser
        from scalo.kafka.types import Message

        analyser = SchemaAnalyser()

        # Valid JSON
        msg1 = Message(
            topic="test",
            partition=0,
            offset=0,
            key=None,
            value=b'{"name": "test"}',
            timestamp=1000,
            headers=None,
        )
        analyser.add_message(msg1)

        # Invalid JSON
        msg2 = Message(
            topic="test",
            partition=0,
            offset=1,
            key=None,
            value=b"not json",
            timestamp=2000,
            headers=None,
        )
        analyser.add_message(msg2)

        result = analyser.analyse()

        assert result.total_messages == 1
        assert result.skipped_messages == 1


# =============================================================================
# Async Wrappers
# =============================================================================


@pytest.fixture
def mock_async_admin_client():
    """Mock AdminClient for async wrapper."""
    with patch("scalo.kafka.async_client.AdminClient") as mock:
        yield mock


@pytest.fixture
def mock_async_consumer():
    """Mock Consumer for async wrapper."""
    with patch("scalo.kafka.async_consumer.Consumer") as mock:
        yield mock


@pytest.fixture
def mock_async_producer():
    """Mock Producer for async wrapper."""
    with patch("scalo.kafka.async_producer.Producer") as mock:
        yield mock


class TestAsyncKafkaClient:
    """Tests for async Kafka client."""

    @pytest.mark.asyncio
    async def test_async_client_init(self, mock_async_admin_client):
        """AsyncKafkaClient should initialize."""
        from scalo.kafka.async_client import AsyncKafkaClient

        client = AsyncKafkaClient("localhost:9092")
        assert client is not None

    @pytest.mark.asyncio
    async def test_async_client_context_manager(self, mock_async_admin_client):
        """AsyncKafkaClient should work as async context manager."""
        from scalo.kafka.async_client import AsyncKafkaClient

        async with AsyncKafkaClient("localhost:9092") as client:
            assert client is not None

    @pytest.mark.asyncio
    async def test_async_list_topics(self, mock_async_admin_client):
        """list_topics should be async."""
        from scalo.kafka.async_client import AsyncKafkaClient

        # Setup mock
        mock_topic = Mock()
        mock_topic.topic = "test-topic"
        mock_topic.partitions = {0: Mock()}
        mock_topic.error = None

        mock_metadata = Mock()
        mock_metadata.topics = {"test-topic": mock_topic}

        mock_async_admin_client.return_value.list_topics.return_value = mock_metadata

        async with AsyncKafkaClient("localhost:9092") as client:
            topics = await client.list_topics()

        assert len(topics) == 1
        assert topics[0].name == "test-topic"


class TestAsyncKafkaConsumer:
    """Tests for async Kafka consumer."""

    @pytest.mark.asyncio
    async def test_async_consumer_init(self, mock_async_consumer):
        """AsyncKafkaConsumer should initialize."""
        from scalo.kafka.async_consumer import AsyncKafkaConsumer

        consumer = AsyncKafkaConsumer("localhost:9092", "my-group")
        assert consumer is not None

    @pytest.mark.asyncio
    async def test_async_consumer_context_manager(self, mock_async_consumer):
        """AsyncKafkaConsumer should work as async context manager."""
        from scalo.kafka.async_consumer import AsyncKafkaConsumer

        mock_async_consumer.return_value.close = Mock()

        async with AsyncKafkaConsumer("localhost:9092", "my-group") as consumer:
            assert consumer is not None

        mock_async_consumer.return_value.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_async_consumer_poll(self, mock_async_consumer):
        """poll should be async."""
        from scalo.kafka.async_consumer import AsyncKafkaConsumer
        from scalo.kafka.types import Message

        # Setup mock message
        mock_msg = Mock()
        mock_msg.error.return_value = None
        mock_msg.topic.return_value = "test-topic"
        mock_msg.partition.return_value = 0
        mock_msg.offset.return_value = 100
        mock_msg.key.return_value = None
        mock_msg.value.return_value = b"test"
        mock_msg.timestamp.return_value = (1, 1000)
        mock_msg.headers.return_value = None

        mock_async_consumer.return_value.poll.return_value = mock_msg

        consumer = AsyncKafkaConsumer("localhost:9092", "my-group")
        msg = await consumer.poll(timeout=1.0)

        assert isinstance(msg, Message)
        assert msg.value == b"test"

    @pytest.mark.asyncio
    async def test_async_consumer_aiter(self, mock_async_consumer):
        """AsyncKafkaConsumer should support async iteration."""
        from scalo.kafka.async_consumer import AsyncKafkaConsumer

        # Setup mock messages
        mock_msg1 = Mock()
        mock_msg1.error.return_value = None
        mock_msg1.topic.return_value = "test"
        mock_msg1.partition.return_value = 0
        mock_msg1.offset.return_value = 0
        mock_msg1.key.return_value = None
        mock_msg1.value.return_value = b"msg1"
        mock_msg1.timestamp.return_value = (1, 1000)
        mock_msg1.headers.return_value = None

        mock_msg2 = Mock()
        mock_msg2.error.return_value = None
        mock_msg2.topic.return_value = "test"
        mock_msg2.partition.return_value = 0
        mock_msg2.offset.return_value = 1
        mock_msg2.key.return_value = None
        mock_msg2.value.return_value = b"msg2"
        mock_msg2.timestamp.return_value = (1, 2000)
        mock_msg2.headers.return_value = None

        mock_async_consumer.return_value.poll.side_effect = [mock_msg1, mock_msg2, None]
        mock_async_consumer.return_value.close = Mock()

        consumer = AsyncKafkaConsumer("localhost:9092", "my-group")
        messages = []
        async for msg in consumer:
            messages.append(msg)
            if len(messages) >= 2:
                break

        assert len(messages) == 2


class TestAsyncKafkaProducer:
    """Tests for async Kafka producer."""

    @pytest.mark.asyncio
    async def test_async_producer_init(self, mock_async_producer):
        """AsyncKafkaProducer should initialize."""
        from scalo.kafka.async_producer import AsyncKafkaProducer

        producer = AsyncKafkaProducer("localhost:9092")
        assert producer is not None

    @pytest.mark.asyncio
    async def test_async_producer_context_manager(self, mock_async_producer):
        """AsyncKafkaProducer should work as async context manager."""
        from scalo.kafka.async_producer import AsyncKafkaProducer

        mock_async_producer.return_value.flush = Mock(return_value=0)

        async with AsyncKafkaProducer("localhost:9092") as producer:
            assert producer is not None

        mock_async_producer.return_value.flush.assert_called_once()

    @pytest.mark.asyncio
    async def test_async_producer_send(self, mock_async_producer):
        """send should be async."""
        from scalo.kafka.async_producer import AsyncKafkaProducer

        producer = AsyncKafkaProducer("localhost:9092")
        await producer.send("test-topic", "hello")

        mock_async_producer.return_value.produce.assert_called_once()

    @pytest.mark.asyncio
    async def test_async_producer_flush(self, mock_async_producer):
        """flush should be async."""
        from scalo.kafka.async_producer import AsyncKafkaProducer

        mock_async_producer.return_value.flush.return_value = 0

        producer = AsyncKafkaProducer("localhost:9092")
        result = await producer.flush()

        assert result == 0


# =============================================================================
# Module Exports
# =============================================================================


class TestKafkaModuleExports:
    """Tests for module public API exports."""

    def test_import_kafka_client(self):
        """KafkaClient should be importable from scalo.kafka."""
        from scalo.kafka import KafkaClient

        assert KafkaClient is not None

    def test_import_kafka_consumer(self):
        """KafkaConsumer should be importable from scalo.kafka."""
        from scalo.kafka import KafkaConsumer

        assert KafkaConsumer is not None

    def test_import_kafka_producer(self):
        """KafkaProducer should be importable from scalo.kafka."""
        from scalo.kafka import KafkaProducer

        assert KafkaProducer is not None

    def test_import_async_variants(self):
        """Async classes should be importable from scalo.kafka."""
        from scalo.kafka import (
            AsyncKafkaClient,
            AsyncKafkaConsumer,
            AsyncKafkaProducer,
        )

        assert AsyncKafkaClient is not None
        assert AsyncKafkaConsumer is not None
        assert AsyncKafkaProducer is not None

    def test_import_sampling_functions(self):
        """Sampling functions should be importable from scalo.kafka."""
        from scalo.kafka import (
            partition_sample,
            reservoir_sample,
            time_bounded_consume,
        )

        assert reservoir_sample is not None
        assert time_bounded_consume is not None
        assert partition_sample is not None

    def test_import_schema_analyser(self):
        """SchemaAnalyser should be importable from scalo.kafka."""
        from scalo.kafka import SchemaAnalyser

        assert SchemaAnalyser is not None

    def test_import_types(self):
        """Types should be importable from scalo.kafka."""
        from scalo.kafka import (
            ConsumerGroupInfo,
            Message,
            PartitionInfo,
            TopicInfo,
            TopicMetadata,
        )

        assert Message is not None
        assert TopicInfo is not None
        assert PartitionInfo is not None
        assert TopicMetadata is not None
        assert ConsumerGroupInfo is not None

    def test_import_defaults(self):
        """Defaults should be importable from scalo.kafka."""
        from scalo.kafka import (
            ADMIN_DEFAULTS,
            CONSUMER_DEFAULTS,
            PRODUCER_DEFAULTS,
        )

        assert PRODUCER_DEFAULTS is not None
        assert CONSUMER_DEFAULTS is not None
        assert ADMIN_DEFAULTS is not None

    def test_import_config_utilities(self):
        """Config utilities should be importable from scalo.kafka."""
        from scalo.kafka import config_from_env, merge_config

        assert merge_config is not None
        assert config_from_env is not None

    def test_import_exceptions(self):
        """Exceptions should be importable from scalo.kafka."""
        from scalo.kafka import (
            KafkaConsumerError,
            TopicNotFoundError,
        )

        assert TopicNotFoundError is not None
        assert KafkaConsumerError is not None


# =============================================================================
# Kafka Metrics (librdkafka stats)
# =============================================================================


class TestKafkaMetricsCollector:
    """Tests for Kafka metrics collection."""

    def test_metrics_collector_init(self):
        """KafkaMetricsCollector should initialize."""
        from scalo.kafka.metrics import KafkaMetricsCollector

        collector = KafkaMetricsCollector()
        assert collector is not None

    def test_metrics_collector_parse_stats(self):
        """Collector should parse librdkafka stats JSON."""
        from scalo.kafka.metrics import KafkaMetricsCollector

        collector = KafkaMetricsCollector()

        stats_json = """{
            "name": "rdkafka#producer-1",
            "client_id": "my-producer",
            "type": "producer",
            "ts": 1234567890000,
            "msg_cnt": 100,
            "msg_size": 50000,
            "tx": 500,
            "tx_bytes": 100000,
            "rx": 450,
            "rx_bytes": 5000
        }"""

        collector.update_from_stats(stats_json)
        metrics = collector.get_metrics()

        assert metrics["kafka_messages_queued"] == 100
        assert metrics["kafka_messages_queued_bytes"] == 50000
        assert metrics["kafka_requests_total"] == 500
        assert metrics["kafka_requests_bytes_total"] == 100000

    def test_metrics_collector_broker_stats(self):
        """Collector should parse broker-level stats."""
        from scalo.kafka.metrics import KafkaMetricsCollector

        collector = KafkaMetricsCollector()

        stats_json = """{
            "name": "rdkafka#consumer-1",
            "client_id": "my-consumer",
            "type": "consumer",
            "ts": 1234567890000,
            "brokers": {
                "kafka1:9092/1": {
                    "name": "kafka1:9092/1",
                    "nodeid": 1,
                    "state": "UP",
                    "stateage": 60000000,
                    "tx": 100,
                    "tx_bytes": 10000,
                    "rx": 95,
                    "rx_bytes": 5000,
                    "rtt": {"avg": 5000, "p99": 15000}
                }
            }
        }"""

        collector.update_from_stats(stats_json)
        broker_metrics = collector.get_broker_metrics()

        assert "kafka1:9092/1" in broker_metrics
        assert broker_metrics["kafka1:9092/1"]["state"] == "UP"
        assert broker_metrics["kafka1:9092/1"]["rtt_avg_us"] == 5000

    def test_metrics_collector_consumer_lag(self):
        """Collector should track consumer lag from partition stats."""
        from scalo.kafka.metrics import KafkaMetricsCollector

        collector = KafkaMetricsCollector()

        stats_json = """{
            "name": "rdkafka#consumer-1",
            "client_id": "my-consumer",
            "type": "consumer",
            "ts": 1234567890000,
            "topics": {
                "test-topic": {
                    "topic": "test-topic",
                    "partitions": {
                        "0": {
                            "partition": 0,
                            "consumer_lag": 1500,
                            "hi_offset": 10000,
                            "committed_offset": 8500
                        },
                        "1": {
                            "partition": 1,
                            "consumer_lag": 500,
                            "hi_offset": 5000,
                            "committed_offset": 4500
                        }
                    }
                }
            }
        }"""

        collector.update_from_stats(stats_json)
        lag = collector.get_consumer_lag()

        assert "test-topic" in lag
        assert lag["test-topic"][0] == 1500
        assert lag["test-topic"][1] == 500

    def test_metrics_collector_cgrp_stats(self):
        """Collector should parse consumer group stats."""
        from scalo.kafka.metrics import KafkaMetricsCollector

        collector = KafkaMetricsCollector()

        stats_json = """{
            "name": "rdkafka#consumer-1",
            "client_id": "my-consumer",
            "type": "consumer",
            "ts": 1234567890000,
            "cgrp": {
                "state": "up",
                "stateage": 300000,
                "join_state": "assigned",
                "rebalance_age": 120000,
                "rebalance_cnt": 3,
                "assignment_size": 6
            }
        }"""

        collector.update_from_stats(stats_json)
        cgrp = collector.get_cgrp_metrics()

        assert cgrp["state"] == "up"
        assert cgrp["join_state"] == "assigned"
        assert cgrp["rebalance_cnt"] == 3
        assert cgrp["assignment_size"] == 6


class TestKafkaMetricsCallback:
    """Tests for stats callback integration."""

    def test_create_stats_callback(self):
        """Should create stats callback function."""
        from scalo.kafka.metrics import KafkaMetricsCollector, create_stats_callback

        collector = KafkaMetricsCollector()
        callback = create_stats_callback(collector)

        assert callable(callback)

    def test_stats_callback_updates_collector(self):
        """Stats callback should update collector with new stats."""
        from scalo.kafka.metrics import KafkaMetricsCollector, create_stats_callback

        collector = KafkaMetricsCollector()
        callback = create_stats_callback(collector)

        stats_json = '{"name": "test", "msg_cnt": 42, "ts": 1000}'
        callback(stats_json)

        metrics = collector.get_metrics()
        assert metrics["kafka_messages_queued"] == 42


@pytest.fixture
def mock_readonly_admin_client():
    """Mock AdminClient for readonly client."""
    with patch("scalo.kafka.readonly.AdminClient") as mock:
        yield mock


@pytest.fixture
def mock_readonly_consumer():
    """Mock Consumer for readonly client."""
    with patch("scalo.kafka.readonly.Consumer") as mock:
        yield mock


class TestReadOnlyKafkaClient:
    """Tests for read-only Kafka client mode."""

    def test_readonly_client_cannot_produce(self, mock_readonly_admin_client):
        """Read-only client should not allow message production."""
        from scalo.kafka.readonly import ReadOnlyKafkaClient

        client = ReadOnlyKafkaClient("localhost:9092")

        # Should not have send/produce methods
        assert not hasattr(client, "send")
        assert not hasattr(client, "produce")

    def test_readonly_client_can_list_topics(self, mock_readonly_admin_client):
        """Read-only client should allow listing topics."""
        from scalo.kafka.readonly import ReadOnlyKafkaClient

        mock_topic = Mock()
        mock_topic.topic = "test-topic"
        mock_topic.partitions = {0: Mock()}
        mock_topic.error = None
        mock_metadata = Mock()
        mock_metadata.topics = {"test-topic": mock_topic}
        mock_readonly_admin_client.return_value.list_topics.return_value = mock_metadata

        client = ReadOnlyKafkaClient("localhost:9092")
        topics = client.list_topics()

        assert len(topics) == 1

    def test_readonly_client_can_get_watermarks(self, mock_readonly_admin_client, mock_readonly_consumer):
        """Read-only client should allow getting watermarks."""
        from scalo.kafka.readonly import ReadOnlyKafkaClient

        # Setup mocks
        mock_partition = Mock()
        mock_partition.id = 0
        mock_topic = Mock()
        mock_topic.topic = "test-topic"
        mock_topic.partitions = {0: mock_partition}
        mock_topic.error = None
        mock_metadata = Mock()
        mock_metadata.topics = {"test-topic": mock_topic}
        mock_readonly_admin_client.return_value.list_topics.return_value = mock_metadata
        mock_readonly_consumer.return_value.get_watermark_offsets.return_value = (0, 1000)
        mock_readonly_consumer.return_value.close = Mock()

        client = ReadOnlyKafkaClient("localhost:9092")
        watermarks = client.get_watermark_offsets("test-topic")

        assert watermarks[0] == (0, 1000)


# =============================================================================
# File-based Configuration (librdkafka formats)
# =============================================================================


class TestConfigFromFile:
    """Tests for loading configuration from files."""

    def test_config_from_properties_file(self, tmp_path):
        """Should load config from .properties file."""
        from scalo.kafka.config import config_from_file

        props_file = tmp_path / "kafka.properties"
        props_file.write_text("""
# Kafka connection settings
bootstrap.servers=kafka1:9092,kafka2:9092
security.protocol=SASL_SSL
sasl.mechanism=SCRAM-SHA-256
sasl.username=admin
sasl.password=secret123
acks=all
""")

        config = config_from_file(str(props_file))

        assert config["bootstrap.servers"] == "kafka1:9092,kafka2:9092"
        assert config["security.protocol"] == "SASL_SSL"
        assert config["sasl.mechanism"] == "SCRAM-SHA-256"
        assert config["sasl.username"] == "admin"
        assert config["sasl.password"] == "secret123"
        assert config["acks"] == "all"

    def test_config_from_properties_ignores_comments(self, tmp_path):
        """Should ignore comments in properties file."""
        from scalo.kafka.config import config_from_file

        props_file = tmp_path / "kafka.properties"
        props_file.write_text("""
# This is a comment
bootstrap.servers=localhost:9092
# Another comment
! Exclamation comment
client.id=test-client
""")

        config = config_from_file(str(props_file))

        assert config["bootstrap.servers"] == "localhost:9092"
        assert config["client.id"] == "test-client"
        assert len(config) == 2

    def test_config_from_json_file(self, tmp_path):
        """Should load config from .json file."""
        from scalo.kafka.config import config_from_file

        json_file = tmp_path / "kafka.json"
        json_file.write_text("""{
    "bootstrap.servers": "kafka:9092",
    "security.protocol": "PLAINTEXT",
    "client.id": "my-app",
    "enable.idempotence": true,
    "retries": 5
}""")

        config = config_from_file(str(json_file))

        assert config["bootstrap.servers"] == "kafka:9092"
        assert config["security.protocol"] == "PLAINTEXT"
        assert config["client.id"] == "my-app"
        assert config["enable.idempotence"] is True
        assert config["retries"] == 5

    def test_config_from_yaml_file(self, tmp_path):
        """Should load config from .yaml file."""
        from scalo.kafka.config import config_from_file

        yaml_file = tmp_path / "kafka.yaml"
        yaml_file.write_text("""
bootstrap.servers: kafka:9092
security.protocol: SASL_PLAINTEXT
sasl.mechanism: PLAIN
sasl.username: user
sasl.password: pass
""")

        config = config_from_file(str(yaml_file))

        assert config["bootstrap.servers"] == "kafka:9092"
        assert config["security.protocol"] == "SASL_PLAINTEXT"
        assert config["sasl.mechanism"] == "PLAIN"
        assert config["sasl.username"] == "user"
        assert config["sasl.password"] == "pass"

    def test_config_from_yml_file(self, tmp_path):
        """Should load config from .yml file."""
        from scalo.kafka.config import config_from_file

        yml_file = tmp_path / "kafka.yml"
        yml_file.write_text("""
bootstrap.servers: localhost:9092
client.id: test
""")

        config = config_from_file(str(yml_file))

        assert config["bootstrap.servers"] == "localhost:9092"
        assert config["client.id"] == "test"

    def test_config_from_ini_file(self, tmp_path):
        """Should load config from .ini file with [kafka] section."""
        from scalo.kafka.config import config_from_file

        ini_file = tmp_path / "kafka.ini"
        ini_file.write_text("""
[kafka]
bootstrap.servers = kafka:9092
security.protocol = PLAINTEXT
client.id = my-client
""")

        config = config_from_file(str(ini_file))

        assert config["bootstrap.servers"] == "kafka:9092"
        assert config["security.protocol"] == "PLAINTEXT"
        assert config["client.id"] == "my-client"

    def test_config_from_file_unsupported_extension(self, tmp_path):
        """Should raise error for unsupported file extension."""
        from scalo.kafka.config import config_from_file

        txt_file = tmp_path / "kafka.txt"
        txt_file.write_text("bootstrap.servers=localhost:9092")

        with pytest.raises(ValueError, match="Unsupported"):
            config_from_file(str(txt_file))

    def test_config_from_file_not_found(self):
        """Should raise error for non-existent file."""
        from scalo.kafka.config import config_from_file

        with pytest.raises(FileNotFoundError):
            config_from_file("/nonexistent/path/kafka.properties")

    def test_config_from_properties_with_equals_in_value(self, tmp_path):
        """Should handle values containing = sign."""
        from scalo.kafka.config import config_from_file

        props_file = tmp_path / "kafka.properties"
        props_file.write_text("""
bootstrap.servers=localhost:9092
sasl.jaas.config=org.apache.kafka.common.security.scram.ScramLoginModule required username="admin" password="pass=123";
""")

        config = config_from_file(str(props_file))

        assert config["bootstrap.servers"] == "localhost:9092"
        assert "password=" in config["sasl.jaas.config"]

    def test_config_from_file_with_explicit_format(self, tmp_path):
        """Should respect explicit format parameter."""
        from scalo.kafka.config import config_from_file

        # File with wrong extension but contains properties format
        weird_file = tmp_path / "kafka.cfg"
        weird_file.write_text("""
bootstrap.servers=localhost:9092
client.id=test
""")

        config = config_from_file(str(weird_file), format="properties")

        assert config["bootstrap.servers"] == "localhost:9092"
        assert config["client.id"] == "test"


class TestConfigModuleExports:
    """Tests for config module exports."""

    def test_config_from_file_exported(self):
        """config_from_file should be importable from scalo.kafka."""
        from scalo.kafka import config_from_file

        assert callable(config_from_file)


# =============================================================================
# Kafka Admin Operations (Topic Config Changes)
# =============================================================================


class TestKafkaAdmin:
    """Tests for KafkaAdmin topic configuration operations."""

    @pytest.fixture
    def mock_admin_client_for_admin(self):
        """Mock AdminClient for KafkaAdmin tests."""
        with patch("scalo.kafka.admin.AdminClient") as mock:
            yield mock

    def test_admin_init(self, mock_admin_client_for_admin):
        """KafkaAdmin should initialize with config."""
        from scalo.kafka.admin import KafkaAdmin

        KafkaAdmin("localhost:9092")
        mock_admin_client_for_admin.assert_called_once()

    def test_admin_context_manager(self, mock_admin_client_for_admin):
        """KafkaAdmin should support context manager."""
        from scalo.kafka.admin import KafkaAdmin

        with KafkaAdmin("localhost:9092") as admin:
            assert admin is not None

    def test_admin_increase_partitions(self, mock_admin_client_for_admin):
        """Should increase partition count for a topic."""
        from concurrent.futures import Future

        from scalo.kafka.admin import KafkaAdmin

        mock_future = Future()
        mock_future.set_result(None)
        mock_admin_client_for_admin.return_value.create_partitions.return_value = {"test-topic": mock_future}

        admin = KafkaAdmin("localhost:9092")
        admin.increase_partitions("test-topic", 6)

        mock_admin_client_for_admin.return_value.create_partitions.assert_called_once()

    def test_admin_set_retention(self, mock_admin_client_for_admin):
        """Should set retention.ms for a topic."""
        from concurrent.futures import Future

        from scalo.kafka.admin import KafkaAdmin

        mock_future = Future()
        mock_future.set_result(None)
        mock_admin_client_for_admin.return_value.incremental_alter_configs.return_value = {"test-topic": mock_future}

        admin = KafkaAdmin("localhost:9092")
        admin.set_retention("test-topic", hours=24)

        mock_admin_client_for_admin.return_value.incremental_alter_configs.assert_called_once()

    def test_admin_set_retention_ms(self, mock_admin_client_for_admin):
        """Should set retention.ms directly."""
        from concurrent.futures import Future

        from scalo.kafka.admin import KafkaAdmin

        mock_future = Future()
        mock_future.set_result(None)
        mock_admin_client_for_admin.return_value.incremental_alter_configs.return_value = {"test-topic": mock_future}

        admin = KafkaAdmin("localhost:9092")
        admin.set_retention("test-topic", ms=86400000)  # 1 day

        mock_admin_client_for_admin.return_value.incremental_alter_configs.assert_called_once()

    def test_admin_get_topic_config(self, mock_admin_client_for_admin):
        """Should get topic configuration."""
        from concurrent.futures import Future

        from scalo.kafka.admin import KafkaAdmin

        # Mock config result as dict[str, ConfigEntry]
        # The real API returns a dict where values are ConfigEntry objects
        mock_config = MagicMock()
        mock_config.name = "retention.ms"
        mock_config.value = "604800000"

        # Result is dict with string keys and ConfigEntry values
        mock_result = {"retention.ms": mock_config}

        mock_future = Future()
        mock_future.set_result(mock_result)
        mock_admin_client_for_admin.return_value.describe_configs.return_value = {"test-topic": mock_future}

        admin = KafkaAdmin("localhost:9092")
        config = admin.get_topic_config("test-topic")

        assert "retention.ms" in config
        assert config["retention.ms"] == "604800000"

    def test_admin_set_cleanup_policy(self, mock_admin_client_for_admin):
        """Should set cleanup.policy for a topic."""
        from concurrent.futures import Future

        from scalo.kafka.admin import KafkaAdmin

        mock_future = Future()
        mock_future.set_result(None)
        mock_admin_client_for_admin.return_value.incremental_alter_configs.return_value = {"test-topic": mock_future}

        admin = KafkaAdmin("localhost:9092")
        admin.set_cleanup_policy("test-topic", "compact")

        mock_admin_client_for_admin.return_value.incremental_alter_configs.assert_called_once()

    def test_admin_alter_config(self, mock_admin_client_for_admin):
        """Should alter arbitrary topic config."""
        from concurrent.futures import Future

        from scalo.kafka.admin import KafkaAdmin

        mock_future = Future()
        mock_future.set_result(None)
        mock_admin_client_for_admin.return_value.incremental_alter_configs.return_value = {"test-topic": mock_future}

        admin = KafkaAdmin("localhost:9092")
        admin.alter_config("test-topic", {"max.message.bytes": "1048576"})

        mock_admin_client_for_admin.return_value.incremental_alter_configs.assert_called_once()


class TestKafkaAdminExports:
    """Tests for KafkaAdmin module exports."""

    def test_kafka_admin_exported(self):
        """KafkaAdmin should be importable from scalo.kafka."""
        from scalo.kafka import KafkaAdmin

        assert KafkaAdmin is not None


# =============================================================================
# Consumer Group Offset Reset by Timestamp
# =============================================================================


class TestKafkaAdminOffsetReset:
    """Tests for consumer group offset reset operations."""

    @pytest.fixture
    def mock_admin_for_offset(self):
        """Mock AdminClient for offset reset tests."""
        # Import the module first to allow patching
        import scalo.kafka.admin

        with (
            patch("scalo.kafka.admin.AdminClient") as mock_admin,
            patch("scalo.kafka.admin.Consumer") as mock_consumer,
        ):
            yield mock_admin, mock_consumer

    def test_reset_offsets_to_timestamp(self, mock_admin_for_offset):
        """Should reset consumer group offsets to a specific timestamp."""
        from concurrent.futures import Future

        from confluent_kafka import TopicPartition

        from scalo.kafka.admin import KafkaAdmin

        mock_admin, mock_consumer = mock_admin_for_offset

        # Mock list_topics to return topic with partitions
        mock_topic_meta = Mock()
        mock_topic_meta.partitions = {0: Mock(), 1: Mock(), 2: Mock()}
        mock_topic_meta.error = None
        mock_metadata = Mock()
        mock_metadata.topics = {"test-topic": mock_topic_meta}
        mock_admin.return_value.list_topics.return_value = mock_metadata

        # Mock offsets_for_times
        mock_consumer.return_value.offsets_for_times.return_value = [
            TopicPartition("test-topic", 0, 100),
            TopicPartition("test-topic", 1, 200),
            TopicPartition("test-topic", 2, 300),
        ]

        # Mock alter_consumer_group_offsets
        mock_future = Future()
        mock_future.set_result(None)
        mock_admin.return_value.alter_consumer_group_offsets.return_value = {"test-group": mock_future}

        admin = KafkaAdmin("localhost:9092")
        admin.reset_offsets_to_timestamp(
            group_id="test-group",
            topic="test-topic",
            timestamp_ms=1700000000000,
        )

        # Verify offsets_for_times was called
        mock_consumer.return_value.offsets_for_times.assert_called_once()

        # Verify alter_consumer_group_offsets was called
        mock_admin.return_value.alter_consumer_group_offsets.assert_called_once()

    def test_reset_offsets_to_datetime(self, mock_admin_for_offset):
        """Should reset offsets using datetime object."""
        from concurrent.futures import Future
        from datetime import datetime, timezone

        from confluent_kafka import TopicPartition

        from scalo.kafka.admin import KafkaAdmin

        mock_admin, mock_consumer = mock_admin_for_offset

        # Mock list_topics
        mock_topic_meta = Mock()
        mock_topic_meta.partitions = {0: Mock()}
        mock_topic_meta.error = None
        mock_metadata = Mock()
        mock_metadata.topics = {"test-topic": mock_topic_meta}
        mock_admin.return_value.list_topics.return_value = mock_metadata

        # Mock offsets_for_times
        mock_consumer.return_value.offsets_for_times.return_value = [
            TopicPartition("test-topic", 0, 100),
        ]

        # Mock alter_consumer_group_offsets
        mock_future = Future()
        mock_future.set_result(None)
        mock_admin.return_value.alter_consumer_group_offsets.return_value = {"test-group": mock_future}

        admin = KafkaAdmin("localhost:9092")
        target_time = datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC)
        admin.reset_offsets_to_time(
            group_id="test-group",
            topic="test-topic",
            time=target_time,
        )

        mock_consumer.return_value.offsets_for_times.assert_called_once()

    def test_reset_offsets_to_earliest(self, mock_admin_for_offset):
        """Should reset offsets to earliest (beginning)."""
        from concurrent.futures import Future

        from confluent_kafka import OFFSET_BEGINNING, TopicPartition

        from scalo.kafka.admin import KafkaAdmin

        mock_admin, mock_consumer = mock_admin_for_offset

        # Mock list_topics
        mock_topic_meta = Mock()
        mock_topic_meta.partitions = {0: Mock(), 1: Mock()}
        mock_topic_meta.error = None
        mock_metadata = Mock()
        mock_metadata.topics = {"test-topic": mock_topic_meta}
        mock_admin.return_value.list_topics.return_value = mock_metadata

        # Mock get_watermark_offsets (returns low, high)
        mock_consumer.return_value.get_watermark_offsets.side_effect = [
            (0, 100),  # partition 0
            (0, 200),  # partition 1
        ]

        # Mock alter_consumer_group_offsets
        mock_future = Future()
        mock_future.set_result(None)
        mock_admin.return_value.alter_consumer_group_offsets.return_value = {"test-group": mock_future}

        admin = KafkaAdmin("localhost:9092")
        admin.reset_offsets_to_earliest(
            group_id="test-group",
            topic="test-topic",
        )

        mock_admin.return_value.alter_consumer_group_offsets.assert_called_once()

    def test_reset_offsets_to_latest(self, mock_admin_for_offset):
        """Should reset offsets to latest (end)."""
        from concurrent.futures import Future

        from scalo.kafka.admin import KafkaAdmin

        mock_admin, mock_consumer = mock_admin_for_offset

        # Mock list_topics
        mock_topic_meta = Mock()
        mock_topic_meta.partitions = {0: Mock()}
        mock_topic_meta.error = None
        mock_metadata = Mock()
        mock_metadata.topics = {"test-topic": mock_topic_meta}
        mock_admin.return_value.list_topics.return_value = mock_metadata

        # Mock get_watermark_offsets
        mock_consumer.return_value.get_watermark_offsets.return_value = (0, 500)

        # Mock alter_consumer_group_offsets
        mock_future = Future()
        mock_future.set_result(None)
        mock_admin.return_value.alter_consumer_group_offsets.return_value = {"test-group": mock_future}

        admin = KafkaAdmin("localhost:9092")
        admin.reset_offsets_to_latest(
            group_id="test-group",
            topic="test-topic",
        )

        mock_admin.return_value.alter_consumer_group_offsets.assert_called_once()


# =============================================================================
# Kafka Consumer Health Monitoring
# =============================================================================


class TestKafkaConsumerHealth:
    """Tests for Kafka consumer health monitoring."""

    @pytest.fixture
    def mock_collector(self):
        """Create a mock metrics collector."""
        collector = Mock()
        collector.get_cgrp_metrics.return_value = {}
        collector.get_partition_metrics.return_value = {}
        collector.get_broker_metrics.return_value = {}
        collector.get_consumer_lag.return_value = {}
        return collector

    def test_health_monitor_init(self, mock_collector):
        """KafkaConsumerHealth should initialize with defaults."""
        from scalo.kafka.health import KafkaConsumerHealth

        health = KafkaConsumerHealth(collector=mock_collector)
        assert health.warning_rate_limit_sec == 60
        assert health.lag_threshold == 10000
        assert health.rebalance_threshold == 3
        assert health.rebalance_window_sec == 300

    def test_health_monitor_custom_config(self, mock_collector):
        """KafkaConsumerHealth should accept custom config."""
        from scalo.kafka.health import KafkaConsumerHealth

        health = KafkaConsumerHealth(
            collector=mock_collector,
            warning_rate_limit_sec=30,
            lag_threshold=5000,
            rebalance_threshold=5,
            rebalance_window_sec=600,
        )
        assert health.warning_rate_limit_sec == 30
        assert health.lag_threshold == 5000
        assert health.rebalance_threshold == 5
        assert health.rebalance_window_sec == 600

    def test_health_from_config(self, mock_collector, monkeypatch):
        """from_config should load from environment variables."""
        from scalo.kafka.health import KafkaConsumerHealth

        monkeypatch.setenv("KAFKA_HEALTH_WARNING_RATE_LIMIT_SEC", "45")
        monkeypatch.setenv("KAFKA_HEALTH_LAG_THRESHOLD", "8000")

        health = KafkaConsumerHealth.from_config(collector=mock_collector)
        assert health.warning_rate_limit_sec == 45
        assert health.lag_threshold == 8000

    def test_health_check_no_partitions(self, mock_collector):
        """Should detect no partitions assigned."""
        from scalo.kafka.health import HealthIssue, KafkaConsumerHealth

        mock_collector.get_cgrp_metrics.return_value = {
            "state": "up",
            "assignment_size": 0,
            "rebalance_cnt": 1,
        }

        health = KafkaConsumerHealth(collector=mock_collector)
        results = health.check_health()
        issues = [r.issue for r in results]
        assert HealthIssue.NO_PARTITIONS in issues

    def test_health_check_high_lag(self, mock_collector):
        """Should detect high consumer lag."""
        from scalo.kafka.health import HealthIssue, KafkaConsumerHealth

        mock_collector.get_cgrp_metrics.return_value = {
            "state": "up",
            "assignment_size": 2,
            "rebalance_cnt": 1,
        }
        mock_collector.get_consumer_lag.return_value = {
            "test-topic": {0: 15000, 1: 500},
        }

        health = KafkaConsumerHealth(collector=mock_collector, lag_threshold=1000)
        results = health.check_health()
        issues = [r.issue for r in results]
        assert HealthIssue.HIGH_LAG in issues

    def test_health_check_frequent_rebalances(self, mock_collector):
        """Should detect frequent rebalances."""
        import time

        from scalo.kafka.health import HealthIssue, KafkaConsumerHealth

        mock_collector.get_cgrp_metrics.return_value = {
            "state": "up",
            "assignment_size": 2,
            "rebalance_cnt": 5,
        }

        health = KafkaConsumerHealth(
            collector=mock_collector,
            rebalance_threshold=3,
            rebalance_window_sec=300,
        )

        # Simulate multiple rebalances
        now = time.time()
        health._rebalance_times.extend([now - 10, now - 5, now - 2])
        health._last_rebalance_cnt = 2  # Trigger new rebalance detection

        results = health.check_health()
        issues = [r.issue for r in results]
        assert HealthIssue.FREQUENT_REBALANCES in issues

    def test_health_check_insufficient_partitions(self, mock_collector):
        """Should detect insufficient partitions for consumer count."""
        from scalo.kafka.health import HealthIssue, KafkaConsumerHealth

        mock_collector.get_cgrp_metrics.return_value = {
            "state": "up",
            "assignment_size": 2,
            "rebalance_cnt": 1,
        }
        mock_collector.get_partition_metrics.return_value = {
            "test-topic": {0: {}, 1: {}},  # Only 2 partitions
        }

        # 5 consumers but only 2 partitions
        health = KafkaConsumerHealth(collector=mock_collector, consumer_count=5)
        results = health.check_health()
        issues = [r.issue for r in results]
        assert HealthIssue.INSUFFICIENT_PARTITIONS in issues

    def test_health_rate_limiting(self, mock_collector):
        """Should rate limit warnings."""
        from scalo.kafka.health import KafkaConsumerHealth

        mock_collector.get_cgrp_metrics.return_value = {
            "state": "up",
            "assignment_size": 0,
            "rebalance_cnt": 1,
        }

        health = KafkaConsumerHealth(collector=mock_collector, warning_rate_limit_sec=60)

        # First check - should return issues (and log them)
        results1 = health.check_health()
        assert len(results1) > 0

        # Issues are always returned, but logging is rate-limited
        # The _last_warnings dict tracks when warnings were logged
        assert len(health._last_warnings) > 0

    def test_health_metrics(self, mock_collector):
        """Should provide metrics dictionary."""
        from scalo.kafka.health import KafkaConsumerHealth

        mock_collector.get_cgrp_metrics.return_value = {
            "state": "up",
            "assignment_size": 4,
            "rebalance_cnt": 2,
        }
        mock_collector.get_partition_metrics.return_value = {
            "topic1": {0: {}, 1: {}},
        }
        mock_collector.get_consumer_lag.return_value = {
            "topic1": {0: 100, 1: 200},
        }

        health = KafkaConsumerHealth(collector=mock_collector)
        metrics = health.get_health_metrics()

        assert "kafka_consumer_partitions_assigned" in metrics
        assert metrics["kafka_consumer_partitions_assigned"] == 2
        assert "kafka_consumer_rebalance_total" in metrics
        assert "kafka_consumer_lag_total" in metrics


class TestHealthIssueEnum:
    """Tests for HealthIssue enum."""

    def test_health_issue_values(self):
        """HealthIssue should have expected values."""
        from scalo.kafka.health import HealthIssue

        assert {issue.name for issue in HealthIssue} >= {
            "NO_PARTITIONS",
            "INSUFFICIENT_PARTITIONS",
            "FREQUENT_REBALANCES",
            "LAG_GROWING",
            "PARTITION_IMBALANCE",
            "FETCH_ERRORS",
            "BROKER_DISCONNECTED",
            "HIGH_LAG",
        }


class TestHealthCheckResult:
    """Tests for HealthCheckResult dataclass."""

    def test_health_result_creation(self):
        """HealthCheckResult should store issue details."""
        from scalo.kafka.health import HealthCheckResult, HealthIssue

        result = HealthCheckResult(
            issue=HealthIssue.HIGH_LAG,
            severity="warning",
            message="Partition 0 lag is 5000 (threshold: 1000)",
            details={"partition": 0, "lag": 5000, "threshold": 1000},
        )

        assert result.issue == HealthIssue.HIGH_LAG
        assert result.severity == "warning"
        assert "5000" in result.message
        assert result.details["partition"] == 0


class TestKafkaHealthExports:
    """Tests for health module exports."""

    def test_health_classes_exported(self):
        """Health classes should be importable from scalo.kafka."""
        from scalo.kafka import (
            HealthCheckResult,
            HealthIssue,
            KafkaConsumerHealth,
        )

        assert KafkaConsumerHealth is not None
        assert HealthCheckResult is not None
        assert HealthIssue is not None


@pytest.mark.parametrize(
    ("user", "idempotent"),
    [
        pytest.param({}, True, id="defaults"),
        pytest.param({"acks": "1"}, False, id="acks-1"),
        pytest.param({"request.required.acks": 0}, False, id="acks-0-alias"),
        pytest.param({"acks": -1}, True, id="acks-minus-1"),
        pytest.param({"retries": 0}, False, id="no-retries"),
        pytest.param({"max.in.flight": 6}, False, id="six-in-flight"),
        pytest.param({"max.in.flight.requests.per.connection": 5}, True, id="five-in-flight"),
        pytest.param({"acks": "1", "enable.idempotence": True}, True, id="explicit-user-choice-kept"),
    ],
)
def test_default_idempotence_yields_to_settings_librdkafka_refuses_beside_it(user, idempotent):
    from confluent_kafka import Producer

    from scalo.kafka.config import PRODUCER_DEFAULTS, merge_config

    merged = merge_config({"bootstrap.servers": "localhost:1", **user}, PRODUCER_DEFAULTS)
    assert merged.get("enable.idempotence", False) is idempotent
    if "enable.idempotence" in user:
        return
    Producer(merged).flush(0)
