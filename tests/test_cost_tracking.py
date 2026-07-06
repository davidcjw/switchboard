"""Slice 6 end-to-end tests: cost accrual, budgets (429), rpm (429), /spend.

Drives the live app against a recording mock upstream (in-process ASGI), the
same pattern as test_auth / test_openai_compatible. A deployment is priced by
its real model name, so these route to a `claude-opus-4-8`-priced deployment
(via the generic OpenAI-compatible path) to get a meaningful, exact cost:
$5/MTok in + $25/MTok out.
"""

import json
import math
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

import httpx

from switchboard.app import create_app
from switchboard.config import Deployment, RoutingConfig
from switchboard.keys import create_key, hash_key, lookup_key, record_spend
from switchboard.pricing import compute_cost

MODEL = "claude-opus-4-8"  # $5/MTok in, $25/MTok out
USAGE = {"prompt_tokens": 1000, "completion_tokens": 1000}
COST_PER_REQUEST = compute_cost(MODEL, USAGE)  # $0.03

COMPLETION = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "model": MODEL,
    "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}
    ],
    "usage": {**USAGE, "total_tokens": 2000},
}

SSE_STREAM = (
    b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
    b'data: {"choices":[],'
    b'"usage":{"prompt_tokens":1000,"completion_tokens":1000,"total_tokens":2000}}\n\n'
    b"data: [DONE]\n\n"
)

CONFIG = RoutingConfig(
    aliases={"smart": (Deployment("deepinfra", MODEL, "https://upstream/v1"),)}
)


@asynccontextmanager
async def gateway(db_path: str):
    """Yields (client, upstream_calls). The upstream streams a usage-bearing
    SSE when asked to stream, else returns the JSON completion."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        body = json.loads(request.read())
        if body.get("stream"):
            return httpx.Response(
                200, content=SSE_STREAM, headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(200, json=COMPLETION)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as upstream:
        app = create_app(client=upstream, db_path=db_path, config=CONFIG)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway"
        ) as client:
            yield client, calls


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _spent(db_path: str, key_hash: str) -> float:
    return lookup_key(db_path, key_hash).spent_usd


async def _post(client, key, *, stream=False):
    body = {"model": "smart", "messages": [{"role": "user", "content": "hi"}], "stream": stream}
    if not stream:
        return await client.post("/v1/chat/completions", json=body, headers=bearer(key))
    async with client.stream(
        "POST", "/v1/chat/completions", json=body, headers=bearer(key)
    ) as resp:
        async for _ in resp.aiter_bytes():
            pass
        return resp


# --- cost accrual ---


async def test_non_stream_records_cost(tmp_path):

    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")
    async with gateway(db) as (client, _):
        resp = await _post(client, key)
        assert resp.status_code == 200
    assert math.isclose(_spent(db, hash_key(key)), COST_PER_REQUEST)


async def test_stream_records_cost_from_final_chunk(tmp_path):

    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")
    async with gateway(db) as (client, _):
        resp = await _post(client, key, stream=True)
        assert resp.status_code == 200
    assert math.isclose(_spent(db, hash_key(key)), COST_PER_REQUEST)


async def test_spend_matches_sum_of_requests(tmp_path):

    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")
    async with gateway(db) as (client, _):
        for _ in range(3):
            await _post(client, key)
    assert math.isclose(_spent(db, hash_key(key)), 3 * COST_PER_REQUEST)


async def test_free_model_records_nothing(tmp_path):

    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")
    config = RoutingConfig(
        aliases={"smart": (Deployment("ollama", "llama3.2", "https://upstream/v1"),)}
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=COMPLETION)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as upstream:
        app = create_app(client=upstream, db_path=db, config=config)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway"
        ) as client:
            await _post(client, key)
    assert _spent(db, hash_key(key)) == 0.0


# --- budget enforcement (429) ---


async def test_budget_exhaustion_returns_429(tmp_path):
    # $0.01 budget, each request costs $0.03 → first passes, second is refused.
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot", budget_usd=0.01)
    async with gateway(db) as (client, calls):
        first = await _post(client, key)
        assert first.status_code == 200
        second = await _post(client, key)
        assert second.status_code == 429
        assert second.json()["error"]["code"] == "budget_exceeded"
        # The refused request never reached the upstream.
        assert len(calls) == 1


async def test_unbudgeted_key_never_blocks_on_spend(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")  # no budget
    async with gateway(db) as (client, _):
        for _ in range(3):
            resp = await _post(client, key)
            assert resp.status_code == 200


# --- rate limiting (429) ---


async def test_rpm_limit_enforced(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot", rpm_limit=2)
    async with gateway(db) as (client, calls):
        assert (await _post(client, key)).status_code == 200
        assert (await _post(client, key)).status_code == 200
        third = await _post(client, key)
        assert third.status_code == 429
        assert third.json()["error"]["code"] == "rate_limit_exceeded"
        assert len(calls) == 2  # the rate-limited request never hit the upstream


# --- GET /spend ---


async def test_spend_endpoint_reports_budget_and_remaining(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot", budget_usd=1.0, rpm_limit=60)
    async with gateway(db) as (client, _):
        await _post(client, key)
        resp = await client.get("/spend", headers=bearer(key))
    assert resp.status_code == 200
    data = resp.json()
    assert data["name"] == "bot"
    assert math.isclose(data["spent_usd"], COST_PER_REQUEST)
    assert data["budget_usd"] == 1.0
    assert math.isclose(data["remaining_usd"], 1.0 - COST_PER_REQUEST)
    assert data["rpm_limit"] == 60


async def test_spend_endpoint_requires_auth(tmp_path):
    db = str(tmp_path / "keys.db")
    create_key(db, "bot")
    async with gateway(db) as (client, _):
        resp = await client.get("/spend")
    assert resp.status_code == 401


async def test_spend_endpoint_zero_state_for_new_key(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")  # no budget
    async with gateway(db) as (client, _):
        resp = await client.get("/spend", headers=bearer(key))
    data = resp.json()
    assert data["spent_usd"] == 0.0
    assert data["budget_usd"] is None
    assert data["remaining_usd"] is None


# --- atomic increments under concurrency ---


def test_concurrent_spend_increments_are_atomic(tmp_path):

    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")
    key_hash = hash_key(key)

    increments = 100
    amount = 0.01
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(lambda _: record_spend(db, key_hash, amount), range(increments)))

    # No lost updates: every concurrent increment lands.
    assert math.isclose(_spent(db, key_hash), increments * amount)
