"""OpenAI-compatible gateway: alias routing to upstreams, behind virtual-key auth.

Slice 1 built the transparent passthrough core; slice 2 gates every /v1 route
behind Bearer auth against the SQLite key store (fail closed on store errors);
slice 3 replaces the single fixed upstream with the YAML routing config — the
request's `model` field names an alias, resolved to a deployment (base_url +
real model + key env var). Slice 4 adds the Anthropic adapter: ollama/openai/
deepinfra are all OpenAI-compatible and go straight through, but an
"anthropic" deployment is translated to/from the Messages API by
`adapters/anthropic.py`. Slice 5 keeps the hosted OpenAI-compatible providers
(deepinfra/openai) on that passthrough but injects
`stream_options.include_usage` on streamed requests so usage survives the
stream. Slice 6 layers cost tracking on top: every request's token usage —
streamed or not — is priced (`pricing.py`) and atomically added to the key's
spend; a request is refused with 429 once the key's budget or per-minute rate
is exhausted; `GET /spend` reports a key's own spend. Slice 7 makes an alias a
*fallback chain*: on a retriable upstream failure (429/5xx/timeout) the router
advances to the next deployment in the chain, logging each failure and the
deployment that ultimately served. Slice 8 persists one request-log row per
dispatched request (`reqlog.py`) — streamed, non-streamed, or failed — and grows
`GET /spend` with daily + per-model breakdowns computed from that log.
"""

import json
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from .adapters import anthropic as anthropic_adapter
from .config import Deployment, RoutingConfig, config_path_from_env, load_config
from .keys import ApiKey, db_path_from_env, hash_key, lookup_key, record_spend
from .pricing import UsageCapture, compute_cost, usage_from_completion
from .ratelimit import RateLimiter
from .reqlog import RequestRecord, log_request, spend_breakdown

# Hosted OpenAI-compatible providers whose streaming API honours
# stream_options.include_usage — i.e. emits a final usage-bearing chunk so the
# token counts survive streaming (slice 6 reads them for cost). Ollama's /v1
# endpoint does not, so we don't request it there ("where supported").
STREAM_USAGE_PROVIDERS = frozenset({"openai", "deepinfra"})

# Cap request bodies so an unbounded JSON payload can't exhaust memory on the
# single-instance box (checked via Content-Length; a client that omits it and
# streams a huge chunked body isn't caught here, but every real OpenAI-format
# client sends Content-Length on a JSON POST).
MAX_BODY_BYTES = int(os.environ.get("SWITCHBOARD_MAX_BODY_BYTES", 5_000_000))

logger = logging.getLogger(__name__)


def is_retriable_status(status_code: int) -> bool:
    """Upstream statuses that warrant trying the next deployment in the chain
    (slice 7): rate-limit (429) and server faults (5xx). Other 4xx are the
    caller's fault — another provider won't fix them, so they pass straight
    back."""
    return status_code == 429 or status_code >= 500


def _usage_int(usage: dict | None, field: str) -> int:
    """A non-negative token count from an OpenAI-shaped usage dict; 0 for a
    missing/absent/garbled value (the request log records tokens, never fails)."""
    if not usage:
        return 0
    try:
        return max(0, int(usage.get(field) or 0))
    except (TypeError, ValueError):
        return 0


def _elapsed_ms(start: float) -> int:
    return max(0, int((time.monotonic() - start) * 1000))


class NextDeployment(Exception):
    """Signals a retriable upstream failure: the router should try the next
    deployment in the alias chain. Carries the `Response` to return should this
    turn out to be the last link, plus a short `reason` for the fallback log."""

    def __init__(self, response: Response, reason: str):
        self.response = response
        self.reason = reason


def error_response(
    status_code: int, message: str, error_type: str, code: str | None = None
) -> JSONResponse:
    # OpenAI-style error envelope so clients see a familiar shape.
    return JSONResponse(
        status_code=status_code,
        content={"error": {"message": message, "type": error_type, "code": code}},
    )


