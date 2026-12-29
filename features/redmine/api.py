"""RedmineAgent APIs and page."""

from __future__ import annotations

import asyncio
import copy
import logging
import os
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse

from features.auth import (
    require_authenticated_user,
    require_human_principal_when_auth_required,
)
from features.email import (
    MAX_BODY_CHARS,
    MAX_SUBJECT_CHARS,
    build_smtp_payload,
    enforce_send_rate_limit,
    mask_smtp_config,
    resolve_email_config,
    save_owner_smtp_config,
    send_email,
)
from features.redmine.analysis.reporting import IssueReporting
from features.redmine.config import config_manager
from features.redmine.dashboard import (
    MAX_CACHE_TTL_SECONDS,
    add_department_profile,
    add_project_profile,
    denormalize_redmine_dashboard_config,
    issue_url_text,
    with_department_profiles_from_users,
)
from features.redmine.history_search import search_issue_history as _search_issue_history_service
from features.redmine.owner_services import (
    _USER_REDMINE_SERVICE_LOCK,
    _USER_REDMINE_SERVICES,
    get_redmine_service_for_owner,
)
from features.redmine.page import page_router
from features.redmine.repository import (
    RedmineAgentDB,
    display_names_from_mapping,
    find_user_mapping_for_names,
    load_redmine_user_map_for_owner,
)
from features.redmine.scheduler import get_scheduler_config
from features.redmine.service import RedmineService
from features.redmine.utils import attachment_content_disposition, sanitize_attachment_filename
from features.users import owner_id_from_request
from foundation.config import settings
from foundation.storage.cache import TTLCache
from foundation.web.error_model import ApiError, record_internal_error
from foundation.web.responses import error_response


logger = logging.getLogger(__name__)


__all__ = ["page_router", "router"]

router = APIRouter(prefix="/api/redmine-agent")

# Same caches are shared by many user / parameter combinations (keys carry the
# requesting user id and the query parameters). The bound only defends against
# unbounded key growth (name is free text) within the TTL window.
_TTL_CACHE_MAX_ENTRIES = 256
_DEPARTMENT_OVERDUE_CACHE: TTLCache[tuple, dict[str, Any]] = TTLCache(MAX_CACHE_TTL_SECONDS, max_entries=_TTL_CACHE_MAX_ENTRIES)
_WORKLOAD_STATS_CACHE: TTLCache[tuple, dict[str, Any]] = TTLCache(MAX_CACHE_TTL_SECONDS, max_entries=_TTL_CACHE_MAX_ENTRIES)
_PROJECT_STATS_CACHE: TTLCache[tuple, dict[str, Any]] = TTLCache(MAX_CACHE_TTL_SECONDS, max_entries=_TTL_CACHE_MAX_ENTRIES)


def get_redmine_service_for_request(request: Request) -> RedmineService:
    return get_redmine_service_for_owner(_owner_id_from_request(request))


def get_redmine_config_for_request(request: Request):
    return config_manager.for_owner(_owner_id_from_request(request))


def _owner_id_from_request(request: Request) -> str:
    return owner_id_from_request(request)


def _load_user_map_for_request(request: Request) -> list[dict[str, Any]]:
    return load_redmine_user_map_for_owner(_owner_id_from_request(request))


def get_redmine_dashboard_config_for_request(request: Request) -> dict[str, Any]:
    manager = get_redmine_config_for_request(request)
    return with_department_profiles_from_users(
        manager.get_redmine_dashboard_config(),
        _load_user_map_for_request(request),
    )


def _public_dashboard_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """读回表面遮蔽 SMTP 凭据：统一委托 features.email.mask_smtp_config。"""
    email = cfg.get("email") if isinstance(cfg, dict) else None
    if not isinstance(email, dict):
        return cfg
    return {**cfg, "email": mask_smtp_config(email)}


def _get_redmine_stats_config(request: Request | None = None) -> dict[str, Any]:
    """Read redmine_stats config (stale_days, window_days, cache_ttl) with defaults."""
    manager = get_redmine_config_for_request(request) if request is not None else config_manager
    return manager.get_redmine_stats_config()


def _clear_stats_caches(owner_id: str | None = None) -> None:
    if owner_id is None:
        _DEPARTMENT_OVERDUE_CACHE.clear()
        _WORKLOAD_STATS_CACHE.clear()
        _PROJECT_STATS_CACHE.clear()
        return

    def _matches_owner(key: Any) -> bool:
        return isinstance(key, tuple) and bool(key) and key[0] == owner_id

    _DEPARTMENT_OVERDUE_CACHE.invalidate_where(_matches_owner)
    _WORKLOAD_STATS_CACHE.invalidate_where(_matches_owner)
    _PROJECT_STATS_CACHE.invalidate_where(_matches_owner)


