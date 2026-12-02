from __future__ import annotations

import asyncio
import contextlib
import os
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse

from features.auth import require_elevated_admin, require_human_principal, require_human_principal_when_auth_required
from features.kkagent import model_catalog_fingerprint
from features.retrieval import embedding_configuration_issue
from features.users import owner_id_from_request
from foundation.errors import handle_api_errors
from foundation.redaction import redact_sensitive_data
from foundation.responses import error_response, success_response
from foundation.uploads import save_upload_to_path

from .evidence_bundle import retrieve_personal_bundle
from .personal_semantic import PersonalSemantic, read_personal_reference, retrieve_personal_contexts
from .policy_imports import (
    IMPORT_SUFFIXES,
    MAX_IMPORT_BYTES,
    approve_policy_import,
    is_policy_import,
    policy_import_filter,
)
from .service import KnowledgeService
from .storage import ATTACHMENT_DIR, DEFAULT_SPACES


router = APIRouter(prefix="/api/knowledge")
page_router = APIRouter()
_service = KnowledgeService()

# 外部知识源联邦路由（ADR 0014）：随本 feature 的主 router 一起挂载，
# 路径前缀各自独立（/api/knowledge/external/*、/api/knowledge/android-internals/*）。
from . import external_api as _external_api  # noqa: E402


router.include_router(_external_api.router)
router.include_router(_external_api.agent_router)

# Personal documents have no Agent write/read capability. Keep the external
# knowledge.read API on its own scope boundary (ADR 0014).
personal_router = APIRouter(
    dependencies=[Depends(require_human_principal_when_auth_required)]
)

MAX_UPLOAD_SIZE = 100 * 1024 * 1024
LIST_PREVIEW_CHARS = 500


async def _json_object_body(request: Request) -> dict | None:
    """解析 JSON 对象请求体；非法 JSON/非对象返回 None（调用方回 422）。

    裸 ``await request.json()`` 在畸形 body 时抛 JSONDecodeError，落进
    ``handle_api_errors`` 兜底变 500——500 只留给编程错误，请求侧问题
    必须是 4xx。
    """
    try:
        data = await request.json()
    except Exception:
        return None
    return data if isinstance(data, dict) else None


@contextlib.asynccontextmanager
async def _stage_upload(file: UploadFile, user_id: str, *, limit: int = MAX_UPLOAD_SIZE):
    """把上传文件落到一个临时路径，用完即删；供附件/文档入库两个端点复用。"""
    tmp_dir = Path(ATTACHMENT_DIR) / "_tmp" / user_id
    tmp_dir.mkdir(parents=True, exist_ok=True)
    safe_name = os.path.basename(file.filename)
    tmp_path = tmp_dir / f"{uuid.uuid4().hex[:12]}_{safe_name}"
    try:
        try:
            await save_upload_to_path(file, str(tmp_path), limit)
        except ValueError as exc:
            if limit == MAX_IMPORT_BYTES:
                raise HTTPException(413, "授权规范文件超过 12 MB") from exc
            raise
        yield tmp_path, safe_name
    finally:
        with contextlib.suppress(Exception):
            tmp_path.unlink()


def _user(request: Request) -> str:
    # Knowledge is account-owned data.  Agent token IDs are intentionally
    # rotated, so using the actor/client ID here silently partitions one
    # account's documents on every token rotation.
    return owner_id_from_request(request)


def _space_id(user_id: str, requested: str = "") -> str:
    requested = str(requested or "").strip()
    if requested in {item[0] for item in DEFAULT_SPACES}:
        return _service.store.default_space_id(user_id, requested)
    owned = {
        item["space_id"] for item in _service.store.list_spaces(user_id)
    }
    if requested and requested in owned:
        return requested
    return _service.store.default_space_id(user_id, "gms")


