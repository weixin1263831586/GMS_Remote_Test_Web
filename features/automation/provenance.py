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


def device_preparation_evidence(run: dict[str, Any]) -> dict[str, Any]:
    """One proof gate for test admission and final report collection."""
    from foundation.devices.firmware_flash_policy import validate_gsi_execution_receipt

    from .plan_models import partition_expected_hashes

    plan = json.loads(run.get("test_plan_json") or "{}")
    state = json.loads(run.get("result_json") or "{}")
    gsi = plan.get("gsi")
    bootloader = plan.get("bootloader", "keep")
    if not gsi and bootloader == "keep":
        return {}
    devices = json.loads(run.get("devices_json") or "[]")
    if len(devices) != 1 or not devices[0].get("serial") or not devices[0].get("usb_port_path"):
        raise ValueError("ATS preparation has no frozen physical device identity")
    base = state.get("post_flash") or {}
    final = state.get("bootloader_verified") or state.get("gsi_verified") or base
    keys = ("fingerprint", "system_fingerprint", "vendor_fingerprint", "bootloader_locked")
    if (base.get("verified") is not True or final.get("verified") is not True
            or any(not final.get(key) for key in keys)
            or final["bootloader_locked"] not in {"0", "1"}
            or not base.get("vendor_fingerprint")
            or final["vendor_fingerprint"] != base["vendor_fingerprint"]):
        raise ValueError("ATS final device identity missing or inconsistent")
    evidence = {"device_identity": {key: devices[0][key] for key in ("serial", "usb_port_path")},
                "environment": {key: final[key] for key in keys[1:]},
                "device_fingerprint": final["fingerprint"]}
    if gsi:
        expected_hashes = partition_expected_hashes(plan, state)
        partition = state.get("gsi_receipt") or {}
        verified = state.get("gsi_verified") or {}
        recovery = state.get("gsi_recovery") or {}
        expected_system = gsi.get("system_fingerprint") if gsi.get("system_path") else base.get("system_fingerprint")
        system_ok = (
            bool(final.get("system_fingerprint"))
            if gsi.get("system_path") and not expected_system
            else bool(expected_system and final["system_fingerprint"] == expected_system)
        )
        if (not partition.get("command_id") or partition.get("sha256") != expected_hashes
                or partition.get("gki") != gsi.get("gki", True)
                or verified.get("verified") is not True or recovery.get("verified") is not True
                or not system_ok
                or final["bootloader_locked"] != "0"):
            raise ValueError("ATS GSI command, recovery or final environment proof is missing")
        receipt = validate_gsi_execution_receipt(partition.get("operation_result") or {},
                    expected_hashes, gsi.get("gki", True),
                    devices[0]["serial"], devices[0]["usb_port_path"])
        evidence["gsi_receipt"] = {"command_id": partition["command_id"], "sha256": partition["sha256"],
                                   "gki": partition["gki"], "partition_execution": receipt}
    if bootloader != "keep":
        verified = state.get("bootloader_verified") or {}
        receipt = state.get("bootloader_receipt") or {}
        recovery = state.get("bootloader_recovery") or {}
        target = "1" if bootloader == "lock" else "0"
        if (verified.get("verified") is not True or final["bootloader_locked"] != target
                or (not gsi and final["system_fingerprint"] != base.get("system_fingerprint"))
                or (receipt.get("skipped") is not True and
                    (not receipt.get("command_id") or recovery.get("verified") is not True))):
            raise ValueError("ATS Bootloader operation or recovery proof is missing")
        evidence["bootloader_receipt"] = {"command_id": receipt.get("command_id", ""),
                                          "skipped": receipt.get("skipped") is True,
                                          "bootloader_locked": target}
    return evidence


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
    # Multi-patch identity is correlated to the same artifact and report.
    # Old single-patch records keep their original compatibility shape.
    requested = (plan.get("build") or {}).get("gerrit_patch")
    if isinstance(requested, list):
        from .build_inputs import patchset_requests

        expected = patchset_requests(requested)
        applied = build.get("applied_gerrit_patches")
        if not isinstance(applied, list) or len(applied) != len(expected):
            raise ValueError("ATS report lacks the complete ordered patch receipts")
        heads = {}
        for patch, proof in zip(expected, applied, strict=True):
            if (not isinstance(proof, dict)
                    or any(proof.get(key) != value for key, value in patch.items())
                    or any(not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", str(proof.get(key) or ""))
                           for key in ("commit", "base_commit", "head_commit", "tree"))
                    or not proof.get("project") or not proof.get("branch")
                    or proof["base_commit"] == proof["head_commit"]
                    or (proof["project"] in heads and heads[proof["project"]] != proof["base_commit"])):
                raise ValueError("ATS report patch receipt identity or order mismatch")
            heads[proof["project"]] = proof["head_commit"]
        evidence["applied_gerrit_patches"] = applied
    preparation = device_preparation_evidence(run)
    evidence.update(preparation)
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
            if plan.get("retry_environment"):
                environment = plan["retry_environment"]
                if (origin.get("environment") != environment or verified.get("verified") is not True
                        or any(verified.get(key) != value for key, value in environment.items())):
                    raise ValueError("ATS Retry partition identity is not verified")
                evidence["retry_origin"]["environment"] = environment
                if origin.get("gsi_receipt"):
                    evidence["retry_origin"]["gsi_receipt"] = origin["gsi_receipt"]
            if origin.get("applied_gerrit_patches"):
                evidence["retry_origin"]["applied_gerrit_patches"] = origin["applied_gerrit_patches"]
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
    if preparation:
        evidence["base_fingerprint"] = fingerprint
        fingerprint = preparation["device_fingerprint"]
    evidence.update({
        "firmware_sha256": fingerprints[0],
        "flash_command_id": command_id,
        "device_fingerprint": fingerprint,
    })
    return evidence
