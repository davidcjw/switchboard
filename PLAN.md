# PLAN — switchboard

> Source of truth for this effort. Written to survive `/clear`: a fresh session
> should continue from THIS file + the agent task board alone, without the transcript.
> Keep it a spec, not an essay. Update it as slices land. Never delete a section —
> write "none" if empty.

**Status:** in-progress
**Started:** 2026-07-06
**Repo:** /Users/davidcjw/code/switchboard

## Goal

A self-hosted AI/LLM gateway (control plane) so David's apps never call provider
APIs directly: one OpenAI-compatible endpoint, virtual keys with budgets, model
aliases with fallback, cost tracking — fronting Anthropic, hosted open-model APIs
(DeepInfra), and a self-hosted Ollama box. v1 is done when one Pi Telegram bot and
one Vercel app make real LLM calls through a deployed gateway over HTTPS, and
`/spend` shows what they cost.

## Context / why now

- David is job-hunting (AI engineering); this is simultaneously real infrastructure
  for his ~30-project fleet, a portfolio piece, and a learning vehicle for LLM-ops
  internals. All three motivations confirmed 2026-07-06.
- Research (2026-07-06) on LiteLLM Proxy, Portkey, MLflow AI Gateway, Bifrost,
  Helicone, Envoy/Kong AI gateways: all converge on the same pipeline —
  auth (virtual key) → policy (budget/rate) → router (alias → deployment, fallback)
  → provider adapter (translate + inject real key + stream) → post-hooks (cost calc,
  async log). That pipeline IS the v1 spec.
- Hosting economics (2026-07-06 research): hosted open models (DeepInfra Llama 8B
  ≈ $0.02–0.05/M tokens) beat any self-hosted box on cost at personal scale. The
  self-hosted Ollama lane exists for privacy/learning/"own endpoint", not economics.
  README should tell that story honestly.
- Budget: ~$0–10/mo. Candidates at deploy time: Hetzner CAX21 (€7.99, 4 vCPU ARM /
  8GB, EU) or Contabo 4vCPU/8GB (~€5–7, has Singapore DC, oversold cores). Oracle
  free tier was halved June 2026 — bonus only, don't build on it.
  CPU box reality: 3B–4B models (Llama 3.2 3B / Gemma 3 4B) usable; 7B Q4 batch-only.

## Approach (agreed)

