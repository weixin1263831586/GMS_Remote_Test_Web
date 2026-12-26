"""Schema initialization for AutomationStore."""

from __future__ import annotations

import sqlite3

from foundation.task_runtime.mirror import ensure_task_outbox


class AutomationSchemaMixin:
    """SQLite schema initialization methods for AutomationStore."""

    def _apply_schema(self, conn: sqlite3.Connection) -> None:
        # 进程安全：外层 SqliteStore._init_schema 已持有
        # _schema_lock + BEGIN IMMEDIATE 写锁；语句本身幂等。
        conn.execute("""
            CREATE TABLE IF NOT EXISTS automation_runs (
                id TEXT PRIMARY KEY,
                trace_id TEXT NOT NULL DEFAULT '',
                state_version INTEGER NOT NULL DEFAULT 1,
                recovery_count INTEGER NOT NULL DEFAULT 0,
                execution_generation INTEGER NOT NULL DEFAULT 0,
                last_recovered_at TEXT NOT NULL DEFAULT '',
                source_type TEXT NOT NULL,
                source_key TEXT NOT NULL,
                profile_id TEXT NOT NULL,
                project TEXT NOT NULL,
                branch TEXT NOT NULL,
                gerrit_change_id TEXT NOT NULL,
                gerrit_patchset TEXT NOT NULL,
                gerrit_subject TEXT NOT NULL,
                owner TEXT NOT NULL,
                created_by TEXT NOT NULL DEFAULT '',
                actor_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                current_stage TEXT NOT NULL,
                jenkins_job TEXT NOT NULL,
                jenkins_queue_url TEXT NOT NULL DEFAULT '',
                jenkins_build_number TEXT NOT NULL,
                jenkins_build_url TEXT NOT NULL,
                artifact_url TEXT NOT NULL,
                artifact_path TEXT NOT NULL,
                build_artifact_id TEXT NOT NULL DEFAULT '',
                worker_id TEXT NOT NULL DEFAULT '',
                device_reservation_id TEXT NOT NULL DEFAULT '',
                flash_stage_id TEXT NOT NULL DEFAULT '',
                flash_command_id TEXT NOT NULL DEFAULT '',
                aoa_command_id TEXT NOT NULL DEFAULT '',
                cluster_job_id TEXT NOT NULL DEFAULT '',
                attempt_id TEXT NOT NULL DEFAULT '',
                devices_json TEXT NOT NULL,
                test_plan_json TEXT NOT NULL,
                report_timestamp TEXT NOT NULL,
                report_id TEXT NOT NULL DEFAULT '',
                result_json TEXT NOT NULL,
                error TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                lease_owner TEXT NOT NULL DEFAULT '',
                lease_expires_at TEXT NOT NULL DEFAULT '',
                granted_capabilities TEXT NOT NULL DEFAULT '',
                retry_of_run_id TEXT NOT NULL DEFAULT '',
                test_summary_json TEXT NOT NULL DEFAULT '{}',
                retry_root_run_id TEXT NOT NULL DEFAULT '',
                retry_index INTEGER NOT NULL DEFAULT 0,
                retry_limit INTEGER NOT NULL DEFAULT 0,
                not_before TEXT NOT NULL DEFAULT '',
                followup_state TEXT NOT NULL DEFAULT '',
                plan_id TEXT NOT NULL DEFAULT '',
                plan_batch_id TEXT NOT NULL DEFAULT '',
                created_by_username TEXT NOT NULL DEFAULT '',
                requested_by TEXT NOT NULL DEFAULT ''
            )
        """)
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_automation_runs_source_key ON automation_runs(source_key) WHERE source_key != ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_automation_runs_history ON automation_runs(created_by, created_at DESC, id DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_automation_runs_created ON automation_runs(created_at DESC, id DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_automation_runs_status_order ON automation_runs(status, updated_at ASC, created_at ASC, id ASC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_automation_runs_lease ON automation_runs(lease_expires_at ASC, id ASC) WHERE lease_owner != ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_automation_runs_device_reservation ON automation_runs(status, updated_at ASC, id ASC) WHERE device_reservation_id != ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_automation_runs_plan ON automation_runs(plan_id, created_at DESC, id DESC) WHERE plan_id != ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_automation_runs_retry_root ON automation_runs(retry_root_run_id) WHERE retry_root_run_id != ''")
        from .convergence_store import initialize_convergence_schema
        from .plan_store import initialize_plan_schema

        initialize_plan_schema(conn)
        initialize_convergence_schema(conn)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS automation_run_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                stage TEXT NOT NULL,
                level TEXT NOT NULL,
                message TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                trace_id TEXT NOT NULL DEFAULT '',
                event_type TEXT NOT NULL DEFAULT 'log',
                operation_id TEXT NOT NULL DEFAULT '',
                from_status TEXT NOT NULL DEFAULT '',
                to_status TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_automation_events_run ON automation_run_events(run_id, id)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS automation_run_system_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                trace_id TEXT NOT NULL DEFAULT '',
                component TEXT NOT NULL DEFAULT 'controller',
                stage TEXT NOT NULL DEFAULT '',
                level TEXT NOT NULL DEFAULT 'info',
                source TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                dedup_key TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE(run_id, dedup_key)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_automation_system_events_run "
            "ON automation_run_system_events(run_id, id DESC)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS automation_run_secrets (
                run_id TEXT NOT NULL,
                name TEXT NOT NULL,
                encrypted_value TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (run_id, name),
                FOREIGN KEY (run_id) REFERENCES automation_runs(id) ON DELETE CASCADE
            )
        """)
        ensure_task_outbox(conn)