def _preview(doc: dict[str, Any]) -> dict[str, Any]:
    item = dict(doc)
    content = str(item.get("content_md") or item.get("raw_content") or "")
    item["content_md"] = content[:LIST_PREVIEW_CHARS]
    item["raw_content"] = str(item.get("raw_content") or "")[:LIST_PREVIEW_CHARS]
    item["content_truncated"] = len(content) > LIST_PREVIEW_CHARS
    return item


def _validated_links(payload: dict[str, Any]) -> list[dict[str, str]]:
    raw_links = payload.get("links")
    if raw_links is None:
        return []
    if not isinstance(raw_links, list):
        raise ValueError("links must be an array")
    if len(raw_links) > 50:
        raise ValueError("links cannot contain more than 50 items")
    allowed_types = {
        "test_report",
        "redmine_issue",
        "gerrit_change",
        "test_case",
    }
    links: list[dict[str, str]] = []
    for raw in raw_links[:50]:
        if not isinstance(raw, dict):
            raise ValueError("each knowledge link must be an object")
        target_type = str(raw.get("target_type") or "").strip()
        target_id = str(raw.get("target_id") or "").strip()
        if target_type not in allowed_types or not target_id:
            raise ValueError("knowledge link target is invalid")
        links.append({
            "target_type": target_type,
            "target_id": target_id[:256],
            "title": str(raw.get("title") or target_id).strip()[:256],
        })
    return links


@page_router.get("/notes", response_class=HTMLResponse)
async def knowledge_page():
    return HTMLResponse("<!-- knowledge page is rendered inline in shell.html -->")


@personal_router.get("/spaces")
@handle_api_errors
async def list_spaces(request: Request):
    return success_response(data={"spaces": _service.store.list_spaces(_user(request))})


@personal_router.post("/spaces")
@handle_api_errors
async def create_space(request: Request):
    data = await _json_object_body(request)
    if data is None:
        return error_response("请求体必须是合法 JSON 对象", 422)
    name = str(data.get("name") or "").strip()
    if not name:
        return error_response("知识库名称不能为空", 400)
    return success_response(data=_service.store.create_space(_user(request), name, str(data.get("icon") or "")))


@personal_router.get("/tree")
@handle_api_errors
async def get_tree(request: Request, space_id: str = Query("gms")):
    user_id = _user(request)
    return success_response(data={"nodes": _service.store.list_tree(user_id, _space_id(user_id, space_id))})


@personal_router.post("/folders")
@handle_api_errors
async def create_folder(request: Request):
    data = await _json_object_body(request)
    if data is None:
        return error_response("请求体必须是合法 JSON 对象", 422)
    title = str(data.get("title") or "").strip()
    if not title:
        return error_response("目录名称不能为空", 400)
    user_id = _user(request)
    node = _service.store.create_folder(
        user_id,
        _space_id(user_id, str(data.get("space_id") or "")),
        title,
        str(data.get("parent_id") or ""),
    )
    return success_response(data=node)


@personal_router.post("/docs")
@handle_api_errors
async def create_doc(request: Request):
    data = await _json_object_body(request)
    if data is None:
        return error_response("请求体必须是合法 JSON 对象", 422)
    user_id = _user(request)
    content = str(data.get("content_md") or data.get("content") or "")
    try:
        links = _validated_links(data)
    except ValueError as exc:
        return error_response(str(exc), 400)
    note = await asyncio.to_thread(
        _service.create_doc_from_text,
        user_id,
        space_id=_space_id(user_id, str(data.get("space_id") or "")),
        parent_id=str(data.get("parent_id") or ""),
        title=str(data.get("title") or ""),
        content=content,
        tags=data.get("tags"),
        links=links,
        source=str(data.get("source") or "manual"),
    )
    if note.get("error"):
        return error_response(note["error"], 400)
    return success_response(data=note, message="文档已创建")


