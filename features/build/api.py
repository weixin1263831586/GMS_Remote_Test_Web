from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Annotated, Any

import paramiko
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from features.auth import (
    CurrentUser,
    get_authenticated_user,
    is_elevated,
    principal_actor_id,
    principal_owner_id,
    request_owner_scope,
    require_permission,
    require_permission_when_auth_required,
)
from features.build.executor import safe_id
from features.build.provenance import BuildEvidenceError, device_version_from_snapshot
from features.build.repository import BuildStore
from features.build.service import (
    BUILD_LOG_PAGE_MAX_BYTES,
    BuildExecutionError,
    BuildLogPageConflictError,
    BuildNotFoundError,
    BuildService,
)
from features.users import owner_id_from_request
from foundation.config import settings
from foundation.config.paths import build_servers_path
from foundation.storage.files import evidence_download_headers
from foundation.web.error_model import ApiError, record_internal_error
from foundation.web.responses import error_response


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/build")

_SSH_AUTH_ERRORS = (
    paramiko.AuthenticationException,
    paramiko.PasswordRequiredException,
)


def _default_config_path() -> Path:
    return build_servers_path(settings.project_root)


build_service = BuildService(
    store=BuildStore(settings.data_root / "build/build.sqlite3"),
    config_path=_default_config_path(),
)


def configure_build_service(service: BuildService) -> None:
    global build_service
    build_service = service


def _build_error_response(
    exc: Exception, *, action: str, discovery: bool = False,
) -> JSONResponse:
    cause = exc.__cause__ if isinstance(exc, BuildExecutionError) else None
    if isinstance(cause, TimeoutError):
        return ApiError.dependency_timeout(
            record_internal_error(logger, action, "build command timed out")
        ).to_response()
    if isinstance(cause, _SSH_AUTH_ERRORS):
        return ApiError.malformed_request(str(exc)).to_response()
    if isinstance(cause, (paramiko.SSHException, OSError)):
        return ApiError.upstream_failure(
            record_internal_error(logger, action, "build command failed"), service="ssh",
        ).to_response()
    error = ApiError.malformed_request if discovery else ApiError.dependency_unavailable
    return error(str(exc)).to_response()


def _request_owner(request: Request) -> tuple[str, bool]:
    """Return the build owner filter and whether the caller may see all jobs (ADR 0010)."""
    return request_owner_scope(request, anonymous_owner_resolver=owner_id_from_request)


def _owned_build_job(job_id: str, request: Request) -> dict[str, Any]:
    job = build_service.get_job(job_id)
    owner, see_all = _request_owner(request)
    if not see_all and job.get("owner") != owner:
        raise BuildNotFoundError("Build job not found")
    return job


@router.get("/servers")
async def list_build_servers(
    # 认证 ≠ 授权(ADR 0006):Agent Service Token 零 scope 不得枚举构建
    # 服务器元数据(host/端口/认证方式),与 discover 系列同样挂 build.read。
    _user: CurrentUser | None = Depends(
        require_permission_when_auth_required("build.read")
    ),
):
    return {"success": True, "data": {"items": build_service.list_servers()}}


@router.get("/templates")
async def list_build_templates(
    enabled_only: bool = Query(False),
    _user: CurrentUser | None = Depends(
        require_permission_when_auth_required("build.read")
    ),
):
    return {"success": True, "data": {"items": build_service.list_templates(enabled_only=enabled_only)}}


@router.post("/discover/workspaces")
async def discover_build_workspaces(
    req: dict[str, Any],
    _user: CurrentUser | None = Depends(
        require_permission_when_auth_required("build.read")
    ),
):
    try:
        items = await run_in_threadpool(
            build_service.discover_workspaces,
            str(req.get("server_id") or ""),
            server_password=str(req.get("server_password") or ""),
            base_dir=str(req.get("base_dir") or ""),
            **({"browse_directories": True} if req.get("browse_directories") is True else {}),
        )
    except (BuildExecutionError, BuildNotFoundError, ValueError) as exc:
        return _build_error_response(exc, action="发现构建目标", discovery=True)
    return {"success": True, "data": {"items": items}}


