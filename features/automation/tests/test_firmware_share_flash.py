"""Share-only ATS runs must stage the selected image before dispatching flash."""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from features.automation.executors import HttpAutomationExecutor
from features.automation.tests.test_integrations import FakeResponse, FakeSession
from tests.support.cluster_doubles import service_double


def _run():
    return {
        "id": "ats_share", "worker_id": "worker-1", "device_reservation_id": "reservation-1",
        "devices_json": '[{"serial":"worker-1:ABC"}]',
        "test_plan_json": json.dumps({"flash": {"mode": "firmware", "firmware_share_id": "share-1"}}),
    }


def test_share_only_run_uploads_image_with_the_original_device_reservation(tmp_path):
    image = tmp_path / "update.img"
    image.write_bytes(b"shared-firmware")
    session = FakeSession()
    session.queue(FakeResponse(json_data={"success": True, "stage_id": "stage-1", "command_id": "cmd-1",
                                          "sha256": hashlib.sha256(image.read_bytes()).hexdigest()}))
    resolver = Mock(return_value={"ok": True, "firmware_path": str(image)})
    cluster = service_double(repository=SimpleNamespace(
        renew_reservation=lambda reservation: reservation == "reservation-1",
        find_correlated_command=lambda *a: None))
    with patch("features.cluster.get_cluster_service", return_value=cluster), \
            patch("features.firmware.resolve_firmware_share_record", resolver), \
            patch("foundation.config.config_manager.load_config", return_value={
                "firmware_shares": {"allowed_prefixes": [str(tmp_path)]},
            }):
        result = HttpAutomationExecutor(base_url="http://controller", session=session).flash(_run())
    assert result["success"] is True
    assert result["command_id"] == "cmd-1"
    assert result["running"] is True
    assert resolver.call_args.args == ("share-1",)
    assert resolver.call_args.kwargs["run_id"] == "ats_share"
    fields = session.calls[0][2]["data"].fields
    assert fields["worker_id"] == "worker-1"
    assert fields["devices"] == "worker-1:ABC"
    assert fields["reservation_id"] == "reservation-1"
    assert fields["automation_run_id"] == "ats_share"
    assert fields["firmware_file"][0] == "update.img"
    assert not image.exists()


def test_expired_share_stops_before_flash_dispatch():
    session = FakeSession()
    cluster = service_double(repository=SimpleNamespace(renew_reservation=lambda reservation: True, find_correlated_command=lambda *a: None))
    with patch("features.cluster.get_cluster_service", return_value=cluster), \
            patch("features.firmware.resolve_firmware_share_record", return_value={
                "ok": False, "reason": "固件分享已过期: share-1",
            }):
        result = HttpAutomationExecutor(base_url="http://controller", session=session).flash(_run())
    assert result == {"success": False, "error": "固件分享已过期: share-1"}
    assert session.calls == []


def test_polling_existing_flash_command_does_not_download_the_share_again():
    session = FakeSession()
    session.queue(FakeResponse(json_data={"success": True, "command": {
        "id": "cmd-1", "status": "running",
    }}))
    cluster = service_double(repository=SimpleNamespace(renew_reservation=lambda reservation: True, find_correlated_command=lambda *a: None))
    with patch("features.cluster.get_cluster_service", return_value=cluster), \
            patch("features.firmware.resolve_firmware_share_record") as resolve:
        result = HttpAutomationExecutor(base_url="http://controller", session=session).flash({
            **_run(), "flash_command_id": "cmd-1",
        })
    assert result["running"] is True
    resolve.assert_not_called()
    assert [call[0] for call in session.calls] == ["GET"]


