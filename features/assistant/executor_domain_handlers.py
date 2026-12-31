"""Agent Action Executor — 领域查询、工作区快照与账号偏好处理器 Mixin。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from features.assistant.tools import registry
from features.kkagent import is_ai_enabled
from features.redmine import (
    bounded_stale_days,
    display_names_from_mapping,
    find_user_mapping,
    name_keys,
    norm_name,
)
from features.users import owner_id_from_request
from foundation.observability.timestamps import local_calendar_date
from foundation.security.redaction import redact_sensitive_text

from .response import ToolResult
from .response import (
    json_body as _json_body,
)


logger = logging.getLogger(__name__)


_CATEGORY_LABELS = {
    "device": "设备",
    "test": "测试/套件",
    "report": "报告/诊断",
    "apk": "APK/源码",
    "desktop": "桌面",
    "terminal": "终端",
    "users": "用户",
    "config": "配置",
    "system": "系统",
    "ssh": "SSH",
    "vpn": "VPN",
    "usbip": "USB/IP",
    "file": "文件/搜索",
    "burn": "烧写",
    "audit": "审计",
    "assets": "网址/工具",
    "agent": "Agent",
    "redmine": "Redmine",
    "gerrit": "Gerrit",
    "automation": "自动工坊",
    "cluster": "主机集群",
    "build": "构建",
    "knowledge": "知识库",
    "serial": "设备串口",
    "ops": "运维/告警",
    "email": "邮件",
    "gms": "GMS更新",
}


class DomainQueryHandlersMixin:
    """领域查询、工作区聚合快照与账号轻量偏好方法集合。"""

    async def _query_health(self, session, request, params) -> ToolResult:
        from features.system import health_check

        response = await health_check()
        payload = _json_body(response)
        modules = payload.get("modules", {})
        lines = [
            f"系统状态：{payload.get('status', 'unknown')}",
            f"服务：{payload.get('service', '-')}",
        ]
        if modules:
            lines.append("模块：" + ", ".join(f"{k}={v}" for k, v in modules.items()))
        text = "\n".join(lines)
        return ToolResult(
            success=True, tool_name="system_health",
            data=payload, formatted_text=text, kind="status", page="security-audit",
        )

    async def _query_config(self, session, request, params) -> ToolResult:
        result, config = await self._fetch_router_json(
            "features.users",
            "get_config",
            tool_name_for_error="config_read",
            request=request,
        )
        if result is not None:
            return result
        safe = {
            "ubuntu_host": config.get("ubuntu_host"),
            "ubuntu_user": config.get("ubuntu_user"),
            "local_server": config.get("local_server"),
            "suites_path": config.get("suites_path"),
            "ai_enabled": is_ai_enabled(config),
            "opengrok": bool((config.get("opengrok") or {}).get("base_url")),
        }
        lines = [f"- {k}: {v}" for k, v in safe.items()]
        return ToolResult(
            success=True, tool_name="config_read",
            data=safe, formatted_text="当前关键配置：\n" + "\n".join(lines),
            kind="table", page="api-docs",
        )

    async def _query_vpn_status(self, session, request, params) -> ToolResult:
        # Preserve the browser principal to enforce the same human-only
        # route dependencies as GET /api/vpn/status.
        result, payload = await self._fetch_router_json(
            "features.system", "get_vpn_status",
            tool_name_for_error="vpn_status", request=request,
            api_path="/api/vpn/status", method="GET",
        )
        if result is not None:
            return result
        state = "已连接" if payload.get("connected") else "未连接"
        text = f"VPN 状态：{state}（来源：{payload.get('source', 'unknown')}）"
        return ToolResult(
            success=True, tool_name="vpn_status",
            data=payload, formatted_text=text, kind="status",
            quick_actions=[
                {"label": "连接 VPN", "action": "vpn_connect"},
                {"label": "断开 VPN", "action": "vpn_disconnect"},
            ],
        )

    async def _query_vnc_status(self, session, request, params) -> ToolResult:
        result, payload = await self._fetch_router_json(
            "features.system", "get_desktop_vnc_status", request=request
        )
        if result is not None:
            return result
        text = f"VNC 状态：{payload.get('status', 'unknown')}"
        return ToolResult(
            success=True, tool_name="desktop_vnc_status",
            data=payload, formatted_text=text, kind="status", page="desktop",
            quick_actions=[{"label": "打开桌面", "page": "desktop"}],
        )

    async def _query_terminal(self, session, request, params) -> ToolResult:
        result, payload = await self._fetch_router_json(
            "features.system", "get_ssh_terminal_info", request=request
        )
        if result is not None:
            return result
        text = f"终端连接：{payload.get('connection_command', 'ssh ' + payload.get('host', ''))}"
        return ToolResult(
            success=True, tool_name="terminal_open",
            data=payload, formatted_text=text, kind="status", page="terminal",
            quick_actions=[{"label": "打开终端", "page": "terminal"}],
        )

    async def _query_usbip_status(self, session, request, params) -> ToolResult:
        result, payload = await self._fetch_router_json(
            "features.devices", "get_usbip_status", request=request
        )
        if result is not None:
            return result
        return ToolResult(
            success=True, tool_name="usbip_status",
            data=payload, formatted_text=f"USB/IP 状态：{payload.get('status', 'unknown')}",
            kind="status",
        )

    async def _query_apk_tasks(self, session, request, params) -> ToolResult:
        result, payload = await self._fetch_router_json(
            "features.apk", "list_apk_tasks", request=request
        )
        if result is not None:
            return result
        tasks = (payload.get("data") or {}).get("tasks", [])
        lines = [f"- {t.get('filename') or t.get('task_id')} | {t.get('status')} | {t.get('progress', 0)}%" for t in tasks[:8]]
        text = f"APK 任务 {len(tasks)} 个。\n" + ("\n".join(lines) if lines else "- 无任务")
        return ToolResult(
            success=True, tool_name="apk_tasks",
            data={"tasks": tasks}, formatted_text=text, kind="table", page="apk-analysis",
            entities={"tasks": [t.get("task_id", "") for t in tasks[:8]]},
        )

    async def _query_ssh_status(self, session, request, params) -> ToolResult:
        return ToolResult(
            success=True, tool_name="ssh_sshd",
            formatted_text="请使用「系统接口」页面查看 SSH 服务状态",
            page="api-docs",
        )

    async def _query_capabilities(self, session, request, params) -> ToolResult:
        """返回 Agent 能力描述。"""
        categories = registry.get_all_categories()
        lines = []
        for cat, tools in categories.items():
            tool_names = [t.display_name for t in tools[:4]]
            lines.append(f"- {_CATEGORY_LABELS.get(cat, cat)}: {', '.join(tool_names)}")
        text = (
            "我是 GMS 远程测试平台的私人助理，可以帮你查询状态、生成测试计划、执行受控操作、分析失败和打开页面。\n\n"
            "常用能力：\n"
            "- 设备：查设备/型号/空闲占用，查看详情，WiFi、重启、remount、投屏。\n"
            "- 测试：查套件和状态，按模块/用例启动测试，失败 retry，后台监控结果。\n"
            "- 报告：列最近报告、下载/删除报告、分析失败、生成诊断线索。\n"
            "- Redmine：查询个人/部门统计、超阈值未回复问题、统计设置和 RedmineAgent 页面。\n"
            "- Gerrit：打开 Gerrit 看板、读取 dashboard 配置、按配置查询变更。\n"
            "- APK/源码：查看反编译任务，上传 APK/JAR 需到页面，支持套件 APK 源码分析。\n"
            "- 运维：终端、桌面、VPN、USB/IP、SSH、配置、系统健康、安全审计。\n\n"
            "已注册工具概览：\n" + "\n".join(lines[:12]) + "\n\n"
            "有风险或会改变状态的操作会先给计划，确认后再执行。"
        )
        return ToolResult(
            success=True, tool_name="agent_capabilities",
            formatted_text=text, kind="text", page="agent",
            data={"categories": {cat: [t.name for t in tools] for cat, tools in categories.items()}},
            quick_actions=[
                {"label": "查看设备", "action": "devices_list", "params": {}},
                {"label": "测试套件", "action": "test_suites", "params": {}},
                {"label": "最近报告", "action": "reports_list", "params": {}},
                {"label": "打开测试界面", "page": "test"},
            ],
        )

    async def _query_redmine_stats_config(self, session, request, params) -> ToolResult:
        from features.redmine import get_redmine_config_for_request

        owner_config = get_redmine_config_for_request(request)
        cfg = owner_config.get_redmine_stats_config()
        dashboard = owner_config.get_redmine_dashboard_config()
        profiles = ", ".join(profile.get("name", "") for profile in dashboard.get("profiles", []))
        text = (
            f"Redmine 统计设置：未回复阈值 {cfg['stale_days']} 天，统计窗口 {cfg['window_days']} 天，"
            f"缓存 {cfg['cache_ttl']} 秒。\n部门看板：{profiles or '未配置'}"
        )
        return ToolResult(
            success=True,
            tool_name="redmine_stats_config",
            data={"stats": cfg, "dashboard": dashboard},
            formatted_text=text,
            kind="status",
            page="redmine-agent",
            quick_actions=[{"label": "打开 Redmine 看板", "page": "redmine-agent", "params": {"tab": "department"}}],
        )

    async def _query_redmine_department_stats(self, session, request, params) -> ToolResult:
        result, payload = await self._fetch_router_json(
            "features.redmine", "get_department_overdue_statistics",
            tool_name_for_error="redmine_department_stats",
            request=request,
            api_path="/api/redmine-agent/statistics/department-overdue",
            method="GET",
            stale_days=params.get("stale_days"),
            list_limit=None,
            issue_limit=None,
            profile_id=str(params.get("profile_id") or ""),
            refresh=True,
        )
        if result is not None:
            return result
        data = payload.get("data") or payload
        summary = data.get("summary") or {}
        profile = data.get("profile") or {}
        top_users = sorted(data.get("users") or [], key=lambda item: int(item.get("no_reply_3_days") or 0), reverse=True)[:5]
        lines = [
            f"{profile.get('name') or '部门'} Redmine 统计：配置用户 {summary.get('user_count', 0)}，",
            f"未 Close {summary.get('open_count', 0)}，待回复 {summary.get('waiting_my_reply', 0)}，",
            f"超阈值未回复 {summary.get('no_reply_3_days', 0)}。",
        ]
        lines = [
            "".join(lines),
            "",
            "| 人员 | 超阈值未回复 | 最长未回复天数 | 待回复 |",
            "| --- | ---: | ---: | ---: |",
        ]
        for user in top_users:
            lines.append(
                f"| {user.get('name') or '-'} | {user.get('no_reply_3_days', 0)} | "
                f"{user.get('max_unreplied_days', 0)} | {user.get('waiting_my_reply', 0)} |"
            )
        return ToolResult(
            success=True,
            tool_name="redmine_department_stats",
            data=data,
            formatted_text="\n".join(lines),
            kind="table",
            page="redmine-agent",
            quick_actions=[{"label": "打开部门看板", "page": "redmine-agent", "params": {"tab": "department"}}],
        )

    async def _query_gerrit_dashboard_config(self, session, request, params) -> ToolResult:
        from features.gerrit import gerrit_config_manager
        cfg = gerrit_config_manager.for_owner(
            owner_id_from_request(request)
        ).get_gerrit_dashboard_config()
        profiles = ", ".join(profile.get("name", "") for profile in cfg.get("dashboard_profiles", []))
        text = (
            f"Gerrit 看板配置：base_url={cfg.get('base_url') or '-'}，ssh={cfg.get('ssh_user') or '-'}@"
            f"{cfg.get('ssh_host') or '-'}:{cfg.get('ssh_port')}，profiles={profiles or '-'}。"
        )
        return ToolResult(
            success=True,
            tool_name="gerrit_dashboard_config",
            data=cfg,
            formatted_text=text,
            kind="status",
            page="gerrit-dashboard",
            quick_actions=[{"label": "打开 Gerrit 看板", "page": "gerrit-dashboard"}],
        )

    async def _query_gerrit_dashboard_changes(self, session, request, params) -> ToolResult:
        result, payload = await self._fetch_router_json(
            "features.gerrit", "list_gerrit_changes",
            tool_name_for_error="gerrit_dashboard_changes",
            request=request,
            profile_id=str(params.get("profile_id") or ""),
            query=str(params.get("query") or ""),
        )
        if result is not None:
            return result
        data = payload.get("data") or payload
        if data.get("error"):
            text = f"Gerrit 查询失败：{data['error']}"
        elif not data.get("configured"):
            text = data.get("message") or "Gerrit 尚未配置。"
        else:
            items = data.get("items") or []
            lines = [f"Gerrit 查询结果 {len(items)} 条："]
            for item in items[:8]:
                lines.append(f"- #{item.get('number') or item.get('id')} {item.get('subject') or '-'} [{item.get('status') or '-'}]")
            text = "\n".join(lines)
        return ToolResult(
            success=True,
            tool_name="gerrit_dashboard_changes",
            data=data,
            formatted_text=text,
            kind="table",
            page="gerrit-dashboard",
            quick_actions=[{"label": "打开 Gerrit 看板", "page": "gerrit-dashboard"}],
        )

    async def _query_knowledgebase_search(self, session, request, params) -> ToolResult:
        """搜索本地 GMS 知识库（参数名映射：q/query → query）。"""
        query = str(params.get("query") or params.get("q") or "").strip()
        if not query:
            return ToolResult(
                success=False, tool_name="knowledgebase_search",
                error="缺少搜索关键词", formatted_text="请提供要搜索的关键词。",
                page="report-analysis",
            )
        try:
            limit = max(1, min(int(params.get("limit") or 8), 20))
        except (TypeError, ValueError):
            limit = 8
        result, payload = await self._fetch_router_json(
            "features.reports", "knowledgebase_search",
            tool_name_for_error="knowledgebase_search", request=request,
            query=query, limit=limit,
        )
        if result is not None:
            return result
        data = payload.get("data") or payload
        items = data.get("results") or []
        lines = [f"知识库搜索「{query}」命中 {data.get('count', len(items))} 条："]
        for item in items[:8]:
            title = str(item.get("title") or item.get("subject") or "-")
            score = item.get("score")
            lines.append(f"- {title}" + (f"（相关度 {score}）" if score else ""))
        return ToolResult(
            success=True, tool_name="knowledgebase_search",
            data=data, formatted_text="\n".join(lines) if items else f"知识库未命中「{query}」。",
            kind="table", page="report-analysis",
        )

    async def _query_knowledgebase_stats(self, session, request, params) -> ToolResult:
        """知识库统计。"""
        result, payload = await self._fetch_router_json(
            "features.reports",
            "knowledgebase_stats",
            request=request,
        )
        if result is not None:
            return result
        stats = (payload.get("data") or payload).get("stats") or {}
        text = "知识库统计：" + "，".join(f"{k}={v}" for k, v in stats.items()) if stats else "知识库为空或未生成。"
        return ToolResult(
            success=True, tool_name="knowledgebase_stats",
            data={"stats": stats}, formatted_text=text, kind="status", page="report-analysis",
        )

    async def _query_security_audit_logs(self, session, request, params) -> ToolResult:
        try:
            raw_limit = int(params.get("limit") or 50)
        except (TypeError, ValueError):
            raw_limit = 50
        kwargs = {"limit": max(1, min(raw_limit, 1000))}
        if params.get("source"):
            kwargs["source"] = str(params.get("source"))
        if params.get("action_type"):
            kwargs["action_type"] = str(params.get("action_type"))
        if params.get("q"):
            kwargs["q"] = str(params.get("q"))
        result, payload = await self._fetch_router_json(
            "features.system", "list_security_audit_logs",
            tool_name_for_error="security_audit_logs", request=request, **kwargs,
        )
        if result is not None:
            return result
        data = payload.get("data") or payload
        events = data.get("records") or []
        lines = [f"安全审计日志 {len(events)} 条："]
        for ev in events[:10]:
            ts = str(ev.get("timestamp") or "-")
            who = ev.get("username") or ev.get("source") or "-"
            act = ev.get("operation") or ev.get("action_type") or ev.get("path") or "-"
            lines.append(f"- [{ts}] {who} | {act}")
        return ToolResult(
            success=True, tool_name="security_audit_logs",
            data=data, formatted_text="\n".join(lines) if events else "暂无审计日志。",
            kind="table", page="security-audit",
            quick_actions=[{"label": "打开安全审计", "page": "security-audit"}],
        )

    async def _query_redmine_workload_stats(self, session, request, params) -> ToolResult:
        """统计一个或多个人员的 Redmine 工作量。"""
        from features.redmine import (
            get_redmine_config_for_request,
            get_redmine_service_for_request,
            load_redmine_user_map_for_owner,
            resolve_owner_names,
        )
        redmine_service = get_redmine_service_for_request(request)
        owner_config = get_redmine_config_for_request(request)

        raw_names = params.get("names") or []
        if isinstance(raw_names, str):
            raw_names = [raw_names]
        names = [str(name).strip() for name in raw_names if str(name).strip()]
        stale_days = bounded_stale_days(
            params.get("stale_days"),
            owner_config.get_redmine_stats_config().get("stale_days"),
        )

        if not names:
            try:
                names = await resolve_owner_names(request, redmine_service)
            except Exception:
                names = []
        if not names:
            return ToolResult(
                success=False,
                tool_name="redmine_workload_stats",
                formatted_text="没有识别到要统计的人员，请指定姓名，例如：统计 张三 Redmine 信息。",
                page="redmine-agent",
                error="missing names",
            )

        user_map = load_redmine_user_map_for_owner(owner_id_from_request(request))
        resolved = redmine_service.repository.resolve_assignee_names(names)
        try:
            window_days = int(owner_config.get_redmine_stats_config()["window_days"])
        except Exception:
            window_days = 0
        rows = []
        for requested_name in names:
            matched_names, stats = await self._resolve_user_stats(
                redmine_service.agent,
                redmine_service.repository,
                requested_name,
                resolved,
                user_map,
                stale_days,
                window_days,
            )
            rows.append({
                "requested_name": requested_name,
                "matched_names": matched_names,
                "stats": stats,
            })

        header = "| 人员 | 匹配到的 Redmine 指派人 | 历史数量 | 未 Close | 待回复 | 超阈值未回复 | 缺测试报告 | 已解决/关闭 |"
        sep = "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"
        lines = [f"Redmine 统计结果（未回复阈值 {stale_days} 天）：", "", header, sep]
        for row in rows:
            stats = row["stats"]
            matched_text = " / ".join(row["matched_names"])
            lines.append(
                f"| {row['requested_name']} | {matched_text} | {stats.get('total_owned', 0)} | "
                f"{stats.get('open_count', 0)} | {stats.get('waiting_my_reply', 0)} | "
                f"{stats.get('no_reply_3_days', 0)} | {stats.get('missing_test_report', 0)} | "
                f"{stats.get('closed_count', 0)} |"
            )

        zero_rows = [row["requested_name"] for row in rows if row["stats"].get("total_owned", 0) == 0]
        if zero_rows:
            lines.append("")
            lines.append(
                "提示：以下人员未在本地 RedmineAgent 缓存或当前 Redmine 可访问范围内匹配到问题："
                + "、".join(zero_rows)
                + "。如果 Redmine 禁止用户搜索，需要先同步到这些人的问题，或补充姓名到 Redmine 用户 ID 的映射。"
            )
        if any(find_user_mapping(row["requested_name"], user_map) for row in rows):
            lines.append("")
            lines.append("口径：历史数量、未 Close、已解决/关闭来自 Redmine 实时 count；待回复、超阈值未回复、缺测试报告依赖本地已同步的 journal/附件详情。")

        for row in rows:
            stats = row["stats"]
            waiting = (stats.get("lists") or {}).get("waiting_my_reply") or []
            stale = (stats.get("lists") or {}).get("no_reply_3_days") or []
            missing = (stats.get("lists") or {}).get("missing_test_report") or []
            lines.append("")
            lines.append(f"{row['requested_name']} 重点问题：")
            lines.append(self._format_redmine_issue_lines("待回复", waiting))
            lines.append(self._format_redmine_issue_lines("超阈值未回复", stale))
            lines.append(self._format_redmine_issue_lines("缺测试报告", missing))

        return ToolResult(
            success=True,
            tool_name="redmine_workload_stats",
            data={"rows": rows, "stale_days": stale_days},
            formatted_text="\n".join(lines),
            kind="table",
            page="redmine-agent",
            entities={"redmine_users": names},
            quick_actions=[
                {
                    "label": "打开 Redmine 统计页",
                    "page": "redmine-agent",
                    "params": {"name": names[0]} if len(names) == 1 else {},
                }
            ],
        )

    async def _resolve_user_stats(
        self, agent: Any, db: Any, requested_name: str,
        resolved: dict[str, list[str]], user_map: list[dict], stale_days: int,
        window_days: int = 0,
    ) -> tuple:
        """Resolve a single user's Redmine stats: name matching → live counts → workload.

        Encapsulates the "try user map → try sync fallback" flow for one person.
        Returns (matched_names, stats_dict).
        """
        matched_names = resolved.get(requested_name) or [requested_name]
        mapped_user = find_user_mapping(requested_name, user_map) if user_map else {}
        live_counts = {}

        if mapped_user:
            matched_names = display_names_from_mapping(mapped_user)
            live_counts = await self._count_redmine_user_for_stats(agent, mapped_user)

        stats = db.get_workload_statistics(
            owner_names=matched_names, stale_days=stale_days,
            list_limit=5, display_names=matched_names,
            window_days=window_days,
            organization_user_map=user_map,
        )

        # Fallback: if no local data, try syncing from Redmine
        if not mapped_user and (stats.get("total_owned", 0) == 0 or matched_names == [requested_name]):
            live_names = await self._sync_redmine_user_for_stats(
                agent, requested_name, user_map
            )
            if live_names:
                matched_names = live_names
                resolved[requested_name] = live_names
                stats = db.get_workload_statistics(
                    owner_names=matched_names, stale_days=stale_days,
                    list_limit=5, display_names=matched_names,
                    window_days=window_days,
                    organization_user_map=user_map,
                )

        if live_counts:
            stats.update(live_counts)
        return matched_names, stats

    async def _count_redmine_user_for_stats(self, agent: Any, user: dict[str, Any]) -> dict[str, int]:
        client = agent._make_client()
        try:
            data = await client.count_issues_by_assignee(int(user["id"]))
            data.update(await client.resolved_trends_by_assignee(int(user["id"])))
            return data
        except Exception as exc:
            logger.info("[Agent] Redmine user count failed for %s: %s", user.get("id"), exc)
            return {}

    async def _sync_redmine_user_for_stats(
        self,
        agent: Any,
        requested_name: str,
        user_map: list[dict[str, Any]],
    ) -> list[str]:
        """Try to find and sync a Redmine user by name. Returns display names on success."""
        client = agent._make_client()
        mapped_user = find_user_mapping(requested_name, user_map)
        if mapped_user:
            await self._sync_redmine_user_issues(agent, client, mapped_user)
            return display_names_from_mapping(mapped_user)

        # Single search with the compact name — good enough for most cases
        compact = norm_name(requested_name).replace(" ", "")
        try:
            candidates = await client.search_users(compact or requested_name, limit=10)
        except Exception as exc:
            logger.info("[Agent] Redmine user search failed for %s: %s", requested_name, exc)
            return []
        if not candidates:
            return []

        query_keys = name_keys(requested_name)
        for candidate in candidates:
            if not candidate.get("id"):
                continue
            values = [
                candidate.get("name") or "",
                f"{candidate.get('lastname', '')} {candidate.get('firstname', '')}".strip(),
                candidate.get("mail") or "",
            ]
            if any(query_keys.intersection(name_keys(v)) for v in values):
                best_names = list(dict.fromkeys([
                    candidate.get("name") or "",
                    f"{candidate.get('lastname', '')} {candidate.get('firstname', '')}".strip(),
                ]))
                await self._sync_redmine_user_issues(
                    agent, client, {"id": candidate["id"], "name": best_names[0] or requested_name},
                )
                return [n for n in best_names if n]

        return []

    async def _sync_redmine_user_issues(self, agent: Any, client: Any, user: dict[str, Any]) -> None:
        from features.redmine import RESOLVED_STATUSES

        issues = await client.fetch_issues_by_assignee(int(user["id"]), status_id="*", limit=2000)
        display_names = display_names_from_mapping(user)
        detail_refreshed = 0
        for issue_stub in issues:
            issue_id = int(issue_stub.id)
            existing = agent.db.get_issue(issue_id)
            payload = agent._stub_to_dict(issue_stub, f"agent-user-{user['id']}")
            status_name = payload.get("status_name") or ""
            payload["is_resolved"] = 1 if status_name in RESOLVED_STATUSES else 0
            if not payload.get("assigned_to_name") and display_names:
                payload["assigned_to_name"] = display_names[0]
            if payload["is_resolved"] == 0 and detail_refreshed < 30:
                try:
                    detail = await agent.fetch_issue_snapshot(client, issue_id, payload.get("run_id") or "")
                    if existing:
                        detail["attachments_json"] = agent._merge_attachment_analysis(
                            existing.get("attachments_json") or [],
                            detail.get("attachments_json") or [],
                        )
                    payload.update({k: v for k, v in detail.items() if v not in (None, "", [], {})})
                    detail_refreshed += 1
                except Exception as exc:
                    logger.info("[Agent] Redmine detail refresh failed for #%s: %s", issue_id, exc)
            if existing:
                agent._preserve_existing_analysis_fields(payload, existing)
            agent.db.upsert_issue(payload)

    @staticmethod
    def _format_redmine_issue_lines(label: str, issues: list[dict[str, Any]]) -> str:
        if not issues:
            return f"- {label}: 无"
        parts = []
        for item in issues[:3]:
            issue_id = item.get("issue_id")
            subject = str(item.get("subject") or "-")
            if len(subject) > 42:
                subject = subject[:42] + "..."
            time_text = local_calendar_date(item.get("last_external_reply_at") or item.get("updated_on"))
            parts.append(f"#{issue_id} {subject}" + (f" ({time_text})" if time_text else ""))
        return f"- {label}: " + "；".join(parts)

    async def _query_workspace_quick_snapshot(self, session, request, params) -> ToolResult:
        """聚合只读快照：并发拉取设备、测试运行状态与最新测试报告摘要。"""
        device_query = str(params.get("device_query") or "").strip()
        test_type = str(params.get("test_type") or "").strip()
        try:
            report_limit = max(1, min(10, int(params.get("report_limit") or 3)))
        except (TypeError, ValueError):
            report_limit = 3

        raw_results = await asyncio.gather(
            self._query_devices(session, request, {"query": device_query} if device_query else {}),
            self._query_test_status(session, request, {}),
            self._query_reports(
                session,
                request,
                {"latest": True, "limit": report_limit, **({"test_type": test_type} if test_type else {})},
            ),
            return_exceptions=True,
        )

        section_names = ("devices", "test_status", "latest_reports")
        section_titles = {
            "devices": "设备状态",
            "test_status": "测试运行状态",
            "latest_reports": "最新测试报告",
        }
        sections: dict[str, Any] = {}
        errors: dict[str, str] = {}
        lines: list[str] = []
        any_success = False

        for name, item in zip(section_names, raw_results, strict=True):
            if isinstance(item, Exception):
                err_msg = redact_sensitive_text(str(item)) or item.__class__.__name__
                errors[name] = err_msg
                sections[name] = {"success": False, "error": err_msg}
                lines.append(f"### {section_titles[name]}\n- 查询失败：{err_msg}")
                continue
            if item.success:
                any_success = True
                sections[name] = {
                    "success": True,
                    "summary": item.formatted_text,
                    "data": item.data,
                }
                lines.append(f"### {section_titles[name]}\n{item.formatted_text}")
            else:
                err_msg = redact_sensitive_text(str(item.error or item.formatted_text or "查询失败"))
                errors[name] = err_msg
                sections[name] = {"success": False, "error": err_msg}
                lines.append(f"### {section_titles[name]}\n- 查询失败：{err_msg}")

        return ToolResult(
            success=any_success,
            tool_name="workspace_quick_snapshot",
            data={
                "sections": sections,
                "errors": errors,
                "partial": bool(errors) and any_success,
            },
            formatted_text="\n\n".join(lines),
            error="；".join(f"{k}: {v}" for k, v in errors.items()) if not any_success else "",
            kind="detail",
            page="devices",
            quick_actions=[
                {"label": "打开设备管理", "page": "devices"},
                {"label": "打开测试报告", "page": "reports"},
            ],
        )

    async def _query_test_preflight_check(self, session, request, params) -> ToolResult:
        from features.assistant.preflight import run_test_preflight_check

        return await run_test_preflight_check(self, session, request, params)

    async def _query_automation_run_diagnose(self, session, request, params) -> ToolResult:
        from features.assistant.execution_diagnosis import run_automation_diagnose_tool

        return await run_automation_diagnose_tool(session, request, params)

    async def _exec_automation_run_retry(self, session, request, params) -> ToolResult:
        from features.assistant.run_actions import run_automation_retry_tool

        return await run_automation_retry_tool(session, request, params)

    async def _exec_automation_retry_failed_cases(self, session, request, params) -> ToolResult:
        from features.assistant.run_actions import run_automation_retry_failed_cases_tool

        return await run_automation_retry_failed_cases_tool(session, request, params)

    async def _exec_device_prepare_screen(self, session, request, params) -> ToolResult:
        from features.assistant.run_actions import run_device_prepare_screen_tool

        return await run_device_prepare_screen_tool(self, session, request, params)

    async def _query_kkagent_handoff(self, session, request, params) -> ToolResult:
        from features.assistant.handoff import run_kkagent_handoff_tool

        return await run_kkagent_handoff_tool(session, request, params)

    def _resolve_authenticated_preferences_owner(
        self,
        request: Any,
        *,
        tool_name: str,
        forbid_agent: bool = False,
    ) -> tuple[str | None, ToolResult | None]:
        """Resolve owner strictly from an authenticated request principal (never unauthenticated session fallback)."""
        from fastapi import HTTPException

        from features.auth import (
            AGENT_ROLE,
            is_machine_principal,
            require_authenticated_user,
            require_human_principal,
        )

        if request is None:
            msg = "未识别当前登录账号，无法访问个人工作偏好。"
            return None, ToolResult(
                success=False,
                tool_name=tool_name,
                data={"status_code": 401},
                error=msg,
                formatted_text=msg,
            )
        try:
            principal = (
                require_human_principal(request)
                if forbid_agent
                else require_authenticated_user(request)
            )
        except HTTPException as exc:
            msg = (
                "机器/Agent 账号不允许修改个人工作偏好。"
                if exc.status_code == 403
                else "未识别当前登录账号，无法访问个人工作偏好。"
            )
            return None, ToolResult(
                success=False,
                tool_name=tool_name,
                data={"status_code": exc.status_code},
                error=msg,
                formatted_text=msg,
            )
        if forbid_agent and (
            principal.role in {AGENT_ROLE, "agent"}
            or is_machine_principal(principal)
        ):
            msg = "机器/Agent 账号不允许修改个人工作偏好。"
            return None, ToolResult(
                success=False,
                tool_name=tool_name,
                data={"status_code": 403},
                error=msg,
                formatted_text=msg,
            )
        owner = str(principal.resource_owner_id or owner_id_from_request(request) or "").strip()
        if not owner or owner in {"anonymous", "unknown"}:
            msg = "未识别当前登录账号，无法访问个人工作偏好。"
            return None, ToolResult(
                success=False,
                tool_name=tool_name,
                data={"status_code": 401},
                error=msg,
                formatted_text=msg,
            )
        return owner, None

    async def _query_owner_preferences(self, session, request, params) -> ToolResult:
        """读取当前账号的轻量工作偏好文件。"""
        from features.assistant.owner_preferences import load_owner_preferences

        _ = session
        owner_id, err = self._resolve_authenticated_preferences_owner(
            request, tool_name="assistant_preferences_get", forbid_agent=False
        )
        if err is not None or owner_id is None:
            return err  # type: ignore[return-value]
        prefs = await asyncio.to_thread(load_owner_preferences, owner_id)
        if not prefs:
            text = "当前账号尚未保存任何工作偏好。"
        else:
            parts = [f"- {key}: {value}" for key, value in prefs.items()]
            text = "当前账号已保存的工作偏好：\n" + "\n".join(parts)
        return ToolResult(
            success=True,
            tool_name="assistant_preferences_get",
            data={"owner_id": owner_id, "preferences": prefs},
            formatted_text=text,
            kind="detail",
        )

    async def _update_owner_preferences(self, session, request, params) -> ToolResult:
        """原子更新当前账号的轻量工作偏好文件。"""
        from features.assistant.owner_preferences import save_owner_preferences

        _ = session
        owner_id, err = self._resolve_authenticated_preferences_owner(
            request, tool_name="assistant_preferences_set", forbid_agent=True
        )
        if err is not None or owner_id is None:
            return err  # type: ignore[return-value]
        merge = bool(params.get("merge", True))
        updates = {
            key: params[key]
            for key in (
                "preferred_devices",
                "preferred_suites",
                "preferred_workers",
                "preferred_lunch_targets",
                "notes",
            )
            if key in params
        }
        try:
            saved = await asyncio.to_thread(save_owner_preferences, owner_id, updates, merge=merge)
        except ValueError as exc:
            msg = str(exc)
            return ToolResult(
                success=False,
                tool_name="assistant_preferences_set",
                error=msg,
                formatted_text=msg,
            )
        parts = [f"- {key}: {value}" for key, value in saved.items()]
        text = "已保存当前账号的工作偏好：\n" + "\n".join(parts)
        return ToolResult(
            success=True,
            tool_name="assistant_preferences_set",
            data={"owner_id": owner_id, "preferences": saved},
            formatted_text=text,
            kind="detail",
        )