- **Build the gateway from scratch** (not deploy LiteLLM) — Python + **FastAPI**,
  the AI-infra lingua franca. LiteLLM/Portkey designs inform architecture; we don't
  wrap the litellm SDK — provider adapters are hand-written (that's the learning).
- **Develop locally first** against local Ollama; pick the VPS at the deploy slice.
- **Colocate** gateway + Ollama + Caddy (TLS) on one VPS via Docker Compose.
  Ollama binds to localhost/internal network only — reachable solely through the
  gateway. Public subdomain (e.g. `gateway.davidcjw.com`, GoDaddy DNS).
- **Storage:** SQLite (keys, spend, request log). No Redis, single instance,
  in-process rate counters.
- **Config:** declarative YAML — model aliases → ordered deployment list
  (fallback chain). Real provider keys ONLY in env, never in DB or config.
- **Security posture:** authenticated-only routes, fail closed on key lookup,
  keys stored hashed, rate-limit before auth. It's a money-spending endpoint on
  the public internet.
- **Repo private until v1 ships**, then `/public-launch-prep` and flip public.
- First consumers: one Pi Telegram bot (sir-reminds-a-lot-v2 or
  telegram-claude-agent) and one Vercel app.

## Out of scope for v1 (explicit)

- Semantic (embedding) caching — infra cost for marginal personal-scale win;
  exact-match cache is a v1.1 stretch at most
- Guardrails (PII/moderation hooks) — v2 concept, design leaves hook points
- Teams / multi-tenant RBAC / SSO — single operator
- Admin dashboard UI — v1.1 candidate (demos well); v1 is API + CLI only
- Embeddings, images, audio endpoints — chat completions only
- Redis / multi-replica scaling — single box, in-process counters
- GPU hosting — CPU box only; per-second RunPod/Vast rental is a documented
  option, not built
- Migrating ALL consumers — exactly two reference integrations in v1

## Slices (dependency order — mirrors the task board)

1. **Core passthrough + SSE streaming (Ollama)** — ✅ DONE 2026-07-06 — FastAPI app, uv project,
   `POST /v1/chat/completions` proxying to local Ollama (OpenAI-compatible),
   both `stream: false` and `stream: true` (SSE chunk passthrough). Pytest suite
   with a mocked upstream.
   - Success: `curl` non-stream returns completion; `curl -N` with `stream: true`
     visibly streams chunks through the gateway; tests pass.
   - Depends on: none
2. **Virtual keys + auth** — ✅ DONE 2026-07-06 — SQLite keys table `{key_hash, name,
   budget_usd, spent_usd, rpm_limit, created_at, revoked_at}` (`src/switchboard/keys.py`);
   `switchboard keys create/list/revoke` CLI (`cli.py`, `[project.scripts]` entry);
   Bearer auth on all /v1 routes via an authenticated `APIRouter` — new /v1 routes
   must be added to that router. Fail-closed: key-store error → 503 refusal;
   missing/invalid/revoked key → 401. Virtual key is never forwarded upstream.
   DB path: `--db` flag / `SWITCHBOARD_DB` env / `./switchboard.db` (gitignored).
   - Success: no/invalid key → 401; valid key passes; DB holds only hashes; tests. ✅
   - Depends on: 1
3. **Model aliases + routing config** — ✅ DONE 2026-07-06 — YAML config
   (`src/switchboard/config.py`, template `switchboard.example.yaml`): `aliases:`
   → ordered deployment list `{provider, model, base_url, api_key_env}`.
   Loaded/validated in lifespan startup (`SWITCHBOARD_CONFIG` env, default
   `./switchboard.yaml`, gitignored) — bad config aborts uvicorn with a
   ConfigError naming the exact path (`aliases.fast[0].base_url`). Handler
   resolves `model` → first deployment: rewrites to the real model, targets the
   deployment's base_url, injects `Bearer $<api_key_env>` when declared.
   `SWITCHBOARD_UPSTREAM` removed. Providers now: ollama/openai/deepinfra
   (all OpenAI-compatible passthrough); anthropic joins in slice 4.
   - Success: `model: "fast"` hits Ollama deployment (verified live against
     local Ollama, stream + non-stream); unknown alias → 404 with clear error;
     config validated at startup; tests. ✅
   - Depends on: 1
4. **Anthropic adapter** — ✅ DONE 2026-07-06 — hand-written translation layer
   (`src/switchboard/adapters/anthropic.py`, no litellm): OpenAI chat-completions
   ⇄ Anthropic Messages API. Request: `role:"system"` messages hoisted to a
   top-level `system` string, `max_tokens` defaulted (Anthropic requires it),
   `temperature`/`top_p`/`stop`→`stop_sequences` mapped, real model substituted
   for the alias. Non-stream response: `content` blocks + `stop_reason` +
   `usage.{input,output}_tokens` → OpenAI `choices[0].message` + `finish_reason`
   (mapped, unknown→`stop`) + `usage.{prompt,completion,total}_tokens`. Stream:
   Anthropic named SSE events → OpenAI `chat.completion.chunk`s — `message_start`
   yields the role chunk + captures `input_tokens`, `content_block_delta` yields
   content, `message_delta` yields the `finish_reason` chunk **and** a trailing
   usage-only chunk (mirrors `stream_options.include_usage`) carrying
   prompt+completion tokens, `message_stop` → `[DONE]`; unknown events (e.g.
   `ping`) ignored. **Usage is never dropped in either mode.** Auth: real key
   sent as `x-api-key` + `anthropic-version` header; the client's virtual key is
   never forwarded. Errors: Anthropic's `{error:{type,message}}` → the gateway's
   OpenAI-style envelope, status preserved (fails back to a generic message).
   Wired into `app.py` (`_proxy_anthropic`): an `anthropic`-provider deployment
   is translated, all other providers stay passthrough. Tests: unit
   (`tests/test_anthropic_adapter.py`) over recorded Anthropic-shaped fixtures
   (`tests/fixtures/anthropic_message.json`, `anthropic_stream.sse`) + integration
   (`tests/test_anthropic_routing.py`) driving the live app against a fake
   Anthropic upstream, stream over real sockets. `example.yaml` documents the
   `claude` alias.
   - Success: same client code, alias mapped to a Claude model, works streaming +
     non-streaming; token usage recorded correctly; tests with recorded fixtures. ✅
   - Depends on: 3
5. **Hosted OpenAI-compatible adapter (DeepInfra)** — ✅ DONE 2026-07-06 —
   near-passthrough with key injection + base_url swap (already the generic
   OpenAI-compatible path from slice 3; `deepinfra`/`openai` providers go
   straight through). What slice 5 adds: on a **streaming** request to a hosted
   provider, the gateway injects `stream_options: {include_usage: true}` into
   the upstream body so the token usage survives the stream — the pure
   `build_openai_payload` (`app.py`) rewrites the alias→real model and merges
   include_usage into any client-supplied `stream_options`, always winning on
   `include_usage` (the gateway needs the counts for slice 6 cost, regardless of
   what the client asked). Gated to providers that support it
   (`STREAM_USAGE_PROVIDERS = {openai, deepinfra}`); **Ollama is left untouched**
   (its /v1 doesn't honour it). Tests (`tests/test_openai_compatible.py`): unit
   over `build_openai_payload` (rewrite, inject-for-hosted, skip-for-ollama,
   merge-and-win, no-mutate, non-stream-untouched) + end-to-end through the app
   against a recording mock DeepInfra upstream (non-stream completion + key
   injected; streamed request asks for usage AND the usage-bearing chunk passes
   through unmodified; Ollama stream gets no stream_options).
   - Success: alias routed to DeepInfra returns a real completion; tests. ✅
     tests green (68 passing, ruff clean). **Real-DeepInfra manual check
     deferred** — no key on hand / avoids spend, mirroring slice 4's deferred
     real-Anthropic smoke test; the mocked-upstream integration test exercises
     the full wiring (key injection, base_url swap, stream usage passthrough).
   - Depends on: 3
6. **Cost tracking + budgets + rate limits** — ✅ DONE 2026-07-06 — static
   pricing table (`src/switchboard/pricing.py`): `PRICING` maps a deployment's
   *real* model name → USD/MTok (input+output), and the pure `compute_cost`
   prices a request's OpenAI-shaped `usage`; unknown models / Ollama are $0
   (never an error). Usage is read in both modes: `usage_from_completion` for
   non-stream bodies, and `UsageCapture` (incremental SSE scanner, buffers only
   across `\n\n` boundaries) taps the trailing usage chunk of a passthrough or
   Anthropic-translated stream — the dispatcher's `stream_options.include_usage`
   (slice 5) guarantees hosted streams carry it, and the Anthropic adapter
   already emits it. Cost is added to the key via **atomic** `record_spend`
   (`keys.py`: single `spent_usd = spent_usd + ?` UPDATE under SQLite's write
   lock + a busy timeout, so concurrent increments never lose a write; the
   route awaits it off the event loop via `run_in_threadpool`). **Enforcement**
   (`app.py`, after auth, before upstream work): a key over `budget_usd` →
   `429 budget_exceeded` (budget checked first, no side effect, so it doesn't
   burn a rate slot); over `rpm_limit` → `429 rate_limit_exceeded` via an
   in-process sliding-window `RateLimiter` (`ratelimit.py`, keyed by key-hash,
   `time.monotonic()` injected, thread-safe). Budget blocks *after* spend
   crosses the line (cost is only known post-response — standard gateway
   semantics; one request may tip slightly over). **`GET /spend`** (root route,
   same `require_api_key` dep) returns the authenticated key's own
   `{name, spent_usd, budget_usd, remaining_usd, rpm_limit}` — each key sees
   only itself. Tests: pure (`test_pricing.py`: cost math, unknown/free models,
   `UsageCapture` incl. split-chunk reassembly; `test_ratelimit.py`: window
   slide, per-key isolation, no-slot-on-reject) + end-to-end
   (`test_cost_tracking.py`: non-stream + streamed accrual, `/spend` == sum of
   N requests, $0.01 budget → 429 after exhaustion, rpm 429, `/spend` auth +
   zero-state, and a `ThreadPoolExecutor` concurrency test proving 100 parallel
   increments all land).
   - Success: test key with $0.01 budget → 429 after exhaustion; rpm limit
     enforced; `/spend` matches sum of logged requests; concurrency test proves
     atomic increments; pytest (95) + ruff green. ✅ **Real-provider cost
     verified only against mocked upstreams** (no keys on hand), mirroring the
     deferred real smoke tests in slices 4/5 — the end-to-end suite exercises
     the full wiring (usage read from body + stream, pricing, atomic spend,
     budget/rpm gates, `/spend`).
   - Depends on: 2, 4 (needs usage from at least one real adapter)
7. **Fallback chains + retries** — ✅ DONE 2026-07-06 — an alias is now a
   *chain*, not a single deployment: `RoutingConfig.chain(alias)` returns the
   full ordered tuple and the `/v1/chat/completions` handler (`app.py`) walks
   it, advancing to the next deployment on a **retriable** failure. Retriable =
   upstream **429 or 5xx**, or a **transport error** (timeout/connect —
   `httpx.HTTPError`), plus a request-time **missing `api_key_env`** (so a
   healthy fallback can still serve if the env changed under a running process).
   Non-retriable outcomes short-circuit: a **success** or a **4xx the caller
   caused** (e.g. 400/404) is returned as-is, its body unchanged, without
   trying the fallback — another provider won't fix a bad request. The two
   per-deployment attempt fns (`_attempt_openai`, `_attempt_anthropic`) raise
   `NextDeployment` (carrying the `Response` to return if it's the last link +
   a short reason) on a retriable failure; the loop catches it, `logger.warning`s
   the failure, and continues. **Streaming falls back on the response *head***:
   the passthrough/Anthropic attempt inspects the status before committing to
   the byte stream (`client.send(stream=True)` then `aread()`+`aclose()` on a
   retriable status), so a 500 on a stream request still fails over — but once
   bytes start flowing to the client, a mid-stream failure can't be retried
   (accepted). An **exhausted chain returns the last real upstream error**
   (`last.response`) — the provider's 503 body, or a 502 `upstream_error` for
   transport failures — never a synthetic one. **Logging** is the "mark attempt
   in log" mechanism until slice 8's SQLite request log: `logger =
   getLogger("switchboard.app")` emits a `warning` per failed deployment and an
   `info` naming the deployment that served after fallback (`served by fallback
   deployment N/M …`), plus an `error` when all fail. Per-deployment cost
   recording is bound by `record_for(deployment)` (each deployment's real model
   prices its own usage). Tests (`tests/test_fallback.py`): Ollama-down →
   DeepInfra fallback serves with its key injected (the headline case),
   429/5xx/connect-error fallback, non-retriable 4xx **not** retried, no
   fallback when primary succeeds, exhausted chain returns last error
   (503 / 502-transport), streaming fallback on 5xx, and failure+fallback
   visible via `caplog`.
   - Success: with Ollama stopped, alias with DeepInfra fallback still serves the
     request; failure + fallback visible in log; tests simulate upstream failure. ✅
     pytest (104) + ruff green. Exercised against mocked upstreams (MockTransport
     routing by host), mirroring the deferred real-provider smoke tests in 4/5/6.
   - Depends on: 3, 5
8. **Request logging + observability** — ✅ DONE 2026-07-06 — a per-request
   record (`src/switchboard/reqlog.py`, `requests` table in the same
   `SWITCHBOARD_DB` SQLite file as the keys): `{ts, key_hash, alias, provider,
   model, prompt_tokens, completion_tokens, cost_usd, latency_ms, status,
   fallback_used}`. The "deployment" is stored as its `(provider, real-model)`
   pair — `model` is the same real model name that priced the request in
   `pricing.py`, so the per-model breakdown reconciles with cost exactly.
   **Exactly one row per dispatched request**, written off the event loop
   (`run_in_threadpool`, append-only, best-effort — never blocks/breaks
   dispatch): a served **200** logs via the `record` post-hook (which already
   billed the usage) — inline for non-stream, **when the stream drains** for
   stream, so streamed and non-streamed both log once; a terminal **non-200**
   (a non-retriable upstream 4xx, or an exhausted fallback chain returning the
   last error) is logged by the dispatch loop instead. `fallback_used` = the
   served/last-tried deployment was past the primary (`index > 0`); `latency_ms`
   is total serve time (until stream drain). **Pre-dispatch rejections
   (malformed body → 400, unknown alias → 404, budget/rpm → 429) are
   deliberately NOT logged** — they never reached an upstream, carry no
   deployment/tokens/cost, and would pollute the spend breakdowns; the request
   log is a *dispatch* log. **`GET /spend`** grows two breakdowns for the
   authenticated key (pure SQL `GROUP BY`, scoped to `key_hash` so each key
   still sees only itself): `daily` (per UTC calendar day from the ISO `ts`,
   oldest first) and `by_model` (per real model, costliest first) — each
   `{requests, cost_usd, prompt_tokens, completion_tokens}`. The slice-6
   `{name, spent_usd, budget_usd, remaining_usd, rpm_limit}` fields are
   unchanged. `list_requests(db, key_hash?)` exposes the raw log for tests +
   operator inspection. Tests (`tests/test_reqlog.py`): unit over the store
   (log/list roundtrip, daily + by_model aggregates, per-key scoping, empty
   state, null-model→"unknown") + end-to-end (non-stream / stream / free-model /
   failed-chain / fallback-success / non-retriable-4xx each write exactly one
   correct record; `/spend` breakdowns are sane and reconcile with `spent_usd`;
   breakdown is per-key).
   - Success: every request (incl. streamed + failed) produces one correct record;
     breakdown endpoint returns sane aggregates; tests. ✅ pytest (118) + ruff
     green. Exercised against mocked upstreams, mirroring the deferred
     real-provider smoke tests in 4/5/6/7.
   - Depends on: 6
9. **Deploy to VPS** — DECIDE VPS (Hetzner CAX21 vs Contabo SG — see Context);
   Docker Compose (gateway + Ollama + Caddy TLS); pull a 3B model; subdomain via
   GoDaddy DNS (`/vercel-domain-setup` skill knows the DNS tooling); firewall:
   only 80/443 (+SSH) exposed; Ollama not directly reachable.
   - Success: HTTPS request from laptop with a virtual key returns a completion
     from the internet; direct Ollama port from outside times out; reboot →
     services come back (restart policy).
   - Depends on: 1–8
   - **IN PROGRESS 2026-07-06** — deploy stack authored + **locally build-verified**
     (Colima): `Dockerfile` (uv, src layout), `docker-compose.yml` (Caddy→gateway→
     Ollama; only Caddy publishes 80/443; gateway+ollama internal-only; named
     volumes for the SQLite DB, Ollama models, Caddy certs; `restart: unless-stopped`
     everywhere; a one-shot idempotent `ollama-pull`), `deploy/Caddyfile` (auto-TLS +
     SSE `flush_interval -1`), `deploy/switchboard.prod.yaml` (Ollama at
     `http://ollama:11434/v1`), `.env.example`, `deploy/setup-firewall.sh` (ufw
     22/80/443 + the Docker-bypasses-ufw caveat), and `deploy/README.md` (runbook +
     the three success checks). Verified: image builds, container boots + loads the
     prod config + fails closed (401 without a key). **BLOCKED on the VPS decision**
     (needs David's sign-off + account) and then the live deploy (SSH + GoDaddy A
     record + `compose up`). See the slice-9 decisions-log entry for the
     recommendation.
10. **First real consumers** — point one Pi Telegram bot and one Vercel app at
    the gateway with their own virtual keys; write the integration README section.
    - Success: both work end-to-end in production via the gateway; their spend is
      visible and attributed per key in `/spend`.
    - Depends on: 9

## Risks / open questions

- **Anthropic SSE → OpenAI chunk translation** is the highest-risk code (slice 4);
  usage arrives in a final event and must not be dropped. ✅ RESOLVED 2026-07-06 —
  `message_delta`'s `output_tokens` (+ `message_start`'s `input_tokens`) are
  captured and re-emitted as a trailing usage-only chunk; covered by unit tests
  over recorded Anthropic-shaped SSE fixtures + a live integration test. Not yet
  smoke-tested against the real api.anthropic.com (no key / avoids spend); the
  fixtures mirror Anthropic's documented event shapes.
