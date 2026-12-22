"""
Agent Action Executor — 统一执行层。

调用领域服务及兼容路由，返回标准化的 ToolResult。
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError

from features.assistant.tools import AgentTool, registry
from features.auth import require_authenticated_user
from features.devices import device_lock_manager, device_manager
from features.redmine import (
    bounded_stale_days,
    display_names_from_mapping,
    find_user_mapping,
    name_keys,
    norm_name,
)
from features.test_execution import read_test_status
from features.users import owner_id_from_request
from foundation.config import config_manager
from foundation.error_model import ApiError, format_validation_errors
from foundation.redaction import redact_sensitive_text
from foundation.tasks import run_owned_thread
from foundation.timestamps import local_calendar_date

from .response import ToolResult, api_error_result, format_payload, http_error_result, internal_error_result
from .response import (
    json_body as _json_body,
)
from .route_invocation import (
    build_call_kwargs,
    cached_signature,
    call_router_function,
    enforce_route_dependencies,
    guarded_tool_call,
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
    "automation": "GMS ATS",
    "cluster": "主机集群",
    "build": "构建",
    "knowledge": "知识库",
    "serial": "设备串口",
    "ops": "运维/告警",
    "email": "邮件",
    "gms": "GMS更新",
}

# ==================== Executor ====================

class ActionExecutor:
    """统一执行层，按工具名调用对应的查询/操作函数。"""

    def __init__(self) -> None:
        self._handlers = {
            # Query handlers (readonly)
            "devices_list": self._query_devices,
            "devices_management": self._query_devices_management,
            "devices_user_locked": self._query_locked_devices,
            "devices_info": self._query_device_info,
            "test_suites": self._query_suites,
            "suite_modules": self._query_suite_modules,
            "test_parse_args": self._parse_test_args,
            "test_status": self._query_test_status,
            "reports_list": self._query_reports,
            "reports_diagnose": self._diagnose_report,
            "sdk_sources": self._query_sdk_sources,
            "users_list": self._query_users,
            "system_health": self._query_health,
            "config_read": self._query_config,
            "vpn_status": self._query_vpn_status,
            "desktop_vnc_status": self._query_vnc_status,
            "terminal_open": self._query_terminal,
            "usbip_status": self._query_usbip_status,
            "apk_tasks": self._query_apk_tasks,
            "ssh_sshd": self._query_ssh_status,
            "agent_capabilities": self._query_capabilities,
            "redmine_workload_stats": self._query_redmine_workload_stats,
            "redmine_department_stats": self._query_redmine_department_stats,
            "redmine_stats_config": self._query_redmine_stats_config,
            "redmine_issue_analyze": self._start_redmine_analysis,
            "redmine_issue_analysis_status": self._query_redmine_analysis,
            "gerrit_dashboard_config": self._query_gerrit_dashboard_config,
            "gerrit_dashboard_changes": self._query_gerrit_dashboard_changes,
            "knowledgebase_search": self._query_knowledgebase_search,
            "knowledgebase_stats": self._query_knowledgebase_stats,
            "security_audit_logs": self._query_security_audit_logs,
            "devices_wifi": self._connect_wifi,
        }

    async def execute(
        self,
        session: dict[str, Any],
        request: Any,
        tool_name: str,
        params: dict[str, Any],
    ) -> ToolResult:
        """执行工具调用。"""
        tool = registry.get(tool_name)
        if not tool:
            return ToolResult(
                success=False, tool_name=tool_name,
                error=f"未知工具: {tool_name}",
            )

        try:
            principal = require_authenticated_user(request)
            if principal.role == "worker_service":
                raise HTTPException(
                    status_code=403,
                    detail="Worker service accounts cannot use the assistant",
                )
        except HTTPException as exc:
            return http_error_result(tool_name, exc)

        # Test launches are durable ATS runs. Never let a generic Agent
        # tool invocation bypass their idempotency, retry or device lease.
        # Normal chat confirmations submit through plain_test_submission.
        if tool_name == "test_start":
            message = "请先生成普通测试计划并确认，通过 GMS ATS 工作流启动测试。"
            return ToolResult(
                success=False, tool_name=tool_name, error=message,
                formatted_text=message, page="automation",
            )
        # ``POST /api/test/stop`` still picks the owner's single running job
        # when ``job_id`` is omitted. An Agent turn cannot prove which job it
        # stops, so only an explicitly named one reaches that legacy contract.
        job_id = (params or {}).get("job_id")
        if tool_name == "test_stop" and not (
            isinstance(job_id, str) and job_id.strip()
        ):
            message = "请先查询测试状态，并指定要停止的测试 Job ID。"
            return ToolResult(
                success=False, tool_name=tool_name, error=message,
                formatted_text=message, page="test",
            )

        handler = self._handlers.get(tool_name)
        if handler:
            return await guarded_tool_call(
                tool_name, "执行", handler(session, request, params)
            )

        if tool.executor_ref:
            # call_router_function 内部已收敛路由执行异常；守护层只兜
            # 编排（authorize/dispatch）抛出的异常。
            return await guarded_tool_call(
                tool_name, "调用",
                self._call_router_function(tool, session, request, params),
            )

        return ToolResult(
            success=False, tool_name=tool_name,
            error=f"工具 {tool_name} 暂未实现执行逻辑",
            formatted_text=f"抱歉，工具「{tool.display_name}」暂未实现。请在对应页面操作。",
        )

    async def _start_redmine_analysis(self, session, request, params):
        from .redmine_analysis import start_analysis

        return await start_analysis(session, request, params)

    async def _query_redmine_analysis(self, session, request, params):
        from .redmine_analysis import query_analysis

        return await query_analysis(session, request, params)

    async def _diagnose_report(self, session, request, params) -> ToolResult:
        from features.reports import ReportDiagnosisPermissionError, ReportDiagnosisRequest, diagnose_report

        try:
            diagnosis_input = ReportDiagnosisRequest.model_validate(params)
        except ValidationError as exc:
            raise ApiError.invalid_semantics(format_validation_errors(exc.errors())) from exc
        try:
            diagnosis = await diagnose_report(diagnosis_input, request)
        except ReportDiagnosisPermissionError:
            rejected = api_error_result(
                "reports_diagnose", ApiError.forbidden("Agent token scope 'reports.read' required"),
            )
            rejected.data["scope_required"] = "reports.read"
            rejected.page = "reports"
            return rejected
        return ToolResult(
            success=True, tool_name="reports_diagnose", page="reports", data=diagnosis,
            formatted_text="Diagnosis complete",
        )

    async def _query_sdk_sources(self, session, request, params) -> ToolResult:
        from features.sdk import list_sdk_sources

        payload = await run_owned_thread(list_sdk_sources, request)
        return ToolResult(
            success=True, tool_name="sdk_sources", page="users", data=payload,
            formatted_text=format_payload(registry.get("sdk_sources"), payload),
        )

    # ==================== Query Helpers ====================

    @staticmethod
    async def _fetch_router_json(
        module_path: str,
        func_name: str,
        tool_name_for_error: str = "",
        *,
        request: Any | None = None,
        api_path: str = "",
        method: str = "",
        **kwargs,
    ) -> tuple:
        """Import and call an async router function, returning (error_result | None, payload_dict).

        Returns (None, payload) on success, or (error_ToolResult, {}) on failure.
        kwargs are forwarded to the router function.
        """
        try:
            module = importlib.import_module(module_path)
            func = getattr(module, func_name)
            await enforce_route_dependencies(
                module, func, request, api_path=api_path, method=method
            )
            signature = cached_signature(func)
            if "request" in signature.parameters:
                if request is None:
                    raise HTTPException(
                        status_code=401,
                        detail="Authenticated request context is required",
                    )
                kwargs.setdefault("request", request)
            for name, parameter in signature.parameters.items():
                default = parameter.default
                if (
                    name not in kwargs
                    and default is not inspect.Parameter.empty
                    and default.__class__.__module__.startswith("fastapi.params")
                    and default.__class__.__name__ == "Depends"
                ):
                    if request is None or not callable(default.dependency):
                        raise HTTPException(
                            status_code=401,
                            detail="Route authorization context is required",
                        )
                    resolved = default.dependency(request)
                    kwargs[name] = (
                        await resolved if inspect.isawaitable(resolved) else resolved
                    )
                elif (
                    name not in kwargs
                    and default is not inspect.Parameter.empty
                    and default.__class__.__module__.startswith("fastapi.params")
                ):
                    value = getattr(default, "default", inspect.Parameter.empty)
                    if (
                        value is not inspect.Parameter.empty
                        and value.__class__.__name__ != "PydanticUndefinedType"
                    ):
                        kwargs[name] = value
            response = (
                await func(**kwargs)
                if inspect.iscoroutinefunction(func)
                else await asyncio.to_thread(func, **kwargs)
            )
            payload = _json_body(response)
            if payload.get("success") is False:
                detail = payload.get("detail")
                error = (
                    payload.get("error")
                    or payload.get("message")
                    or (detail.get("message") if isinstance(detail, dict) else detail)
                    or "Request failed"
                )
                # 业务响应错误本身是面向用户的语义文案，但仍过
                # redact_sensitive_text，防止上游把敏感值拼进 message。
                safe_error = redact_sensitive_text(str(error))
                label = tool_name_for_error or func_name
                return ToolResult(
                    success=False,
                    tool_name=label,
                    error=safe_error,
                    formatted_text=f"查询失败: {safe_error}",
                ), {}
            return None, payload
        except HTTPException as exc:
            return http_error_result(tool_name_for_error or func_name, exc), {}
        except Exception:
            # 与 route_invocation.call_router_function 同一脱敏契约：
            # str(e) 可能内嵌路径/配置片段，不外显——traceback 只进日志，
            # Agent 拿统一错误 + request_id 回查。
            label = tool_name_for_error or func_name
            result = internal_error_result(label, "查询")
            logger.error(
                "[Agent] router fetch %s failed: %s", label, result.error,
                exc_info=True,
            )
            return result, {}

    # ==================== Query Handlers ====================

    async def _query_devices(self, session, request, params) -> ToolResult:
        query = str(params.get("query") or "").strip().lower()
        loaded = await self._load_device_summaries(request)
        if isinstance(loaded, ToolResult):
            return loaded
        details = loaded
        for device in details:
            # Missing/unknown transport state is not evidence of a usable DUT.
            # Do not turn a stale inventory row into "available" by assumption.
            status = str(device.get("status") or "unknown").lower()
            protocol = str(device.get("protocol") or "unknown").lower()
            device["available"] = (not device.get("locked") and not device.get("stale")
                                   and status in {"online", "device", "fastboot", "loader", "rockusb"}
                                   and protocol in {"adb", "fastboot", "loader", "rockusb"})
        if query == "available":
            details = [d for d in details if d["available"]]
        elif query == "locked":
            details = [d for d in details if d.get("locked")]
        elif query:
            details = [
                d for d in details
                if query in " ".join(str(d.get(k, "")).lower() for k in (
                    "device_id", "serial_no", "model", "soc_model", "android_version", "source_host"
                ))
            ]

        locked = [d for d in details if d["locked"]]
        unlocked = [d for d in details if d["available"]]
        unavailable = [d for d in details if not d.get("locked") and not d["available"]]
        lines = []
        for d in details[:12]:
            unavailable_label = {"unresponsive": "无响应", "usb_only": "仅 USB 可见", "offline": "离线",
                                 "unauthorized": "ADB 未授权", "unknown": "状态未知"}.get(d.get("status"), "不可用")
            state = (f"🔒 {d.get('locked_by') or '占用'}" if d.get("locked") else "✅ 空闲可用" if d["available"]
                     else f"⚠ {unavailable_label}")
            desc = " | ".join(
                part for part in [
                    d.get("model") or "",
                    d.get("soc_model") or "",
                    f"Android {d.get('android_version')}" if d.get("android_version") else "",
                    d.get("source_type") or "",
                ] if part
            )
            lines.append(f"{state} {d.get('device_id')}" + (f" | {desc}" if desc else ""))
        prefix = f"匹配「{query}」的设备" if query and query not in {"available", "locked"} else "当前设备"
        text = (
            f"{prefix} {len(details)} 台，空闲 {len(unlocked)} 台，占用 {len(locked)} 台，不可用 {len(unavailable)} 台。\n"
            + ("\n".join(f"- {line}" for line in lines) if lines else "- 未找到匹配设备")
        )

        return ToolResult(
            success=True, tool_name="devices_list", data={"devices": details},
            formatted_text=text, kind="table", page="devices",
            entities={"devices": [d["device_id"] for d in unlocked[:8]]},
            quick_actions=[
                {"label": "查看设备管理", "page": "devices"},
                {"label": "查看第一台详情", "action": "devices_info", "params": {"devices": [unlocked[0]["device_id"]]} if unlocked else {}},
            ],
        )

    async def _load_device_summaries(self, request: Any) -> list[dict[str, Any]] | ToolResult:
        """Load the same owner-sanitized device view exposed by the HTTP API.

        A router denial is returned as that ToolResult. Raising would be
        rewritten by guarded_tool_call into a generic internal error.
        """

        result, payload = await self._fetch_router_json(
            "features.devices",
            "devices_management",
            tool_name_for_error="devices_list",
            request=request,
        )
        if result is not None:
            return result
        # A management response can intentionally expose cached devices after
        # an SSH / ADB outage. Carry the response-level stale flag onto each
        # row before calculating availability in _query_devices.
        cached_stale = bool(payload.get("stale"))
        items = [dict(item) for item in payload.get("devices") or []]
        for item in items:
            item["stale"] = cached_stale or bool(item.get("stale"))
            item["locked"] = bool(
                item.get("locked_by") or item.get("locked_client_id")
                or item.get("lease_id") or item.get("locked")
            )
        return items

    async def _connect_wifi(self, session, request, params) -> ToolResult:
        """连接设备到 WiFi。未指定设备时默认选择一台空闲设备。"""
        from features.devices import WifiConnectRequest, connect_wifi

        devices = list(params.get("devices") or [])
        if not devices:
            connected = await asyncio.to_thread(device_manager.get_connected_devices, True)
            devices = [
                device_id
                for device_id in connected
                if not device_lock_manager.get_lock_status(device_id)
            ][:1]

        if not devices:
            return ToolResult(
                success=False,
                tool_name="devices_wifi",
                error="没有可用未占用设备",
                formatted_text="当前没有可用未占用设备，无法连接 WiFi。",
                page="devices",
            )

        wifi_defaults = config_manager.get_wifi_defaults()
        req = WifiConnectRequest(
            devices=devices,
            ssid=params.get("ssid") or wifi_defaults["ssid"],
            password=params.get("password") or wifi_defaults["password"],
        )
        response = await connect_wifi(req, request)
        payload = _json_body(response)
        summary = payload.get("summary") or {}
        success_count = summary.get("success", 0)
        total = summary.get("total", len(devices))
        ok = payload.get("success") is True and success_count == total and total > 0
        detail = payload.get("error") or payload.get("message")
        if payload.get("success") is True:
            outcome = "完成" if ok else "部分成功" if success_count else "失败"
            text = f"WiFi 连接{outcome}：成功 {success_count}/{total}，设备：{', '.join(devices)}"
        else:
            text = f"WiFi 连接失败：{detail}" if detail else "WiFi 连接失败"
        return ToolResult(
            success=ok,
            tool_name="devices_wifi",
            data=payload,
            formatted_text=text,
            page="devices",
            entities={"devices": devices},
            error="" if ok else str(payload.get("error") or text),
        )

    async def _query_devices_management(self, session, request, params) -> ToolResult:
        result = await self._query_devices(session, request, params)
        result.tool_name = "devices_management"
        return result

    async def _query_locked_devices(self, session, request, params) -> ToolResult:
        # Reuse the management API's owner-aware redaction instead of exposing
        # raw lock records (which contain other users' lease capabilities).
        loaded = await self._load_device_summaries(request)
        if isinstance(loaded, ToolResult):
            loaded.tool_name = "devices_user_locked"
            return loaded
        devices = loaded
        locks = {
            str(device["device_id"]): {
                "locked_by": device.get("locked_by") or "occupied",
                "locked_by_self": bool(device.get("locked_by_self")),
            }
            for device in devices
            if device.get("locked") and device.get("device_id")
        }
        lines = [f"- {did}: {info['locked_by']}" for did, info in locks.items()]
        text = f"当前锁定设备 {len(locks)} 台。\n" + ("\n".join(lines) if lines else "- 无锁定设备")
        return ToolResult(
            success=True, tool_name="devices_user_locked",
            data={"locks": locks}, formatted_text=text, kind="table", page="devices",
        )

    async def _query_device_info(self, session, request, params) -> ToolResult:
        devices = params.get("devices", [])
        if not devices:
            return ToolResult(success=False, tool_name="devices_info", error="未指定设备")

        # 通过 router 调用
        tool = registry.get("devices_info")
        if tool and tool.executor_ref:
            return await self._call_router_function(tool, session, request, {
                "devices": devices,
            })

        return ToolResult(
            success=True, tool_name="devices_info",
            data={"devices": devices},
            formatted_text=f"设备 {', '.join(devices)} — 详细信息请查看设备管理页面",
            page="devices",
        )

    async def _query_suites(self, session, request, params) -> ToolResult:
        from features.test_execution import get_available_test_suites, get_default_suites_path

        config = config_manager.load_config()
        base_path = config.get("suites_path") or get_default_suites_path(config)
        suites = await asyncio.to_thread(get_available_test_suites, config, base_path)

        counts = {}
        for s in suites:
            key = str(s.get("test_type", "unknown")).upper()
            counts[key] = counts.get(key, 0) + 1
        count_line = "，".join(f"{k}: {v}" for k, v in sorted(counts.items()))
        lines = [
            f"- {s.get('test_type', '').upper()} {s.get('version') or s.get('binary') or '-'} → {s.get('tools_path', '-')}"
            for s in suites[:10]
        ]
        text = f"发现 {len(suites)} 个测试套件。按类型：{count_line}\n" + "\n".join(lines)

        return ToolResult(
            success=True, tool_name="test_suites",
            data={"suites": suites[:20], "count": len(suites)},
            formatted_text=text, kind="table", page="test-suites",
            entities={"suites": [s.get("tools_path", "") for s in suites[:8]]},
            quick_actions=[
                {"label": "打开测试套件页", "page": "test-suites"},
            ],
        )

    async def _query_suite_modules(self, session, request, params) -> ToolResult:
        from features.test_execution import search_latest_suite_modules

        query = str(params.get("query") or "").strip()
        suite_types_raw = params.get("suite_types") or "cts,vts,gts,sts"
        if isinstance(suite_types_raw, str):
            suite_types = [item.strip() for item in suite_types_raw.split(",") if item.strip()]
        else:
            suite_types = [str(item).strip() for item in suite_types_raw if str(item).strip()]

        config = config_manager.load_config()
        payload = await asyncio.to_thread(
            search_latest_suite_modules,
            config,
            query,
            suite_types,
            30,
        )
        modules = payload.get("modules") or []
        searched = payload.get("searched_suites") or []

        grouped: dict[str, list[str]] = {}
        for item in modules:
            suite_type = str(item.get("suite_type") or "UNKNOWN").upper()
            grouped.setdefault(suite_type, []).append(str(item.get("module") or "-"))

        suite_order = ["CTS", "VTS", "GTS", "STS"]
        text_blocks = []
        for suite_type in suite_order + sorted(set(grouped) - set(suite_order)):
            names = grouped.get(suite_type) or []
            if not names:
                continue
            unique_names = list(dict.fromkeys(names))
            text_blocks.append(f"{suite_type}模块\n" + "\n".join(unique_names[:40]))

        text = "\n\n".join(text_blocks) if text_blocks else f"未找到 {payload.get('normalized_query') or query} 相关模块"

        return ToolResult(
            success=True,
            tool_name="suite_modules",
            data=payload,
            formatted_text=text,
            kind="table",
            page="test-suites",
            entities={"suites": [item.get("suite_path", "") for item in searched[:8]]},
            quick_actions=[{"label": "打开测试套件页", "page": "test-suites"}],
        )

    async def _parse_test_args(self, session, request, params) -> ToolResult:
        """Parse launch arguments through the same service as the HTTP route."""
        from features.test_execution import ParseArgsError, parse_test_args

        raw = params.get("params")
        if isinstance(raw, str):
            parser_params = [raw]
        elif isinstance(raw, (list, tuple)):
            parser_params = [str(item) for item in raw]
        else:
            parser_params = []

        try:
            parsed = await asyncio.to_thread(parse_test_args, parser_params)
        except ParseArgsError as exc:
            message = str(exc)
            return ToolResult(
                success=False, tool_name="test_parse_args",
                error=message, formatted_text=message, page="test",
            )

        fields = {
            key: value
            for key, value in vars(parsed).items()
            if key != "warnings" and value
        }
        lines = [f"{key}: {value}" for key, value in fields.items()]
        if parsed.warnings:
            lines.append("警告：" + "；".join(parsed.warnings))
        return ToolResult(
            success=True, tool_name="test_parse_args",
            data={"success": True, **vars(parsed)},
            formatted_text="\n".join(lines) or "未识别到任何参数",
            page="test",
        )

    async def _query_test_status(self, session, request, params) -> ToolResult:
        owner_id = owner_id_from_request(request)
        status = await asyncio.to_thread(read_test_status, owner_id, limit=5, tail=True)
        running = status["running"]
        devices = status["devices"]
        log_count = status["log_count"]
        tail = [str(item["msg"])[-120:] for item in status["logs"]]
        active_jobs = [
            {
                "id": str(item.get("id") or ""),
                "automation_run_id": str(item.get("automation_run_id") or ""),
                "status": str(item.get("status") or ""),
            }
            for item in status.get("active_jobs") or []
            if str(item.get("id") or "")
        ]

        text = (
            f"测试状态：{'🔴 运行中' if running else '⚪ 未运行'}\n"
            f"占用设备：{', '.join(devices) or '无'}\n"
            f"日志条数：{log_count}\n"
            + (
                "运行任务：\n"
                + "\n".join(
                    f"- Job {item['id']}"
                    + (f"（ATS Run {item['automation_run_id']}）" if item["automation_run_id"] else "")
                    + (f" · {item['status']}" if item["status"] else "")
                    for item in active_jobs
                )
                + "\n指定上述 Job ID 或 ATS Run ID 可停止或取消对应任务。\n"
                if active_jobs else ""
            )
            + ("\n最近日志：\n" + "\n".join(f"- {line}" for line in tail) if tail else "")
        )
        # A shortcut only exists when exactly one running job was observed: it
        # then carries that job's own identity, so the button can never stop a
        # job the user did not see. ATS pipeline jobs are cancelled through the
        # ATS run, standalone tests through the job id.
        stop_action = None
        if len(active_jobs) == 1:
            target = active_jobs[0]
            stop_action = (
                {"label": "取消 ATS 运行", "action": "automation_run_cancel",
                 "params": {"run_id": target["automation_run_id"]}}
                if target["automation_run_id"] else
                {"label": "停止测试", "action": "test_stop",
                 "params": {"job_id": target["id"]}}
            )
        return ToolResult(
            success=True, tool_name="test_status",
            data={"running": running, "devices": devices, "log_count": log_count,
                  "active_jobs": active_jobs},
            formatted_text=text, kind="status", page="test",
            quick_actions=[
                {"label": "查看测试界面", "page": "test"},
                stop_action,
            ],
        )

    async def _query_reports(self, session, request, params) -> ToolResult:
        from .report_query import query_reports

        return await query_reports(session, request, params)

    async def _query_users(self, session, request, params) -> ToolResult:
        # Agent calls route functions directly, outside FastAPI's dependency
        # graph. User enumeration is always admin-only even when the HTTP app
        # is running in anonymous development mode.
        from features.auth import require_role

        require_role("admin")(request)
        result, payload = await self._fetch_router_json(
            "features.users",
            "list_users",
            tool_name_for_error="users_list",
            request=request,
        )
        if result is not None:
            return result
        users = payload.get("users", [])
        lines = [
            f"- {u.get('username')}@{u.get('ip')} | {'测试中' if u.get('running') else '空闲'} | 设备: {', '.join(u.get('devices') or []) or '-'}"
            for u in users[:10]
        ]
        text = f"在线用户 {payload.get('total', len(users))} 个。\n" + "\n".join(lines)
        return ToolResult(
            success=True, tool_name="users_list",
            data={"users": users, "total": payload.get("total", len(users))},
            formatted_text=text, kind="table", page="users",
            entities={"users": [u.get("username", "") for u in users[:8]]},
        )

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
            "ai_enabled": bool((config.get("ai_models") or {}).get("enabled")),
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
            f"{profile.get('name') or '部门'} Redmine 统计：配置用户 {summary.get('user_count', 0)}，"
            f"未 Close {summary.get('open_count', 0)}，待回复 {summary.get('waiting_my_reply', 0)}，"
            f"超阈值未回复 {summary.get('no_reply_3_days', 0)}。",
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

    # ==================== Router Function Caller ====================

    async def _call_router_function(
        self, tool: AgentTool, session: Any, request: Any, params: dict[str, Any]
    ) -> ToolResult:
        """通过 executor_ref 调用 router 函数（实现见 route_invocation）。"""
        return await call_router_function(tool, session, request, params)

    def _build_call_kwargs(self, func: Any, tool: AgentTool, request: Any, params: dict[str, Any]) -> dict[str, Any]:
        """HTTP 模拟层参数绑定（实现见 route_invocation）。"""
        return build_call_kwargs(func, tool, request, params)


# ==================== Global Instance ====================

executor = ActionExecutor()
