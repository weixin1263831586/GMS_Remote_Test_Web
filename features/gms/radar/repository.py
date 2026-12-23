"""Durable schedule, scan claims, and before/after change records."""

import json
import logging
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from foundation.database import ensure_schema
from foundation.error_model import ApiError
from foundation.process_sync import release_sync_lock, try_acquire_sync_lock
from foundation.sqlite_store import SqliteStore, ensure_columns
from foundation.task_lifecycle import (
    TaskKindContract,
    TaskPhase,
    TaskScope,
    idempotency_key,
    register_task_kind,
    validate_transition,
)
from foundation.task_mirror import (
    bound_task_registry,
    ensure_task_outbox,
    flush_task_outbox,
    quarantined_outbox_head,
    reconcile_task_outbox_conflict,
    register_task_outbox_path,
    stage_task_mirror,
    summarize_task_outbox,
)
from foundation.timestamps import as_utc, parse_utc, utc_iso

from .models import RadarConfig, next_scan, utc_now
from .periods import aggregate_period, closed_periods, period_bounds


logger = logging.getLogger(__name__)
register_task_outbox_path('gms_update_radar_v2.sqlite3')

# 限制单次每日扫描的明细规模；超出部分保留总量与截断标记，周期汇总
# 将缺失明细计为证据不完整，而不是把截断后的结果当成完整变化。
MAX_CHANGES_PER_RUN = 2000
# 每日终态记录仅在超出保留天数且不属于最近保留数量时清理。
# 周期快照独立保留，不随每日历史删除。
RETAINED_RUNS = 200
RETAINED_DAYS = 62
MAX_PERIOD_CHANGES = 20000

_SCAN_TRANSITION_TABLE = {'running': {'completed', 'partial', 'failed', 'interrupted'}}
# Radar scans report page counts, not a percent, so the contract declares no
# progress field; partial results are their own phase rather than a success.
RADAR_SCAN = register_task_kind(
    TaskKindContract(
        kind='radar_scan',
        scope=TaskScope.ACCOUNT,
        transitions=_SCAN_TRANSITION_TABLE,
        phases={
            'running': TaskPhase.RUNNING,
            'completed': TaskPhase.SUCCEEDED,
            'partial': TaskPhase.PARTIAL,
            'failed': TaskPhase.FAILED,
            'interrupted': TaskPhase.FAILED,
        },
        terminal=frozenset({'completed', 'partial', 'failed', 'interrupted'}),
        resumable=frozenset({'running'}),
        cancellable=frozenset({'running'}),
    )
)

RADAR_SYSTEM_SCAN = register_task_kind(replace(RADAR_SCAN, kind='radar_system_scan', scope=TaskScope.SYSTEM))

SCHEMA = """
    BEGIN IMMEDIATE;
    CREATE TABLE IF NOT EXISTS radar_settings (
        id INTEGER PRIMARY KEY CHECK(id=1), config TEXT NOT NULL,
        next_run_at TEXT, owner_id TEXT NOT NULL DEFAULT '',
        username TEXT NOT NULL DEFAULT '', actor_id TEXT NOT NULL DEFAULT '',
        scope TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS radar_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, trigger TEXT NOT NULL,
        slot TEXT UNIQUE, status TEXT NOT NULL, started_at TEXT NOT NULL,
        finished_at TEXT, config TEXT NOT NULL, owner_id TEXT NOT NULL,
        username TEXT NOT NULL, actor_id TEXT NOT NULL DEFAULT '',
        scope TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '{}',
        email_status TEXT NOT NULL DEFAULT 'pending',
        email_error TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS radar_changes (
        id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL,
        category TEXT NOT NULL, entity_key TEXT NOT NULL,
        change_type TEXT NOT NULL, before_json TEXT, after_json TEXT
    );
    CREATE INDEX IF NOT EXISTS radar_changes_run ON radar_changes(run_id,id);
"""

ACCOUNT_SCOPE = 'account'
SYSTEM_SCOPE = 'system'


def validate_scope_identity(scope, owner_id, actor_id) -> tuple[str, str]:
    """Check the identity a trusted entrypoint declared for its scope.

    ACCOUNT scans name both the owning account and the acting principal; SYSTEM
    scans (anonymous development mode, deployment defaults) carry neither.
    The scope is declared by the caller, never inferred from an empty owner.
    """
    owner, actor = str(owner_id or '').strip(), str(actor_id or '').strip()
    if scope == ACCOUNT_SCOPE:
        if not owner or not actor:
            raise ApiError.forbidden('Radar account scope requires explicit Owner and Actor')
    elif scope == SYSTEM_SCOPE:
        if owner or actor:
            raise ApiError.forbidden('Radar system scope must not carry an account identity')
    else:
        raise ApiError.forbidden('Radar scan scope must be declared as account or system')
    return owner, actor


