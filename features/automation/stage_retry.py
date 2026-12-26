"""ATS-specific retry profiles backed by the public task retry contract.

These retries only cover safe polling/download/correlated device actions. A
flash, fresh build submission or test launch must never be retried here.
The error classifier and execution-fence check remain with the orchestrator.

The bounded policy lives in this domain because ATS stage names, budgets and
reconciliation requirements are the only consumers. The shared deadline
calculation stays in ``foundation.task_runtime.tasks.next_retry_at``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from foundation.task_runtime.tasks import next_retry_at


@dataclass(frozen=True, slots=True)
class BoundedStageRetryPolicy:
    """Attempt/delay budget for one ATS stage, validated at construction."""

    max_attempts: int
    delay_seconds: int
    reconcile_on_exhaustion: bool = False
    initial_delay_seconds: int | None = None

    def __post_init__(self) -> None:
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 60:
            raise ValueError("Stage retry max_attempts must be an integer from 1 to 60")
        if type(self.delay_seconds) is not int or not 1 <= self.delay_seconds <= 3600:
            raise ValueError("Stage retry delay_seconds must be an integer from 1 to 3600")
        if type(self.reconcile_on_exhaustion) is not bool:
            raise ValueError("Stage retry reconciliation policy must be boolean")
        if self.initial_delay_seconds is not None and (
            type(self.initial_delay_seconds) is not int
            or not 1 <= self.initial_delay_seconds <= self.delay_seconds
        ):
            raise ValueError(
                "Stage retry initial_delay_seconds must be an integer from 1 to delay_seconds"
            )

    def delay_for(self, attempts: int) -> int:
        if self.initial_delay_seconds is None:
            return self.delay_seconds
        step = max(0, int(attempts) - 1)
        return min(self.delay_seconds, self.initial_delay_seconds * (2 ** step))

    def next_at(self, now: datetime, *, attempts: int) -> datetime | None:
        return next_retry_at(
            now, attempts=attempts, max_attempts=self.max_attempts,
            delay=self.delay_for(attempts),
        )


_DEFAULTS: dict[str, BoundedStageRetryPolicy] = {
    "artifact_fetching": BoundedStageRetryPolicy(3, 30),
    "jenkins_building": BoundedStageRetryPolicy(6, 30, True),
    "wifi_connecting": BoundedStageRetryPolicy(3, 10, True),
    "report_collecting": BoundedStageRetryPolicy(60, 10),
}

# Bound user-selected budgets by the existing system safety envelope. They
# can reduce a budget but cannot create unbounded retries.
_ALLOWED_KEYS = frozenset(("max_attempts", "delay_seconds"))


def stage_retry_configuration() -> dict[str, dict[str, Any]]:
    """Expose the existing bounded policy to configuration clients."""
    return {
        stage: {
            "max_attempts": policy.max_attempts,
            "delay_seconds": policy.delay_seconds,
            "max_delay_seconds": 3600,
            "reconcile_on_exhaustion": policy.reconcile_on_exhaustion,
        }
        for stage, policy in _DEFAULTS.items()
    }


def validate_stage_retries(plan: dict[str, Any]) -> None:
    """Validate both interactive preflight and actual run submission."""
    configured = plan.get("stage_retries", {})
    if configured is None:
        return
    if not isinstance(configured, dict):
        raise ValueError("test_plan.stage_retries must be an object")
    unknown = set(configured) - set(_DEFAULTS)
    if unknown:
        raise ValueError("Unsupported ATS retry stages: " + ", ".join(sorted(unknown)))
    for stage, values in configured.items():
        if not isinstance(values, dict) or set(values) - _ALLOWED_KEYS:
            raise ValueError(f"stage_retries.{stage} only accepts max_attempts and delay_seconds")
        default = _DEFAULTS[stage]
        attempts = values.get("max_attempts", default.max_attempts)
        delay = values.get("delay_seconds", default.delay_seconds)
        # Only allow reducing the retry count and a bounded backoff, not
        # weakening the shared reconciliation requirement of a device stage.
        BoundedStageRetryPolicy(attempts, delay, default.reconcile_on_exhaustion)
        if attempts > default.max_attempts:
            raise ValueError(f"stage_retries.{stage}.max_attempts exceeds safe limit {default.max_attempts}")


def retry_policy_for(run: dict[str, Any]) -> BoundedStageRetryPolicy:
    """Resolve a sealed plan's policy for the current stage."""
    stage = str(run.get("status") or "")
    try:
        default = _DEFAULTS[stage]
    except KeyError as exc:
        raise ValueError(f"No shared ATS retry profile for stage {stage}") from exc
    try:
        plan = json.loads(run.get("test_plan_json") or "{}")
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid persisted ATS plan") from exc
    if not isinstance(plan, dict):
        raise ValueError("Persisted ATS plan must be an object")
    validate_stage_retries(plan)
    options = (plan.get("stage_retries") or {}).get(stage) or {}
    return BoundedStageRetryPolicy(
        options.get("max_attempts", default.max_attempts),
        options.get("delay_seconds", default.delay_seconds),
        default.reconcile_on_exhaustion,
    )
