"""Access port for run-scoped structured system events.

Controller and Worker components record key operational events (command
lifecycle, staging, flash/recovery, recovery receipts) through this seam so
they appear under one automation run without coupling the cluster feature to
automation storage. The automation feature registers the recorder at startup;
an unconfigured or failing recorder never blocks the calling operation.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, TypedDict


logger = logging.getLogger(__name__)


class RunSystemEvent(TypedDict):
    run_id: str
    trace_id: str
    component: str
    stage: str
    level: str
    source: str
    message: str
    payload: dict[str, Any]
    dedup_key: str


RunSystemEventRecorder = Callable[..., Any]

_recorder: RunSystemEventRecorder | None = None


def configure_run_system_event_recorder(
    recorder: RunSystemEventRecorder | None,
) -> None:
    """Register or clear the automation run system-event recorder."""
    global _recorder
    _recorder = recorder


def record_run_system_event(
    *,
    run_id: str,
    component: str,
    stage: str = '',
    level: str = 'info',
    source: str = '',
    message: str = '',
    payload: dict[str, Any] | None = None,
    trace_id: str = '',
    dedup_key: str = '',
) -> bool:
    """Persist one run-scoped event; returns False when unavailable or dropped.

    Recording is best effort by design: losing a diagnostic event must never
    fail a command dispatch, acknowledgement or device operation.
    """
    run_id = str(run_id or '').strip()
    if not run_id or _recorder is None:
        return False
    try:
        return bool(_recorder(
            run_id=run_id,
            component=component,
            stage=stage,
            level=level,
            source=source,
            message=message,
            payload=payload or {},
            trace_id=trace_id,
            dedup_key=dedup_key,
        ))
    except Exception:
        logger.warning("Run system-event recorder failed for %s", run_id, exc_info=True)
        return False
