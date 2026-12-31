"""Architecture ratchet: freeze raw sqlite3 CREATE TABLE modules outside SqliteStore.

New persistence modules defining SQLite tables must inherit ``SqliteStore``
from ``foundation.storage.sqlite_store``. Existing legacy DDL modules are
ratchet-frozen here and should only shrink over time.
"""

from __future__ import annotations

import re
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
SCAN_ROOTS = ("features", "foundation", "worker")
CREATE_TABLE_RE = re.compile(r"\bCREATE\s+TABLE\b", re.IGNORECASE)

# Ratchet ceiling: only shrink this set as modules migrate to SqliteStore.
ALLOWED_RAW_DDL_FILES = frozenset({
    "features/automation/convergence_store.py",
    "features/automation/convergence_wake.py",
    "features/automation/plan_store.py",
    "features/cluster/repository/schema.py",
    "features/gms/mainline_records.py",
    "features/gms/repository.py",
    "features/gms/update_records.py",
    "features/knowledge/schema.py",
    "features/knowledge/versions.py",
    "features/redmine/ai_execution_ledger.py",
    "features/system/health.py",
    "foundation/auth/rate_limit.py",
    "foundation/devices/claims.py",
    "foundation/diagnosis/repository.py",
    "foundation/net/remote_execution.py",
    "foundation/task_runtime/mirror.py",
    "worker/runtime.py",
})


def _iter_raw_ddl_files() -> set[str]:
    found: set[str] = set()
    for root_name in SCAN_ROOTS:
        root_dir = REPO_ROOT / root_name
        if not root_dir.is_dir():
            continue
        for path in root_dir.rglob("*.py"):
            rel = path.relative_to(REPO_ROOT).as_posix()
            if "/tests/" in f"/{rel}" or Path(rel).name.startswith("test_"):
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if CREATE_TABLE_RE.search(text) and "SqliteStore" not in text:
                found.add(rel)
    return found


def test_raw_create_table_modules_ratchet_frozen() -> None:
    """Reject any new module defining CREATE TABLE without SqliteStore."""
    actual = _iter_raw_ddl_files()
    unexpected = sorted(actual - ALLOWED_RAW_DDL_FILES)
    assert not unexpected, (
        "New SQLite schema modules must inherit SqliteStore instead of writing "
        "raw CREATE TABLE DDL outside the frozen ratchet: " + ", ".join(unexpected)
    )
