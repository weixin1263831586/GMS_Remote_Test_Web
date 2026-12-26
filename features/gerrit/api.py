"""Gerrit dashboard HTTP API and page."""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, Response

from features.auth import (
    browser_session_page,
    require_elevated_admin,
    require_human_principal_when_auth_required,
)
from features.gerrit.config import (
    MAX_CACHE_TTL_SECONDS,
    add_gerrit_department_profile,
    add_gerrit_personal_profile,
    assign_owner_to_gerrit_department,
    config_manager,
    filter_gerrit_changes_by_created_date,
    remove_owner_from_gerrit_department,
    select_gerrit_department_profile,
    select_gerrit_personal_profile,
    summarize_gerrit_changes,
    summarize_gerrit_department_results,
    sync_gerrit_members_from_redmine_users,
)
from features.gerrit.service import (
    GerritSourceError,
    _effective_history_limit,
    _extract_query_limit,
    _owners_for_department_profile,
    _select_profile,
    compare_patchset_source,
    query_gerrit_dual_mode,
    resolve_gerrit_target,
    resolve_patchset_source,
)
from features.redmine import load_redmine_user_map_for_owner
from features.users import owner_id_from_request
from foundation.net.outbound import UnsafeOutboundURL
from foundation.observability.timestamps import utc_iso
from foundation.proc.processes import start_async_process, terminate_process_tree
from foundation.storage.cache import TTLCache
from foundation.web.browser_assets import business_asset_response
from foundation.web.error_model import ApiError
from foundation.web.responses import error_response


router = APIRouter(prefix="/api/gerrit-dashboard")
page_router = APIRouter()
logger = logging.getLogger(__name__)
# Keys carry the requesting user id and the query parameters. Each reader
# applies its own ``cache_ttl`` on read (_get_cache), so one instance whose
# upper bound is the largest configurable TTL serves every dashboard config.
_STATS_CACHE_MAX_ENTRIES = 256
_STATS_CACHE: TTLCache[tuple, dict[str, Any]] = TTLCache(
    MAX_CACHE_TTL_SECONDS, max_entries=_STATS_CACHE_MAX_ENTRIES,
)


def _request_user_id(request: Request) -> str:
    return owner_id_from_request(request)


def _invalidate_user_stats_cache(user_id: str) -> None:
    """Invalidate only the requesting user's Gerrit dashboard cache entries."""
    _STATS_CACHE.invalidate_where(
        lambda key: isinstance(key, tuple) and bool(key) and key[0] == user_id
    )


def _config_for_request(request: Request):
    # Gerrit 看板配置统一读写 configs/config_runtime.json。
    return config_manager.for_owner(_request_user_id(request))


def _redmine_users_for_request(request: Request) -> list[dict[str, Any]]:
    # 部门成员邮箱→中文名映射读登录用户的 user_map（与 Redmine 看板一致）。
    return load_redmine_user_map_for_owner(_request_user_id(request))


def _dashboard_config_for_request(request: Request) -> dict[str, Any]:
    cfg = _config_for_request(request).get_gerrit_dashboard_config()
    return sync_gerrit_members_from_redmine_users(
        cfg,
        _redmine_users_for_request(request),
    )


def _name_by_email(request: Request) -> dict[str, str]:
    """邮箱→中文姓名映射：redmine_user_map → personal_profiles.name（后者不覆盖前者）。

    统一供部门成员解析/统计展示等所有需要 owner 邮箱→中文姓名 的场景调用，
    避免各调用点重复 reach 配置与 redmine_user_map。
    """
    cfg = _dashboard_config_for_request(request)
    name_by_email: dict[str, str] = {}
    try:
        for entry in _redmine_users_for_request(request):
            email = str(entry.get("email") or "").strip().lower()
            name = str(entry.get("name") or "").strip()
            if email and name:
                name_by_email[email] = name
    except Exception as exc:
        # Redmine 用户表拉取失败时退回 personal_profiles 拼名。该映射
        # 驱动部门统计的中文姓名展示，静默会表现成"整页显示邮箱前缀"。
        logger.debug(
            "redmine user list unavailable for email->name mapping; "
            "falling back to personal profiles",
            exc_info=exc,
        )
    for p in cfg.get("personal_profiles") or []:
        email = str(p.get("owner") or "").strip().lower()
        name = str(p.get("name") or "").strip()
        if email and name and email not in name_by_email:
            name_by_email[email] = name
    return name_by_email


