"""Public-launch-prep hardening: response security headers and a request body
size cap (an unbounded JSON body is a cheap memory-exhaustion vector on the
single-instance box).
"""

from contextlib import asynccontextmanager

import httpx

from switchboard.app import MAX_BODY_BYTES, create_app
from switchboard.config import Deployment, RoutingConfig
from switchboard.keys import create_key

BODY = {"model": "fast", "messages": [{"role": "user", "content": "hi"}]}
COMPLETION = {"id": "chatcmpl-1", "object": "chat.completion", "choices": []}
CONFIG = RoutingConfig(
    aliases={"fast": (Deployment("ollama", "llama3.2", "http://upstream/v1"),)}
)


@asynccontextmanager
async def gateway(db_path: str):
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


async def test_response_carries_security_headers(tmp_path):
    db = str(tmp_path / "keys.db")
    plaintext = create_key(db, "bot")
    async with gateway(db) as (client, _calls):
        resp = await client.post("/v1/chat/completions", json=BODY, headers=bearer(plaintext))
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "private, no-store"
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["referrer-policy"] == "no-referrer"


async def test_security_headers_present_on_error_responses_too(tmp_path):
    async with gateway(str(tmp_path / "keys.db")) as (client, _calls):
        resp = await client.post("/v1/chat/completions", json=BODY)
        assert resp.status_code == 401
        assert resp.headers["cache-control"] == "private, no-store"


async def test_oversized_body_is_rejected_before_reaching_upstream(tmp_path):
    db = str(tmp_path / "keys.db")
    plaintext = create_key(db, "bot")
    async with gateway(db) as (client, calls):
        oversized = b"x" * (MAX_BODY_BYTES + 1)
        resp = await client.post(
            "/v1/chat/completions",
            content=oversized,
            headers={**bearer(plaintext), "Content-Type": "application/json"},
        )
        assert resp.status_code == 413
        assert resp.json()["error"]["type"] == "invalid_request_error"
        assert calls == []


async def test_body_within_limit_is_not_rejected(tmp_path):
    db = str(tmp_path / "keys.db")
    plaintext = create_key(db, "bot")
    async with gateway(db) as (client, calls):
        resp = await client.post("/v1/chat/completions", json=BODY, headers=bearer(plaintext))
        assert resp.status_code == 200
        assert len(calls) == 1
