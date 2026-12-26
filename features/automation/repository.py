"""SQLite persistence for automation runs and events."""

from __future__ import annotations

import logging
import sqlite3
import uuid
from datetime import timedelta
from typing import Any

from features.automation.artifacts import artifact_download_progress, flash_staging_progress
from features.automation.execution_fence import fence_is_current
from features.automation.models import (
    RUN_STATUS_COMPLETED,
    TERMINAL_STATUSES,
    utc_now_iso,
    validate_run_transition,
)
from features.automation.repository_events import AutomationEventStoreMixin
from features.automation.repository_schema import AutomationSchemaMixin
from features.automation.run_history import (
    decorate_run_summary,
    encode_run_cursor,
    history_predicate,
)
from foundation.observability.timestamps import try_parse_utc, utc_iso, utc_now
from foundation.storage.database import sqlite_transaction
from foundation.storage.sqlite_store import SqliteStore
from foundation.task_runtime.lifecycle import idempotency_key, validate_transition
from foundation.task_runtime.mirror import (
    bound_task_registry,
    flush_task_outbox,
    reconcile_task_outbox_conflict,
    register_task_outbox_path,
    stage_task_mirror,
    summarize_task_outbox,
)


logger = logging.getLogger(__name__)
register_task_outbox_path("automation/automation.sqlite3")

RUN_COLUMNS = [
    "id", "trace_id", "state_version", "recovery_count", "last_recovered_at",
    "source_type", "source_key", "profile_id", "project", "branch",
    "gerrit_change_id", "gerrit_patchset", "gerrit_subject", "owner", "created_by", "actor_id",
    "status", "current_stage", "jenkins_job", "jenkins_queue_url", "jenkins_build_number",
    "jenkins_build_url", "artifact_url", "artifact_path", "build_artifact_id",
    "worker_id", "device_reservation_id", "flash_stage_id", "flash_command_id",
    "aoa_command_id",
    "cluster_job_id", "attempt_id", "devices_json", "test_plan_json",
    "report_timestamp", "report_id", "result_json", "error",
    "created_at", "updated_at", "started_at", "finished_at", "lease_owner",
    "lease_expires_at", "granted_capabilities", "retry_of_run_id", "test_summary_json",
    "retry_root_run_id", "retry_index", "retry_limit", "not_before", "followup_state", "plan_id", "plan_batch_id", "created_by_username",
    "requested_by",
]

RUN_SUMMARY_COLUMNS = [
    "id", "trace_id", "state_version", "recovery_count", "last_recovered_at",
    "source_type", "source_key", "profile_id", "project", "branch",
    "gerrit_change_id", "gerrit_patchset", "gerrit_subject", "owner", "created_by",
    "status", "current_stage", "jenkins_build_number", "artifact_url",
    "artifact_path", "build_artifact_id", "worker_id", "device_reservation_id",
    "flash_command_id", "cluster_job_id", "attempt_id", "devices_json",
    "report_timestamp", "report_id", "error",
    "created_at", "updated_at", "started_at", "finished_at", "retry_of_run_id", "test_summary_json",
    "retry_root_run_id", "retry_index", "retry_limit", "not_before", "plan_id", "plan_batch_id",
]