def _display_name(owner_text: str, name_by_email: dict[str, str]) -> str:
    """owner 邮箱 → 中文姓名，回退邮箱前缀，再回退原文/占位。"""
    key = str(owner_text or "").strip().lower()
    return name_by_email.get(key) or str(owner_text or "").split("@")[0] or owner_text or "-"


def list_department_members(request: Request, profile_id: str = "") -> list[dict[str, str]]:
    """部门 profile 的成员列表 [{owner(邮箱), name(中文姓名)}]。

    邮箱→中文姓名优先级：redmine_user_map → personal_profiles.name → 邮箱前缀。
    供部门周报等跨模块消费者调用，避免各自 reach 进 gerrit 的内部配置/解析细节。
    """
    cfg = _dashboard_config_for_request(request)
    profile = select_gerrit_department_profile(cfg, profile_id)
    owners = _owners_for_department_profile(cfg, profile)
    name_by_email = _name_by_email(request)

    members: list[dict[str, str]] = []
    for owner_text in owners:
        members.append({"owner": owner_text, "name": _display_name(owner_text, name_by_email)})
    return members


@router.get("/config")
async def get_gerrit_dashboard_config(request: Request):
    manager = _config_for_request(request)
    return {"success": True, "data": _public_config(_dashboard_config_for_request(request), manager=manager)}


@router.post("/config")
async def update_gerrit_dashboard_config(request: Request):
    body = await request.json()
    manager = _config_for_request(request)
    current = manager.get_gerrit_dashboard_config()
    for field in ("ssh_identity_file", "rest_ca_cert"):
        if field in body and str(body.get(field) or "").strip() != str(current.get(field) or "").strip():
            require_elevated_admin(request)
    updates: dict[str, Any] = {}
    for key in ("base_url", "rest_username", "ssh_host", "ssh_user", "default_owner", "rest_ca_cert"):
        if key in body:
            updates[key] = str(body.get(key) or "").strip()
    if "rest_password" in body:
        password = str(body.get("rest_password") or "").strip()
        if password and password != "***":
            updates["rest_password"] = password
        else:
            updates["rest_password"] = current.get("rest_password") or ""
    if "rest_verify_ssl" in body:
        updates["rest_verify_ssl"] = bool(body.get("rest_verify_ssl"))
    if "ssh_port" in body:
        try:
            updates["ssh_port"] = int(body.get("ssh_port") or 29418)
        except (TypeError, ValueError):
            updates["ssh_port"] = 29418
    if "ssh_identity_file" in body:
        updates["ssh_identity_file"] = str(body.get("ssh_identity_file") or "").strip()
    if "cache_ttl" in body:
        try:
            updates["cache_ttl"] = int(body.get("cache_ttl") or 600)
        except (TypeError, ValueError):
            updates["cache_ttl"] = 600
    if "department_defaults" in body and isinstance(body.get("department_defaults"), dict):
        updates["department_defaults"] = body["department_defaults"]
    if "department_profiles" in body and isinstance(body.get("department_profiles"), list):
        updates["department_profiles"] = body["department_profiles"]
    if "personal_profiles" in body and isinstance(body.get("personal_profiles"), list):
        updates["personal_profiles"] = body["personal_profiles"]
    if "chart_date_ranges" in body and isinstance(body.get("chart_date_ranges"), dict):
        updates["chart_date_ranges"] = body["chart_date_ranges"]
    merged = {**current, **updates}
    if not manager.save_gerrit_dashboard_config(merged):
        return ApiError.dependency_unavailable("failed to save Gerrit dashboard config").to_response()
    _invalidate_user_stats_cache(_request_user_id(request))
    return {"success": True, "data": _public_config(_dashboard_config_for_request(request), manager=manager)}


