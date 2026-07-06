"""`switchboard` CLI (slice 2): manage virtual keys.

    switchboard keys create <name> [--budget-usd X] [--rpm-limit N]
    switchboard keys list
    switchboard keys revoke <name>

The database path comes from --db, else $SWITCHBOARD_DB, else ./switchboard.db.
"""

import argparse
import sys

from .keys import create_key, db_path_from_env, list_keys, revoke_key


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="switchboard", description="LLM gateway control plane")
    parser.add_argument("--db", help="SQLite database path (default: $SWITCHBOARD_DB)")
    sub = parser.add_subparsers(dest="command", required=True)

    keys = sub.add_parser("keys", help="manage virtual API keys")
    action = keys.add_subparsers(dest="action", required=True)

    create = action.add_parser("create", help="create a key (plaintext shown once)")
    create.add_argument("name", help="key name, unique among active keys")
    create.add_argument("--budget-usd", type=float, help="spend budget (default: unlimited)")
    create.add_argument("--rpm-limit", type=int, help="requests/minute limit (default: unlimited)")

    action.add_parser("list", help="list all keys")

    revoke = action.add_parser("revoke", help="revoke an active key by name")
    revoke.add_argument("name")

    return parser


def _fmt(value: float | int | None) -> str:
    return "-" if value is None else str(value)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    db_path = args.db or db_path_from_env()

    if args.action == "create":
        try:
            plaintext = create_key(
                db_path, args.name, budget_usd=args.budget_usd, rpm_limit=args.rpm_limit
            )
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 1
        print(f"Created key '{args.name}'.")
        print(f"\n  {plaintext}\n")
        print("Store it now — only its hash is kept; it cannot be shown again.")
        return 0

    if args.action == "list":
        keys = list_keys(db_path)
        if not keys:
            print("No keys.")
            return 0
        header = ["NAME", "BUDGET_USD", "SPENT_USD", "RPM_LIMIT", "CREATED_AT", "STATUS"]
        rows = [
            [
                key.name,
                _fmt(key.budget_usd),
                str(key.spent_usd),
                _fmt(key.rpm_limit),
                key.created_at,
                "revoked" if key.revoked_at else "active",
            ]
            for key in keys
        ]
        widths = [max(len(cell) for cell in column) for column in zip(header, *rows, strict=True)]
        for row in [header, *rows]:
            print("  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)))
        return 0

    if revoke_key(db_path, args.name):
        print(f"Revoked '{args.name}'.")
        return 0
    print(f"No active key named '{args.name}'.", file=sys.stderr)
    return 1
