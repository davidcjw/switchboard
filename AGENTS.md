# AGENTS.md — switchboard

Guidance for AI agents working in this repo.

## What this is

Self-hosted LLM gateway (control plane): OpenAI-compatible API in front of
Anthropic / hosted open-model APIs / self-hosted Ollama, with virtual keys,
budgets, alias routing + fallback, cost tracking, request logging.

## Source of truth

- **PLAN.md** — the agreed spec, slice breakdown (dependency-ordered), out-of-scope
  list, and decisions log. Read it before any work. Update the decisions log when
  a design decision is made; mark slices as they land.
- The agent task board holds the same slices (tag: `switchboard`). Claim from the
  top of the dependency order; move Review → Done only after verification.

## Hard rules

- Real provider API keys live ONLY in environment variables — never in code,
  config files, SQLite, or tests. Virtual keys are stored hashed.
- Every /v1 route is authenticated; fail closed on key lookup errors.
- Every slice ships with pytest tests in the same pass. Run `uv run pytest` and
  `uv run ruff check .` before calling a slice done.
- Don't wrap the `litellm` SDK for provider translation — adapters are
  hand-written by design (this is a learning/portfolio project).
- Out-of-scope items in PLAN.md are deliberate; don't add them speculatively.

## Stack

Python 3.12 / FastAPI / uv / SQLite / YAML config / pytest / ruff.
Deploys via Docker Compose (gateway + Ollama + Caddy) to a budget VPS (slice 9).