@router.post("/personal-profiles")
async def create_gerrit_personal_profile(request: Request):
    require_human_principal_when_auth_required(request)
    body = await request.json()
    name = str(body.get("name") or "").strip()
    owner = str(body.get("owner") or "").strip()
    profile_id = str(body.get("id") or "").strip()
    department_id = str(body.get("department_id") or "").strip()
    department_name = str(body.get("department") or "").strip()
    manager = _config_for_request(request)
    current_cfg = manager.get_gerrit_dashboard_config()
    if department_id:
        current_cfg = _ensure_gerrit_department_profile(current_cfg, department_id, department_name or department_id)
    try:
        dashboard_cfg = add_gerrit_personal_profile(
            current_cfg,
            name,
            owner,
            profile_id,
            department_id=department_id,
        )
    except ValueError as exc:
        return error_response(str(exc), status_code=400)
    if not manager.save_gerrit_dashboard_config(dashboard_cfg):
        return ApiError.dependency_unavailable("failed to save Gerrit personal profile").to_response()
    _invalidate_user_stats_cache(_request_user_id(request))
    return {"success": True, "data": {"dashboard": _public_config(dashboard_cfg, manager=manager), "profile": dashboard_cfg["personal_profiles"][-1]}}


@router.post("/department-profiles")
async def create_gerrit_department_profile(request: Request):
    require_human_principal_when_auth_required(request)
    body = await request.json()
    name = str(body.get("name") or "").strip()
    profile_id = str(body.get("id") or "").strip()
    raw_owners = body.get("owners") or []
    if isinstance(raw_owners, str):
        raw_owners = [item.strip() for item in raw_owners.replace(";", ",").split(",")]
    manager = _config_for_request(request)
    try:
        dashboard_cfg = add_gerrit_department_profile(
            manager.get_gerrit_dashboard_config(),
            name,
            profile_id,
            owners=raw_owners,
        )
    except ValueError as exc:
        return error_response(str(exc), status_code=400)
    if not manager.save_gerrit_dashboard_config(dashboard_cfg):
        return ApiError.dependency_unavailable("failed to save Gerrit department profile").to_response()
    _invalidate_user_stats_cache(_request_user_id(request))
    return {"success": True, "data": {"dashboard": _public_config(dashboard_cfg, manager=manager), "profile": dashboard_cfg["department_profiles"][-1]}}


@router.post("/department-profiles/{profile_id}/owners")
async def add_gerrit_department_owner(profile_id: str, request: Request):
    require_human_principal_when_auth_required(request)
    body = await request.json()
    owner = str(body.get("owner") or "").strip()
    manager = _config_for_request(request)
    try:
        dashboard_cfg = assign_owner_to_gerrit_department(manager.get_gerrit_dashboard_config(), profile_id, owner)
    except ValueError as exc:
        return error_response(str(exc), status_code=400)
    if not manager.save_gerrit_dashboard_config(dashboard_cfg):
        return ApiError.dependency_unavailable("failed to save Gerrit department owner").to_response()
    _invalidate_user_stats_cache(_request_user_id(request))
    profile = select_gerrit_department_profile(dashboard_cfg, profile_id)
    return {"success": True, "data": {"dashboard": _public_config(dashboard_cfg, manager=manager), "profile": profile}}


@router.delete("/department-profiles/{profile_id}/owners")
async def delete_gerrit_department_owner(profile_id: str, request: Request):
    require_human_principal_when_auth_required(request)
    body = await request.json()
    owner = str(body.get("owner") or "").strip()
    manager = _config_for_request(request)
    try:
        dashboard_cfg = remove_owner_from_gerrit_department(manager.get_gerrit_dashboard_config(), profile_id, owner)
    except ValueError as exc:
        return error_response(str(exc), status_code=400)
    if not manager.save_gerrit_dashboard_config(dashboard_cfg):
        return ApiError.dependency_unavailable("failed to remove Gerrit department owner").to_response()
    _invalidate_user_stats_cache(_request_user_id(request))
    profile = select_gerrit_department_profile(dashboard_cfg, profile_id)
    return {"success": True, "data": {"dashboard": _public_config(dashboard_cfg, manager=manager), "profile": profile}}