def build_openai_payload(payload: dict, deployment: Deployment) -> dict:
    """Upstream body for an OpenAI-compatible deployment: swap the alias for the
    deployment's real model and, on a streaming request to a provider that
    supports it, force stream_options.include_usage so usage survives streaming.

    Merges into any client-supplied stream_options rather than clobbering it,
    and always wins on include_usage — the gateway needs the token counts for
    its own cost accounting regardless of what the client asked for."""
    upstream = {**payload, "model": deployment.model}
    if payload.get("stream") and deployment.provider in STREAM_USAGE_PROVIDERS:
        opts = payload.get("stream_options")
        opts = dict(opts) if isinstance(opts, dict) else {}
        opts["include_usage"] = True
        upstream["stream_options"] = opts
    return upstream


class AuthError(Exception):
    def __init__(self, status_code: int, message: str, error_type: str):
        self.status_code = status_code
        self.message = message
        self.error_type = error_type


async def _stream_with_cost(
    source: AsyncIterator[bytes], record
) -> AsyncIterator[bytes]:
    """Pass SSE bytes straight through, then bill the stream's final usage.

    Wraps a passthrough (or translated) byte stream, taps the trailing
    usage-bearing chunk via `UsageCapture`, and once the stream drains normally
    awaits `record(usage)` to price + persist the spend. A client disconnect
    aborts the generator before `record`, so partial streams simply aren't
    billed — acceptable, and it never blocks the bytes reaching the client."""
    capture = UsageCapture()
    async for chunk in source:
        capture.feed(chunk)
        yield chunk
    await record(capture.usage)


async def _attempt_anthropic(
    client: httpx.AsyncClient, deployment, payload: dict, real_key: str | None, record
) -> Response:
    """Try one Anthropic deployment: translate request/response(/stream) at the
    boundary instead of passing bytes straight through. `record(usage)` bills
    the OpenAI-shaped usage — the trailing stream chunk, or the non-stream
    response's usage block. Raises `NextDeployment` on a retriable failure
    (429/5xx/transport) so the router can fall back."""
    headers = anthropic_adapter.build_headers(real_key or "")
    anthropic_payload = anthropic_adapter.to_anthropic_request(payload, deployment.model)
    url = f"{deployment.base_url.rstrip('/')}/messages"
    chat_id = f"chatcmpl-{uuid.uuid4().hex}"
    try:
        if payload.get("stream"):
            upstream = await client.send(
                client.build_request("POST", url, json=anthropic_payload, headers=headers),
                stream=True,
            )
            if upstream.status_code >= 400:
                body = await upstream.aread()
                await upstream.aclose()
                message, error_type = anthropic_adapter.to_openai_error(
                    upstream.status_code, body
                )
                response = error_response(upstream.status_code, message, error_type)
                if is_retriable_status(upstream.status_code):
                    raise NextDeployment(response, f"HTTP {upstream.status_code}")
                return response
            translated = anthropic_adapter.translate_stream(
                upstream.aiter_lines(), chat_id, deployment.model
            )
            return StreamingResponse(
                _stream_with_cost(translated, record),
                status_code=200,
                media_type="text/event-stream",
                background=BackgroundTask(upstream.aclose),
            )
        upstream = await client.post(url, json=anthropic_payload, headers=headers)
        if upstream.status_code >= 400:
            message, error_type = anthropic_adapter.to_openai_error(
                upstream.status_code, upstream.content
            )
            response = error_response(upstream.status_code, message, error_type)
            if is_retriable_status(upstream.status_code):
                raise NextDeployment(response, f"HTTP {upstream.status_code}")
            return response
        openai_response = anthropic_adapter.to_openai_response(upstream.json())
        await record(openai_response.get("usage"))
        return Response(
            content=json.dumps(openai_response),
            status_code=200,
            media_type="application/json",
        )
    except httpx.HTTPError as exc:
        # The exception text can contain the upstream's internal host/port
        # (e.g. the Docker-internal "ollama:11434"); log that detail server-side
        # only (the dispatch loop's warning uses `.reason`) and keep the
        # client-facing message generic.
        raise NextDeployment(
            error_response(502, "Upstream request failed.", "upstream_error"),
            f"transport error: {exc}",
        ) from exc


