from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import logging
import os
import re
import sqlite3
import time
import uuid
from functools import partial
from io import BytesIO
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote
from zipfile import BadZipFile

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, Response

from features.auth import require_elevated_admin, require_human_principal, require_human_principal_when_auth_required
from foundation.ai import model_catalog_fingerprint
from foundation.config.paths import ensure_owner_dir, require_owner_id
from foundation.documents import DocumentParseError, document_api_error
from foundation.observability.evidence_delivery import (
    PinnedEvidence,
    discard_pinned_evidence,
    pinned_evidence_handoff,
    pinned_evidence_response,
)
from foundation.retrieval import embedding_configuration_issue
from foundation.security.redaction import redact_sensitive_data
from foundation.storage.files import (
    EvidenceDigestMismatchError,
    EvidenceFileChangedError,
    evidence_byte_page,
    open_regular_file,
)
from foundation.task_runtime.tasks import run_owned_thread
from foundation.transfer.uploads import save_upload_to_path
from foundation.web.error_model import ApiError
from foundation.web.errors import handle_api_errors
from foundation.web.responses import error_response, request_cancellation, success_response

from .evidence_bundle import retrieve_personal_bundle
from .markdown_bundle import bundle_assets, read_bundle_asset
from .pdf_evidence import pdf_assets, read_pdf_asset
from .personal_semantic import PersonalSemantic, _revision, read_personal_reference, retrieve_personal_contexts
from .policy_imports import (
    IMPORT_SUFFIXES,
    MAX_IMPORT_BYTES,
    approve_policy_import,
    is_policy_import,
    policy_import_filter,
)
from .service import KnowledgeService
from .sharing import private_owner, public_reader, readable_scopes, resource_owner, storage_scope, with_access
from .storage import (
    ATTACHMENT_DIR,
    POLICY_IMPORT_SOURCE,
    PUBLIC_KNOWLEDGE_OWNER,
    PUBLIC_KNOWLEDGE_SPACE,
    ImportedDocumentReadOnlyError,
    file_sha256,
)
from .upload_progress import (
    decode_upload,
    finish_upload,
    reconcile_interrupted_imports,
    report_upload,
    track_upload,
    upload_status,
)


router = APIRouter(prefix="/api/knowledge")
page_router = APIRouter()
_service = KnowledgeService()
logger = logging.getLogger(__name__)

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
    tmp_dir = ensure_owner_dir(Path(ATTACHMENT_DIR) / "_tmp" / require_owner_id(user_id))
    safe_name = os.path.basename(file.filename or "")
    if safe_name in {"", ".", ".."}:
        safe_name = "upload"
    tmp_path = tmp_dir / f"{uuid.uuid4().hex[:12]}_{safe_name}"
    try:
        try:
            await save_upload_to_path(file, str(tmp_path), limit)
        except ValueError as exc:
            if limit == MAX_IMPORT_BYTES:
                raise ApiError.payload_too_large("授权规范文件超过 12 MB") from exc
            raise
        yield tmp_path, safe_name
    finally:
        with contextlib.suppress(Exception):
            tmp_path.unlink()


# 暂存文件只服务一次请求；超过冷却期仍存在的只能是进程在清理前退出
# （崩溃、被杀）留下的遗留文件。
STAGED_UPLOAD_COOLDOWN_SECONDS = 6 * 3600


def reconcile_registry_tasks() -> list[str]:
    """Close every non-terminal durable task record left by the previous process."""
    return reconcile_interrupted_imports(_service.store)
_STAGED_UPLOAD_NAME = re.compile(r"[0-9a-f]{12}_.+")