@router.post("/sync-redmine-members")
async def sync_gerrit_redmine_members(request: Request):
    require_human_principal_when_auth_required(request)
    manager = _config_for_request(request)
    dashboard_cfg = sync_gerrit_members_from_redmine_users(
        manager.get_gerrit_dashboard_config(),
        _redmine_users_for_request(request),
    )
    if not manager.save_gerrit_dashboard_config(dashboard_cfg):
        return ApiError.dependency_unavailable("failed to sync Redmine members to Gerrit dashboard").to_response()
    _invalidate_user_stats_cache(_request_user_id(request))
    return {"success": True, "data": _public_config(_dashboard_config_for_request(request), manager=manager)}


@router.get("/review-queue")
async def get_review_queue(
    request: Request,
    owner: str = Query(""),
    refresh: bool = Query(False),
):
    """「待我评审」清单：作为 reviewer 仍开放的变更（reviewer:{owner} status:open）。

    与个人统计的「待评审」(owner:me status:open，等我改的) 互补——这里统计等我去评审的。
    返回归一化后的 change 列表，供个人看板像「待评审」一样直接渲染列表（而非跳查询页）。
    """
    from features.gerrit.config import normalize_gerrit_change

    cfg = _dashboard_config_for_request(request)
    owner_text = str(owner or cfg.get("default_owner") or "").strip()
    if not owner_text:
        return {"success": False, "error": "owner is required"}
    cache_key = (_request_user_id(request), "review", owner_text)

    async def load():
        query = f"reviewer:{owner_text} status:open"
        if not cfg.get("base_url") and not cfg.get("ssh_host"):
            return {"success": True, "data": {"count": 0, "items": [], "configured": False, "query": query}}
        result = await query_gerrit_dual_mode(cfg, query, max_changes=cfg["query_limit"])
        raw_items = result.get("items") or []
        items = sorted(
            (normalize_gerrit_change(raw) for raw in raw_items),
            key=lambda c: c.get("updated") or c.get("created") or "",
            reverse=True,
        )
        data = {
            "count": len(items),
            "items": items,
            "owner": owner_text,
            "query": query,
            "source": result.get("source") or "",
            "error": result.get("error") or "",
            "configured": True,
        }
        return {"success": True, "data": {**data, "cache_hit": False}}

    return await _load_stats(cache_key, cfg["cache_ttl"], refresh, load,
                             cache_if=lambda result: not result["data"].get("error") and result["data"]["configured"])


@router.get("/review-queue/count")
async def get_review_queue_count(
    request: Request,
    owner: str = Query(""),
    refresh: bool = Query(False),
):
    """「待我评审」计数（仅计数，便于部门成员表批量展示）。"""
    data = await get_review_queue(request, owner=owner, refresh=refresh)
    if isinstance(data, dict) and data.get("data"):
        slim = {k: v for k, v in data["data"].items() if k != "items"}
        return {"success": True, "data": slim}
    return data


