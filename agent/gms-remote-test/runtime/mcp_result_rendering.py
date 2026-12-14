"""Compact JSON envelopes and inventory output for the Agent MCP adapter.

Pure presentation only: no device/network/process calls, no authority changes.
The stdio server re-exports the historical private helper names for source-
and plugin-package compatibility.
"""

from __future__ import annotations

import json
from typing import Any


# Short next-action hints surfaced on failed envelopes so agents can react
# without consulting documentation. Keys are the CLI's documented exit codes.
_EXIT_HINTS = {
    2: "check usage with gms_rt_describe",
    3: "authenticate with the Agent Service Token: enroll once with "
    "gms_rt_agent_enroll (one-shot code from the web UI), then every call "
    "authenticates via GMS_AUTH_TOKEN_FILE — no password",
    4: "needs admin elevation — a human step: ask the user to run "
    "gms-rt-auth-elevate in their own CLI session (agents never hold "
    "admin credentials)",
    5: "conflict/busy or selection unavailable: check gms_rt_jobs_list and "
    "diagnostics, retry when free",
    6: "network/timeout: safe to retry (bounded)",
    7: "operation failed: inspect diagnostics",
}


def _prune_empty(value: Any) -> Any:
    """Recursively drop null / "" / [] / {} values from JSON payloads.

    Pure compaction: absence and emptiness carry the same information for
    API responses, and empty fields dominate the list endpoints (devices,
    jobs, reports) that agents poll most.
    """
    if isinstance(value, dict):
        pruned = {
            key: pruned_child
            for key, item in value.items()
            # Prune children first, then drop whatever became empty.
            for pruned_child in (_prune_empty(item),)
            if pruned_child not in (None, "", [], {})
        }
        return pruned
    if isinstance(value, list):
        return [_prune_empty(item) for item in value]
    return value


_DOCS_COMPACT_COMMANDS = ("gms-rt-system-docs",)
_INVENTORY_COMMANDS = {
    *_DOCS_COMPACT_COMMANDS,
    "gms-rt-devices-list",
    "gms-rt-cluster-devices",
    "gms-rt-cluster-workers",
    "gms-rt-jobs-list",
    "gms-rt-reports-list",
}


def _compact_docs(data: Any) -> Any:
    """Render /api/system/docs listings as one line per endpoint.

    The real controller returns ~97 entries (~24KB JSON). Agents need the
    method/path/description/skill mapping, not the JSON scaffolding; the
    line form is ~80% smaller and still machine-greppable. `params` arrays
    are folded into the description.
    """
    if not isinstance(data, dict):
        return data
    apis = data.get("apis")
    if not isinstance(apis, list) or not apis:
        return data
    lines = [
        f"# {len(apis)} endpoints | columns:"
        " method path | description | cli_command"
    ]
    for item in apis:
        if not isinstance(item, dict):
            continue
        method = str(item.get("method") or "?")
        path = str(item.get("path") or "?")
        desc = str(item.get("description") or "").replace("\n", " ").strip()
        params = item.get("params") or []
        if isinstance(params, list) and params:
            names = ",".join(
                str(p.get("name"))
                for p in params
                if isinstance(p, dict) and p.get("name")
            )
            if names:
                desc = f"{desc} ({names})".strip()
        skill = str(item.get("skill") or "").strip()
        line = f"{method} {path} | {desc}"
        if skill:
            line += f" | {skill}"
        lines.append(line)
    return "\n".join(lines)


_JOBS_COLUMNS = (
    "job_id | status | attempt | devices | module | case | created | finished | error"
)


def _job_row(job: dict[str, Any]) -> list[str]:
    """Extract the summary fields of one durable job for the line renderer."""
    request = job.get("request") or {}
    attempt = job.get("attempt") or {}
    if not isinstance(request, dict):
        request = {}
    if not isinstance(attempt, dict):
        attempt = {}
    devices = ",".join(request.get("devices") or []) or "-"
    error = str(job.get("error") or attempt.get("error") or "-")
    return [
        str(job.get("id") or "?"),
        str(job.get("status") or "?"),
        str(attempt.get("status") or "-"),
        devices,
        str(request.get("test_module") or request.get("module") or "-"),
        str(request.get("test_case") or request.get("case") or "-"),
        str(job.get("created_at") or "-"),
        str(job.get("finished_at") or attempt.get("finished_at") or "-"),
        error.replace("\n", " "),
    ]


def _compact_jobs_list(data: Any) -> Any:
    """Render gms-rt-jobs-list data as one line per job.

    The raw payload nests request/attempt/leases per job (~1KB each); agents
    polling "what is running / what finished" need id, state, device, module
    and error, which fits in one line (~1/8 the tokens).
    """
    if not isinstance(data, dict):
        return data
    jobs = data.get("jobs")
    if not isinstance(jobs, list):
        return data
    lines = [f"# {len(jobs)} jobs | columns: {_JOBS_COLUMNS}"]
    for job in jobs:
        if isinstance(job, dict):
            lines.append(" | ".join(_job_row(job)))
    return "\n".join(lines)


def _compact_job_single(data: Any) -> Any:
    """Trim a single-job payload (jobs-status / jobs-wait) to key fields."""
    if not isinstance(data, dict) or not data.get("id") or not data.get("status"):
        return data
    request = data.get("request") or {}
    attempt = data.get("attempt") or {}
    if not isinstance(request, dict):
        request = {}
    if not isinstance(attempt, dict):
        attempt = {}
    result = attempt.get("result") or {}
    if not isinstance(result, dict):
        result = {}
    trimmed: dict[str, Any] = {"id": data["id"], "status": data["status"]}
    if attempt.get("status"):
        trimmed["attempt_status"] = attempt["status"]
    if request.get("devices"):
        trimmed["devices"] = request["devices"]
    for key in ("test_module", "test_case"):
        if request.get(key):
            trimmed[key] = request[key]
    for key in ("created_at", "started_at", "finished_at"):
        if data.get(key):
            trimmed[key] = data[key]
    if data.get("error"):
        trimmed["error"] = data["error"]
    elif attempt.get("error"):
        trimmed["error"] = attempt["error"]
    if result.get("exit_code") is not None:
        trimmed["attempt_exit_code"] = result["exit_code"]
    if result.get("work_dir"):
        trimmed["work_dir"] = result["work_dir"]
    return trimmed


def _render_data_envelope(text: str, render: Any) -> str:
    """Apply a data-field renderer to a compacted envelope."""
    try:
        payload = json.loads(text)
    except ValueError:
        return text
    data = payload.get("data")
    rendered = render(data)
    if rendered is data:
        return text  # shape mismatch; keep the JSON form
    payload["data"] = rendered
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _compact_envelope(text: str, *, prune_empty: bool = True) -> str | None:
    """Compact a CLI JSON envelope for return as tool content.

    Returns None when the text is not a CLI envelope (caller falls back to
    the raw text). Drops the redundant command field and exit_code on
    success; keeps exit_code and diagnostics for errors and adds a short
    next-action hint for known exit codes. Inventory views can omit empty fields.
    """
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    if not isinstance(payload, dict) or "ok" not in payload:
        return None
    compact: dict[str, Any] = {"ok": payload.get("ok")}
    exit_code = payload.get("exit_code")
    if exit_code not in (None, 0):
        compact["exit_code"] = exit_code
        hint = _EXIT_HINTS.get(exit_code)
        if hint:
            compact["hint"] = hint
    for key in ("code", "next_actions", "data", "output", "diagnostics"):
        if key in payload:
            value = payload[key]
            compact[key] = _prune_empty(value) if key == "data" and prune_empty else value
    return json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
