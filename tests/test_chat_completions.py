"""Slice 1 tests: proxy /v1/chat/completions to a mocked OpenAI-compatible upstream.

The fake upstream and the gateway both run as real uvicorn servers on ephemeral
ports. Real sockets matter here: the no-buffering test is only meaningful when
chunks actually travel over HTTP (in-process ASGI transports may buffer).
"""

import asyncio
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from switchboard.app import create_app
from switchboard.config import Deployment, RoutingConfig
from switchboard.keys import create_key

COMPLETION = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "model": "llama3.2",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "hi there"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
}

SSE_CHUNKS = [
    b'data: {"object":"chat.completion.chunk","choices":[{"delta":{"content":"hi"}}]}\n\n',
    b'data: {"object":"chat.completion.chunk","choices":[{"delta":{"content":" there"}}]}\n\n',
    b"data: [DONE]\n\n",
]


def fake_ollama(release: asyncio.Event | None = None) -> FastAPI:
    """OpenAI-compatible upstream double, mounted at /v1 like Ollama.

    When `release` is given, the stream emits its first chunk and then holds
    the rest until the event is set — letting a test prove chunks flow through
    the gateway before the upstream response is complete.
    """
    upstream = FastAPI()
    upstream.state.requests = []

    @upstream.post("/v1/chat/completions")
    async def chat(request: Request):
        body = await request.json()
        upstream.state.requests.append(body)
        if body.get("model") == "missing":
            return JSONResponse(
                status_code=404,
                content={"error": {"message": "model not found", "type": "api_error"}},
            )
        if body.get("stream"):

            async def gen():
                yield SSE_CHUNKS[0]
                if release is not None:
                    await asyncio.wait_for(release.wait(), timeout=5)
                for chunk in SSE_CHUNKS[1:]:
                    yield chunk

            return StreamingResponse(gen(), media_type="text/event-stream")
        return JSONResponse(COMPLETION)

    return upstream


@asynccontextmanager
async def serve(app: FastAPI):
    """Run `app` under uvicorn on an ephemeral port; yield its base url."""
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    )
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


def routing_config(upstream_base: str) -> RoutingConfig:
    """Aliases for the fake upstream: "fast" → llama3.2, "missing" → its 404 model."""
    return RoutingConfig(
        aliases={
            "fast": (Deployment("ollama", "llama3.2", upstream_base),),
            "missing": (Deployment("ollama", "missing", upstream_base),),
        }
    )


@asynccontextmanager
async def gateway(release: asyncio.Event | None = None):
    upstream_app = fake_ollama(release)
    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "keys.db")
        api_key = create_key(db_path, "test")
        async with serve(upstream_app) as upstream_url:
            config = routing_config(f"{upstream_url}/v1")
            async with httpx.AsyncClient() as upstream_client:
                gateway_app = create_app(client=upstream_client, db_path=db_path, config=config)
                async with serve(gateway_app) as url:
                    async with httpx.AsyncClient(
                        base_url=url, headers={"Authorization": f"Bearer {api_key}"}
                    ) as client:
                        yield client, upstream_app


async def test_non_stream_returns_completion():
    async with gateway() as (client, upstream_app):
        resp = await client.post(
            "/v1/chat/completions",
            json={"model": "fast", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("application/json")
        assert resp.json() == COMPLETION
        # The upstream saw the alias rewritten to the deployment's real model.
        assert upstream_app.state.requests == [
            {"model": "llama3.2", "messages": [{"role": "user", "content": "hi"}]}
        ]


async def test_non_stream_passes_upstream_error_through():
    async with gateway() as (client, _):
        resp = await client.post(
            "/v1/chat/completions", json={"model": "missing", "messages": []}
        )
        assert resp.status_code == 404
        assert resp.json()["error"]["message"] == "model not found"


async def test_stream_passes_sse_chunks_through():
    async with gateway() as (client, _):
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={"model": "fast", "messages": [], "stream": True},
        ) as resp:
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            body = b"".join([chunk async for chunk in resp.aiter_bytes()])
        assert body == b"".join(SSE_CHUNKS)


async def test_stream_is_not_buffered():
    """The first SSE chunk must reach the client while the upstream is still
    holding the rest of the stream — a buffering gateway would time out here."""
    release = asyncio.Event()
    async with gateway(release) as (client, _):
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={"model": "fast", "messages": [], "stream": True},
        ) as resp:
            assert resp.status_code == 200
            chunks = resp.aiter_bytes()
            received = b""
            while SSE_CHUNKS[0] not in received:
                received += await asyncio.wait_for(anext(chunks), timeout=5)
            release.set()
            async for chunk in chunks:
                received += chunk
        assert received == b"".join(SSE_CHUNKS)


async def test_upstream_down_returns_502(tmp_path):
    # Port 9 (discard) on localhost: nothing listens there.
    db_path = str(tmp_path / "keys.db")
    api_key = create_key(db_path, "test")
    config = routing_config("http://127.0.0.1:9/v1")
    async with httpx.AsyncClient() as upstream_client:
        gateway_app = create_app(client=upstream_client, db_path=db_path, config=config)
        async with serve(gateway_app) as gateway_url:
            async with httpx.AsyncClient(
                base_url=gateway_url, headers={"Authorization": f"Bearer {api_key}"}
            ) as client:
                resp = await client.post(
                    "/v1/chat/completions", json={"model": "fast", "messages": []}
                )
    assert resp.status_code == 502
    assert resp.json()["error"]["type"] == "upstream_error"


async def test_invalid_json_body_returns_400():
    async with gateway() as (client, _):
        resp = await client.post(
            "/v1/chat/completions",
            content=b"not json",
            headers={"content-type": "application/json"},
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["type"] == "invalid_request_error"
