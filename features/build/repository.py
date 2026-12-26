from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any

from features.build.models import JOB_COMPLETED, JOB_RUNNING, BuildServerConfig, BuildTemplateConfig
from foundation.observability.timestamps import utc_iso as utc_now_iso
from foundation.ports.system_event import record_run_system_event
from foundation.storage.database import open_write_sqlite, sqlite_transaction
from foundation.task_runtime.lifecycle import idempotency_key, validate_transition
from foundation.task_runtime.mirror import (
    bound_task_registry,
    ensure_task_outbox,
    flush_task_outbox,
    reconcile_task_outbox_conflict,
    register_task_outbox_path,
    stage_task_mirror,
    summarize_task_outbox,
)


register_task_outbox_path('build/build.sqlite3')


def _recorded_build_bridge(job: dict[str, Any], current: str, target: str) -> str | None:
    """The only build predecessor this row can prove: a recorded start."""
    if not str(job.get('started_at') or '').strip():
        return None
    if (
        current == 'queued'
        and target in {'completed', 'failed', 'cancelled'}
        and validate_transition('build_job', 'queued', 'running')
        and validate_transition('build_job', 'running', target)
    ):
        return 'running'
    return None


JOB_COLUMNS = [
    'id',
    'server_id',
    'template_id',
    'source_type',
    'source_key',
    'owner',
    'actor_id',
    'automation_run_id',
    'status',
    'remote_session',
    'remote_workspace',
    'remote_log_path',
    'command',
    'parameters_json',
    'artifact_json',
    'error',
    'created_at',
    'updated_at',
    'started_at',
    'finished_at',
    'sdk_source_id',
    'sdk_revision',
    'manifest_json',
    'patch_receipt_json',
    'log_seal_json',
    'log_archive_json',
    'remote_log_binding_json',
    'evidence_seal_json',
]


