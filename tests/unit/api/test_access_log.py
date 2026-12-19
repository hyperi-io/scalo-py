# Project:   scalo
# File:      tests/unit/api/test_access_log.py
# Purpose:   AccessLogMiddleware writes one line per request with the route template, never the path
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""The access line: route template, status, skip paths, and a handler that raises."""

from collections.abc import Mapping
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI
from loguru import logger
from starlette.testclient import TestClient

from scalo.api import ACCESS_LINE, AccessLogMiddleware


@pytest.fixture
def lines():
    records: list[Mapping[str, Any]] = []
    sink = logger.add(lambda message: records.append(message.record), level="INFO")
    yield records
    logger.remove(sink)


@pytest.fixture
def client():
    app = FastAPI()
    app.add_middleware(AccessLogMiddleware)
    accounts = APIRouter(prefix="/auth")

    @accounts.get("/accounts/{username}")
    async def account(username: str) -> dict[str, str]:
        return {"user": username}

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("handler failed")

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"ok": "yes"}

    app.include_router(accounts, prefix="/api/v1")
    return TestClient(app, raise_server_exceptions=False)


def _access(records):
    return [record["extra"] for record in records if record["message"] == ACCESS_LINE]


@pytest.mark.parametrize(
    ("path", "route", "status"),
    [
        pytest.param("/api/v1/auth/accounts/alice", "/api/v1/auth/accounts/{username}", 200, id="template-not-value"),
        pytest.param("/no/such/route", "__unmatched__", 404, id="unmatched"),
        pytest.param("/boom", "/boom", 500, id="handler-raises"),
    ],
)
def test_one_line_per_request_names_the_route_template(client, lines, path, route, status):
    client.get(path)
    (line,) = _access(lines)
    assert (line["method"], line["route"], line["status"]) == ("GET", route, status)
    assert "alice" not in str(line)
    assert line["duration_ms"] >= 0


def test_a_skip_path_writes_no_line(client, lines):
    client.get("/healthz")
    assert _access(lines) == []
