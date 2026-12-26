"""Test-only writer for automation run rows.

Production status changes go through ``AutomationStore.update_run_if_status``,
which checks the lease and projects the outbox. Tests that need an arbitrary
row use this helper so the store does not keep an unfenced production entry.
"""

from typing import Any

from features.automation.models import utc_now_iso
from features.automation.repository import RUN_COLUMNS
from foundation.storage.database import sqlite_transaction


def seed_run(store: Any, run_id: str, **updates: Any) -> dict[str, Any]:
    """Write columns on an existing run without a lease or task projection."""
    allowed = set(RUN_COLUMNS) - {
        "id", "created_at", "state_version", "recovery_count", "last_recovered_at",
    }
    clean = {key: str(value) for key, value in updates.items() if key in allowed}
    clean["updated_at"] = utc_now_iso()
    assignments = ", ".join(f"{key} = ?" for key in clean)
    with sqlite_transaction(store._connect()) as conn:
        conn.execute(
            f"UPDATE automation_runs SET {assignments} WHERE id = ?",
            [*clean.values(), run_id],
        )
    return store.get_run(run_id)