def purge_staged_uploads(
    *, max_age_seconds: float = STAGED_UPLOAD_COOLDOWN_SECONDS, now: float | None = None,
) -> list[str]:
    """删除超过冷却期的暂存上传文件，返回已删除路径。

    只处理 _stage_upload 自己命名的文件；_tmp 下的其他内容一律不碰。
    单个文件删除失败只记日志，不中断其余清理。
    """
    root = Path(ATTACHMENT_DIR) / "_tmp"
    moment = time.time() if now is None else now
    removed: list[str] = []
    try:
        user_dirs = list(root.iterdir())
    except OSError:
        return removed
    for user_dir in user_dirs:
        if not user_dir.is_dir():
            continue
        try:
            entries = list(user_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink() or not entry.is_file() or not _STAGED_UPLOAD_NAME.fullmatch(entry.name):
                    continue
                if moment - entry.stat().st_mtime < max_age_seconds:
                    continue
                entry.unlink()
                removed.append(str(entry))
            except OSError:
                logger.debug("Staged upload purge skipped %s", entry, exc_info=True)
        with contextlib.suppress(OSError):
            user_dir.rmdir()
    return removed


def _user(request: Request) -> str:
    # Knowledge is account-owned data.  Agent token IDs are intentionally
    # rotated, so using the actor/client ID here silently partitions one
    # account's documents on every token rotation.
    return private_owner(request)


def _space_id(user_id: str, requested: str = "") -> str:
    requested = str(requested or "").strip()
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
    owner = _user(request)
    # Keep the shared library pinned independently of the initial selection.
    # Account role, not temporary elevation, determines the preferred library.
    user = public_reader(request)
    private = [with_access(row, request, owner) for row in _service.store.list_spaces(owner)]
    shared = [with_access(row, request, PUBLIC_KNOWLEDGE_OWNER)
              for row in _service.store.list_spaces(PUBLIC_KNOWLEDGE_OWNER)] if user else []
    spaces = shared + private
    preferred = spaces if user and user.role == "admin" else private + shared
    return success_response(data={"spaces": spaces,
                                  "default_space_id": preferred[0]["space_id"] if preferred else ""})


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


@personal_router.delete("/spaces/{space_id}")
@handle_api_errors
async def delete_space(request: Request, space_id: str):
    owner = _user(request)
    shared = space_id == PUBLIC_KNOWLEDGE_SPACE
    if shared:
        owner, _ = storage_scope(_service.store, request, space_id, write=True)
    # Exact private IDs only: never resolve a legacy alias or create a default space on DELETE.
    if not await asyncio.to_thread(_service.store.delete_space, owner, space_id):
        return error_response("知识库不存在", 404)
    return success_response(message="公共知识库已清空" if shared else "知识库已删除")


@personal_router.get("/tree")
@handle_api_errors
async def get_tree(request: Request, space_id: str = Query("")):
    user_id, resolved = storage_scope(_service.store, request, space_id, default=True)
    return success_response(data={"nodes": _service.store.list_tree(user_id, resolved) if resolved else []})


@personal_router.post("/folders")
@handle_api_errors
async def create_folder(request: Request):
    data = await _json_object_body(request)
    if data is None:
        return error_response("请求体必须是合法 JSON 对象", 422)
    title = str(data.get("title") or "").strip()
    if not title:
        return error_response("目录名称不能为空", 400)
    user_id, resolved = storage_scope(_service.store, request, data.get("space_id"), write=True, default=True)
    try:
        node = await asyncio.to_thread(_service.store.create_folder, user_id,
                                       resolved,
                                       title, str(data.get("parent_id") or ""))
    except ValueError as exc:
        return error_response(str(exc), 400)
    return success_response(data=node)


@personal_router.post("/docs")
@handle_api_errors
async def create_doc(request: Request):
    data = await _json_object_body(request)
    if data is None:
        return error_response("请求体必须是合法 JSON 对象", 422)
    user_id, resolved = storage_scope(_service.store, request, data.get("space_id"), write=True, default=True)
    content = str(data.get("content_md") or data.get("content") or "")
    try:
        links = _validated_links(data)
    except ValueError as exc:
        return error_response(str(exc), 400)
    if str(data.get("source") or "") == POLICY_IMPORT_SOURCE or is_policy_import(data.get("tags")):
        return error_response("授权规范必须通过授权导入入口", 403)
    note = await asyncio.to_thread(
        _service.create_doc_from_text,
        user_id,
        space_id=resolved,
        parent_id=str(data.get("parent_id") or ""),
        title=str(data.get("title") or ""),
        content=content,
        tags=data.get("tags"),
        links=links,
        source=str(data.get("source") or "manual"),
    )
    if note.get("error"):
        return error_response(note["error"], 400)
    return success_response(data=with_access(note, request, user_id), message="文档已创建")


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
    docs = []
    for owner, resolved in readable_scopes(_service.store, request, space_id):
        docs.extend(with_access(_preview(row), request, owner) for row in _service.store.list_docs(
            owner, space_id=resolved, parent_id=parent_id if parent_id else None,
            tag=tag, favorite=favorite, limit=limit))
    docs = docs[:limit]
    return success_response(data={"docs": docs, "count": len(docs)})


def _attachment_path(user_id: str, doc_id: str, attachment: dict) -> Path | None:
    del user_id
    path = Path(str(attachment.get("path") or "")).resolve()
    return path if path.is_file() and _service.store.is_doc_attachment_path(doc_id, path) else None


def _bundle_document(user_id: str, doc_id: str, document: dict) -> dict:
    suffix = Path(document.get("source_file") or "").suffix.lower()
    if suffix == ".pdf":
        artifact = _service.store.get_document_artifact(user_id, doc_id, version_id=document.get("version_id"),
                                                   expected_markdown=document.get("content_md"))
        return {**document, "bundle_assets": pdf_assets(artifact),
                "pdf_bookmarks": (artifact or {}).get("bookmarks", [])}
    if suffix != ".zip":
        return document
    attachment_id = document.get("original_attachment_id")
    if not attachment_id or not document.get("original_sha256"):
        return document
    attachment = _service.store.get_attachment(user_id, doc_id, attachment_id)
    path = _attachment_path(user_id, doc_id, attachment) if attachment else None
    if not path:
        return document
    try:
        return {**document, "bundle_assets": bundle_assets(path)}
    except (OSError, ValueError, BadZipFile):
        return {**document, "bundle_assets": []}


def _markdown_page(document: dict, offset: int, limit: int) -> dict:
    content = (document.get("content_md") or "").encode("utf-8")
    checksum = hashlib.sha256(content).hexdigest()
    return evidence_byte_page(BytesIO(content), offset=offset, limit=limit, sha256=checksum)


def _markdown_revision(document: dict) -> str:
    digest = hashlib.sha256((document.get("content_md") or "").encode("utf-8")).hexdigest()
    return f"md-sha256:{digest}"


@personal_router.get("/docs/{doc_id}")
@handle_api_errors
async def get_doc(
    request: Request,
    doc_id: str,
    revision: str = Query(""),
    byte_offset: Annotated[int | None, Query(ge=0)] = None,
    byte_limit: Annotated[int, Query(ge=1, le=262144)] = 65536,
):
    user_id = resource_owner(_service.store, request, doc_id)
    doc = _service.store.get_doc(user_id, doc_id)
    if not doc:
        return error_response("文档不存在", 404)
    if byte_offset is not None:
        revision_of = _markdown_revision if revision.startswith("md-sha256:") else _revision
        cited = doc
        if revision and revision != revision_of(doc):
            cited = await asyncio.to_thread(
                _service.store.find_version, user_id, doc_id, doc["space_id"], revision, revision_of,
            )
        if not cited:
            return ApiError.conflict("引用版本已变化或无可核对的历史版本，请重新查询").to_response()
        page = await asyncio.to_thread(_markdown_page, cited, byte_offset, byte_limit)
        return success_response(data={
            "doc_id": doc_id, "revision": f"md-sha256:{page['sha256']}", "representation": "markdown_utf8", **page,
        })
    current = _revision(doc)
    if revision and revision != current:
        version = _service.store.find_version(user_id, doc_id, doc["space_id"], revision, _revision)
        if not version:
            return error_response("引用版本已变化或无可核对的历史版本，请重新查询", 409)
        current_doc, cited_doc = await asyncio.gather(
            asyncio.to_thread(_bundle_document, user_id, doc_id, doc),
            asyncio.to_thread(_bundle_document, user_id, doc_id, version),
        )
        return success_response(data=with_access({**current_doc, "current_revision": current, "cited_version": cited_doc}, request, user_id))
    current_doc = await asyncio.to_thread(_bundle_document, user_id, doc_id, doc)
    return success_response(data=with_access({**current_doc, "current_revision": current}, request, user_id))


MAX_INLINE_IMAGE_BYTES = 8 * 1024 * 1024
MAX_INLINE_IMAGE_TOTAL = 16 * 1024 * 1024


def _decode_inline_images(images, content):
    if not isinstance(images, list) or len(images) > 32 or not isinstance(content, str):
        raise ValueError("图片附件必须随 Markdown 正文一起保存")
    result, names, total = [], set(), 0
    for item in images:
        if not isinstance(item, dict):
            raise ValueError("无效的图片附件")
        name, encoded = item.get("name"), item.get("data")
        if (not isinstance(name, str) or not re.fullmatch(r"paste-[0-9a-f]{32}\.(?:png|jpg|gif|webp)", name)
                or name in names or name not in content or not isinstance(encoded, str)):
            raise ValueError("无效的图片附件引用")
        if len(encoded) > ((MAX_INLINE_IMAGE_BYTES + 2) // 3) * 4:
            raise ValueError("单张图片不能超过 8 MB")
        try:
            payload = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("图片编码无效") from exc
        total += len(payload)
        mime = _preview_media_type(name, payload[:12], allow_pdf=False)
        if not mime or len(payload) > MAX_INLINE_IMAGE_BYTES or total > MAX_INLINE_IMAGE_TOTAL:
            raise ValueError("图片格式不受支持或超过大小限制")
        names.add(name)
        result.append((name, mime, payload))
    return result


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
            if not (isinstance(value, bool) or (isinstance(value, int) and value in (0, 1))):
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
    try:
        if "inline_images" in data:
            allowed["_inline_images"] = _decode_inline_images(data["inline_images"], allowed.get("content_md"))
        user_id = resource_owner(_service.store, request, doc_id, write=True)
        doc = await asyncio.to_thread(_service.store.update_doc, user_id, doc_id, allowed)
    except ImportedDocumentReadOnlyError as exc:
        return error_response(str(exc), 409)
    except ValueError as exc:
        return error_response(str(exc), 422)
    if not doc:
        return error_response("文档不存在", 404)
    return success_response(data=with_access({**doc, "current_revision": _revision(doc)}, request, user_id), message="已保存")


@personal_router.get("/docs/{doc_id}/versions")
@handle_api_errors
async def list_doc_versions(request: Request, doc_id: str, limit: int = Query(100, ge=1, le=500)):
    user_id = resource_owner(_service.store, request, doc_id)
    if not _service.store.get_doc(user_id, doc_id):
        return error_response("文档不存在", 404)
    versions = _service.store.list_versions(user_id, doc_id, limit)
    return success_response(data={"versions": versions, "count": len(versions)})


@personal_router.get("/docs/{doc_id}/versions/{version_id}")
@handle_api_errors
async def get_doc_version(request: Request, doc_id: str, version_id: str):
    user_id = resource_owner(_service.store, request, doc_id)
    if not _service.store.get_doc(user_id, doc_id):
        return error_response("文档不存在", 404)
    version = _service.store.get_version(user_id, doc_id, version_id)
    if not version:
        return error_response("历史版本不存在", 404)
    version = await asyncio.to_thread(_bundle_document, user_id, doc_id, version)
    return success_response(data={key: value for key, value in version.items() if key != "user_id"})


@personal_router.post("/docs/{doc_id}/versions/{version_id}/restore")
@handle_api_errors
async def restore_doc_version(request: Request, doc_id: str, version_id: str):
    try:
        user_id = resource_owner(_service.store, request, doc_id, write=True)
        doc = _service.store.restore_version(user_id, doc_id, version_id)
    except ImportedDocumentReadOnlyError as exc:
        return error_response(str(exc), 409)
    if not doc:
        return error_response("文档或历史版本不存在", 404)
    return success_response(data=with_access(doc, request, user_id), message="历史版本已恢复")


@personal_router.delete("/nodes/{node_id}")
@handle_api_errors
async def delete_node(request: Request, node_id: str):
    owner = resource_owner(_service.store, request, node_id, node=True, write=True)
    if not await asyncio.to_thread(_service.store.delete_node, owner, node_id):
        return error_response("节点不存在", 404)
    return success_response(message="已删除")


@personal_router.post("/nodes/{node_id}/move")
@handle_api_errors
async def move_node(request: Request, node_id: str):
    data = await _json_object_body(request)
    if data is None:
        return error_response("请求体必须是合法 JSON 对象", 422)
    raw_sort_order = data.get("sort_order")
    if isinstance(raw_sort_order, bool):
        return error_response("sort_order 必须是整数", 422)
    try:
        sort_order = int(raw_sort_order) if raw_sort_order is not None else None
    except (TypeError, ValueError):
        return error_response("sort_order 必须是整数", 422)
    try:
        ok = await asyncio.to_thread(
            _service.store.move_node,
            resource_owner(_service.store, request, node_id, node=True, write=True),
            node_id,
            str(data.get("parent_id") or ""),
            sort_order,
            relative_to=str(data.get("relative_to") or ""),
            position=str(data.get("position") or ""),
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
    scopes = readable_scopes(_service.store, request, space_id)
    if model_context:
        if not q.strip():
            return success_response(data={"items": [], "count": 0})
        if q.startswith(("bundle:lookup:", "bundle:overview:")):
            _, mode, question = q.split(":", 2)
            bundles = await asyncio.gather(*(asyncio.to_thread(
                retrieve_personal_bundle, _service.store, owner, question, mode=mode,
                space_id=resolved, exclude_document=policy_import_filter(owner),
            ) for owner, resolved in scopes))
            matched = [(owner, result) for (owner, _), result in zip(scopes, bundles) if result.get("topic_matched")]
            if len(scopes) == 1:
                return success_response(data=redact_sensitive_data(bundles[0]))
            items = []
            # Interleave independently ranked corpora instead of starving either one.
            groups = [[with_access(row, request, owner) for row in result.get("items", [])]
                      for owner, result in matched]
            for index in range(max((len(group) for group in groups), default=0)):
                items.extend(group[index] for group in groups if index < len(group))
            items = items[:18 if mode == "overview" else 12]
            direct = matched[0][1].get("direct_reference", "") if len(matched) == 1 else ""
            result = {"items": items, "count": len(items), "topic_matched": bool(matched),
                      "direct_reference": direct, "coverage_complete": False,
                      "scope": "authorized_private_and_public",
                      "retrieval": {"sources": [{"visibility": "public" if owner == PUBLIC_KNOWLEDGE_OWNER else "private",
                                                 "status": result.get("retrieval", {})}
                                                for (owner, _), result in zip(scopes, bundles)]}}
            return success_response(data=redact_sensitive_data(result))
        if q.startswith(("read:", "outline:")):
            # A reference never grants authority. Resolve against authorized
            # corpora only, preserving the exact original revision.
            result = {"items": [], "count": 0, "status": "not_found"}
            for owner, resolved in scopes:
                candidate = await asyncio.to_thread(read_personal_reference, _service.store, owner, q,
                                                     space_id=resolved, exclude_document=policy_import_filter(owner))
                if candidate.get("status") != "not_found":
                    result = candidate
                    break
            return success_response(data=redact_sensitive_data(result))
        batches = await asyncio.gather(*(asyncio.to_thread(
            retrieve_personal_contexts, _service.store, owner, q, space_id=resolved,
            limit=max(1, min(int(limit), 10)), exclude_document=policy_import_filter(owner),
        ) for owner, resolved in scopes))
        ranked = []
        for (owner, _), (contexts, _) in zip(scopes, batches):
            ranked.extend((index, with_access(row, request, owner)) for index, row in enumerate(contexts))
        ranked.sort(key=lambda pair: (not pair[1].get("exact_match"), pair[0]))
        contexts = [row for _, row in ranked[:max(1, min(int(limit), 10))]]
        status = batches[0][1] if len(batches) == 1 else {"coverage_complete": False,
            "sources": [status for _, status in batches]}
        return success_response(data=redact_sensitive_data({
            "items": contexts, "count": len(contexts), "retrieval": status,
        }))
    ranked = []
    for owner, resolved in scopes:
        ranked.extend(with_access(_preview(row), request, owner)
                      for row in _service.store.search(owner, q, space_id=resolved, tag=tag, limit=limit))
    ranked.sort(key=lambda row: row.get("rank", 0))
    docs = ranked[:limit]
    return success_response(data={"items": docs, "count": len(docs)})

@personal_router.get("/semantic-index")
@handle_api_errors
async def personal_semantic_status(request: Request, kind: str = Query("embedding"),
                                   approved_only: bool = Query(False)):
    require_human_principal(request)
    space_id = str(request.query_params.get("space_id") or "").strip()
    owner, _ = storage_scope(_service.store, request, space_id, write=False)
    if owner == PUBLIC_KNOWLEDGE_OWNER and approved_only:
        return error_response("公共知识库不包含授权规范导入", 422)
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
    space_id = str(request.query_params.get("space_id") or "").strip()
    owner, _ = storage_scope(_service.store, request, space_id, write=True)
    if owner == PUBLIC_KNOWLEDGE_OWNER and approved_only:
        return error_response("公共知识库不包含授权规范导入", 422)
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
        return ApiError.dependency_unavailable("知识空间语义索引未完成，请检查本地模型配置").to_response()
    return success_response(data=result)


@personal_router.get("/tags")
@handle_api_errors
async def list_tags(request: Request):
    space_id = str(request.query_params.get("space_id") or "").strip()
    scopes = readable_scopes(_service.store, request, space_id)
    counts: dict[str, int] = {}
    for owner, resolved in scopes:
        for row in _service.store.list_tags(owner, space_id=resolved):
            tag = row["tag"]
            counts[tag] = counts.get(tag, 0) + int(row["count"])
    tags = [
        {"tag": tag, "count": count}
        for tag, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ]
    return success_response(data={"tags": tags})


@personal_router.post("/docs/{doc_id}/attachments")
@handle_api_errors
async def upload_attachment(request: Request, doc_id: str, file: UploadFile | None = File(None)):
    if not file or not file.filename:
        return error_response("未提供文件", 400)
    user_id = resource_owner(_service.store, request, doc_id, write=True)
    try:
        async with _stage_upload(file, user_id) as (tmp_path, safe_name):
            attachment = _service.store.add_attachment(
                user_id, doc_id, source_path=str(tmp_path), original_name=safe_name, mime=file.content_type or "",
            )
    except ImportedDocumentReadOnlyError as exc:
        return error_response(str(exc), 409)
    return success_response(data=attachment)


def _preview_media_type(filename: str, magic: bytes, *, allow_pdf: bool = True) -> str:
    suffix = Path(filename).suffix.lower()
    if allow_pdf and suffix == ".pdf" and magic.startswith(b"%PDF-"):
        return "application/pdf"
    if suffix == ".png" and magic.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if suffix in {".jpg", ".jpeg"} and magic.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if suffix == ".gif" and magic.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if suffix == ".webp" and magic.startswith(b"RIFF") and magic[8:12] == b"WEBP":
        return "image/webp"
    return ""


@personal_router.get("/docs/{doc_id}/attachments/{attachment_id}/download")
@handle_api_errors
async def download_attachment(request: Request, doc_id: str, attachment_id: str, preview: bool = Query(False),
                              resource: str = Query(""), pdf_version: str = Query("")):
    user_id = resource_owner(_service.store, request, doc_id)
    attachment = _service.store.get_attachment(user_id, doc_id, attachment_id)
    if not attachment:
        return error_response("附件不存在", 404)
    path = _attachment_path(user_id, doc_id, attachment)
    if not path:
        return error_response("附件文件不存在", 404)
    doc = _service.store.get_doc(user_id, doc_id)
    if not doc:
        return error_response("文档不存在", 404)
    expected = doc.get("original_sha256") if doc.get("original_attachment_id") == attachment_id else ""
    if not expected:
        expected = _service.store.original_digest(user_id, doc_id, attachment_id)
    digest = str(expected or attachment.get("sha256") or "").strip().lower()
    filename = str(attachment.get("original_name") or path.name)
    headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
               "Content-Security-Policy": "sandbox", "Referrer-Policy": "no-referrer"}
    if resource:
        # Derived ZIP/PDF assets keep their existing path: the verified original
        # is read on demand and an asset is served straight from it.
        if digest and await asyncio.to_thread(file_sha256, path) != digest:
            return error_response("附件完整性校验失败", 409)
        suffix = Path(filename).suffix.lower()
        if not expected or suffix not in {".zip", ".pdf"}:
            return error_response("文档资源不存在", 404)
        try:
            if suffix == ".pdf":
                shown = _service.store.get_version(user_id, doc_id, pdf_version) if pdf_version else doc
                if not shown or shown.get("original_attachment_id") != attachment_id:
                    return error_response("文档资源不存在", 404)
                artifact = await asyncio.to_thread(
                    _service.store.get_document_artifact, user_id, doc_id, version_id=pdf_version or None,
                    expected_markdown=shown.get("content_md"))
                payload = read_pdf_asset(artifact, resource)
            else:
                payload = await asyncio.to_thread(read_bundle_asset, path, resource)
        except (OSError, ValueError, KeyError, BadZipFile):
            return error_response("文档资源不存在", 404)
        inline_type = _preview_media_type(resource, payload[:12], allow_pdf=False) if preview else ""
        disposition = "inline" if inline_type else "attachment"
        headers["Content-Disposition"] = disposition + "; filename*=utf-8''" + quote(resource.rsplit("/", 1)[-1], safe="")
        return Response(payload, media_type=inline_type or "application/octet-stream", headers=headers)
    # The original is copied and hashed before the response starts, and the copy
    # must match the digest recorded for it. Only that copy is served, so the
    # ETag and Range/If-Range resume are bound to the delivered bytes.
    pinned = await _pinned_attachment(path, digest)
    inline_type = _pinned_preview_type(pinned, filename) if preview else ""
    return pinned_evidence_response(
        pinned, media_type=inline_type or "application/octet-stream", filename=filename,
        content_disposition_type="inline" if inline_type else "attachment", headers=headers)


async def _pinned_attachment(path: Path, digest: str) -> PinnedEvidence:
    """Pin one authorized attachment; a recorded digest is checked before serving."""
    try:
        return await pinned_evidence_handoff(
            partial(open_regular_file, path), expected_sha256=digest, name=path.name)
    except OSError as exc:
        raise _attachment_delivery_error(exc) from exc


def _attachment_delivery_error(exc: OSError) -> ApiError:
    """Map a failed attachment copy to its typed envelope without host paths.

    A digest that disagrees with the record and a file that changed while it was
    copied are both version conflicts (409): nothing is served, and the caller
    should download again. A missing file is 404 and an unreadable one is a
    dependency failure; neither carries attachment bytes or host paths.
    """
    if isinstance(exc, EvidenceDigestMismatchError):
        return ApiError.conflict("附件完整性校验失败", details=exc.details)
    if isinstance(exc, EvidenceFileChangedError):
        # Not a digest verdict: no expected/actual checksum is reported.
        return ApiError.conflict("附件在读取期间发生变化；请重新下载")
    if isinstance(exc, (FileNotFoundError, NotADirectoryError, IsADirectoryError)):
        return ApiError.not_found("附件文件不存在")
    logger.warning("[DOWNLOAD] 附件不可读: %s", type(exc).__name__)
    return ApiError.dependency_unavailable("附件暂不可读")


def _pinned_preview_type(pinned: PinnedEvidence, filename: str) -> str:
    """Sniff the preview type from the bytes that will be served."""
    try:
        with open(pinned.path, "rb") as stream:
            return _preview_media_type(filename, stream.read(12))
    except BaseException:
        discard_pinned_evidence(pinned.directory)
        raise


@personal_router.get("/upload/progress/{upload_id}")
@handle_api_errors
async def get_upload_progress(request: Request, upload_id: str):
    return success_response(data=upload_status(_user(request), upload_id) or {"phase": "inactive"})


def _record_saved_import(user_id: str, doc: dict) -> bool:
    """Checkpoint a committed document only after its original file reads back.

    The database row and the attachment are different stores. A success
    checkpoint is not written when the file is missing, outside the document
    directory, or does not match the stored digest.
    """
    doc_id = str(doc.get("doc_id") or "")
    saved = _service.store.get_doc(user_id, doc_id) if doc_id else None
    digest = str(saved.get("original_sha256") or "") if saved else ""
    if saved is None or any(
        saved.get(key) != doc.get(key)
        for key in ("original_sha256", "content_md", "updated_at")
    ):
        return False
    if not _service.store.original_verified(user_id, doc_id, digest):
        return False
    report_upload("finalizing", 95, result={
        "document_owner_id": user_id,
        "doc_id": doc_id,
        "original_sha256": digest,
        "markdown_sha256": hashlib.sha256(str(saved.get("content_md") or "").encode("utf-8")).hexdigest(),
        "updated_at": str(saved.get("updated_at") or ""),
        "import_status": str(doc.get("import_status") or "updated"),
    })
    return True


def _refuse_unverified_import():
    """Terminal failure for an import whose artifact did not read back."""
    finish_upload("failed")
    return ApiError.dependency_unavailable("导入产物未能回读校验，导入任务未完成").to_response()


@personal_router.post("/docs/{doc_id}/versions/upload")
@handle_api_errors
async def upload_doc_version(request: Request, doc_id: str, file: UploadFile | None = File(None)):
    principal = require_human_principal(request)
    user_id = resource_owner(_service.store, request, doc_id, write=True)
    current = _service.store.get_doc(user_id, doc_id)
    if not current:
        return error_response("文档不存在", 404)
    if not current["read_only"]:
        return error_response("仅导入文档支持上传新版本", 409)
    if not file or not file.filename:
        return error_response("未提供文件", 400)
    policy_import = current["source"] == POLICY_IMPORT_SOURCE or is_policy_import(current.get("tags"))
    catalog = ""
    if policy_import:
        require_elevated_admin(request)
        if Path(file.filename).suffix.lower() not in IMPORT_SUFFIXES:
            return error_response("授权规范导入仅支持 PDF、HTML", 422)
        catalog = model_catalog_fingerprint()
        if not catalog:
            return error_response("当前模型目录无法验证", 422)
    try:
        with track_upload(_user(request), request.headers.get("X-GMS-Upload-ID"), actor_id=principal.actor_id):
            async with _stage_upload(file, user_id, limit=MAX_IMPORT_BYTES if policy_import else MAX_UPLOAD_SIZE) as (path, name):
                doc = await decode_upload(request, _service.replace_doc_from_file, user_id, doc_id,
                                              file_path=str(path), filename=name, policy_import=policy_import)
            if not doc:
                return error_response("文档不存在", 404)
            if not _record_saved_import(user_id, doc):
                return _refuse_unverified_import()
            if policy_import:
                try:
                    await run_owned_thread(approve_policy_import, user_id, doc, model_catalog_hash=catalog, store=_service.store)
                except (OSError, sqlite3.Error, ValueError):
                    if not _service.store.original_verified(
                        user_id, str(doc.get("doc_id") or ""), str(doc.get("original_sha256") or ""),
                    ):
                        return _refuse_unverified_import()
                    finish_upload("partial")
                    return error_response("新版本已保存，但模型授权未生效", 409, data={"doc_id": doc_id})
            if not _service.store.original_verified(
                user_id, str(doc.get("doc_id") or ""), str(doc.get("original_sha256") or ""),
            ):
                return _refuse_unverified_import()
            if not finish_upload("completed"):
                return error_response(
                    "文档已保存，但导入任务状态未确认，请核对文档后再操作",
                    503, data={"doc_id": doc["doc_id"]},
                )
            return success_response(data=with_access(doc, request, user_id), message="文档版本已更新")
    except DocumentParseError as exc:
        raise document_api_error(exc) from exc
    except ImportedDocumentReadOnlyError as exc:
        return error_response(str(exc), 409)


@personal_router.post("/upload")
@handle_api_errors
async def upload_doc_file(
    request: Request,
    file: UploadFile | None = File(None),
    space_id: str = Form(""),
    parent_id: str = Form(""),
    tags: str = Form(""),
):
    if not file or not file.filename:
        return error_response("未提供文件", 400)
    principal = require_human_principal(request)
    user_id, resolved = storage_scope(_service.store, request, space_id, write=True, default=True)
    policy_import = is_policy_import(tags)
    if user_id == PUBLIC_KNOWLEDGE_OWNER and policy_import:
        return error_response("授权规范不得导入公共知识库", 403)
    model_catalog_hash = ''
    if policy_import:
        require_elevated_admin(request)
        if Path(file.filename).suffix.lower() not in IMPORT_SUFFIXES:
            return error_response('授权规范导入仅支持 PDF、HTML', 422)
        model_catalog_hash = model_catalog_fingerprint()
        if not model_catalog_hash:
            return error_response('当前模型目录无法验证', 422)
    limit = MAX_IMPORT_BYTES if policy_import else MAX_UPLOAD_SIZE
    try:
        with track_upload(_user(request), request.headers.get("X-GMS-Upload-ID"), actor_id=principal.actor_id):
            async with _stage_upload(file, user_id, limit=limit) as (tmp_path, safe_name):
                doc = await decode_upload(
                    request,
                    _service.create_doc_from_file,
                    user_id,
                    space_id=resolved,
                    parent_id=parent_id,
                    file_path=str(tmp_path),
                    filename=safe_name,
                    tags=tags,
                    policy_import=policy_import,
                )
            if not _record_saved_import(user_id, doc):
                return _refuse_unverified_import()
            if policy_import and doc.get("import_status") != "existing_version":
                try:
                    await run_owned_thread(approve_policy_import, user_id, doc, model_catalog_hash=model_catalog_hash, store=_service.store)
                except (OSError, sqlite3.Error, ValueError):
                    if not _service.store.original_verified(
                        user_id, str(doc.get("doc_id") or ""), str(doc.get("original_sha256") or ""),
                    ):
                        return _refuse_unverified_import()
                    finish_upload("partial")
                    return error_response("文档已保存，但模型授权未生效", 409, data={"doc_id": doc["doc_id"]})
            message = {"duplicate": "文件已存在，未重复导入",
                       "existing_version": "文件已存在于历史版本，未重复导入"}.get(doc.get("import_status"), "文件已入库")
            if not _service.store.original_verified(
                user_id, str(doc.get("doc_id") or ""), str(doc.get("original_sha256") or ""),
            ):
                return _refuse_unverified_import()
            if not finish_upload("completed"):
                return error_response(
                    "文档已保存，但导入任务状态未确认，请核对文档后再操作",
                    503, data={"doc_id": doc["doc_id"]},
                )
            return success_response(data=with_access(doc, request, user_id), message=message)
    except DocumentParseError as exc:
        raise document_api_error(exc) from exc


@personal_router.post("/ask")
@handle_api_errors
async def ask_knowledge(request: Request):
    data = await _json_object_body(request)
    if data is None:
        return error_response("请求体必须是合法 JSON 对象", 422)
    raw_limit = data.get("limit")
    if isinstance(raw_limit, bool):
        return error_response("limit 必须是整数", 422)
    try:
        limit = max(1, min(int(8 if raw_limit is None else raw_limit), 20))
    except (TypeError, ValueError):
        return error_response("limit 必须是整数", 422)
    include_imports = data.get("include_authorized_imports") is True
    if include_imports:
        require_human_principal(request)
    requested = str(data.get("space_id") or "")
    owner, resolved = storage_scope(_service.store, request, requested)
    reader = public_reader(request)
    # Retrieval answering can call a local model: stop it when the caller leaves.
    async with request_cancellation(request) as stop:
        result = await run_owned_thread(
            _service.ask,
            owner,
            str(data.get("question") or ""),
            space_id=resolved,
            include_public=not requested and bool(reader),
            limit=limit,
            include_external=data.get("include_external") is True,
            include_authorized_imports=include_imports and owner != PUBLIC_KNOWLEDGE_OWNER,
            allow_partner_external=bool(reader and reader.role == "admin"),
            stop=stop,
        )
    return success_response(data=result)


router.include_router(personal_router)
