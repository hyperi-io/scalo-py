#  Project:   scalo
#  File:      tests/unit/test_secrets_openbao_login_unreachable.py
#  Purpose:   An unreachable OpenBao fails login as ProviderError, never AuthenticationError
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""An unreachable OpenBao fails login as ProviderError, never AuthenticationError."""

import os
from pathlib import Path

import pytest

from scalo.secrets.exceptions import AuthenticationError, ProviderError
from scalo.secrets.providers.openbao import HTTPX_AVAILABLE, OpenBaoProvider
from scalo.secrets.types import OpenBaoConfig

pytestmark = pytest.mark.skipif(not HTTPX_AVAILABLE, reason="httpx2 not installed")

httpx2 = pytest.importorskip("httpx2")


def _config(tmp_path: Path, auth_method: str, port: int) -> OpenBaoConfig:
    token_path = tmp_path / "sa-token"
    token_path.write_text("service-account-jwt", encoding="utf-8")
    return OpenBaoConfig(
        address=f"http://127.0.0.1:{port}",
        auth_method=auth_method,
        role_id="role",
        secret_id="secret",
        role="app",
        token_path=str(token_path),
        timeout_secs=2,
    )


@pytest.mark.parametrize("auth_method", ["approle", "kubernetes"])
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
async def test_unreachable_store_is_a_provider_error_chained_to_the_transport_error(
    tmp_path, closed_port, auth_method, use_async
):
    provider = OpenBaoProvider(_config(tmp_path, auth_method, closed_port))

    with pytest.raises(ProviderError) as caught:
        if use_async:
            await provider._authenticate_async()
        else:
            provider._authenticate_sync()

    assert not isinstance(caught.value, AuthenticationError)
    assert isinstance(caught.value.__cause__, httpx2.TransportError)
    await provider.close()


@pytest.mark.parametrize(
    ("made", "says"),
    [
        (lambda _path: None, "token not found"),
        (lambda path: path.mkdir(), "cannot read "),
        (lambda path: path.write_bytes(b"\xff"), "service account token|decode"),
        (lambda path: path.write_bytes(b"jwt\nnext"), "service account token"),
        pytest.param(
            lambda path: path.touch(mode=0),
            "cannot read ",
            marks=pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads any file"),
        ),
    ],
    ids=["missing", "directory", "not-utf-8", "two-lines", "denied"],
)
def test_a_service_account_token_that_cannot_be_read_is_an_authentication_error(tmp_path, closed_port, made, says):
    """Any other error would skip the manager's cached value."""
    config = _config(tmp_path, "kubernetes", closed_port)
    Path(config.token_path).unlink()
    made(Path(config.token_path))
    with pytest.raises(AuthenticationError, match=says):
        OpenBaoProvider(config).get_sync("app")
