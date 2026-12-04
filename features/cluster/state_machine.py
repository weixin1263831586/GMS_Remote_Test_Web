"""Validated state transitions for durable Cluster Jobs."""

from __future__ import annotations

from foundation.task_lifecycle import TaskKindContract, TaskPhase, register_task_kind, validate_transition


# The contract is the single source of truth: transition checks, terminal and
# recovery handling all read the same table.
CLUSTER_JOB = register_task_kind(TaskKindContract(
    kind="cluster_job",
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


class InvalidJobTransitionError(ValueError):
    pass


def validate_job_transition(from_status: str, to_status: str) -> None:
    if not validate_transition("cluster_job", from_status, to_status):
        raise InvalidJobTransitionError(
            f"invalid cluster job transition: {from_status or '<empty>'} -> {to_status}"
        )
