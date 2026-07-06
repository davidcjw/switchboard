"""Per-request log + spend breakdowns (slice 8).

Slice 6 tracks a running *total* spend on each key; slice 8 adds the granular
record behind it: one row per dispatched request — when, which key, which alias,
which deployment served it, latency, tokens in/out, cost, the HTTP status
returned, and whether a fallback was used. That log is what powers observability
and the `/spend` daily + per-model breakdowns.

The table lives in the same SQLite file as the key store (`SWITCHBOARD_DB`); a
request row is *append-only* and written best-effort off the event loop, so a
log write never blocks or breaks the dispatch path. A "deployment" is identified
by its (provider, real-model) pair — the same real model name that priced the
request in `pricing.py`, so the per-model breakdown lines up with cost exactly.
"""

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    key_hash TEXT NOT NULL,
    alias TEXT NOT NULL,
    provider TEXT,
    model TEXT,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    status INTEGER NOT NULL,
    fallback_used INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_requests_key ON requests(key_hash);
"""


@dataclass(frozen=True)
class RequestRecord:
    """One dispatched request's outcome. `provider`/`model` name the deployment
    that served it (or, on an exhausted chain, the last one tried); `model` is
    the deployment's *real* model — the key the per-model breakdown groups by."""

    ts: str
    key_hash: str
    alias: str
    provider: str | None
    model: str | None
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    latency_ms: int
    status: int
    fallback_used: bool


@contextmanager
def _db(db_path: str):
    # Same connection posture as the key store: wait on a locked DB (busy
    # timeout) rather than raise, and ensure the table exists on every connect
    # so a fresh DB needs no migration step.
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA)
        yield conn
        conn.commit()
    finally:
        conn.close()


def log_request(db_path: str, record: RequestRecord) -> None:
    """Append one request record (slice 8). Append-only; called off the event
    loop from the dispatch post-hook."""
    with _db(db_path) as conn:
        conn.execute(
            "INSERT INTO requests"
            " (ts, key_hash, alias, provider, model, prompt_tokens, completion_tokens,"
            "  cost_usd, latency_ms, status, fallback_used)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record.ts,
                record.key_hash,
                record.alias,
                record.provider,
                record.model,
                record.prompt_tokens,
                record.completion_tokens,
                record.cost_usd,
                record.latency_ms,
                record.status,
                int(record.fallback_used),
            ),
        )


def list_requests(db_path: str, key_hash: str | None = None) -> list[RequestRecord]:
    """All logged requests (newest first), optionally scoped to one key —
    for tests and operator inspection."""
    query = (
        "SELECT ts, key_hash, alias, provider, model, prompt_tokens, completion_tokens,"
        " cost_usd, latency_ms, status, fallback_used FROM requests"
    )
    params: tuple = ()
    if key_hash is not None:
        query += " WHERE key_hash = ?"
        params = (key_hash,)
    query += " ORDER BY id DESC"
    with _db(db_path) as conn:
        rows = conn.execute(query, params).fetchall()
    return [
        RequestRecord(
            ts=row["ts"],
            key_hash=row["key_hash"],
            alias=row["alias"],
            provider=row["provider"],
            model=row["model"],
            prompt_tokens=row["prompt_tokens"],
            completion_tokens=row["completion_tokens"],
            cost_usd=row["cost_usd"],
            latency_ms=row["latency_ms"],
            status=row["status"],
            fallback_used=bool(row["fallback_used"]),
        )
        for row in rows
    ]


# Grouped aggregate columns shared by both breakdowns.
_AGG = (
    "COUNT(*) AS requests,"
    " COALESCE(SUM(cost_usd), 0) AS cost_usd,"
    " COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,"
    " COALESCE(SUM(completion_tokens), 0) AS completion_tokens"
)


def spend_breakdown(db_path: str, key_hash: str) -> dict:
    """One key's spend sliced two ways (slice 8), for `GET /spend`:

    - `daily`: per calendar day (UTC, from the ISO `ts`), oldest first.
    - `by_model`: per real model that served the key's requests, costliest first.

    Both count *every* logged request (including failed and free ones) and sum
    the same `cost_usd` the key's running spend was incremented by, so the
    breakdown reconciles with the top-level total."""
    with _db(db_path) as conn:
        daily = conn.execute(
            f"SELECT substr(ts, 1, 10) AS date, {_AGG}"
            " FROM requests WHERE key_hash = ? GROUP BY date ORDER BY date",
            (key_hash,),
        ).fetchall()
        by_model = conn.execute(
            f"SELECT model, {_AGG}"
            " FROM requests WHERE key_hash = ? GROUP BY model"
            " ORDER BY cost_usd DESC, requests DESC",
            (key_hash,),
        ).fetchall()
    return {
        "daily": [dict(row) for row in daily],
        "by_model": [{**dict(row), "model": row["model"] or "unknown"} for row in by_model],
    }
