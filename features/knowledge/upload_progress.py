"""Request-scoped document import lifecycle and phase-specific progress."""
import asyncio
import re
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Event, Lock

from fastapi import HTTPException

from foundation.config import PROJECT_ROOT
from foundation.config_paths import runtime_data_root
from foundation.document_progress import DocumentDecodeCancelledError, document_cancellation
from foundation.task_lifecycle import (
    TaskIdentity,
    TaskKindContract,
    TaskPhase,
    TaskResourceScope,
    advance_progress,
    register_task_kind,
)
from foundation.task_registry import TaskRegistryError, default_registry_path, task_registry
from foundation.tasks import run_owned_thread


IMPORT_LIFECYCLE = register_task_kind(TaskKindContract(
    kind="knowledge_import",
    transitions={
        "received": {"parsing"},
        "parsing": {"saving"},
        "saving": {"finalizing"},
        "finalizing": {"completed", "partial"},
    },
    phases={
        "received": TaskPhase.QUEUED,
        "parsing": TaskPhase.RUNNING,
        "saving": TaskPhase.RUNNING,
        "finalizing": TaskPhase.RUNNING,
        "completed": TaskPhase.SUCCEEDED,
        "partial": TaskPhase.PARTIAL,
        "failed": TaskPhase.FAILED,
        "cancelled": TaskPhase.CANCELLED,
    },
    terminal=frozenset({"completed", "partial", "failed", "cancelled"}),
    global_targets=frozenset({"failed", "cancelled"}),
    cancellable=frozenset({"received", "parsing"}),
    progress_field="percent",
    idempotent_updates=True,
    owner_required=True,
))


@dataclass
class UploadProgress:
    identity: TaskIdentity
    state: str = "received"
    payload: dict = field(default_factory=lambda: {"phase": "received", "percent": 25})


_lock = Lock()
_active: dict[TaskIdentity, UploadProgress] = {}
_current: ContextVar[UploadProgress | None] = ContextVar("knowledge_upload_progress", default=None)
_MAX_ACTIVE = 128


def _identity(actor, upload_id):
    return TaskIdentity(kind=IMPORT_LIFECYCLE.kind, task_id=upload_id, owner_id=actor)


def _registry():
    """Durable record shared by every Controller process; in-memory stays the fast path."""
    return task_registry(default_registry_path(runtime_data_root(PROJECT_ROOT)))


def _record(record, *, status, percent, result=None, error=None, detail=None):
    """Best-effort registry write: progress reporting must never fail an import."""
    try:
        _registry().update(
            record.identity.task_id, status=status, progress=percent,
            result=result, error=error, detail=detail or {"phase": status},
        )
    except (TaskRegistryError, OSError):
        # The import itself is unaffected; a lost progress event is not a failure.
        pass


def _unregister(record):
    with _lock:
        if _active.get(record.identity) is record:
            _active.pop(record.identity)


@contextmanager
def track_upload(actor, upload_id):
    # Omitting the optional browser progress ID must not bypass capacity limits.
    upload_id = upload_id or uuid.uuid4().hex
    if not re.fullmatch(r"[a-f0-9]{32}", upload_id):
        raise HTTPException(422, "无效的上传进度标识")
    identity = _identity(actor, upload_id)
    record = UploadProgress(identity)
    with _lock:
        if identity in _active:
            raise HTTPException(409, "文件正在上传解析")
        if len(_active) >= _MAX_ACTIVE:
            raise HTTPException(429, "上传任务过多")
        _active[identity] = record
    try:
        _registry().register(
            IMPORT_LIFECYCLE.kind, task_id=upload_id, owner_id=actor, actor_id=actor,
            status="received", key=upload_id,
            payload={"filename": ""},
        )
    except (TaskRegistryError, OSError):
        # The durable record is an audit/restart aid, not a precondition.
        pass
    cleanup = TaskResourceScope(IMPORT_LIFECYCLE.kind)
    cleanup.defer("active upload", lambda: _unregister(record))
    token = _current.set(record)
    cleanup.defer("upload context", lambda: _current.reset(token))
    try:
        yield
    except asyncio.CancelledError:
        finish_upload("cancelled")
        raise
    finally:
        if record.state not in IMPORT_LIFECYCLE.terminal:
            finish_upload("failed")
        failures = cleanup.release()
        if failures:
            raise failures[0][1]


def _live_record():
    record = _current.get()
    if record is not None and _active.get(record.identity) is record:
        return record
    return None


def report_upload(phase, percent):
    with _lock:
        record = _live_record()
        if (record is not None and phase not in IMPORT_LIFECYCLE.terminal
                and record.payload["percent"] <= percent < 100
                and IMPORT_LIFECYCLE.allows(record.state, phase)):
            record.state = phase
            record.payload = {"phase": phase, "percent": advance_progress(record.payload["percent"], percent)}
    if record is not None:
        _record(record, status=phase, percent=percent)


def finish_upload(status):
    """Record the actual request outcome before releasing its progress slot."""
    with _lock:
        record = _live_record()
        if (record is not None and record.state not in IMPORT_LIFECYCLE.terminal
                and status in IMPORT_LIFECYCLE.terminal
                and IMPORT_LIFECYCLE.allows(record.state, status)):
            record.state = status
            record.payload = {"phase": status, "percent": 100 if status == "completed" else record.payload["percent"]}
    if record is not None:
        _record(record, status=status, percent=record.payload["percent"])


def reconcile_interrupted_imports() -> list[str]:
    """Close imports left non-terminal by a previous Controller process."""
    try:
        return _registry().reconcile_interrupted(reason="controller_restart")
    except (TaskRegistryError, OSError):
        return []


def report_parser_progress(event):
    """Decoder subphases are observations, not independent task states."""
    with _lock:
        record = _live_record()
        if record is not None and record.state == "parsing":
            record.payload = {"percent": record.payload["percent"], **event}


def upload_status(actor, upload_id):
    """Progress of an import visible to this owner, in this or another process."""
    if not re.fullmatch(r"[a-f0-9]{32}", upload_id):
        return None
    with _lock:
        record = _active.get(_identity(actor, upload_id))
        if record is not None:
            return dict(record.payload)
    try:
        stored = _registry().get(upload_id, owner_id=actor)
    except (TaskRegistryError, OSError):
        return None
    if stored is None or stored.terminal:
        return None
    return {"phase": stored.status, "percent": stored.progress or 0}


async def decode_upload(request, decode, *args, **kwargs):
    """Cancel parsing on disconnect after the multipart body has been consumed."""
    cancelled = Event()

    async def watch_disconnect():
        while (await request.receive())["type"] != "http.disconnect":
            continue
        cancelled.set()

    watcher = asyncio.create_task(watch_disconnect())
    try:
        with document_cancellation(cancelled):
            return await run_owned_thread(decode, *args, cancel_event=cancelled, **kwargs)
    except DocumentDecodeCancelledError as exc:
        finish_upload("cancelled")
        raise HTTPException(409, "文档解析已取消") from exc
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
