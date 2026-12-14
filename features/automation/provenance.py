"""ATS-local immutable provenance capsule for the accepted test report.

No Cluster repository access or global foundation Port changes: execution
proofs remain owned by ATS, while Worker/Cluster only return their receipts.
Never persist credentials, arbitrary source paths, or command payloads here.
"""

from __future__ import annotations

import json
import re
from typing import Any


_SHA256 = re.compile(r"[a-f0-9]{64}\Z")


def report_provenance(run: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    """Bind exact run/attempt/report to verified firmware and device identity.

    Existing test-only ATS runs are allowed without a flash; a run that
    requests a flash must carry matching staged/command SHA256 and the
    post-flash boot/fingerprint attestation before accepting a report.
    """
    plan = json.loads(run.get("test_plan_json") or "{}")
    state = json.loads(run.get("result_json") or "{}")
    if not isinstance(plan, dict) or not isinstance(state, dict):
        raise ValueError("ATS run plan or result checkpoint is not an object")
    flash = plan.get("flash") or {}
    if not isinstance(flash, dict):
        raise ValueError("ATS firmware plan is malformed")
    build = state.get("build_receipt") or {}
    stage = state.get("flash_staging") or {}
    receipt = state.get("flash_receipt") or {}
    verified = state.get("post_flash") or {}
    if not all(isinstance(x, dict) for x in (build, stage, receipt, verified)):
        raise ValueError("ATS firmware execution evidence is malformed")
    mode = str(flash.get("mode") or "").lower()
    flashed = mode != "skip" and bool(
        flash or run.get("artifact_path") or run.get("artifact_url")
        or run.get("jenkins_job") or run.get("flash_command_id")
        or stage or receipt or build
    )
    evidence: dict[str, Any] = {
        "automation_run_id": str(run.get("id") or ""),
        "cluster_job_id": str(run.get("cluster_job_id") or ""),
        "attempt_id": str(run.get("attempt_id") or ""),
        "report_id": str(report.get("report_id") or report.get("timestamp") or ""),
        "worker_id": str(run.get("worker_id") or ""),
        "build_id": str(run.get("jenkins_build_number") or ""),
        "build_artifact_id": str(run.get("build_artifact_id") or ""),
        "gerrit_change_id": str(run.get("gerrit_change_id") or ""),
        "gerrit_patchset": str(run.get("gerrit_patchset") or ""),
        "flash_skipped": not flashed,
    }
    if not evidence["automation_run_id"] or not evidence["cluster_job_id"] or not evidence["attempt_id"] or not evidence["report_id"]:
        raise ValueError("ATS report lacks exact durable run, job, attempt or report identity")
    for name in ("automation_run_id", "cluster_job_id", "attempt_id"):
        if str(report.get(name) or "") != evidence[name]:
            raise ValueError(f"ATS report identity mismatch: {name}")
    if not flashed:
        if str(run.get("source_type") or "") == "auto_retry":
            # An automatic Retry is test-only, but cannot be detached from
            # the parent report, Worker, retry directory or firmware identity.
            origin = state.get("retry_origin") or {}
            if not isinstance(origin, dict):
                raise ValueError("ATS retry origin is malformed")
            required = ("run_id", "cluster_job_id", "attempt_id", "report_id",
                        "worker_id", "retry_dir")
            if any(not str(origin.get(name) or "") for name in required):
                raise ValueError("ATS retry origin lacks its parent report linkage")
            if (str(origin.get("run_id")) != str(run.get("retry_of_run_id") or "")
                    or str(origin.get("worker_id")) != evidence["worker_id"]
                    or str(origin.get("retry_dir")) != str(plan.get("retry_dir") or "")):
                raise ValueError("ATS retry lineage does not match its sealed parent")
            prior_fingerprint = str(origin.get("fingerprint") or "")
            expected_fingerprint = str(plan.get("retry_fingerprint") or "")
            if prior_fingerprint != expected_fingerprint:
                raise ValueError("ATS retry fingerprint differs from parent evidence")
            prior_sha = str(origin.get("firmware_sha256") or "").strip().lower()
            if prior_sha and not _SHA256.fullmatch(prior_sha):
                raise ValueError("ATS retry origin firmware SHA256 is malformed")
            evidence["retry_origin"] = {
                name: str(origin.get(name) or "") for name in
                (*required, "fingerprint", "firmware_sha256")
            }
        return evidence
    if receipt.get("skipped") is True:
        raise ValueError("ATS requested flash but execution receipt is marked skipped")
    fingerprints = [
        str(value or "").strip().lower() for value in (
            build.get("artifact_sha256"),
            state.get("firmware_sha256"),
            stage.get("firmware_sha256"),
            receipt.get("firmware_sha256"),
        ) if value
    ]
    if (not fingerprints or not all(_SHA256.fullmatch(value) for value in fingerprints)
            or len(set(fingerprints)) != 1):
        raise ValueError("ATS build/staging/flash firmware SHA256 evidence is missing or conflicting")
    command_id = str(run.get("flash_command_id") or receipt.get("command_id") or "")
    if not command_id or str(receipt.get("command_id") or "") != command_id:
        raise ValueError("ATS flash receipt is missing its correlated durable command")
    if stage and (str(stage.get("command_id") or "") != command_id):
        raise ValueError("ATS staging evidence is not correlated to the flash command")
    fingerprint = str(verified.get("fingerprint") or "").strip()
    if verified.get("verified") is not True or not fingerprint or verified.get("skipped") is True:
        raise ValueError("ATS flashed device fingerprint is not positively verified")
    evidence.update({
        "firmware_sha256": fingerprints[0],
        "flash_command_id": command_id,
        "device_fingerprint": fingerprint,
    })
    return evidence
