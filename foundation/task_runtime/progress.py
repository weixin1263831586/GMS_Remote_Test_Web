"""Stage progress over the existing fenced task event log.

Features declare their ordered stage IDs and labels. A stage is complete only
when the executor advances to another stage or commits success. Polling never
writes progress, and restart/cancellation retain the last observed stage.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from foundation.observability.timestamps import try_parse_utc, utc_now
from foundation.task_runtime.lifecycle import TaskPhase
from foundation.task_runtime.registry import TaskExecution, TaskRecord, TaskRegistry


class TaskStageReporter:
    """Publish sequential, real checkpoints using the existing execution fence."""

    def __init__(
        self, registry: TaskRegistry, task_id: str, owner_id: str,
        execution: TaskExecution, stages: Mapping[str, str], check: Callable[[], None],
    ):
        self.registry = registry
        self.task_id = task_id
        self.owner_id = owner_id
        self.execution = execution
        self.stages = tuple(stages)
        self.check = check
        self.entered: set[str] = set()
        self.current: str | None = None
        self.completed = 0

    def enter(self, stage: str, *, skipped: bool = False) -> None:
        self.check()
        if stage not in self.stages or stage in self.entered:
            raise ValueError(f"Invalid or repeated task stage: {stage}")
        if self.entered and self.stages.index(stage) <= max(
            self.stages.index(item) for item in self.entered
        ):
            raise ValueError(f"Task stage out of order: {stage}")
        completed = self.completed + int(self.current is not None) + int(skipped)
        self.registry.update(
            self.task_id, status="running",
            progress=100 * completed // len(self.stages),
            detail={"stage": stage, "stage_state": "skipped" if skipped else "running"},
            owner_id=self.owner_id, execution=self.execution,
        )
        self.entered.add(stage)
        self.completed = completed
        self.current = None if skipped else stage


def task_stage_snapshot(
    record: TaskRecord, events: Iterable[dict[str, Any]], stages: Mapping[str, str],
) -> dict[str, Any]:
    """Read-only, owner-scoped view of observed stage transitions and durations."""
    rows = {key: {"id": key, "label": label, "state": "waiting",
                  "started_at": None, "finished_at": None} for key, label in stages.items()}
    updated_at = try_parse_utc(record.updated_at)
    finished_at = try_parse_utc(record.finished_at)
    observed_at = finished_at or utc_now()
    current = None
    for event in events:
        at = try_parse_utc(event.get("at"))
        # The task record may have been read just before the next event committed.
        if at is None or (updated_at is not None and at > updated_at):
            continue
        detail = event.get("detail") or {}
        key, state = detail.get("stage"), detail.get("stage_state")
        if key not in rows or state not in {"running", "skipped"}:
            continue
        if current is not None:
            rows[current].update(state="passed", finished_at=event["at"])
        rows[key].update(state=state, started_at=event["at"],
                         finished_at=event["at"] if state == "skipped" else None)
        current = key if state == "running" else None
    if current is not None:
        terminal_state = {
            TaskPhase.SUCCEEDED: "passed", TaskPhase.FAILED: "failed",
            TaskPhase.CANCELLED: "cancelled", TaskPhase.STOPPING: "stopping",
        }.get(record.phase)
        if terminal_state:
            rows[current]["state"] = terminal_state
            if record.terminal:
                rows[current]["finished_at"] = record.finished_at
    for row in rows.values():
        start = try_parse_utc(row["started_at"])
        end = try_parse_utc(row["finished_at"]) or observed_at
        row["elapsed_seconds"] = max(0, int((end - start).total_seconds())) if start else None
    created = try_parse_utc(record.created_at)
    return {
        "stages": list(rows.values()),
        "current_stage": current,
        "elapsed_seconds": max(0, int((observed_at - created).total_seconds())) if created else None,
    }
