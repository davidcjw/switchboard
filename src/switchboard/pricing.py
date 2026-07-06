"""Static per-model pricing + cost computation (slice 6).

Cost is derived from a request's token `usage` and a static price table keyed by
the deployment's *real* model name (never the client-facing alias). Prices are
USD per 1,000,000 tokens, input and output billed separately — the shape every
major provider uses. An unknown model prices to $0 rather than raising: a
missing entry should never break the dispatch path, and locally-hosted models
(Ollama) are genuinely free.

The table is intentionally small and hand-maintained: it prices the models this
gateway actually routes to. Add a row when you add a deployment. Values are
current as of 2026-07 (Anthropic list pricing; DeepInfra open-model pricing is
approximate and provider-published).

Streamed responses carry their usage in a final SSE chunk (OpenAI's
`stream_options.include_usage` shape, which the Anthropic adapter also emits);
`UsageCapture` incrementally scans a passthrough byte stream for it so the
gateway can bill a stream without buffering the whole body.
"""

import json
from dataclasses import dataclass

# --- static price table ---


@dataclass(frozen=True)
class ModelPrice:
    """USD per 1,000,000 tokens."""

    input_per_mtok: float
    output_per_mtok: float


TOKENS_PER_MILLION = 1_000_000

# Keyed by the deployment's real model name (the value substituted for the
# alias before the upstream call). Missing → priced at $0 (see compute_cost).
PRICING: dict[str, ModelPrice] = {
    # Anthropic (list pricing, USD / MTok)
    "claude-opus-4-8": ModelPrice(5.0, 25.0),
    "claude-opus-4-7": ModelPrice(5.0, 25.0),
    "claude-opus-4-6": ModelPrice(5.0, 25.0),
    "claude-sonnet-5": ModelPrice(3.0, 15.0),
    "claude-sonnet-4-6": ModelPrice(3.0, 15.0),
    "claude-haiku-4-5": ModelPrice(1.0, 5.0),
    # Legacy Claude model referenced by the example config's `claude` alias.
    "claude-3-5-sonnet-20241022": ModelPrice(3.0, 15.0),
    # DeepInfra hosted open models (approximate, provider-published).
    "meta-llama/Meta-Llama-3.1-8B-Instruct": ModelPrice(0.03, 0.05),
    # Self-hosted Ollama models are free — the box is the only cost.
    "llama3.2": ModelPrice(0.0, 0.0),
    "llama3.1": ModelPrice(0.0, 0.0),
}


def compute_cost(model: str, usage: dict) -> float:
    """USD cost of one request from its OpenAI-shaped `usage`.

    `usage` uses OpenAI keys (`prompt_tokens`/`completion_tokens`) — the
    Anthropic adapter already translates to this shape. Unknown models and
    absent token counts contribute $0, never an error."""
    price = PRICING.get(model)
    if price is None:
        return 0.0
    prompt_tokens = usage.get("prompt_tokens") or 0
    completion_tokens = usage.get("completion_tokens") or 0
    return (
        prompt_tokens / TOKENS_PER_MILLION * price.input_per_mtok
        + completion_tokens / TOKENS_PER_MILLION * price.output_per_mtok
    )


def usage_from_completion(body: bytes) -> dict | None:
    """Pull the `usage` object out of a non-streamed completion body.

    Returns None if the body isn't JSON or carries no usable usage — the
    caller then records no cost rather than guessing."""
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError):
        return None
    usage = parsed.get("usage") if isinstance(parsed, dict) else None
    return usage if _has_tokens(usage) else None


def _has_tokens(usage: object) -> bool:
    return isinstance(usage, dict) and (
        "prompt_tokens" in usage or "completion_tokens" in usage
    )


class UsageCapture:
    """Incremental SSE scanner: feed passthrough chunks, read the last usage.

    OpenAI-compatible and Anthropic-translated streams both end with a chunk
    carrying an OpenAI-shaped `usage`. This buffers only across event
    boundaries (`\\n\\n`), never the whole stream, and keeps the last usage
    object seen — which is the authoritative final count."""

    def __init__(self) -> None:
        self._buffer = b""
        self.usage: dict | None = None

    def feed(self, chunk: bytes) -> None:
        self._buffer += chunk
        while b"\n\n" in self._buffer:
            event, self._buffer = self._buffer.split(b"\n\n", 1)
            self._scan_event(event)

    def _scan_event(self, event: bytes) -> None:
        for raw in event.split(b"\n"):
            line = raw.strip()
            if not line.startswith(b"data:"):
                continue
            data = line[len(b"data:") :].strip()
            if not data or data == b"[DONE]":
                continue
            try:
                obj = json.loads(data)
            except ValueError:
                continue
            usage = obj.get("usage") if isinstance(obj, dict) else None
            if _has_tokens(usage):
                self.usage = usage