class AutomationStore(AutomationSchemaMixin, AutomationEventStoreMixin, SqliteStore):
    _REQUIRED_TABLES = frozenset({
        "automation_runs",
        "automation_run_events",
        "automation_run_system_events",
        "automation_run_secrets",
        "automation_store_meta",
    })
    _FILE_MODE = 0o600

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row else None

    @staticmethod
    def stage_run_projection(conn: sqlite3.Connection, run: dict[str, Any]) -> None:
        task_id = str(run.get("id") or "")
        # owner is Gerrit/request metadata; created_by is the authenticated
        # account used by the API and execution authority for this run.
        owner_id = str(run.get("created_by") or "").strip()
        actor_id = str(run.get("actor_id") or "").strip()
        # Creation rejects a run without an acting principal, so every stored
        # row can be projected under the identity it recorded.
        stage_task_mirror(
            conn, "automation_run", task_id, owner_id=owner_id, actor_id=actor_id,
            status=str(run.get("status") or ""),
        )

    def create_run(
        self,
        run: dict[str, Any],
        *,
        encrypted_secrets: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        values = {column: str(run.get(column, "")) for column in RUN_COLUMNS}
        values["actor_id"] = values["actor_id"].strip()
        # A run without an acting principal has no shared task record to belong
        # to. Refuse creation here instead of committing a run the registry can
        # never address.
        if not values.get("created_by") or not values["actor_id"]:
            raise ValueError("automation run requires an explicit Owner and Actor")
        placeholders = ", ".join("?" for _ in RUN_COLUMNS)
        columns_sql = ", ".join(RUN_COLUMNS)
        with sqlite_transaction(self._connect()) as conn:
            conn.execute(
                f"INSERT INTO automation_runs ({columns_sql}) VALUES ({placeholders})",
                [values[column] for column in RUN_COLUMNS],
            )
            for name, encrypted_value in (encrypted_secrets or {}).items():
                conn.execute(
                    """INSERT INTO automation_run_secrets
                       (run_id, name, encrypted_value, updated_at)
                       VALUES (?, ?, ?, ?)""",
                    (
                        values["id"],
                        str(name),
                        str(encrypted_value),
                        utc_now_iso(),
                    ),
                )
            self.stage_run_projection(conn, values)
        self._deliver_automation_outbox()
        return self.get_run(values["id"])

    def get_run_secret(self, run_id: str, name: str) -> str:
        with sqlite_transaction(self._connect()) as conn:
            row = conn.execute(
                """SELECT encrypted_value FROM automation_run_secrets
                   WHERE run_id = ? AND name = ?""",
                (run_id, name),
            ).fetchone()
        return str(row["encrypted_value"]) if row else ""

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with sqlite_transaction(self._connect()) as conn:
            row = conn.execute("SELECT * FROM automation_runs WHERE id = ?", (run_id,)).fetchone()
        return self._row_to_dict(row)

    def get_run_by_source_key(self, source_key: str) -> dict[str, Any] | None:
        if not source_key:
            return None
        with sqlite_transaction(self._connect()) as conn:
            row = conn.execute("SELECT * FROM automation_runs WHERE source_key = ?", (source_key,)).fetchone()
        return self._row_to_dict(row)

    def list_runs(
        self, status: str = "", limit: int = 50, created_by: str = ""
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 50), 500))
        where = []
        params: list[Any] = []
        if status:
            where.append("status = ?")
            params.append(status)
        if created_by:
            where.append("created_by = ?")
            params.append(created_by)
        where_sql = f" WHERE {' AND '.join(where)}" if where else ""
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM automation_runs{where_sql} "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                [*params, limit],
            ).fetchall()
        return [dict(row) for row in rows]

    def list_active_runs(
        self,
        statuses: tuple[str, ...] | list[str] | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """List non-terminal runs directly in SQL without scanning terminal history."""
        limit = max(1, min(int(limit or 500), 2000))
        if statuses:
            status_list = [str(item) for item in statuses if item]
            placeholders = ", ".join("?" for _ in status_list)
            where_sql = f"WHERE status IN ({placeholders})"
            params: list[Any] = status_list
        else:
            terminal = sorted(TERMINAL_STATUSES)
            placeholders = ", ".join("?" for _ in terminal)
            where_sql = f"WHERE status NOT IN ({placeholders})"
            params = terminal
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM automation_runs {where_sql} "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                [*params, limit],
            ).fetchall()
        return [dict(row) for row in rows]

    def completed_cleanup_candidates(self, limit: int = 100) -> list[str]:
        """Include legacy completed and failed terminal runs whose device cleanup is incomplete."""
        failed_statuses = sorted(TERMINAL_STATUSES - {"completed"})
        placeholders = ", ".join("?" for _ in failed_statuses)
        cleanup_expr = (
            "COALESCE(json_extract(CASE WHEN json_valid(result_json) "
            "THEN result_json ELSE '{}' END,'$.resource_cleanup.state'),'')"
        )
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                f"""SELECT id FROM automation_runs WHERE device_reservation_id!=''
                   AND ((status='completed' AND {cleanup_expr} NOT IN ('released','reconcile_required'))
                     OR (status IN ({placeholders}) AND {cleanup_expr} IN ('','pending')))
                   ORDER BY updated_at ASC,id ASC LIMIT ?""",
                (*failed_statuses, max(1, min(int(limit), 500))),
            ).fetchall()
        return [row["id"] for row in rows]

    def active_run_ids(self) -> list[str]:
        """All non-terminal run IDs, without ``list_runs``' limit cap.

        Ops staged-firmware hygiene consumes this via
        ``foundation.ports.automation`` (fail-closed): a queued/in-flight run
        older than the recent-500 window must still protect its staged
        artifacts from cleanup, so this query may not be bounded.
        """
        statuses = sorted(TERMINAL_STATUSES)
        placeholders = ", ".join("?" for _ in statuses)
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT id FROM automation_runs WHERE status NOT IN ({placeholders})",
                statuses,
            ).fetchall()
        return [str(row["id"]) for row in rows]

    def stale_claim_candidates(
        self, *, after: tuple[str, str] | None = None, limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Runs whose recorded fence has already expired, keyed for paging.

        Ordered by ``(lease_expires_at, id)``; ``after`` is the last key of the
        previous page, so a row the scan cannot decide about (for example an
        unreadable registry) does not sit at the head forever and starve the
        pages behind it.
        """
        statuses = sorted(TERMINAL_STATUSES)
        placeholders = ", ".join("?" for _ in statuses)
        key = ""
        if after is not None:
            key = "AND (lease_expires_at, id) > (?, ?)"
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                f"""SELECT id,created_by,actor_id,status,lease_owner,lease_expires_at,
                           execution_generation,trace_id,recovery_count
                    FROM automation_runs
                    WHERE status NOT IN ({placeholders}) AND lease_owner!=''
                      AND (lease_expires_at=''
                           OR julianday(lease_expires_at)<=julianday(?))
                      {key}
                    ORDER BY lease_expires_at ASC, id ASC LIMIT ?""",
                [*statuses, utc_now_iso(), *(after or ()), max(1, min(int(limit), 500))],
            ).fetchall()
        return [dict(row) for row in rows]

    def release_stale_claim(self, run_id: str, *, token: str, reason: str) -> bool:
        """Drop a recorded fence after its authority is gone, winner untouched.

        The compare-and-swap is on the exact token, so a successor that already
        recorded a new fence keeps it. Only a fence that has already expired is
        eligible, which keeps a live attempt's lease intact.
        """
        if not token:
            return False
        now = utc_now_iso()
        with sqlite_transaction(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                """UPDATE automation_runs SET lease_owner='', lease_expires_at=''
                   WHERE id=? AND lease_owner=? AND status NOT IN ({placeholders})
                     AND (lease_expires_at='' OR julianday(lease_expires_at)<=julianday(?))""".format(
                    placeholders=", ".join("?" for _ in TERMINAL_STATUSES),
                ),
                (run_id, token, *sorted(TERMINAL_STATUSES), now),
            )
            if cursor.rowcount != 1:
                return False
            row = conn.execute(
                "SELECT trace_id FROM automation_runs WHERE id=?", (run_id,),
            ).fetchone()
            self._insert_event(
                conn, run_id, "", "warning",
                "Controller released an orphaned automation fence",
                # The raw token is a private credential and never enters the
                # event journal; the released generation is the audit fact.
                {"released_fence": True, "reason": reason},
                trace_id=str(row["trace_id"] or run_id) if row else run_id,
                event_type="run.fence_released",
                operation_id=f"{run_id}:fence-released", from_status="", to_status="",
            )
        return True

    def list_run_summaries(
        self, status: str = "", limit: int = 50, created_by: str = ""
    ) -> list[dict[str, Any]]:
        """Return list fields without transferring potentially multi-megabyte result JSON."""
        limit = max(1, min(int(limit or 50), 500))
        columns = ", ".join(RUN_SUMMARY_COLUMNS)
        where = []
        params: list[Any] = []
        if status:
            where.append("status = ?")
            params.append(status)
        if created_by:
            where.append("created_by = ?")
            params.append(created_by)
        where_sql = f" WHERE {' AND '.join(where)}" if where else ""
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT {columns} FROM automation_runs{where_sql} "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                [*params, limit],
            ).fetchall()
        return [dict(row) for row in rows]

    def list_run_page(self, *, limit: int = 50, **filters: Any) -> dict[str, Any]:
        """Filter before limiting; cursor order stays stable when new runs arrive."""
        limit = max(1, min(int(limit), 500))
        where_sql, params = history_predicate(**filters)
        plan = "CASE WHEN json_valid(test_plan_json) THEN test_plan_json ELSE '{}' END"
        columns = ', '.join(RUN_SUMMARY_COLUMNS)
        columns += ', ' + ', '.join(
            f"json_extract({plan}, '$.{key}') AS {key}"
            for key in ('test_type', 'test_suite', 'test_module')
        )
        result = "CASE WHEN json_valid(result_json) THEN result_json ELSE '{}' END"
        columns += (
            f", json_object('artifact_download', json_extract({result}, '$.artifact_download'),"
            f" 'flash_staging_progress', json_extract({result}, '$.flash_staging_progress'))"
            " AS artifact_progress_json"
            f", json_extract({result}, '$.resource_cleanup.state') AS resource_cleanup_state"
        )
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                f'SELECT {columns} FROM automation_runs{where_sql} '
                'ORDER BY created_at DESC, id DESC LIMIT ?', [*params, limit + 1],
            ).fetchall()
        has_more = len(rows) > limit
        items = [decorate_run_summary(dict(row)) for row in rows[:limit]]
        for item in items:
            progress = {'result_json': item.pop('artifact_progress_json')}
            item['artifact_download'] = artifact_download_progress(progress)
            item['flash_staging_progress'] = flash_staging_progress(progress)
        return {
            'items': items, 'has_more': has_more,
            'next_cursor': encode_run_cursor(items[-1]) if has_more else '',
        }

    def update_run_if_status(
        self, run_id: str, expected_status: str, *,
        expected_lease_owner: str | None = None,
        transition_event: tuple[str, str, dict[str, Any]] | None = None,
        **updates: Any,
    ) -> tuple[dict[str, Any], bool]:
        """Compare-and-swap a transition so cancel and worker races cannot revive a run."""
        if {"created_by", "actor_id", "created_by_username", "requested_by"} & updates.keys():
            raise ValueError("Automation run identity is immutable")
        if {"lease_owner", "lease_expires_at", "execution_generation"} & updates.keys():
            raise ValueError("Automation execution authority must use the claim lifecycle")
        allowed = set(RUN_COLUMNS) - {
            "id", "created_at", "state_version", "recovery_count", "last_recovered_at"
        }
        clean = {key: str(value) for key, value in updates.items() if key in allowed}
        target_status = clean.get("status", expected_status)
        # Completed cleanup records metadata under the existing lease; this
        # is not a transition and cannot rewrite a terminal status.
        cleanup_metadata = (
            expected_status in TERMINAL_STATUSES
            and set(clean) == {"result_json", "finished_at"}
            and bool(expected_lease_owner)
            and transition_event is None
        )
        if not cleanup_metadata:
            validate_run_transition(expected_status, target_status)
        clean["updated_at"] = utc_now_iso()
        assignments = ", ".join(f"{key} = ?" for key in clean)
        if target_status != expected_status:
            assignments += ", state_version = state_version + 1"
        condition = "id = ? AND status = ?"
        parameters = [*clean.values(), run_id, expected_status]
        if expected_lease_owner is not None:
            condition += " AND lease_owner = ? AND julianday(lease_expires_at) > julianday('now')"
            parameters.append(expected_lease_owner)
        refused_unfenced = False
        refused_stale_fence = False
        with sqlite_transaction(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM automation_runs WHERE id = ?", (run_id,),
            ).fetchone()
            current = self._row_to_dict(existing)
            if current is None:
                raise ValueError(f'automation run not found: {run_id}')
            # A recorded claim is the execution fence. Omitting it must not
            # change the run or project a new status after another worker
            # has taken, or can still take, that lease.
            if str(current.get("lease_owner") or "") and expected_lease_owner is None:
                refused_unfenced = True
                applied = False
            elif (
                expected_lease_owner is not None
                and not cleanup_metadata
                and not fence_is_current(current)
            ):
                # The registry already handed this run to another attempt; the
                # row's own copy of the fence is not permission on its own.
                refused_stale_fence = True
                applied = False
            else:
                cursor = conn.execute(
                    f"UPDATE automation_runs SET {assignments} WHERE {condition}", parameters,
                )
                applied = cursor.rowcount == 1
                row = conn.execute('SELECT * FROM automation_runs WHERE id = ?', (run_id,)).fetchone()
                current = self._row_to_dict(row)
                if current is None:
                    raise ValueError(f'automation run not found: {run_id}')
                if applied and target_status != expected_status and transition_event is not None:
                    level, message, payload = transition_event
                    self._insert_event(
                        conn, run_id, target_status, level, message, payload,
                        trace_id=str(current.get('trace_id') or run_id), event_type='run.transition',
                        operation_id=f"{run_id}:transition:{current['state_version']}",
                        from_status=expected_status, to_status=target_status,
                    )
                if applied and target_status != expected_status:
                    self.stage_run_projection(conn, current)
        if refused_unfenced or refused_stale_fence:
            return current, False
        self._deliver_automation_outbox()
        if applied and target_status in TERMINAL_STATUSES and target_status != expected_status:
            self._record_terminal_receipt(current)
        return current, applied

    def _deliver_automation_outbox(self) -> None:
        """Flush committed run receipts, then repair quarantined outbox heads."""
        flush_task_outbox(self.db_path)
        for item in summarize_task_outbox(self.db_path).get("conflicts") or []:
            self.repair_outbox_conflict(
                seq=int(item["seq"]),
                expected_reason=str(item.get("conflict_reason") or ""),
            )

    def repair_outbox_conflict(self, *, seq: int, expected_reason: str) -> bool:
        """Redeliver one quarantined automation run receipt after verifying domain truth."""
        reason = str(expected_reason or "").strip()
        if not reason:
            return False
        with sqlite_transaction(self._connect()) as conn:
            row = conn.execute(
                """SELECT o.seq, o.kind, o.task_id, o.owner_id, o.actor_id, o.status
                   FROM task_status_outbox o
                   WHERE o.seq=? AND o.conflict_reason=?
                     AND NOT EXISTS (
                         SELECT 1 FROM task_status_outbox prior
                         WHERE prior.kind=o.kind AND prior.task_id=o.task_id
                           AND prior.owner_id=o.owner_id AND prior.seq<o.seq
                     )""",
                (int(seq), reason),
            ).fetchone()
        if row is None or row["kind"] != "automation_run":
            return False
        run = self.get_run(str(row["task_id"]))
        if (
            run is None
            or run.get("status") != row["status"]
            or str(run.get("created_by") or "") != str(row["owner_id"] or "")
            or str(run.get("actor_id") or "") != str(row["actor_id"] or "")
        ):
            return False
        registry = bound_task_registry()
        if registry is None:
            return False
        durable_id = idempotency_key("automation_run", row["task_id"], owner_id=row["owner_id"])
        record = registry.get(durable_id, owner_id=row["owner_id"])
        if record is None or record.actor_id != row["actor_id"]:
            return False
        target = str(row["status"])
        if record.status != target and not validate_transition("automation_run", record.status, target):
            return False
        return reconcile_task_outbox_conflict(self.db_path, seq=int(seq), expected_reason=reason)

    @staticmethod
    def _record_terminal_receipt(run: dict[str, Any]) -> None:
        """Best-effort diagnosis receipt. The run row is already committed."""
        from foundation.diagnosis import record_diagnosis_observation

        run_id = str(run.get("id") or "").strip()
        record_diagnosis_observation(
            str(run.get("created_by") or ""),
            str(run.get("actor_id") or ""),
            "automation_run",
            run_id,
            fingerprint=run_id,
            evidence_revision=str(run.get("state_version") or ""),
            result={
                "read_model": {
                    "kind": "automation_run",
                    "run_id": run_id,
                    "status": run.get("status"),
                },
                "outcome": str(run.get("status") or ""),
            },
            context_label="Automation run",
        )

    @staticmethod
    def _lease_expiry(seconds: int) -> str:
        return utc_iso(utc_now() + timedelta(seconds=max(10, seconds)), timespec="microseconds")

    def _claim_candidates(
        self, conn: sqlite3.Connection, *, run_id: str = '', now: str = '',
        ignore_not_before: bool = False, exclude_ids: tuple[str, ...] = (),
    ) -> sqlite3.Row | None:
        """Return one claimable run row, including its current lease columns."""
        terminal = sorted(TERMINAL_STATUSES)
        placeholders = ", ".join("?" for _ in terminal)
        columns = ('id,status,lease_owner,lease_expires_at,trace_id,execution_generation,'
                   'created_by,actor_id,recovery_count')
        if run_id:
            return conn.execute(
                f"""SELECT {columns} FROM automation_runs
                    WHERE id=? AND status NOT IN ({placeholders})
                      AND (? OR not_before='' OR not_before <= ?)""",
                [run_id, *terminal, int(ignore_not_before), now],
            ).fetchone()
        exclude_clause = ""
        exclude_params: list[str] = []
        if exclude_ids:
            exclude_placeholders = ", ".join("?" for _ in exclude_ids)
            exclude_clause = f" AND id NOT IN ({exclude_placeholders})"
            exclude_params = [str(item) for item in exclude_ids]
        return conn.execute(
            f"""
            SELECT {columns} FROM automation_runs
            WHERE status NOT IN ({placeholders})
              AND (not_before='' OR not_before <= ?)
              AND (lease_owner='' OR (lease_expires_at='' OR julianday(lease_expires_at)<=julianday(?))){exclude_clause}
            ORDER BY updated_at ASC, created_at ASC, id ASC LIMIT 1
            """,
            [*terminal, now, now, *exclude_params],
        ).fetchone()

    def claim_next_active(
        self,
        issue_fence,
        lease_seconds: int = 120,
        *,
        exclude_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any] | None:
        """Take the next run under a fence the shared registry issues.

        ``issue_fence(run)`` returns the ``TaskExecution`` this attempt may
        write under; the domain stores its generation and token but never
        mints one itself. The registry call happens inside the domain write
        transaction: the domain row write lock is what decides the winner, so
        a second Controller cannot advance the registry generation for a run
        it is about to lose.
        """
        now = utc_now_iso()
        excluded = tuple(str(item) for item in (exclude_ids or ()) if str(item))
        with sqlite_transaction(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._claim_candidates(conn, now=now, exclude_ids=excluded)
            if row is None:
                return None
            execution = issue_fence(self._row_to_dict(row) or {})
            recovered = bool(row["lease_owner"])
            cursor = conn.execute(
                """UPDATE automation_runs SET lease_owner=?,lease_expires_at=?,
                          execution_generation=?,
                          recovery_count=recovery_count+?,
                          last_recovered_at=CASE WHEN ? THEN ? ELSE last_recovered_at END
                   WHERE id=? AND status NOT IN ({terminal})
                     AND (not_before='' OR not_before <= ?)
                     AND (lease_owner='' OR lease_expires_at=''
                          OR julianday(lease_expires_at)<=julianday(?))""".format(
                    terminal=", ".join("?" for _ in TERMINAL_STATUSES),
                ),
                (execution.token, self._lease_expiry(lease_seconds), execution.generation,
                 1 if recovered else 0, 1 if recovered else 0, now, row["id"],
                 *sorted(TERMINAL_STATUSES), now, now),
            )
            if cursor.rowcount != 1:
                # The run stopped being claimable inside the lock. The issued
                # generation stays in the registry without a row fence, and
                # the next attempt adopts that same generation and token.
                return None
            if recovered:
                self._record_recovery(conn, row["id"], row, execution.token)
            claimed = self._row_to_dict(conn.execute(
                "SELECT * FROM automation_runs WHERE id=?", (row["id"],),
            ).fetchone())
        return claimed

    def claim_run(
        self, run_id: str, issue_fence, lease_seconds: int = 120, *, ignore_not_before: bool = False,
    ) -> dict[str, Any] | None:
        """Claim one named run and return the row carrying its issued fence.

        A live lease held by another attempt refuses the claim, so a second
        caller cannot advance or cancel work that is still running. An expired
        lease is recoverable: the new attempt gets a fresh fence and the old
        token stops authorizing writes. Issuance stays inside the domain write
        transaction for the same reason as ``claim_next_active``. The returned
        snapshot embeds the issued ``TaskExecution`` so the caller validates
        and releases exactly what this transaction granted — a second read
        could already show another attempt's credentials.
        """
        now = utc_now_iso()
        with sqlite_transaction(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._claim_candidates(conn, run_id=run_id, now=now, ignore_not_before=ignore_not_before)
            if row is None:
                return None
            if str(row["lease_owner"] or "") and not self.lease_expired(row["lease_expires_at"], now):
                return None
            execution = issue_fence(self._row_to_dict(row) or {})
            recovered = bool(row["lease_owner"])
            cursor = conn.execute(
                """UPDATE automation_runs SET lease_owner=?,lease_expires_at=?,
                          execution_generation=?,
                          recovery_count=recovery_count+?,
                          last_recovered_at=CASE WHEN ? THEN ? ELSE last_recovered_at END
                   WHERE id=? AND status NOT IN ({terminal})
                     AND (? OR not_before='' OR not_before <= ?)
                     AND (lease_owner='' OR lease_expires_at=''
                          OR julianday(lease_expires_at)<=julianday(?))""".format(
                    terminal=", ".join("?" for _ in TERMINAL_STATUSES),
                ),
                (execution.token, self._lease_expiry(lease_seconds), execution.generation,
                 1 if recovered else 0, 1 if recovered else 0, now, run_id,
                 *sorted(TERMINAL_STATUSES), int(ignore_not_before), now, now),
            )
            if cursor.rowcount != 1:
                return None
            if recovered:
                self._record_recovery(conn, run_id, row, execution.token)
            claimed = self._row_to_dict(conn.execute(
                "SELECT * FROM automation_runs WHERE id=?", (run_id,),
            ).fetchone())
        return claimed

    @staticmethod
    def lease_expired(lease_expires_at: str, now: str | None = None) -> bool:
        """Treat an unreadable expiry as expired for authorization."""
        expiry = try_parse_utc(lease_expires_at)
        reference = try_parse_utc(now) if now else utc_now()
        return expiry is None or reference is None or expiry <= reference

    def _record_recovery(self, conn: sqlite3.Connection, run_id: str, previous: sqlite3.Row,
                         token: str) -> None:
        """The recovery receipt must commit with the new execution generation."""
        expiry = try_parse_utc(str(previous["lease_expires_at"] or ""))
        expired_seconds = (
            max(0, int((utc_now() - expiry).total_seconds())) if expiry is not None else None
        )
        payload: dict[str, Any] = {
            "previous_fence": bool(previous["lease_owner"]), "new_fence": bool(token),
            "generation": previous["execution_generation"] + 1,
            "status": str(previous["status"] or ""),
            "recovery_count": int(previous["recovery_count"] or 0) + 1,
        }
        if expired_seconds is not None:
            payload["lease_expired_seconds"] = expired_seconds
        self._insert_event(
            conn, run_id, "recovery", "warning",
            "Controller reclaimed an expired automation lease",
            payload,
            trace_id=str(previous["trace_id"] or run_id), event_type="run.recovered",
            operation_id=f"{run_id}:recovered:{previous['execution_generation'] + 1}", from_status="", to_status="",
        )

    def release_claim(self, run_id: str, token: str) -> None:
        """Release the fence this attempt holds; a successor's fence is untouched."""
        with sqlite_transaction(self._connect()) as conn:
            conn.execute(
                "UPDATE automation_runs SET lease_owner='',lease_expires_at='' "
                "WHERE id=? AND lease_owner=?",
                (run_id, token),
            )

    def renew_claim(self, run_id: str, token: str, lease_seconds: int = 120) -> bool:
        import time

        for attempt in range(3):
            now = utc_now_iso()
            try:
                with sqlite_transaction(self._connect()) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    current = self._row_to_dict(conn.execute(
                        "SELECT * FROM automation_runs WHERE id=?", (run_id,),
                    ).fetchone())
                    if (current is None or not token or current["lease_owner"] != token
                            or not fence_is_current(current)):
                        return False
                    if self.lease_expired(str(current.get("lease_expires_at") or ""), now):
                        return False
                    cursor = conn.execute(
                        """UPDATE automation_runs SET lease_expires_at=?
                           WHERE id=? AND lease_owner=?
                             AND julianday(lease_expires_at) > julianday(?)""",
                        (self._lease_expiry(lease_seconds), run_id, token, now),
                    )
                return cursor.rowcount == 1
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                    raise
                if attempt == 2:
                    raise
                time.sleep(0.15 * (attempt + 1))
        return False

    def lease_terminal_run(
        self, run_id: str, lease_seconds: int = 120, *, include_reconcile: bool = False,
    ) -> str:
        """Take a short mutual-exclusion lease on a finished run's leftovers.

        Releasing a completed run's device reservation is not a state
        transition, so it needs no execution fence: a compare-and-swap on the
        lease column is enough to keep two cleanups from running at once.
        ``include_reconcile`` is the operator-reviewed path: it also leases
        terminal runs whose cleanup is durably ``reconcile_required``.
        Returns the token to pass back, or ``''`` when another holder or an
        unfinished run refuses the lease.
        """
        token = uuid.uuid4().hex
        now = utc_now_iso()
        cleanup = ("json_extract(CASE WHEN json_valid(result_json) THEN result_json ELSE '{}' END,"
                   "                                                     '$.resource_cleanup.state')")
        pending_states = "'pending'" + (",'reconcile_required'" if include_reconcile else "")
        with sqlite_transaction(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                f"""UPDATE automation_runs SET lease_owner=?, lease_expires_at=?
                   WHERE id=? AND (status=? OR (status IN ('failed','jenkins_failed','artifact_missing','flash_failed','aoa_failed','wifi_failed','test_failed','analysis_failed','reporting_failed','cancelled')
                     AND {cleanup} IN ({pending_states})))
                     AND (lease_owner='' OR lease_expires_at=''
                          OR julianday(lease_expires_at)<=julianday(?))""",
                (token, self._lease_expiry(lease_seconds), run_id, RUN_STATUS_COMPLETED, now),
            )
        return token if cursor.rowcount == 1 else ''