- **Streamed-response cost capture** (slice 6): for OpenAI-compatible upstreams,
  need `stream_options: {include_usage: true}` or token estimation fallback.
  ✅ PARTLY ADDRESSED 2026-07-06 (slice 5) — the gateway now injects
  `stream_options.include_usage` on streamed requests to hosted providers
  (deepinfra/openai), so their streams carry a final usage chunk. Slice 6 still
  needs to (a) *read* that usage chunk from the passthrough stream to compute
  cost, and (b) provide a token-estimation fallback for Ollama, which doesn't
  emit usage.
  ✅ RESOLVED 2026-07-06 (slice 6, part a) — `UsageCapture` taps the trailing
  usage chunk of the passthrough/translated stream (buffering only across SSE
  event boundaries) and the route bills it once the stream drains. Part (b) is
  **deliberately not built**: Ollama is priced at $0 (self-hosted, the box is
  the only cost — see decisions log), so a missing usage chunk costs nothing to
  miss; a token-estimation fallback would add complexity for a $0 lane. If a
  paid provider ever fails to emit usage, that request is simply unbilled
  (fails open on cost, never on serving).
- **Public endpoint abuse**: fail-closed auth + rate-limit-before-auth; verify at
  deploy slice with `/optimize-public-site`-style checks.
