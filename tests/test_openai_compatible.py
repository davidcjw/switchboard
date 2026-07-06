"""Slice 5 tests: hosted OpenAI-compatible provider (DeepInfra; also OpenAI).

Key injection + base_url swap are the generic passthrough (covered in
test_routing / test_chat_completions). What's new here is that a *streaming*
request to a hosted provider gets `stream_options.include_usage` injected so
the token usage survives the stream — while Ollama, which doesn't support it,
is left untouched. Pure `build_openai_payload` is unit-tested directly; the
end-to-end behaviour runs through the app against a recording mock upstream.
"""

import json
from contextlib import asynccontextmanager

import httpx

from switchboard.app import build_openai_payload, create_app
from switchboard.config import Deployment, RoutingConfig
from switchboard.keys import create_key

DEEPINFRA_MODEL = "meta-llama/Meta-Llama-3.1-8B-Instruct"

# A DeepInfra-shaped SSE stream: two content chunks, then — because we asked for
# include_usage — a final usage-only chunk (empty choices), then [DONE].
SSE_STREAM = (
    b'data: {"object":"chat.completion.chunk","choices":[{"delta":{"content":"hi"}}]}\n\n'
    b'data: {"object":"chat.completion.chunk","choices":[{"delta":{"content":" there"}}]}\n\n'
    b'data: {"object":"chat.completion.chunk","choices":[],'
    b'"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7}}\n\n'
    b"data: [DONE]\n\n"
)

COMPLETION = {
    "id": "chatcmpl-di",
    "object": "chat.completion",
    "model": DEEPINFRA_MODEL,
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "hi there"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
}


# --- build_openai_payload (pure) ---


def _deployment(provider: str = "deepinfra") -> Deployment:
    return Deployment(provider, DEEPINFRA_MODEL, "https://api.deepinfra.com/v1/openai")


def test_payload_rewrites_alias_to_real_model():
    out = build_openai_payload({"model": "smart", "messages": []}, _deployment())
    assert out["model"] == DEEPINFRA_MODEL


def test_stream_injects_include_usage_for_hosted_providers():
    for provider in ("deepinfra", "openai"):
        out = build_openai_payload(
            {"model": "smart", "messages": [], "stream": True}, _deployment(provider)
        )
        assert out["stream_options"] == {"include_usage": True}


def test_non_stream_never_adds_stream_options():
    out = build_openai_payload({"model": "smart", "messages": []}, _deployment())
    assert "stream_options" not in out


def test_ollama_stream_left_untouched():
    # Ollama's /v1 doesn't honour stream_options.include_usage — don't request it.
    out = build_openai_payload(
        {"model": "fast", "messages": [], "stream": True}, _deployment("ollama")
    )
    assert "stream_options" not in out


def test_include_usage_merges_and_wins_over_client_options():
    out = build_openai_payload(
        {
            "model": "smart",
            "messages": [],
            "stream": True,
            "stream_options": {"include_usage": False, "keep": 1},
        },
        _deployment(),
    )
    # Other client keys preserved; include_usage forced true (gateway needs it).
    assert out["stream_options"] == {"include_usage": True, "keep": 1}


def test_build_does_not_mutate_input():
    payload = {"model": "smart", "messages": [], "stream": True, "stream_options": {"keep": 1}}
    build_openai_payload(payload, _deployment())
    assert payload["stream_options"] == {"keep": 1}
    assert payload["model"] == "smart"


# --- end-to-end through the app ---


@asynccontextmanager
async def deepinfra_gateway(db_path: str):
    """Gateway routing "smart" → a DeepInfra deployment, wired to a recording
    mock upstream. Yields (client, upstream_calls). The upstream streams the
    usage-bearing SSE when asked to stream, else returns the JSON completion."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        body = json.loads(request.read())
        if body.get("stream"):
            return httpx.Response(
                200, content=SSE_STREAM, headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(200, json=COMPLETION)

    config = RoutingConfig(
        aliases={
            "smart": (
                Deployment(
                    "deepinfra",
                    DEEPINFRA_MODEL,
                    "https://api.deepinfra.com/v1/openai",
                    api_key_env="DEEPINFRA_API_KEY",
                ),
            )
        }
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as upstream:
        app = create_app(client=upstream, db_path=db_path, config=config)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway"
        ) as client:
            yield client, calls


async def test_deepinfra_non_stream_returns_completion(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", "di-real")
    db = str(tmp_path / "keys.db")
    key = create_key(db, "test")
    async with deepinfra_gateway(db) as (client, calls):
        resp = await client.post(
            "/v1/chat/completions",
            json={"model": "smart", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {key}"},
        )
        assert resp.status_code == 200
        assert resp.json() == COMPLETION
        # Real key injected; alias rewritten; virtual key never forwarded.
        assert calls[0].headers["authorization"] == "Bearer di-real"
        sent = json.loads(calls[0].read())
        assert sent["model"] == DEEPINFRA_MODEL
        assert "stream_options" not in sent


async def test_deepinfra_stream_requests_usage_and_passes_it_through(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", "di-real")
    db = str(tmp_path / "keys.db")
    key = create_key(db, "test")
    async with deepinfra_gateway(db) as (client, calls):
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={"model": "smart", "messages": [], "stream": True},
            headers={"Authorization": f"Bearer {key}"},
        ) as resp:
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            body = b"".join([chunk async for chunk in resp.aiter_bytes()])
    # The gateway asked the upstream for usage...
    sent = json.loads(calls[0].read())
    assert sent["stream_options"] == {"include_usage": True}
    # ...and the usage-bearing chunk reached the client unmodified.
    assert body == SSE_STREAM
    assert b'"total_tokens":7' in body


async def test_ollama_stream_does_not_request_usage(tmp_path):
    """No key/env needed: an Ollama deployment must not get stream_options."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200, content=b"data: [DONE]\n\n", headers={"content-type": "text/event-stream"}
        )

    db = str(tmp_path / "keys.db")
    key = create_key(db, "test")
    config = RoutingConfig(
        aliases={"fast": (Deployment("ollama", "llama3.2", "http://localhost:11434/v1"),)}
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as upstream:
        app = create_app(client=upstream, db_path=db, config=config)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway"
        ) as client:
            async with client.stream(
                "POST",
                "/v1/chat/completions",
                json={"model": "fast", "messages": [], "stream": True},
                headers={"Authorization": f"Bearer {key}"},
            ) as resp:
                assert resp.status_code == 200
                async for _ in resp.aiter_bytes():
                    pass
    assert "stream_options" not in json.loads(calls[0].read())
