"""Request-scoped document import lifecycle and phase-specific progress.

Registration, the execution fence, lease renewal and terminal transitions all
go through :class:`foundation.task_runtime.execution.OwnedExecution`; this module keeps
only what is specific to knowledge import: the browser progress mapping, the
decoder subphase overlay and the cross-database import receipt.
"""

import asyncio
import hashlib
import logging
import re
import sqlite3
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Event, Lock

from foundation.documents.progress import DocumentDecodeCancelledError, document_cancellation
from foundation.storage.database import connect_readonly, connect_sqlite
from foundation.task_runtime.execution import OwnedExecution
from foundation.task_runtime.lifecycle import (
    TaskIdentity,
    TaskKindContract,
    TaskPhase,
    TaskResourceScope,
    TaskScope,
    advance_progress,
    idempotency_key,
    register_task_kind,
)
from foundation.task_runtime.mirror import bound_task_registry
from foundation.task_runtime.registry import LEASE_TTL, TaskRegistryError
from foundation.task_runtime.tasks import renew_lease_until_lost, run_owned_thread
from foundation.web.error_model import ApiError

from .storage import ImportReceiptRecorder


IMPORT_LIFECYCLE = register_task_kind(
    TaskKindContract(
        kind='knowledge_import',
        transitions={
            'received': {'parsing'},
            'parsing': {'saving'},
            'saving': {'finalizing'},
            'finalizing': {'completed', 'partial'},
        },
        phases={
            'received': TaskPhase.QUEUED,
            'parsing': TaskPhase.RUNNING,
            'saving': TaskPhase.RUNNING,
            'finalizing': TaskPhase.RUNNING,
            'completed': TaskPhase.SUCCEEDED,
            'partial': TaskPhase.PARTIAL,
            'failed': TaskPhase.FAILED,
            'cancelled': TaskPhase.CANCELLED,
        },
        terminal=frozenset({'completed', 'partial', 'failed', 'cancelled'}),
        global_targets=frozenset({'failed', 'cancelled'}),
        cancellable=frozenset({'received', 'parsing'}),
        progress_field='percent',
        idempotent_updates=True,
        scope=TaskScope.ACCOUNT,
    )
)


@dataclass
class UploadProgress:
    identity: TaskIdentity
    actor_id: str
    handle: OwnedExecution
    state: str = 'received'
    payload: dict = field(default_factory=lambda: {'phase': 'received', 'percent': 25})
    receipt_committed: bool = False
    cancel_event: Event | None = None

    @property
    def generation(self) -> int | None:
        return self.handle.generation


_lock = Lock()
_active: dict[TaskIdentity, UploadProgress] = {}
_current: ContextVar[UploadProgress | None] = ContextVar('knowledge_upload_progress', default=None)
_MAX_ACTIVE = 128
logger = logging.getLogger(__name__)


def _identity(actor, upload_id):
    return TaskIdentity(kind=IMPORT_LIFECYCLE.kind, task_id=upload_id, owner_id=actor)


def _registry_id(identity):
    """Owner-scoped durable ID; the browser token is not a global primary key."""
    return idempotency_key(identity.kind, identity.task_id, owner_id=identity.owner_id)


def _registry():
    """Process registry bound at startup; there is no implicit data-root fallback."""
    registry = bound_task_registry()
    if registry is None:
        raise ApiError.dependency_unavailable('上传任务登记不可用')
    return registry


def _unregister(record):
    with _lock:
        if _active.get(record.identity) is record:
            _active.pop(record.identity)


def _record(record, *, status, percent, result=None, error=None, detail=None) -> bool:
    """Persist the authoritative status before memory changes.

    A failed progress write must not turn a saved document into a failed import.
    The caller still advances in-process execution context when the outcome is
    already terminal, and the next status read repairs a lagging registry row.
    """
    try:
        record.handle.mark(
            status,
            progress=percent,
            result=result,
            error=error,
            detail=detail or {'phase': status},
        )
        return True
    except (ApiError, TaskRegistryError, OSError, sqlite3.Error):
        logger.exception('Knowledge import execution transition rejected: %s', record.identity.task_id)
        return False


