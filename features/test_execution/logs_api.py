from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask

from features.auth import (
    require_identity_context,
    require_permission_when_auth_required,
)
from features.devices import get_or_create_user_state, update_user_state_field
from foundation.observability.timestamps import local_clock
from foundation.web.error_model import ApiError
from foundation.web.errors import handle_api_errors
from foundation.web.responses import error_response, success_response

from . import runtime
from .logs import test_logs_manager


logger = logging.getLogger(__name__)
router = APIRouter()


def _request_log_scope(request: Request) -> tuple[str, bool]:
    """Resolve the log owner and admin flag.

    Logs are owner-scoped account resources (ADR 0010): they must follow
    the ``resource_owner_id`` (the enrolling account for agent tokens, the
    creating account for automation runs) — never the synthetic
    ``agent:<token_id>`` / ``automation:<run_id>`` actor id, which would
    orphan every saved log on the next token rotation. In dev/anonymous
    deployments (authentication_required() == False), falls back to the
    stable anonymous client id so log save/get/list still work without a
    session.
    """
    identity = require_identity_context(
        request, development_resolver=runtime.get_client_id_from_request,
    )
    # Private logs are not opened to other owners by temporary elevation.
    return identity.owner_id, bool(identity.principal and identity.principal.role == "admin")


@router.post("/api/test/clean")
async def clean_test_logs(request: Request):
    """Clean current user test logs."""
    require_permission_when_auth_required("tests.execute")(request)
    # The console clears its display locally; acknowledge older clients.
    _request_log_scope(request)
    return success_response(message="Logs cleared")


@router.get("/api/test/logs/get")
async def get_test_logs(request: Request):
    """Get test logs (view or download)."""
    client_id, is_admin = _request_log_scope(request)
    try:
        with runtime.global_state.test_logs_lock:
            log_file = runtime.global_state.last_saved_log_file.get(client_id)

        if not log_file:
            user_state = get_or_create_user_state(client_id)
            log_file = user_state.get("log_file")

        if not log_file:
            return error_response("No log file available", status_code=404)

        try:
            resolved = test_logs_manager.resolve_log_path(
                log_file,
                owner_id=client_id,
                is_admin=is_admin,
            )
        except ValueError:
            return error_response("No log file available", status_code=404)
        if not resolved.is_file():
            return error_response("No log file available", status_code=404)
        return FileResponse(resolved, media_type="text/plain", filename=resolved.name)

    except Exception as e:
        logger.exception("Error getting test logs: %s", e)
        return error_response("Internal server error", status_code=500)


@router.post("/api/test/logs/batch")
async def download_test_logs(req: dict, request: Request):
    """Batch download test logs (ZIP)."""
    require_permission_when_auth_required("artifacts.read_own")(request)
    owner_id, is_admin = _request_log_scope(request)
    try:
        log_ids = req.get("log_ids", req.get("files", []))
        if not isinstance(log_ids, list) or not log_ids or not all(isinstance(item, str) for item in log_ids):
            return error_response("No files selected", status_code=400)

        result = await asyncio.to_thread(
            test_logs_manager.download_logs,
            log_ids,
            owner_id=owner_id,
            is_admin=is_admin,
        )
        if result["success"]:
            return FileResponse(
                result["zip_path"],
                media_type="application/zip",
                filename=f"logs_{local_clock().strftime('%Y%m%d_%H%M%S')}.zip",
                background=BackgroundTask(Path(result["zip_path"]).unlink, missing_ok=True),
            )
        else:
            status_code = 404 if "不属于当前用户" in result.get("error", "") else 400
            return error_response("Log file not found", status_code=status_code)
    except Exception as e:
        logger.exception("Error downloading logs: %s", e)
        return error_response("Internal server error", status_code=500)


@router.post("/api/test/logs/save")
async def save_current_log(req: dict, request: Request):
    """Save current log."""
    require_permission_when_auth_required("tests.execute")(request)
    client_id, _is_admin = _request_log_scope(request)
    log_content = req.get("content", "")
    raw_test_type = req.get("test_type", "")
    test_type = raw_test_type.strip() if isinstance(raw_test_type, str) else ""

    if not isinstance(log_content, str) or not log_content:
        return error_response("No log content provided", status_code=400)

    try:
        timestamp = local_clock().strftime("%Y%m%d_%H%M%S")
        display_test_type = "MANUAL" if not test_type or test_type.lower() == "unknown" else test_type.upper()
        result = test_logs_manager.save_current_log(
            f"GMS Test Log - {display_test_type}\n"
            f"Saved: {timestamp}\n"
            f"User: {client_id}\n"
            f"{'=' * 80}\n\n"
            f"{log_content}",
            client_id,
            test_type=display_test_type,
        )
        if not result.get("success"):
            # manager 的 error 可能内嵌 str(e)（含服务器日志目录绝对路径）：
            # 进日志，客户端收策划文案；本地存储失败属依赖不可用（503）。
            logger.error("save-current-log failed: %s", result.get("error"))
            return ApiError.dependency_unavailable(
                "日志保存失败：本地存储不可用"
            ).to_response()

        log_path = result["file_path"]
        log_filename = result["filename"]
        log_id = test_logs_manager.log_id_for_path(log_path)
        with runtime.global_state.test_logs_lock:
            runtime.global_state.last_saved_log_file[client_id] = log_path
        update_user_state_field(client_id, {"log_file": log_path})

        return JSONResponse(
            content={
                "success": True,
                "log_id": log_id,
                "filename": log_filename,
                "message": f"Log saved: {log_filename}",
            }
        )
    except Exception as e:
        logger.exception("Error saving log: %s", e)
        return error_response("Internal server error", status_code=500)


@router.get("/api/test/logs/list")
@handle_api_errors
async def list_test_logs(request: Request):
    """List test logs."""
    owner_id, is_admin = _request_log_scope(request)
    result = test_logs_manager.list_log_files(
        owner_id=owner_id,
        is_admin=is_admin,
    )
    return JSONResponse(content=result)
