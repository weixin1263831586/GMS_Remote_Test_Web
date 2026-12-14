"""ATS-only chain-of-custody and restart-safe report receipt tests."""

import copy
import json

import pytest

from features.automation.provenance import report_provenance


_DIGEST = "a" * 64
_REPORT = {
    "automation_run_id": "ats-1", "cluster_job_id": "job-1",
    "attempt_id": "attempt-1", "report_id": "report-1",
    "worker_id": "worker-1", "build_artifact_id": "artifact-1",
}


def _run(*, flash=True):
    return {
        "id": "ats-1", "cluster_job_id": "job-1", "attempt_id": "attempt-1",
        "worker_id": "worker-1", "flash_command_id": "cmd-1",
        "build_artifact_id": "artifact-1", "gerrit_change_id": "I123",
        "gerrit_patchset": "7",
        "test_plan_json": json.dumps({"flash": {"mode": "firmware" if flash else "skip"}}),
        "result_json": json.dumps({
            "build_receipt": {"artifact_sha256": _DIGEST},
            "flash_staging": {"command_id": "cmd-1", "firmware_sha256": _DIGEST},
            "flash_receipt": {"command_id": "cmd-1", "firmware_sha256": _DIGEST},
            "post_flash": {"verified": True, "fingerprint": "vendor/device:16/build:userdebug"},
        }) if flash else "{}",
    }


def test_report_receipt_binds_sha_command_fingerprint_and_gerrit_source():
    receipt = report_provenance(_run(), dict(_REPORT))
    assert receipt["firmware_sha256"] == _DIGEST
    assert receipt["flash_command_id"] == "cmd-1"
    assert receipt["device_fingerprint"] == "vendor/device:16/build:userdebug"
    assert receipt["cluster_job_id"] == "job-1"
    assert receipt["gerrit_patchset"] == "7"


@pytest.mark.parametrize("mutation", [
    lambda run: run.update(flash_command_id="cmd-stale"),
    lambda run: run.update(result_json=json.dumps({
        "build_receipt": {"artifact_sha256": "b" * 64},
        "flash_staging": {"command_id": "cmd-1", "firmware_sha256": _DIGEST},
        "flash_receipt": {"command_id": "cmd-1", "firmware_sha256": _DIGEST},
        "post_flash": {"verified": True, "fingerprint": "vendor/device"},
    })),
    lambda run: run.update(result_json=json.dumps({
        "flash_receipt": {"command_id": "cmd-1", "firmware_sha256": _DIGEST},
        "post_flash": {"verified": False, "fingerprint": ""},
    })),
    lambda run: run.update(result_json=json.dumps({
        "flash_staging": {"command_id": "cmd-1", "firmware_sha256": _DIGEST},
        "flash_receipt": {"command_id": "cmd-1", "firmware_sha256": _DIGEST},
        "post_flash": {"verified": True, "skipped": True, "fingerprint": "foo"},
    })),
])
def test_missing_or_mismatched_firmware_evidence_fails_closed(mutation):
    run = _run()
    mutation(run)
    with pytest.raises(ValueError):
        report_provenance(run, _REPORT)


def test_report_identity_can_never_be_substituted_after_retry():
    report = dict(_REPORT, attempt_id="attempt-older")
    with pytest.raises(ValueError, match="attempt_id"):
        report_provenance(_run(), report)


def test_explicit_test_only_run_does_not_require_firmware_evidence():
    run = _run(flash=False)
    run["flash_command_id"] = ""
    receipt = report_provenance(run, _REPORT)
    assert receipt["flash_skipped"] is True
    assert "firmware_sha256" not in receipt


def test_report_source_identifiers_not_taken_from_untrusted_report_fields():
    report = copy.deepcopy(_REPORT)
    report["gerrit_change_id"] = "tampered"
    # The caller rejects conflicting report origin first. An ATS receipt must
    # never copy the untrusted report's source identity into the sealed proof.
    receipt = report_provenance(_run(), report)
    assert receipt["gerrit_change_id"] == "I123"