def _clear_historical_trend_cache(owner_key: str | None = None) -> None:
    """清除历史趋势长期缓存（缓存所有权在 client 模块，委托其统一入口）。"""
    from features.redmine.client import clear_historical_trend_cache

    clear_historical_trend_cache(owner_key=owner_key)


def _trend_cache_owner_key_for_manager(manager) -> str | None:
    """Compute the RedmineClient cache partition key for an owner's config manager."""
    from features.redmine.client import trend_cache_owner_key

    try:
        cfg = manager.load_config() or {}
        base_url = manager.get_redmine_base_url(cfg)
        auth = cfg.get("redmine_auth") or cfg.get("redmine") or {}
        return trend_cache_owner_key(
            base_url=str(base_url or ""),
            username=str(auth.get("username") or ""),
            password=str(auth.get("password") or ""),
            api_key=str(auth.get("api_key") or ""),
        )
    except Exception:
        return None


def _get_redmine_base_url(request: Request | None = None) -> str:
    manager = get_redmine_config_for_request(request) if request is not None else config_manager
    return manager.get_redmine_base_url()




def _department_ids_from_body(body: dict[str, Any]) -> list[str]:
    raw = body.get("department_ids")
    if raw is None:
        raw = [body.get("department_id") or ""]
    if not isinstance(raw, list):
        raw = [raw]
    return [str(item or "").strip() for item in raw if str(item or "").strip() and str(item or "").strip() != "all"]


def _department_from_profiles(
    profile_ids: list[str],
    request: Request | None = None,
) -> dict[str, str]:
    if not profile_ids:
        return {}
    manager = get_redmine_config_for_request(request) if request is not None else config_manager
    dashboard = manager.get_redmine_dashboard_config()
    for profile in dashboard.get("profiles") or []:
        if profile.get("id") == profile_ids[0]:
            return {
                "department_id": str(profile.get("id") or ""),
                "department": str(profile.get("name") or ""),
            }
    return {"department_id": profile_ids[0], "department": ""}


async def _load_stats(cache, cache_key, ttl, refresh, load):
    result = await cache.get_or_load_async(
        cache_key, load, refresh=refresh, max_age_seconds=ttl, ttl_seconds=ttl,
        cache_if=lambda result: isinstance(result, dict) and result.get("success"),
        on_hit=lambda result: {**result, "data": {**result["data"], "cache_hit": True}},
    )
    return copy.deepcopy(result) if isinstance(result, dict) else result


async def start_redmine_agent_run(request: Request, hours: int = 24, max_issues: int = 20, mode: str = "manual") -> dict:
    service = get_redmine_service_for_request(request)
    return await service.start_run(
        hours=hours,
        max_issues=max_issues,
        mode=mode,
    )


async def start_redmine_agent_sync(
    request: Request,
    max_analyze: int = 20,
    assignee_id: int | None = None,
    assignee_name: str = "",
) -> dict:
    service = get_redmine_service_for_request(request)
    return await service.start_sync(
        max_analyze=max_analyze,
        assignee_id=assignee_id,
        assignee_name=assignee_name,
    )


def _clear_user_redmine_service(owner_id: str) -> None:
    with _USER_REDMINE_SERVICE_LOCK:
        service = _USER_REDMINE_SERVICES.pop(owner_id, None)
    if service is not None:
        try:
            service.task.cancel()
        except Exception:
            pass


@router.post("/runs")
async def create_run(
    request: Request,
    hours: int = Query(48, ge=1, le=168),
    max_issues: int = Query(20, ge=1, le=100),
):
    return await start_redmine_agent_run(request, hours=hours, max_issues=max_issues, mode="manual")


@router.post("/sync")
async def create_sync(
    request: Request,
    max_analyze: int = Query(20, ge=0, le=200),
    assignee_id: int | None = Query(None, ge=1),
    assignee_name: str = Query(""),
):
    return await start_redmine_agent_sync(
        request,
        max_analyze=max_analyze,
        assignee_id=assignee_id,
        assignee_name=assignee_name,
    )


@router.post("/reset")
async def reset_redmine_data(request: Request):
    require_human_principal_when_auth_required(request)
    owner_id = _owner_id_from_request(request)
    _clear_user_redmine_service(owner_id)
    service = get_redmine_service_for_request(request)
    return await service.reset_data()