def test_flash_reuses_the_persisted_share_artifact(tmp_path):
    image = tmp_path / "update.img"
    image.write_bytes(b"shared-firmware")
    session = FakeSession()
    session.queue(FakeResponse(json_data={"success": True, "stage_id": "stage-1", "command_id": "cmd-1",
                                          "sha256": hashlib.sha256(image.read_bytes()).hexdigest()}))
    cluster = service_double(repository=SimpleNamespace(renew_reservation=lambda reservation: True, find_correlated_command=lambda *a: None))
    with patch("features.cluster.get_cluster_service", return_value=cluster), \
            patch("features.firmware.resolve_firmware_share_record") as resolve, \
            patch("foundation.config.config_manager.load_config", return_value={
                "firmware_shares": {"allowed_prefixes": [str(tmp_path)]},
            }):
        result = HttpAutomationExecutor(base_url="http://controller", session=session).flash({
            **_run(), "artifact_path": str(image),
        })
    assert result["success"] is True
    resolve.assert_not_called()
    assert image.read_bytes() == b"shared-firmware"


def test_flash_preserves_share_digest_in_dispatch_and_checks_final_receipt(tmp_path):
    import hashlib

    image = tmp_path / "update.img"
    image.write_bytes(b"shared-firmware")
    digest = hashlib.sha256(image.read_bytes()).hexdigest()
    session = FakeSession()
    session.queue(FakeResponse(json_data={"success": True, "stage_id": "stage-1",
                                         "command_id": "cmd-1", "sha256": digest}))
    session.queue(FakeResponse(json_data={"success": True, "command": {
        "id": "cmd-1", "status": "completed", "payload": {"sha256": "a" * 64},
        "result": {"success": True},
    }}))
    cluster = service_double(repository=SimpleNamespace(
        renew_reservation=lambda reservation: True, find_correlated_command=lambda *a: None))
    run = {**_run(), "artifact_path": str(image),
           "result_json": json.dumps({"firmware_sha256": digest})}
    with patch("features.cluster.get_cluster_service", return_value=cluster), \
            patch("foundation.config.config_manager.load_config", return_value={
                "firmware_shares": {"allowed_prefixes": [str(tmp_path)]},
            }):
        executor = HttpAutomationExecutor(base_url="http://controller", session=session)
        staged = executor.flash(run)
        assert staged["success"] is True
        assert staged["firmware_sha256"] == digest
        assert session.calls[0][2]["data"].fields["expected_sha256"] == digest
        result = executor.flash({**run, "flash_command_id": "cmd-1"})
    assert result["success"] is False
    assert result["reconcile_required"] is True
    assert [call[0] for call in session.calls] == ["POST", "GET"]


def test_flash_dispatch_timeout_preserves_reservation_for_reconciliation(tmp_path):
    image = tmp_path / "update.img"
    image.write_bytes(b"shared-firmware")
    session = FakeSession()
    session.post = Mock(side_effect=TimeoutError("response lost after dispatch"))
    cluster = service_double(repository=SimpleNamespace(
        renew_reservation=lambda reservation: True, find_correlated_command=lambda *a: None))
    with patch("features.cluster.get_cluster_service", return_value=cluster), \
            patch("foundation.config.config_manager.load_config", return_value={
                "firmware_shares": {"allowed_prefixes": [str(tmp_path)]},
            }):
        result = HttpAutomationExecutor(base_url="http://controller", session=session).flash({
            **_run(), "artifact_path": str(image),
        })
    assert result["success"] is False
    assert result["reconcile_required"] is True
    session.post.assert_called_once()


def test_flash_missing_command_receipt_is_not_a_confirmed_failure(tmp_path):
    image = tmp_path / "update.img"
    image.write_bytes(b"shared-firmware")
    session = FakeSession()
    session.queue(FakeResponse(json_data={"success": True, "stage_id": "stage-1"}))
    cluster = service_double(repository=SimpleNamespace(
        renew_reservation=lambda reservation: True, find_correlated_command=lambda *a: None))
    with patch("features.cluster.get_cluster_service", return_value=cluster), \
            patch("foundation.config.config_manager.load_config", return_value={
                "firmware_shares": {"allowed_prefixes": [str(tmp_path)]},
            }):
        result = HttpAutomationExecutor(base_url="http://controller", session=session).flash({
            **_run(), "artifact_path": str(image),
        })
    assert result["success"] is False
    assert result["reconcile_required"] is True
    assert result["stage_id"] == "stage-1"
    assert [call[0] for call in session.calls] == ["POST"]


