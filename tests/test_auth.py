"""Slice 2 tests: Bearer auth on /v1 routes, fail-closed on key-store errors.

In-process ASGI transport is enough here (no streaming-buffer concerns); the
mock upstream records requests so tests can assert a rejected request never
reaches it.
"""

from contextlib import asynccontextmanager

import httpx

from switchboard.app import create_app
from switchboard.config import Deployment, RoutingConfig
from switchboard.keys import create_key, revoke_key

BODY = {"model": "fast", "messages": [{"role": "user", "content": "hi"}]}
COMPLETION = {"id": "chatcmpl-1", "object": "chat.completion", "choices": []}
CONFIG = RoutingConfig(
    aliases={"fast": (Deployment("ollama", "llama3.2", "http://upstream/v1"),)}
)


@asynccontextmanager
async def auth_gateway(db_path: str):
    """Gateway wired to a recording mock upstream; yields (client, upstream_calls)."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=COMPLETION)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as upstream:
        app = create_app(client=upstream, db_path=db_path, config=CONFIG)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway"
        ) as client:
            yield client, calls


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def test_missing_key_is_401(tmp_path):
    async with auth_gateway(str(tmp_path / "keys.db")) as (client, calls):
        resp = await client.post("/v1/chat/completions", json=BODY)
        assert resp.status_code == 401
        assert resp.json()["error"]["type"] == "authentication_error"
        assert resp.headers["www-authenticate"] == "Bearer"
        assert calls == []


async def test_wrong_scheme_is_401(tmp_path):
    async with auth_gateway(str(tmp_path / "keys.db")) as (client, calls):
        resp = await client.post(
            "/v1/chat/completions", json=BODY, headers={"Authorization": "Basic abc"}
        )
        assert resp.status_code == 401
        assert calls == []


async def test_invalid_key_is_401(tmp_path):
    db = str(tmp_path / "keys.db")
    create_key(db, "bot")
    async with auth_gateway(db) as (client, calls):
        resp = await client.post("/v1/chat/completions", json=BODY, headers=bearer("sb-wrong"))
        assert resp.status_code == 401
        assert calls == []


async def test_revoked_key_is_401(tmp_path):
    db = str(tmp_path / "keys.db")
    plaintext = create_key(db, "bot")
    revoke_key(db, "bot")
    async with auth_gateway(db) as (client, calls):
        resp = await client.post("/v1/chat/completions", json=BODY, headers=bearer(plaintext))
        assert resp.status_code == 401
        assert calls == []


async def test_valid_key_passes_through(tmp_path):
    db = str(tmp_path / "keys.db")
    plaintext = create_key(db, "bot")
    async with auth_gateway(db) as (client, calls):
        resp = await client.post("/v1/chat/completions", json=BODY, headers=bearer(plaintext))
        assert resp.status_code == 200
        assert resp.json() == COMPLETION
        assert len(calls) == 1


async def test_virtual_key_never_forwarded_upstream(tmp_path):
    db = str(tmp_path / "keys.db")
    plaintext = create_key(db, "bot")
    async with auth_gateway(db) as (client, calls):
        await client.post("/v1/chat/completions", json=BODY, headers=bearer(plaintext))
        assert "authorization" not in calls[0].headers


async def test_missing_db_file_fails_closed_as_401(tmp_path):
    # An absent DB is created empty on lookup: no key can match → 401, not a pass.
    async with auth_gateway(str(tmp_path / "never-created.db")) as (client, calls):
        resp = await client.post("/v1/chat/completions", json=BODY, headers=bearer("sb-x"))
        assert resp.status_code == 401
        assert calls == []


async def test_broken_key_store_fails_closed_as_503(tmp_path):
    # A corrupt DB makes the lookup raise; the request must be refused, not proxied.
    corrupt = tmp_path / "keys.db"
    corrupt.write_bytes(b"this is not a sqlite database at all")
    async with auth_gateway(str(corrupt)) as (client, calls):
        resp = await client.post("/v1/chat/completions", json=BODY, headers=bearer("sb-x"))
        assert resp.status_code == 503
        assert resp.json()["error"]["type"] == "auth_unavailable_error"
        assert calls == []
