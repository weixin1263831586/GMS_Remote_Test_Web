"""Unit tests for line-range log slicing, immutable snippet caching, and wake orchestration contract."""

from __future__ import annotations

import pytest

from features.automation.convergence_evidence import (
    _LOG_SNIPPET_CACHE,
    extract_log_evidence,
    slice_log_lines,
)
from features.automation.convergence_wake import build_wake_payload


def test_extract_log_evidence_includes_line_ranges_and_caches(tmp_path):
    _LOG_SNIPPET_CACHE.clear()
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_file = log_dir / "device_logcat_test_01.txt"
    lines = [f"line {i}" for i in range(1, 30)]
    lines[10] = "FATAL EXCEPTION: main NullPointerException in CtsCameraTest"
    log_file.write_text("\n".join(lines), encoding="utf-8")

    payload = {"log_dir": str(log_dir)}
    clusters = [{"module": "CtsCameraTest", "java_class_hints": ["CtsCameraTest"]}]

    first = extract_log_evidence(payload, clusters=clusters)
    assert first["has_logcat"] is True
    assert len(first["logcat_snippets"]) == 1
    snip = first["logcat_snippets"][0]
    assert snip["line"] == 11
    assert snip["start_line"] == 8
    assert snip["end_line"] == 25
    assert "FATAL EXCEPTION" in snip["excerpt"]

    # Second call hits immutable cache and returns independent copies.
    second = extract_log_evidence(payload, clusters=clusters)
    assert second["logcat_snippets"] == first["logcat_snippets"]


def test_slice_log_lines_enforces_containment_and_bounds(tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")

    log_file = allowed / "host_log.txt"
    log_file.write_text("a\nb\nc\nd\ne\n", encoding="utf-8")

    result = slice_log_lines(log_file, 2, 4, allowed_roots=[allowed])
    assert result["start_line"] == 2
    assert result["end_line"] == 4
    assert result["total_lines"] == 5
    assert result["excerpt"] == "b\nc\nd"

    with pytest.raises(ValueError):
        slice_log_lines(outside, 1, 2, allowed_roots=[allowed])


def test_build_wake_payload_includes_orchestration_contract():
    session = {
        "id": "conv-42",
        "name": "CTS Camera Convergence",
        "status": "awaiting_triage",
        "iteration_count": 2,
        "baseline_run_id": "run-base-1",
        "latest_run_id": "run-iter-2",
        "latest_report_id": "rep-2",
        "verified_modules": ["CtsMediaTestCases"],
        "baseline_failures": ["f1", "f2"],
        "current_failures": ["f1"],
        "latest_clusters": [
            {"cluster_id": "c1", "module": "CtsCameraTestCases", "count": 1, "signature": "NPE"},
        ],
    }
    wake = build_wake_payload(session, event="convergence.awaiting_triage")
    orch = wake["orchestration"]
    assert orch["scope_modules"] == ["CtsCameraTestCases"]
    assert "cts/" in orch["forbidden_zones"]
    assert orch["accepted_artifacts"]["baseline_run_id"] == "run-base-1"
    assert orch["accepted_artifacts"]["verified_modules"] == ["CtsMediaTestCases"]
    assert orch["merge_channel"] == "convergence_patch_proposal_api"
    assert orch["state_file_hint"] == ".orchestration/STATE.md"