@router.get("/status")
async def get_status(request: Request):
    service = get_redmine_service_for_request(request)
    return {"success": True, "data": service.status()}


@router.get("/runs")
async def list_runs(request: Request, limit: int = Query(20, ge=1, le=100)):
    service = get_redmine_service_for_request(request)
    return {"success": True, "data": {"items": service.repository.list_runs(limit)}}


@router.get("/runs/{run_id}")
async def get_run(run_id: str, request: Request):
    service = get_redmine_service_for_request(request)
    run = service.repository.get_run(run_id)
    if not run:
        return error_response("run not found", status_code=404)
    return {"success": True, "data": {"run": run, "issues": service.repository.list_run_issues(run_id)}}


def _enrich_issue_for_display(
    service: RedmineService,
    issue: dict[str, Any],
    facts_by_id: dict[int, dict[str, Any]] | None = None,
    base_url: str = "",
) -> dict[str, Any]:
    """Merge read-time evidence fallbacks with approved internal knowledge.

    Raw Redmine rows remain untouched. Display fields prefer existing analyzed
    values, then case facts from the knowledge DB, then evidence-only fallbacks.

    When *facts_by_id* is supplied (a pre-fetched ``issue_id -> fact`` map, e.g.
    from a single batched ``get_case_facts_for_issue_ids`` call), the per-row
    knowledge-DB lookup is skipped — use this on list endpoints to avoid N+1.

    *base_url* must be the owner-level Redmine base URL（来自请求对应的配置
    manager），多 owner 部署下不能用全局配置拼附件链接。
    """
    ai = issue.get("ai_json") or {}
    enriched = IssueReporting.enrich_issue_display_fields({
        **issue,
        "title": issue.get("subject") or ai.get("title", ""),
        "problem_description": issue.get("problem_description") or IssueReporting.extract_description(issue),
        "error_info": issue.get("error_info") or IssueReporting.extract_error_from_failures(issue.get("failures_json", [])),
        "error_analysis": issue.get("error_analysis") or ai.get("root_cause_guess", ""),
        "solution": issue.get("solution") or ai.get("solution", ""),
        "patch_direction": issue.get("patch_direction") or ai.get("patch_direction", ""),
    })
    try:
        if facts_by_id is not None:
            fact = facts_by_id.get(int(issue.get("issue_id") or 0)) or {}
        else:
            fact = service.knowledge.get_case_fact(int(issue.get("issue_id") or 0)) or {}
    except Exception:
        fact = {}
    if fact:
        raw_analysis = issue.get("error_analysis") or ai.get("root_cause_guess", "")
        raw_solution = issue.get("solution") or ai.get("solution", "")
        if not IssueReporting.meaningful_field(raw_analysis) and fact.get("root_cause"):
            enriched["error_analysis"] = fact["root_cause"]
        if not IssueReporting.meaningful_field(raw_solution) and fact.get("solution"):
            enriched["solution"] = fact["solution"]
        if fact.get("verification"):
            current = str(enriched.get("solution") or "")
            if fact["verification"] not in current:
                enriched["solution"] = (current.rstrip() + "\n\n验证方式: " + fact["verification"]).strip()
        enriched["knowledge_case_fact"] = {
            "issue_id": fact.get("issue_id"),
            "module": fact.get("module") or "",
            "error_signature": fact.get("error_signature") or "",
            "confidence": fact.get("confidence") or 0,
            "source_quality": fact.get("source_quality") or "",
        }
    enriched["attachment_links"] = _attachment_links_for_issue(enriched, base_url)
    if not str(enriched.get("doc_content") or "").strip():
        enriched["doc_content"] = _build_display_document(enriched)
    return enriched


def _attachment_links_for_issue(issue: dict[str, Any], base_url: str = "") -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    issue_id = int(issue.get("issue_id") or 0)
    for att in issue.get("attachments_json") or []:
        if not isinstance(att, dict):
            continue
        filename = str(att.get("filename") or "").strip()
        if not filename:
            continue
        attachment_id = str(att.get("attachment_id") or att.get("id") or "").strip()
        url = str(att.get("content_url") or "").strip()
        if not url and attachment_id:
            url = f"{base_url}/attachments/download/{attachment_id}/"
        if not url and issue_id:
            url = f"{base_url}/issues/{issue_id}#attachments"
        items.append({
            "attachment_id": attachment_id,
            "filename": filename,
            "content_type": att.get("content_type") or "",
            "filesize": att.get("filesize") or 0,
            "status": att.get("status") or "metadata",
            "url": url,
        })
    return items


