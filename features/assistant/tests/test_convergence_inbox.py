"""Tests for Assistant convergence inbox persistence and public SqliteStore transactions."""

from __future__ import annotations

from pathlib import Path

from features.assistant.convergence_inbox import (
    acknowledge_convergence_wake,
    list_pending_convergence_wakes,
    record_convergence_wake,
)


def test_convergence_inbox_lifecycle(tmp_path: Path) -> None:
    db_path = tmp_path / "assistant_convergence_inbox.sqlite3"
    assert list_pending_convergence_wakes(db_path=db_path) == []
    assert acknowledge_convergence_wake("sess-1", db_path=db_path) is False

    bad = record_convergence_wake({"event": "wake"}, db_path=db_path)
    assert bad["ok"] is False

    recorded = record_convergence_wake(
        {
            "session_id": "sess-1",
            "event": "convergence_complete",
            "status": "converged",
            "iteration_count": 3,
            "summary": "all green",
        },
        db_path=db_path,
    )
    assert recorded["ok"] is True
    assert recorded["session_id"] == "sess-1"

    pending = list_pending_convergence_wakes(db_path=db_path)
    assert len(pending) == 1
    assert pending[0]["session_id"] == "sess-1"
    assert pending[0]["status"] == "converged"
    assert pending[0]["iteration_count"] == 3
    assert pending[0]["payload"]["summary"] == "all green"

    assert acknowledge_convergence_wake("sess-1", db_path=db_path) is True
    assert list_pending_convergence_wakes(db_path=db_path) == []
