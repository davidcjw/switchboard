"""Slice 4 unit tests: pure OpenAI <-> Anthropic translation functions.

Fixtures under tests/fixtures/anthropic_* mirror Anthropic's documented real
response/event shapes (not hand-invented stand-ins), per PLAN.md's slice 4 risk
note that the SSE -> OpenAI-chunk translation is the highest-risk code here.
"""

import json
from collections.abc import AsyncIterator
from pathlib import Path

from switchboard.adapters import anthropic as adapter

FIXTURES = Path(__file__).parent / "fixtures"


async def _lines(text: str) -> AsyncIterator[str]:
    for line in text.splitlines():
        yield line


# --- request translation ---


def test_system_message_extracted_to_top_level():
    payload = {
        "messages": [
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": "hi"},
        ]
    }
    request = adapter.to_anthropic_request(payload, "claude-3-5-sonnet-20241022")
    assert request["system"] == "Be concise."
    assert request["messages"] == [{"role": "user", "content": "hi"}]
    assert "system" not in (m.get("role") for m in request["messages"])


def test_multiple_system_messages_joined():
    payload = {
        "messages": [
            {"role": "system", "content": "One."},
            {"role": "system", "content": "Two."},
            {"role": "user", "content": "hi"},
        ]
    }
    request = adapter.to_anthropic_request(payload, "claude-3-5-sonnet-20241022")
    assert request["system"] == "One.\n\nTwo."


def test_no_system_message_omits_field():
    payload = {"messages": [{"role": "user", "content": "hi"}]}
    request = adapter.to_anthropic_request(payload, "claude-3-5-sonnet-20241022")
    assert "system" not in request


def test_max_tokens_defaults_when_absent():
    payload = {"messages": [{"role": "user", "content": "hi"}]}
    request = adapter.to_anthropic_request(payload, "claude-3-5-sonnet-20241022")
    assert request["max_tokens"] == adapter.DEFAULT_MAX_TOKENS


def test_max_tokens_passed_through_when_present():
    payload = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 256}
    request = adapter.to_anthropic_request(payload, "claude-3-5-sonnet-20241022")
    assert request["max_tokens"] == 256


def test_temperature_and_stop_translated():
    payload = {
        "messages": [{"role": "user", "content": "hi"}],
        "temperature": 0.5,
        "stop": "STOP",
    }
    request = adapter.to_anthropic_request(payload, "claude-3-5-sonnet-20241022")
    assert request["temperature"] == 0.5
    assert request["stop_sequences"] == ["STOP"]


def test_model_is_the_resolved_deployment_model_not_the_alias():
    payload = {"model": "smart", "messages": [{"role": "user", "content": "hi"}]}
    request = adapter.to_anthropic_request(payload, "claude-3-5-sonnet-20241022")
    assert request["model"] == "claude-3-5-sonnet-20241022"


# --- non-stream response translation ---


def test_non_stream_response_translated_from_fixture():
    message = json.loads((FIXTURES / "anthropic_message.json").read_text())
    response = adapter.to_openai_response(message)
    assert response["object"] == "chat.completion"
    assert response["model"] == "claude-3-5-sonnet-20241022"
    assert response["choices"][0]["message"] == {
        "role": "assistant",
        "content": "Hi there! How can I help you today?",
    }
    assert response["choices"][0]["finish_reason"] == "stop"
    # Usage from the fixture must survive the translation untouched.
    assert response["usage"] == {
        "prompt_tokens": 12,
        "completion_tokens": 10,
        "total_tokens": 22,
    }


def test_finish_reason_mapping():
    for stop_reason, expected in [
        ("end_turn", "stop"),
        ("stop_sequence", "stop"),
        ("max_tokens", "length"),
        ("tool_use", "tool_calls"),
        ("something_new", "stop"),  # unrecognized -> safe default
    ]:
        message = {
            "id": "msg_1",
            "model": "claude-3-5-sonnet-20241022",
            "content": [{"type": "text", "text": "x"}],
            "stop_reason": stop_reason,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        assert adapter.to_openai_response(message)["choices"][0]["finish_reason"] == expected


def test_error_body_translated():
    body = json.dumps(
        {"type": "error", "error": {"type": "invalid_request_error", "message": "bad model"}}
    ).encode()
    message, error_type = adapter.to_openai_error(400, body)
    assert message == "bad model"
    assert error_type == "invalid_request_error"


def test_unparseable_error_body_falls_back():
    message, error_type = adapter.to_openai_error(500, b"not json")
    assert "500" in message
    assert error_type == "upstream_error"


# --- stream translation ---


async def test_stream_translates_fixture_to_openai_chunks():
    sse_text = (FIXTURES / "anthropic_stream.sse").read_text()
    chunks = [
        chunk
        async for chunk in adapter.translate_stream(
            _lines(sse_text), "chatcmpl-fallback", "fallback-model"
        )
    ]
    decoded = [json.loads(c[len(b"data: ") :]) for c in chunks if c != b"data: [DONE]\n\n"]

    # First chunk carries the role, refined from message_start (id + real model).
    assert decoded[0]["choices"][0]["delta"] == {"role": "assistant"}
    assert decoded[0]["id"] == "msg_01XFDUDYJgAACzvnptvVoYEL"
    assert decoded[0]["model"] == "claude-3-5-sonnet-20241022"

    # Text deltas concatenate to the fixture's full text.
    content = "".join(
        d["choices"][0]["delta"].get("content", "")
        for d in decoded
        if d["choices"] and "content" in d["choices"][0]["delta"]
    )
    assert content == "Hi there!"

    # finish_reason chunk (from message_delta), before the usage chunk.
    finish_chunks = [d for d in decoded if d["choices"] and d["choices"][0].get("finish_reason")]
    assert finish_chunks[-1]["choices"][0]["finish_reason"] == "stop"

    # Usage is carried by message_delta (the final event with a payload) and
    # must not be dropped: prompt tokens from message_start, completion tokens
    # from message_delta.
    usage_chunks = [d for d in decoded if not d["choices"] and "usage" in d]
    assert len(usage_chunks) == 1
    assert usage_chunks[0]["usage"] == {
        "prompt_tokens": 12,
        "completion_tokens": 10,
        "total_tokens": 22,
    }

    # Stream ends with [DONE], from message_stop.
    assert chunks[-1] == b"data: [DONE]\n\n"


async def test_stream_ignores_unknown_events():
    # The fixture includes a "ping" keepalive event with no handler branch;
    # it must not raise or produce a chunk.
    sse_text = "event: ping\ndata: {\"type\": \"ping\"}\n"
    chunks = [chunk async for chunk in adapter.translate_stream(_lines(sse_text), "id", "model")]
    assert chunks == []
