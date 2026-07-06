"""Slice 8 tests: per-request logging + /spend daily/per-model breakdowns.

Two layers, mirroring the rest of the suite:
- unit over `reqlog.py` (log/list roundtrip, daily + by_model aggregates,
  per-key scoping, empty state) against a throwaway SQLite file;
- end-to-end driving the live app against a recording mock upstream, asserting
  that every request — non-stream, stream, free, failed, fallback — writes
  exactly one correct record, and that `/spend` surfaces sane aggregates.
"""

import json
import math
from contextlib import asynccontextmanager

import httpx

from switchboard.app import create_app
from switchboard.config import Deployment, RoutingConfig
from switchboard.keys import create_key, hash_key, lookup_key
from switchboard.pricing import compute_cost
from switchboard.reqlog import RequestRecord, list_requests, log_request, spend_breakdown

MODEL = "claude-opus-4-8"  # $5/MTok in, $25/MTok out — priced, exact cost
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


def _rec(**over) -> RequestRecord:
    base = dict(
        ts="2026-07-06T12:00:00+00:00",
        key_hash="h",
        alias="smart",
        provider="deepinfra",
        model=MODEL,
        prompt_tokens=1000,
        completion_tokens=1000,
        cost_usd=COST_PER_REQUEST,
        latency_ms=5,
        status=200,
        fallback_used=False,
    )
    base.update(over)
    return RequestRecord(**base)


# --- unit: reqlog store ---


def test_log_and_list_roundtrip(tmp_path):
    db = str(tmp_path / "log.db")
    log_request(db, _rec(status=200))
    log_request(db, _rec(status=503, cost_usd=0.0, prompt_tokens=0, completion_tokens=0))
    rows = list_requests(db)
    assert len(rows) == 2
    # newest first
    assert rows[0].status == 503
    assert rows[1].status == 200
    assert rows[1].fallback_used is False
    assert math.isclose(rows[1].cost_usd, COST_PER_REQUEST)


def test_breakdown_daily_groups_by_utc_date(tmp_path):
    db = str(tmp_path / "log.db")
    log_request(db, _rec(ts="2026-07-05T23:00:00+00:00", cost_usd=0.01))
    log_request(db, _rec(ts="2026-07-06T01:00:00+00:00", cost_usd=0.02))
    log_request(db, _rec(ts="2026-07-06T09:00:00+00:00", cost_usd=0.04))
    daily = spend_breakdown(db, "h")["daily"]
    assert [d["date"] for d in daily] == ["2026-07-05", "2026-07-06"]
    assert daily[0]["requests"] == 1
    assert math.isclose(daily[0]["cost_usd"], 0.01)
    assert daily[1]["requests"] == 2
    assert math.isclose(daily[1]["cost_usd"], 0.06)
    assert daily[1]["prompt_tokens"] == 2000


def test_breakdown_by_model_sorted_by_cost(tmp_path):
    db = str(tmp_path / "log.db")
    log_request(db, _rec(model="llama3.2", cost_usd=0.0))
    log_request(db, _rec(model=MODEL, cost_usd=0.03))
    log_request(db, _rec(model=MODEL, cost_usd=0.03))
    by_model = spend_breakdown(db, "h")["by_model"]
    assert [m["model"] for m in by_model] == [MODEL, "llama3.2"]  # costliest first
    assert by_model[0]["requests"] == 2
    assert math.isclose(by_model[0]["cost_usd"], 0.06)
    assert by_model[1]["requests"] == 1
    assert by_model[1]["cost_usd"] == 0.0


def test_breakdown_scoped_to_key(tmp_path):
    db = str(tmp_path / "log.db")
    log_request(db, _rec(key_hash="mine", cost_usd=0.03))
    log_request(db, _rec(key_hash="other", cost_usd=99.0))
    assert list_requests(db, "mine") == [_rec(key_hash="mine", cost_usd=0.03)]
    bd = spend_breakdown(db, "mine")
    assert len(bd["daily"]) == 1
    assert math.isclose(bd["daily"][0]["cost_usd"], 0.03)  # the other key's spend is invisible


def test_breakdown_empty_for_unseen_key(tmp_path):
    db = str(tmp_path / "log.db")
    assert spend_breakdown(db, "nobody") == {"daily": [], "by_model": []}
    assert list_requests(db) == []


def test_null_model_reported_as_unknown(tmp_path):
    db = str(tmp_path / "log.db")
    log_request(db, _rec(provider=None, model=None, cost_usd=0.0))
    by_model = spend_breakdown(db, "h")["by_model"]
    assert by_model[0]["model"] == "unknown"


# --- end-to-end through the app ---

CONFIG = RoutingConfig(
    aliases={"smart": (Deployment("deepinfra", MODEL, "https://upstream/v1"),)}
)


