#  Project:   scalo
#  File:      tests/unit/test_secrets_stale_parity.py
#  Purpose:   A failed provider read forgets or serves stale as scalo-rs does
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Each row of tests/fixtures/secrets_stale_parity.json gives scalo-rs's outcome for one failed read.

A row's error goes through the provider's own mapping, and ``forget`` holds when the result is one the
manager treats as authoritative. test_secrets_cache_isolation.py checks the manager drops or serves on that.
"""

import json
from pathlib import Path

import httpx2
import pytest

from scalo.secrets.exceptions import ProviderError
from scalo.secrets.manager import _AUTHORITATIVE
from scalo.secrets.providers.aws import BOTO3_AVAILABLE, AWSProvider
from scalo.secrets.providers.openbao import HTTPX_AVAILABLE, OpenBaoProvider
from scalo.secrets.types import AWSConfig, OpenBaoConfig

FIXTURE = json.loads((Path(__file__).parents[1] / "fixtures" / "secrets_stale_parity.json").read_text("utf-8"))

VAULT_ADDR = "http://vault.test:8200"
READ_URL = f"{VAULT_ADDR}/v1/secret/data/myapp"
LOOKUP_URL = f"{VAULT_ADDR}/v1/auth/token/lookup-self"


def _outcome(error: BaseException) -> str:
    """Return ``forget`` for an error the manager treats as authoritative, ``stale`` for any other ProviderError."""
    if isinstance(error, _AUTHORITATIVE):
        return "forget"
    assert isinstance(error, ProviderError), f"{type(error).__name__} is neither authoritative nor a ProviderError"
    return "stale"


@pytest.mark.skipif(not HTTPX_AVAILABLE, reason="httpx2 not installed")
@pytest.mark.parametrize("row", FIXTURE["openbao"], ids=lambda row: f"read-{row['read']}-lookup-{row['lookup_self']}")
def test_an_openbao_read_failure_gives_scalo_rs_outcome(httpx_mock, row):
    provider = OpenBaoProvider(OpenBaoConfig(address=VAULT_ADDR, auth_method="token", token="t-1"))
    if row["read"] is None:
        httpx_mock.add_exception(httpx2.ConnectError("refused"), method="GET", url=READ_URL)
    else:
        httpx_mock.add_response(method="GET", url=READ_URL, status_code=row["read"])
    if row["read"] == 403:
        if row["lookup_self"] is None:
            httpx_mock.add_exception(httpx2.ConnectError("refused"), method="GET", url=LOOKUP_URL)
        else:
            httpx_mock.add_response(method="GET", url=LOOKUP_URL, status_code=row["lookup_self"])

    with pytest.raises(Exception) as exc:
        provider.get_sync("secret/myapp")
    assert _outcome(exc.value) == row["outcome"]


@pytest.mark.skipif(not BOTO3_AVAILABLE, reason="boto3 not installed")
@pytest.mark.parametrize("row", FIXTURE["aws"], ids=lambda row: f"{row['code']}-{row['outcome']}")
def test_an_aws_read_failure_gives_scalo_rs_outcome(monkeypatch, row):
    from botocore.exceptions import EndpointConnectionError
    from botocore.stub import Stubber

    for name, value in (("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing")):
        monkeypatch.setenv(name, value)
    provider = AWSProvider(AWSConfig(region="ap-southeast-2"))
    client = provider._get_sync_client()
    if row["code"] is None:

        def unreachable(**_kwargs):
            raise EndpointConnectionError(endpoint_url="https://secretsmanager.ap-southeast-2.amazonaws.com")

        monkeypatch.setattr(client, "get_secret_value", unreachable)
        with pytest.raises(Exception) as exc:
            provider.get_sync("app/db")
    else:
        stubber = Stubber(client)
        stubber.add_client_error(
            "get_secret_value", service_error_code=row["code"], service_message=row["message"], http_status_code=400
        )
        with stubber, pytest.raises(Exception) as exc:
            provider.get_sync("app/db")
    assert _outcome(exc.value) == row["outcome"]