- **8GB shared-CPU box running Ollama + gateway + Caddy**: fine on paper (3B Q4
  ≈ 2–3GB RAM); confirm tokens/sec acceptable at deploy slice — if not, drop to
  3B-only and lean on DeepInfra lane.
- **VPS choice** deliberately deferred to slice 9 (Hetzner reliability vs Contabo
  SG latency/price). ⏳ 2026-07-06 — **recommendation made, awaiting David's
  sign-off + account** (see slice-9 decisions-log entry). Deploy stack is authored
  + build-verified; the live deploy is the only remaining blocker.

## Decisions log

- 2026-07-06 — Build own gateway rather than self-host LiteLLM — portfolio +
  learning value; LiteLLM remains the reference design.
- 2026-07-06 — Python + FastAPI — AI-infra standard, matches David's Python work.
- 2026-07-06 — Budget ~$0–10/mo → CPU VPS + small models; hosted open-model APIs
  (DeepInfra) are the cheap-capable lane; no 24/7 GPU.
- 2026-07-06 — Name: switchboard.
- 2026-07-06 — Repo private until v1, then public-launch-prep.
- 2026-07-06 — VPS decision deferred to deploy slice; build locally first.
- 2026-07-06 — Virtual keys hashed with **unsalted SHA-256**: keys are high-entropy
  random tokens (`sb-` + 32 url-safe bytes), so dictionary/rainbow attacks don't
  apply and the hash doubles as an indexed O(1) lookup key (same call LiteLLM makes).
