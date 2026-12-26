"""Unit tests for the shared foundation.observability.log_slicing primitive."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from foundation.observability.log_slicing import (
    MAX_SLICE_LINES,
    clear_log_snippet_cache,
    dedupe_log_error_entries,
    extract_device_fatal_blocks,
    scan_log_file_snippets,
    slice_log_lines,
)


def setup_function() -> None:
    clear_log_snippet_cache()


def test_scan_log_file_snippets_records_line_ranges_and_redacts(tmp_path: Path) -> None:
    log_file = tmp_path / "device_logcat.log"
    log_file.write_text(
        "\n".join(
            [
                "01-01 00:00:01 I/Init: boot start",
                "01-01 00:00:02 I/Auth: Authorization: Bearer secret-token-1234567890",
                "01-01 00:00:03 E/AndroidRuntime: FATAL EXCEPTION: main",
                "01-01 00:00:04 E/AndroidRuntime: java.lang.NullPointerException",
                "01-01 00:00:05 I/Init: after crash",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    snippets = scan_log_file_snippets(log_file, keywords=[], max_snippets=4, redact=True)
    assert len(snippets) == 1
    first = snippets[0]
    assert first["line"] == 3
    assert first["start_line"] == 1
    assert first["end_line"] == 5
    assert "FATAL EXCEPTION" in first["excerpt"]
    assert "secret-token-1234567890" not in first["excerpt"]


def test_scan_log_file_snippets_uses_ttl_cache_and_isolates_copies(tmp_path: Path) -> None:
    log_file = tmp_path / "cached.log"
    log_file.write_text("line1\nFATAL EXCEPTION: boom\nline3\n", encoding="utf-8")

    first = scan_log_file_snippets(log_file, keywords=[], max_snippets=4)
    assert len(first) == 1
    first[0]["excerpt"] = "mutated-by-caller"

    with patch.object(Path, "open", side_effect=AssertionError("cache should have been hit")):
        second = scan_log_file_snippets(log_file, keywords=[], max_snippets=4)

    assert len(second) == 1
    assert "FATAL EXCEPTION" in second[0]["excerpt"]


def test_slice_log_lines_bounds_redacts_and_enforces_root(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    root.mkdir()
    log_file = root / "run.log"
    lines = [f"line-{idx}" for idx in range(1, MAX_SLICE_LINES + 40)]
    lines[1] = "Authorization: Bearer super-secret-value-999"
    log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    sliced = slice_log_lines(
        log_file,
        start_line=1,
        end_line=MAX_SLICE_LINES + 30,
        allowed_roots=[root],
    )
    assert sliced["start_line"] == 1
    assert sliced["end_line"] == MAX_SLICE_LINES
    assert sliced["total_lines"] == len(lines)
    assert "super-secret-value-999" not in sliced["excerpt"]

    outside = tmp_path / "outside.log"
    outside.write_text("nope\n", encoding="utf-8")
    with pytest.raises(ValueError, match="outside allowed roots"):
        slice_log_lines(outside, start_line=1, end_line=2, allowed_roots=[root])


def test_extract_device_fatal_blocks_and_dedupe_entries() -> None:
    log_text = "\n".join(
        [
            "01-01 00:00:01 I/Init: ok",
            "01-01 00:00:02 E/AndroidRuntime: FATAL EXCEPTION: main",
            "01-01 00:00:03 E/AndroidRuntime: Authorization: Bearer secret-xyz-987654321",
            "01-01 00:00:04 E/AndroidRuntime: java.lang.IllegalStateException: boom",
        ]
    )
    blocks = extract_device_fatal_blocks(
        log_text,
        max_blocks=3,
        window_lines=20,
        max_chars=500,
        include_android_runtime=False,
        redact=True,
    )
    assert len(blocks) == 1
    assert "FATAL EXCEPTION: main" in blocks[0]
    assert "secret-xyz-987654321" not in blocks[0]

    runtime_blocks = extract_device_fatal_blocks(
        log_text,
        max_blocks=None,
        window_lines=20,
        include_android_runtime=True,
    )
    assert len(runtime_blocks) == 2

    deduped = dedupe_log_error_entries(
        [
            "short",
            "FATAL EXCEPTION:   main\njava.lang.IllegalStateException: boom",
            "FATAL EXCEPTION: main   java.lang.IllegalStateException: boom",
        ],
        min_length=10,
        max_chars=40,
        max_items=5,
    )
    assert deduped["total_errors"] == 1
    assert len(deduped["errors"]) == 1
    assert len(deduped["errors"][0]) <= 40
