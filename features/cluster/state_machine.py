"""Validated state transitions for durable Cluster Jobs."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from foundation.task_runtime.lifecycle import (
    TaskKindContract,
    TaskPhase,
    TaskScope,
    is_terminal,
    register_task_kind,
    validate_transition,
)


# The contract is the single source of truth: transition checks, terminal and
# recovery handling all read the same table.
CLUSTER_JOB = register_task_kind(TaskKindContract(
    kind="cluster_job",
    scope=TaskScope.ACCOUNT,
    idempotent_updates=True,
    transitions={
        "assigned": {"dispatching", "stopping", "completed", "failed", "cancelled", "worker_lost"},
        "dispatching": {"running", "stopping", "completed", "failed", "cancelled", "worker_lost"},
        "running": {"stopping", "completed", "failed", "cancelled", "worker_lost"},
        "stopping": {"cancelled", "completed", "failed", "worker_lost"},
        # Worker 恢复时仅允许 worker_lost 转回 running，不创建新 Attempt。
        "worker_lost": {"running", "stopping", "completed", "failed", "cancelled"},
        "completed": set(),
        "failed": set(),
        "cancelled": set(),
    },
    phases={
        "assigned": TaskPhase.QUEUED,
        "dispatching": TaskPhase.RUNNING,
        "running": TaskPhase.RUNNING,
        "stopping": TaskPhase.STOPPING,
        "worker_lost": TaskPhase.UNKNOWN,
        "completed": TaskPhase.SUCCEEDED,
        "failed": TaskPhase.FAILED,
        "cancelled": TaskPhase.CANCELLED,
    },
    terminal=frozenset({"completed", "failed", "cancelled"}),
    resumable=frozenset({"assigned", "dispatching", "running", "stopping", "worker_lost"}),
    cancellable=frozenset({"assigned", "dispatching", "running", "worker_lost"}),
))


# Worker commands keep their own delivery machine. Firmware flashing, AOA,
# screenshots and every other device action run as one of these commands, so
# their lifecycle is this contract, including a late acknowledgement after a
# re-queue. The registry projection and the domain row use the same edges.
DEVICE_COMMAND = register_task_kind(TaskKindContract(
    kind="device_command",
    scope=TaskScope.ACCOUNT,
    transitions={
        # A Worker can acknowledge a command that has already been re-queued.
        "queued": {"delivered", "accepted", "running", "completed", "failed", "cancelled"},
        # An unacknowledged poll is re-queued; a remote Worker may report
        # running or a terminal state straight after delivery.
        "delivered": {"queued", "accepted", "running", "completed", "failed", "cancelled"},
        "accepted": {"running", "completed", "failed", "cancelled"},
        "running": {"completed", "failed", "cancelled"},
        "completed": set(),
        "failed": set(),
        "cancelled": set(),
    },
    phases={
        "queued": TaskPhase.QUEUED,
        "delivered": TaskPhase.QUEUED,
        "accepted": TaskPhase.RUNNING,
        "running": TaskPhase.RUNNING,
        "completed": TaskPhase.SUCCEEDED,
        "failed": TaskPhase.FAILED,
        "cancelled": TaskPhase.CANCELLED,
    },
    terminal=frozenset({"completed", "failed", "cancelled"}),
    resumable=frozenset({"delivered"}),
    cancellable=frozenset({"queued", "delivered", "accepted", "running"}),
))


# Worker host commands act on the Worker itself, not on a device: they restart
# the VNC bridge, rewrite the Worker config, browse its filesystem, refresh its
# inventory or move suite archives. No account owns that work, so those commands
# carry no account identity and are deployment-scoped. A command type listed
# here may also be issued for an account (suite extraction names an Owner and an
# Actor); it is then an account task, never both.
WORKER_HOST_COMMAND = register_task_kind(replace(
    DEVICE_COMMAND, kind="worker_host_command", scope=TaskScope.SYSTEM,
))

HOST_COMMANDS = frozenset({
    "adb_proxy", "check_vpn", "connect_vpn", "ensure_vnc", "file_browse",
    "get_config", "list_vpn_connections", "refresh_devices", "refresh_suites",
    "restart_vnc", "serial_console", "suite_action", "uninstall_agent",
    "update_config", "usbip_attach", "usbip_detach", "usbip_preflight",
})


class InvalidJobTransitionError(ValueError):
    pass


def validate_job_transition(from_status: str, to_status: str) -> None:
    if not validate_transition("cluster_job", from_status, to_status):
        raise InvalidJobTransitionError(
            f"invalid cluster job transition: {from_status or '<empty>'} -> {to_status}"
        )


def command_ack_applies(current: str, incoming: str) -> bool:
    """Whether an acknowledgement may rewrite this command row.

    A terminal row stays unchanged, including a repeated terminal status.
    The same non-terminal status may refresh ``result_json``. A legal
    contract edge applies, including a late report after re-queue.
    Redelivery is left to poll.
    """
    if is_terminal("device_command", current):
        return False
    if current == incoming:
        return True
    if current == "delivered" and incoming == "queued":
        return False
    return validate_transition("device_command", current, incoming)


def require_command_transition(current: str, target: str) -> None:
    """Reject a named device-command edge the contract does not allow."""
    if not validate_transition("device_command", current, target):
        raise ValueError(f"invalid device command transition: {current} -> {target}")


def command_owner_id(payload: dict[str, Any] | None, job_owner_id: str = "") -> str:
    """Resource owner of a device command: its payload owner, else its job's.

    Firmware flashing, AOA playback and every other device action are commands,
    so a command without an owner cannot be attributed to an account. A job
    command (``start_test``) carries no owner in its payload and takes the
    owning job's account instead.
    """
    owner = str((payload or {}).get("owner_id") or "").strip()
    return owner or str(job_owner_id or "").strip()

