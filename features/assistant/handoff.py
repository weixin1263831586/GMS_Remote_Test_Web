"""Structured, sanitized context handoff from Web Personal Assistant to local kkagent.

Preserves the security boundary (Web Assistant never runs arbitrary host shell or
edits unindexed source trees) while allowing an engineer to transfer exact
session, ATS run, Cluster job, device, and diagnostic evidence into a local
``kkagent`` terminal equipped with ``gms-remote-test`` MCP/CLI tools.
"""

from __future__ import annotations

from typing import Any

from features.assistant.execution_diagnosis import diagnose_automation_run_data
from features.assistant.response import ToolResult
from features.users import owner_id_from_request
from foundation.security.redaction import redact_sensitive_data, redact_sensitive_text


_BOUNDARY_REASONS: dict[str, str] = {
    "python_version": "需要修改目标 Worker 宿主机 Python/PATH 环境并重启服务（超出 Web 沙箱权限）",
    "service_account_auth": "需要更新目标 Worker 宿主机上的服务账号凭据文件并重启服务",
    "dfs_ap_frequency": "需要调整实验室 Wi-Fi 路由器 5G DFS 信道（5260–5720 MHz）",
    "unrooted_device": "需要确认或刷入 userdebug / USER + vendor_boot-debug.img 以获得 adb root（uid=0）",
    "wifi_concurrency_firmware": "需要在构建机 Android 源码树定位 Wi-Fi 并发配置（p2p_supplicant_overlay.conf / config.xml）或反馈固件团队",
    "disk_full": "需要在目标 Worker 宿主机深度排查或归档大体积构建/套件产物",
}


