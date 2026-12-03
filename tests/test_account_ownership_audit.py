"""The host inventory is read-only and never exports account identifiers."""
import json
import sqlite3

from tools.scripts.testing.audit_account_ownership import audit


def test_ownership_audit_counts_legacy_and_unmatched_without_rewriting(tmp_path):
    auth = tmp_path / "platform_auth.sqlite3"
    with sqlite3.connect(auth) as conn:
        conn.execute("CREATE TABLE platform_users(id TEXT, username TEXT)")
        conn.executemany("INSERT INTO platform_users VALUES (?, ?)",
                         [("old-private", "old-private"), ("usr_random", "new-private")])
    jobs = tmp_path / "jobs.sqlite3"
    with sqlite3.connect(jobs) as conn:
        conn.execute("CREATE TABLE jobs(owner_id TEXT)")
        conn.executemany("INSERT INTO jobs VALUES (?)",
                         [("usr_random",), ("old-private",), ("agent:private",), ("missing-private",), ("",)])
    original = jobs.read_bytes()
    result = audit(tmp_path)
    assert result["registered_accounts"] == 2
    assert result["legacy_username_primary_keys"] == 1
    rows = [row for db in result["database_scan"] for row in db["references"]]
    assert rows[0]["counts"] == {"known_account": 2, "synthetic_actor": 1,
                                 "unmatched_other": 1, "empty": 1}
    assert jobs.read_bytes() == original
    encoded = json.dumps(result)
    assert all(value not in encoded for value in ("old-private", "usr_random", "agent:private", "missing-private"))