def test_queued_share_is_resolved_before_any_device_claim(tmp_path):
    from features.automation.executor_contract import StubAutomationExecutor
    from features.automation.models import AutomationRunCreateRequest
    from features.automation.orchestrator import AutomationOrchestrator
    from features.automation.repository import AutomationStore

    store = AutomationStore(tmp_path / "automation.sqlite3")
    request = AutomationRunCreateRequest(test_plan={"flash": {"firmware_share_id": "share-1"}})
    store.create_run(request.to_run_dict("ats_share"))
    executor = StubAutomationExecutor()
    executor.select_devices = Mock(side_effect=AssertionError("devices must stay unclaimed during download"))
    orchestrator = AutomationOrchestrator(store, executor)
    assert orchestrator.advance_run("ats_share")["status"] == "artifact_fetching"
    result = orchestrator.advance_run("ats_share")
    assert result["status"] == "waiting_device"
    assert result["artifact_path"] == "/stub/firmware-share/update.img"
    executor.select_devices.assert_not_called()


def test_share_resolution_failure_is_recorded_as_missing_artifact(tmp_path):
    from features.automation.executor_contract import StubAutomationExecutor
    from features.automation.models import AutomationRunCreateRequest
    from features.automation.orchestrator import AutomationOrchestrator
    from features.automation.repository import AutomationStore

    store = AutomationStore(tmp_path / "automation.sqlite3")
    request = AutomationRunCreateRequest(test_plan={"flash": {"firmware_share_id": "share-1"}})
    store.create_run(request.to_run_dict("ats_share"))
    executor = StubAutomationExecutor(fail_stage="resolve_firmware_share")
    orchestrator = AutomationOrchestrator(store, executor)
    assert orchestrator.advance_run("ats_share")["status"] == "artifact_fetching"
    result = orchestrator.advance_run("ats_share")
    assert result["status"] == "artifact_missing"
    assert "resolve_firmware_share" in result["error"]

def test_ssh_build_selects_complete_update_image_not_partition_or_metadata():
    artifacts = [{"path": "out/build.prop"}, {"path": "out/boot.img"},
                 {"path": "out/update.img", "artifact_id": "fw-1", "sha256": "a" * 64}]
    build = Mock()
    build.poll_job.return_value = {"id": "job-1", "status": "completed", "artifacts": artifacts}
    run = {"id": "run", "jenkins_build_number": "job-1",
           "test_plan_json": json.dumps({"build": {"provider": "ssh"}})}
    with patch("features.build.get_build_service", return_value=build):
        result = HttpAutomationExecutor().poll_build(run)
    assert result["success"] is True
    assert result["artifact_path"] == "out/update.img"
    assert result["artifact"]["artifact_id"] == "fw-1"


def test_ssh_build_does_not_select_ambiguous_or_non_image_artifact():
    build = Mock()
    run = {"id": "run", "jenkins_build_number": "job-1", "artifact_path": "stale.img",
           "test_plan_json": json.dumps({"build": {"provider": "ssh"}})}
    for paths in (["out/build.prop"], ["out/boot.img", "out/system.img"],
                  ["first/update.img", "second/update.img"]):
        build.poll_job.return_value = {"id": "job-1", "status": "completed",
                                       "artifacts": [{"path": path} for path in paths]}
        with patch("features.build.get_build_service", return_value=build):
            executor = HttpAutomationExecutor()
            result = executor.poll_build(run)
        assert result["artifact_path"] == ""
        assert result["artifact_error"]
        assert not executor.select_artifact({
            **run, "result_json": json.dumps({"build_receipt": {
                "artifact_error": result["artifact_error"],
            }}),
        })["success"]