@router.post("/discover/lunch-options")
async def discover_lunch_options(
    req: dict[str, Any],
    _user: CurrentUser | None = Depends(
        require_permission_when_auth_required("build.read")
    ),
):
    try:
        items = await run_in_threadpool(
            build_service.discover_lunch_options,
            str(req.get("server_id") or ""),
            str(req.get("workspace") or ""),
            server_password=str(req.get("server_password") or ""),
            force_refresh=bool(req.get("force_refresh", False)),
        )
    except (BuildExecutionError, BuildNotFoundError, ValueError) as exc:
        return _build_error_response(exc, action="发现构建目标", discovery=True)
    return {"success": True, "data": {"items": items}}


@router.post("/jobs")
async def create_build_job(
    req: dict[str, Any],
    request: Request,
    start: bool = Query(True),
    # 认证 ≠ 授权:Agent Service Token 权力只来自显式 scope(ADR 0006),
    # 零 scope token 不得创建/启动编译任务——该路由最终会在构建服务器
    # 上执行 shell 命令,必须有 build.execute 门禁。
    _user: CurrentUser = Depends(require_permission("build.execute")),
):
    try:
        body = dict(req or {})
        body["owner"] = principal_owner_id(request)
        body["actor_id"] = principal_actor_id(request)
        job = await run_in_threadpool(build_service.create_job, body, start=start)
    except (BuildExecutionError, BuildNotFoundError, ValueError) as exc:
        return error_response(str(exc), 400)
    return {"success": True, "data": job}


@router.get("/jobs")
async def list_build_jobs(
    request: Request,
    status: str = Query(""),
    limit: int = Query(50, ge=1, le=500),
    _user: CurrentUser | None = Depends(
        require_permission_when_auth_required("build.read")
    ),
):
    owner, see_all = _request_owner(request)
    # Filter owner in SQL before LIMIT. A post-limit Python filter can
    # hide every one of this account's jobs when other accounts are busy.
    jobs = build_service.list_jobs(
        status=status, limit=limit, owner=None if see_all else owner
    )
    # Defense in depth: the HTTP authorization boundary still filters results
    # even if an injected service or future repository adapter ignores owner.
    if not see_all:
        jobs = [job for job in jobs if job.get("owner") == owner]
    return {"success": True, "data": {"items": jobs}}


@router.get("/jobs/{job_id}")
async def get_build_job(
    job_id: str,
    request: Request,
    _user: CurrentUser | None = Depends(
        require_permission_when_auth_required("build.read")
    ),
):
    try:
        _owned_build_job(job_id, request)
        job = build_service.get_job(job_id)
    except BuildNotFoundError as exc:
        return error_response(str(exc), 404)
    except BuildExecutionError as exc:
        return error_response(str(exc), 503)
    user = get_authenticated_user(request)
    can_execute = bool(user and (user.has_permission("build.execute") or is_elevated(request)))
    return {"success": True, "data": {**job, "can_execute": can_execute}}


@router.post("/jobs/{job_id}/poll")
async def poll_build_job(
    job_id: str,
    request: Request,
    _user: CurrentUser = Depends(require_permission("build.execute")),
):
    try:
        _owned_build_job(job_id, request)
        job = await run_in_threadpool(build_service.poll_job, job_id)
    except BuildNotFoundError as exc:
        return error_response(str(exc), 404)
    except BuildExecutionError as exc:
        return _build_error_response(exc, action="轮询构建任务")
    return {"success": True, "data": job}


@router.post("/jobs/{job_id}/password")
async def set_build_job_password(
    job_id: str,
    req: dict[str, Any],
    request: Request,
    _user: CurrentUser = Depends(require_permission("build.execute")),
):
    try:
        _owned_build_job(job_id, request)
        job = build_service.set_job_password(
            job_id,
            str(req.get("server_password") or ""),
        )
    except BuildNotFoundError as exc:
        return error_response(str(exc), 404)
    return {"success": True, "data": job}


