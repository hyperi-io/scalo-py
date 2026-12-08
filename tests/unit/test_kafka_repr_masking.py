#  Project:   scalo
#  File:      tests/unit/test_kafka_repr_masking.py
#  Purpose:   Verify Kafka client __repr__ masks SASL/SSL credentials
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""S10 regression: any repr(client) must mask sasl.password and similar
credential keys. Logs, exception traces, and debug dumps frequently
embed repr() output -- raw passwords there leak to disk."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from common.fake_secrets import opaque_secret

SECRET = opaque_secret("kafkapw")


def _config_with_creds() -> dict:
    return {
        "bootstrap.servers": "broker:9092",
        "security.protocol": "SASL_SSL",
        "sasl.mechanism": "SCRAM-SHA-512",
        "sasl.username": "service-account",
        "sasl.password": SECRET,
        "ssl.key.password": SECRET,
    }


@pytest.fixture
def patched(monkeypatch, tmp_path):
    """Patch all confluent_kafka client constructors so we can instantiate
    without a real broker.

    An operator's OPENSSL_CONF owns the TLS floor, so no floor self-test runs in this shared process.
    """
    import scalo.kafka.openssl_floor

    operator = tmp_path / "openssl.cnf"
    operator.write_text("# the operator's\n", encoding="utf-8")
    operator.chmod(0o600)
    monkeypatch.setenv("OPENSSL_CONF", str(operator))
    monkeypatch.setattr(scalo.kafka.openssl_floor, "_held", None)
    with (
        patch("scalo.kafka.client.AdminClient", return_value=MagicMock()),
        patch("scalo.kafka.producer.Producer", return_value=MagicMock()),
        patch("scalo.kafka.consumer.Consumer", return_value=MagicMock()),
        patch("scalo.kafka.admin.AdminClient", return_value=MagicMock()),
        patch("scalo.kafka.async_client.AdminClient", return_value=MagicMock()),
        patch("scalo.kafka.async_consumer.Consumer", return_value=MagicMock()),
        patch("scalo.kafka.async_producer.Producer", return_value=MagicMock()),
    ):
        yield


def test_kafka_client_repr_masks_creds(patched):
    from scalo.kafka.client import KafkaClient

    r = repr(KafkaClient(_config_with_creds()))
    assert SECRET not in r
    assert "***" in r


def test_kafka_producer_repr_masks_creds(patched):
    from scalo.kafka.producer import KafkaProducer

    r = repr(KafkaProducer(_config_with_creds()))
    assert SECRET not in r


def test_kafka_consumer_repr_masks_creds(patched):
    from scalo.kafka.consumer import KafkaConsumer

    r = repr(KafkaConsumer(_config_with_creds(), group_id="g"))
    assert SECRET not in r


def test_kafka_admin_repr_masks_creds(patched):
    from scalo.kafka.admin import KafkaAdmin

    r = repr(KafkaAdmin(_config_with_creds()))
    assert SECRET not in r


def test_async_kafka_client_repr_masks_creds(patched):
    from scalo.kafka.async_client import AsyncKafkaClient

    r = repr(AsyncKafkaClient(_config_with_creds()))
    assert SECRET not in r


def test_async_kafka_consumer_repr_masks_creds(patched):
    from scalo.kafka.async_consumer import AsyncKafkaConsumer

    r = repr(AsyncKafkaConsumer(_config_with_creds(), group_id="g"))
    assert SECRET not in r


def test_async_kafka_producer_repr_masks_creds(patched):
    from scalo.kafka.async_producer import AsyncKafkaProducer

    r = repr(AsyncKafkaProducer(_config_with_creds()))
    assert SECRET not in r


def test_mask_credentials_keeps_non_cred_keys():
    from scalo.kafka.config import mask_credentials

    cfg = {
        "bootstrap.servers": "host:9092",
        "sasl.password": "secret",
        "client.id": "test-app",
    }
    masked = mask_credentials(cfg)
    assert masked["bootstrap.servers"] == "host:9092"
    assert masked["client.id"] == "test-app"
    assert masked["sasl.password"] == "***"
    # Original untouched
    assert cfg["sasl.password"] == "secret"