@router.get("/connectivity")
async def check_gerrit_connectivity(request: Request):
    """探测本机（Web 服务所在主机）到 Gerrit 服务器的可达性。

    Gerrit 查询（REST/SSH）本就从本机发起，因此这里直接在本机探测 ICMP/SSH 端口/HTTPS，
    完全复现查询的真实网络路径，用于在看板全 0 时区分「Gerrit 不可达」与「真没数据」。
    """
    cfg = _dashboard_config_for_request(request)
    raw_host = str(cfg.get("ssh_host") or cfg.get("base_url") or "").strip()
    try:
        parsed = urlsplit(raw_host if "://" in raw_host else f"//{raw_host}")
        host = str(parsed.hostname or "").strip()
    except ValueError:
        host = ""
    if not host:
        return {"success": True, "data": {"configured": False, "host": "", "message": "Gerrit 未配置有效的 ssh_host/base_url"}}
    ssh_port = int(cfg.get("ssh_port") or 29418)
    try:
        https_host = f"[{host}]" if ":" in host else host
        target = await asyncio.to_thread(resolve_gerrit_target, f"https://{https_host}/")
        # The nonstandard SSH port also requires an operator-authorized host.
        await asyncio.to_thread(resolve_gerrit_target, f"https://{https_host}:{ssh_port}/")
    except (UnsafeOutboundURL, ValueError):
        return ApiError.forbidden("Gerrit 探测目标未获出站授权，请配置 GMS_GERRIT_ALLOWED_HOSTS").to_response()
    address = target.addresses[0]

    async def _run(cmd: list[str], timeout: float = 8.0) -> tuple[int, str]:
        """Run a command on the web host, returning (exit_code, combined_output)."""
        try:
            proc = await start_async_process(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError:
            return 127, "probe command unavailable"
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            await terminate_process_tree(proc)
            return 124, "timeout"
        text = (stdout.decode("utf-8", errors="ignore") + stderr.decode("utf-8", errors="ignore")).strip()
        return proc.returncode if proc.returncode is not None else 1, text

    ping_code, ping_text = await _run(
        ["ping", "-c", "2", "-W", "2", "--", address]
    )
    ping_ok = ping_code == 0
    latency = ""
    m = re.search(r"= [\d.]+/([\d.]+)/", ping_text)
    if m:
        latency = f"{m.group(1)}ms"

    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(address, ssh_port), timeout=6
        )
        writer.close()
        await writer.wait_closed()
        ssh_port_ok = True
    except (OSError, asyncio.TimeoutError):
        ssh_port_ok = False

    https_host = f"[{host}]" if ":" in host else host
    https_code_raw, https_text = await _run(
        [
            "curl",
            "-sS",
            "--noproxy", "*",
            "--resolve", f"{host}:443:{'[' + address + ']' if ':' in address else address}",
            *(["--cacert", str(cfg["rest_ca_cert"])] if cfg.get("rest_ca_cert") else []),
            "-o",
            "/dev/null",
            "-w",
            "%{http_code}",
            "--max-time",
            "6",
            f"https://{https_host}/",
        ],
        timeout=10,
    )
    https_code = https_text.strip().splitlines()[-1] if https_text.strip() else "000"
    https_ok = https_code_raw == 0 and https_code not in ("000", "")

    result = {
        "configured": True,
        "host": host,
        "ssh_port": ssh_port,
        "ping_ok": ping_ok,
        "latency": latency,
        "ssh_port_ok": ssh_port_ok,
        "https_ok": https_ok,
        "https_code": https_code,
        "ping_raw": "",
        "ssh_port_error": "" if ssh_port_ok else "连接失败或超时",
    }

    if ssh_port_ok or https_ok:
        verdict, level = "Gerrit 服务器可达——全 0 可能是查询条件/账号权限问题", "ok"
    elif ping_ok:
        verdict, level = f"主机 {host} 可达，Gerrit SSH 和 HTTPS 均未响应", "bad"
    else:
        verdict = f"Gerrit 服务器 {host} 不可达（ICMP/SSH端口{ssh_port}/HTTPS 均不通），请检查本机到 {host} 的网络路由"
        level = "bad"
    return {"success": True, "data": {**result, "verdict": verdict, "level": level}}


@router.get("/changes")
async def list_gerrit_changes(request: Request, profile_id: str = Query(""), query: str = Query("")):
    cfg = _dashboard_config_for_request(request)
    profile = _select_profile(cfg, profile_id)
    effective_query = (query or profile.get("query") or "status:open").strip()
    if "limit:" not in effective_query:
        effective_query = f"{effective_query} limit:{cfg['query_limit']}"
    if not cfg.get("base_url") and not cfg.get("ssh_host"):
        return {
            "success": True,
            "data": {
                "configured": False,
                "config": _public_config(cfg, manager=_config_for_request(request)),
                "profile": profile,
                "query": effective_query,
                "items": [],
                "message": "Gerrit 看板不需要服务端插件；配置 gerrit_dashboard.base_url 可走 REST，或配置 ssh_host/ssh_user 走 SSH。",
            },
        }
    # Exact commit lookups need current patchset metadata for reproducible SDK correlation.
    exact_commit_query = bool(re.search(r"(?<![\w:])commit:(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})(?![0-9a-fA-F])",
                                        effective_query))
    options = {"commit_message": True} if exact_commit_query else {}
    result = await query_gerrit_dual_mode(
        cfg, effective_query, max_changes=_extract_query_limit(effective_query) or cfg["query_limit"], **options,
    )
    if exact_commit_query:
        # Keep patchset identity, but do not expand a dashboard result with commit bodies.
        items = []
        for row in result.get("items") or []:
            item = {key: value for key, value in row.items() if key not in {"commitMessage", "commit_message", "revisions"}}
            items.append(item)
        result = {**result, "items": items}
    return {"success": True, "data": {**result, "configured": True, "config": _public_config(cfg, manager=_config_for_request(request)), "profile": profile, "query": effective_query}}