@router.get("/jobs/{job_id}/log")
async def tail_build_log(
    job_id: str,
    request: Request,
    lines: int = Query(200, ge=1, le=5000),
    byte_offset: int | None = Query(None, ge=0),
    byte_limit: int = Query(BUILD_LOG_PAGE_MAX_BYTES, ge=1, le=BUILD_LOG_PAGE_MAX_BYTES),
    expected_generation: int | None = Query(None, ge=0),
    include_digest: bool = Query(False),
    expected_sha256: Annotated[str | None, Query(pattern=r"^[a-fA-F0-9]{64}$")] = None,
    # 认证 ≠ 授权:读取构建日志也算证据访问,build.read 与 owner 分区在打开
    # 任何远端/本地文件之前先判定。
    _user: CurrentUser | None = Depends(
        require_permission_when_auth_required("build.read")
    ),
):
    """Tail the build log, or read one exact byte page when ``byte_offset`` is given.

    ``byte_offset`` opts into the byte-page contract (base64 content plus a
    coverage window a follower resumes from); omitting it keeps the line-tail
    response unchanged. ``expected_generation``, ``include_digest`` and
    ``expected_sha256`` select the byte-page response. A supplied SHA-256
    requires a final log with the same content digest.
    """
    page_mode = (
        byte_offset is not None or expected_generation is not None
        or include_digest or expected_sha256 is not None
    )
    try:
        _owned_build_job(job_id, request)
        if page_mode:
            page = await run_in_threadpool(
                build_service.read_log_page,
                job_id,
                byte_offset=int(byte_offset or 0),
                byte_limit=byte_limit,
                expected_generation=expected_generation,
                include_digest=include_digest,
                **({"expected_sha256": expected_sha256} if expected_sha256 is not None else {}),
            )
            return {"success": True, "data": page}
        text = await run_in_threadpool(build_service.tail_log, job_id, lines=lines)
    except BuildNotFoundError as exc:
        return error_response(str(exc), 404)
    except BuildLogPageConflictError as exc:
        return ApiError.conflict(str(exc)).to_response()
    except BuildExecutionError as exc:
        return _build_error_response(exc, action="读取构建日志")
    return {"success": True, "data": {"text": text}}


