"""Redmine 三个 task_mirror 调用方的隔离冲突自愈（repair_outbox_conflict）。

与 build/apk/diagnosis/radar/automation/daily_brief 同一参照：

- 领域行能自证的真实状态先合法投递；
- 之后注入的越级回执（完成跳过运行中态、身份不符、回滚残留）
  被隔离在 outbox，`flush` 不投递；
- `repair_outbox_conflict` 只在领域行与回执完全一致时放行，
  原因不匹配、owner/actor 不一致、无运行痕迹一律保持隔离 False。
"""

from pathlib import Path

from features.redmine.ai_execution_ledger import AIExecutionLedger
from features.redmine.evidence.store import EvidenceStore
from features.redmine.repository import RedmineAgentDB
from foundation.storage.database import connect_sqlite
from foundation.task_runtime.lifecycle import idempotency_key
from foundation.task_runtime.mirror import (
    bind_task_registry,
    flush_task_outbox,
    stage_task_mirror,
)
from foundation.task_runtime.registry import TaskRegistry


def _quarantined_head(db_path: Path) -> tuple[int, str]:
    with connect_sqlite(db_path) as conn:
        row = conn.execute(
            "SELECT seq, conflict_reason FROM task_status_outbox WHERE conflict_reason != ''"
        ).fetchone()
    assert row is not None and row[1], "expected a quarantined outbox head"
    return int(row[0]), str(row[1])


def _outbox_count(db_path: Path) -> int:
    with connect_sqlite(db_path) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM task_status_outbox").fetchone()[0])


# ==== redmine_scan（系统扫描：无账号身份） ====

