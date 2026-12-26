"""Models for durable GMS ATS automation runs."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field

from foundation.observability.timestamps import utc_iso_precise as utc_now_iso
from foundation.task_runtime.lifecycle import (
    TaskKindContract,
    TaskPhase,
    TaskScope,
    register_task_kind,
    validate_transition,
)


RUN_STATUS_QUEUED = "queued"
RUN_STATUS_JENKINS_QUEUED = "jenkins_queued"
RUN_STATUS_JENKINS_BUILDING = "jenkins_building"
RUN_STATUS_ARTIFACT_READY = "artifact_ready"
RUN_STATUS_ARTIFACT_FETCHING = "artifact_fetching"
RUN_STATUS_WAITING_DEVICE = "waiting_device"
RUN_STATUS_DEVICE_LOCKED = "device_locked"
RUN_STATUS_FLASHING = "flashing"
RUN_STATUS_FLASH_COMPLETED = "flash_completed"
RUN_STATUS_POST_FLASH_VERIFYING = "post_flash_verifying"
RUN_STATUS_FLASH_VERIFIED = "flash_verified"
RUN_STATUS_GSI_FLASHING = "gsi_flashing"
RUN_STATUS_GSI_VERIFYING = "gsi_verifying"
RUN_STATUS_BOOTLOADER_PREPARING = "bootloader_preparing"
RUN_STATUS_BOOTLOADER_VERIFYING = "bootloader_verifying"
# AOA 恢复（ADR 0022）：user build 烧写后模拟 UI 打开 USB 调试。
RUN_STATUS_AOA_RECOVERING = "aoa_recovering"
RUN_STATUS_WIFI_CONNECTING = "wifi_connecting"
RUN_STATUS_TESTING = "testing"
RUN_STATUS_TEST_RUNNING = "test_running"
RUN_STATUS_REPORT_COLLECTING = "report_collecting"
RUN_STATUS_ANALYZING = "analyzing"
RUN_STATUS_REPORTING = "reporting"
RUN_STATUS_COMPLETED = "completed"
RUN_STATUS_CANCELLED = "cancelled"
RUN_STATUS_FAILED = "failed"
RUN_STATUS_JENKINS_FAILED = "jenkins_failed"
RUN_STATUS_ARTIFACT_MISSING = "artifact_missing"
RUN_STATUS_FLASH_FAILED = "flash_failed"
RUN_STATUS_AOA_FAILED = "aoa_failed"
RUN_STATUS_WIFI_FAILED = "wifi_failed"
RUN_STATUS_TEST_FAILED = "test_failed"
RUN_STATUS_ANALYSIS_FAILED = "analysis_failed"
RUN_STATUS_REPORTING_FAILED = "reporting_failed"

TERMINAL_STATUSES = {
    RUN_STATUS_COMPLETED,
    RUN_STATUS_CANCELLED,
    RUN_STATUS_FAILED,
    RUN_STATUS_JENKINS_FAILED,
    RUN_STATUS_ARTIFACT_MISSING,
    RUN_STATUS_FLASH_FAILED,
    RUN_STATUS_AOA_FAILED,
    RUN_STATUS_WIFI_FAILED,
    RUN_STATUS_TEST_FAILED,
    RUN_STATUS_ANALYSIS_FAILED,
    RUN_STATUS_REPORTING_FAILED,
}

RESUME_DEVICE_TARGET_STAGES = frozenset({
    RUN_STATUS_FLASHING,
    RUN_STATUS_AOA_RECOVERING,
    RUN_STATUS_POST_FLASH_VERIFYING,
    RUN_STATUS_GSI_FLASHING,
    RUN_STATUS_GSI_VERIFYING,
    RUN_STATUS_BOOTLOADER_PREPARING,
    RUN_STATUS_BOOTLOADER_VERIFYING,
    RUN_STATUS_WIFI_CONNECTING,
    RUN_STATUS_TESTING,
})

_RUN_FORWARD_TRANSITIONS = {
    RUN_STATUS_QUEUED: {RUN_STATUS_JENKINS_QUEUED, RUN_STATUS_ARTIFACT_FETCHING, RUN_STATUS_WAITING_DEVICE, RUN_STATUS_ARTIFACT_MISSING},
    RUN_STATUS_ARTIFACT_FETCHING: {RUN_STATUS_WAITING_DEVICE, RUN_STATUS_ARTIFACT_MISSING},
    RUN_STATUS_JENKINS_QUEUED: {RUN_STATUS_JENKINS_BUILDING, RUN_STATUS_JENKINS_FAILED},
    RUN_STATUS_JENKINS_BUILDING: {RUN_STATUS_ARTIFACT_READY, RUN_STATUS_JENKINS_FAILED},
    RUN_STATUS_ARTIFACT_READY: {RUN_STATUS_ARTIFACT_FETCHING, RUN_STATUS_WAITING_DEVICE, RUN_STATUS_ARTIFACT_MISSING},
    RUN_STATUS_WAITING_DEVICE: {RUN_STATUS_DEVICE_LOCKED},
    RUN_STATUS_DEVICE_LOCKED: set(RESUME_DEVICE_TARGET_STAGES),
    RUN_STATUS_FLASHING: {RUN_STATUS_FLASH_COMPLETED, RUN_STATUS_FLASH_FAILED},
    RUN_STATUS_FLASH_COMPLETED: {RUN_STATUS_AOA_RECOVERING, RUN_STATUS_POST_FLASH_VERIFYING},
    RUN_STATUS_POST_FLASH_VERIFYING: {RUN_STATUS_FLASH_VERIFIED, RUN_STATUS_FLASH_FAILED},
    # Existing runs at flash_verified must also pass the new verification gate.
    # test_mode=skip (flash-only) runs finish at completed right after verification.
    RUN_STATUS_FLASH_VERIFIED: {RUN_STATUS_AOA_RECOVERING, RUN_STATUS_POST_FLASH_VERIFYING, RUN_STATUS_GSI_FLASHING, RUN_STATUS_BOOTLOADER_PREPARING, RUN_STATUS_WIFI_CONNECTING, RUN_STATUS_TESTING, RUN_STATUS_COMPLETED, RUN_STATUS_FLASH_FAILED},
    RUN_STATUS_GSI_FLASHING: {RUN_STATUS_GSI_VERIFYING, RUN_STATUS_FLASH_FAILED},
    RUN_STATUS_GSI_VERIFYING: {RUN_STATUS_FLASH_VERIFIED, RUN_STATUS_FLASH_FAILED},
    RUN_STATUS_BOOTLOADER_PREPARING: {RUN_STATUS_BOOTLOADER_VERIFYING, RUN_STATUS_FLASH_FAILED},
    RUN_STATUS_BOOTLOADER_VERIFYING: {RUN_STATUS_FLASH_VERIFIED, RUN_STATUS_FLASH_FAILED},
    RUN_STATUS_AOA_RECOVERING: {RUN_STATUS_POST_FLASH_VERIFYING, RUN_STATUS_AOA_FAILED},
    RUN_STATUS_WIFI_CONNECTING: {RUN_STATUS_TESTING, RUN_STATUS_COMPLETED, RUN_STATUS_WIFI_FAILED},
    RUN_STATUS_TESTING: {RUN_STATUS_TEST_RUNNING, RUN_STATUS_TEST_FAILED},
    RUN_STATUS_TEST_RUNNING: {RUN_STATUS_REPORT_COLLECTING, RUN_STATUS_TEST_FAILED},
    RUN_STATUS_REPORT_COLLECTING: {RUN_STATUS_ANALYZING, RUN_STATUS_TEST_FAILED},
    RUN_STATUS_ANALYZING: {RUN_STATUS_REPORTING, RUN_STATUS_ANALYSIS_FAILED},
    RUN_STATUS_REPORTING: {RUN_STATUS_COMPLETED, RUN_STATUS_REPORTING_FAILED},
}


def validate_run_transition(from_status: str, to_status: str) -> None:
    if not validate_transition("automation_run", from_status, to_status):
        raise ValueError(f"invalid automation run transition: {from_status} -> {to_status}")


# Registered after the forward table and terminal set it mirrors: the run kind
# keeps cancel/fail as allowed anywhere, so its cancellable set is the
# non-terminal statuses rather than a hand-written list.
AUTOMATION_RUN = register_task_kind(TaskKindContract(
    kind="automation_run",
    scope=TaskScope.ACCOUNT,
    idempotent_updates=True,
    transitions=_RUN_FORWARD_TRANSITIONS,
    phases={
        RUN_STATUS_QUEUED: TaskPhase.QUEUED,
        RUN_STATUS_JENKINS_QUEUED: TaskPhase.QUEUED,
        RUN_STATUS_ARTIFACT_FETCHING: TaskPhase.RUNNING,
        RUN_STATUS_JENKINS_BUILDING: TaskPhase.RUNNING,
        RUN_STATUS_ARTIFACT_READY: TaskPhase.RUNNING,
        RUN_STATUS_WAITING_DEVICE: TaskPhase.QUEUED,
        RUN_STATUS_DEVICE_LOCKED: TaskPhase.RUNNING,
        RUN_STATUS_FLASHING: TaskPhase.RUNNING,
        RUN_STATUS_FLASH_COMPLETED: TaskPhase.RUNNING,
        RUN_STATUS_POST_FLASH_VERIFYING: TaskPhase.RUNNING,
        RUN_STATUS_FLASH_VERIFIED: TaskPhase.RUNNING,
        RUN_STATUS_GSI_FLASHING: TaskPhase.RUNNING,
        RUN_STATUS_GSI_VERIFYING: TaskPhase.RUNNING,
        RUN_STATUS_BOOTLOADER_PREPARING: TaskPhase.RUNNING,
        RUN_STATUS_BOOTLOADER_VERIFYING: TaskPhase.RUNNING,
        RUN_STATUS_AOA_RECOVERING: TaskPhase.RUNNING,
        RUN_STATUS_WIFI_CONNECTING: TaskPhase.RUNNING,
        RUN_STATUS_TESTING: TaskPhase.RUNNING,
        RUN_STATUS_TEST_RUNNING: TaskPhase.RUNNING,
        RUN_STATUS_REPORT_COLLECTING: TaskPhase.RUNNING,
        RUN_STATUS_ANALYZING: TaskPhase.RUNNING,
        RUN_STATUS_REPORTING: TaskPhase.RUNNING,
        RUN_STATUS_COMPLETED: TaskPhase.SUCCEEDED,
        RUN_STATUS_CANCELLED: TaskPhase.CANCELLED,
        RUN_STATUS_FAILED: TaskPhase.FAILED,
        RUN_STATUS_JENKINS_FAILED: TaskPhase.FAILED,
        RUN_STATUS_ARTIFACT_MISSING: TaskPhase.FAILED,
        RUN_STATUS_FLASH_FAILED: TaskPhase.FAILED,
        RUN_STATUS_AOA_FAILED: TaskPhase.FAILED,
        RUN_STATUS_WIFI_FAILED: TaskPhase.FAILED,
        RUN_STATUS_TEST_FAILED: TaskPhase.FAILED,
        RUN_STATUS_ANALYSIS_FAILED: TaskPhase.FAILED,
        RUN_STATUS_REPORTING_FAILED: TaskPhase.FAILED,
    },
    terminal=frozenset(TERMINAL_STATUSES),
    # A run can fail or be cancelled from any stage, so those two are global
    # targets of the forward table rather than rows repeated per status.
    global_targets=frozenset({RUN_STATUS_CANCELLED, RUN_STATUS_FAILED}),
    # A run's stages hold Jenkins, device and flash resources, so a restarted
    # process resumes from the recorded stage instead of re-running the run.
    resumable=frozenset(set(_RUN_FORWARD_TRANSITIONS) - TERMINAL_STATUSES),
    cancellable=frozenset(set(_RUN_FORWARD_TRANSITIONS) - TERMINAL_STATUSES),
))


PREFLIGHT_TASK_STATUSES = frozenset(
    {"queued", "running", "stopping", "completed", "failed", "cancelled"}
)

AUTOMATION_PREFLIGHT = register_task_kind(TaskKindContract(
    kind="automation_preflight",
    scope=TaskScope.ACCOUNT,
    idempotent_updates=True,
    transitions={
        "queued": frozenset({"running", "stopping", "failed", "cancelled"}),
        "running": frozenset({"completed", "failed", "stopping"}),
        "stopping": frozenset({"cancelled", "completed", "failed"}),
        "completed": frozenset(),
        "failed": frozenset(),
        "cancelled": frozenset(),
    },
    phases={
        "queued": TaskPhase.QUEUED,
        "running": TaskPhase.RUNNING,
        "stopping": TaskPhase.STOPPING,
        "completed": TaskPhase.SUCCEEDED,
        "failed": TaskPhase.FAILED,
        "cancelled": TaskPhase.CANCELLED,
    },
    terminal=frozenset({"completed", "failed", "cancelled"}),
    global_targets=frozenset({"failed"}),
    resumable=frozenset(),
    cancellable=frozenset({"queued", "running", "stopping"}),
    progress_field="progress",
    startup_recovery=True,
))


def normalize_devices(devices: list[Any]) -> list[dict[str, Any]]:
    normalized = []
    for item in devices or []:
        if isinstance(item, str):
            serial = item.strip()
            if serial:
                normalized.append({"serial": serial})
        elif isinstance(item, dict):
            serial = str(item.get("serial") or item.get("device") or item.get("id") or "").strip()
            if serial:
                normalized.append({**item, "serial": serial})
    return normalized


class AutomationRunCreateRequest(BaseModel):
    profile_id: str = ""
    source_type: str = "manual"
    source_key: str = ""
    project: str = ""
    branch: str = ""
    gerrit_change_id: str = ""
    gerrit_patchset: str = ""
    gerrit_subject: str = ""
    owner: str = ""
    jenkins_job: str = ""
    artifact_url: str = ""
    artifact_path: str = ""
    devices: list[Any] = Field(default_factory=list)
    test_plan: dict[str, Any] = Field(default_factory=dict)

    def to_run_dict(self, run_id: str) -> dict[str, Any]:
        now = utc_now_iso()
        return {
            "id": run_id,
            "trace_id": run_id,
            "state_version": "1",
            "recovery_count": "0",
            "last_recovered_at": "",
            "source_type": self.source_type or "manual",
            "source_key": self.source_key,
            "profile_id": self.profile_id,
            "project": self.project,
            "branch": self.branch,
            "gerrit_change_id": self.gerrit_change_id,
            "gerrit_patchset": self.gerrit_patchset,
            "gerrit_subject": self.gerrit_subject,
            "owner": self.owner,
            # Identity is bound by the service or the test fixture that creates
            # the run; the request template never invents an acting principal.
            "created_by": "",
            "created_by_username": "",
            "status": RUN_STATUS_QUEUED,
            "current_stage": RUN_STATUS_QUEUED,
            "jenkins_job": self.jenkins_job,
            "jenkins_queue_url": "",
            "jenkins_build_number": "",
            "jenkins_build_url": "",
            "artifact_url": self.artifact_url,
            "artifact_path": self.artifact_path,
            "build_artifact_id": "",
            "worker_id": str((self.test_plan or {}).get("worker_id") or ""),
            "device_reservation_id": "",
            "flash_stage_id": "",
            "flash_command_id": "",
            "cluster_job_id": "",
            "attempt_id": "",
            "devices_json": json.dumps(normalize_devices(self.devices), ensure_ascii=False, separators=(",", ":")),
            "test_plan_json": json.dumps(self.test_plan or {}, ensure_ascii=False, separators=(",", ":")),
            "report_timestamp": "",
            "report_id": "",
            "result_json": "{}",
            "test_summary_json": "{}",
            "retry_of_run_id": "",
            "retry_root_run_id": "",
            "retry_index": "0",
            "retry_limit": "0",
            "not_before": "",
            "followup_state": "",
            "plan_id": "",
            "plan_batch_id": "",
            "error": "",
            "created_at": now,
            "updated_at": now,
            "started_at": "",
            "finished_at": "",
            "lease_owner": "",
            "lease_expires_at": "",
        }


class AutomationReservationReleaseRequest(BaseModel):
    """核对释放遗留预约的请求体。

    普通释放（空 body）只允许 completed 或待清理状态；明确核对
    （``acknowledge_unconfirmed``）方可解除 ``reconcile_required`` 的预留，
    此时必须填写核对依据。
    """

    acknowledge_unconfirmed: bool = False
    reason: str = Field(default="", max_length=500)