def _build_display_document(issue: dict[str, Any]) -> str:
    def section(title: str, body: Any) -> str:
        text = str(body or "").strip()
        return f"## {title}\n{text or '-'}"

    attachments = issue.get("attachment_links") or []
    attachment_text = "\n".join(
        f"- [{a.get('filename')}]({a.get('url')})"
        for a in attachments
        if a.get("filename") and a.get("url")
    )
    return "\n\n".join([
        f"# Redmine #{issue.get('issue_id')} - {issue.get('subject') or ''}".strip(),
        section("问题描述", issue.get("problem_description") or issue.get("description")),
        section("报错信息", issue.get("error_info")),
        section("报错分析", issue.get("error_analysis")),
        section("解决方案", issue.get("solution")),
        section("附件链接", attachment_text),
    ])


@router.get("/issues/{issue_id}")
async def get_issue(issue_id: int, request: Request):
    service = get_redmine_service_for_request(request)
    issue = service.repository.get_issue(issue_id)
    if not issue:
        return error_response("issue not found", status_code=404)
    enriched = _enrich_issue_for_display(service, issue, base_url=_get_redmine_base_url(request))
    return {"success": True, "data": enriched}


@router.get("/issues/{issue_id}/document")
async def get_issue_document(issue_id: int, request: Request):
    service = get_redmine_service_for_request(request)
    issue = service.repository.get_issue(issue_id)
    if not issue:
        return error_response("issue not found", status_code=404)
    enriched = _enrich_issue_for_display(service, issue, base_url=_get_redmine_base_url(request))
    return {"success": True, "doc_content": enriched.get("doc_content") or ""}