@personal_router.get("/docs")
@handle_api_errors
async def list_docs(
    request: Request,
    space_id: str = Query(""),
    parent_id: str = Query(""),
    tag: str = Query(""),
    favorite: bool = Query(False),
    limit: int = Query(100, ge=1, le=500),
):
    docs = _service.store.list_docs(
        _user(request),
        space_id=space_id,
        parent_id=parent_id if parent_id else None,
        tag=tag,
        favorite=favorite,
        limit=limit,
    )
    return success_response(data={"docs": [_preview(d) for d in docs], "count": len(docs)})


@personal_router.get("/docs/{doc_id}")
@handle_api_errors
async def get_doc(request: Request, doc_id: str):
    doc = _service.store.get_doc(_user(request), doc_id)
    if not doc:
        return error_response("文档不存在", 404)
    return success_response(data=doc)


@personal_router.put("/docs/{doc_id}")
@handle_api_errors
async def update_doc(request: Request, doc_id: str):
    data = await _json_object_body(request)
    if data is None:
        return error_response("请求体必须是合法 JSON 对象", 422)
    allowed = {
        k: v
        for k, v in data.items()
        if k in {"title", "content_md", "raw_content", "summary", "tags", "links", "favorite", "source", "source_file"}
    }
    # 值类型校验:存储层直接把这些值绑定进 sqlite,任意 JSON 类型(list/
    # dict/对象)会触发 InterfaceError 走异常路径(应映射为 422 请求错误,
    # 而不是 500 编程错误)。favorite 仅接受 0/1 布尔语义。
    _TEXT_FIELDS = {"title", "content_md", "raw_content", "summary", "source", "source_file"}
    for key, value in allowed.items():
        if key in _TEXT_FIELDS:
            if value is not None and not isinstance(value, str):
                return error_response(f"字段 {key} 必须是字符串", 422)
        elif key == "favorite":
            if not isinstance(value, (bool, int)) or isinstance(value, float):
                return error_response("字段 favorite 必须是 0/1", 422)
        elif key == "tags":
            if not isinstance(value, (list, str)):
                return error_response("字段 tags 必须是字符串或字符串数组", 422)
            if isinstance(value, list) and not all(isinstance(t, str) for t in value):
                return error_response("字段 tags 数组元素必须是字符串", 422)
        elif key == "links":
            if not isinstance(value, list):
                return error_response("字段 links 必须是数组", 422)
            if not all(isinstance(link, dict) for link in value):
                return error_response("字段 links 数组元素必须是对象", 422)
    doc = _service.store.update_doc(_user(request), doc_id, allowed)
    if not doc:
        return error_response("文档不存在", 404)
    return success_response(data=doc, message="已保存")


@personal_router.get("/docs/{doc_id}/versions")
@handle_api_errors
async def list_doc_versions(request: Request, doc_id: str, limit: int = Query(100, ge=1, le=500)):
    user_id = _user(request)
    if not _service.store.get_doc(user_id, doc_id):
        return error_response("文档不存在", 404)
    versions = _service.store.list_versions(user_id, doc_id, limit)
    return success_response(data={"versions": versions, "count": len(versions)})


@personal_router.post("/docs/{doc_id}/versions/{version_id}/restore")
@handle_api_errors
async def restore_doc_version(request: Request, doc_id: str, version_id: str):
    doc = _service.store.restore_version(_user(request), doc_id, version_id)
    if not doc:
        return error_response("文档或历史版本不存在", 404)
    return success_response(data=doc, message="历史版本已恢复")


@personal_router.delete("/nodes/{node_id}")
@handle_api_errors
async def delete_node(request: Request, node_id: str):
    if not await asyncio.to_thread(_service.store.delete_node, _user(request), node_id):
        return error_response("节点不存在", 404)
    return success_response(message="已删除")


