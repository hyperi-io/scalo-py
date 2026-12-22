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

import pytest
from common.fake_secrets import opaque_secret

import scalo.kafka

SECRET = opaque_secret("kafkapw")


def _config_with_creds() -> dict:
    # Nothing listens here. SASL_PLAINTEXT, because a TLS client would set this process's TLS floor.
    return {
        "bootstrap.servers": "127.0.0.1:1",
        "log_level": 0,
        "security.protocol": "SASL_PLAINTEXT",
        "sasl.mechanism": "SCRAM-SHA-512",
        "sasl.username": "service-account",
        "sasl.password": SECRET,
        "ssl.key.password": SECRET,
    }


@pytest.mark.parametrize(
    ("client_class", "extra"),
    [
        ("KafkaClient", ()),
        ("KafkaAdmin", ()),
        ("KafkaProducer", ()),
        ("KafkaConsumer", ("g",)),
        ("AsyncKafkaClient", ()),
        ("AsyncKafkaProducer", ()),
        ("AsyncKafkaConsumer", ("g",)),
    ],
)
def test_a_client_repr_masks_creds(client_class, extra):
    r = repr(getattr(scalo.kafka, client_class)(_config_with_creds(), *extra))
    assert r.startswith(f"{client_class}(config=")
    assert SECRET not in r
    assert "'sasl.password': '***'" in r
    assert "'ssl.key.password': '***'" in r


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