- 2026-07-06 — Revoke keeps the row and stamps `revoked_at` (spend history survives
  for slices 6/8); a **partial unique index** on live names allows revoke-then-
  recreate rotation under the same name.
- 2026-07-06 — Fail-closed semantics: key-store *error* → 503 `auth_unavailable_error`
  (never proxied); absent DB is just an empty store → 401 like any unknown key.
- 2026-07-06 — Routing config validation is strict + startup-loud: unknown
  deployment fields are rejected (so a real key pasted as `api_key:` fails
  loudly instead of being silently accepted), and a declared `api_key_env`
  whose env var is unset aborts startup (that deployment could never serve).
  Config loads in lifespan startup, not import, so tests/imports need no file
  and `create_app(config=...)` injects.
- 2026-07-06 — Aliases are the only client-facing model names: requests naming
  a real upstream model directly get the same 404 as any unknown alias.
- 2026-07-06 — Hosted OpenAI-compatible providers (deepinfra/openai) stay on the
  generic passthrough — no separate adapter module — since they already speak
  the OpenAI chat format. The only translation is injecting
  `stream_options.include_usage` on streamed requests (gated to
  `STREAM_USAGE_PROVIDERS`), and the gateway *forces* it true (client can't opt
  out) because it needs the token counts for its own cost accounting. Ollama is
  excluded — its /v1 doesn't honour the flag.