@personal_router.post("/nodes/{node_id}/move")
@handle_api_errors
async def move_node(request: Request, node_id: str):
    data = await _json_object_body(request)
    if data is None:
        return error_response("请求体必须是合法 JSON 对象", 422)
    try:
        sort_order = (
            int(data["sort_order"]) if data.get("sort_order") is not None else None
        )
    except (TypeError, ValueError):
        return error_response("sort_order 必须是整数", 422)
    try:
        ok = await asyncio.to_thread(
            _service.store.move_node,
            _user(request),
            node_id,
            str(data.get("parent_id") or ""),
            sort_order,
        )
    except ValueError as exc:
        return error_response(str(exc), 400)
    if not ok:
        return error_response("节点不存在", 404)
    return success_response(message="已移动")


@personal_router.get("/search")
@handle_api_errors
async def search_docs(
    request: Request,
    q: str = Query(""),
    space_id: str = Query(""),
    tag: str = Query(""),
    limit: int = Query(50, ge=1, le=200),
    model_context: bool = Query(False),
):
    owner = _user(request)
    if model_context:
        if not q.strip():
            return success_response(data={"items": [], "count": 0})
        if q.startswith(("bundle:lookup:", "bundle:overview:")):
            _, mode, question = q.split(":", 2)
            result = await asyncio.to_thread(
                retrieve_personal_bundle, _service.store, owner, question, mode=mode,
                space_id=space_id, exclude_document=policy_import_filter(owner),
            )
            return success_response(data=redact_sensitive_data(result))
        if q.startswith(("read:", "outline:")):
            result = await asyncio.to_thread(
                read_personal_reference, _service.store, owner, q, space_id=space_id,
                exclude_document=policy_import_filter(owner),
            )
            return success_response(data=redact_sensitive_data(result))
        contexts, status = await asyncio.to_thread(
            retrieve_personal_contexts, _service.store, owner, q, space_id=space_id,
            limit=max(1, min(int(limit), 10)), exclude_document=policy_import_filter(owner),
        )
        return success_response(data=redact_sensitive_data({
            "items": contexts, "count": len(contexts), "retrieval": status,
        }))
    docs = _service.store.search(owner, q, space_id=space_id, tag=tag, limit=limit)
    return success_response(data={"items": [_preview(d) for d in docs], "count": len(docs)})


@personal_router.get("/semantic-index")
@handle_api_errors
async def personal_semantic_status(request: Request, kind: str = Query("embedding"),
                                   approved_only: bool = Query(False)):
    require_human_principal(request)
    owner = _user(request)
    if kind == "understanding":
        result = await asyncio.to_thread(_service.document_understanding, owner, approved_only=approved_only)
        return success_response(data=result)
    if kind != "embedding" or approved_only:
        return error_response("未知索引类型", 422)
    try:
        result = await asyncio.to_thread(lambda: PersonalSemantic(_service.store, owner).status())
    except Exception as exc:
        result = {"status": "error", "coverage_complete": False, "detail": type(exc).__name__}
    issue = await asyncio.to_thread(embedding_configuration_issue, "personal_knowledge")
    if issue:
        result = {**result, "configuration_issue": issue}
    return success_response(data=result)


@personal_router.post("/semantic-index")
@handle_api_errors
async def sync_personal_semantic(request: Request, batch_size: int = Query(128, ge=1, le=128),
                                 kind: str = Query("embedding"), approved_only: bool = Query(False)):
    require_human_principal(request)
    owner = _user(request)
    if kind == "understanding":
        result = await asyncio.to_thread(_service.document_understanding, owner, approved_only=approved_only,
                                         sync=True, batch_size=min(batch_size, 4))
        return success_response(data=result)
    if kind != "embedding" or approved_only:
        return error_response("未知索引类型", 422)
    try:
        result = await asyncio.to_thread(
            lambda: PersonalSemantic(_service.store, owner).sync(batch_size=batch_size))
    except Exception:
        return error_response("知识空间语义索引未完成，请检查本地模型配置", 502)
    return success_response(data=result)


@personal_router.get("/tags")
@handle_api_errors
async def list_tags(request: Request):
    return success_response(data={"tags": _service.store.list_tags(_user(request))})


