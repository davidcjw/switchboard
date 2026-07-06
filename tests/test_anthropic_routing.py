"""Slice 4 integration tests: the Anthropic adapter wired into the running
gateway app, end to end (auth -> alias resolution -> translation -> upstream).

Streaming runs over real sockets (uvicorn, like test_chat_completions.py) since
translate_stream's chunk-by-chunk behavior is only meaningful over a real
connection; non-stream/error cases use the lighter in-process ASGI transport
like test_routing.py.
"""

import asyncio
import json
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from switchboard.app import create_app
from switchboard.config import Deployment, RoutingConfig
from switchboard.keys import create_key

FIXTURES = Path(__file__).parent / "fixtures"
MESSAGE = json.loads((FIXTURES / "anthropic_message.json").read_text())
STREAM_SSE = (FIXTURES / "anthropic_stream.sse").read_text().encode()


def fake_anthropic() -> FastAPI:
    """Anthropic Messages API double: records requests, returns the recorded
    fixtures, and returns an Anthropic-shaped error for model == 'bad-model'."""
    upstream = FastAPI()
    upstream.state.requests = []
    upstream.state.headers = []

    @upstream.post("/v1/messages")
    async def messages(request: Request):
        body = await request.json()
        upstream.state.requests.append(body)
        upstream.state.headers.append(dict(request.headers))
        if body.get("model") == "bad-model":
            return JSONResponse(
                status_code=400,
                content={
                    "type": "error",
                    "error": {"type": "invalid_request_error", "message": "model not found"},
                },
            )
        if body.get("stream"):
            return Response(content=STREAM_SSE, media_type="text/event-stream")
        return JSONResponse(MESSAGE)

    return upstream


@asynccontextmanager
async def serve(app: FastAPI):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        if task.done():
            task.result()
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


def anthropic_config(upstream_base: str, api_key_env: str | None = None) -> RoutingConfig:
    return RoutingConfig(
        aliases={
            "claude": (
                Deployment(
                    "anthropic",
                    "claude-3-5-sonnet-20241022",
                    f"{upstream_base}/v1",
                    api_key_env=api_key_env,
                ),
            )
        }
    )


@asynccontextmanager
async def gateway(monkeypatch, api_key_env: str = "ANTHROPIC_API_KEY"):
    monkeypatch.setenv(api_key_env, "sk-ant-real")
    upstream_app = fake_anthropic()
    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "keys.db")
        gateway_key = create_key(db_path, "test")
        async with serve(upstream_app) as upstream_url:
            config = anthropic_config(upstream_url, api_key_env)
            async with httpx.AsyncClient() as upstream_client:
                gateway_app = create_app(client=upstream_client, db_path=db_path, config=config)
                async with serve(gateway_app) as url:
                    async with httpx.AsyncClient(
                        base_url=url, headers={"Authorization": f"Bearer {gateway_key}"}
                    ) as client:
                        yield client, upstream_app


async def test_non_stream_translates_request_and_response(monkeypatch):
    async with gateway(monkeypatch) as (client, upstream_app):
        resp = await client.post(
            "/v1/chat/completions",
            json={
                "model": "claude",
                "messages": [
                    {"role": "system", "content": "Be nice."},
                    {"role": "user", "content": "hi"},
                ],
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["object"] == "chat.completion"
        assert body["choices"][0]["message"]["content"] == "Hi there! How can I help you today?"
        assert body["usage"] == {
            "prompt_tokens": 12,
            "completion_tokens": 10,
            "total_tokens": 22,
        }

        # Upstream saw an Anthropic-shaped request: system hoisted out, real
        # model substituted for the alias, max_tokens defaulted, real key sent
        # as x-api-key (never the client's virtual key).
        [sent] = upstream_app.state.requests
        assert sent["system"] == "Be nice."
        assert sent["messages"] == [{"role": "user", "content": "hi"}]
        assert sent["model"] == "claude-3-5-sonnet-20241022"
        assert sent["max_tokens"]
        headers = upstream_app.state.headers[0]
        assert headers["x-api-key"] == "sk-ant-real"
        assert "authorization" not in headers


async def test_stream_translates_sse_to_openai_chunks(monkeypatch):
    async with gateway(monkeypatch) as (client, _):
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "claude",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
        ) as resp:
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            body = b"".join([chunk async for chunk in resp.aiter_bytes()])

        events = [
            json.loads(line[len(b"data: ") :])
            for line in body.split(b"\n\n")
            if line and line != b"data: [DONE]"
        ]
        content = "".join(
            e["choices"][0]["delta"].get("content", "")
            for e in events
            if e["choices"] and "content" in e["choices"][0]["delta"]
        )
        assert content == "Hi there!"
        usage_events = [e for e in events if not e["choices"] and "usage" in e]
        assert usage_events[0]["usage"]["total_tokens"] == 22
        assert body.rstrip(b"\n").endswith(b"data: [DONE]")


async def test_error_status_and_message_pass_through(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-real")
    upstream_app = fake_anthropic()
    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "keys.db")
        gateway_key = create_key(db_path, "test")
        async with serve(upstream_app) as upstream_url:
            config = RoutingConfig(
                aliases={
                    "bad": (
                        Deployment(
                            "anthropic",
                            "bad-model",
                            f"{upstream_url}/v1",
                            api_key_env="ANTHROPIC_API_KEY",
                        ),
                    )
                }
            )
            async with httpx.AsyncClient() as upstream_client:
                gateway_app = create_app(client=upstream_client, db_path=db_path, config=config)
                async with serve(gateway_app) as url:
                    async with httpx.AsyncClient(
                        base_url=url, headers={"Authorization": f"Bearer {gateway_key}"}
                    ) as client:
                        resp = await client.post(
                            "/v1/chat/completions",
                            json={"model": "bad", "messages": [{"role": "user", "content": "hi"}]},
                        )
    assert resp.status_code == 400
    error = resp.json()["error"]
    assert error["message"] == "model not found"
    assert error["type"] == "invalid_request_error"