class RadarStore:
    def __init__(self, path: Path):
        self.path = path
        self.scan_lock = path.with_suffix('.scan.lock')
        self.mail_lock = path.with_suffix('.mail.lock')

    def _initialize(self, conn):
        with conn:
            conn.executescript(SCHEMA)
            for table in ('radar_settings', 'radar_runs'):
                added = ensure_columns(
                    conn,
                    table,
                    {
                        'actor_id': "TEXT NOT NULL DEFAULT ''",
                        'scope': "TEXT NOT NULL DEFAULT ''",
                    },
                    return_added=True,
                )
                if 'scope' in added:
                    # One-time upgrade of rows written before the scope was stored.
                    conn.execute(
                        f"UPDATE {table} SET scope=CASE WHEN owner_id='' THEN ? ELSE ? END",
                        (SYSTEM_SCOPE, ACCOUNT_SCOPE),
                    )
            ensure_task_outbox(conn)
            conn.execute(
                'INSERT OR IGNORE INTO radar_settings(id,config,scope) VALUES(1,?,?)',
                (json.dumps(RadarConfig().model_dump(mode='json')), SYSTEM_SCOPE),
            )

    def _stage_run(self, conn, run_id, status, scope, owner_id, actor_id) -> None:
        owner, actor = validate_scope_identity(scope, owner_id, actor_id)
        kind = RADAR_SCAN.kind if scope == ACCOUNT_SCOPE else RADAR_SYSTEM_SCAN.kind
        stage_task_mirror(conn, kind, str(run_id), owner_id=owner, actor_id=actor, status=str(status or '').strip())

    def _get_store(self) -> SqliteStore:
        store = getattr(self, '_sqlite_store', None)
        if store is None or store.db_path != self.path:
            init_fn = self._initialize

            class _RadarSqliteStore(SqliteStore):
                _REQUIRED_TABLES = frozenset({'radar_settings', 'radar_runs'})
                _BEGIN_IMMEDIATE_SCHEMA = False

                def _apply_schema(self, conn):
                    init_fn(conn)

            store = _RadarSqliteStore(self.path)
            self._sqlite_store = store
        return store

    @contextmanager
    def connect(self):
        conn = self._get_store()._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _initialize_for_reader(self, _reader):
        with self.connect():
            pass

    @contextmanager
    def connect_readonly(self):
        if not self.path.exists():
            with self.connect():
                pass
        with self._get_store()._readonly() as reader:
            ensure_schema(reader, self.path, self._initialize_for_reader)
            yield reader

    def settings(self):
        with self.connect() as conn:
            row = conn.execute('SELECT * FROM radar_settings WHERE id=1').fetchone()
            return {
                **RadarConfig.model_validate_json(row['config']).model_dump(mode='json'),
                'next_run_at': row['next_run_at'],
            }

    def save_settings(self, config, *, scope, owner_id='', username='', actor_id='', now=None):
        owner_id, actor_id = validate_scope_identity(scope, owner_id, actor_id)
        config = RadarConfig.model_validate(config).model_dump(mode='json')
        now = now or utc_now()
        with self.connect() as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM radar_settings WHERE id=1').fetchone()
            old = RadarConfig.model_validate_json(row['config']).model_dump(mode='json')
            changed = any(old[k] != config[k] for k in ('enabled', 'scan_time', 'timezone'))
            due = next_scan(config, now) if changed else row['next_run_at']
            conn.execute(
                'UPDATE radar_settings SET config=?,next_run_at=?,scope=?,owner_id=?,username=?,actor_id=? WHERE id=1',
                (json.dumps(config), due, scope, owner_id, username, actor_id),
            )
        return self.settings()

    def claim(self, trigger, *, scope='', owner_id='', username='', actor_id='', now=None, reserve_tasks=None):
        now = now or utc_now()
        with self.connect() as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            if conn.execute("SELECT 1 FROM radar_runs WHERE status='running'").fetchone():
                raise ApiError.conflict('雷达扫描正在进行中')
            row = conn.execute('SELECT * FROM radar_settings WHERE id=1').fetchone()
            config = RadarConfig.model_validate_json(row['config']).model_dump(mode='json')
            slot = None
            if trigger == 'schedule':
                due = row['next_run_at']
                if not config['enabled'] or not due or parse_utc(due) > as_utc(now):
                    return None
                slot = due
                scope, owner_id, username, actor_id = (row['scope'], row['owner_id'], row['username'], row['actor_id'])
                conn.execute('UPDATE radar_settings SET next_run_at=? WHERE id=1', (next_scan(config, now),))
            # Reserve exactly the persisted configuration before committing the claim.
            if reserve_tasks is not None:
                reserve_tasks(config['tasks'])
            owner_id, actor_id = validate_scope_identity(scope, owner_id, actor_id)
            cursor = conn.execute(
                """INSERT INTO radar_runs
                (trigger,slot,status,started_at,config,scope,owner_id,username,actor_id)
                VALUES(?,?,'running',?,?,?,?,?,?)""",
                (
                    trigger,
                    slot,
                    utc_iso(now, timespec='auto', zulu=False),
                    json.dumps(config),
                    scope,
                    owner_id,
                    username,
                    actor_id,
                ),
            )
            run_id = int(cursor.lastrowid)
            self._stage_run(conn, run_id, 'running', scope, owner_id, actor_id)
        self._deliver_radar_outbox()
        return run_id

    def finish(self, run_id, status, summary, changes, *, now=None):
        now = now or utc_now()
        with self.connect() as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            # Shutdown recovery and late scan-worker callbacks compete for this
            # row. Terminal states are immutable: a stale worker must not
            # resurrect an interrupted scan or duplicate its evidence rows.
            row = conn.execute('SELECT status,scope,owner_id,actor_id FROM radar_runs WHERE id=?', (run_id,)).fetchone()
            if row is None:
                raise ApiError.not_found('扫描记录不存在')
            if row['status'] != 'running':
                return
            validate_scope_identity(row['scope'], row['owner_id'], row['actor_id'])
            kind = RADAR_SCAN.kind if row['scope'] == ACCOUNT_SCOPE else RADAR_SYSTEM_SCAN.kind
            if not validate_transition(kind, row['status'], status):
                raise ValueError(f'Invalid radar scan status: {status}')
            if len(changes) > MAX_CHANGES_PER_RUN:
                # 真实总量保留在 summary（邮件与统计以此为准），明细只落前 N 条。
                summary = {**summary, 'changes_truncated': len(changes) - MAX_CHANGES_PER_RUN}
                changes = changes[:MAX_CHANGES_PER_RUN]
            conn.executemany(
                """INSERT INTO radar_changes
                (run_id,category,entity_key,change_type,before_json,after_json) VALUES(?,?,?,?,?,?)""",
                [
                    (
                        run_id,
                        item['category'],
                        item['key'],
                        item['type'],
                        json.dumps(item['before'], ensure_ascii=False),
                        json.dumps(item['after'], ensure_ascii=False),
                    )
                    for item in changes
                ],
            )
            conn.execute(
                'UPDATE radar_runs SET status=?,summary=?,finished_at=? WHERE id=?',
                (status, json.dumps(summary, ensure_ascii=False), utc_iso(now, timespec='auto', zulu=False), run_id),
            )
            # 清理同时超出每日保留天数及保留数量的终态记录与孤儿明细。
            conn.execute(
                """DELETE FROM radar_runs WHERE trigger IN ('manual','schedule')
                AND status!='running' AND julianday(finished_at)<=julianday(?) AND id NOT IN (
                SELECT id FROM radar_runs WHERE trigger IN ('manual','schedule') AND status!='running'
                ORDER BY id DESC LIMIT ?)""",
                ((now - timedelta(days=RETAINED_DAYS)).isoformat(), RETAINED_RUNS),
            )
            conn.execute('DELETE FROM radar_changes WHERE run_id NOT IN (SELECT id FROM radar_runs)')
            self._stage_run(conn, run_id, status, row['scope'], row['owner_id'], row['actor_id'])
        self._deliver_radar_outbox()

    def prepare_periods(self, now=None):
        """Close each calendar period once; keep snapshots independently of daily history."""
        now = now or utc_now()
        created = []
        with self.connect() as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            setting = conn.execute('SELECT * FROM radar_settings WHERE id=1').fetchone()
            config = RadarConfig.model_validate_json(setting['config']).model_dump(mode='json')
            if not config['enabled']:
                return created
            if conn.execute("SELECT 1 FROM radar_runs WHERE status='running'").fetchone():
                return created
            zone = ZoneInfo(config['timezone'])
            for kind, start, end in closed_periods(config, now):
                slot = f'{kind}:{start.isoformat()}'
                if conn.execute('SELECT 1 FROM radar_runs WHERE slot=?', (slot,)).fetchone():
                    continue
                begin, finish = period_bounds(start, end, zone)
                raw = conn.execute(
                    """SELECT * FROM radar_runs
                    WHERE trigger IN ('manual','schedule') AND status!='running'
                      AND julianday(finished_at)>=julianday(?) AND julianday(finished_at)<julianday(?)
                    ORDER BY julianday(finished_at),id""",
                    (begin.isoformat(), finish.isoformat()),
                ).fetchall()
                if (
                    not raw
                    and not conn.execute(
                        """SELECT 1 FROM radar_runs
                    WHERE trigger IN ('manual','schedule') AND julianday(finished_at)<julianday(?) LIMIT 1""",
                        (finish.isoformat(),),
                    ).fetchone()
                ):
                    continue
                runs = [self.decode(row) for row in raw]
                evidence = {}
                for run in runs:
                    evidence[run['id']] = [
                        {
                            **dict(row),
                            'before_json': json.loads(row['before_json']),
                            'after_json': json.loads(row['after_json']),
                        }
                        for row in conn.execute('SELECT * FROM radar_changes WHERE run_id=? ORDER BY id', (run['id'],))
                    ]
                summary, changes = aggregate_period(kind, start, end, runs, evidence, config)
                if len(changes) > MAX_PERIOD_CHANGES:
                    summary['changes_truncated'] = len(changes) - MAX_PERIOD_CHANGES
                    summary['period']['complete'] = False
                    summary['errors']['period'] = '周期证据明细达到存储上限；统计与覆盖率仍保留。'
                    changes = changes[:MAX_PERIOD_CHANGES]
                period_status = 'completed' if summary['period']['complete'] else 'partial'
                cursor = conn.execute(
                    """INSERT INTO radar_runs
                    (trigger,slot,status,started_at,finished_at,config,scope,owner_id,username,actor_id,summary)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        kind,
                        slot,
                        period_status,
                        begin.isoformat(),
                        utc_iso(now, timespec='auto', zulu=False),
                        json.dumps(config),
                        setting['scope'],
                        setting['owner_id'],
                        setting['username'],
                        setting['actor_id'],
                        json.dumps(summary, ensure_ascii=False),
                    ),
                )
                run_id = int(cursor.lastrowid)
                self._stage_run(conn, run_id, period_status, setting['scope'], setting['owner_id'], setting['actor_id'])
                conn.executemany(
                    """INSERT INTO radar_changes
                    (run_id,category,entity_key,change_type,before_json,after_json) VALUES(?,?,?,?,?,?)""",
                    [
                        (
                            run_id,
                            item['category'],
                            item['key'],
                            item['type'],
                            json.dumps(item['before'], ensure_ascii=False),
                            json.dumps(item['after'], ensure_ascii=False),
                        )
                        for item in changes
                    ],
                )
                created.append(run_id)
        self._deliver_radar_outbox()
        return created

    def mark_email(self, run_id, status, error=''):
        with self.connect() as conn, conn:
            conn.execute(
                'UPDATE radar_runs SET email_status=?,email_error=? WHERE id=?', (status, error[:1500], run_id)
            )

    @staticmethod
    def decode(row):
        result = dict(row)
        result.pop('actor_id', None)  # Internal task attribution, not a history API field.
        result.pop('scope', None)  # Internal task scope, not a history API field.
        result['summary'] = json.loads(result['summary'])
        result['config'] = RadarConfig.model_validate_json(result['config']).model_dump(mode='json')
        return result

    def run(self, run_id):
        with self.connect_readonly() as conn:
            row = conn.execute('SELECT * FROM radar_runs WHERE id=?', (run_id,)).fetchone()
            if row is None:
                raise ApiError.not_found('扫描记录不存在')
            return self.decode(row)

    def history(self, limit=30, offset=0, kind='all'):
        where = {
            'daily': " WHERE trigger IN ('manual','schedule')",
            'weekly': " WHERE trigger='weekly'",
            'monthly': " WHERE trigger='monthly'",
            'all': '',
        }[kind]
        with self.connect_readonly() as conn:
            rows = conn.execute(
                'SELECT * FROM radar_runs' + where + ' ORDER BY id DESC LIMIT ? OFFSET ?', (limit, offset)
            ).fetchall()
            total = conn.execute('SELECT COUNT(*) FROM radar_runs' + where).fetchone()[0]
            items = [self.decode(row) for row in rows]
            for item in items:
                item.pop('config')
            return {'items': items, 'total': total}

    def changes(self, run_id, limit=100, offset=0):
        with self.connect_readonly() as conn:
            rows = conn.execute(
                'SELECT * FROM radar_changes WHERE run_id=? ORDER BY id LIMIT ? OFFSET ?', (run_id, limit, offset)
            ).fetchall()
            total = conn.execute('SELECT COUNT(*) FROM radar_changes WHERE run_id=?', (run_id,)).fetchone()[0]
            return {
                'items': [
                    {
                        **dict(row),
                        'before_json': json.loads(row['before_json']),
                        'after_json': json.loads(row['after_json']),
                    }
                    for row in rows
                ],
                'total': total,
            }

    def recover(self):
        # A second Web process can start or stop while another is scanning or sending mail.
        with ExitStack() as stack:
            for path in (self.scan_lock, self.mail_lock):
                descriptor = try_acquire_sync_lock(path)
                if descriptor is None:
                    return
                stack.callback(release_sync_lock, descriptor)
            conn = stack.enter_context(self.connect())
            stack.enter_context(conn)
            running = conn.execute(
                "SELECT id,scope,owner_id,actor_id FROM radar_runs WHERE status='running'"
            ).fetchall()
            for row in running:
                validate_scope_identity(row['scope'], row['owner_id'], row['actor_id'])
                kind = RADAR_SCAN.kind if row['scope'] == ACCOUNT_SCOPE else RADAR_SYSTEM_SCAN.kind
                if not validate_transition(kind, 'running', 'interrupted'):
                    raise ValueError(f'invalid {kind} transition: running -> interrupted')
            conn.execute(
                """UPDATE radar_runs SET status='interrupted',finished_at=?
                WHERE status='running'""",
                (utc_iso(timespec='auto', zulu=False),),
            )
            conn.execute("""UPDATE radar_runs SET
                email_status=CASE WHEN email_status='sending' THEN 'unknown' ELSE 'failed' END,
                email_error='服务重启；请核对邮件台账后重发本次汇总'
                WHERE email_status IN ('pending','sending')""")
            for row in running:
                self._stage_run(conn, row['id'], 'interrupted', row['scope'], row['owner_id'], row['actor_id'])
        self._deliver_radar_outbox()

    def _deliver_radar_outbox(self) -> None:
        flush_task_outbox(self.path)
        for item in summarize_task_outbox(self.path).get('conflicts') or []:
            self.repair_outbox_conflict(
                seq=int(item['seq']),
                expected_reason=str(item.get('conflict_reason') or ''),
            )

    def repair_outbox_conflict(self, *, seq: int, expected_reason: str) -> bool:
        """Redeliver a quarantined radar projection once domain run truth is verified."""
        reason = str(expected_reason or '').strip()
        row = quarantined_outbox_head(self.path, seq=seq, expected_reason=reason)
        if row is None or row['kind'] not in {RADAR_SCAN.kind, RADAR_SYSTEM_SCAN.kind}:
            return False
        with self.connect() as conn:
            run = conn.execute(
                'SELECT id, status, scope, owner_id, actor_id FROM radar_runs WHERE id=?',
                (str(row['task_id']),),
            ).fetchone()
        if run is None or str(run['status']) != str(row['status']):
            return False
        owner, actor = validate_scope_identity(run['scope'], run['owner_id'], run['actor_id'])
        if owner != str(row['owner_id'] or '') or actor != str(row['actor_id'] or ''):
            return False
        registry = bound_task_registry()
        if registry is None:
            return False
        durable_id = idempotency_key(row['kind'], row['task_id'], owner_id=owner)
        record = registry.get(durable_id, owner_id=owner)
        if record is None or record.actor_id != actor:
            return False
        target = str(row['status'])
        if record.status != target and not validate_transition(row['kind'], record.status, target):
            return False
        return reconcile_task_outbox_conflict(self.path, seq=int(seq), expected_reason=reason)