def test_redmine_scan_repair_verifies_run_state(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        db = RedmineAgentDB(db_path=tmp_path / "redmine.sqlite3", docs_dir=tmp_path / "docs")
        assert db.create_run("scan-1", "nightly", "2026-12-01", "2026-12-02", 50)
        durable = idempotency_key("redmine_scan", "scan-1", owner_id="")
        assert registry.get(durable, owner_id="").status == "running"

        # 真实完成：running -> done 是契约内的合法跃迁。
        db.update_run("scan-1", status="done")
        assert registry.get(durable, owner_id="").status == "done"

        # 终态后改写：failed 已入账的 scan-2 声称 done，必须隔离。
        assert db.create_run("scan-2", "nightly", "2026-12-01", "2026-12-02", 50)
        durable2 = idempotency_key("redmine_scan", "scan-2", owner_id="")
        db.update_run("scan-2", status="failed")
        assert registry.get(durable2, owner_id="").status == "failed"
        with connect_sqlite(db.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE redmine_agent_runs SET status='done' WHERE run_id='scan-2'"
            )
            stage_task_mirror(conn, "redmine_scan", "scan-2", owner_id="", status="done")
        assert flush_task_outbox(db.db_path) == 0
        seq, reason = _quarantined_head(db.db_path)
        assert db.repair_outbox_conflict(seq=seq, expected_reason="wrong") is False
        # 领域行同样声称 done，但注册表已记录终态 failed：终态不可复活。
        assert db.repair_outbox_conflict(seq=seq, expected_reason=reason) is False
        assert registry.get(durable2, owner_id="").status == "failed"
        assert _outbox_count(db.db_path) == 1
    finally:
        bind_task_registry(None)


# ==== ai_execution（账号回执：owner/actor 一致性） ====

def _ledger_kwargs() -> dict:
    return {
        "owner_id": "owner-a", "actor_id": "actor-a",
        "purpose": "issue_diagnosis", "issue_id": 648526,
        "subject": "#648526 boot loop", "provider": "kkagent", "model": "kimi-k2",
        "prompt_version": "v7", "analyzer_version": "0.22.36",
        "input_hash": "a" * 64,
    }


def test_ai_execution_repair_verifies_receipt_identity(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        ledger = AIExecutionLedger(tmp_path / "receipts.sqlite3")
        receipt = ledger.begin(**_ledger_kwargs())
        receipt_id = receipt["receipt_id"]
        durable = idempotency_key("ai_execution", receipt_id, owner_id="owner-a")
        assert registry.get(durable, owner_id="owner-a").status == "pending"

        # 同身份的真实终态：pending -> completed 合法投递。
        with connect_sqlite(ledger.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE redmine_ai_execution_receipts SET status='completed' WHERE receipt_id=?",
                (receipt_id,),
            )
            stage_task_mirror(
                conn, "ai_execution", receipt_id,
                owner_id="owner-a", actor_id="actor-a", status="completed",
            )
        assert flush_task_outbox(ledger.db_path) == 1
        assert registry.get(durable, owner_id="owner-a").status == "completed"

        # 换 actor 的越级回执：身份与创建记录不符，隔离且 repair 拒绝。
        kwargs2 = {**_ledger_kwargs(), "issue_id": 648527, "input_hash": "b" * 64}
        receipt2 = ledger.begin(**kwargs2)["receipt_id"]
        with connect_sqlite(ledger.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE redmine_ai_execution_receipts"
                " SET status='completed', actor_id='actor-zz' WHERE receipt_id=?",
                (receipt2,),
            )
            stage_task_mirror(
                conn, "ai_execution", receipt2,
                owner_id="owner-a", actor_id="actor-zz", status="completed",
            )
        assert flush_task_outbox(ledger.db_path) == 0
        seq, reason = _quarantined_head(ledger.db_path)
        assert ledger.repair_outbox_conflict(seq=seq, expected_reason="wrong") is False
        assert ledger.repair_outbox_conflict(seq=seq, expected_reason=reason) is False
        durable2 = idempotency_key("ai_execution", receipt2, owner_id="owner-a")
        assert registry.get(durable2, owner_id="owner-a").status != "completed"
        assert _outbox_count(ledger.db_path) == 1
    finally:
        bind_task_registry(None)


# ==== evidence_snapshot（owner 隔离库：actor 一致性） ====

def test_evidence_repair_verifies_snapshot_actor(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        store = EvidenceStore(tmp_path / "owner-a")
        snapshot_id = store.create_snapshot(issue_id=7, actor_id="actor-a")["snapshot_id"]
        durable = idempotency_key("evidence_snapshot", snapshot_id, owner_id="owner-a")
        assert registry.get(durable, owner_id="owner-a").status == "queued"

        # 真实推进：queued -> fetching -> ready 合法投递。
        for status in ("fetching", "ready"):
            with connect_sqlite(store.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE redmine_evidence_snapshots SET status=? WHERE snapshot_id=?",
                    (status, snapshot_id),
                )
                stage_task_mirror(
                    conn, "evidence_snapshot", snapshot_id,
                    owner_id="owner-a", actor_id="actor-a", status=status,
                )
            assert flush_task_outbox(store.db_path) == 1
        assert registry.get(durable, owner_id="owner-a").status == "ready"

        # 换 actor 的回执：隔离且 repair 不强推（终态永不被他人改写）。
        snapshot2 = store.create_snapshot(issue_id=8, actor_id="actor-a")["snapshot_id"]
        with connect_sqlite(store.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE redmine_evidence_snapshots SET status='ready' WHERE snapshot_id=?",
                (snapshot2,),
            )
            stage_task_mirror(
                conn, "evidence_snapshot", snapshot2,
                owner_id="owner-a", actor_id="actor-zz", status="ready",
            )
        assert flush_task_outbox(store.db_path) == 0
        seq, reason = _quarantined_head(store.db_path)
        assert store.repair_outbox_conflict(seq=seq, expected_reason="wrong") is False
        assert store.repair_outbox_conflict(seq=seq, expected_reason=reason) is False
        durable2 = idempotency_key("evidence_snapshot", snapshot2, owner_id="owner-a")
        assert registry.get(durable2, owner_id="owner-a").status == "queued"
        assert _outbox_count(store.db_path) == 1
    finally:
        bind_task_registry(None)