@router.get("/issues/{issue_id}/attachments/{attachment_id}/download")
async def download_issue_attachment(issue_id: int, attachment_id: int, request: Request):
    """Proxy-download a Redmine attachment via per-user credentials.

    Same-origin (no page navigation / cross-origin redirect): the browser
    downloads the file directly. The operator's Redmine credentials are used
    server-side, so private attachments work without a Redmine login prompt.
    """
    import tempfile

    service = get_redmine_service_for_request(request)
    issue = service.repository.get_issue(issue_id) or {}
    att_meta = None
    for att in issue.get("attachments_json") or []:
        if not isinstance(att, dict):
            continue
        if str(att.get("attachment_id") or att.get("id") or "") == str(attachment_id):
            att_meta = att
            break
    filename = str((att_meta or {}).get("filename") or f"attachment_{attachment_id}").strip()
    safe_filename = sanitize_attachment_filename(filename, f"attachment_{attachment_id}")
    content_url = str((att_meta or {}).get("content_url") or "").strip()

    client = service.agent._make_client()
    with tempfile.NamedTemporaryFile(delete=False, suffix=f"_{safe_filename}") as tmp_path:
        tmp_name = tmp_path.name
    try:
        await client.download_attachment(str(attachment_id), tmp_name, content_url)
    except Exception:
        message = record_internal_error(
            logger, "下载 Redmine 附件", "download_attachment failed"
        )
        # 下载失败即清理临时文件，否则 delete=False 的落盘文件会永久泄漏。
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        return error_response(message, status_code=502)
    finally:
        await client.close()

    def _stream_and_cleanup():
        try:
            with open(tmp_name, "rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            try:
                import os as _os

                _os.remove(tmp_name)
            except Exception:
                pass

    return StreamingResponse(
        _stream_and_cleanup(),
        media_type="application/octet-stream",
        headers={"Content-Disposition": attachment_content_disposition(filename)},
    )


@router.get("/issues")
async def list_issues(
    request: Request,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    status: str = Query(""),
    priority: str = Query(""),
    category: str = Query(""),
    search: str = Query(""),
    sort: str = Query("updated_on"),
    order: str = Query("desc"),
):
    service = get_redmine_service_for_request(request)
    # 个人工单列表仅返回当前登录用户的数据。身份一个都解析不出来时
    # 必须空页：空 assignee 列表在查询里等于不加过滤，会返回全部快照。
    owner_names = await resolve_owner_names(request)
    if not owner_names:
        return {"success": True, "data": {"items": [], "total": 0, "limit": limit, "offset": offset}}
    raw_issues = service.repository.list_all_issues(limit=limit, offset=offset, status=status, priority=priority, category=category, search=search, sort=sort, order=order, assignee_names=owner_names)
    # 批量读取案例事实用于界面补充。
    facts_by_id = service.knowledge.get_case_facts_for_issue_ids(
        [int(i.get("issue_id") or 0) for i in raw_issues]
    ) if raw_issues else {}
    base_url = _get_redmine_base_url(request)
    issues = [_enrich_issue_for_display(service, issue, facts_by_id, base_url=base_url) for issue in raw_issues]
    total = service.repository.count_issues(status=status, priority=priority, category=category, search=search, assignee_names=owner_names)
    return {"success": True, "data": {"items": issues, "total": total, "limit": limit, "offset": offset}}


@router.get("/issues/search")
async def search_issues(request: Request, q: str = Query(..., min_length=1), limit: int = Query(10, ge=1, le=50)):
    service = get_redmine_service_for_request(request)
    return {"success": True, "data": {"items": service.repository.search_issues(q, limit)}}


@router.get("/history/search")
async def search_issue_history(
    request: Request,
    q: str = Query(..., min_length=1, max_length=256),
    limit: int = Query(8, ge=1, le=20),
    exclude_issue_id: int = Query(0, ge=0),
    resolved_only: bool = Query(False),
):
    """跨工单历史检索（agent 只读）：同题/类似问题与可参考修复。

    本地归档库 + Redmine 站内主题搜索合并，逻辑见 history_search 服务。
    """
    from features.auth import require_agent_scope

    require = require_agent_scope("redmine.read")
    require(request)
    service = get_redmine_service_for_request(request)
    data = await _search_issue_history_service(service, q, limit=limit,
                                               exclude_issue_id=exclude_issue_id,
                                               resolved_only=resolved_only)
    return {"success": True, "data": data}


@router.get("/statistics")
async def get_statistics(request: Request):
    service = get_redmine_service_for_request(request)
    service._mark_stale_runs_once()
    return {"success": True, "data": service.repository.get_issue_statistics()}


async def resolve_owner_names(request: Request | None = None, service: RedmineService | None = None) -> list[str]:
    if request is None:
        raise ValueError("authenticated request is required")
    selected_service = service or get_redmine_service_for_request(request)
    names: list[str] = []
    client = None
    try:
        client = selected_service.agent._make_client()
        user = await client.get_current_user()
        first = str(getattr(user, "firstname", "") or "").strip()
        last = str(getattr(user, "lastname", "") or "").strip()
        login = str(getattr(user, "login", "") or "").strip()
        mail = str(getattr(user, "mail", "") or getattr(user, "email", "") or "").strip()
        display_name = f"{last} {first}".strip() or f"{first} {last}".strip()
        names.extend([
            display_name,
            mail or login,
        ])
    except Exception:
        pass
    finally:
        if client is not None:
            try:
                await client.close()
            except Exception:
                pass

    config: dict[str, Any] = {}
    user_map: list[dict[str, Any]] = []
    try:
        config = get_redmine_config_for_request(request).load_config()
        user_map = load_redmine_user_map_for_owner(
            _owner_id_from_request(request)
        )
    except Exception:
        pass

    # 方案 2：overlay「自我绑定」优先——显式指定「我是谁」时不依赖
    # 名字模糊匹配（重名/邮箱变动都不会绑错人）。
    try:
        from .org_chart import get_self_binding

        bound = get_self_binding(_owner_id_from_request(request))
    except Exception:
        bound = None
    if bound:
        names.extend(display_names_from_mapping(bound))

    configured_user = str(
        ((config.get("redmine_auth") or {}).get("username"))
        or ((config.get("redmine") or {}).get("username"))
        or ""
    ).strip()
    if configured_user:
        names.append(configured_user)

    mapped = find_user_mapping_for_names(user_map, names) if user_map and names else None
    if mapped:
        names.extend(display_names_from_mapping(mapped))

    return list(dict.fromkeys(name for name in names if name))


def _empty_user_stats(user: dict[str, Any], error: str = "") -> dict[str, Any]:
    return {
        "id": user.get("id"),
        "name": user.get("name") or "",
        "aliases": user.get("aliases") or [],
        "total_owned": 0,
        "open_count": 0,
        "closed_count": 0,
        "scanned_open_count": 0,
        "waiting_my_reply": 0,
        "no_reply_3_days": 0,
        "max_unreplied_days": 0,
        "overdue_issues": [],
        "detail_source": "local_db",
        **({"error": error} if error else {}),
    }


@router.get("/users")
async def list_stat_users(request: Request):
    users = [
        {
            "id": item.get("id"),
            "name": item.get("name") or "",
            "aliases": item.get("aliases") or [],
            "email": item.get("email") or "",
            "department_id": item.get("department_id") or "",
            "department": item.get("department") or "",
        }
        for item in _load_user_map_for_request(request)
    ]
    current_names = await resolve_owner_names(request)
    current_name = ""
    if current_names:
        # 使用用户映射中的准确姓名作为默认选项。
        mapped = find_user_mapping_for_names(_load_user_map_for_request(request), current_names)
        if mapped:
            current_name = mapped.get("name") or ""
        else:
            # Not in user_map: insert a synthetic entry so it remains selectable.
            users.insert(0, {"id": "me", "name": current_names[0], "aliases": current_names[1:]})
            current_name = current_names[0]
    return {"success": True, "data": {"items": users, "current_name": current_name}}


@router.post("/dashboard/profiles")
async def create_dashboard_profile(request: Request):
    require_human_principal_when_auth_required(request)
    body = await request.json()
    name = str(body.get("name") or "").strip()
    profile_id = str(body.get("id") or "").strip()
    manager = get_redmine_config_for_request(request)
    try:
        dashboard_cfg = add_department_profile(manager.get_redmine_dashboard_config(), name, profile_id)
    except ValueError as exc:
        return error_response(str(exc), status_code=400)
    if not manager.save_redmine_dashboard_config(denormalize_redmine_dashboard_config(dashboard_cfg)):
        return error_response("failed to save dashboard profile", status_code=503)
    _clear_stats_caches(_owner_id_from_request(request))
    return {"success": True, "data": {
        "dashboard": _public_dashboard_config(dashboard_cfg),
        "profile": dashboard_cfg["profiles"][-1],
    }}


@router.post("/dashboard/projects")
async def create_project_profile(request: Request):
    require_human_principal_when_auth_required(request)
    body = await request.json()
    name = str(body.get("name") or "").strip()
    project_id = str(body.get("project_id") or "").strip()
    profile_id = str(body.get("id") or "").strip()
    manager = get_redmine_config_for_request(request)
    try:
        dashboard_cfg = add_project_profile(manager.get_redmine_dashboard_config(), name, project_id, profile_id)
    except ValueError as exc:
        return error_response(str(exc), status_code=400)
    if not manager.save_redmine_dashboard_config(denormalize_redmine_dashboard_config(dashboard_cfg)):
        return error_response("failed to save project profile", status_code=503)
    _clear_stats_caches(_owner_id_from_request(request))
    return {"success": True, "data": {
        "dashboard": _public_dashboard_config(dashboard_cfg),
        "profile": dashboard_cfg["project_profiles"][-1],
    }}


def _effective_stale_days(request: Request) -> int:
    """当前 owner 生效的未回复阈值（天），用于提醒文案拼具体数字。"""
    try:
        config = get_redmine_config_for_request(request).load_config()
        value = int((config.get("redmine_stats") or {}).get("stale_days") or 0)
        return value if value > 0 else 0
    except Exception:
        return 0


@router.post("/reminders/email")
async def send_department_reminder_email(request: Request):
    principal = require_authenticated_user(request)
    if not principal.has_permission("email.send"):
        return error_response(
            "没有发送邮件的权限 (email.send)",
            status_code=403,
        )
    enforce_send_rate_limit(principal.username)
    body = await request.json()
    user_id = str(body.get("user_id") or "").strip()
    issue_ids = [str(item or "").strip() for item in body.get("issue_ids") or [] if str(item or "").strip()]
    if not user_id:
        return error_response("user_id is required", status_code=400)
    if not issue_ids:
        return error_response("issue_ids are required", status_code=400)
    target_user = next(
        (item for item in _load_user_map_for_request(request) if str(item.get("id") or "").strip() == user_id),
        None,
    )
    if not target_user:
        return error_response("user not found", status_code=404)
    to_addr = str(target_user.get("email") or "").strip()
    if not to_addr:
        return error_response("user email is not configured", status_code=400)

    try:
        stale_days = int(body.get("stale_days") or _effective_stale_days(request) or 3)
    except (TypeError, ValueError):
        return error_response("stale_days 必须是整数", status_code=400)
    stale_days = max(1, min(30, stale_days))
    base_url = _get_redmine_base_url(request)
    issues = [{"issue_id": issue_id} for issue_id in issue_ids]
    url_text = issue_url_text(issues, base_url)
    subject = " ".join(
        (
            str(body.get("subject") or "").strip()
            or f"Redmine 超{stale_days}天未回复提醒 - {target_user.get('name') or user_id}"
        ).split()
    )
    intro = (
        str(body.get("intro") or "").strip()
        or f"以下 Redmine 问题已超过 {stale_days} 天未回复，请及时处理："
    )
    body_text = intro + "\n\n" + url_text
    if len(subject) > MAX_SUBJECT_CHARS:
        return error_response(
            f"主题过长(最多 {MAX_SUBJECT_CHARS} 字符)", status_code=400
        )
    if len(body_text) > MAX_BODY_CHARS:
        raise ApiError.payload_too_large(f"正文过大(最多 {MAX_BODY_CHARS} 字符)")
    manager = get_redmine_config_for_request(request)
    ref_id = ",".join(issue_ids[:20])
    try:
        result = await asyncio.to_thread(
            _send_reminder_email,
            to_addr,
            subject,
            body_text,
            manager,
            owner_id=principal.resource_owner_id,
            username=principal.username,
            ref_id=ref_id,
        )
    except Exception:
        message = record_internal_error(
            logger, "发送提醒邮件", "_send_reminder_email failed"
        )
        return ApiError.internal(message).to_response()
    if not result.get("sent"):
        return error_response(result.get("error", "邮件发送失败"), status_code=503, data=result)
    return {"success": True, "data": {"to": to_addr, "subject": subject, "body": body_text, **result}}


@router.post("/issues/{issue_id}/fetch")
async def fetch_and_analyze_issue(issue_id: int, request: Request):
    """Fetch a single issue from Redmine and analyze it."""
    service = get_redmine_service_for_request(request)
    return await service.fetch_and_analyze_issue(issue_id)


@router.post("/issues/{issue_id}/metadata")
async def refresh_issue_metadata(issue_id: int, request: Request):
    """Refresh Redmine issue metadata, journals, and attachment links only."""
    service = get_redmine_service_for_request(request)
    return await service.refresh_issue_metadata(issue_id)


@router.get("/reports/latest")
async def get_latest_report(request: Request):
    service = get_redmine_service_for_request(request)
    run = service.repository.get_latest_run()
    if not run:
        return error_response("no completed runs", status_code=404)
    return {"success": True, "data": {"run": run, "issues": service.repository.list_run_issues(run.get("run_id", ""))}}


@router.get("/config")
async def get_config(request: Request):
    from features.auth import require_role

    require_role("admin")(request)
    return {"success": True, "data": get_scheduler_config()}


@router.get("/config/stats")
async def get_stats_config(request: Request):
    """Read redmine_stats config for the settings UI — single config load.

    stats_cfg is per-user (same source the POST writes to), so a saved
    stale_days is read back correctly. Dashboard/gerrit remain the shared
    organizational view.
    """
    manager = get_redmine_config_for_request(request)
    config = manager.load_config()
    stats_cfg = manager.get_redmine_stats_config()
    dashboard_cfg = get_redmine_dashboard_config_for_request(request)
    gerrit_cfg = manager.get_gerrit_dashboard_config()
    if gerrit_cfg.get("rest_password"):
        gerrit_cfg = {**gerrit_cfg, "rest_password": "***"}
    email_cfg = resolve_email_config(manager)
    dashboard_public = _public_dashboard_config(dashboard_cfg)
    if email_cfg:
        dashboard_public = {**dashboard_public, "email": mask_smtp_config(email_cfg)}
    return {"success": True, "data": {
        **stats_cfg,
        "dashboard": dashboard_public,
        "gerrit_dashboard": gerrit_cfg,
        "redmine": {"base_url": manager.get_redmine_base_url(config)},
        "email_mode": "smtp" if email_cfg.get("smtp_host") else "smtp_unconfigured",
    }}


@router.post("/config/stats")
async def update_stats_config(request: Request):
    """Update redmine_stats config from the settings UI."""
    require_human_principal_when_auth_required(request)
    body = await request.json()
    manager = get_redmine_config_for_request(request)
    config = manager.load_config()
    stats = config.get("redmine_stats") or {}
    freshness_changed = False
    new_freshness = None
    try:
        if "stale_days" in body:
            stats["stale_days"] = max(1, min(30, int(body["stale_days"])))
        if "window_days" in body:
            stats["window_days"] = max(0, min(365, int(body["window_days"])))
        if "cache_ttl" in body:
            stats["cache_ttl"] = max(0, min(3600, int(body["cache_ttl"])))
        if "freshness_days" in body:
            new_freshness = max(1, min(3650, int(body["freshness_days"])))
    except (TypeError, ValueError, OverflowError):
        return error_response("统计配置包含非法数字", status_code=400)
    if new_freshness is not None:
        if stats.get("freshness_days") != new_freshness:
            freshness_changed = True
        stats["freshness_days"] = new_freshness
    if "chart_date_ranges" in body and isinstance(body.get("chart_date_ranges"), dict):
        current_ranges = dict(stats.get("chart_date_ranges") or {})
        for key, value in body.get("chart_date_ranges", {}).items():
            clean_key = str(key or "").strip()
            if not clean_key:
                continue
            if isinstance(value, dict):
                start = str(value.get("start") or "").strip()
                end = str(value.get("end") or "").strip()
                if start or end:
                    current_ranges[clean_key] = {
                        **({"start": start} if start else {}),
                        **({"end": end} if end else {}),
                    }
                    continue
            current_ranges.pop(clean_key, None)
        stats["chart_date_ranges"] = current_ranges
    if "base_url" in body:
        try:
            if not manager.save_redmine_base_url(str(body.get("base_url") or "")):
                return error_response("保存 Redmine 地址失败", status_code=503)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
    if not manager.save_redmine_stats_config(stats):
        return error_response("failed to save stats config", status_code=503)
    _clear_stats_caches(_owner_id_from_request(request))
    if freshness_changed:
        # 数据新鲜度边界变化后仅重建当前 owner 的缓存分桶。
        _clear_historical_trend_cache(_trend_cache_owner_key_for_manager(manager))
    return {"success": True, "data": manager.get_redmine_stats_config()}


@router.post("/config/email")
async def update_email_config(request: Request):
    """Update per-owner SMTP email config (delegated to features.email.config)."""
    # Writes converge onto canonical top-level ``smtp``; legacy ``redmine_dashboard.email`` remains read-only fallback.
    require_human_principal_when_auth_required(request)
    body = await request.json()
    manager = get_redmine_config_for_request(request)
    owner_runtime = manager.get_runtime_config() or {}
    existing: dict[str, Any] = {
        **((owner_runtime.get("redmine_dashboard") or {}).get("email") or {}),
        **(owner_runtime.get("smtp") or {}),
    }

    raw_port = body.get("smtp_port", None) if "smtp_port" in body else None
    if raw_port == "":
        raw_port = 465
    if "use_ssl" in body and body.get("use_ssl") is not None:
        use_ssl: bool | None = bool(body.get("use_ssl"))
    else:
        effective_port = raw_port if raw_port is not None else existing.get("smtp_port", 465)
        try:
            use_ssl = int(effective_port) == 465
        except (TypeError, ValueError):
            use_ssl = None

    try:
        email = build_smtp_payload(
            existing,
            smtp_host=body.get("smtp_host") if "smtp_host" in body else None,
            smtp_port=raw_port,
            username=body.get("username") if "username" in body else None,
            from_addr=body.get("from_addr") if "from_addr" in body else None,
            sender_name=body.get("sender_name") if "sender_name" in body else None,
            password=body.get("password") if "password" in body else None,
            use_ssl=use_ssl,
        )
    except ValueError as exc:
        return error_response(str(exc), status_code=400)

    if not save_owner_smtp_config(manager, email):
        return error_response("failed to save email config", status_code=503)
    public_email = mask_smtp_config(email, include_empty_password=True)
    return {"success": True, "data": {"email": public_email, "email_mode": "smtp" if email.get("smtp_host") else "unconfigured"}}


def _send_reminder_email(
    to_addr: str,
    subject: str,
    body: str,
    manager=None,
    *,
    owner_id: str = "",
    username: str = "",
    ref_id: str = "",
) -> dict[str, Any]:
    """发送部门提醒邮件。

    SMTP 发送逻辑（含 163 企业邮兼容、SSL/TLS 判定、认证错误兜底）已统一到
    :func:`features.email.send_email`，这里补齐 ``redmine_reminder`` 通道与
    owner/ref 归因，同时保持对外返回结构 ``{"sent", "mode", "error"}`` 不变。
    """
    selected_manager = manager or config_manager
    result = send_email(
        to_addr,
        subject,
        body,
        manager=selected_manager,
        channel="redmine_reminder",
        owner_id=owner_id,
        username=username,
        ref_type="redmine_issue",
        ref_id=ref_id,
    )
    # 仅保留对外约定的字段（sent/mode/error），丢弃 send_email 附加的明细
    return {"sent": result["sent"], "mode": result["mode"], "error": result.get("error")}
