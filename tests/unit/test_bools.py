#  Project:   scalo
#  File:      tests/unit/test_bools.py
#  Purpose:   read_bool and the config flags that read through it
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""An env var's text reaches these flags unparsed, so ``False`` must read as false, not truthy."""

import pytest

from scalo._bools import read_bool
from scalo.metrics.opentelemetry_backend import resolve_otel_config
from scalo.secrets.manager import SecretsManager, _openbao_config


@pytest.mark.parametrize(
    ("value", "default", "expected"),
    [
        (True, None, True),
        (False, None, False),
        ("True", None, True),
        (" off ", None, False),
        ("YES", None, True),
        ("0", None, False),
        (1, None, True),
        (0, None, False),
        (None, True, True),
        (None, False, False),
    ],
)
def test_reads_a_bool(value, default, expected):
    assert read_bool(value, "k", default) is expected


@pytest.mark.parametrize("value", ["", "maybe", "2", 2, "truee", None, [], "t"])
def test_refuses_what_is_not_a_bool(value):
    with pytest.raises(ValueError, match="k: "):
        read_bool(value, "k")


@pytest.mark.parametrize(("text", "expected"), [("False", False), ("True", True), ("off", False)])
def test_openbao_skip_verify_reads_env_text(text, expected):
    assert _openbao_config({"address": "https://bao", "token": "t", "skip_verify": text}).skip_verify is expected


def test_openbao_skip_verify_refuses_a_typo():
    with pytest.raises(ValueError, match="skip_verify"):
        _openbao_config({"address": "https://bao", "token": "t", "skip_verify": "Flase"})


def test_secrets_cache_enabled_reads_env_text(tmp_path):
    manager = SecretsManager.from_config({"cache": {"enabled": "False", "directory": str(tmp_path)}})
    assert manager._cache.config.enabled is False


def test_otel_metrics_enabled_reads_env_text():
    assert resolve_otel_config({"enabled": "False"}).enabled is False
