"""Logcat/host-log evidence extraction and read-only SDK source lookup for convergence."""

from __future__ import annotations

import logging
import os
import posixpath
import re
import shlex
from pathlib import Path, PurePosixPath
from typing import Any


logger = logging.getLogger(__name__)

_MAX_SOURCE_LINES = 400
_MAX_LOG_SNIPPETS = 8
_MAX_LOG_FILE_BYTES = 2 * 1024 * 1024
_LOGCAT_CRITICAL_RE = re.compile(
    r"(?:FATAL EXCEPTION|AndroidRuntime|tombstone|SIGSEGV|SIGABRT|avc:\s*denied|SecurityException|NullPointerException|IllegalStateException|AssertionError)",
    re.IGNORECASE,
)
_FORBIDDEN_SOURCE_SEGMENTS = frozenset({
    ".env",
    ".git",
    "id_rsa",
    "id_ed25519",
    "authorized_keys",
})
_FORBIDDEN_SOURCE_SUFFIXES = (".pem", ".key", ".p12", ".jks", ".keystore")


def _normalize_error_list(raw: Any, *, limit: int = 12) -> list[str]:
    if isinstance(raw, dict):
        entries = raw.get("errors")
    elif isinstance(raw, list):
        entries = raw
    else:
        return []
    if not isinstance(entries, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in entries:
        if isinstance(item, dict):
            text = str(item.get("message") or item.get("error") or item.get("excerpt") or "").strip()
        else:
            text = str(item or "").strip()
        if not text:
            continue
        clipped = text[:800]
        if clipped not in seen:
            seen.add(clipped)
            out.append(clipped)
        if len(out) >= limit:
            break
    return out


def _collect_cluster_keywords(clusters: list[dict[str, Any]]) -> list[str]:
    keywords: list[str] = []
    seen: set[str] = set()
    for cluster in clusters[:8]:
        for hint in cluster.get("java_class_hints") or cluster.get("class_hints") or []:
            simple = str(hint).split(".")[-1].strip()
            if simple and len(simple) >= 4 and simple not in seen:
                seen.add(simple)
                keywords.append(simple)
        module = str(cluster.get("module") or "").strip()
        if module and len(module) >= 4 and module not in seen:
            seen.add(module)
            keywords.append(module)
        if len(keywords) >= 16:
            break
    return keywords


def _candidate_log_dirs(report_payload: dict[str, Any] | None) -> list[Path]:
    if not isinstance(report_payload, dict):
        return []
    dirs: list[Path] = []
    seen: set[str] = set()
    for key in ("log_dir", "inv_dir", "result_dir", "report_dir", "report_path"):
        raw = str(report_payload.get(key) or "").strip()
        if not raw:
            continue
        path = Path(raw)
        if path.is_file():
            path = path.parent
        if not path.is_dir():
            continue
        resolved = str(path.resolve())
        if resolved not in seen:
            seen.add(resolved)
            dirs.append(Path(resolved))
        # Tradefed commonly places device_logcat_test*.txt in sibling logs/ directory
        logs_dir = path / "logs"
        if logs_dir.is_dir():
            logs_resolved = str(logs_dir.resolve())
            if logs_resolved not in seen:
                seen.add(logs_resolved)
                dirs.append(Path(logs_resolved))
    return dirs


def _scan_log_file_snippets(
    log_path: Path,
    *,
    keywords: list[str],
    max_snippets: int,
) -> list[dict[str, Any]]:
    try:
        with log_path.open("rb") as fh:
            raw = fh.read(_MAX_LOG_FILE_BYTES)
    except OSError:
        return []
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if not lines:
        return []

    snippets: list[dict[str, Any]] = []
    used_ranges: list[tuple[int, int]] = []

    def _overlaps(idx: int) -> bool:
        return any(start <= idx <= end for start, end in used_ranges)

    for idx, line in enumerate(lines):
        if len(snippets) >= max_snippets:
            break
        if _overlaps(idx):
            continue
        matched_hint = ""
        for kw in keywords:
            if kw in line:
                matched_hint = kw
                break
        if not matched_hint:
            m = _LOGCAT_CRITICAL_RE.search(line)
            if m:
                matched_hint = m.group(0)
        if not matched_hint:
            continue

        start = max(0, idx - 3)
        end = min(len(lines), idx + 15)
        used_ranges.append((start, end))
        excerpt = "\n".join(lines[start:end])[:1200]
        snippets.append({
            "source": log_path.name,
            "line": idx + 1,
            "matched_hint": matched_hint,
            "excerpt": excerpt,
        })
    return snippets


def extract_log_evidence(
    report_payload: dict[str, Any] | None,
    *,
    clusters: list[dict[str, Any]],
    max_snippets: int = _MAX_LOG_SNIPPETS,
) -> dict[str, Any]:
    """Attach device logcat and host log evidence from report payload and on-disk logs."""
    device_errors = _normalize_error_list((report_payload or {}).get("device_log_errors"))
    host_errors = _normalize_error_list((report_payload or {}).get("host_log_errors"))
    snippets: list[dict[str, Any]] = []

    keywords = _collect_cluster_keywords(clusters)
    for base_dir in _candidate_log_dirs(report_payload):
        if len(snippets) >= max_snippets:
            break
        base_real = os.path.realpath(str(base_dir))
        try:
            entries = sorted(base_dir.rglob("*.txt"))
        except OSError:
            continue
        for entry in entries:
            if len(snippets) >= max_snippets:
                break
            name_lower = entry.name.lower()
            if not (
                name_lower.startswith("device_logcat_test")
                or name_lower.startswith("host_log")
                or "logcat" in name_lower
            ):
                continue
            entry_real = os.path.realpath(str(entry))
            if entry_real != base_real and not entry_real.startswith(base_real + os.sep):
                continue
            remaining = max_snippets - len(snippets)
            snippets.extend(_scan_log_file_snippets(entry, keywords=keywords, max_snippets=remaining))

    return {
        "device_log_errors": device_errors,
        "host_log_errors": host_errors,
        "logcat_snippets": snippets[:max_snippets],
        "has_logcat": bool(device_errors or snippets),
    }


def _extract_sdk_path_from_build(build_cfg: dict[str, Any]) -> str:
    params = build_cfg.get("parameters") if isinstance(build_cfg.get("parameters"), dict) else {}
    for container in (params, build_cfg):
        for key in ("sdk_path", "repo_dir", "workspace", "source_dir", "android_root"):
            val = str(container.get(key) or "").strip()
            if val:
                return val
    return ""


def build_sdk_source_context(
    base_run: dict[str, Any] | None,
    policy: dict[str, Any] | None,
    clusters: list[dict[str, Any]],
) -> dict[str, Any]:
    """Summarize SDK repository coordinates and candidate source lookup hints for the Agent."""
    plan = base_run.get("test_plan") if isinstance((base_run or {}).get("test_plan"), dict) else {}
    if not plan and isinstance((base_run or {}).get("test_plan_json"), str):
        import json

        try:
            parsed = json.loads(base_run["test_plan_json"])  # type: ignore[index]
            if isinstance(parsed, dict):
                plan = parsed
        except (TypeError, ValueError):
            plan = {}
    build_cfg = plan.get("build") if isinstance(plan.get("build"), dict) else {}
    sdk_source_id = str(build_cfg.get("sdk_source_id") or "").strip()
    sdk_revision = str(build_cfg.get("sdk_revision") or "").strip()
    server_id = str(build_cfg.get("server_id") or "").strip()
    sdk_path = _extract_sdk_path_from_build(build_cfg)
    allowed_prefixes = list((policy or {}).get("allowed_path_prefixes") or [])

    source_hints: list[dict[str, Any]] = []
    seen_hints: set[str] = set()
    for cluster in clusters[:8]:
        for cls_name in cluster.get("java_class_hints") or cluster.get("class_hints") or []:
            cls_str = str(cls_name).strip()
            if not cls_str or cls_str in seen_hints:
                continue
            seen_hints.add(cls_str)
            java_rel = cls_str.split("$", 1)[0].replace(".", "/") + ".java"
            simple_name = cls_str.split(".")[-1].split("$", 1)[0]
            source_hints.append({
                "cluster_id": cluster.get("cluster_id", ""),
                "class_name": cls_str,
                "candidate_java_suffix": java_rel,
                "suggested_search_query": simple_name,
            })
            if len(source_hints) >= 12:
                break

    return {
        "sdk_source_id": sdk_source_id,
        "sdk_revision": sdk_revision,
        "build_server_id": server_id,
        "sdk_path": sdk_path,
        "allowed_path_prefixes": allowed_prefixes,
        "can_read_via_convergence_source": bool(sdk_path and (server_id or Path(sdk_path).is_dir())),
        "can_search_via_sdk_tools": bool(sdk_source_id),
        "source_lookup_hints": source_hints,
    }


def validate_sdk_relative_path(rel_path: str) -> str:
    """Validate and normalize a workspace-relative SDK file path for read-only inspection."""
    raw = str(rel_path or "").strip().replace("\\", "/")
    if not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
        raise ValueError("path is required and must not contain control characters")
    if raw.startswith("/") or raw.startswith("~"):
        raise ValueError("path must be relative to the SDK root")
    normalized = posixpath.normpath(raw)
    if normalized in {".", ".."} or normalized.startswith("../") or "/../" in normalized:
        raise ValueError("path traversal outside SDK root is forbidden")
    parts = PurePosixPath(normalized).parts
    if any(part in _FORBIDDEN_SOURCE_SEGMENTS for part in parts):
        raise ValueError(f"Reading sensitive path '{normalized}' is not permitted")
    lower = normalized.lower()
    if any(lower.endswith(suffix) for suffix in _FORBIDDEN_SOURCE_SUFFIXES):
        raise ValueError(f"Reading sensitive key/certificate file '{normalized}' is not permitted")
    return normalized


def _slice_lines(text: str, *, start_line: int, end_line: int) -> tuple[str, int, int, bool]:
    lines = text.splitlines()
    total = len(lines)
    if total == 0:
        return "", 0, 0, False
    start_idx = max(0, start_line - 1)
    effective_end = min(total, end_line, start_line + _MAX_SOURCE_LINES - 1)
    if start_idx >= total:
        return "", total, total, False
    numbered = [f"{i + 1}: {lines[i]}" for i in range(start_idx, effective_end)]
    return "\n".join(numbered), total, effective_end, effective_end < total


def read_sdk_source_file(
    base_run: dict[str, Any],
    rel_path: str,
    *,
    start_line: int = 1,
    end_line: int = 200,
    automation_store: Any | None = None,
) -> dict[str, Any]:
    """Read a bounded slice of a source file from the session's local or SSH build SDK."""
    normalized = validate_sdk_relative_path(rel_path)
    if start_line < 1:
        raise ValueError("start_line must be >= 1")
    if end_line < start_line:
        raise ValueError("end_line must be >= start_line")
    capped_end = min(end_line, start_line + _MAX_SOURCE_LINES - 1)

    ctx = build_sdk_source_context(base_run, None, [])
    sdk_path = ctx["sdk_path"]
    server_id = ctx["build_server_id"]
    if not sdk_path:
        raise ValueError("Baseline run does not specify an SDK path (build.parameters.sdk_path)")

    # Mode 1: Local SDK directory (no remote SSH server_id, or local directory exists directly)
    if not server_id:
        root = Path(sdk_path).resolve()
        if not root.is_dir():
            raise LookupError(f"Local SDK root not found: {sdk_path}")
        target = (root / normalized).resolve()
        if target != root and not str(target).startswith(str(root) + os.sep):
            raise ValueError("Resolved path escapes SDK root")
        if not target.is_file():
            raise LookupError(f"SDK source file not found: {normalized}")
        raw_text = target.read_text(encoding="utf-8", errors="replace")
        content, total, actual_end, truncated = _slice_lines(
            raw_text, start_line=start_line, end_line=capped_end
        )
        return {
            "path": normalized,
            "start_line": start_line,
            "end_line": actual_end,
            "total_lines": total,
            "truncated": truncated,
            "source_mode": "local",
            "content": content,
        }

    # Mode 2: Remote SSH build server (reusing build service server definition + encrypted secret)
    from features.build import get_build_service
    from foundation.ssh_connection import open_ssh_connection

    build_svc = get_build_service()
    server = build_svc.store.get_server(server_id)
    if server is None:
        raise LookupError(f"Build server not found: {server_id}")

    server_copy = dict(server)
    if automation_store is not None and base_run.get("id"):
        try:
            secret = automation_store.get_run_secret(str(base_run["id"]), "build_server_password")
            if secret:
                server_copy["password"] = secret
        except Exception:
            logger.debug("No build_server_password secret for run %s", base_run.get("id"))

    remote_root = posixpath.normpath(sdk_path)
    remote_target = posixpath.normpath(posixpath.join(remote_root, normalized))
    if remote_target != remote_root and not remote_target.startswith(remote_root + "/"):
        raise ValueError("Resolved remote path escapes SDK root")

    connect_kwargs = build_svc.executor._connect_kwargs(server_copy)
    ssh = open_ssh_connection(**connect_kwargs)
    try:
        quoted = shlex.quote(remote_target)
        # Verify file exists, get total line count, and read bounded slice in one round-trip
        cmd = (
            f"test -f {quoted} && wc -l < {quoted} && printf '__GMS_SRC_SPLIT__\\n' "
            f"&& sed -n '{start_line},{capped_end}p' {quoted}"
        )
        _stdin, stdout, stderr = ssh.exec_command(cmd, timeout=20)
        exit_status = stdout.channel.recv_exit_status()
        out_text = stdout.read().decode("utf-8", errors="replace")
        err_text = stderr.read().decode("utf-8", errors="replace").strip()
        if exit_status != 0 or "__GMS_SRC_SPLIT__\n" not in out_text:
            raise LookupError(f"Remote SDK file not found or unreadable: {normalized} ({err_text or 'missing'})")
        count_part, body_part = out_text.split("__GMS_SRC_SPLIT__\n", 1)
        try:
            total = int(count_part.strip())
        except ValueError:
            total = 0
        body_lines = body_part.splitlines()
        numbered = [f"{start_line + idx}: {line}" for idx, line in enumerate(body_lines)]
        actual_end = start_line + len(body_lines) - 1 if body_lines else start_line - 1
        return {
            "path": normalized,
            "start_line": start_line,
            "end_line": max(0, actual_end),
            "total_lines": total,
            "truncated": actual_end < total if total else False,
            "source_mode": "ssh",
            "build_server_id": server_id,
            "content": "\n".join(numbered),
        }
    finally:
        ssh.close()