_receipt_recorder: ContextVar[ImportReceiptRecorder | None] = ContextVar(
    'knowledge_import_receipt_recorder', default=None
)


def current_import_receipt_recorder() -> ImportReceiptRecorder | None:
    """The receipt hook bound by the upload that is currently running."""
    return _receipt_recorder.get()


@contextmanager
def use_import_receipt_recorder(recorder: ImportReceiptRecorder | None):
    """Bind the receipt hook for the duration of one tracked import operation."""
    token = _receipt_recorder.set(recorder)
    try:
        yield
    finally:
        _receipt_recorder.reset(token)


@contextmanager
def track_upload(owner_id, upload_id, *, actor_id):
    owner_id = str(owner_id or '').strip()
    actor_id = str(actor_id or '').strip()
    if not owner_id or not actor_id:
        raise ApiError.forbidden('Knowledge import requires explicit Owner and Actor')
    # Omitting the optional browser progress ID must not bypass capacity limits.
    upload_id = upload_id or uuid.uuid4().hex
    if not re.fullmatch(r'[a-f0-9]{32}', upload_id):
        raise ApiError.invalid_semantics('无效的上传进度标识')
    identity = _identity(owner_id, upload_id)
    handle = OwnedExecution(
        IMPORT_LIFECYCLE.kind,
        owner_id,
        actor_id,
        task_id=_registry_id(identity),
        key=upload_id,
        payload={'percent': 25},
    )
    with _lock:
        if identity in _active:
            raise ApiError.conflict('文件正在上传解析')
        if len(_active) >= _MAX_ACTIVE:
            raise ApiError.rate_limited('上传任务过多')
    try:
        existing = _registry().get(_registry_id(identity), owner_id=owner_id)
    except (TaskRegistryError, OSError, sqlite3.Error) as exc:
        logger.exception('Unable to register knowledge import')
        raise ApiError.dependency_unavailable('上传任务登记失败') from exc
    if existing is not None:
        raise ApiError.conflict('上传任务标识已使用，请重新发起上传')
    record = UploadProgress(identity, actor_id, handle)
    with _lock:
        _active[identity] = record
    try:
        # The durable fence is acquired here; a rejected registration must not
        # leave an accepted browser upload running without authority.
        handle.open(status='received', heartbeat=False)
    except ApiError as exc:
        _unregister(record)
        if exc.code == 'STATE_CONFLICT':
            raise ApiError.conflict('上传任务标识已使用，请重新发起上传') from exc
        logger.exception('Unable to register knowledge import')
        raise ApiError.dependency_unavailable('上传任务登记失败') from exc
    except (TaskRegistryError, OSError, sqlite3.Error) as exc:
        _unregister(record)
        logger.exception('Unable to register knowledge import')
        raise ApiError.dependency_unavailable('上传任务登记失败') from exc
    cleanup = TaskResourceScope(IMPORT_LIFECYCLE.kind)
    cleanup.defer('active upload', lambda: _unregister(record))
    token = _current.set(record)
    cleanup.defer('upload context', lambda: _current.reset(token))
    try:
        with use_import_receipt_recorder(
            ImportReceiptRecorder(stage=stage_import_receipt, mark_committed=mark_receipt_committed)
        ):
            yield
    except asyncio.CancelledError:
        finish_upload('cancelled')
        raise
    finally:
        if record.state not in IMPORT_LIFECYCLE.terminal and not record.receipt_committed:
            finish_upload('failed')
        failures = cleanup.release()
        if failures:
            raise failures[0][1]


def _live_record():
    record = _current.get()
    if record is not None and _active.get(record.identity) is record:
        return record
    return None


def _can_report(record, phase, percent) -> bool:
    return (
        record is not None
        and phase not in IMPORT_LIFECYCLE.terminal
        and record.payload['percent'] <= percent < 100
        and IMPORT_LIFECYCLE.allows(record.state, phase)
    )