def test_recovered_flash_checks_staging_digest_even_without_source_digest():
    session = FakeSession()
    session.queue(FakeResponse(json_data={"success": True, "command": {
        "id": "cmd-1", "status": "completed", "payload": {"sha256": "b" * 64},
        "result": {"success": True},
    }}))
    cluster = service_double(repository=SimpleNamespace(
        renew_reservation=lambda reservation: True, find_correlated_command=lambda *a: None))
    run = {**_run(), "flash_command_id": "cmd-1", "flash_stage_id": "stage-1",
           "result_json": json.dumps({"flash_staging": {
               "command_id": "cmd-1", "stage_id": "stage-1", "firmware_sha256": "a" * 64,
           }})}
    with patch("features.cluster.get_cluster_service", return_value=cluster):
        result = HttpAutomationExecutor(session=session).flash(run)
    assert result["success"] is False
    assert result["reconcile_required"] is True
    assert [call[0] for call in session.calls] == ["GET"]


def test_running_flash_persists_digest_checkpoint_before_next_advance(tmp_path):
    from features.automation.executor_contract import StubAutomationExecutor
    from features.automation.models import AutomationRunCreateRequest
    from features.automation.orchestrator import AutomationOrchestrator
    from features.automation.repository import AutomationStore

    store = AutomationStore(tmp_path / "automation.sqlite3")
    run = AutomationRunCreateRequest().to_run_dict("ats_digest")
    run.update(status="flashing", current_stage="flashing")
    store.create_run(run)
    executor = StubAutomationExecutor()
    executor.flash = Mock(return_value={
        "success": True, "running": True, "command_id": "cmd-1",
        "stage_id": "stage-1", "firmware_sha256": "a" * 64,
    })
    advanced = AutomationOrchestrator(store, executor).advance_run("ats_digest")
    assert advanced["status"] == "flashing"
    assert json.loads(store.get_run("ats_digest")["result_json"])["flash_staging"] == {
        "command_id": "cmd-1", "stage_id": "stage-1", "firmware_sha256": "a" * 64,
    }

def test_report_matching_attempt_cannot_override_build_identity():
    session = FakeSession()
    session.queue(FakeResponse(json_data={"reports": [{
        "cluster_job_id": "job-1", "attempt_id": "attempt-1",
        "automation_run_id": "ats-1", "build_id": "different-build",
        "report_id": "report-1",
    }]}))
    result = HttpAutomationExecutor(session=session).collect_report({
        "id": "ats-1", "cluster_job_id": "job-1", "attempt_id": "attempt-1",
        "jenkins_build_number": "build-1",
    })
    assert not result["success"]
    assert "build_id" in result["error"]


def test_retry_fingerprint_cannot_override_configured_identity():
    executor = HttpAutomationExecutor(session=FakeSession())
    executor._verify_cluster_post_flash = Mock()
    result = executor.verify_post_flash({
        "test_plan_json": json.dumps({
            "retry_fingerprint": "old-fingerprint",
            "flash": {"mode": "skip", "verify": {"fingerprint": "different"}},
        }),
    })
    assert not result["success"]
    assert not result["retry"]
    executor._verify_cluster_post_flash.assert_not_called()


def test_ssh_build_does_not_infer_firmware_from_a_single_partition_image():
    """分区 img 不是固件：即使只有一个也不推断，明确报错。"""
    build = Mock()
    build.poll_job.return_value = {"id": "job-1", "status": "completed",
                                   "artifacts": [{"path": "out/boot.img"}]}
    run = {"id": "run", "jenkins_build_number": "job-1",
           "test_plan_json": json.dumps({"build": {"provider": "ssh"}})}
    with patch("features.build.get_build_service", return_value=build):
        result = HttpAutomationExecutor().poll_build(run)
    assert result["artifact_path"] == ""
    assert "update.img" in result["artifact_error"]