def _sse_frame(event: str, payload: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.get("/jobs/{job_id}/log/stream")
async def stream_build_log(
    job_id: str,
    request: Request,
    byte_offset: int = Query(default=0, ge=0),
    byte_limit: int = Query(default=256 * 1024, ge=1, le=BUILD_LOG_PAGE_MAX_BYTES),
    expected_generation: int | None = Query(default=None, ge=0),
    poll_interval: float = Query(default=0.75, ge=0.2, le=5.0),
    _user: CurrentUser | None = Depends(
        require_permission_when_auth_required("build.read")
    ),
):
    """Incremental Server-Sent Events stream for build logs.

    Reuses ``build_service.read_log_page`` byte-offset semantics so clients can
    seamlessly fall back to paginated HTTP polling at the exact same cursor.
    """
    try:
        _owned_build_job(job_id, request)
    except BuildNotFoundError as exc:
        return error_response(str(exc), 404)
    except BuildExecutionError as exc:
        return _build_error_response(exc, action="流式读取构建日志")

    async def _event_stream():
        cursor = int(byte_offset)
        generation = expected_generation
        last_emit = time.monotonic()
        try:
            while not await request.is_disconnected():
                try:
                    page = await run_in_threadpool(
                        build_service.read_log_page,
                        job_id,
                        byte_offset=cursor,
                        byte_limit=byte_limit,
                        expected_generation=generation,
                    )
                except BuildLogPageConflictError as exc:
                    yield _sse_frame("conflict", {"error": str(exc), "status": 409})
                    return
                except BuildNotFoundError as exc:
                    yield _sse_frame("stream_error", {"error": str(exc), "status": 404})
                    return
                except BuildExecutionError as exc:
                    yield _sse_frame("stream_error", {"error": str(exc), "status": 502})
                    return

                coverage = page.get("coverage") or {}
                end = int(coverage.get("end", cursor))
                total = int(coverage.get("total", end))
                source_complete = coverage.get("source_complete") is True
                if generation is None and page.get("attempt_generation") is not None:
                    generation = int(page["attempt_generation"])

                if end > cursor or source_complete:
                    yield _sse_frame("chunk", page)
                    cursor = end
                    last_emit = time.monotonic()
                    if end == total and source_complete:
                        yield _sse_frame(
                            "done",
                            {"byte_offset": cursor, "source_complete": True},
                        )
                        return
                    if end < total:
                        continue

                if time.monotonic() - last_emit >= 15.0:
                    yield ": keepalive\n\n"
                    last_emit = time.monotonic()
                await asyncio.sleep(poll_interval)
        except asyncio.CancelledError:
            return

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get(
    "/jobs/{job_id}/log/download",
    response_class=FileResponse,
    responses={200: {"content": {"application/octet-stream": {
        "schema": {"type": "string", "format": "binary"},
    }}}},
)
async def download_archived_build_log(
    job_id: str,
    request: Request,
    _user: CurrentUser | None = Depends(
        require_permission_when_auth_required("build.read")
    ),
):
    """Download the entire verified Controller archive, not the UI tail."""
    try:
        _owned_build_job(job_id, request)
        path, digest = await run_in_threadpool(build_service.archived_log_download, job_id)
    except BuildNotFoundError as exc:
        return error_response(str(exc), 404)
    except BuildExecutionError as exc:
        return ApiError.conflict(str(exc)).to_response()
    return FileResponse(
        path, media_type="application/octet-stream", filename=f"{safe_id(job_id)}.log",
        headers=evidence_download_headers(digest),
    )


@router.get("/jobs/{job_id}/evidence")
async def get_build_evidence(
    job_id: str,
    request: Request,
    _user: CurrentUser | None = Depends(
        require_permission_when_auth_required("build.read")
    ),
):
    """编译事件、产物摘要与工作区 manifest 固定版本（只读证据）。"""
    try:
        _owned_build_job(job_id, request)
        evidence = await run_in_threadpool(build_service.build_evidence, job_id)
    except BuildNotFoundError as exc:
        return error_response(str(exc), 404)
    except BuildExecutionError as exc:
        return _build_error_response(exc, action="读取构建证据")
    return {"success": True, "data": evidence}


@router.post("/jobs/{job_id}/evidence/seal")
async def seal_build_evidence(
    job_id: str,
    request: Request,
    _user: CurrentUser = Depends(require_permission("build.execute")),
):
    """封存已完成任务的产物摘要与最终日志摘要（幂等重试入口）。"""
    try:
        _owned_build_job(job_id, request)
        evidence = await run_in_threadpool(build_service.seal_job_evidence, job_id)
    except BuildNotFoundError as exc:
        return error_response(str(exc), 404)
    except BuildLogPageConflictError as exc:
        return ApiError.conflict(str(exc)).to_response()
    except BuildExecutionError as exc:
        return _build_error_response(exc, action="封存构建证据")
    return {"success": True, "data": evidence}


@router.post("/jobs/{job_id}/device-binding")
async def bind_build_device_version(
    job_id: str,
    req: dict[str, Any],
    request: Request,
    _user: CurrentUser | None = Depends(
        require_permission_when_auth_required("build.read")
    ),
):
    """比较调用方提交的指纹与封存的构建指纹，返回比较结果。"""
    try:
        _owned_build_job(job_id, request)
        device_version = device_version_from_snapshot(req.get("device_version") or {})
        result = await run_in_threadpool(
            build_service.bind_device_version, job_id, device_version
        )
    except BuildNotFoundError as exc:
        return error_response(str(exc), 404)
    except BuildEvidenceError as exc:
        if exc.conflict:
            return ApiError.conflict(str(exc)).to_response()
        return ApiError.from_status(str(exc), 422).to_response()
    except (BuildExecutionError, ValueError) as exc:
        return _build_error_response(exc, action="校验构建与设备版本绑定")
    return {"success": True, "data": result}


@router.post("/jobs/{job_id}/cancel")
async def cancel_build_job(
    job_id: str,
    request: Request,
    _user: CurrentUser = Depends(require_permission("build.cancel")),
):
    try:
        _owned_build_job(job_id, request)
        job = await run_in_threadpool(build_service.cancel_job, job_id)
    except BuildNotFoundError as exc:
        return error_response(str(exc), 404)
    except BuildExecutionError as exc:
        return _build_error_response(exc, action="取消构建任务")
    return {"success": True, "data": job}


@router.delete("/jobs/{job_id}")
async def delete_build_job(
    job_id: str,
    request: Request,
    _user: CurrentUser = Depends(require_permission("build.cancel")),
):
    try:
        _owned_build_job(job_id, request)
        build_service.delete_job(job_id)
    except BuildNotFoundError as exc:
        return error_response(str(exc), 404)
    except BuildExecutionError as exc:
        return error_response(str(exc), 409)
    return {"success": True, "data": {"deleted": True, "id": job_id}}
