"""Request-scoped document import milestones, independent of storage ownership."""
import asyncio
import re
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event, Lock

from fastapi import HTTPException

from foundation.document_progress import DocumentDecodeCancelledError, document_cancellation
from foundation.tasks import run_owned_thread


_lock = Lock()
_active = {}
_current = ContextVar("knowledge_upload_progress", default=None)
_MAX_ACTIVE = 128


@contextmanager
def track_upload(actor, upload_id):
    if not upload_id:
        yield
        return
    if not re.fullmatch(r"[a-f0-9]{32}", upload_id):
        raise HTTPException(422, "无效的上传进度标识")
    key = (actor, upload_id)
    with _lock:
        if key in _active:
            raise HTTPException(409, "文件正在上传解析")
        if len(_active) >= _MAX_ACTIVE:
            raise HTTPException(429, "上传任务过多")
        _active[key] = {"phase": "received", "percent": 25}
    token = _current.set(key)
    try:
        yield
    finally:
        _current.reset(token)
        with _lock:
            _active.pop(key, None)


def report_upload(phase, percent):
    key = _current.get()
    if key is None:
        return
    with _lock:
        previous = _active.get(key)
        if previous is not None and previous["percent"] <= percent < 100:
            _active[key] = {"phase": phase, "percent": percent}


def report_parser_progress(event):
    """Bridge decoder phases to the current authenticated upload only.

    The numeric import milestone remains for ordering, not for display as
    whole-document completion. Page counters are phase-specific evidence.
    """
    key = _current.get()
    if key is None:
        return
    with _lock:
        previous = _active.get(key)
        if previous is not None and previous["percent"] <= 30:
            _active[key] = {"percent": 30, **event}


def upload_status(actor, upload_id):
    with _lock:
        status = _active.get((actor, upload_id))
        return dict(status) if status else None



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
        raise HTTPException(409, "文档解析已取消") from exc
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