_GERRIT_HISTORY_STATUS = "(status:open OR status:merged OR status:abandoned)"


def _gerrit_history_query(owner_text: str) -> str:
    return f"owner:{owner_text} {_GERRIT_HISTORY_STATUS}"


@router.get("/changes-by-date")
async def list_gerrit_changes_by_date(
    request: Request,
    owners: str = Query(""),
    start: str = Query(""),
    end: str = Query(""),
    scope: str = Query(""),
    profile_id: str = Query(""),
    limit: int = Query(500, ge=1, le=2000),
):
    cfg = _dashboard_config_for_request(request)
    owner_list = [item.strip() for item in str(owners or "").split(",") if item.strip()]
    if not owner_list:
        return {"success": False, "error": "owners is required"}
    defaults = cfg.get("defaults") or {}
    if scope == "department":
        profile = select_gerrit_department_profile(cfg, profile_id)
    else:
        profile = select_gerrit_personal_profile(cfg, profile_id, owner_list[0] if len(owner_list) == 1 else "")
    query_limit = _effective_history_limit(profile, defaults)
    page_size = int(profile.get("query_page_size") or defaults.get("query_page_size") or 500)
    if not cfg.get("base_url") and not cfg.get("ssh_host"):
        return {
            "success": True,
            "data": {
                "configured": False,
                "profile": profile,
                "items": [],
                "source": "",
                "error": "Gerrit REST/SSH 未配置",
            },
        }

    raw_items: list[dict[str, Any]] = []
    sources: list[str] = []
    errors: list[str] = []
    rest_errors: list[str] = []
    for owner_text in owner_list:
        query = _gerrit_history_query(owner_text)
        result = await query_gerrit_dual_mode(cfg, query, max_changes=query_limit, page_size=page_size)
        raw_items.extend(result.get("items") or [])
        if result.get("source"):
            sources.append(str(result.get("source")))
        if result.get("error"):
            errors.append(f"{owner_text}: {result.get('error')}")
        if result.get("rest_error"):
            rest_errors.append(f"{owner_text}: {result.get('rest_error')}")
    items = filter_gerrit_changes_by_created_date(raw_items, start, end, limit=limit)
    return {
        "success": True,
        "data": {
            "configured": True,
            "profile": profile,
            "owners": owner_list,
            "start": start,
            "end": end,
            "items": items,
            "source": ",".join(dict.fromkeys(sources)),
            "error": "; ".join(errors),
            "rest_error": "; ".join(rest_errors),
        },
    }


@router.get("/patchset-source")
async def get_gerrit_patchset_source(
    request: Request,
    change_id: str = Query(..., min_length=1, max_length=255),
    patchset: str = Query("", max_length=9),
    commit: str = Query("", max_length=64),
):
    """Resolve a patch set to its immutable commit and optionally check a claim.

    Read-only: it uses the same configured transport (pinned REST, then SSH) as
    the dashboard. An unresolvable patch set is an error, never a partial
    identity; a claimed commit that disagrees is a conflict.
    """
    cfg = _dashboard_config_for_request(request)
    if not cfg.get("base_url") and not cfg.get("ssh_host"):
        return ApiError.dependency_unavailable(
            "Gerrit REST/SSH 未配置，无法解析 patch set 来源"
        ).to_response()
    try:
        payload = await resolve_patchset_source(
            cfg, change_id=change_id, patchset=patchset,
        )
        result = {"patchset": payload}
        if commit or change_id:
            result["match"] = compare_patchset_source(
                payload, commit=commit, change_id=change_id,
            )
    except GerritSourceError as exc:
        if exc.status_code == 409:
            return ApiError.conflict(str(exc)).to_response()
        return ApiError.from_status(str(exc), exc.status_code).to_response()
    return {"success": True, "data": result}