@asynccontextmanager
async def gateway(db_path: str, config: RoutingConfig = CONFIG, handler=None):
    calls: list[httpx.Request] = []

    def default_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        if body.get("stream"):
            return httpx.Response(
                200, content=SSE_STREAM, headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(200, json=COMPLETION)

    chosen = handler or default_handler

    def recording(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return chosen(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(recording)) as upstream:
        app = create_app(client=upstream, db_path=db_path, config=config)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway"
        ) as client:
            yield client, calls


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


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


async def test_non_stream_logs_one_correct_record(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")
    async with gateway(db) as (client, _):
        assert (await _post(client, key)).status_code == 200
    rows = list_requests(db, hash_key(key))
    assert len(rows) == 1
    r = rows[0]
    assert r.alias == "smart"
    assert r.provider == "deepinfra"
    assert r.model == MODEL
    assert r.prompt_tokens == 1000
    assert r.completion_tokens == 1000
    assert math.isclose(r.cost_usd, COST_PER_REQUEST)
    assert r.status == 200
    assert r.fallback_used is False
    assert r.latency_ms >= 0


async def test_stream_logs_one_record_with_usage(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")
    async with gateway(db) as (client, _):
        assert (await _post(client, key, stream=True)).status_code == 200
    rows = list_requests(db, hash_key(key))
    assert len(rows) == 1
    assert rows[0].completion_tokens == 1000
    assert math.isclose(rows[0].cost_usd, COST_PER_REQUEST)
    assert rows[0].status == 200


async def test_free_model_still_logs_one_record(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")
    config = RoutingConfig(
        aliases={"smart": (Deployment("ollama", "llama3.2", "https://upstream/v1"),)}
    )
    async with gateway(db, config) as (client, _):
        assert (await _post(client, key)).status_code == 200
    rows = list_requests(db, hash_key(key))
    assert len(rows) == 1
    assert rows[0].model == "llama3.2"
    assert rows[0].cost_usd == 0.0  # priced $0, but the request is still recorded


async def test_failed_chain_logs_one_record(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")
    config = RoutingConfig(
        aliases={
            "smart": (
                Deployment("ollama", "primary-model", "http://primary/v1"),
                Deployment("ollama", "backup-model", "http://backup/v1"),
            )
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "unavailable"}})

    async with gateway(db, config, handler) as (client, calls):
        resp = await _post(client, key)
    assert resp.status_code == 503
    assert len(calls) == 2  # both tried
    rows = list_requests(db, hash_key(key))
    assert len(rows) == 1
    assert rows[0].status == 503
    assert rows[0].model == "backup-model"  # the last one tried
    assert rows[0].fallback_used is True
    assert rows[0].cost_usd == 0.0


async def test_fallback_success_logs_one_record(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")
    config = RoutingConfig(
        aliases={
            "smart": (
                Deployment("ollama", "primary-model", "http://primary/v1"),
                Deployment("deepinfra", MODEL, "http://backup/v1"),
            )
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "primary":
            return httpx.Response(500, json={"error": {"message": "boom"}})
        return httpx.Response(200, json=COMPLETION)

    async with gateway(db, config, handler) as (client, _):
        assert (await _post(client, key)).status_code == 200
    rows = list_requests(db, hash_key(key))
    assert len(rows) == 1
    assert rows[0].model == MODEL  # the fallback served
    assert rows[0].fallback_used is True
    assert rows[0].status == 200
    assert math.isclose(rows[0].cost_usd, COST_PER_REQUEST)


async def test_non_retriable_upstream_error_logs_one_record(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"message": "model not found"}})

    async with gateway(db, CONFIG, handler) as (client, calls):
        resp = await _post(client, key)
    assert resp.status_code == 404
    assert len(calls) == 1  # a caller-error 4xx is not retried
    rows = list_requests(db, hash_key(key))
    assert len(rows) == 1
    assert rows[0].status == 404
    assert rows[0].cost_usd == 0.0
    assert rows[0].fallback_used is False


# --- /spend breakdowns ---


async def test_spend_endpoint_returns_sane_breakdowns(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot", budget_usd=1.0)
    async with gateway(db) as (client, _):
        for _ in range(3):
            await _post(client, key)
        resp = await client.get("/spend", headers=bearer(key))
    assert resp.status_code == 200
    data = resp.json()

    # totals still present (slice 6)
    assert math.isclose(data["spent_usd"], 3 * COST_PER_REQUEST)

    # daily breakdown: all three requests land on one UTC day
    assert len(data["daily"]) == 1
    day = data["daily"][0]
    assert day["requests"] == 3
    assert math.isclose(day["cost_usd"], 3 * COST_PER_REQUEST)
    assert day["prompt_tokens"] == 3000

    # per-model breakdown reconciles with the running total
    assert len(data["by_model"]) == 1
    model = data["by_model"][0]
    assert model["model"] == MODEL
    assert model["requests"] == 3
    assert math.isclose(model["cost_usd"], data["spent_usd"])


async def test_spend_breakdown_is_per_key(tmp_path):
    db = str(tmp_path / "keys.db")
    mine = create_key(db, "mine")
    other = create_key(db, "other")
    async with gateway(db) as (client, _):
        await _post(client, mine)
        await _post(client, other)
        await _post(client, other)
        resp = await client.get("/spend", headers=bearer(mine))
    data = resp.json()
    # `mine` sees only its own single request, not `other`'s two.
    assert data["by_model"][0]["requests"] == 1
    assert math.isclose(lookup_key(db, hash_key(mine)).spent_usd, COST_PER_REQUEST)
