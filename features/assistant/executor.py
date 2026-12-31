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
from features.test_execution import read_test_status
from features.users import owner_id_from_request
from foundation.config import config_manager
from foundation.security.redaction import redact_sensitive_text
from foundation.task_runtime.tasks import run_owned_thread
from foundation.web.error_model import ApiError, format_validation_errors

from .executor_domain_handlers import (
    _CATEGORY_LABELS as _CATEGORY_LABELS,
)
from .executor_domain_handlers import DomainQueryHandlersMixin
from .response import ToolResult, api_error_result, format_payload, http_error_result, internal_error_result
from .response import (
    json_body as _json_body,
)
from .route_invocation import (
    UNSUPPORTED_DIRECT_TOOLS,
    build_call_kwargs,
    cached_signature,
    call_router_function,
    enforce_handler_route_dependencies,
    enforce_route_dependencies,
    guarded_tool_call,
    unsupported_direct_tool_result,
)


logger = logging.getLogger(__name__)


# ==================== Executor ====================

class ActionExecutor(DomainQueryHandlersMixin):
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
            "workspace_quick_snapshot": self._query_workspace_quick_snapshot,
            "test_preflight_check": self._query_test_preflight_check,
            "automation_run_diagnose": self._query_automation_run_diagnose,
            "automation_run_retry": self._exec_automation_run_retry,
            "automation_retry_failed_cases": self._exec_automation_retry_failed_cases,
            "device_prepare_screen": self._exec_device_prepare_screen,
            "assistant_kkagent_handoff": self._query_kkagent_handoff,
            "assistant_preferences_get": self._query_owner_preferences,
            "assistant_preferences_set": self._update_owner_preferences,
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
        except HTTPException as exc:
            return http_error_result(tool_name, exc)
        except ApiError as exc:
            return api_error_result(tool_name, exc)
        if principal.role == "worker_service":
            return api_error_result(
                tool_name,
                ApiError.forbidden("Worker service accounts cannot use the assistant"),
            )

        # Test launches are durable ATS runs. Never let a generic Agent
        # tool invocation bypass their idempotency, retry or device lease.
        # Normal chat confirmations submit through plain_test_submission.
        if tool_name == "test_start":
            message = "请先生成普通测试计划并确认，通过自动工坊工作流启动测试。"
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
            async def _run_guarded_handler() -> ToolResult:
                await enforce_handler_route_dependencies(tool, request)
                return await handler(session, request, params)

            return await guarded_tool_call(
                tool_name, "执行", _run_guarded_handler()
            )

        if tool_name in UNSUPPORTED_DIRECT_TOOLS:
            return unsupported_direct_tool_result(tool)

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
                    raise ApiError.unauthenticated("Authenticated request context is required")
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
                        raise ApiError.unauthenticated("Route authorization context is required")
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
        except ApiError as exc:
            return api_error_result(tool_name_for_error or func_name, exc), {}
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