- 2026-07-06 (slice 6) — Pricing is a small hand-maintained static table keyed
  by the deployment's *real* model name (not the alias, not the response's
  echoed model) → deterministic and independent of what the upstream reports.
  Unknown models and self-hosted Ollama price to **$0** rather than raising:
  hosted open models beat the CPU box on cost (per the hosting-economics note),
  so the Ollama lane is genuinely free to the operator, and a missing price row
  must never break the dispatch path.
- 2026-07-06 (slice 6) — Budget is enforced **before** the request (refuse once
  `spent_usd >= budget_usd`), not by pre-reserving cost — cost is only known
  after the response. So a key can tip *slightly* past its budget on the
  request that crosses the line, then 429s. This is the standard LiteLLM/Portkey
  semantics and avoids a two-phase reserve/settle; acceptable at personal scale.
- 2026-07-06 (slice 6) — Rate limiting is a per-key in-process sliding window
  (no Redis, single instance, per the storage decision). Checked after auth
  (the limit is per virtual key, so the key must be resolved first); budget is
  checked before it so an over-budget request doesn't consume a rate slot.
- 2026-07-06 (slice 6) — `GET /spend` is a **root** route (not `/v1/spend`)
  guarded by the same `require_api_key` dependency, and reports the
  authenticated key's *own* spend only. No admin/all-keys view in v1 — an
  operator reads all keys via `switchboard keys list` (CLI, direct DB). Keeps
  the endpoint a zero-trust self-introspection surface.
