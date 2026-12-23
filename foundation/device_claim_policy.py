"""Unified device claim policy registry keyed by ``source_type``.

Single source of truth for per-``source_type`` TTL defaults, expiry risk
classification, restart reconciliation behavior, and force-release routing
across local locks, cluster jobs, automation reservations, and standalone
device/firmware operations.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


EXPIRY_RISK_SAFE_RELEASE = "safe_release"
EXPIRY_RISK_CONFIRM_EXIT = "confirm_exit"
EXPIRY_RISK_UNKNOWN = "unknown"
VALID_EXPIRY_RISKS = frozenset({
    EXPIRY_RISK_SAFE_RELEASE,
    EXPIRY_RISK_CONFIRM_EXIT,
    EXPIRY_RISK_UNKNOWN,
})

FORCE_RELEASE_DIRECT = "direct"
FORCE_RELEASE_AOA = "aoa_operation"
FORCE_RELEASE_FIRMWARE = "firmware_operation"
FORCE_RELEASE_RESERVATION = "reservation_operation"
FORCE_RELEASE_BLOCK = "block_with_guidance"

RECONCILE_NONE = "none"
RECONCILE_RESERVATION = "reservation"
RECONCILE_JOB = "job"
RECONCILE_TERMINAL_FIRMWARE = "terminal_firmware_isolate"
RECONCILE_STALE_LOCAL_ACTION = "stale_local_device_action"


@dataclass(frozen=True)
class ClaimPolicy:
    source_type: str
    label: str
    default_ttl_seconds: int
    expiry_risk: str
    force_release_mode: str
    reconcile_on_restart: str
    guidance_page: str = ""


_REGISTERED_POLICIES: tuple[ClaimPolicy, ...] = (
    # Safe-release locks (pure manual hold / read-only / reservation metadata before mutation)
    ClaimPolicy(
        source_type="local",
        label="本地手动锁定",
        default_ttl_seconds=1800,
        expiry_risk=EXPIRY_RISK_SAFE_RELEASE,
        force_release_mode=FORCE_RELEASE_DIRECT,
        reconcile_on_restart=RECONCILE_NONE,
        guidance_page="设备管理",
    ),
    ClaimPolicy(
        source_type="manual",
        label="手动锁定",
        default_ttl_seconds=1800,
        expiry_risk=EXPIRY_RISK_SAFE_RELEASE,
        force_release_mode=FORCE_RELEASE_DIRECT,
        reconcile_on_restart=RECONCILE_NONE,
        guidance_page="设备管理",
    ),
    ClaimPolicy(
        source_type="read_only",
        label="只读检查",
        default_ttl_seconds=300,
        expiry_risk=EXPIRY_RISK_SAFE_RELEASE,
        force_release_mode=FORCE_RELEASE_DIRECT,
        reconcile_on_restart=RECONCILE_NONE,
        guidance_page="设备管理",
    ),
    ClaimPolicy(
        source_type="read-only",
        label="只读检查",
        default_ttl_seconds=300,
        expiry_risk=EXPIRY_RISK_SAFE_RELEASE,
        force_release_mode=FORCE_RELEASE_DIRECT,
        reconcile_on_restart=RECONCILE_NONE,
        guidance_page="设备管理",
    ),
    ClaimPolicy(
        source_type="cluster-reservation",
        label="自动工坊预约",
        default_ttl_seconds=6 * 60 * 60,
        expiry_risk=EXPIRY_RISK_SAFE_RELEASE,
        force_release_mode=FORCE_RELEASE_RESERVATION,
        reconcile_on_restart=RECONCILE_RESERVATION,
        guidance_page="自动工坊 → 自动化任务",
    ),
    # Cluster execution claims
    ClaimPolicy(
        source_type="cluster-job",
        label="集群测试任务",
        default_ttl_seconds=120,
        expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
        force_release_mode=FORCE_RELEASE_BLOCK,
        reconcile_on_restart=RECONCILE_JOB,
        guidance_page="主机集群 / 测试界面",
    ),
    ClaimPolicy(
        source_type="cluster-firmware",
        label="独立固件烧写",
        default_ttl_seconds=6 * 60 * 60,
        expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
        force_release_mode=FORCE_RELEASE_FIRMWARE,
        reconcile_on_restart=RECONCILE_TERMINAL_FIRMWARE,
        guidance_page="设备管理",
    ),
    ClaimPolicy(
        source_type="cluster-device-action",
        label="集群设备操作",
        default_ttl_seconds=3600,
        expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
        force_release_mode=FORCE_RELEASE_AOA,
        reconcile_on_restart=RECONCILE_STALE_LOCAL_ACTION,
        guidance_page="设备管理 / 主机集群",
    ),
    ClaimPolicy(
        source_type="cluster-device-export",
        label="集群设备导出",
        default_ttl_seconds=3600,
        expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
        force_release_mode=FORCE_RELEASE_BLOCK,
        reconcile_on_restart=RECONCILE_NONE,
        guidance_page="主机集群",
    ),
    ClaimPolicy(
        source_type="cluster-usbip",
        label="集群 USB/IP 接入",
        default_ttl_seconds=3600,
        expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
        force_release_mode=FORCE_RELEASE_BLOCK,
        reconcile_on_restart=RECONCILE_NONE,
        guidance_page="设备管理",
    ),
    # Local high-risk mutation claims
    ClaimPolicy(
        source_type="local-bootloader-lock",
        label="Bootloader 锁定",
        default_ttl_seconds=1800,
        expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
        force_release_mode=FORCE_RELEASE_BLOCK,
        reconcile_on_restart=RECONCILE_NONE,
        guidance_page="设备管理",
    ),
    ClaimPolicy(
        source_type="local-bootloader-unlock",
        label="Bootloader 解锁",
        default_ttl_seconds=1800,
        expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
        force_release_mode=FORCE_RELEASE_BLOCK,
        reconcile_on_restart=RECONCILE_NONE,
        guidance_page="设备管理",
    ),
    ClaimPolicy(
        source_type="local-factory_reset",
        label="恢复出厂设置",
        default_ttl_seconds=1800,
        expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
        force_release_mode=FORCE_RELEASE_BLOCK,
        reconcile_on_restart=RECONCILE_NONE,
        guidance_page="设备管理",
    ),
    ClaimPolicy(
        source_type="firmware",
        label="本地固件烧写",
        default_ttl_seconds=3600,
        expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
        force_release_mode=FORCE_RELEASE_DIRECT,
        reconcile_on_restart=RECONCILE_NONE,
        guidance_page="测试界面",
    ),
    ClaimPolicy(
        source_type="gsi",
        label="本地 GSI 烧写",
        default_ttl_seconds=3600,
        expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
        force_release_mode=FORCE_RELEASE_DIRECT,
        reconcile_on_restart=RECONCILE_NONE,
        guidance_page="测试界面",
    ),
    ClaimPolicy(
        source_type="aoa",
        label="AOA 回放",
        default_ttl_seconds=3600,
        expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
        force_release_mode=FORCE_RELEASE_DIRECT,
        reconcile_on_restart=RECONCILE_NONE,
        guidance_page="设备管理",
    ),
    ClaimPolicy(
        source_type="aoa-stream-start",
        label="AOA 流启动",
        default_ttl_seconds=1800,
        expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
        force_release_mode=FORCE_RELEASE_DIRECT,
        reconcile_on_restart=RECONCILE_NONE,
        guidance_page="设备管理",
    ),
    ClaimPolicy(
        source_type="apk-deploy",
        label="APK 部署",
        default_ttl_seconds=1800,
        expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
        force_release_mode=FORCE_RELEASE_DIRECT,
        reconcile_on_restart=RECONCILE_NONE,
        guidance_page="测试界面",
    ),
    ClaimPolicy(
        source_type="debug-session",
        label="调试会话",
        default_ttl_seconds=1800,
        expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
        force_release_mode=FORCE_RELEASE_DIRECT,
        reconcile_on_restart=RECONCILE_NONE,
        guidance_page="设备管理",
    ),
    ClaimPolicy(
        source_type="device_action",
        label="设备操作",
        default_ttl_seconds=1800,
        expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
        force_release_mode=FORCE_RELEASE_DIRECT,
        reconcile_on_restart=RECONCILE_NONE,
        guidance_page="设备管理",
    ),
    ClaimPolicy(
        source_type="terminal",
        label="设备终端",
        default_ttl_seconds=1800,
        expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
        force_release_mode=FORCE_RELEASE_DIRECT,
        reconcile_on_restart=RECONCILE_NONE,
        guidance_page="主机终端",
    ),
    ClaimPolicy(
        source_type="test",
        label="本地测试",
        default_ttl_seconds=3600,
        expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
        force_release_mode=FORCE_RELEASE_DIRECT,
        reconcile_on_restart=RECONCILE_NONE,
        guidance_page="测试界面",
    ),
)

CLAIM_POLICIES: dict[str, ClaimPolicy] = {
    policy.source_type: policy for policy in _REGISTERED_POLICIES
}

_LOCAL_FALLBACK_POLICY = ClaimPolicy(
    source_type="local-*",
    label="本机设备操作",
    default_ttl_seconds=1800,
    expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
    force_release_mode=FORCE_RELEASE_DIRECT,
    reconcile_on_restart=RECONCILE_NONE,
    guidance_page="设备管理",
)

_CLUSTER_FALLBACK_POLICY = ClaimPolicy(
    source_type="cluster-*",
    label="集群操作",
    default_ttl_seconds=3600,
    expiry_risk=EXPIRY_RISK_CONFIRM_EXIT,
    force_release_mode=FORCE_RELEASE_BLOCK,
    reconcile_on_restart=RECONCILE_NONE,
    guidance_page="主机集群 / 自动工坊",
)

_UNKNOWN_FALLBACK_POLICY = ClaimPolicy(
    source_type="unknown",
    label="未知操作",
    default_ttl_seconds=1800,
    expiry_risk=EXPIRY_RISK_UNKNOWN,
    force_release_mode=FORCE_RELEASE_DIRECT,
    reconcile_on_restart=RECONCILE_NONE,
    guidance_page="设备管理",
)


def get_claim_policy(source_type: str | None) -> ClaimPolicy:
    """Resolve the unified claim policy for a ``source_type``."""
    normalized = str(source_type or "").strip().lower()
    if normalized in CLAIM_POLICIES:
        return CLAIM_POLICIES[normalized]
    if normalized.startswith("local-"):
        return _LOCAL_FALLBACK_POLICY
    if normalized.startswith("cluster-"):
        return _CLUSTER_FALLBACK_POLICY
    return _UNKNOWN_FALLBACK_POLICY


def classify_expiry_risk_from_policy(
    source_type: str | None,
    expiry_risk: str | None = None,
) -> str:
    """Resolve lease expiry policy from the unified registry, failing closed."""
    if expiry_risk is not None:
        candidate = str(expiry_risk).strip().lower()
        if candidate in VALID_EXPIRY_RISKS:
            return candidate
        return EXPIRY_RISK_UNKNOWN
    return get_claim_policy(source_type).expiry_risk


def describe_blocked_claim(device_id: str, active: dict[str, Any]) -> str:
    """Render an actionable Chinese conflict message from the claim policy."""
    source_type = str(active.get("source_type") or "")
    source_id = str(active.get("source_id") or "")
    task_id = str(active.get("task_id") or "")
    policy = get_claim_policy(source_type)

    if source_type in {"local-bootloader-lock", "local-bootloader-unlock"}:
        return f"设备 {device_id} 正执行 {policy.label}，请等待操作结束或进入审核释放"
    if source_type == "local-factory_reset":
        return f"设备 {device_id} 正执行 {policy.label}，请等待操作结束或进入审核释放"
    if source_id.startswith("reservation:") or source_type == "cluster-reservation":
        res_id = source_id.removeprefix("reservation:") or task_id
        suffix = f"（{res_id}）" if res_id else ""
        return f"设备 {device_id} 正由{policy.label}{suffix}占用，请前往「{policy.guidance_page}」取消对应任务"
    if source_id.startswith("job:") or source_type == "cluster-job":
        job_id = source_id.removeprefix("job:") or task_id
        suffix = f"（{job_id}）" if job_id else ""
        return f"设备 {device_id} 正由{policy.label}{suffix}占用，请前往「主机集群」或「测试界面」取消对应任务"
    if source_type == "cluster-firmware":
        op_id = source_id.removeprefix("operation:") or task_id
        suffix = f"（{op_id}）" if op_id else ""
        return f"设备 {device_id} 正由{policy.label}{suffix}占用，请等待操作结束或在「{policy.guidance_page}」中点击释放/审核释放"
    if source_type == "cluster-device-action":
        op_id = source_id.removeprefix("operation:") or task_id
        suffix = f"（{op_id}）" if op_id else ""
        return f"设备 {device_id} 正由{policy.label}{suffix}占用，请等待操作结束或前往「主机集群 / 自动工坊」取消对应任务"
    detail = source_id or task_id or source_type
    suffix = f"（{detail}）" if detail else ""
    return f"设备 {device_id} 正由{policy.label}{suffix}占用，请先取消对应任务或预约"


__all__ = [
    "CLAIM_POLICIES",
    "EXPIRY_RISK_CONFIRM_EXIT",
    "EXPIRY_RISK_SAFE_RELEASE",
    "EXPIRY_RISK_UNKNOWN",
    "FORCE_RELEASE_AOA",
    "FORCE_RELEASE_BLOCK",
    "FORCE_RELEASE_DIRECT",
    "FORCE_RELEASE_FIRMWARE",
    "FORCE_RELEASE_RESERVATION",
    "RECONCILE_JOB",
    "RECONCILE_NONE",
    "RECONCILE_RESERVATION",
    "RECONCILE_STALE_LOCAL_ACTION",
    "RECONCILE_TERMINAL_FIRMWARE",
    "VALID_EXPIRY_RISKS",
    "ClaimPolicy",
    "classify_expiry_risk_from_policy",
    "describe_blocked_claim",
    "get_claim_policy",
]