def report_upload(phase, percent, *, result=None):
    with _lock:
        record = _live_record()
        if not _can_report(record, phase, percent):
            return
    if not _record(record, status=phase, percent=percent, result=result):
        # Parsing and saving are execution boundaries, not best-effort UI
        # updates. Never enter a new side effect without a durable transition.
        if phase in {'parsing', 'saving', 'finalizing'}:
            raise ApiError.dependency_unavailable('上传任务执行权已失效')
        return
    with _lock:
        if not _can_report(record, phase, percent) or _live_record() is not record:
            return
        record.state = phase
        record.payload = {'phase': phase, 'percent': advance_progress(record.payload['percent'], percent)}


def mark_receipt_committed() -> None:
    """Record in-process that the SQLite document + import receipt transaction committed."""
    with _lock:
        record = _live_record()
        if record is not None:
            record.receipt_committed = True


def stage_import_receipt(conn, document_owner_id, doc_id, *, import_status, policy_import):
    """Journal the saved revision in the same transaction as document/FTS writes."""
    with _lock:
        context = _current.get()
        record = _live_record()
    if context is None:
        # Non-request maintenance (e.g. reparsing an existing corpus) does
        # not create an upload task or its receipt.
        return
    if record is None or record.state != 'saving' or record.generation is None:
        raise ApiError.dependency_unavailable('上传任务执行权已失效')
    if record.cancel_event is not None and record.cancel_event.is_set():
        raise DocumentDecodeCancelledError('文档解析已取消')
    if not conn.in_transaction:
        raise RuntimeError('Import receipt requires a document write transaction')
    task_id = _registry_id(record.identity)
    if not record.handle.execution_current(status='saving'):
        raise ApiError.dependency_unavailable('上传任务执行权已失效')
    doc = conn.execute(
        """SELECT original_sha256, content_md, updated_at FROM knowledge_docs
           WHERE user_id=? AND doc_id=?""",
        (document_owner_id, doc_id),
    ).fetchone()
    if doc is None or not doc['original_sha256']:
        raise ApiError.dependency_unavailable('文档提交凭据缺失')
    conn.execute(
        """INSERT INTO knowledge_import_receipts
           (task_id,owner_id,actor_id,generation,document_owner_id,doc_id,
            original_sha256,markdown_sha256,updated_at,import_status,policy_import)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (
            task_id,
            record.identity.owner_id,
            record.actor_id,
            record.generation,
            document_owner_id,
            doc_id,
            doc['original_sha256'],
            hashlib.sha256(str(doc['content_md'] or '').encode('utf-8')).hexdigest(),
            doc['updated_at'],
            import_status,
            int(policy_import),
        ),
    )


def finish_upload(status) -> bool:
    """Record the actual request outcome; return whether it was durably committed."""
    with _lock:
        record = _live_record()
        if (
            record is None
            or record.state in IMPORT_LIFECYCLE.terminal
            or status not in IMPORT_LIFECYCLE.terminal
            or not IMPORT_LIFECYCLE.allows(record.state, status)
        ):
            return False
        percent = 100 if status == 'completed' else record.payload['percent']
    wrote = _record(record, status=status, percent=percent)
    with _lock:
        if (
            _live_record() is not record
            or record.state in IMPORT_LIFECYCLE.terminal
            or not IMPORT_LIFECYCLE.allows(record.state, status)
        ):
            return False
        # A terminal execution context must stick even when the registry write
        # failed, so a later cleanup cannot downgrade a finished import.
        record.state = status
        record.payload = {'phase': status, 'percent': percent}
    if not wrote:
        logger.error('Knowledge import %s reached %s without a durable status', record.identity.task_id, status)
    return wrote


def reconcile_interrupted_imports(store) -> list[str]:
    """Recover verified document commits before failing other interrupted imports."""
    registry = _registry()
    reconciled = []
    try:
        with connect_readonly(store.db_path) as conn:
            receipts = conn.execute('SELECT * FROM knowledge_import_receipts').fetchall()
        for receipt in receipts:
            task_id, owner, actor = receipt['task_id'], receipt['owner_id'], receipt['actor_id']
            task = registry.get(task_id, owner_id=owner)
            if (
                task is None
                or task.kind != IMPORT_LIFECYCLE.kind
                or task.actor_id != actor
                or task.attempt != receipt['generation']
            ):
                continue
            result = {
                key: receipt[key]
                for key in (
                    'document_owner_id',
                    'doc_id',
                    'original_sha256',
                    'markdown_sha256',
                    'updated_at',
                    'import_status',
                )
            }
            if not task.terminal:
                document_owner, doc_id = result['document_owner_id'], result['doc_id']
                doc = store.get_doc(document_owner, doc_id)
                if (
                    not doc
                    or doc['original_sha256'] != result['original_sha256']
                    or doc['updated_at'] != result['updated_at']
                    or hashlib.sha256(str(doc['content_md'] or '').encode('utf-8')).hexdigest()
                    != result['markdown_sha256']
                ):
                    logger.warning('Knowledge import receipt revision mismatch: %s', task_id)
                    continue
                if not store.original_verified(document_owner, doc_id, result['original_sha256']):
                    logger.warning('Knowledge import receipt original mismatch: %s', task_id)
                    continue
                with connect_readonly(store.db_path) as check_conn:
                    fts_row = check_conn.execute(
                        'SELECT 1 FROM knowledge_fts WHERE doc_id=?',
                        (doc_id,),
                    ).fetchone()
                if fts_row is None:
                    logger.warning('Knowledge import receipt index entry missing: %s', task_id)
                    continue
                # Approval is a separate side effect. A recovered policy import
                # can only assert the document commit, not successful approval.
                terminal = 'partial' if receipt['policy_import'] else 'completed'
                if registry.reconcile_committed_execution(
                    task_id,
                    kind=IMPORT_LIFECYCLE.kind,
                    owner_id=owner,
                    actor_id=actor,
                    generation=receipt['generation'],
                    source_status='saving',
                    checkpoint_status='finalizing',
                    terminal_status=terminal,
                    result=result,
                    checkpoint_progress=95,
                    terminal_progress=100 if terminal == 'completed' else 95,
                ):
                    reconciled.append(task_id)
                task = registry.get(task_id, owner_id=owner)
            if task and task.status in {'completed', 'partial'} and task.result == result:
                # Acknowledge only after durable completion; a crash before
                # this delete will safely replay the same receipt next startup.
                with connect_sqlite(store.db_path) as conn:
                    conn.execute(
                        'DELETE FROM knowledge_import_receipts WHERE task_id=? AND generation=?',
                        (task_id, receipt['generation']),
                    )
        reconciled.extend(
            registry.reconcile_interrupted(
                reason='controller_restart',
                kind=IMPORT_LIFECYCLE.kind,
            )
        )
        # Re-check receipts whose task is already definitively dead or superseded
        # after interrupted-task reconciliation so completed_at/backlog stays bounded.
        stale: list[tuple[str, int]] = []
        for receipt in receipts:
            task_id, owner, gen = receipt['task_id'], receipt['owner_id'], receipt['generation']
            task = registry.get(task_id, owner_id=owner)
            if task is None or task.attempt > gen or (
                task.terminal and task.status not in {'completed', 'partial'}
            ):
                stale.append((task_id, gen))
        if stale:
            with connect_sqlite(store.db_path) as conn:
                conn.executemany(
                    'DELETE FROM knowledge_import_receipts WHERE task_id=? AND generation=?',
                    stale,
                )
    except (ApiError, TaskRegistryError, OSError, sqlite3.Error):
        logger.exception('Unable to reconcile interrupted knowledge imports')
    return reconciled


def pending_import_receipts(store) -> list[dict]:
    """Inspect un-acknowledged cross-DB knowledge import receipts."""
    try:
        with connect_readonly(store.db_path) as conn:
            rows = conn.execute(
                'SELECT task_id, owner_id, actor_id, generation, doc_id, import_status '
                'FROM knowledge_import_receipts ORDER BY task_id ASC'
            ).fetchall()
            return [dict(row) for row in rows]
    except (OSError, sqlite3.Error):
        logger.exception('Unable to inspect pending knowledge import receipts')
        return []


def report_parser_progress(event):
    """Decoder subphases are observations, not independent task states."""
    with _lock:
        record = _live_record()
        if record is not None and record.state == 'parsing':
            record.payload = {'percent': record.payload['percent'], **event}


def upload_status(actor, upload_id):
    """Progress of an import visible to this owner, in this or another process.

    The registry row owns the lifecycle. Memory adds current decoder observations and
    repairs a terminal outcome that did not reach the registry.
    """
    if not re.fullmatch(r'[a-f0-9]{32}', upload_id):
        return None
    identity = _identity(actor, upload_id)
    with _lock:
        record = _active.get(identity)
        memory = dict(record.payload) if record is not None else None
        memory_state = record.state if record is not None else None
    try:
        stored = _registry().get(_registry_id(identity), owner_id=actor)
    except (ApiError, TaskRegistryError, OSError, sqlite3.Error):
        if record is None or memory_state in IMPORT_LIFECYCLE.terminal:
            return None
        return memory
    if record is not None and memory_state in IMPORT_LIFECYCLE.terminal and stored is not None and not stored.terminal:
        _record(record, status=memory_state, percent=(memory or {}).get('percent', 0))
        try:
            stored = _registry().get(_registry_id(identity), owner_id=actor) or stored
        except (ApiError, TaskRegistryError, OSError, sqlite3.Error):
            pass
    if stored is None or (stored.terminal and record is None):
        return None
    payload = {'phase': stored.status, 'percent': stored.progress or 0}
    if memory and memory_state == stored.status == 'parsing':
        # The task registry owns the lifecycle and percent; report the current
        # decoder subphase to the browser while this same import is parsing.
        # Never overlay an observation on a newer saving or terminal state.
        payload.update({key: value for key, value in memory.items() if key != 'percent'})
    return payload


async def decode_upload(request, decode, *args, **kwargs):
    """Keep the decoding and saving work under its private execution lease."""
    cancelled = Event()
    with _lock:
        record = _live_record()
    if record is None:
        raise ApiError.dependency_unavailable('上传任务未登记')
    handle = record.handle
    if not await run_owned_thread(handle.refresh_lease):
        raise ApiError.dependency_unavailable('上传任务执行权已失效')

    async def watch_disconnect():
        while (await request.receive())['type'] != 'http.disconnect':
            continue
        cancelled.set()

    watcher = asyncio.create_task(watch_disconnect())
    heartbeat = asyncio.create_task(
        renew_lease_until_lost(
            handle.refresh_lease,
            interval=LEASE_TTL.total_seconds() / 3,
            on_lost=cancelled.set,
        )
    )
    with _lock:
        record.cancel_event = cancelled
    try:
        with document_cancellation(cancelled):
            result = await run_owned_thread(decode, *args, cancel_event=cancelled, **kwargs)
        if handle.engaged is False or not handle.execution_current(status='saving'):
            raise ApiError.dependency_unavailable('上传任务执行权已失效，请核对入库结果')
        return result
    except DocumentDecodeCancelledError as exc:
        if not handle.engaged:
            raise ApiError.dependency_unavailable('上传任务执行权已失效') from exc
        if not record.receipt_committed:
            finish_upload('cancelled')
        raise ApiError.conflict('文档解析已取消') from exc
    finally:
        with _lock:
            record.cancel_event = None
        watcher.cancel()
        heartbeat.cancel()
        await asyncio.gather(watcher, heartbeat, return_exceptions=True)