async def _attempt_openai(
    client: httpx.AsyncClient, deployment: Deployment, payload: dict, real_key: str | None, record
) -> Response:
    """Try one OpenAI-compatible deployment (ollama/openai/deepinfra passthrough).
    The upstream sees the deployment's real model, never the alias; streaming
    requests to hosted providers also get include_usage so the token counts
    survive the stream. Raises `NextDeployment` on a retriable failure
    (429/5xx/transport) so the router can fall back."""
    upstream_payload = build_openai_payload(payload, deployment)
    headers = {"Authorization": f"Bearer {real_key}"} if real_key else {}
    url = f"{deployment.base_url.rstrip('/')}/chat/completions"
    try:
        if payload.get("stream"):
            upstream = await client.send(
                client.build_request("POST", url, json=upstream_payload, headers=headers),
                stream=True,
            )
            # Decide fallback from the response head before committing to the
            # stream — once bytes start flowing to the client we can't retry.
            if is_retriable_status(upstream.status_code):
                body = await upstream.aread()
                await upstream.aclose()
                raise NextDeployment(
                    Response(
                        content=body,
                        status_code=upstream.status_code,
                        media_type=upstream.headers.get("content-type", "application/json"),
                    ),
                    f"HTTP {upstream.status_code}",
                )
            # Pass SSE bytes through chunk-by-chunk as the upstream emits them
            # (aiter_bytes never accumulates the body); the wrapper taps the
            # final usage chunk to bill the stream.
            return StreamingResponse(
                _stream_with_cost(upstream.aiter_bytes(), record),
                status_code=upstream.status_code,
                media_type=upstream.headers.get("content-type", "text/event-stream"),
                background=BackgroundTask(upstream.aclose),
            )
        upstream = await client.post(url, json=upstream_payload, headers=headers)
        if is_retriable_status(upstream.status_code):
            raise NextDeployment(
                Response(
                    content=upstream.content,
                    status_code=upstream.status_code,
                    media_type=upstream.headers.get("content-type", "application/json"),
                ),
                f"HTTP {upstream.status_code}",
            )
        if upstream.status_code == 200:
            await record(usage_from_completion(upstream.content))
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type", "application/json"),
        )
    except httpx.HTTPError as exc:
        raise NextDeployment(
            error_response(502, "Upstream request failed.", "upstream_error"),
            f"transport error: {exc}",
        ) from exc


def require_api_key(request: Request) -> None:
    """Bearer auth against the key store. Sync on purpose: FastAPI runs sync
    dependencies in its threadpool, keeping the sqlite call off the event loop."""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        raise AuthError(
            401,
            "Provide an API key via 'Authorization: Bearer <key>'.",
            "authentication_error",
        )
    try:
        key = lookup_key(request.app.state.db_path, hash_key(token))
    except Exception as exc:
        # Fail closed: a broken key store must never let a request through.
        raise AuthError(
            503, "Key store unavailable; request refused.", "auth_unavailable_error"
        ) from exc
    if key is None or key.revoked_at is not None:
        raise AuthError(401, "Invalid or revoked API key.", "authentication_error")
    request.state.api_key = key