- 2026-07-06 (slice 7) — Fallback fires only on **429 / 5xx / transport error**
  (+ a request-time missing api-key env). A **4xx the caller caused** (400/404…)
  is returned as-is and does *not* fall back — another provider won't fix a bad
  request, and silently re-routing it would hide the client's error and burn a
  second upstream call. Streaming decides fallback from the **response head**
  only: a bad status before the first byte fails over, but a mid-stream failure
  can't be retried (would mean double-emitting to the client) — accepted at
  personal scale. An **exhausted chain returns the last real upstream error**,
  not a synthetic 502, so the caller sees the provider's actual status/body.
- 2026-07-06 (slice 7) — "Mark attempt in log" is done with Python `logging`
  (`switchboard.app` logger: warning per failed deployment, info naming the
  server after fallback), not a DB row — the SQLite per-request log with a
  `fallback-used` column is **slice 8**. Kept slice 7 to the routing/retry
  logic so 8 owns the persistence + `/spend` breakdowns.
- 2026-07-06 (slice 8) — The request log is a **dispatch** log: one row per
  request that actually reached the fallback loop. Pre-dispatch rejections
  (400 malformed body, 404 unknown alias, 429 budget/rpm) are **not** logged —
  they carry no deployment/tokens/cost and would pollute the per-model/daily
  spend breakdowns with zero-cost noise. "Every request (incl. streamed +
  failed) → one record" means every *dispatched* request; a served 200, a
  non-retriable upstream 4xx, and an exhausted chain each log exactly once.
- 2026-07-06 (slice 8) — Exactly-once is anchored on the single point where a
  request becomes terminal: a **200** is logged by the same `record` post-hook
  that bills it (so a stream logs when its usage-bearing final chunk drains, not
  before), and a **non-200** is logged by the dispatch loop. A client that
  disconnects mid-stream is neither billed nor logged (the generator aborts
  before the post-hook) — consistent with slice 6's billing, accepted at
  personal scale.
- 2026-07-06 (slice 8) — A "deployment" is stored as its `(provider, model)`
  pair, `model` being the deployment's **real** model — the same key
  `pricing.py` uses — so `by_model` cost sums reconcile with the key's running
  `spent_usd`. The log write is best-effort and off the event loop
  (`run_in_threadpool`, mirroring `record_spend`): it must never block or break
  the dispatch path.
- 2026-07-06 (slice 8) — `/spend` breakdowns stay **per-key** (same `key_hash`
  scoping + `require_api_key` dep as the slice-6 total): a key sees only its own
  daily/per-model spend. No all-keys observability view in v1 — an operator
  reads the raw table directly (or via `list_requests`), same posture as
  `switchboard keys list`.
