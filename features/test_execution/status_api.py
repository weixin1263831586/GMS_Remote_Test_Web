from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from features.auth import require_identity_context
from features.devices import get_usb_monitor
from foundation.task_runtime.lifecycle import is_terminal
from foundation.web.error_model import ApiError, sqlite_dependency_error
from foundation.web.responses import error_response

from . import runtime
from .job_status import find_test_log_job, read_test_status


logger = logging.getLogger(__name__)
router = APIRouter()


def _durable_jobs_owner_id(request: Request) -> str:
    """Resolve the owner id used for durable job lookups.

    Durable jobs are owner-scoped account resources (ADR 0010, same rule as
    logs_api._request_log_scope and /api/test/start): the lookup must follow
    the ``resource_owner_id`` — the enrolling account for agent tokens —
    never the synthetic ``agent:<token_id>`` actor id, which would hide every
    job the agent started. Dev/anonymous deployments fall back to the stable
    anonymous client id.
    """
    return require_identity_context(
        request, development_resolver=runtime.get_client_id_from_request,
    ).owner_id


@router.get("/api/test/status")
async def get_status(
    request: Request,
    h: str | None = Query(None),
    help: bool = Query(False),
):
    """Get test status."""
    resp = runtime.generate_help_or_continue(help, "GET", "/api/test/status")
    if resp:
        return resp

    owner_id = _durable_jobs_owner_id(request)
    try:
        params = request.query_params
        since = params.get("since", "")
        response = await asyncio.to_thread(
            read_test_status, owner_id,
            job_id=str(params.get("job_id") or "").strip(),
            worker_id=str(params.get("worker_id") or "").strip(),
            include_logs=params.get("logs", "true").lower() == "true",
            offset=int(since) if since.isascii() and since.isdecimal() and len(since) <= 19 else 0,
        )
        usb_monitor = get_usb_monitor()
        if usb_monitor:
            response["usb_monitor"] = {
                "mode": usb_monitor.mode,
                "running": usb_monitor.is_running,
                "pyudev_available": usb_monitor.pyudev_available,
            }
        return JSONResponse(content=response)
    except ApiError as exc:
        return exc.to_response()
    except Exception as exc:
        database_error = sqlite_dependency_error(exc)
        if database_error:
            return database_error.to_response()
        logger.exception("Error getting test status")
        return error_response("Internal server error", status_code=500)


@router.get("/api/test/logs/stream")
async def stream_test_logs(request: Request):
    """Stream test logs (plain text format)."""
    owner_id = _durable_jobs_owner_id(request)
    job_id = str(request.query_params.get("job_id") or "").strip()
    stream_job = await asyncio.to_thread(find_test_log_job, owner_id, job_id)
    if stream_job is None and job_id:
        return error_response("Test job not found", status_code=404)

    async def log_stream():
        try:
            if stream_job is None:
                yield "=== Test complete ===\n"
                return
            from foundation.ports.cluster import get_cluster_service, job_events, job_record

            cluster = get_cluster_service()
            job_id = str(stream_job["id"])
            event_sequence = -1
            idle_ticks = 0
            while True:
                current = await asyncio.to_thread(job_record, cluster, job_id)
                if current is None or str(current.get("owner_id") or "") != owner_id:
                    return
                terminal = is_terminal("cluster_job", current.get("status", ""))
                emitted = False
                # Drain all pages, including sequence zero, before a terminal
                # marker. The cursor must advance even for empty messages.
                while True:
                    events = await asyncio.to_thread(
                        job_events, cluster, job_id, after=event_sequence, limit=1000,
                    )
                    if not events:
                        break
                    next_sequence = max(int(item["sequence"]) for item in events)
                    if next_sequence <= event_sequence:
                        raise RuntimeError("Test log event cursor did not advance")
                    for event in events:
                        message = str(event.get("message") or "").strip()
                        if message:
                            yield message + "\n"
                    emitted = True
                    event_sequence = next_sequence
                    if len(events) < 1000:
                        break
                idle_ticks = 0 if emitted else idle_ticks + 1
                if terminal:
                    yield "=== Test complete ===\n"
                    return
                if idle_ticks > 7200:
                    yield "=== Stream timeout ===\n"
                    return
                await asyncio.sleep(0.5)
        except Exception as e:
            logger.error(f"Error in stream: {e}", exc_info=True)
            # SSE 是纯文本通道，异常原文可能含路径/内网细节，推固定文案。
            yield "Error: log stream failed (see server logs)\n"

    return StreamingResponse(
        log_stream(),
        media_type="text/plain",
        # Origin 一律由中央 CORSMiddleware 统一裁决（GMS_ALLOWED_ORIGINS），
        # 此处不再手写 Access-Control-Allow-Origin: *（端点级
        # 手写头会绕过中央 CORS 策略）。仅保留流式传输必需的头。
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )
