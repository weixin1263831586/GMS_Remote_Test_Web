"""SDK 源码搜索/读取 API。

- ``GET /api/sdk/sources``          列出管理员配置的 provider
- ``GET /api/sdk/revision``         解析 revision -> commit 元数据
- ``GET /api/sdk/manifest``         固定工作区 manifest 版本（repo workspace / 单仓）
- ``GET /api/sdk/manifest/verify``  复核 manifest 固定版本是否仍然一致
- ``GET /api/sdk/search``           在指定 commit 中搜索
- ``GET /api/sdk/read``             通过 result_id 分段读取

所有端点要求 ``sdk.read`` scope；provider 配置只来自服务端 config。

Handler 全部为普通 ``def``：provider 内部是同步阻塞 I/O
（urllib 30s 超时、local_git 逐文件 ``git show`` 子进程），声明为
``async def`` 会把阻塞放到事件循环上，一次慢查询就卡停整个 Web 进程；
普通 ``def`` 由 FastAPI 丢线程池执行。
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from features.auth import (
    principal_actor_id,
    principal_owner_id,
    principal_owner_id_when_auth_required,
    require_agent_scope,
)
from foundation.web.error_model import ApiError
from foundation.web.errors import handle_api_errors

from .source_provider import DEFAULT_SDK_OWNER_ID, SourceProviderError, source_registry


router = APIRouter(prefix="/api/sdk")


def _request_owner_id(request: Request) -> str:
    return principal_owner_id_when_auth_required(request) or DEFAULT_SDK_OWNER_ID


def _error(exc: SourceProviderError) -> JSONResponse:
    return exc.as_api_error().to_response()


@router.get("/sources")
@handle_api_errors
def list_sdk_sources(request: Request):
    from . import list_sdk_sources as read_catalog

    return {"success": True, "data": {"sources": read_catalog(request)["sources"]}}


@router.get("/revision")
@handle_api_errors
def sdk_revision_metadata(
    request: Request,
    source: str = Query(..., min_length=1, max_length=128),
    revision: str = Query("", max_length=256),
    repo_scope: str = Query("", max_length=256),
):
    require_agent_scope("sdk.read")(request)
    owner_id = _request_owner_id(request)
    try:
        provider = source_registry(owner_id=owner_id).get(source)
        if repo_scope:
            if provider.kind != "ssh_git":
                raise SourceProviderError("repo_scope requires a multi-repository SDK source", status_code=422)
            metadata = provider.revision_metadata(revision, repo_scope=repo_scope)
        else:
            metadata = provider.revision_metadata(revision)
    except SourceProviderError as exc:
        return _error(exc)
    return {"success": True, "data": metadata}


@router.get("/manifest")
@handle_api_errors
def sdk_workspace_manifest(
    request: Request,
    source: str = Query(..., min_length=1, max_length=128),
    revision: str = Query("", max_length=256),
):
    """固定配置工作区的 manifest 版本，返回不含路径的不可变证据。

    ``repo`` 工作区返回 ``.repo/manifests`` 的 commit 与 ``default.xml`` blob；
    单仓工作区返回 commit 与其 tree。返回值携带签名 ``manifest_id``，供
    构建/设备证据绑定与后续复核；无法固定的工作区一律 fail closed。
    """
    require_agent_scope("sdk.read")(request)
    owner_id = _request_owner_id(request)
    try:
        provider = source_registry(owner_id=owner_id).get(source)
        if not hasattr(provider, "workspace_manifest"):
            raise SourceProviderError(
                f"SDK 源 '{source}'（{provider.kind}）不支持工作区 manifest 固定",
                status_code=422,
            )
        payload = provider.workspace_manifest(revision)
    except SourceProviderError as exc:
        return _error(exc)
    return {"success": True, "data": payload}


@router.get("/manifest/verify")
@handle_api_errors
def sdk_verify_workspace_manifest(
    request: Request,
    manifest_id: str = Query(..., min_length=8, max_length=2048),
    revision: str = Query("", max_length=256),
):
    """按签名 ``manifest_id`` 复核工作区，不一致返回 409。"""
    require_agent_scope("sdk.read")(request)
    owner_id = _request_owner_id(request)
    try:
        payload = source_registry(owner_id=owner_id).verify_workspace_manifest(manifest_id, revision)
    except SourceProviderError as exc:
        return _error(exc)
    return {"success": True, "data": payload}


@router.get("/search")
@handle_api_errors
def sdk_search(
    request: Request,
    source: str = Query(..., min_length=1, max_length=128),
    revision: str = Query(..., min_length=1, max_length=256),
    query: str = Query(..., min_length=1, max_length=256),
    path_filter: str = Query("", max_length=256),
    repo_scope: str = Query("", max_length=256),
    budget_seconds: int = Query(100, ge=1, le=600),
    limit: int = Query(50, ge=1, le=200),
):
    return _search(request, source, revision, query, path_filter, repo_scope, budget_seconds, limit)


@router.get("/search/exact")
@handle_api_errors
def sdk_search_exact(
    request: Request,
    source: str = Query(..., min_length=1, max_length=128),
    revision: str = Query(..., min_length=1, max_length=256),
    query: str = Query(..., min_length=1, max_length=256),
    path: str = Query(..., min_length=1, max_length=256),
    repo_scope: str = Query(..., min_length=1, max_length=256),
    budget_seconds: int = Query(100, ge=1, le=600),
    limit: int = Query(50, ge=1, le=200),
):
    """Search one literal file in an explicitly selected SDK Git repository."""
    return _search(request, source, revision, query, path, repo_scope, budget_seconds, limit, exact=True)


def _search(request, source, revision, query, path_filter, repo_scope, budget_seconds, limit, *, exact=False):
    require_agent_scope("sdk.read")(request)
    owner_id = _request_owner_id(request)
    try:
        provider = source_registry(owner_id=owner_id).get(source)
        kwargs = {"path_filter": path_filter, "limit": limit}
        if repo_scope:
            if provider.kind != "ssh_git":
                raise SourceProviderError(
                    "repo_scope 仅适用于 ssh_git 多仓 SDK 源", status_code=422
                )
            kwargs["repo_scope"] = repo_scope
        if provider.kind == "ssh_git":
            kwargs["permission_scope"] = principal_actor_id(request)
            kwargs["budget_seconds"] = budget_seconds
            if exact:
                kwargs["exact_path"] = True
        result = provider.search(revision, query, **kwargs)
    except SourceProviderError as exc:
        return _error(exc)
    return {"success": True, "data": result}


@router.get("/read")
@handle_api_errors
def sdk_read(
    request: Request,
    result_id: str = Query(..., min_length=8, max_length=2048),
    offset: int = Query(0, ge=0),
    limit: int | None = Query(None, ge=1, le=262144),
    unit: Literal["lines", "bytes"] = Query("lines"),
    expected_sha256: str = Query("", pattern=r"^(?:[0-9a-f]{64})?$"),
):
    """通过自包含 opaque result_id 分段读取；不接受自由 path/commit。"""
    require_agent_scope("sdk.read")(request)
    # Resolved after the permission gate: cached blob bytes are partitioned by
    # owner and acting principal so a hit never crosses an account or token.
    owner_id = _request_owner_id(request)
    principal = (principal_owner_id(request), principal_actor_id(request))
    page_limit = limit if limit is not None else (400 if unit == "lines" else 65536)
    if unit == "lines" and (page_limit > 4000 or expected_sha256):
        return ApiError.from_status("Line reads allow up to 4000 lines. Use unit=bytes to check SHA-256.", 422).to_response()
    try:
        result = source_registry(owner_id=owner_id).read_signed(
            result_id, offset=offset, limit=page_limit, unit=unit,
            expected_sha256=expected_sha256, principal=principal,
        )
    except SourceProviderError as exc:
        return _error(exc)
    return {"success": True, "data": result}
