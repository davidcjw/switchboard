"""Slice 6 unit tests: static pricing, cost computation, and usage capture."""

from switchboard.pricing import (
    PRICING,
    UsageCapture,
    compute_cost,
    usage_from_completion,
)

# --- compute_cost ---


def test_cost_from_input_and_output_tokens():
    # opus 4.8: $5/MTok in, $25/MTok out.
    usage = {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000}
    assert compute_cost("claude-opus-4-8", usage) == 5.0 + 25.0


def test_cost_scales_linearly():
    usage = {"prompt_tokens": 200, "completion_tokens": 100}
    price = PRICING["claude-opus-4-8"]
    expected = 200 / 1_000_000 * price.input_per_mtok + 100 / 1_000_000 * price.output_per_mtok
    assert compute_cost("claude-opus-4-8", usage) == expected


def test_unknown_model_is_free_not_an_error():
    assert compute_cost("some-model-not-in-table", {"prompt_tokens": 999}) == 0.0


def test_local_ollama_model_is_free():
    assert compute_cost("llama3.2", {"prompt_tokens": 500, "completion_tokens": 500}) == 0.0


def test_missing_token_fields_contribute_zero():
    assert compute_cost("claude-opus-4-8", {}) == 0.0
    assert compute_cost("claude-opus-4-8", {"prompt_tokens": None}) == 0.0


# --- usage_from_completion ---


def test_usage_pulled_from_completion_body():
    body = b'{"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7}}'
    assert usage_from_completion(body) == {
        "prompt_tokens": 5,
        "completion_tokens": 2,
        "total_tokens": 7,
    }


def test_completion_without_usage_is_none():
    assert usage_from_completion(b'{"choices":[]}') is None


def test_malformed_completion_body_is_none():
    assert usage_from_completion(b"not json") is None


# --- UsageCapture (streamed) ---


def test_capture_reads_trailing_usage_chunk():
    stream = (
        b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        b'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2}}\n\n'
        b"data: [DONE]\n\n"
    )
    capture = UsageCapture()
    capture.feed(stream)
    assert capture.usage == {"prompt_tokens": 5, "completion_tokens": 2}


def test_capture_works_across_chunk_boundaries():
    # The usage JSON is split mid-line across feeds — capture must reassemble.
    capture = UsageCapture()
    capture.feed(b'data: {"choices":[],"usage":{"prompt_to')
    capture.feed(b'kens":9,"completion_tokens":3}}\n\n')
    assert capture.usage == {"prompt_tokens": 9, "completion_tokens": 3}


def test_capture_none_when_no_usage_chunk():
    capture = UsageCapture()
    capture.feed(b'data: {"choices":[{"delta":{"content":"x"}}]}\n\ndata: [DONE]\n\n')
    assert capture.usage is None


def test_capture_keeps_last_usage_seen():
    capture = UsageCapture()
    capture.feed(b'data: {"usage":{"prompt_tokens":1,"completion_tokens":1}}\n\n')
    capture.feed(b'data: {"usage":{"prompt_tokens":9,"completion_tokens":9}}\n\n')
    assert capture.usage == {"prompt_tokens": 9, "completion_tokens": 9}
