"""Shared execution boundary for Web requests, scheduled radar and CLI."""
import os
import sys
import threading
from contextlib import closing

from foundation.config import settings
from foundation.proc.processes import run_local_command
from foundation.security.redaction import redact_sensitive_text
from foundation.storage.database import connect_readonly
from foundation.task_runtime.tasks import start_daemon_thread
from foundation.web.error_model import ApiError

from .repository import DB_PATH, connect
from .scanner import begin_run, flush_scan_events, interrupt_run
from .sources import TASK_SOURCES, acquire_sources, busy_sources, release_sources, select_sources


_guard = threading.Lock()
_radar_descriptors = None


def reserve(keys=None):
    """Reserve the radar configuration snapshot until its change projection is committed."""
    global _radar_descriptors
    with _guard:
        if _radar_descriptors is not None:
            raise ApiError.conflict('更新雷达扫描正在运行')
        descriptors = acquire_sources(DB_PATH, keys)
        if descriptors is None:
            raise ApiError.conflict('雷达所需数据源正在扫描')
        _radar_descriptors = descriptors


def release():
    global _radar_descriptors
    with _guard:
        if _radar_descriptors is not None:
            release_sources(_radar_descriptors)
            _radar_descriptors = None


def _read_connection():
    return connect_readonly(DB_PATH, timeout=5)


def _with_sources(conn, row):
    result = dict(row)
    result['sources'] = [dict(r) for r in conn.execute(
        'SELECT * FROM gms_update_source_results WHERE run_id=? ORDER BY source_key', (row['id'],))]
    return result


def get_run(run_id=None):
    if not DB_PATH.exists():
        return None
    with _read_connection() as conn:
        if run_id is None:
            row = conn.execute('SELECT * FROM gms_update_scan_runs ORDER BY id DESC LIMIT 1').fetchone()
        else:
            row = conn.execute('SELECT * FROM gms_update_scan_runs WHERE id=?', (run_id,)).fetchone()
        return _with_sources(conn, row) if row else None