def create_app(
    client: httpx.AsyncClient | None = None,
    db_path: str | None = None,
    config: RoutingConfig | None = None,
) -> FastAPI:
    """Build the gateway app. Pass `client` to inject a fake upstream in tests,
    `db_path` to point auth at a test key store, `config` to inject routing.

    Without an injected `config`, the YAML config is loaded (and validated) in
    lifespan startup — not here — so importing this module never requires a
    config file, while a bad config still aborts server startup loudly."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if app.state.config is None:
            app.state.config = load_config(config_path_from_env())
        owned = app.state.client is None
        if owned:
            app.state.client = httpx.AsyncClient(
                # No read timeout: streamed generations can legitimately idle
                # between tokens for a long time on a small CPU box.
                timeout=httpx.Timeout(connect=5.0, read=None, write=30.0, pool=5.0),
            )
        try:
            yield
        finally:
            if owned:
                await app.state.client.aclose()
                app.state.client = None

    app = FastAPI(title="switchboard", lifespan=lifespan)
    app.state.client = client
    app.state.db_path = db_path or db_path_from_env()
    app.state.config = config
    # Per-key RPM counters live in-process (single instance, no Redis).
    app.state.rate_limiter = RateLimiter()

    @app.exception_handler(AuthError)
    async def auth_error(request: Request, exc: AuthError) -> JSONResponse:
        response = error_response(exc.status_code, exc.message, exc.error_type)
        if exc.status_code == 401:
            response.headers["WWW-Authenticate"] = "Bearer"
        return response

    @app.middleware("http")
    async def reject_oversized_body(request: Request, call_next):
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                oversized = int(content_length) > MAX_BODY_BYTES
            except ValueError:
                oversized = False
            if oversized:
                return error_response(
                    413, "Request body exceeds the size limit.", "invalid_request_error"
                )
        return await call_next(request)

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):
        # Every route here returns authed, per-key data (completions, spend) —
        # never a cacheable public asset — so a blanket no-store is correct.
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "private, no-store")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    # Every /v1 route MUST live on this router so it inherits auth.
    v1 = APIRouter(prefix="/v1", dependencies=[Depends(require_api_key)])

    @v1.post("/chat/completions")
    async def chat_completions(request: Request) -> Response:
        key: ApiKey = request.state.api_key
        # Latency clock for the slice-8 request log; measures total serve time
        # (for a stream, until it drains — the record is written then).
        start = time.monotonic()

        # Policy gate (slice 6), before any upstream work. Budget is checked
        # first (a read, no side effect), so an over-budget request doesn't
        # burn a rate slot. Cost is only known after the response, so budget
        # blocks the request *after* spend crosses the line — the standard
        # gateway semantics (one request may tip slightly over).
        if key.budget_usd is not None and key.spent_usd >= key.budget_usd:
            return error_response(
                429,
                f"Budget of ${key.budget_usd:g} exhausted (spent ${key.spent_usd:g}).",
                "rate_limit_error",
                code="budget_exceeded",
            )
        limiter: RateLimiter = request.app.state.rate_limiter
        if key.rpm_limit is not None and not limiter.allow(
            key.key_hash, key.rpm_limit, time.monotonic()
        ):
            return error_response(
                429,
                f"Rate limit of {key.rpm_limit} requests/minute exceeded.",
                "rate_limit_error",
                code="rate_limit_exceeded",
            )

        try:
            payload = await request.json()
        except ValueError:
            return error_response(400, "Request body must be valid JSON.", "invalid_request_error")
        if not isinstance(payload, dict):
            return error_response(
                400, "Request body must be a JSON object.", "invalid_request_error"
            )

        alias = payload.get("model")
        if not isinstance(alias, str) or not alias:
            return error_response(
                400, "Request body must include a 'model' string.", "invalid_request_error"
            )
        config: RoutingConfig = request.app.state.config
        chain = config.chain(alias)
        if not chain:
            return error_response(
                404,
                f"Unknown model alias '{alias}'."
                f" Configured aliases: {', '.join(sorted(config.aliases))}.",
                "invalid_request_error",
                code="model_not_found",
            )

        db_path: str = request.app.state.db_path
        client: httpx.AsyncClient = request.app.state.client

        def outcome_record(
            deployment: Deployment,
            index: int,
            status: int,
            usage: dict | None = None,
            cost: float = 0.0,
        ) -> RequestRecord:
            """Build the slice-8 request-log row for a terminal outcome. `index`
            gives fallback_used (a served/attempted deployment past the primary);
            `usage`/`cost` are set only on a billed 200, zero otherwise."""
            return RequestRecord(
                ts=datetime.now(UTC).isoformat(),
                key_hash=key.key_hash,
                alias=alias,
                provider=deployment.provider,
                model=deployment.model,
                prompt_tokens=_usage_int(usage, "prompt_tokens"),
                completion_tokens=_usage_int(usage, "completion_tokens"),
                cost_usd=cost,
                latency_ms=_elapsed_ms(start),
                status=status,
                fallback_used=index > 0,
            )

        def record_for(deployment: Deployment, index: int):
            """Post-hook bound to the served deployment (its real model prices
            the usage): bills the key AND appends the request-log record. Called
            exactly once per served 200 — inline for non-stream, when the stream
            drains for stream — so both log exactly once. Non-200 outcomes are
            logged by the dispatch loop instead. All writes run off the event
            loop; unknown/absent usage bills nothing but is still logged."""

            async def record(usage: dict | None) -> None:
                cost = compute_cost(deployment.model, usage) if usage else 0.0
                if cost > 0:
                    await run_in_threadpool(record_spend, db_path, key.key_hash, cost)
                await run_in_threadpool(
                    log_request, db_path, outcome_record(deployment, index, 200, usage, cost)
                )

            return record

        # Fallback chain (slice 7): walk the alias's deployments in order,
        # advancing to the next on a retriable failure (429/5xx/timeout). The
        # first non-retriable outcome — a success, or a 4xx the caller caused —
        # is returned. `last` holds the most recent retriable failure so an
        # exhausted chain returns a real upstream error, not a synthetic one.
        last: NextDeployment | None = None
        for index, deployment in enumerate(chain):
            # The real key comes from env at request time; the client's virtual
            # key is never forwarded (this request is built fresh, no incoming
            # headers).
            real_key = None
            if deployment.api_key_env:
                real_key = os.environ.get(deployment.api_key_env)
                if not real_key:
                    # Validated at startup; this catches env changing under a
                    # running process. Treat as retriable so a healthy fallback
                    # can still serve; if it's the last link, this 500 returns.
                    last = NextDeployment(
                        error_response(
                            500,
                            f"Deployment for '{alias}' is misconfigured:"
                            f" environment variable '{deployment.api_key_env}' is not set.",
                            "api_error",
                        ),
                        f"api key env '{deployment.api_key_env}' unset",
                    )
                    logger.warning(
                        "alias %r: deployment %d/%d (%s/%s) unavailable — %s",
                        alias, index + 1, len(chain),
                        deployment.provider, deployment.model, last.reason,
                    )
                    continue

            record = record_for(deployment, index)
            try:
                if deployment.provider == "anthropic":
                    response = await _attempt_anthropic(
                        client, deployment, payload, real_key, record
                    )
                else:
                    response = await _attempt_openai(
                        client, deployment, payload, real_key, record
                    )
            except NextDeployment as exc:
                last = exc
                logger.warning(
                    "alias %r: deployment %d/%d (%s/%s) failed — %s",
                    alias, index + 1, len(chain),
                    deployment.provider, deployment.model, exc.reason,
                )
                continue

            if index > 0:
                logger.info(
                    "alias %r: served by fallback deployment %d/%d (%s/%s) after %d failure(s)",
                    alias, index + 1, len(chain),
                    deployment.provider, deployment.model, index,
                )
            # A 200 is logged by `record` (it carries the usage/cost, and for a
            # stream fires only once the body drains). A non-retriable non-200
            # (e.g. an upstream 4xx the caller caused) is terminal but unbilled
            # and unlogged — record it here so every dispatched request logs
            # exactly once.
            if response.status_code != 200:
                await run_in_threadpool(
                    log_request, db_path, outcome_record(deployment, index, response.status_code)
                )
            return response

        # Every deployment in the chain failed in a retriable way; return the
        # last real upstream error (`last` is set — the chain is non-empty).
        # `deployment`/`index` hold the last one tried — log the failed outcome.
        logger.error("alias %r: all %d deployment(s) failed", alias, len(chain))
        await run_in_threadpool(
            log_request,
            db_path,
            outcome_record(deployment, index, last.response.status_code),
        )
        return last.response

    app.include_router(v1)

    @app.get("/spend", dependencies=[Depends(require_api_key)])
    async def spend(request: Request) -> JSONResponse:
        """A key's own spend against its budget (slice 6), plus slice-8
        `daily` and `by_model` breakdowns from the request log. Authenticated
        with the same key it reports on — each key sees only itself."""
        key: ApiKey = request.state.api_key
        remaining = None if key.budget_usd is None else max(0.0, key.budget_usd - key.spent_usd)
        breakdown = await run_in_threadpool(
            spend_breakdown, request.app.state.db_path, key.key_hash
        )
        return JSONResponse(
            {
                "name": key.name,
                "spent_usd": key.spent_usd,
                "budget_usd": key.budget_usd,
                "remaining_usd": remaining,
                "rpm_limit": key.rpm_limit,
                "daily": breakdown["daily"],
                "by_model": breakdown["by_model"],
            }
        )

    return app


app = create_app()
