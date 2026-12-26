"""Read-only recovery monitor for historical Agent test sessions."""

from __future__ import annotations

import asyncio
import logging

from features.assistant.failure_analysis import (
    _latest_report_for_client,
    _report_failed,
    _report_for_cluster_job,
)
from features.assistant.session_log import (
    _append_message,
    _append_step,
    active_monitor_step,
    clear_monitor_recovery,
    confirm_monitor_recovery,
    update_step,
)
from features.assistant.session_registry import (
    AgentRequestShim,
    _agent_monitor_tasks,
    _agent_sessions,
)
from features.assistant.session_registry import (
    finish_run_state as _finish_run_state,
)
from features.assistant.session_registry import (
    monitor_run_is_current as _monitor_run_is_current,
)
from features.assistant.session_registry import (
    save_session_anchor as _save_session_anchor,
)
from features.assistant.workspace import _is_local_worker_id
from foundation.ports.cluster import ACTIVE_JOB_STATUSES
from foundation.task_runtime.tasks import finish_keyed_task, run_owned_thread
from foundation.web.error_model import record_internal_error


logger = logging.getLogger(__name__)

async def _monitor_agent_run(
    session_id: str, request_shim: AgentRequestShim, monitor_token: str | None = None
) -> None:
    session = _agent_sessions.get(session_id)
    if not session:
        return

    plan = session.get("pending_plan") or session.get("active_run", {}).get("plan")
    # 恢复会话（Controller 重启后从锚点重建）没有持久化 plan（防凭据落盘），
    # 仅恢复只读状态与报告，绝不发起 Wi-Fi、测试、Retry 或独立诊断。
    # 非恢复会话无 plan 则无需监控。
    if not plan and not session.get("recovered"):
        return
    # Continued monitoring uses the owner stored when the run was started.
    report_owner_id = str(session.get("owner_id") or "")
    if not report_owner_id:
        return
    latest_report_timestamp = None
    baseline_report_timestamp = (session.get("active_run") or {}).get("baseline_report_timestamp")

    try:
        while True:
            if not _monitor_run_is_current(session, monitor_token):
                # 本轮监控已被替换：立即退出，不改任何共享状态。
                return
            active_run = session.get("active_run") or {}
            cluster_job_id = active_run.get("cluster_job_id") or ""
            if cluster_job_id:
                from foundation.ports import cluster as cluster_port

                cluster = cluster_port.get_cluster_service()
                job = await run_owned_thread(cluster_port.job_record, cluster, cluster_job_id)
                if not _monitor_run_is_current(session, monitor_token):
                    return
                if job:
                    # Presence of the background job proves tracking, not completion.
                    confirm_monitor_recovery(session, session.get("active_run") or {})
                while job and job.get("status") in ACTIVE_JOB_STATUSES:
                    await asyncio.sleep(3)
                    job = await run_owned_thread(cluster_port.job_record, cluster, cluster_job_id)
                if not _monitor_run_is_current(session, monitor_token):
                    # 长等待期间被新一轮监控替换：不再读结果/写步骤。
                    return
                if not job:
                    if _monitor_run_is_current(session, monitor_token):
                        clear_monitor_recovery(
                            session, session.get("active_run") or {},
                            status="warning", detail="恢复后读取集群任务失败。",
                        )
                        _finish_run_state(session, "error", monitor_token=monitor_token)
                        _append_step(session, "读取集群任务", "error", f"任务不存在: {cluster_job_id}")
                    return

                # A restored anchor may predate Worker reassignment. Reports
                # follow the attempt recorded by Cluster for the observed job.
                attempt_id = job.get("current_attempt_id") or active_run.get("attempt_id", "")
                report = None
                for _ in range(20):
                    report = await run_owned_thread(
                        _report_for_cluster_job,
                        cluster_job_id,
                        attempt_id,
                        str(report_owner_id or ""),
                    )
                    if report and report.get("status") != "collecting":
                        break
                    if job.get("status") != "completed" and not report:
                        break
                    await asyncio.sleep(1)
                if not _monitor_run_is_current(session, monitor_token):
                    return
                latest_report_timestamp = report.get("timestamp") if report else None
                job_failed = job.get("status") != "completed"
                failed = job_failed or _report_failed(report)
                step = active_monitor_step(session, active_run)
                if step and step.get("status") == "running":
                    update_step(session, step, "warning" if job.get("status") == "cancelled"
                                else "error" if job_failed else "done",
                                f"{cluster_job_id} / {job.get('status')}")
                _append_step(
                    session,
                    "读取集群测试结果",
                    "done" if not job_failed else "error",
                    f"{cluster_job_id} / {job.get('status')}"
                    + (f" / 报告 {latest_report_timestamp}" if latest_report_timestamp else " / 未生成报告"),
                    {"job": job, "report": report or {}},
                )
                if not _monitor_run_is_current(session, monitor_token):
                    # 已被新一轮监控替换：跳过 retry/分析/终态写入。
                    return

                workspace = session.setdefault("workspace_context", {})
                assigned_worker_id = job.get("assigned_worker_id", "")
                workspace.update({
                    "scope_mode": "single" if _is_local_worker_id(assigned_worker_id) else "cluster",
                    "worker_id": assigned_worker_id,
                    "cluster_job_id": cluster_job_id,
                    "attempt_id": attempt_id,
                    "report_timestamp": latest_report_timestamp or "",
                    "report_id": (report or {}).get("report_id", ""),
                    "artifact_id": (report or {}).get("artifact_id", ""),
                    "origin_page": "agent",
                })
                _save_session_anchor(session)

                # Historical Agent sessions are read-only observers. ATS owns
                # every new Wi-Fi action, retry and diagnostic task; recovery
                # must never re-dispatch an old operation with stale consent.
                if failed:
                    _append_message(
                        session, "assistant",
                        f"历史集群测试失败。任务：{cluster_job_id}，报告：{latest_report_timestamp or '未生成'}。"
                        "如需 Retry，请通过自动工坊创建新运行。",
                    )
                else:
                    _append_message(
                        session, "assistant",
                        f"集群测试完成。任务：{cluster_job_id}，报告：{latest_report_timestamp or '未生成'}",
                        data={
                            "cluster_job_id": cluster_job_id,
                            "attempt_id": attempt_id,
                            "report_timestamp": latest_report_timestamp or "",
                        },
                    )
                if _monitor_run_is_current(session, monitor_token):
                    _finish_run_state(session, "done", monitor_token=monitor_token)
                return

            # Older assistant runs lack a durable job ID. Only their saved
            # reports can be associated with this historical run.
            await asyncio.sleep(1)
            report = await run_owned_thread(
                _latest_report_for_client,
                report_owner_id, exclude_timestamp=baseline_report_timestamp
            )
            if not _monitor_run_is_current(session, monitor_token):
                # 等待期间被新一轮计划替换：跳过步骤/消息写入，终态与锚点清理由新任务负责。
                return
            step = active_monitor_step(session, session.get("active_run") or {})
            if step and step.get("status") == "running":
                update_step(session, step, "done" if report else "warning",
                            "测试执行已结束，已取得报告" if report else "测试已停止，未找到本次报告")
            if report:
                latest_report_timestamp = report.get("timestamp")
                failed = _report_failed(report)
                _append_step(
                    session,
                    "读取测试报告",
                    "done",
                    f"{latest_report_timestamp}，失败 {report.get('fail', 0)} / 总计 {report.get('total', 0)}",
                    {"report": report},
                )
            else:
                failed = False
                _append_step(session, "读取测试报告", "warning", "没有找到本次测试报告")

            if not _monitor_run_is_current(session, monitor_token):
                # 已被新一轮计划替换：不再改共享状态，终态与锚点清理由新任务负责。
                return

            if failed:
                _append_message(
                    session, "assistant",
                    f"历史测试存在失败，报告：{latest_report_timestamp or '未找到'}。"
                    "历史监控不会自动 Retry 或启动独立诊断；请在自动工坊中继续处理。",
                )
            else:
                _append_message(session, "assistant", f"测试完成，未检测到失败报告。最近报告：{latest_report_timestamp or '未找到'}")

            if _monitor_run_is_current(session, monitor_token):
                _finish_run_state(session, "done", monitor_token=monitor_token)
            return
    except asyncio.CancelledError:
        if _monitor_run_is_current(session, monitor_token):
            _finish_run_state(session, "cancelled", monitor_token=monitor_token)
            _append_step(session, "Agent 监控已停止", "warning", "用户取消了 Agent 后台监控")
        raise
    except Exception:
        if _monitor_run_is_current(session, monitor_token):
            _finish_run_state(session, "error", monitor_token=monitor_token)
            err = record_internal_error(logger, "Agent 监控", "[Agent] monitor failed")
            _append_step(session, "Agent 监控异常", "error", err)
            _append_message(session, "assistant", err)
        else:
            logger.debug("旧 Agent 监控任务被新一轮监控替换，跳过终态清理", exc_info=True)
    finally:
        # 只有任务表里登记的仍是自己时才移除，避免旧任务退出时误删新任务。
        finish_keyed_task(_agent_monitor_tasks, session_id, asyncio.current_task())