- 2026-07-06 (slice 9) — **VPS recommendation: Hetzner CAX21** (€7.99/mo, 4×
  Ampere ARM vCPU / 8GB / 80GB, EU) over Contabo SG. ⏳ **PENDING David's sign-off
  + account** — this is a paid, outward-facing choice, so it's not committed
  unilaterally. Rationale: (a) Hetzner's ARM vCPUs are *dedicated*, so a 3B model
  is actually usable, vs Contabo's oversold shared cores (jittery CPU inference);
  (b) rock-solid network/reliability + clean snapshots/API matter for a portfolio
  piece that must not flap; (c) Contabo's one real edge — Singapore latency (~5ms
  vs ~160ms from SG) — is marginal here because LLM inference + hosted-provider
  round-trips dwarf the hop to the box, and the cheap-capable lane (DeepInfra) and
  Anthropic are geographically distributed anyway; (d) only ~€1–2/mo more. Fallback
  if the Pi→gateway hop ever proves to matter for UX: Contabo SG. Deploy is
  provider-agnostic (plain Docker Compose on Ubuntu), so switching is cheap.
- 2026-07-06 (slice 9) — **Isolation via the compose network, not just the
  firewall.** Ollama and the gateway declare **no published ports** — they live on
  the internal `switchboard` bridge, so Ollama is unreachable from outside the box
  *regardless* of the host firewall, and only Caddy (80/443) faces the internet.
  The ufw script + provider firewall are defense-in-depth. Noted the **Docker
  bypasses ufw** gotcha (published ports punch the iptables DOCKER chain): safe
  here only because nothing but Caddy is published; a provider-level firewall
  (Hetzner Cloud Firewall) is the un-bypassable layer.
- 2026-07-06 (slice 9) — **State on named volumes** (`gateway-data` for the SQLite
  DB, `ollama-models`, `caddy-data` for ACME certs) + `restart: unless-stopped`
  everywhere = reboot/redeploy survival without re-issuing certs or re-pulling the
  model. Model pull is a **one-shot idempotent** `ollama-pull` service (a present
  model is a no-op) rather than baked into the image, so the model isn't in the
  gateway image and swapping `OLLAMA_MODEL` needs no rebuild.
- 2026-07-06 (`/public-launch-prep`) — Added `CODEBASE.md` (gitignored repo map),
  open-source docs (`LICENSE`, README Installation/Usage/Contributing/Code of
  Conduct/Roadmap sections), and a source-level API-security hardening pass done
  ahead of the live deploy (no URL exists yet for a live audit): a `Content-Length`
  body-size cap (`SWITCHBOARD_MAX_BODY_BYTES`, default 5MB, app.py) against
  memory-exhaustion; `Cache-Control: private, no-store` + `X-Content-Type-Options`
  + `Referrer-Policy` on every gateway response (all of them are authed/per-key,
  never public/cacheable); upstream transport-error messages returned to the
  client were genericized (`"Upstream request failed."`) since the raw exception
  text could leak internal topology (e.g. the Docker-internal `ollama:11434`
  hostname) — full detail still reaches the operator via the existing
  `logger.warning`. At the Caddy edge: HSTS, `X-Frame-Options: DENY`, stripped
  `Server` header, and a static `/.well-known/security.txt` (RFC 9116). CORS,
  SSRF guards, and GraphQL protections were evaluated and found not applicable
  (server-to-server API, no user-supplied fetch targets, no GraphQL). Tests added
  in `tests/test_security_headers.py`. Repo has no GitHub remote yet, so `gh repo
  edit` description/topics were skipped — see the launch-prep summary for the
  suggested values.

## Verification

End-to-end, after slice 10:
1. From laptop: `curl -N https://<gateway-domain>/v1/chat/completions` with a test
   virtual key, `model: "fast"`, `stream: true` → streamed completion (Ollama lane).
2. Same call with alias mapped to Claude → streamed completion (Anthropic lane).
3. Stop Ollama on the VPS; repeat (1) with a fallback-configured alias → served by
   DeepInfra, fallback recorded.
4. Exhaust a $0.01-budget key → 429.
5. Trigger the Pi Telegram bot and the Vercel app; confirm both respond and
   `GET /spend` attributes their usage to their keys.
6. `pytest` green; CI green on GitHub.