def test_manual_firmware_upload_is_bound_to_stream_sha256(tmp_path):
    import hashlib

    image = tmp_path / "manual.img"
    image.write_bytes(b"untrusted-manual-firmware")
    expected = hashlib.sha256(image.read_bytes()).hexdigest()
    session = FakeSession()
    session.queue(FakeResponse(json_data={
        "success": True, "stage_id": "stage-digest", "command_id": "cmd-digest",
        "sha256": expected,
    }))
    cluster = service_double(repository=SimpleNamespace(
        renew_reservation=lambda _id: True, find_correlated_command=lambda *args: None,
    ))
    run = {**_run(), "artifact_path": str(image)}
    with patch("features.cluster.get_cluster_service", return_value=cluster), patch(
        "foundation.config.config_manager.load_config",
        return_value={"firmware_shares": {"allowed_prefixes": [str(tmp_path)]}},
    ):
        outcome = HttpAutomationExecutor(session=session).flash(run)
    assert outcome["success"] is True
    assert outcome["running"] is True
    assert outcome["firmware_sha256"] == expected
    assert session.calls[0][2]["data"].fields["expected_sha256"] == expected


def test_build_receipt_digest_mismatch_never_uploads_to_worker(tmp_path):
    image = tmp_path / "update.img"
    image.write_bytes(b"payload-other-than-receipt")
    run = {**_run(), "artifact_path": str(image), "result_json": json.dumps({
        "build_receipt": {"artifact_sha256": "a" * 64},
    })}
    run["test_plan_json"] = json.dumps({"flash": {"mode": "firmware"}})
    session = FakeSession()
    cluster = service_double(repository=SimpleNamespace(
        renew_reservation=lambda _id: True, find_correlated_command=lambda *args: None,
    ))
    with patch("features.cluster.get_cluster_service", return_value=cluster), patch(
        "foundation.config.config_manager.load_config",
        return_value={"firmware_shares": {"allowed_prefixes": [str(tmp_path)]}},
    ):
        result = HttpAutomationExecutor(session=session).flash(run)
    assert result["success"] is False
    assert "SHA256" in result["error"]
    assert session.calls == []


def test_completed_historical_flash_without_bound_digest_requires_reconciliation():
    session = FakeSession()
    session.queue(FakeResponse(json_data={"success": True, "command": {
        "id": "cmd-legacy", "status": "completed",
        "payload": {"sha256": "b" * 64}, "result": {"success": True},
    }}))
    cluster = service_double(repository=SimpleNamespace(
        renew_reservation=lambda _id: True, find_correlated_command=lambda *args: None,
    ))
    with patch("features.cluster.get_cluster_service", return_value=cluster):
        result = HttpAutomationExecutor(session=session).flash({
            **_run(), "flash_command_id": "cmd-legacy",
        })
    assert result["success"] is False
    assert result["reconcile_required"] is True
    assert [c[0] for c in session.calls] == ["GET"]


def test_report_missing_expected_build_or_worker_evidence_is_not_trusted():
    for missing_field in ("build_id", "worker_id"):
        report = {
            "cluster_job_id": "job-1", "attempt_id": "attempt-1",
            "automation_run_id": "ats-1", "build_id": "build-1",
            "worker_id": "worker-1", "report_id": "report-1",
        }
        report.pop(missing_field)
        session = FakeSession()
        session.queue(FakeResponse(json_data={"reports": [report]}))
        result = HttpAutomationExecutor(session=session).collect_report({
            "id": "ats-1", "cluster_job_id": "job-1",
            "attempt_id": "attempt-1", "jenkins_build_number": "build-1",
            "worker_id": "worker-1",
        })
        assert result["success"] is False
        assert missing_field in result["error"]



def test_staged_flash_rejects_unsupported_destructive_and_partition_options():
    import pytest

    from features.automation.plan_models import validate_staged_flash_plan

    validate_staged_flash_plan({"flash": {"mode": "firmware", "erase_flash": False}})
    for options in ({"erase_flash": True}, {"erase_flash": "false"}, {"gki": False},
                    {"vendor_img": "boot.img"}, {"system_img": "system.img"}):
        with pytest.raises(ValueError):
            validate_staged_flash_plan({"flash": {"mode": "firmware", **options}})
        session = FakeSession()
        run = {**_run(), "test_plan_json": json.dumps({"flash": {"mode": "firmware", **options}})}
        result = HttpAutomationExecutor(session=session).flash(run)
        assert not result["success"]
        assert result["reconcile_required"]
        assert session.calls == []
