"""Typed MCP adapters for bounded autonomous convergence sessions.

Agents authenticate with an Agent Service Token carrying ``automation.read``
and/or ``automation.convergence`` scopes. Session creation, policy changes,
and manual human approvals stay human-only on the Controller.
"""

from __future__ import annotations

import urllib.parse


def _segment(value: object, name: str) -> tuple[str, str | None]:
    text = str(value or "").strip()
    if not text or "/" in text or ".." in text:
        return "", f"{name} is required and must be a single path segment"
    return urllib.parse.quote(text, safe=""), None


def convergence_list_tool(call_api, arguments):
    params = {}
    if arguments.get("status"):
        params["status"] = str(arguments["status"]).strip()
    if "limit" in arguments:
        params["limit"] = int(arguments["limit"])
    return call_api("GET", "/automation/convergence/sessions", params=params or None)


def convergence_status_tool(call_api, arguments):
    sid, err = _segment(arguments.get("session_id"), "session_id")
    if err:
        return err, True
    params = {}
    if "sync" in arguments:
        params["sync"] = "true" if bool(arguments["sync"]) else "false"
    return call_api("GET", f"/automation/convergence/sessions/{sid}", params=params or None)


def convergence_evidence_tool(call_api, arguments):
    sid, err = _segment(arguments.get("session_id"), "session_id")
    if err:
        return err, True
    params = {}
    if arguments.get("cluster_id"):
        params["cluster_id"] = str(arguments["cluster_id"]).strip()
    return call_api("GET", f"/automation/convergence/sessions/{sid}/evidence", params=params or None)


def convergence_propose_patch_tool(call_api, arguments):
    sid, err = _segment(arguments.get("session_id"), "session_id")
    if err:
        return err, True
    summary = str(arguments.get("summary") or "").strip()
    if not summary:
        return "summary is required", True
    unified_diff = str(arguments.get("unified_diff") or "")
    gerrit_patch = arguments.get("gerrit_patch")
    if not unified_diff.strip() and not isinstance(gerrit_patch, dict):
        return "Either unified_diff or gerrit_patch must be provided", True

    body = {
        "summary": summary,
        "unified_diff": unified_diff,
        "verification_phase": str(arguments.get("verification_phase") or "targeted"),
        "rationale": str(arguments.get("rationale") or ""),
    }
    if isinstance(gerrit_patch, dict):
        body["gerrit_patch"] = gerrit_patch
    if isinstance(arguments.get("target_cluster_ids"), list):
        body["target_cluster_ids"] = [str(x) for x in arguments["target_cluster_ids"] if str(x).strip()]

    return call_api("POST", f"/automation/convergence/sessions/{sid}/proposals", body=body)


def convergence_full_regression_tool(call_api, arguments):
    sid, err = _segment(arguments.get("session_id"), "session_id")
    if err:
        return err, True
    return call_api("POST", f"/automation/convergence/sessions/{sid}/full-regression", body={})


def convergence_export_patches_tool(call_api, arguments):
    sid, err = _segment(arguments.get("session_id"), "session_id")
    if err:
        return err, True
    return call_api("GET", f"/automation/convergence/sessions/{sid}/export-patches")


def convergence_read_source_tool(call_api, arguments):
    sid, err = _segment(arguments.get("session_id"), "session_id")
    if err:
        return err, True
    rel_path = str(arguments.get("path") or "").strip()
    if not rel_path:
        return "path is required", True
    params: dict[str, object] = {"path": rel_path}
    if "start_line" in arguments and arguments["start_line"] is not None:
        params["start_line"] = int(arguments["start_line"])
    if "end_line" in arguments and arguments["end_line"] is not None:
        params["end_line"] = int(arguments["end_line"])
    return call_api("GET", f"/automation/convergence/sessions/{sid}/source", params=params)
