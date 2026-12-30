#  Project:   scalo
#  File:      examples/plug-in/tests/test_consul_kv.py
#  Purpose:   Tests for the plug-in example
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Tests for the Consul KV provider against a local stub of Consul's API."""

import asyncio
import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from scalo.plugins import check
from scalo.secrets import (
    ProviderError,
    SecretNotFoundError,
    SecretPermissionError,
    SecretsManager,
    SourceConfig,
)

from consul_app import ConsulApp
from consul_app.consul_kv import ConsulKV

PROJECT = Path(__file__).resolve().parent.parent
TOKEN = "made-up-token"  # noqa: S105
OTHER_TOKEN = "made-up-other-token"  # noqa: S105
STORE = {
    ("dc1", "prod/db"): b'{"password": "made-up-dc1-password"}',
    ("mel", "prod/db"): b'{"password": "made-up-mel-password"}',
    ("dc1", "prod/note"): b"made-up note",
    ("mel", "prod/mel-only"): b'{"password": "made-up-mel-only-password"}',
    ("dc1", "odd/100% a#b?c"): b"made-up odd value",
    ("dc1", "odd/a%2Fb"): b"made-up escaped value",
    ("dc1", "odd/a/b"): b"made-up other value",
}
# What a developer's shell may hold that would change a run
SETTINGS = (
    *("CONSUL_APP_", "SECRETS_", "DYNACONF_", "METRICS_", "LOG_", "OTEL_"),
    *("CLI_CONFIG", "DB_PASSWORD", "COLUMNS", "FORCE_COLOR"),
)


class Consul(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        query = parse_qs(url.query, keep_blank_values=True)
        path = unquote(url.path.removeprefix("/v1/kv/"))
        datacentre = query.get("dc", ["dc1"])[0]
        allowed = self.headers["X-Consul-Token"] in (TOKEN, OTHER_TOKEN)
        if not allowed or path == "prod/denied":
            self.answer(403, b"Permission denied")
        elif path == "prod/cut-short":
            self.answer(403, b"Permission denied", declared=5000)
        elif path == "prod/busy":
            self.answer(429, b"rate limit")
        elif path == "prod/broken":
            self.answer(500, b"rpc error")
        elif "raw" not in query or (datacentre, path) not in STORE:
            self.answer(404, b"")
        else:
            self.answer(200, STORE[datacentre, path])

    def answer(self, status, body, declared=None):
        self.send_response(status)
        self.send_header("Content-Length", str(declared or len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


class Server(ThreadingHTTPServer):
    # The check reads 20 times at once, past the default backlog of 5
    request_queue_size = 64


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in [name for name in os.environ if name.startswith(SETTINGS)]:
        monkeypatch.delenv(name)
    # Blank turns the OTLP push off, and unset dials localhost
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")


@pytest.fixture(scope="module")
def address():
    server = Server(("127.0.0.1", 0), Consul)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def consul(address):
    provider = ConsulKV(address, TOKEN)
    yield provider
    asyncio.run(provider.close())
    with pytest.raises(RuntimeError, match="closed"):
        provider.get_sync("prod/db")


@pytest.mark.parametrize(
    ("path", "key", "dc", "expected"),
    [
        ("prod/note", None, None, b"made-up note"),
        ("prod/db", "password", None, b"made-up-dc1-password"),
        ("prod/db", "password", "mel", b"made-up-mel-password"),
        ("odd/100% a#b?c", None, None, b"made-up odd value"),
        ("odd/a%2Fb", None, None, b"made-up escaped value"),
    ],
)
def test_reads_a_value(consul, path, key, dc, expected):
    assert consul.get_sync(path, key, dc=dc).data == expected


@pytest.mark.parametrize(
    ("path", "key", "error"),
    [
        ("prod/absent", None, SecretNotFoundError),
        ("prod/../prod/db", None, SecretNotFoundError),
        ("prod/db", "absent", SecretNotFoundError),
        ("prod/denied", None, SecretPermissionError),
        ("prod/cut-short", None, SecretPermissionError),
        ("prod/./db", None, SecretNotFoundError),
        ("prod/broken", None, ProviderError),
        ("prod/busy", None, ProviderError),
        # Not JSON, so it has no fields
        ("prod/note", "password", ProviderError),
    ],
)
def test_raises_on_a_refusal(consul, path, key, error):
    with pytest.raises(error) as raised:
        consul.get_sync(path, key)
    assert type(raised.value) is error
    assert "made-up" not in str(raised.value)


def test_raises_when_nothing_answers():
    with socket.socket() as bound:
        # Bound and not listening, so it refuses every connection
        bound.bind(("127.0.0.1", 0))
        provider = ConsulKV(f"http://127.0.0.1:{bound.getsockname()[1]}", TOKEN)
        with pytest.raises(ProviderError, match="no answer"):
            provider.get_sync("prod/db")
    asyncio.run(provider.close())


def test_a_proxy_is_never_sent_the_token(address, monkeypatch):
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    provider = ConsulKV(address, TOKEN)
    assert provider.get_sync("prod/note").data == b"made-up note"
    asyncio.run(provider.close())


def test_two_servers_or_logins_never_share_a_cached_secret():
    configs = [("http://a", TOKEN), ("http://b", TOKEN), ("http://a", OTHER_TOKEN)]
    identities = {
        ConsulKV(*config).cache_identity(b"salt") for config in configs * 2
    }
    assert len(identities) == 3
    assert "made-up" not in str(identities)


def test_each_source_picks_its_datacentre(address):
    sources = {
        dc: {"provider": "consul_kv", "path": "prod/db", "key": "password", "dc": dc}
        for dc in ("dc1", "mel")
    }
    secrets = SecretsManager.from_config(
        {
            "consul_kv": {"address": address, "token": TOKEN},
            "sources": sources,
        },
        plugins=ConsulApp().plugins(),
    )
    assert secrets.get_string_sync("dc1") == "made-up-dc1-password"
    assert secrets.get_string_sync("mel") == "made-up-mel-password"
    asyncio.run(secrets.close())


@pytest.mark.parametrize(
    ("path", "options"),
    [("prod/db", {}), ("prod/mel-only", {"dc": "mel"})],
)
def test_check_from_code(address, path, options):
    examples = [
        SourceConfig("consul_kv", path=path, key="password", options=options),
    ]
    results = check.secrets(
        ConsulKV(address, TOKEN), examples, other=ConsulKV(address, OTHER_TOKEN)
    )
    assert [str(result) for result in results if result.outcome != "ok"] == []


@pytest.mark.parametrize(
    ("arguments", "printed"),
    [
        # The rule for two configs needs a second one, as test_check_from_code has
        (["plugins", "check"], "8 checks passed, 1 skipped"),
        (["run"], f'"length":{len("made-up-dc1-password")}'),
    ],
)
def test_command_line(address, tmp_path, arguments, printed):
    env = os.environ | {
        # Keeps the developer's ~/.env out of the run
        "HOME": str(tmp_path),
        # `run` serves metrics on a fixed port unless told otherwise
        "METRICS_ADDR": "127.0.0.1:0",
        "LOG_FORMAT": "json",
        "COLUMNS": "200",
        "CONSUL_APP_SECRETS__CONSUL_KV__ADDRESS": address,
        "CONSUL_APP_SECRETS__CONSUL_KV__TOKEN": TOKEN,
    }
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", "from consul_app import main; main()", *arguments],
        cwd=PROJECT,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    output = done.stdout + done.stderr
    assert done.returncode == 0, output
    assert printed in output
    assert "made-up" not in output
