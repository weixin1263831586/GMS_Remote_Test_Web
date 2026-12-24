"""Auto-wake Agent driver for convergence state transitions (Breakpoint 6).

Notifies an external MCP Agent (via webhook HTTP POST and/or local command hook)
whenever a convergence session transitions into an actionable state
(``awaiting_triage`` or ``ready_full_regression``), with per-transition
deduplication and cooldown so worker ticks never spam the Agent.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import threading
import time
import urllib.request
from typing import Any

from foundation.outbound import open_outbound, resolve_outbound_target
from foundation.processes import start_detached_process
from foundation.runtime_env import env_get


logger = logging.getLogger(__name__)

WAKEABLE_SESSION_STATUSES = frozenset({
    "awaiting_triage",
    "ready_full_regression",
})


def build_wake_payload(session: dict[str, Any], *, event: str) -> dict[str, Any]:
    """Construct a structured, Agent-actionable wake notification payload."""
    status = str(session.get("status") or "")
    clusters = list(session.get("latest_clusters") or [])
    if status == "ready_full_regression":
        next_sequence = [
            "gms_rt_convergence_status",
            "gms_rt_convergence_full_regression",
        ]
    else:
        next_sequence = [
            "gms_rt_convergence_evidence",
            "gms_rt_convergence_read_source",
            "gms_rt_convergence_propose_patch",
        ]
    scope_modules: list[str] = []
    for cluster in clusters[:5]:
        mod = str(cluster.get("module") or "").strip()
        if mod and mod not in scope_modules:
            scope_modules.append(mod)
    accepted_artifacts: dict[str, Any] = {
        "baseline_run_id": str(session.get("baseline_run_id") or session.get("latest_run_id") or ""),
        "latest_report_id": str(session.get("latest_report_id") or ""),
        "verified_modules": list(session.get("verified_modules") or []),
        "reuse_rule": "Reuse accepted baseline/report artifacts; do not rerun verified modules.",
    }
    return {
        "event": event,
        "session_id": str(session.get("id") or ""),
        "name": str(session.get("name") or ""),
        "status": status,
        "iteration_count": int(session.get("iteration_count") or 0),
        "baseline_failure_count": len(session.get("baseline_failures") or []),
        "current_failure_count": len(session.get("current_failures") or []),
        "latest_run_id": str(session.get("latest_run_id") or ""),
        "latest_report_id": str(session.get("latest_report_id") or ""),
        "evidence_endpoint": f"/api/automation/convergence/sessions/{session.get('id', '')}/evidence",
        "recommended_mcp_sequence": next_sequence,
        "orchestration": {
            "scope_modules": scope_modules,
            "forbidden_zones": [
                "cts/",
                "vts/",
                "gts/",
                "sts/",
                "test_suite_assertions",
                "setenforce 0",
                "@Ignore",
            ],
            "accepted_artifacts": accepted_artifacts,
            "merge_channel": "convergence_patch_proposal_api",
            "state_file_hint": env_get("GMS_CONVERGENCE_STATE_FILE_HINT") or ".orchestration/STATE.md",
        },
        "clusters_preview": [
            {
                "cluster_id": c.get("cluster_id", ""),
                "module": c.get("module", ""),
                "count": c.get("count", 0),
                "signature": c.get("signature", ""),
            }
            for c in clusters[:5]
        ],
    }


def _resolve_webhook_target(url: str):
    cleaned = str(url or "").strip()
    return resolve_outbound_target(cleaned)


class ConvergenceWakeDispatcher:
    """Thread-safe wake dispatcher with per-transition deduplication and cooldown."""

    def __init__(self, *, http_timeout_seconds: float = 5.0):
        self._lock = threading.Lock()
        self._history: dict[str, tuple[tuple[str, int, str, str], float]] = {}
        self._http_timeout_seconds = http_timeout_seconds

    @staticmethod
    def _fingerprint(session: dict[str, Any]) -> tuple[str, int, str, str]:
        return (
            str(session.get("status") or ""),
            int(session.get("iteration_count") or 0),
            str(session.get("latest_run_id") or ""),
            str(session.get("latest_report_id") or ""),
        )

    def should_dispatch(
        self,
        session: dict[str, Any],
        *,
        cooldown_seconds: int = 120,
        force: bool = False,
    ) -> tuple[bool, str]:
        status = str(session.get("status") or "")
        if status not in WAKEABLE_SESSION_STATUSES:
            return False, f"status_not_wakeable:{status}"
        if force:
            return True, "forced"
        sid = str(session.get("id") or "")
        fp = self._fingerprint(session)
        now = time.monotonic()
        with self._lock:
            prev = self._history.get(sid)
            if prev is not None:
                prev_fp, prev_ts = prev
                if prev_fp == fp:
                    return False, "duplicate_transition"
                if now - prev_ts < max(1, cooldown_seconds):
                    return False, "cooldown_active"
        return True, "ready"

    def _record_dispatched(self, session: dict[str, Any]) -> None:
        sid = str(session.get("id") or "")
        if not sid:
            return
        with self._lock:
            self._history[sid] = (self._fingerprint(session), time.monotonic())

    def dispatch(
        self,
        session: dict[str, Any],
        *,
        policy: dict[str, Any] | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        policy = policy or (session.get("policy") if isinstance(session.get("policy"), dict) else {})
        cooldown = int(policy.get("wake_cooldown_seconds") or 120)
        ok, reason = self.should_dispatch(session, cooldown_seconds=cooldown, force=force)
        status = str(session.get("status") or "")
        event = f"convergence.{status}" if status else "convergence.unknown"
        payload = build_wake_payload(session, event=event)
        if not ok:
            return {
                "dispatched": False,
                "reason": reason,
                "event": event,
                "channels": [],
                "payload": payload,
            }

        webhook_url = str(
            policy.get("wake_webhook_url")
            or env_get("GMS_CONVERGENCE_WAKE_WEBHOOK_URL", "")
            or ""
        ).strip()
        wake_command = str(env_get("GMS_CONVERGENCE_WAKE_COMMAND", "") or "").strip()
        channels: list[dict[str, Any]] = []

        if webhook_url:
            channels.append(self._post_webhook(webhook_url, payload))
        if wake_command:
            channels.append(self._spawn_command(wake_command, payload))

        if not channels:
            return {
                "dispatched": False,
                "reason": "no_wake_channel_configured",
                "event": event,
                "channels": [],
                "payload": payload,
            }

        any_ok = any(ch.get("ok") for ch in channels)
        if any_ok:
            self._record_dispatched(session)
        return {
            "dispatched": any_ok,
            "reason": "dispatched" if any_ok else "all_channels_failed",
            "event": event,
            "channels": channels,
            "payload": payload,
        }

    def _post_webhook(self, url: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            target = _resolve_webhook_target(url)
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            token = str(env_get("GMS_CONVERGENCE_WAKE_TOKEN", "") or "").strip()
            if token:
                headers["Authorization"] = f"Bearer {token}"
            req = urllib.request.Request(target.url, data=body, headers=headers, method="POST")
            with open_outbound(req, target, timeout=self._http_timeout_seconds) as resp:
                code = int(getattr(resp, "status", 200))
                return {"channel": "webhook", "ok": 200 <= code < 300, "status_code": code}
        except Exception as exc:
            logger.warning("[ConvergenceWake] webhook dispatch failed: %s", exc)
            return {"channel": "webhook", "ok": False, "error": str(exc)}

    @staticmethod
    def _spawn_command(command: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            argv = shlex.split(command)
            if not argv:
                return {"channel": "command", "ok": False, "error": "empty wake command"}
            child_env = os.environ.copy()
            child_env["GMS_CONVERGENCE_SESSION_ID"] = str(payload.get("session_id") or "")
            child_env["GMS_CONVERGENCE_EVENT"] = str(payload.get("event") or "")
            child_env["GMS_CONVERGENCE_STATUS"] = str(payload.get("status") or "")
            child_env["GMS_CONVERGENCE_PAYLOAD_JSON"] = json.dumps(payload, ensure_ascii=False)
            proc = start_detached_process(
                argv,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                name="convergence_wake",
                env=child_env,
            )
            return {"channel": "command", "ok": True, "pid": proc.pid}
        except Exception as exc:
            logger.warning("[ConvergenceWake] command hook failed: %s", exc)
            return {"channel": "command", "ok": False, "error": str(exc)}


default_wake_dispatcher = ConvergenceWakeDispatcher()