class BuildStore:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self._schema_lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _open_connection(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        return open_write_sqlite(self.db_path)

    def _connect(self) -> sqlite3.Connection:
        conn = self._open_connection()
        schema_exists = (
            conn.execute(
                """SELECT 1 FROM sqlite_master
               WHERE type='table' AND name='build_jobs'"""
            ).fetchone()
            is not None
        )
        if not schema_exists:
            conn.close()
            self._init_schema()
            conn = self._open_connection()
        return conn

    def _init_schema(self) -> None:
        with self._schema_lock, sqlite_transaction(self._open_connection()) as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute("""
                CREATE TABLE IF NOT EXISTS build_jobs (
                    id TEXT PRIMARY KEY,
                    server_id TEXT NOT NULL,
                    template_id TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_key TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    actor_id TEXT NOT NULL DEFAULT '',
                    automation_run_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    remote_session TEXT NOT NULL,
                    remote_workspace TEXT NOT NULL,
                    remote_log_path TEXT NOT NULL,
                    command TEXT NOT NULL,
                    parameters_json TEXT NOT NULL,
                    artifact_json TEXT NOT NULL,
                    error TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL,
                    attempt_generation INTEGER NOT NULL DEFAULT 0,
                    execution_token TEXT NOT NULL DEFAULT ''
                )
            """)
            existing_cols = {row['name'] for row in conn.execute('PRAGMA table_info(build_jobs)')}
            for col_name, col_def in (
                ('actor_id', "TEXT NOT NULL DEFAULT ''"),
                ('attempt_generation', 'INTEGER NOT NULL DEFAULT 0'),
                ('execution_token', "TEXT NOT NULL DEFAULT ''"),
                ('cancel_requested', 'INTEGER NOT NULL DEFAULT 0'),
                ('sdk_source_id', "TEXT NOT NULL DEFAULT ''"),
                ('sdk_revision', "TEXT NOT NULL DEFAULT ''"),
                ('manifest_json', "TEXT NOT NULL DEFAULT ''"),
                ('patch_receipt_json', "TEXT NOT NULL DEFAULT ''"),
                ('log_seal_json', "TEXT NOT NULL DEFAULT ''"),
                ('log_archive_json', "TEXT NOT NULL DEFAULT ''"),
                ('remote_log_binding_json', "TEXT NOT NULL DEFAULT ''"),
                ('evidence_seal_json', "TEXT NOT NULL DEFAULT ''"),
            ):
                if col_name not in existing_cols:
                    conn.execute(f'ALTER TABLE build_jobs ADD COLUMN {col_name} {col_def}')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_build_jobs_status ON build_jobs(status, updated_at)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_build_jobs_source ON build_jobs(source_key)')
            ensure_task_outbox(conn)

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row else None

    def create_job(self, job: dict[str, Any]) -> dict[str, Any]:
        values = {column: str(job.get(column, '')) for column in JOB_COLUMNS}
        values['owner'] = values['owner'].strip()
        values['actor_id'] = values['actor_id'].strip()
        columns_sql = ', '.join(JOB_COLUMNS)
        placeholders = ', '.join('?' for _ in JOB_COLUMNS)
        with sqlite_transaction(self._connect()) as conn:
            conn.execute('BEGIN IMMEDIATE')
            # An automated dispatch declares its own identity contract first, so
            # its conflict reasons stay specific to that path.
            prior = self._find_automated_job(conn, values)
            if prior is not None:
                return prior
            # The acting principal is stored as declared; a build job without one
            # is an incomplete identity, never one borrowed from its owner. The
            # store refuses it here so no direct caller can bypass the contract.
            if not values['owner'] or not values['actor_id']:
                raise ValueError('Build job requires an explicit Owner and Actor')
            conn.execute(
                f'INSERT INTO build_jobs ({columns_sql}) VALUES ({placeholders})',
                [values[column] for column in JOB_COLUMNS],
            )
            self._stage_build(conn, values)
        self._deliver_build_outbox()
        return self.get_job(values['id'])

    @staticmethod
    def _find_automated_job(conn: sqlite3.Connection, job: dict[str, Any]) -> dict[str, Any] | None:
        if not job.get('automation_run_id'):
            return None
        owner = str(job.get('owner') or '').strip()
        actor = str(job.get('actor_id') or '').strip()
        if not owner or not actor or not job.get('source_key'):
            raise ValueError('Automated build requires owner, actor and idempotency key')
        matches = conn.execute(
            'SELECT * FROM build_jobs WHERE automation_run_id=? AND source_key=?',
            (job['automation_run_id'], job['source_key']),
        ).fetchall()
        if len(matches) > 1:
            raise ValueError('Conflicting automated build records require reconciliation')
        if not matches:
            return None
        prior = dict(matches[0])
        if (
            prior['owner'] != owner
            or prior['server_id'] != job.get('server_id', '')
            or prior['template_id'] != job.get('template_id', '')
            or json.loads(prior['parameters_json'] or '{}') != json.loads(job.get('parameters_json') or '{}')
            # The pinned SDK workspace is part of what the run asked for: a
            # retry against a different pin is not the same build.
            or str(prior.get('sdk_source_id') or '') != str(job.get('sdk_source_id') or '')
            or str(prior.get('sdk_revision') or '') != str(job.get('sdk_revision') or '')
            or json.loads(prior.get('manifest_json') or '{}').get('gerrit_patch')
            != json.loads(job.get('manifest_json') or '{}').get('gerrit_patch')
            or json.loads(prior.get('manifest_json') or '{}').get('gerrit_workspace_mode', '')
            != json.loads(job.get('manifest_json') or '{}').get('gerrit_workspace_mode', '')
            or json.loads(prior.get('manifest_json') or '{}').get('gerrit_keep_patch')
            != json.loads(job.get('manifest_json') or '{}').get('gerrit_keep_patch')
            or json.loads(prior.get('manifest_json') or '{}').get('require_vendor_boot', False)
            != json.loads(job.get('manifest_json') or '{}').get('require_vendor_boot', False)
            or ('project_identity' in json.loads(job.get('manifest_json') or '{}')
                and json.loads(prior.get('manifest_json') or '{}').get('project_identity')
                != json.loads(job.get('manifest_json') or '{}').get('project_identity'))
            or ('patch_compatibility' in json.loads(job.get('manifest_json') or '{}')
                and json.loads(prior.get('manifest_json') or '{}').get('patch_compatibility')
                != json.loads(job.get('manifest_json') or '{}').get('patch_compatibility'))
        ):
            raise ValueError('Automated build idempotency conflict')
        if prior['actor_id'] != actor:
            raise ValueError('Automated build actor conflict')
        return prior

    def find_automated_job(self, job: dict[str, Any]) -> dict[str, Any] | None:
        with sqlite_transaction(self._connect()) as conn:
            return self._find_automated_job(conn, job)

    def migrate_queued_patch_evidence(self, job: dict, identity: dict, compatibility: dict | None) -> dict:
        """Attach missing proof to an unclaimed legacy job only after service verification."""
        before = str(job.get("manifest_json") or "")
        manifest = json.loads(before or "{}")
        if not manifest.get("gerrit_patch") or manifest.get("project_identity") not in (None, identity):
            raise ValueError("Legacy patch evidence conflicts with original build identity")
        if manifest.get("patch_compatibility") not in (None, compatibility):
            raise ValueError("Legacy patch compatibility proof conflicts")
        manifest["project_identity"] = identity
        if compatibility is not None:
            manifest["patch_compatibility"] = compatibility
        after = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))
        with sqlite_transaction(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                """UPDATE build_jobs SET manifest_json=?, updated_at=?
                   WHERE id=? AND owner=? AND actor_id=? AND manifest_json=?
                     AND status='queued' AND COALESCE(attempt_generation, 0)=0
                     AND COALESCE(remote_session, '')='' AND COALESCE(remote_log_path, '')=''
                     AND COALESCE(cancel_requested, 0)=0""",
                (after, utc_now_iso(), job["id"], job["owner"], job["actor_id"], before),
            )
            if cursor.rowcount != 1:
                raise ValueError("Legacy build changed during patch evidence migration")
        return self.get_job(job["id"])

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with sqlite_transaction(self._connect()) as conn:
            row = conn.execute('SELECT * FROM build_jobs WHERE id = ?', (job_id,)).fetchone()
        return self._row_to_dict(row)

    def list_jobs(self, status: str = '', limit: int = 50, *, owner: str | None = None) -> list[dict[str, Any]]:
        """Apply owner/status filters before LIMIT so other accounts never
        hide a user's builds from their own recent-job listing.

        owner=None is an explicit privileged all-owner query; owner="" is
        an owner filter, not a request to list everything.
        """
        limit = max(1, min(int(limit or 50), 500))
        conditions = []
        params: list[Any] = []
        if owner is not None:
            conditions.append('owner = ?')
            params.append(owner)
        if status:
            conditions.append('status = ?')
            params.append(status)
        where = ' WHERE ' + ' AND '.join(conditions) if conditions else ''
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                'SELECT * FROM build_jobs' + where + ' ORDER BY created_at DESC, id DESC LIMIT ?',
                (*params, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_archive_attempts(self) -> list[tuple[str, int]]:
        """Uncapped identity and generation inventory for archive reconciliation."""
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute("SELECT id, attempt_generation FROM build_jobs")
            return [(str(row["id"]), int(row["attempt_generation"] or 0)) for row in rows]

    def list_pending_evidence_seals(self, limit: int = 25) -> list[str]:
        """Completed jobs whose artifact digests are not sealed yet.

        The state column keeps the scan bounded: a job is listed until an
        artifact sealing pass records it sealed. ``updated_at`` moves forward
        on every attempt, so a repeatedly unreadable job does not starve the
        tail of the queue.
        """
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                """SELECT id FROM build_jobs
                   WHERE status = 'completed'
                     AND artifact_json NOT IN ('', '[]')
                     AND CASE WHEN json_valid(evidence_seal_json)
                         THEN COALESCE(json_extract(evidence_seal_json, '$.state'), '')
                         ELSE '' END != 'sealed'
                   ORDER BY updated_at ASC, id ASC LIMIT ?""",
                (max(1, min(200, int(limit))),),
            ).fetchall()
            return [str(row['id']) for row in rows]

    def list_pending_log_archives(self, limit: int = 5) -> list[str]:
        """Bounded, oldest-first reconciliation of terminal jobs with a log."""
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                """SELECT id FROM build_jobs
                   WHERE status IN ('completed','failed','cancelled')
                     AND remote_log_path != ''
                     AND CASE WHEN json_valid(log_archive_json)
                         THEN COALESCE(json_extract(log_archive_json, '$.state'), '')
                         ELSE '' END NOT IN ('cleaned','local','unsupported')
                   ORDER BY updated_at ASC, id ASC LIMIT ?""",
                (max(1, min(50, int(limit))),),
            ).fetchall()
            return [str(row['id']) for row in rows]

    def list_queued_jobs(self) -> list[dict[str, Any]]:
        """Return all queued job identities in FIFO order for scheduling."""
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, server_id FROM build_jobs WHERE status = 'queued' ORDER BY created_at ASC, id ASC"
            ).fetchall()
        return [dict(row) for row in rows]

    def count_running_jobs(self, server_id: str) -> int:
        """Count every running job on the selected server."""
        with sqlite_transaction(self._connect()) as conn:
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM build_jobs WHERE server_id = ? AND status = 'running'",
                    (server_id,),
                ).fetchone()[0]
            )

    def has_running_workspace_job(
        self,
        server_id: str,
        remote_workspace: str,
        *,
        exclusive_workspace: bool = True,
    ) -> bool:
        """Return whether a running build job already occupies the target workspace."""
        workspace = str(remote_workspace or "").strip()
        if not workspace:
            return False
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                "SELECT manifest_json FROM build_jobs "
                "WHERE server_id = ? AND remote_workspace = ? AND status = 'running'",
                (server_id, workspace),
            ).fetchall()
        if exclusive_workspace:
            return bool(rows)
        for row in rows:
            manifest = json.loads(row["manifest_json"] or "{}")
            if manifest.get("gerrit_workspace_mode") == "in_place":
                return True
        return False

    def list_running_job_ids(self, server_id: str, *, owner: str, limit: int = 3) -> list[str]:
        """Newest running job IDs visible to the requesting owner."""
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id FROM build_jobs WHERE server_id = ? AND owner = ? AND status = 'running' "
                "ORDER BY started_at DESC, id ASC LIMIT ?",
                (server_id, owner, max(1, int(limit))),
            ).fetchall()
        return [str(row["id"]) for row in rows]

    def update_job(
        self,
        job_id: str,
        *,
        expected_status: str | None = None,
        expected_generation: int | None = None,
        expected_token: str | None = None,
        **updates: Any,
    ) -> dict[str, Any]:
        """Update a job only while its observed status and execution fence hold."""
        immutable = {
            'owner', 'actor_id', 'automation_run_id', 'source_key',
            'attempt_generation', 'execution_token',
            'sdk_source_id', 'sdk_revision', 'manifest_json',
        }
        if immutable & updates.keys():
            raise ValueError('Build task identity is immutable')
        if 'patch_receipt_json' in updates and (
            updates.get('status') != JOB_COMPLETED or expected_status != JOB_RUNNING
            or expected_generation is None or not expected_token
        ):
            raise ValueError('A patch receipt requires completion of the claimed build attempt')
        allowed = set(JOB_COLUMNS) - {'id', 'created_at'}
        clean = {key: str(value) for key, value in updates.items() if key in allowed}
        clean['updated_at'] = utc_now_iso()
        assignments = ', '.join(f'{key} = ?' for key in clean)
        previous_status = ''
        with sqlite_transaction(self._connect()) as conn:
            fenced = 'status' in clean or expected_generation is not None or expected_token is not None
            if fenced:
                conn.execute('BEGIN IMMEDIATE')
                current = conn.execute('SELECT * FROM build_jobs WHERE id = ?', (job_id,)).fetchone()
                if current is None:
                    return None
                previous_status = str(current['status'] or '')
                # A claimed build has one generation and token. A status write
                # that omits either of them is not that execution.
                issued = (
                    int(current['attempt_generation'] or 0) != 0
                    or str(current['execution_token'] or '') != ''
                )
                if (
                    'status' in clean
                    and issued
                    and (expected_generation is None or expected_token is None)
                ):
                    return self._row_to_dict(current)
                if expected_status is not None and current['status'] != expected_status:
                    return self._row_to_dict(current)
                if (
                    expected_generation is not None
                    and int(current['attempt_generation'] or 0) != int(expected_generation)
                ):
                    return self._row_to_dict(current)
                if (
                    expected_token is not None
                    and str(current['execution_token'] or '') != expected_token
                ):
                    return self._row_to_dict(current)
                if 'status' in clean and not validate_transition('build_job', current['status'], clean['status']):
                    raise ValueError(f'invalid build job transition: {current["status"]} -> {clean["status"]}')
            condition = 'id = ?'
            params: list[Any] = [*clean.values(), job_id]
            if expected_status is not None:
                condition += ' AND status = ?'
                params.append(expected_status)
            if expected_generation is not None:
                condition += ' AND attempt_generation = ?'
                params.append(int(expected_generation))
            if expected_token is not None:
                condition += ' AND execution_token = ?'
                params.append(expected_token)
            conn.execute(
                f'UPDATE build_jobs SET {assignments} WHERE {condition}',
                params,
            )
            if 'status' in clean:
                current = conn.execute('SELECT * FROM build_jobs WHERE id = ?', (job_id,)).fetchone()
                staged = self._row_to_dict(current)
                if staged is not None and staged.get('status') == clean['status']:
                    self._stage_build(conn, staged)
        self._deliver_build_outbox()
        updated = self.get_job(job_id)
        if (
            updated
            and 'status' in clean
            and previous_status
            and str(updated.get('status') or '') == clean['status']
            and previous_status != clean['status']
        ):
            run_id = str(updated.get('automation_run_id') or '').strip()
            status = clean['status']
            if run_id and status in {'completed', 'failed', 'cancelled'}:
                error = str(updated.get('error') or '').strip()
                message = f"构建任务 {job_id} {status}"
                if error:
                    message = f"{message}: {error}"
                record_run_system_event(
                    run_id=run_id,
                    component='build',
                    stage='build',
                    level='error' if status == 'failed' else (
                        'warning' if status == 'cancelled' else 'info'
                    ),
                    source='build_job',
                    message=message,
                    payload={
                        'build_job_id': job_id,
                        'status': status,
                        'error': error,
                        'template_id': str(updated.get('template_id') or ''),
                        'server_id': str(updated.get('server_id') or ''),
                    },
                    dedup_key=f"build:{job_id}:{status}:{updated.get('attempt_generation') or 0}",
                )
        return updated

    def mark_cancel_requested(self, job_id: str) -> dict[str, Any] | None:
        """Remember a stop request without treating the build as exited."""
        with sqlite_transaction(self._connect()) as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute(
                """UPDATE build_jobs SET cancel_requested=1, updated_at=?
                   WHERE id=? AND status NOT IN ('completed', 'failed', 'cancelled')""",
                (utc_now_iso(), job_id),
            )
            row = conn.execute('SELECT * FROM build_jobs WHERE id = ?', (job_id,)).fetchone()
        return self._row_to_dict(row)

    def delete_job(self, job_id: str) -> bool:
        with sqlite_transaction(self._connect()) as conn:
            cursor = conn.execute('DELETE FROM build_jobs WHERE id = ?', (job_id,))
        return cursor.rowcount == 1

    def claim_queued_job(
        self,
        job_id: str,
        *,
        server_id: str,
        max_concurrent: int,
        remote_workspace: str | None = None,
        exclusive_workspace: bool = False,
    ) -> dict[str, Any] | None:
        """Atomically claim a queued job for one worker.

        The conditional update is the cross-process mutex. Returning ``None``
        means another worker already claimed, cancelled, or completed it.
        """
        if not validate_transition('build_job', 'queued', 'running'):
            raise ValueError('invalid build job transition: queued -> running')
        now = utc_now_iso()
        with sqlite_transaction(self._connect()) as conn:
            # Protect capacity calculation and state transition in one
            # cross-process write transaction.
            conn.execute('BEGIN IMMEDIATE')
            if max_concurrent > 0:
                running = conn.execute(
                    """
                    SELECT COUNT(*) FROM build_jobs
                    WHERE server_id = ? AND status = 'running'
                    """,
                    (server_id,),
                ).fetchone()[0]
                if running >= max_concurrent:
                    return None
            target_row = conn.execute(
                'SELECT remote_workspace, manifest_json FROM build_jobs WHERE id = ?',
                (job_id,),
            ).fetchone()
            effective_workspace = str(
                remote_workspace if remote_workspace is not None else (
                    target_row['remote_workspace'] if target_row else ''
                )
            ).strip()
            target_manifest = json.loads((target_row['manifest_json'] if target_row else '') or '{}')
            need_exclusive = exclusive_workspace or (target_manifest.get('gerrit_workspace_mode') == 'in_place')
            if effective_workspace:
                active_ws_rows = conn.execute(
                    "SELECT manifest_json FROM build_jobs WHERE server_id = ? AND remote_workspace = ? AND status = 'running'",
                    (server_id, effective_workspace),
                ).fetchall()
                if active_ws_rows and (
                    need_exclusive
                    or any(json.loads(r['manifest_json'] or '{}').get('gerrit_workspace_mode') == 'in_place' for r in active_ws_rows)
                ):
                    return None
            cursor = conn.execute(
                """
                UPDATE build_jobs
                SET status = 'running',
                    attempt_generation = attempt_generation + 1,
                    execution_token = ?,
                    started_at = ?, updated_at = ?,
                    remote_workspace = COALESCE(?, remote_workspace)
                WHERE id = ? AND status = 'queued'
                """,
                (uuid.uuid4().hex, now, now, remote_workspace, job_id),
            )
            if cursor.rowcount != 1:
                return None
            row = conn.execute(
                'SELECT * FROM build_jobs WHERE id = ?',
                (job_id,),
            ).fetchone()
            job = self._row_to_dict(row)
            self._stage_build(conn, job or {})
        self._deliver_build_outbox()
        return job

    def _deliver_build_outbox(self) -> None:
        """Flush new receipts, then repair quarantined heads the domain can prove."""
        flush_task_outbox(self.db_path)
        for item in summarize_task_outbox(self.db_path).get('conflicts') or []:
            self.repair_outbox_conflict(
                seq=int(item['seq']),
                expected_reason=str(item.get('conflict_reason') or ''),
            )

    def repair_outbox_conflict(self, *, seq: int, expected_reason: str) -> bool:
        """Redeliver one quarantined build receipt after its recorded cause is repaired.

        The receipt itself is not edited. A reason that does not match the
        quarantine is refused. A completion that skipped the registry's running
        state is delivered only when this build row already recorded a start.
        """
        reason = str(expected_reason or '').strip()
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
        if row is None or row['kind'] != 'build_job':
            return False
        job = self.get_job(str(row['task_id']))
        if (
            job is None
            or job.get('status') != row['status']
            or job.get('owner') != row['owner_id']
            or str(job.get('actor_id') or '') != str(row['actor_id'] or '')
        ):
            return False
        registry = bound_task_registry()
        if registry is None:
            return False
        durable_id = idempotency_key('build_job', row['task_id'], owner_id=row['owner_id'])
        record = registry.get(durable_id, owner_id=row['owner_id'])
        if record is None or record.actor_id != row['actor_id']:
            return False
        target = str(row['status'])
        if record.status != target and not validate_transition('build_job', record.status, target):
            bridge = _recorded_build_bridge(job, record.status, target)
            if bridge is None:
                return False
            registry.project_committed_state(durable_id, owner_id=row['owner_id'], status=bridge)
        return reconcile_task_outbox_conflict(self.db_path, seq=int(seq), expected_reason=reason)

    def _stage_build(self, conn: sqlite3.Connection, job: dict[str, Any]) -> None:
        # Creation rejects a job without an acting principal, so every stored
        # row can be projected under the identity it recorded.
        stage_task_mirror(
            conn, 'build_job', str(job.get('id') or ''),
            owner_id=str(job.get('owner') or ''),
            actor_id=str(job.get('actor_id') or '').strip(),
            status=str(job.get('status') or ''),
        )


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding='utf-8') or '{}')


class BuildConfigRepository:
    def __init__(self, config_path: str | Path):
        self.config_path = Path(config_path)

    def load(self) -> dict[str, Any]:
        return _read_json(self.config_path)

    def list_servers(self) -> list[dict[str, Any]]:
        data = self.load()
        items = []
        for raw in data.get('servers') or []:
            if not isinstance(raw, dict):
                continue
            try:
                item = BuildServerConfig(**raw).model_dump()
            except Exception:
                continue
            if item['id']:
                items.append(item)
        return items

    def get_server(self, server_id: str) -> dict[str, Any] | None:
        return next((item for item in self.list_servers() if item['id'] == server_id), None)

    def list_templates(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        data = self.load()
        items = []
        for raw in data.get('templates') or []:
            if not isinstance(raw, dict):
                continue
            try:
                item = BuildTemplateConfig(**raw).model_dump()
            except Exception:
                continue
            if item['id'] and (not enabled_only or item['enabled']):
                items.append(item)
        return items

    def get_template(self, template_id: str) -> dict[str, Any] | None:
        return next((item for item in self.list_templates() if item['id'] == template_id), None)
