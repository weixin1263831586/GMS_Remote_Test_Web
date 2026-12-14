"""Shared, bounded retry policy for recoverable task stages.

This layer only calculates the next eligible attempt. Callers must persist
the checkpoint using their own execution fence and reconcile any uncertain
remote side effect before invoking it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from foundation.tasks import next_retry_at


@dataclass(frozen=True, slots=True)
class BoundedStageRetryPolicy:
    max_attempts: int
    delay_seconds: int
    reconcile_on_exhaustion: bool = False

    def __post_init__(self) -> None:
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 60:
            raise ValueError("Stage retry max_attempts must be an integer from 1 to 60")
        if type(self.delay_seconds) is not int or not 1 <= self.delay_seconds <= 3600:
            raise ValueError("Stage retry delay_seconds must be an integer from 1 to 3600")
        if type(self.reconcile_on_exhaustion) is not bool:
            raise ValueError("Stage retry reconciliation policy must be boolean")

    def next_at(self, now: datetime, *, attempts: int) -> datetime | None:
        return next_retry_at(
            now, attempts=attempts, max_attempts=self.max_attempts,
            delay=self.delay_seconds,
        )
