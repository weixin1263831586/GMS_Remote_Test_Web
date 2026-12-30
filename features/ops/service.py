"""Ops service surface: singleton store plus resilient convenience helpers.

Cross-feature callers (automation worker, cluster watchdog) import these from
``features.ops`` — the feature public surface — never from this module
directly (ADR 0002). Helpers are fail-open: an ops-storage problem must not
stop the automation pipeline; it is logged and surfaced as an open event on
the next successful pass.
"""

from __future__ import annotations

import logging
from typing import Any

from foundation.config import settings
from foundation.ports.ops import IncidentResult
from foundation.storage.store_registry import process_store_registry

from .store import OPS_FLAG_PAUSED, OpsStore


logger = logging.getLogger(__name__)

_STORE_HOLDER = process_store_registry.register(
    "ops.store",
    lambda: OpsStore(settings.data_root / "ops/ops.sqlite3"),
)


def get_ops_store() -> OpsStore:
    return _STORE_HOLDER.get()


def reset_ops_store() -> None:
    """Test seam: drop the process singleton so tests can isolate storage."""
    _STORE_HOLDER.reset()


def advancement_paused() -> bool:
    """Whether the automation kill-switch currently pauses advancement.

    Fail-open by design: if the ops store cannot answer, log and continue so
    a broken ledger never wedges the pipeline silently. The failure is still
    visible via the automation worker log and this module's logger.
    """
    try:
        return get_ops_store().advancement_paused()
    except Exception:
        logger.exception("ops kill-switch check failed; advancement continues")
        return False


def set_advancement_paused(paused: bool, updated_by: str = "") -> dict[str, Any]:
    store = get_ops_store()
    # 开关与审计事件同库同事务不可行（flag 表与事件表分两把写锁），
    # 但审计写入失败必须回滚开关读取语义：先写审计，成功后再置位。
    result = store.record_incident(
        severity="info",
        kind="kill_switch",
        subject=updated_by,
        dedup_key=f"kill_switch:{bool(paused)}",
        message=(
            f"自动化推进已{'暂停（kill-switch 打开）' if paused else '恢复（kill-switch 关闭）'}"
            f"，操作人: {updated_by or 'unknown'}"
        ),
        suppress_minutes=0,
    )
    event = result.get("event") or {}
    if event.get("id"):
        # kill-switch 审计行是纯台账，不走告警投递闭环。
        try:
            store.mark_delivery_state(
                str(event["id"]), state="skipped", attempts=0
            )
        except Exception:
            logger.debug("kill-switch audit delivery-state mark failed", exc_info=True)
    store.set_flag(OPS_FLAG_PAUSED, bool(paused), updated_by=updated_by)
    return {
        "advancement_paused": bool(paused),
        "event_id": str(event.get("id", "")),
    }


def record_incident(
    *,
    severity: str,
    kind: str,
    message: str,
    subject: str = '',
    dedup_key: str = '',
    next_actions: list[dict[str, Any]] | None = None,
    suppress_minutes: int = 60,
    dedup_forever: bool = False,
) -> IncidentResult:
    """Record an incident without interrupting watchdog execution."""
    try:
        return get_ops_store().record_incident(
            severity=severity, kind=kind, message=message, subject=subject,
            dedup_key=dedup_key, next_actions=next_actions,
            suppress_minutes=suppress_minutes, dedup_forever=dedup_forever,
        )
    except Exception:
        logger.exception("ops incident recording failed")
        return {"event": None, "suppressed": True}
