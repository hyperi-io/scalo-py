# Project:   scalo
# File:      tests/unit/test_http_kubernetes.py
# Purpose:   in_cluster_client, api_server_url and the service account token read
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""The in-cluster Kubernetes client: when there is one, its URL, and a token read on every request."""

import httpx2
import pytest

from scalo.http.kubernetes import (
    ServiceAccountTokenError,
    api_server_url,
    in_cluster_client,
    read_service_account_token,
)


@pytest.fixture
def account(tmp_path):
    (tmp_path / "token").write_text("first.token\n", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    ("configured", "env", "url"),
    [
        pytest.param("https://k8s.example:6443/", {}, "https://k8s.example:6443", id="configured"),
        pytest.param(
            None,
            {"KUBERNETES_SERVICE_HOST": "10.0.0.1", "KUBERNETES_SERVICE_PORT": "443"},
            "https://10.0.0.1:443",
            id="pod",
        ),
        pytest.param(
            None,
            {"KUBERNETES_SERVICE_HOST": "fd00::1", "KUBERNETES_SERVICE_PORT": "443"},
            "https://[fd00::1]:443",
            id="ipv6",
        ),
        pytest.param(None, {"KUBERNETES_SERVICE_HOST": "10.0.0.1"}, None, id="no-port"),
        pytest.param(None, {}, None, id="off-cluster"),
    ],
)
def test_api_server_url(monkeypatch, configured, env, url):
    for name in ("KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert api_server_url(configured) == url


@pytest.mark.parametrize(
    ("content", "error"),
    [
        pytest.param(None, "not readable", id="missing"),
        pytest.param("   \n", "is empty", id="empty"),
        pytest.param("bad token\x00", "characters a bearer token cannot", id="control-char"),
        pytest.param(b"\xff\xfe", "not UTF-8", id="not-utf8"),
    ],
)
def test_a_bad_token_file_is_refused_without_its_content(tmp_path, content, error):
    path = tmp_path / "token"
    if isinstance(content, bytes):
        path.write_bytes(content)
    elif content is not None:
        path.write_text(content, encoding="utf-8")
    with pytest.raises(ServiceAccountTokenError, match=error) as raised:
        read_service_account_token(path)
    assert "bad token" not in str(raised.value)


@pytest.mark.parametrize("missing", ["host", "token"])
def test_no_client_off_a_cluster_or_without_a_token(monkeypatch, tmp_path, missing):
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT", "443")
    if missing == "host":
        monkeypatch.delenv("KUBERNETES_SERVICE_HOST")
    else:
        (tmp_path / "unrelated").write_text("x", encoding="utf-8")
    assert in_cluster_client(service_account=tmp_path) is None


def test_the_token_is_read_fresh_for_each_request(account):
    seen: list[str] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.headers["Authorization"])
        return httpx2.Response(200, json={"kind": "Status"})

    client = in_cluster_client(
        api_server="https://k8s.example:6443",
        service_account=account,
        headers={"Content-Type": "application/merge-patch+json"},
        transport=httpx2.MockTransport(answer),
    )
    assert client is not None
    with client:
        assert client.get("/api/v1/namespaces").json() == {"kind": "Status"}
        (account / "token").write_text("rotated.token", encoding="utf-8")
        request = client.build_request("PATCH", "/apis/x", json={})
        assert request.headers["Content-Type"] == "application/merge-patch+json"
        client.send(request)
    assert seen == ["Bearer first.token", "Bearer rotated.token"]
