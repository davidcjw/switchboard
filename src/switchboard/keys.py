"""Virtual key store (slice 2): SQLite-backed, hashed-only at rest.

Keys are high-entropy random tokens, so an unsalted SHA-256 is safe (nothing to
dictionary-attack) and gives an indexed O(1) lookup. The plaintext exists only
in `create_key`'s return value — it is never stored or logged.
"""

import hashlib
import os
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

KEY_PREFIX = "sb-"
DEFAULT_DB = "switchboard.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS keys (
    key_hash TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    budget_usd REAL,
    spent_usd REAL NOT NULL DEFAULT 0,
    rpm_limit INTEGER,
    created_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_keys_live_name
    ON keys(name) WHERE revoked_at IS NULL;
"""


@dataclass(frozen=True)
class ApiKey:
    key_hash: str
    name: str
    budget_usd: float | None
    spent_usd: float
    rpm_limit: int | None
    created_at: str
    revoked_at: str | None


def db_path_from_env() -> str:
    return os.environ.get("SWITCHBOARD_DB", DEFAULT_DB)


def generate_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode()).hexdigest()


@contextmanager
def _db(db_path: str):
    # timeout: wait for a locked DB rather than raising, so concurrent spend
    # increments serialize instead of erroring under load (slice 6).
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA)
        yield conn
        conn.commit()
    finally:
        conn.close()


def _row_to_key(row: sqlite3.Row) -> ApiKey:
    return ApiKey(**dict(row))


def create_key(
    db_path: str,
    name: str,
    budget_usd: float | None = None,
    rpm_limit: int | None = None,
) -> str:
    """Create a key and return its plaintext — the only time it is visible."""
    plaintext = generate_key()
    with _db(db_path) as conn:
        try:
            conn.execute(
                "INSERT INTO keys (key_hash, name, budget_usd, rpm_limit, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    hash_key(plaintext),
                    name,
                    budget_usd,
                    rpm_limit,
                    datetime.now(UTC).isoformat(),
                ),
            )
        except sqlite3.IntegrityError:
            raise ValueError(f"An active key named '{name}' already exists.") from None
    return plaintext


def list_keys(db_path: str) -> list[ApiKey]:
    with _db(db_path) as conn:
        rows = conn.execute("SELECT * FROM keys ORDER BY created_at").fetchall()
    return [_row_to_key(row) for row in rows]


def revoke_key(db_path: str, name: str) -> bool:
    """Revoke the active key named `name`; returns False if there is none."""
    with _db(db_path) as conn:
        cursor = conn.execute(
            "UPDATE keys SET revoked_at = ? WHERE name = ? AND revoked_at IS NULL",
            (datetime.now(UTC).isoformat(), name),
        )
    return cursor.rowcount > 0


def lookup_key(db_path: str, key_hash: str) -> ApiKey | None:
    with _db(db_path) as conn:
        row = conn.execute("SELECT * FROM keys WHERE key_hash = ?", (key_hash,)).fetchone()
    return _row_to_key(row) if row else None


def record_spend(db_path: str, key_hash: str, cost_usd: float) -> None:
    """Atomically add `cost_usd` to a key's running spend (slice 6).

    A single `spent_usd = spent_usd + ?` UPDATE is atomic within SQLite's write
    lock, and writers serialize, so concurrent increments never lose a write
    (the busy timeout makes them wait rather than raise). No-op for a
    non-positive cost so a free or unpriced run doesn't touch the row."""
    if cost_usd <= 0:
        return
    with _db(db_path) as conn:
        conn.execute(
            "UPDATE keys SET spent_usd = spent_usd + ? WHERE key_hash = ?",
            (cost_usd, key_hash),
        )
