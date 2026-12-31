"""Post-run failure/incomplete log diagnosis and live execution progress digest."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from features.assistant.response import ToolResult
from features.users import owner_id_from_request
from foundation.security.redaction import redact_sensitive_text


_DIAGNOSIS_RULES: tuple[tuple[str, re.Pattern[str], str, str], ...] = (
    (
        "service_account_auth",
        re.compile(
            r"Invalid JWT Signature|failed service account authentication"
            r"|ANDROID_BUSINESS_LOGIC_SKIP_MODULE_DECORATOR_FAIL|APE_API_KEY",
            re.IGNORECASE,
        ),
        "GTS / BusinessLogic 服务账号密钥认证失败（APE_API_KEY 无效、已吊销或未加载）",
        "检查目标 Worker 服务的 APE_API_KEY 指向的 JSON 密钥是否为 Google Cloud 当前有效密钥（权限 0600），更新后重启 Worker 服务。",
    ),
    (
        "python_version",
        re.compile(
            r"Host Python3 version\s+[0-9.]+\s+is lower than.*minimum version\s+[0-9.]+"
            r"|PYTHON_VERSION_CHECK_DECORATOR_VERSION_NOT_MATCH",
            re.IGNORECASE,
        ),
        "目标 Worker 主机的默认 python3 版本低于测试模块要求的最低版本",
        "在目标 Worker 服务的 PATH 前置符合要求的 Python 3.12+ 目录（如 betocq/python/bin）并重启 Worker 服务。",
    ),
    (
        "dfs_ap_frequency",
        re.compile(
            r"betocq-5g-dfs-ap,\s*frequency\s*-\s*\d+\s*is not valid|WRONG_AP_FREQUENCY",
            re.IGNORECASE,
        ),
        "BeToCQ 5G DFS 路由器信道频点不在用例要求范围内（需 5260–5720 MHz DFS 频段）",
        "将 betocq-5g-dfs-ap 路由器的 5G 信道调整至 5260–5720 MHz（如信道 52 / 5260 MHz）并重启 AP 后，可点击「仅重测失败用例」。",
    ),
    (
        "module_not_found",
        re.compile(
            r"module not found in suite|No matched tradefed modules|testcases 目录中不存在",
            re.IGNORECASE,
        ),
        "所选测试套件中未找到目标测试模块",
        "核对套件类型与版本，确认模块名存在于 testcases/（支持目录、.config 与 .configv2），可用 suite_modules 查询候选名称。",
    ),
    (
        "device_offline",
        re.compile(
            r"DEVICE_UNAVAILABLE|device\s+'?[^'\s]+'?\s+not found|device offline|device unauthorized|adb.*failed",
            re.IGNORECASE,
        ),
        "目标设备离线、未授权或测试中途断开连接",
        "确认设备 USB 连接、ADB 授权状态与是否需要 AOA 恢复；确认在线后再发起重试。",
    ),
    (
        "disk_full",
        re.compile(r"No space left on device|ENOSPC", re.IGNORECASE),
        "Worker 主机磁盘空间不足",
        "调用 ops_disk_overview 排查占用，清理历史归档/临时文件后再重试。",
    ),
    (
        "worker_restarted",
        re.compile(r"Worker Agent restarted while the command was running|revoked", re.IGNORECASE),
        "测试执行期间 Worker 进程重启或设备占用锁被回收",
        "先确认 Worker 稳定在线及设备当前状态（是否残留子进程），确认干净后再重跑。",
    ),
    (
        "unrooted_device",
        re.compile(
            r"UnrootedDeviceError|adbd cannot run as root in production builds|only can run on rooted device",
            re.IGNORECASE,
        ),
        "设备不具备 adb root 权限（user 量产固件未合入调试 root 能力）",
        "若用于开发调测请刷入 userdebug 固件；若用于提交 Partner Approvals 认证，请刷入同源 USER 固件并替换 vendor_boot-debug.img，确认 ro.build.fingerprint 为 user/release-keys 且 adb root → uid=0 后发起全量重跑（不要 retry 旧指纹报告）。",
    ),
    (
        "wifi_concurrency_firmware",
        re.compile(
            r"Concurrency mode:\s*\d+\s*is not expected|MCC_2G_P2P_5G_STA|something is wrong with the firmware",
            re.IGNORECASE,
        ),
        "设备 Wi-Fi 固件/配置在 DFS/DBS STA + P2P 并发场景下信道组合不符预期（非测试环境配置问题）",
        "检查设备 /vendor/etc/wifi/p2p_supplicant_overlay.conf（p2p_no_go_freq 是否屏蔽了 DFS 信道）与 Android Wifi 配置 config_wifiEnableStaDfsChannelForPeerNetwork；建议使用「kkagent 排障交接包」在构建机源码侧深度定位或转交 Wi-Fi 固件团队。",
    ),
    (
        "network_timeout",
        re.compile(
            r"UnknownHostException|SocketTimeoutException|ConnectException|Failed to fetch business logic",
            re.IGNORECASE,
        ),
        "Worker 主机访问 Google BusinessLogic / 外部网络超时或不可达",
        "检查目标 Worker 主机的代理、VPN 与 DNS 连通性后重试。",
    ),
)

_LIVE_PROGRESS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\[Test\]\s+\S+\s+(?:PASS|FAIL|SKIP|ERROR)", re.IGNORECASE),
    re.compile(r"\b\d+/\d+\s+modules\s+completed\b", re.IGNORECASE),
    re.compile(r"(?:PASSED|FAILED|Total Tests)\s*:\s*\d+", re.IGNORECASE),
    re.compile(r"Aborting all tests[^\n]*", re.IGNORECASE),
    re.compile(r"\btest_[a-z0-9_]+\b.*(?:\b(?:PASS|FAIL|SKIP|ERROR)\b|\b\d+/\d+\b)", re.IGNORECASE),
    re.compile(r"(?:consecutively failed|Low success rate|BetoCqFunctionGroupTest|setup_class)[^\n]*", re.IGNORECASE),
    re.compile(r"(?:Start running test|Running module|Installing|Command \[\d+\] started)[^\n]*", re.IGNORECASE),
)


def classify_execution_diagnostics(
    error: str = "",
    module_error: str = "",
    log_tail: str = "",
) -> list[dict[str, str]]:
    """Classify concrete execution failure signatures into actionable findings."""
    combined = "\n".join(part for part in (error, module_error, log_tail) if part)
    if not combined.strip():
        return []
    findings: list[dict[str, str]] = []
    for category, pattern, summary, action in _DIAGNOSIS_RULES:
        match = pattern.search(combined)
        if match:
            findings.append({
                "category": category,
                "summary": summary,
                "action": action,
                "evidence": redact_sensitive_text(match.group(0))[:240],
            })
    return findings


def _extract_error_lines(log_tail: str, *, limit: int = 6) -> list[str]:
    """Pull the most informative error/warning lines from a bounded log tail."""
    if not log_tail:
        return []
    keywords = (
        "ERROR[",
        "Invalid JWT",
        "MobileHarnessException",
        "PYTHON_VERSION_CHECK",
        "5G DFS AP",
        "module not found",
        "No space left",
        "UnrootedDeviceError",
        "Concurrency mode:",
        "Low success rate",
        "⚠️ 模块未完成",
        "❌",
        "Caused by:",
    )
    picked: list[str] = []
    seen: set[str] = set()
    for raw_line in log_tail.splitlines():
        line = raw_line.strip()
        if not line or not any(token in line for token in keywords):
            continue
        compact = redact_sensitive_text(line)[:260]
        if compact in seen:
            continue
        seen.add(compact)
        picked.append(compact)
        if len(picked) >= limit:
            break
    return picked


def extract_live_progress_digest(recent_lines: list[str]) -> str:
    """Pick the most informative recent progress line from live Cluster job logs."""
    if not recent_lines:
        return ""
    for line in reversed(recent_lines):
        cleaned = " ".join(str(line or "").split())
        if not cleaned:
            continue
        for pat in _LIVE_PROGRESS_PATTERNS:
            if pat.search(cleaned):
                return redact_sensitive_text(cleaned)[:160]
    return ""


def diagnose_automation_run_data(
    run_id: str = "",
    *,
    owner_id: str = "",
    is_admin: bool = False,
    cluster_job_id: str = "",
) -> dict[str, Any]:
    """Gather owner-scoped ATS run summary + Cluster job log tail + root-cause hints."""
    run: dict[str, Any] | None = None
    if run_id:
        from features.automation import get_automation_service

        candidate = get_automation_service().get_run(run_id)
        if candidate:
            run_owner = str(candidate.get("created_by") or "")
            if is_admin or (owner_id and run_owner == owner_id):
                run = candidate
            else:
                return {"found": False, "error": "无权查看该自动工坊运行记录"}

    job_id = str(cluster_job_id or (run.get("cluster_job_id") if run else "") or "").strip()
    summary: dict[str, Any] = {}
    if run:
        try:
            parsed_summary = json.loads(run.get("test_summary_json") or "{}")
            if isinstance(parsed_summary, dict):
                summary = parsed_summary
        except (TypeError, ValueError):
            summary = {}

    stdout_tail = ""
    stderr_tail = ""
    if job_id:
        from features.cluster import read_job_live_progress, read_job_log_tail

        stdout_tail = read_job_log_tail(
            job_id, "stdout.log", owner_id=owner_id, is_admin=is_admin, max_bytes=8192
        )
        stderr_tail = read_job_log_tail(
            job_id, "stderr.log", owner_id=owner_id, is_admin=is_admin, max_bytes=4096
        )
        if not stdout_tail and not stderr_tail:
            live = read_job_live_progress(
                job_id, owner_id=owner_id, is_admin=is_admin, limit=60
            )
            recent = live.get("recent_lines") or []
            if recent:
                stdout_tail = "\n".join(recent)

    if not run and not stdout_tail and not stderr_tail:
        return {"found": False, "error": "未找到对应的自动工坊运行或集群任务日志"}

    error_text = str((run or {}).get("error") or "")
    module_error = str(summary.get("module_error") or "")
    combined_log = "\n".join(part for part in (stdout_tail, stderr_tail) if part)
    findings = classify_execution_diagnostics(error_text, module_error, combined_log)
    excerpt = _extract_error_lines(combined_log)

    return {
        "found": True,
        "run_id": str((run or {}).get("id") or run_id),
        "cluster_job_id": job_id,
        "status": str((run or {}).get("status") or ""),
        "current_stage": str((run or {}).get("current_stage") or ""),
        "error": redact_sensitive_text(error_text),
        "report_timestamp": str((run or {}).get("report_timestamp") or ""),
        "outcome": str(summary.get("outcome") or ""),
        "modules_done": summary.get("modules_done"),
        "modules_total": summary.get("modules_total"),
        "module_error": redact_sensitive_text(module_error),
        "findings": findings,
        "log_excerpt": excerpt,
    }


def format_auto_diagnosis_note(diag: dict[str, Any]) -> str:
    """Compact diagnosis addendum appended to failed/incomplete assistant notifications."""
    if not diag or not diag.get("found"):
        return ""
    findings = diag.get("findings") or []
    excerpt = diag.get("log_excerpt") or []
    if not findings and not excerpt:
        return ""
    parts = ["\n\n**自动诊断**："]
    for item in findings[:2]:
        parts.append(f"- 根因：{item['summary']}\n- 建议：{item['action']}")
    if not findings and excerpt:
        parts.append("- 关键日志：" + excerpt[0])
    return "\n".join(parts)


async def run_automation_diagnose_tool(
    session: dict[str, Any],
    request: Any,
    params: dict[str, Any],
) -> ToolResult:
    """Read-only assistant tool to diagnose a failed or incomplete ATS/Cluster run."""
    from features.auth import require_authenticated_user

    principal = require_authenticated_user(request)
    owner_id = str(principal.resource_owner_id or owner_id_from_request(request) or "")
    is_admin = principal.role == "admin"

    workspace = session.get("workspace_context") or {}
    active = session.get("active_run") or {}
    run_id = str(
        params.get("run_id")
        or params.get("automation_run_id")
        or workspace.get("automation_run_id")
        or active.get("automation_run_id")
        or ""
    ).strip()
    cluster_job_id = str(
        params.get("cluster_job_id")
        or workspace.get("cluster_job_id")
        or active.get("cluster_job_id")
        or ""
    ).strip()
    if not run_id and not cluster_job_id:
        return ToolResult(
            success=False,
            tool_name="automation_run_diagnose",
            error="请提供 run_id 或 cluster_job_id",
            formatted_text="请提供需要诊断的自动工坊 run_id 或集群任务 cluster_job_id。",
        )

    diag = await asyncio.to_thread(
        diagnose_automation_run_data,
        run_id,
        owner_id=owner_id,
        is_admin=is_admin,
        cluster_job_id=cluster_job_id,
    )
    if not diag.get("found"):
        err = str(diag.get("error") or "未找到目标运行记录")
        return ToolResult(
            success=False,
            tool_name="automation_run_diagnose",
            error=err,
            formatted_text=err,
        )

    lines = [
        f"### 运行诊断：{diag['run_id'] or diag['cluster_job_id']}",
        f"- 状态：`{diag['status'] or '-'}` · 用例结果：`{diag['outcome'] or 'unknown'}`",
    ]
    if diag.get("modules_total") is not None:
        lines.append(f"- 模块进度：`{diag.get('modules_done', 0)}/{diag.get('modules_total')}`")
    if diag.get("error"):
        lines.append(f"- 流程错误：{diag['error']}")
    if diag.get("module_error"):
        lines.append(f"- 模块异常：{diag['module_error']}")
    if diag.get("findings"):
        lines.append("- **识别到的根因与建议**：")
        for item in diag["findings"]:
            lines.append(f"  - {item['summary']}（证据：`{item['evidence']}`）→ {item['action']}")
    if diag.get("log_excerpt"):
        lines.append("- **关键日志摘录**：")
        for row in diag["log_excerpt"][:4]:
            lines.append(f"  - `{row}`")

    return ToolResult(
        success=True,
        tool_name="automation_run_diagnose",
        data=diag,
        formatted_text="\n".join(lines),
        kind="detail",
        page="automation",
    )