@router.get("/statistics/personal")
async def get_gerrit_personal_statistics(
    request: Request,
    profile_id: str = Query(""),
    owner: str = Query(""),
    refresh: bool = Query(False),
):
    cfg = _dashboard_config_for_request(request)
    profile = select_gerrit_personal_profile(cfg, profile_id, owner)
    owner_text = str(owner or profile.get("owner") or cfg.get("default_owner") or "").strip()
    if not owner_text:
        return {"success": False, "error": "owner is required"}
    list_limit = int(profile.get("list_limit") or cfg["defaults"]["list_limit"])
    query_limit = _effective_history_limit(profile, cfg["defaults"])
    page_size = int(profile.get("query_page_size") or cfg["defaults"].get("query_page_size") or 500)
    cache_key = (
        _request_user_id(request), "personal", profile.get("id"), owner_text, list_limit, query_limit, page_size,
    )

    async def load():
        query = _gerrit_history_query(owner_text)
        result = await query_gerrit_dual_mode(cfg, query, max_changes=query_limit, page_size=page_size)
        stats = summarize_gerrit_changes(result.get("items") or [], list_limit=list_limit)
        data = {
            **stats,
            "owner": owner_text,
            "profile": profile,
            "available_profiles": cfg.get("personal_profiles") or [],
            "query": query,
            "source": result.get("source") or "",
            "error": result.get("error") or "",
            "rest_error": result.get("rest_error") or "",
            "generated_at": utc_iso(),
            "cache_hit": False,
        }
        return {"success": True, "data": data}

    return await _load_stats(cache_key, cfg["cache_ttl"], refresh, load,
                             cache_if=lambda result: not result["data"].get("error"))


@router.get("/statistics/department")
async def get_gerrit_department_statistics(
    request: Request,
    profile_id: str = Query(""),
    refresh: bool = Query(False),
):
    cfg = _dashboard_config_for_request(request)
    profile = select_gerrit_department_profile(cfg, profile_id)
    owners = _owners_for_department_profile(cfg, profile)
    if not owners:
        return {"success": True, "data": {
            "summary": {"total_count": 0, "merged_count": 0, "open_count": 0, "abandoned_count": 0, "pending_review_count": 0},
            "trends": {"daily": [], "weekly": [], "monthly": [], "yearly": []},
            "users": [],
            "profile": profile,
            "available_profiles": cfg.get("department_profiles") or [],
            "generated_at": utc_iso(),
            "cache_hit": False,
        }}
    list_limit = int(profile.get("list_limit") or cfg["defaults"]["list_limit"])
    query_limit = _effective_history_limit(profile, cfg["defaults"])
    page_size = int(profile.get("query_page_size") or cfg["defaults"].get("query_page_size") or 500)
    cache_key = (
        _request_user_id(request), "department", profile.get("id"), tuple(owners), list_limit, query_limit, page_size,
    )

    async def load():
        semaphore = asyncio.Semaphore(4)

        # owner 邮箱 → 中文姓名映射，复用统一解析（与部门成员列表/周报一致）。
        name_by_email = _name_by_email(request)

        async def _owner_stats(owner_text: str) -> dict[str, Any]:
            async with semaphore:
                query = _gerrit_history_query(owner_text)
                result = await query_gerrit_dual_mode(cfg, query, max_changes=query_limit, page_size=page_size)
                stats = summarize_gerrit_changes(result.get("items") or [], list_limit=list_limit)
                # 「待成员评审」：该成员作为 reviewer 仍待处理的开放变更计数。
                review_query = f"reviewer:{owner_text} status:open"
                review_result = await query_gerrit_dual_mode(cfg, review_query, max_changes=cfg["query_limit"])
                review_error = str(review_result.get("error") or "")
                if not review_error and (review_result.get("stats") or {}).get("moreChanges"):
                    review_error = "reviewer query truncated"
                pending_review_of_me = None if review_error else len(review_result.get("items") or [])
                return {
                    "owner": owner_text,
                    "name": _display_name(owner_text, name_by_email),
                    "summary": stats["summary"],
                    "summary_extra": {"pending_review_of_me_count": pending_review_of_me},
                    "trends": stats["trends"],
                    "lists": stats["lists"],
                    "query": query,
                    "source": result.get("source") or "",
                    "error": result.get("error") or review_error,
                    "rest_error": result.get("rest_error") or "",
                }

        users = await asyncio.gather(*[_owner_stats(owner_text) for owner_text in owners])
        merged = summarize_gerrit_department_results(users)
        data = {
            **merged,
            "profile": profile,
            "available_profiles": cfg.get("department_profiles") or [],
            "generated_at": utc_iso(),
            "cache_hit": False,
        }
        return {"success": True, "data": data}

    return await _load_stats(cache_key, cfg["cache_ttl"], refresh, load,
                             cache_if=lambda result: not any(user.get("error") for user in result["data"]["users"]))