def _source_progress(source):
    """Requirements progress is completed work, not an elapsed-time estimate."""
    if source['source_key'] != 'gms_requirements':
        return source
    state = source['state']
    done = source.get('progress_done', 0)
    total = source.get('progress_total', 0)
    if state in ('ready', 'unchanged'):
        percent, phase = 100, 'completed'
    elif total > 0 and 0 <= done <= total:
        percent = min(99, 10 + 89 * done // total)
        phase = 'publishing' if done == total else 'parsing'
    elif source.get('fetched', 0) > 0:
        percent, phase = 10, 'preparing'
    else:
        percent, phase = 0, 'pending' if state == 'pending' else 'fetching'
    if state in ('failed', 'partial', 'interrupted'):
        phase = state
    return {**source, 'progress_percent': percent, 'progress_phase': phase}


def _public_status(run, busy):
    keys = run['source_filter'].split(',')
    running = run['state'] == 'running' and all(key in busy for key in keys)
    state = 'interrupted' if run['state'] == 'running' and not running else run['state']
    return {'run_id': run['id'], 'running': running, 'state': state, 'mode': run['mode'],
            'source': keys, 'started_at': run['started_at'],
            'finished_at': None if running else run['finished_at'],
            'returncode': None if running else int(state != 'completed'),
            'error': None if running or state == 'completed' else
                ('扫描中断' if state == 'interrupted' else run['error'] or '扫描未完整完成'),
            'db_exists': True, 'sources': [_source_progress(source) for source in run['sources']],
            'changes_total': run['changes_total']}


def status():
    """All active runs and per-source ownership; never infer ownership from the newest batch."""
    runs = []
    if DB_PATH.exists():
        with _read_connection() as conn:
            conn.execute('BEGIN')
            rows = conn.execute("""SELECT * FROM gms_update_scan_runs WHERE state='running'
                OR id IN (SELECT MAX(run_id) FROM gms_update_source_results GROUP BY source_key)
                ORDER BY id DESC""").fetchall()
            runs = [_with_sources(conn, row) for row in rows]
    busy = busy_sources(DB_PATH)
    # A batch may finish between the database snapshot and lock observation.
    runs = [get_run(run['id']) if run['state'] == 'running' and not all(
        key in busy for key in run['source_filter'].split(',')) else run for run in runs]
    states = [_public_status(run, busy) for run in runs if run]
    active = [run for run in states if run['running']]
    latest = active[0] if active else states[0] if states else {
        'state': 'idle', 'db_exists': DB_PATH.exists(), 'returncode': None, 'error': None, 'sources': []}
    return {**latest, 'running': bool(busy), 'busy_sources': busy, 'active_runs': active, 'runs': states,
            'task_sources': TASK_SOURCES}


def execute_reserved(mode, keys, *, trigger='manual', cancel_event=None, descriptors=None, run_id=None):
    sources = select_sources(keys)
    if descriptors is None:
        with _guard:
            descriptors = dict(_radar_descriptors or {})
    if not all(source.key in descriptors for source in sources):
        raise RuntimeError('scanner reservation required')
    if run_id is None:
        with closing(connect(DB_PATH)) as conn:
            run_id = begin_run(conn, mode, sources, trigger)
    fds = [descriptors[source.key] for source in sources]
    argv = [sys.executable, '-m', 'features.gms.cli', '--db', str(DB_PATH),
            '--mode', mode, '--trigger', trigger, '--run-id', str(run_id)]
    for source, fd in zip(sources, fds):
        argv.extend(['--source', source.key, '--sync-lock-fd', str(fd)])
    try:
        # Manual scans default to auto-launching host Firefox on Partner auth failure
        # ('1'), whereas scheduled scans stay non-interactive ('0'); explicit os.environ
        # overrides take precedence via dict merge order.
        auto_login_default = '1' if trigger == 'manual' else '0'
        command = run_local_command(argv, timeout=3600, cwd=str(settings.project_root),
            env={'GMS_PARTNER_ANDROID_AUTO_LOGIN': auto_login_default, **os.environ},
            cancel_event=cancel_event, pass_fds=tuple(fds))
        run = get_run(run_id)
        if run['state'] == 'running':
            with closing(connect(DB_PATH)) as conn, conn:
                interrupt_run(conn, run_id, redact_sensitive_text(command.stderr or '扫描进程异常退出')[:1000])
            run = get_run(run_id)
        # The CLI is a separate process and need not bind a Controller registry.
        # Its committed outbox is delivered by the owner before returning.
        flush_scan_events(DB_PATH)
        # A finished batch is terminal. A process failure must not rewrite
        # completed, and a successful process must not leave another state.
        if (command.ok and run['state'] != 'completed') or (not command.ok and run['state'] == 'completed'):
            raise RuntimeError('扫描进程返回状态与批次状态不一致')
        return run
    except Exception as exc:
        with closing(connect(DB_PATH)) as conn, conn:
            interrupt_run(conn, run_id, redact_sensitive_text(str(exc))[:1000])
        flush_scan_events(DB_PATH)
        raise


def _manual_worker(mode, keys, descriptors, run_id):
    try:
        execute_reserved(mode, keys, descriptors=descriptors, run_id=run_id)
    except Exception as exc:
        with closing(connect(DB_PATH)) as conn, conn:
            interrupt_run(conn, run_id, redact_sensitive_text(str(exc))[:1000])
        flush_scan_events(DB_PATH)
    finally:
        release_sources(descriptors)


def start(mode, keys):
    sources = select_sources(keys)
    keys = [source.key for source in sources]
    descriptors = acquire_sources(DB_PATH, keys)
    if descriptors is None:
        state = status()
        # Joining preserves both the source selection and the requested scan mode.
        for run in state['active_runs']:
            if run['mode'] == mode and set(keys) <= set(run['source']):
                return {**run, 'joined': True}
        raise ApiError.conflict('当前分类所需数据源正在扫描')
    run_id = None
    try:
        with closing(connect(DB_PATH)) as conn:
            run_id = begin_run(conn, mode, sources, 'manual')
        start_daemon_thread(
            _manual_worker,
            mode,
            keys,
            descriptors,
            run_id,
            name=f'gms-update-scan-{run_id}',
        )
    except Exception as exc:
        try:
            if run_id is not None:
                with closing(connect(DB_PATH)) as conn, conn:
                    interrupt_run(conn, run_id, redact_sensitive_text(str(exc))[:1000])
                flush_scan_events(DB_PATH)
        finally:
            release_sources(descriptors)
        raise
    return _public_status(get_run(run_id), busy_sources(DB_PATH))


def documents(run_id, limit, offset):
    run=get_run(run_id)
    if run is None:
        return None
    with _read_connection() as conn:
        conn.execute('BEGIN')
        total=conn.execute('SELECT COUNT(*) FROM gms_update_documents WHERE run_id=?',(run_id,)).fetchone()[0]
        items=[dict(r) for r in conn.execute("""SELECT source_key,url,status_code,content_hash,state,attempts
            FROM gms_update_documents WHERE run_id=? ORDER BY source_key,url LIMIT ? OFFSET ?""",
            (run_id,limit,offset))]
    return {'run':run,'documents':items,'total':total,'limit':limit,'offset':offset}
