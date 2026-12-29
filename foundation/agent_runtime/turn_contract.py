"""Unified turn result and model health contract for all Agent backends.

Shared by both the in-process ``foundation.ai.ModelGateway`` backend
(``features/assistant/native_runtime.py``) and external headless CLI bridges
(``features/assistant/kkagent_bridge.py``), eliminating cross-backend reverse
imports and unsynchronized module-level global state dicts.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any

from foundation.observability.timestamps import utc_iso


@dataclass
class AgentTurnResult:
    """Standardized result of one Agent reasoning/planning turn."""

    ok: bool
    text: str = ""
    session_id: str = ""
    error: str = ""
    tools_used: list[str] = field(default_factory=list)
    error_code: str = ""
    exit_confirmed: bool = True
    elapsed_ms: int = 0
    first_text_event_ms: int | None = None


class ModelHealthTracker:
    """Thread-safe tracker of the latest turn health for an Agent backend."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, str] = {"state": "unknown", "detail": "", "at": ""}

    def record(self, ok: bool, detail: str = "", error_code: str = "") -> None:
        with self._lock:
            self._state.update({
                "state": "ready" if ok else "failed",
                "detail": "" if ok else (detail or error_code or "turn failed"),
                "at": utc_iso(zulu=False),
            })

    def snapshot(self) -> dict[str, str]:
        with self._lock:
            return dict(self._state)

    def reset(self) -> None:
        with self._lock:
            self._state = {"state": "unknown", "detail": "", "at": ""}

    def as_availability_fields(self) -> dict[str, Any]:
        snap = self.snapshot()
        return {
            "model_state": snap["state"],
            "model_detail": snap["detail"],
            "model_checked_at": snap["at"],
        }