@personal_router.post("/docs/{doc_id}/attachments")
@handle_api_errors
async def upload_attachment(request: Request, doc_id: str, file: UploadFile | None = File(None)):
    if not file or not file.filename:
        return error_response("未提供文件", 400)
    user_id = _user(request)
    async with _stage_upload(file, user_id) as (tmp_path, safe_name):
        attachment = _service.store.add_attachment(
            user_id,
            doc_id,
            source_path=str(tmp_path),
            original_name=safe_name,
            mime=file.content_type or "",
        )
    return success_response(data=attachment)


@personal_router.get("/docs/{doc_id}/attachments/{attachment_id}/download")
@handle_api_errors
async def download_attachment(request: Request, doc_id: str, attachment_id: str):
    user_id = _user(request)
    doc = _service.store.get_doc(user_id, doc_id)
    attachment = next(
        (
            item
            for item in (doc or {}).get("attachments") or []
            if item.get("attachment_id") == attachment_id
        ),
        None,
    )
    if not attachment:
        return error_response("附件不存在", 404)
    path = Path(str(attachment.get("path") or "")).resolve()
    root = (Path(ATTACHMENT_DIR) / user_id / doc_id).resolve()
    if not path.is_file() or not path.is_relative_to(root):
        return error_response("附件文件不存在", 404)
    return FileResponse(
        path,
        filename=str(attachment.get("original_name") or path.name),
        media_type=str(attachment.get("mime") or "application/octet-stream"),
    )


@personal_router.post("/upload")
@handle_api_errors
async def upload_doc_file(
    request: Request,
    file: UploadFile | None = File(None),
    space_id: str = Form("gms"),
    parent_id: str = Form(""),
    tags: str = Form(""),
):
    if not file or not file.filename:
        return error_response("未提供文件", 400)
    user_id = _user(request)
    policy_import = is_policy_import(tags)
    model_catalog_hash = ''
    if policy_import:
        require_elevated_admin(request)
        if Path(file.filename).suffix.lower() not in IMPORT_SUFFIXES:
            return error_response('授权规范导入仅支持 PDF、HTML', 422)
        model_catalog_hash = model_catalog_fingerprint()
        if not model_catalog_hash:
            return error_response('当前模型目录无法验证', 422)
    limit = MAX_IMPORT_BYTES if policy_import else MAX_UPLOAD_SIZE
    async with _stage_upload(file, user_id, limit=limit) as (tmp_path, safe_name):
        doc = await asyncio.to_thread(
            _service.create_doc_from_file,
            user_id,
            space_id=_space_id(user_id, space_id),
            parent_id=parent_id,
            file_path=str(tmp_path),
            filename=safe_name,
            tags=tags,
            policy_import=policy_import,
        )
    if doc.get("error"):
        return error_response(doc["error"], 400)
    if policy_import:
        try:
            await asyncio.to_thread(approve_policy_import, user_id, doc, model_catalog_hash=model_catalog_hash)
        except (OSError, sqlite3.Error, ValueError):
            return error_response("文档已保存，但模型授权未生效", 409, data={"doc_id": doc["doc_id"]})
    return success_response(data=doc, message="文件已入库")


@personal_router.post("/ask")
@handle_api_errors
async def ask_knowledge(request: Request):
    data = await _json_object_body(request)
    if data is None:
        return error_response("请求体必须是合法 JSON 对象", 422)
    try:
        limit = int(data.get("limit") or 8)
    except (TypeError, ValueError):
        return error_response("limit 必须是整数", 422)
    include_imports = data.get("include_authorized_imports") is True
    if include_imports:
        require_human_principal(request)
    result = await asyncio.to_thread(
        _service.ask,
        _user(request),
        str(data.get("question") or ""),
        space_id=str(data.get("space_id") or ""),
        limit=limit,
        include_external=data.get("include_external") is True,
        include_authorized_imports=include_imports,
    )
    return success_response(data=result)


router.include_router(personal_router)
