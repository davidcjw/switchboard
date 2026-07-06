"""Anthropic adapter (slice 4): translate OpenAI chat-completions <-> Anthropic
Messages API, both non-streaming and over SSE.

Anthropic is not OpenAI-compatible at the wire level, unlike Ollama/OpenAI/
DeepInfra, so this is a real translation layer rather than a passthrough:

- request: OpenAI `messages` (with an inline `role: "system"` entry) becomes
  Anthropic `messages` + a top-level `system` string; Anthropic also requires
  `max_tokens`, which OpenAI does not.
- non-stream response: Anthropic's `content` block list + `stop_reason` +
  `usage.{input,output}_tokens` becomes an OpenAI `choices[0].message` +
  `finish_reason` + `usage.{prompt,completion,total}_tokens`.
- stream: Anthropic's named SSE events (`message_start`, `content_block_delta`,
  `message_delta`, `message_stop`, ...) become OpenAI `chat.completion.chunk`
  objects. Usage is only known at `message_delta` (the final event before
  `message_stop`) — it is emitted there as a trailing usage-only chunk, mirroring
  OpenAI's `stream_options.include_usage` shape, so it is never dropped.
"""

import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

ANTHROPIC_VERSION = "2023-06-01"

# Anthropic requires max_tokens; OpenAI does not. Used only when the client
# didn't set one.
DEFAULT_MAX_TOKENS = 1024

# Anthropic stop_reason -> OpenAI finish_reason. Unrecognized values fall back
# to "stop" rather than raising, since new stop reasons shouldn't break the
# adapter.
FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
}


def build_headers(api_key: str) -> dict[str, str]:
    return {
        "x-api-key": api_key,
        "anthropic-version": ANTHROPIC_VERSION,
        "content-type": "application/json",
    }


def _system_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    return ""


def to_anthropic_request(payload: dict, model: str) -> dict:
    """OpenAI chat-completions request body -> Anthropic Messages request body.

    `model` is the deployment's real (already-resolved) model name, not the
    client-facing alias.
    """
    system_parts = []
    messages = []
    for message in payload.get("messages", []):
        if message.get("role") == "system":
            text = _system_text(message.get("content"))
            if text:
                system_parts.append(text)
            continue
        messages.append({"role": message.get("role"), "content": message.get("content")})

    request: dict = {
        "model": model,
        "messages": messages,
        "max_tokens": payload.get("max_tokens") or DEFAULT_MAX_TOKENS,
    }
    if system_parts:
        request["system"] = "\n\n".join(system_parts)
    if "temperature" in payload:
        request["temperature"] = payload["temperature"]
    if "top_p" in payload:
        request["top_p"] = payload["top_p"]
    if "stop" in payload and payload["stop"] is not None:
        stop = payload["stop"]
        request["stop_sequences"] = stop if isinstance(stop, list) else [stop]
    if payload.get("stream"):
        request["stream"] = True
    return request


def _finish_reason(stop_reason: str | None) -> str | None:
    if stop_reason is None:
        return None
    return FINISH_REASONS.get(stop_reason, "stop")


def _text_from_content(content: list) -> str:
    return "".join(
        block.get("text", "")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    )


def to_openai_response(message: dict) -> dict:
    """Anthropic Messages response (non-stream) -> OpenAI chat.completion."""
    usage = message.get("usage") or {}
    prompt_tokens = usage.get("input_tokens", 0)
    completion_tokens = usage.get("output_tokens", 0)
    return {
        "id": message.get("id") or f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": message.get("model"),
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": _text_from_content(message.get("content") or []),
                },
                "finish_reason": _finish_reason(message.get("stop_reason")),
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def to_openai_error(status_code: int, body: bytes) -> tuple[str, str]:
    """Anthropic's `{"type":"error","error":{"type","message"}}` -> (message, type)
    for the gateway's standard OpenAI-style error envelope. Falls back to a
    generic message if the body isn't the expected shape."""
    try:
        parsed = json.loads(body)
        error = parsed.get("error", {})
        message = error.get("message")
        error_type = error.get("type", "api_error")
        if message:
            return message, error_type
    except (ValueError, AttributeError):
        pass
    return f"Anthropic upstream returned {status_code}.", "upstream_error"


def _chunk(
    chat_id: str, created: int, model: str, choices: list, usage: dict | None = None
) -> dict:
    out: dict = {
        "id": chat_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": choices,
    }
    if usage is not None:
        out["usage"] = usage
    return out


def _sse(data: dict) -> bytes:
    return f"data: {json.dumps(data)}\n\n".encode()


async def translate_stream(
    lines: AsyncIterator[str], chat_id: str, model: str
) -> AsyncIterator[bytes]:
    """Anthropic SSE event stream -> OpenAI `chat.completion.chunk` SSE stream.

    `chat_id`/`model` are fallbacks; both are refined from `message_start` once
    it arrives. Usage is carried by `message_delta` (Anthropic's final event
    with any payload) and emitted as a trailing usage-only chunk — mirroring
    OpenAI's `stream_options.include_usage` shape — right before `[DONE]`.
    """
    created = int(time.time())
    prompt_tokens = 0
    completion_tokens = 0
    role_sent = False
    event_type: str | None = None

    async for raw_line in lines:
        line = raw_line.rstrip("\r")
        if line.startswith("event:"):
            event_type = line[len("event:") :].strip()
            continue
        if not line.startswith("data:"):
            continue
        data_str = line[len("data:") :].strip()
        if not data_str:
            continue
        try:
            data = json.loads(data_str)
        except ValueError:
            continue

        if event_type == "message_start":
            message = data.get("message") or {}
            chat_id = message.get("id", chat_id)
            model = message.get("model", model)
            prompt_tokens = (message.get("usage") or {}).get("input_tokens", 0)
            if not role_sent:
                role_sent = True
                yield _sse(
                    _chunk(
                        chat_id,
                        created,
                        model,
                        [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
                    )
                )
        elif event_type == "content_block_delta":
            delta = data.get("delta") or {}
            if delta.get("type") == "text_delta" and delta.get("text"):
                yield _sse(
                    _chunk(
                        chat_id,
                        created,
                        model,
                        [{"index": 0, "delta": {"content": delta["text"]}, "finish_reason": None}],
                    )
                )
        elif event_type == "message_delta":
            completion_tokens = (data.get("usage") or {}).get(
                "output_tokens", completion_tokens
            )
            stop_reason = (data.get("delta") or {}).get("stop_reason")
            yield _sse(
                _chunk(
                    chat_id,
                    created,
                    model,
                    [{"index": 0, "delta": {}, "finish_reason": _finish_reason(stop_reason)}],
                )
            )
            yield _sse(
                _chunk(
                    chat_id,
                    created,
                    model,
                    [],
                    usage={
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                        "total_tokens": prompt_tokens + completion_tokens,
                    },
                )
            )
        elif event_type == "message_stop":
            yield b"data: [DONE]\n\n"
        elif event_type == "error":
            yield _sse({"error": data.get("error", data)})
            yield b"data: [DONE]\n\n"