def build_kkagent_handoff(
    session: dict[str, Any],
    *,
    run_id: str = "",
    owner_id: str = "",
    is_admin: bool = False,
) -> dict[str, Any]:
    """Build a redacted, self-contained kkagent handoff bundle for a Web Assistant session."""
    workspace = dict(session.get("workspace_context") or {})
    active = dict(session.get("active_run") or {})
    resolved_run_id = (
        str(run_id or "").strip()
        or str(active.get("automation_run_id") or "").strip()
        or str(workspace.get("automation_run_id") or "").strip()
    )
    resolved_job_id = (
        str(active.get("cluster_job_id") or "").strip()
        or str(workspace.get("cluster_job_id") or "").strip()
    )
    resolved_owner = str(owner_id or session.get("owner_id") or "")

    run_summary: dict[str, Any] = {}
    diagnosis: dict[str, Any] = {}
    if resolved_run_id:
        diag = diagnose_automation_run_data(
            resolved_run_id,
            owner_id=resolved_owner,
            is_admin=is_admin,
            cluster_job_id=resolved_job_id,
        )
        if diag.get("found"):
            diagnosis = {
                "findings": diag.get("findings") or [],
                "log_excerpt": diag.get("log_excerpt") or [],
            }
            resolved_job_id = str(diag.get("cluster_job_id") or resolved_job_id)
            run_summary = {
                "run_id": resolved_run_id,
                "cluster_job_id": resolved_job_id,
                "status": diag.get("status") or "",
                "worker_id": diag.get("worker_id") or workspace.get("worker_id") or "",
                "error": redact_sensitive_text(str(diag.get("error") or ""))[:400],
                "module_error": redact_sensitive_text(str(diag.get("module_error") or ""))[:400],
                "report_timestamp": diag.get("report_timestamp") or workspace.get("report_timestamp") or "",
            }

    recent_user_goals = [
        redact_sensitive_text(str(msg.get("content") or "").strip())[:300]
        for msg in (session.get("messages") or [])
        if msg.get("role") == "user" and str(msg.get("content") or "").strip()
    ][-3:]

    findings = diagnosis.get("findings") or []
    escalation_reasons = [
        _BOUNDARY_REASONS[str(item.get("category") or "")]
        for item in findings
        if str(item.get("category") or "") in _BOUNDARY_REASONS
    ]
    if not escalation_reasons:
        escalation_reasons = [
            "需要宿主 Shell、深度 Mobly/Tradefed 原始目录检索、跨机源码定位或受控单分区烧写等专家级排障能力",
        ]

    mcp_commands: list[str] = []
    if resolved_run_id:
        mcp_commands.append(f"gms-rt-automation-run --run-id {resolved_run_id} --json")
    if resolved_job_id:
        mcp_commands.append(
            f"# 可通过平台接口分页检索实时日志: GET /api/cluster/jobs/{resolved_job_id}/logs/slice?tail=true&limit=120"
        )
    if run_summary.get("worker_id"):
        mcp_commands.append("gms-rt-devices-list --json")

    prompt_lines = [
        "请接手来自 GMS Web 私人助理的排障与收口任务（已脱敏上下文）：",
        f"- Web 会话 ID: {session.get('session_id') or '-'}",
    ]
    if recent_user_goals:
        prompt_lines.append(f"- 用户原始目标: {recent_user_goals[-1]}")
    if run_summary:
        prompt_lines.append(
            f"- 自动工坊 Run: {run_summary.get('run_id')}（状态: {run_summary.get('status') or '-'}，"
            f"Worker: {run_summary.get('worker_id') or '-'}，"
            f"Cluster Job: {run_summary.get('cluster_job_id') or '-'}）"
        )
        if run_summary.get("report_timestamp"):
            prompt_lines.append(f"- 关联报告时间戳: {run_summary['report_timestamp']}")
        if run_summary.get("error"):
            prompt_lines.append(f"- 失败原因: {run_summary['error']}")
        if run_summary.get("module_error"):
            prompt_lines.append(f"- 模块异常: {run_summary['module_error']}")
    if findings:
        prompt_lines.append("- Web 助理已命中的自动诊断:")
        for item in findings[:4]:
            prompt_lines.append(f"  * {item.get('summary')}（建议: {item.get('action')}）")
    if diagnosis.get("log_excerpt"):
        prompt_lines.append("- 关键错误日志摘录:")
        for line in (diagnosis.get("log_excerpt") or [])[:5]:
            prompt_lines.append(f"  > {line}")
    prompt_lines.append(
        "- 协同约定: 修复环境/源码或重新跑测后，请尽量通过平台 ATS/Cluster 入口或标准套件结果目录产回，"
        "以便 Web 私人助理直接衔接报告分析与团队审计。"
    )

    bundle = {
        "session_id": str(session.get("session_id") or ""),
        "run_id": resolved_run_id,
        "cluster_job_id": resolved_job_id,
        "workspace": {
            key: workspace.get(key)
            for key in ("worker_id", "automation_run_id", "cluster_job_id", "report_timestamp", "suite_path")
            if workspace.get(key)
        },
        "recent_goals": recent_user_goals,
        "run_summary": run_summary,
        "diagnosis": diagnosis,
        "escalation_reasons": escalation_reasons,
        "suggested_commands": mcp_commands,
        "prompt_text": "\n".join(prompt_lines),
    }
    return redact_sensitive_data(bundle)


async def run_kkagent_handoff_tool(
    session: dict[str, Any],
    request: Any,
    params: dict[str, Any],
) -> ToolResult:
    """Assistant read-only tool generating a ready-to-paste local kkagent handoff bundle."""
    run_id = str(params.get("run_id") or "").strip()
    owner_id = owner_id_from_request(request)
    from features.auth import get_authenticated_user

    principal = get_authenticated_user(request)
    is_admin = bool(principal is not None and principal.role == "admin")
    bundle = build_kkagent_handoff(
        session,
        run_id=run_id,
        owner_id=owner_id,
        is_admin=is_admin,
    )
    lines = [
        "### kkagent 专家终端排障交接包（已脱敏）",
        "以下上下文可直接复制到本地 `kkagent`（配 `gms-remote-test` MCP/CLI）无缝接手排障；完成后新生成的 ATS Run 或报告会自动回流到 Web 平台：",
        "",
        "```text",
        bundle["prompt_text"],
        "```",
    ]
    if bundle.get("suggested_commands"):
        lines.append("")
        lines.append("**推荐首步核对命令**：")
        for cmd in bundle["suggested_commands"]:
            lines.append(f"- `{cmd}`")
    return ToolResult(
        success=True,
        tool_name="assistant_kkagent_handoff",
        data={"handoff": bundle},
        formatted_text="\n".join(lines),
        kind="detail",
        page="automation" if bundle.get("run_id") else "agent",
    )
