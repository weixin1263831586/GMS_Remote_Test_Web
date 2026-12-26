"""Shared line-range log slicing and immutable snippet cache.

Lives in ``foundation/`` so automation convergence, Redmine analysis, and other
features can share one path-contained, redaction-safe log evidence primitive
without duplicating regex scanners or risking cross-feature import cycles.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from foundation.security.redaction import redact_sensitive_text
from foundation.storage.cache import TTLCache


MAX_LOG_FILE_BYTES = 2 * 1024 * 1024
MAX_SLICE_LINES = 120

LOGCAT_CRITICAL_RE = re.compile(
    r"(?:FATAL EXCEPTION|AndroidRuntime|tombstone|SIGSEGV|SIGABRT|avc:\s*denied|"
    r"SecurityException|NullPointerException|IllegalStateException|AssertionError)",
    re.IGNORECASE,
)

_LOG_SNIPPET_CACHE: TTLCache = TTLCache(ttl_seconds=600.0, max_entries=256)


def clear_log_snippet_cache() -> None:
    """Clear the process-local immutable log snippet cache (mainly for tests)."""
    _LOG_SNIPPET_CACHE.clear()


def scan_log_file_snippets(
    log_path: str | Path,
    *,
    keywords: list[str],
    max_snippets: int,
    max_file_bytes: int = MAX_LOG_FILE_BYTES,
    redact: bool = False,
) -> list[dict[str, Any]]:
    """Scan a log file for keyword/critical matches and return line-ranged snippets.

    Results are cached in an immutable-fingerprint ``TTLCache`` keyed by
    ``(realpath, st_size, st_mtime_ns, keywords, max_snippets, redact)``.
    """
    path = Path(log_path)
    try:
        st = path.stat()
        cache_key = (
            os.path.realpath(str(path)),
            int(st.st_size),
            int(st.st_mtime_ns),
            tuple(keywords),
            int(max_snippets),
            bool(redact),
        )
    except OSError:
        return []

    cached = _LOG_SNIPPET_CACHE.get(cache_key)
    if cached is not None:
        return [dict(item) for item in cached]

    try:
        with path.open("rb") as fh:
            raw = fh.read(max_file_bytes)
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
            m = LOGCAT_CRITICAL_RE.search(line)
            if m:
                matched_hint = m.group(0)
        if not matched_hint:
            continue

        start = max(0, idx - 3)
        end = min(len(lines), idx + 15)
        used_ranges.append((start, end))
        excerpt = "\n".join(lines[start:end])[:1200]
        if redact:
            excerpt = redact_sensitive_text(excerpt)
        snippets.append({
            "source": path.name,
            "line": idx + 1,
            "start_line": start + 1,
            "end_line": end,
            "matched_hint": matched_hint,
            "excerpt": excerpt,
        })

    _LOG_SNIPPET_CACHE.set(cache_key, [dict(item) for item in snippets])
    return snippets


def slice_log_lines(
    log_path: str | Path,
    start_line: int,
    end_line: int,
    *,
    allowed_roots: list[Path] | None = None,
    max_lines: int = MAX_SLICE_LINES,
    max_file_bytes: int = MAX_LOG_FILE_BYTES,
    redact: bool = True,
) -> dict[str, Any]:
    """Return verbatim log lines for a bounded 1-based line range without LLM rewriting."""
    path = Path(log_path)
    real_path = os.path.realpath(str(path))
    if allowed_roots is not None:
        permitted = False
        for root in allowed_roots:
            root_real = os.path.realpath(str(root))
            if real_path == root_real or real_path.startswith(root_real + os.sep):
                permitted = True
                break
        if not permitted:
            raise ValueError("log_path is outside allowed roots")
    if not path.is_file():
        raise FileNotFoundError(str(path))
    s_line = max(1, int(start_line))
    e_line = max(s_line, min(int(end_line), s_line + max(1, int(max_lines)) - 1))
    with path.open("rb") as fh:
        raw = fh.read(max_file_bytes)
    lines = raw.decode("utf-8", errors="replace").splitlines()
    total = len(lines)
    clamped_start = min(s_line, total + 1)
    clamped_end = min(e_line, total)
    sliced = lines[clamped_start - 1 : clamped_end] if clamped_start <= clamped_end else []
    excerpt = "\n".join(sliced)
    if redact and excerpt:
        excerpt = redact_sensitive_text(excerpt)
    return {
        "source": path.name,
        "start_line": clamped_start if sliced else 0,
        "end_line": clamped_end if sliced else 0,
        "total_lines": total,
        "excerpt": excerpt,
    }


def extract_device_fatal_blocks(
    log_content: str,
    *,
    max_blocks: int | None = None,
    window_lines: int = 20,
    max_chars: int | None = None,
    include_android_runtime: bool = False,
    redact: bool = False,
) -> list[str]:
    """Extract bounded device crash/fatal blocks from an in-memory log string.

    Shared by report analyzers so ``FATAL EXCEPTION`` / ``AndroidRuntime``
    stack-trace windowing and optional redaction live in one foundation primitive.
    """
    if not log_content:
        return []
    lines = log_content.splitlines()
    blocks: list[str] = []
    window = max(1, int(window_lines))
    for idx, line in enumerate(lines):
        if max_blocks is not None and len(blocks) >= max_blocks:
            break
        is_fatal = "FATAL EXCEPTION" in line
        is_runtime_err = (
            include_android_runtime
            and "AndroidRuntime" in line
            and ("Exception" in line or "Error" in line)
        )
        if not (is_fatal or is_runtime_err):
            continue
        block = "\n".join(lines[idx : min(idx + window, len(lines))]).strip()
        if not block:
            continue
        if max_chars is not None:
            block = block[:max_chars]
        if redact:
            block = redact_sensitive_text(block)
        blocks.append(block)
    return blocks


def dedupe_log_error_entries(
    errors: Iterable[str],
    *,
    min_length: int = 1,
    max_chars: int = 800,
    max_items: int = 50,
    max_input_items: int | None = None,
) -> dict[str, Any]:
    """Normalize whitespace, deduplicate, and bound extracted log error strings."""
    seen: set[str] = set()
    unique: list[str] = []
    for idx, error in enumerate(errors):
        if max_input_items is not None and idx >= max_input_items:
            break
        key = re.sub(r"\s+", " ", error).strip()
        if len(key) >= min_length and key not in seen:
            seen.add(key)
            unique.append(key[:max_chars])
    return {"errors": unique[:max_items], "total_errors": len(unique)}
