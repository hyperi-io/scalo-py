# Project:   scalo
# File:      tests/unit/api/test_body_limits.py
# Purpose:   RequestBodyCapMiddleware refuses an oversized body with a 413 naming its setting
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""The request body cap: the app's limit, a route's own limit, and the 413 a client gets."""

import pytest
from fastapi import FastAPI, Request
from pydantic import BaseModel
from starlette.testclient import TestClient

from scalo import _env_compat
from scalo.api import RequestBodyCapMiddleware, body_limit, install_problem_handlers


class Item(BaseModel):
    text: str


@pytest.fixture
def limit():
    return {"app": 100}


@pytest.fixture
def client(limit, monkeypatch):
    monkeypatch.setattr(_env_compat, "_prefix_override", "MYAPP")
    app = FastAPI()
    install_problem_handlers(app)
    app.add_middleware(RequestBodyCapMiddleware, max_bytes=lambda: limit["app"])

    @app.post("/items")
    async def create(item: Item) -> dict[str, int]:
        return {"length": len(item.text)}

    @app.put("/uploads")
    @body_limit(1_000, setting="uploads.max_bytes")
    async def upload(request: Request) -> dict[str, int]:
        return {"length": len(await request.body())}

    @app.get("/items")
    async def listing() -> dict[str, str]:
        return {"ok": "yes"}

    return TestClient(app)


def _chunks(size: int):
    yield b'{"text":"'
    yield b"x" * size
    yield b'"}'


def test_a_body_under_the_limit_reaches_the_route_whole(client):
    assert client.post("/items", json={"text": "x" * 50}).json() == {"length": 50}


@pytest.mark.parametrize(
    "send",
    [
        pytest.param({"json": {"text": "x" * 500}}, id="declared-length"),
        pytest.param({"content": _chunks(500), "headers": {"content-type": "application/json"}}, id="chunked"),
    ],
)
def test_an_oversized_body_gets_a_413_naming_its_setting(client, send):
    response = client.post("/items", **send)
    assert response.status_code == 413
    assert response.headers["content-type"] == "application/problem+json"
    problem = response.json()
    assert (problem["code"], problem["setting"], problem["limit"]) == (
        "payload_too_large",
        "api.max_request_body_bytes",
        100,
    )
    assert "MYAPP_API__MAX_REQUEST_BODY_BYTES" in problem["detail"]


def test_with_no_env_prefix_the_413_names_no_env_var(client, monkeypatch):
    monkeypatch.setattr(_env_compat, "_prefix_override", "")
    detail = client.post("/items", content=b"x" * 500).json()["detail"]
    assert "Raise api.max_request_body_bytes to accept" in detail
    assert "__" not in detail


@pytest.mark.parametrize(("size", "status"), [(900, 200), (1_100, 413)])
def test_a_route_with_its_own_limit_takes_that_limit(client, size, status):
    response = client.put("/uploads", content=b"x" * size)
    assert response.status_code == status
    if status == 413:
        assert response.json()["setting"] == "uploads.max_bytes"


def test_a_limit_function_is_read_on_every_request(client, limit):
    assert client.post("/items", json={"text": "x" * 150}).status_code == 413
    limit["app"] = 1_000
    assert client.post("/items", json={"text": "x" * 150}).json() == {"length": 150}


def test_a_read_passes_untouched(client):
    assert client.get("/items").json() == {"ok": "yes"}


@pytest.mark.parametrize("header", ["abc", "-5", "1e3", ""])
def test_a_malformed_content_length_falls_back_to_counting(client, header):
    response = client.post(
        "/items",
        content=b'{"text":"' + b"x" * 500 + b'"}',
        headers={"content-type": "application/json", "content-length": header},
    )
    assert response.status_code == 413