def _public_config(cfg: dict[str, Any], manager=None) -> dict[str, Any]:
    public = dict(cfg or {})
    if public.get("rest_password"):
        public["rest_password"] = "***"
    try:
        public["redmine_departments"] = _redmine_department_options(manager=manager)
    except Exception:
        public["redmine_departments"] = []
    return public


def _redmine_department_options(manager=None) -> list[dict[str, str]]:
    rows: dict[str, str] = {}
    cfg = manager.get_gerrit_dashboard_config() if manager is not None else {}
    for profile in (cfg.get("department_profiles") or []):
        profile_id = str(profile.get("id") or "").strip()
        if not profile_id or profile_id == "all":
            continue
        rows.setdefault(profile_id, str(profile.get("name") or profile_id).strip() or profile_id)
    return [
        {"id": profile_id, "name": name}
        for profile_id, name in sorted(rows.items(), key=lambda item: item[1])
    ]


def _ensure_gerrit_department_profile(cfg: dict[str, Any], department_id: str, department_name: str = "") -> dict[str, Any]:
    clean_id = str(department_id or "").strip()
    if not clean_id:
        return cfg
    for profile in cfg.get("department_profiles") or []:
        if profile.get("id") == clean_id:
            return cfg
    return add_gerrit_department_profile(cfg, department_name or clean_id, profile_id=clean_id)


async def _load_stats(cache_key, ttl, refresh, load, *, cache_if):
    return await _STATS_CACHE.get_or_load_async(
        cache_key, load, refresh=refresh, max_age_seconds=ttl, ttl_seconds=0 if ttl <= 0 else None,
        cache_if=cache_if,
        on_hit=lambda result: {**result, "data": {**result["data"], "cache_hit": True}},
    )


@page_router.get("/gerrit-dashboard", response_class=HTMLResponse)
async def gerrit_dashboard_page(request: Request):
    page_path = Path(__file__).with_name("ui") / "page.html"
    # 与 page.js 的 no-store 配套：HTML 缓存会让旧 DOM 搭配新脚本，
    # 已搬进 header 的控件被旧 render.js 重新画回内容区。
    return browser_session_page(request, page_path.read_text(encoding="utf-8"))


# 显式白名单的页面资产（ADR 0015 同款模式）：只允许列名的 JS 文件，
# 不暴露目录、不读白名单外的任何路径。具体路径（/page.js）必须在
# 参数路由之前注册，否则会被 {asset_name} 吞掉。
_PAGE_ASSET_TYPES = {
    # 头部 boot 脚本：在 embedded-workspace.js 揭示 frame 之前选中首帧页签。
    "tab-boot.js": "application/javascript",
    "page.js": "application/javascript",
    "render.js": "application/javascript",
    "page.css": "text/css",
}


@page_router.get("/gerrit-dashboard/page.js")
def gerrit_dashboard_page_js():
    """页面脚本走静态资源（CSP 收紧后禁止 inline <script>）。"""
    return _serve_page_asset("page.js")


@page_router.get("/gerrit-dashboard/{asset_name}", include_in_schema=False)
def gerrit_dashboard_asset(asset_name: str):
    """Serve only explicitly allowlisted gerrit dashboard page assets."""
    return _serve_page_asset(asset_name)


def _serve_page_asset(asset_name: str) -> Response:
    media_type = _PAGE_ASSET_TYPES.get(asset_name)
    if media_type is None:
        raise ApiError.not_found("unknown gerrit dashboard asset")
    return business_asset_response(f"/gerrit-dashboard/{asset_name}", media_type)
