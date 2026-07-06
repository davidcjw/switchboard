"""Slice 7 tests: fallback chains + retries.

An alias resolves to an ordered deployment chain; on a retriable upstream
failure (429/5xx/timeout) the router advances to the next deployment and logs
both the failure and which deployment ultimately served. Non-retriable
outcomes (a success, or a 4xx the caller caused) are returned immediately.

Drives the live app against an in-process ASGI transport with a MockTransport
upstream that routes by host so each deployment can be made to succeed or fail
independently — the same recording-mock pattern as test_routing / test_cost_tracking.
"""

import logging
from contextlib import asynccontextmanager

import httpx

from switchboard.app import create_app
from switchboard.config import Deployment, RoutingConfig
from switchboard.keys import create_key

COMPLETION = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "model": "llama3.2",
    "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}

SSE_STREAM = (
    b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
    b"data: [DONE]\n\n"
)


def ollama_deepinfra_chain(monkeypatch) -> RoutingConfig:
    """`smart` → primary self-hosted Ollama, fallback hosted DeepInfra."""
    monkeypatch.setenv("DEEPINFRA_API_KEY", "di-real")
    return RoutingConfig(
        aliases={
            "smart": (
                Deployment("ollama", "llama3.2", "http://ollama/v1"),
                Deployment(
                    "deepinfra",
                    "meta-llama/Meta-Llama-3.1-8B-Instruct",
                    "http://deepinfra/v1",
                    "DEEPINFRA_API_KEY",
                ),
            )
        }
    )


def two_ollama_chain() -> RoutingConfig:
    """`smart` → two keyless Ollama deployments (primary + fallback)."""
    return RoutingConfig(
        aliases={
            "smart": (
                Deployment("ollama", "primary-model", "http://primary/v1"),
                Deployment("ollama", "backup-model", "http://backup/v1"),
            )
        }
    )


@asynccontextmanager
async def gateway(db_path: str, config: RoutingConfig, handler):
    """Yields (client, upstream_calls). `handler(request) -> httpx.Response`
    decides each upstream's behavior (route on `request.url.host`)."""
    calls: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(recording)) as upstream:
        app = create_app(client=upstream, db_path=db_path, config=config)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway"
        ) as client:
            yield client, calls


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def post(client, key, *, stream=False):
    return await client.post(
        "/v1/chat/completions",
        json={"model": "smart", "messages": [{"role": "user", "content": "hi"}], "stream": stream},
        headers=bearer(key),
    )


# --- the headline case: self-hosted lane down, hosted fallback serves ---


async def test_ollama_down_deepinfra_fallback_serves(tmp_path, monkeypatch):
    """With Ollama stopped (connection refused), an alias whose fallback is
    DeepInfra still serves — the slice's success criterion."""
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")
    config = ollama_deepinfra_chain(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "ollama":
            raise httpx.ConnectError("Connection refused")
        return httpx.Response(200, json=COMPLETION)

    async with gateway(db, config, handler) as (client, calls):
        resp = await post(client, key)

    assert resp.status_code == 200
    assert resp.json() == COMPLETION
    # Ollama tried first, then the DeepInfra fallback — with its real key injected.
    assert [r.url.host for r in calls] == ["ollama", "deepinfra"]
    assert calls[1].headers["authorization"] == "Bearer di-real"


async def test_fallback_and_failure_are_logged(tmp_path, monkeypatch, caplog):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")
    config = ollama_deepinfra_chain(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "ollama":
            raise httpx.ConnectError("Connection refused")
        return httpx.Response(200, json=COMPLETION)

    with caplog.at_level(logging.INFO, logger="switchboard.app"):
        async with gateway(db, config, handler) as (client, calls):
            resp = await post(client, key)

    assert resp.status_code == 200
    text = caplog.text
    # The failed primary is visible as a warning...
    assert any(r.levelno == logging.WARNING and "failed" in r.message for r in caplog.records)
    assert "ollama" in text
    # ...and the deployment that served after fallback is recorded.
    assert any(
        r.levelno == logging.INFO and "served by fallback" in r.message for r in caplog.records
    )
    assert "deepinfra" in text


# --- retriable statuses trigger fallback ---


async def test_falls_back_on_5xx(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "primary":
            return httpx.Response(500, json={"error": {"message": "boom"}})
        return httpx.Response(200, json=COMPLETION)

    async with gateway(db, two_ollama_chain(), handler) as (client, calls):
        resp = await post(client, key)

    assert resp.status_code == 200
    assert [r.url.host for r in calls] == ["primary", "backup"]


async def test_falls_back_on_429(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "primary":
            return httpx.Response(429, json={"error": {"message": "slow down"}})
        return httpx.Response(200, json=COMPLETION)

    async with gateway(db, two_ollama_chain(), handler) as (client, calls):
        resp = await post(client, key)

    assert resp.status_code == 200
    assert len(calls) == 2


# --- non-retriable and terminal behavior ---


async def test_client_error_is_not_retried(tmp_path):
    """A 4xx the caller caused (here 404) is returned as-is — the fallback is
    not attempted, and its body passes through unchanged."""
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "primary":
            return httpx.Response(404, json={"error": {"message": "model not found"}})
        return httpx.Response(200, json=COMPLETION)

    async with gateway(db, two_ollama_chain(), handler) as (client, calls):
        resp = await post(client, key)

    assert resp.status_code == 404
    assert resp.json()["error"]["message"] == "model not found"
    assert [r.url.host for r in calls] == ["primary"]  # no fallback


async def test_no_fallback_when_primary_succeeds(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=COMPLETION)

    async with gateway(db, two_ollama_chain(), handler) as (client, calls):
        resp = await post(client, key)

    assert resp.status_code == 200
    assert [r.url.host for r in calls] == ["primary"]  # fallback untouched


async def test_all_deployments_fail_returns_last_error(tmp_path):
    """An exhausted chain returns the last real upstream error, not a synthetic
    one, and every deployment was attempted."""
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "unavailable"}})

    async with gateway(db, two_ollama_chain(), handler) as (client, calls):
        resp = await post(client, key)

    assert resp.status_code == 503
    assert len(calls) == 2


async def test_all_deployments_unreachable_returns_502(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    async with gateway(db, two_ollama_chain(), handler) as (client, calls):
        resp = await post(client, key)

    assert resp.status_code == 502
    assert resp.json()["error"]["type"] == "upstream_error"
    assert len(calls) == 2


# --- streaming falls back on the response head, before bytes flow ---


async def test_streaming_falls_back_on_5xx(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "bot")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "primary":
            return httpx.Response(500, json={"error": {"message": "boom"}})
        return httpx.Response(
            200, content=SSE_STREAM, headers={"content-type": "text/event-stream"}
        )

    async with gateway(db, two_ollama_chain(), handler) as (client, calls):
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={"model": "smart", "messages": [], "stream": True},
            headers=bearer(key),
        ) as resp:
            assert resp.status_code == 200
            received = b"".join([chunk async for chunk in resp.aiter_bytes()])

    assert received == SSE_STREAM
    assert [r.url.host for r in calls] == ["primary", "backup"]
