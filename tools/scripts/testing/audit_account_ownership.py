"""Read-only inventory of persisted identity references; report counts, never IDs.

This is a diagnostic for the live data root, not a migration or a proof that
every owner-like column represents a platform account. Unknown and empty
references require semantic review; existing valid legacy account IDs remain valid.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path


if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from _common import find_repo_root

    sys.path.insert(0, str(find_repo_root()))

from foundation.storage.database import connect_readonly


def ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def category(value, accounts, *, allow_public=False):
    owner = str(value or "").strip()
    if not owner:
        return "empty"
    if owner in accounts:
        return "known_account"
    if allow_public and owner == "public knowledge":
        return "explicit_public"
    if owner.startswith(("agent:", "automation:")):
        return "synthetic_actor"
    if "@" in owner:
        return "unmatched_host_like"
    return "unmatched_other"


def audit(data_root: Path) -> dict:
    root = data_root.resolve(strict=True)
    auth_db = root / "platform_auth.sqlite3"
    with connect_readonly(auth_db) as conn:
        accounts = {str(row[0]): str(row[1]) for row in
                    conn.execute("SELECT id, username FROM platform_users")}
    result = {
        "registered_accounts": len(accounts),
        "legacy_username_primary_keys": sum(account == username for account, username in accounts.items()),
        "opaque_account_ids": sum(account.startswith("usr_") and account != username for account, username in accounts.items()),
        "other_existing_account_ids": sum(account != username and not account.startswith("usr_") for account, username in accounts.items()),
        "database_scan": [],
        "assistant_records": {},
        "read_errors": 0,
        "note": "Unknown references are candidates for semantic review, not automatic migration targets.",
    }
    paths = sorted({path for suffix in ("*.sqlite3", "*.sqlite", "*.db")
                    for path in root.rglob(suffix)
                    if path.is_file() and not path.is_symlink()
                    and path.resolve().is_relative_to(root)})
    for index, path in enumerate(paths):
        rows = []
        try:
            with connect_readonly(path) as conn:
                tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
                for (table,) in tables:
                    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({ident(table)})")}
                    fields = columns & {"owner_id", "owner_user_id", "created_by_user_id", "elevated_by_user_id"}
                    # Only explicit, known account-reference tables use user_id.
                    if table == "platform_sessions" or path == root / "knowledge/knowledge.sqlite3":
                        fields |= columns & {"user_id"}
                    for field in sorted(fields):
                        counts = Counter()
                        for value, count in conn.execute(
                            f"SELECT {ident(field)}, count(*) FROM {ident(table)} GROUP BY {ident(field)}"
                        ):
                            counts[category(value, accounts, allow_public=path == root / "knowledge/knowledge.sqlite3")] += count
                        rows.append({"table": table, "column": field, "counts": dict(counts)})
        except (OSError, sqlite3.Error):
            result["read_errors"] += 1
        # Relative filenames can embed private identifiers; do not publish them.
        result["database_scan"].append({"database_number": index + 1, "references": rows})
    for label, folder in (("transcripts", root / "assistant/agent_transcripts"),):
        counts = Counter()
        for path in folder.glob("*.json"):
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                continue
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(record, dict):
                    raise ValueError("invalid transcript")
                counts[category(record.get("owner_id"), accounts)] += 1
            except (OSError, ValueError):
                result["read_errors"] += 1
        result["assistant_records"][label] = dict(counts)
    anchor = root / "assistant/agent_sessions.json"
    counts = Counter()
    if anchor.is_file() and not anchor.is_symlink():
        try:
            records = json.loads(anchor.read_text(encoding="utf-8")).get("sessions", {})
            if not isinstance(records, dict):
                raise ValueError("invalid anchor registry")
            for record in records.values():
                counts[category(record.get("owner_id"), accounts)] += 1
        except (OSError, ValueError, AttributeError):
            result["read_errors"] += 1
    result["assistant_records"]["anchors"] = dict(counts)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = audit(args.data_root)
    except (OSError, sqlite3.Error):
        # Never echo database rows, paths or exception payloads into CI logs.
        result = {"audit_complete": False, "reason": "account registry unavailable"}
    else:
        result["audit_complete"] = result["read_errors"] == 0
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("Account ownership inventory:", "complete" if result["audit_complete"] else "incomplete")
    return 0 if result["audit_complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
