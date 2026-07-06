"""Slice 2 tests: key store (hashed-only at rest) and the `switchboard keys` CLI."""

import hashlib
import sqlite3

import pytest

from switchboard.cli import main
from switchboard.keys import create_key, hash_key, list_keys, lookup_key, revoke_key


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "keys.db")


def test_create_returns_prefixed_plaintext(db):
    plaintext = create_key(db, "bot")
    assert plaintext.startswith("sb-")
    assert len(plaintext) > 30


def test_db_holds_only_the_hash(db):
    plaintext = create_key(db, "bot", budget_usd=5.0, rpm_limit=60)
    # The stored hash matches, and the plaintext appears nowhere in the file.
    row = sqlite3.connect(db).execute("SELECT key_hash, name FROM keys").fetchone()
    assert row == (hashlib.sha256(plaintext.encode()).hexdigest(), "bot")
    with open(db, "rb") as f:
        assert plaintext.encode() not in f.read()


def test_lookup_returns_fields(db):
    plaintext = create_key(db, "bot", budget_usd=5.0, rpm_limit=60)
    key = lookup_key(db, hash_key(plaintext))
    assert key is not None
    assert (key.name, key.budget_usd, key.spent_usd, key.rpm_limit) == ("bot", 5.0, 0.0, 60)
    assert key.revoked_at is None
    assert lookup_key(db, hash_key("sb-nonsense")) is None


def test_duplicate_active_name_rejected(db):
    create_key(db, "bot")
    with pytest.raises(ValueError, match="already exists"):
        create_key(db, "bot")


def test_revoke_then_recreate_same_name(db):
    old = create_key(db, "bot")
    assert revoke_key(db, "bot") is True
    assert lookup_key(db, hash_key(old)).revoked_at is not None
    new = create_key(db, "bot")  # rotation: live-name uniqueness only
    assert new != old
    assert lookup_key(db, hash_key(new)).revoked_at is None


def test_revoke_unknown_name_returns_false(db):
    assert revoke_key(db, "ghost") is False


def test_list_keys_ordered(db):
    create_key(db, "a")
    create_key(db, "b")
    revoke_key(db, "a")
    keys = list_keys(db)
    assert [(k.name, k.revoked_at is None) for k in keys] == [("a", False), ("b", True)]


def test_cli_create_list_revoke_roundtrip(db, capsys):
    assert main(["--db", db, "keys", "create", "bot", "--budget-usd", "5"]) == 0
    out = capsys.readouterr().out
    assert "shown again" in out
    plaintext = next(line.strip() for line in out.splitlines() if line.strip().startswith("sb-"))
    assert lookup_key(db, hash_key(plaintext)) is not None

    assert main(["--db", db, "keys", "list"]) == 0
    listing = capsys.readouterr().out
    assert "bot" in listing and "active" in listing
    assert plaintext not in listing  # list never re-shows plaintext

    assert main(["--db", db, "keys", "revoke", "bot"]) == 0
    assert "Revoked" in capsys.readouterr().out
    assert main(["--db", db, "keys", "list"]) == 0
    assert "revoked" in capsys.readouterr().out


def test_cli_duplicate_create_fails(db, capsys):
    assert main(["--db", db, "keys", "create", "bot"]) == 0
    capsys.readouterr()
    assert main(["--db", db, "keys", "create", "bot"]) == 1
    assert "already exists" in capsys.readouterr().err


def test_cli_revoke_unknown_fails(db, capsys):
    assert main(["--db", db, "keys", "revoke", "ghost"]) == 1
    assert "No active key" in capsys.readouterr().err


def test_cli_empty_list(db, capsys):
    assert main(["--db", db, "keys", "list"]) == 0
    assert "No keys." in capsys.readouterr().out
