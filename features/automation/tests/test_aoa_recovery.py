"""Recovery gates must fail closed before a GMS test can start."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from features.automation.executors import HttpAutomationExecutor, StubAutomationExecutor
from features.automation.models import AutomationRunCreateRequest
from features.automation.orchestrator import AutomationOrchestrator
from features.automation.recovery_executor import freeze_recovery
from features.automation.repository import AutomationStore
from tests.aoa_fixtures import firmware_declaration, verified_mapping
from tests.support.cluster_doubles import service_double

from .test_integrations import FakeResponse, FakeSession


@pytest.mark.parametrize("receipt", [None, "legacy", [], {}, {"success": True},
    {"success": True, "adb_state": "device"},
    {"success": True, "adb_recovered": True},
    {"success": True, "adb_recovered": True, "adb_state": "unauthorized"}])
def test_incomplete_recovery_receipt_never_starts_tests(tmp_path, receipt):
    class Executor(StubAutomationExecutor):
        def aoa_recover(self, run):
            return {"success": True, "aoa_result": receipt}

    store = AutomationStore(tmp_path / "runs.sqlite3")
    run = AutomationRunCreateRequest().to_run_dict("run")
    run["status"] = run["current_stage"] = "aoa_recovering"
    store.create_run(run)
    assert AutomationOrchestrator(store, Executor()).advance_run("run")["status"] == "aoa_failed"


@pytest.mark.parametrize("required, status", [(False, "post_flash_verifying"), (True, "aoa_failed")])
def test_adb_online_skip_requires_optional_recovery(tmp_path, required, status):
    class Executor(StubAutomationExecutor):
        def aoa_recover(self, run):
            return {"success": True, "aoa_result": {
                "skipped": True, "success": True, "adb_recovered": True, "adb_state": "device",
            }}

    store = AutomationStore(tmp_path / "runs.sqlite3")
    run = AutomationRunCreateRequest(
        test_plan={"aoa": {"run_when_adb_online": required}},
    ).to_run_dict("run")
    run["status"] = run["current_stage"] = "aoa_recovering"
    store.create_run(run)
    advanced = AutomationOrchestrator(store, Executor()).advance_run("run")
    assert advanced["status"] == status


def test_flash_receipt_does_not_probe_adb(tmp_path, monkeypatch):
    session = FakeSession()
    session.queue(FakeResponse(json_data={"command": {"status": "completed",
        "payload": {"sha256": "a" * 64}, "result": {"success": True}}}))
    executor = HttpAutomationExecutor(session=session)
    executor._verify_cluster_post_flash = Mock(side_effect=AssertionError("ADB must wait for recovery"))
    monkeypatch.setattr("features.cluster.get_cluster_service", lambda: service_double(
        repository=SimpleNamespace(
            renew_reservation=lambda _: True, find_correlated_command=lambda *a: None)))
    result = executor.flash({"id": "run", "devices_json": '[{"serial":"w:ABC"}]',
        "device_reservation_id": "r", "worker_id": "w", "flash_command_id": "cmd",
        "result_json": json.dumps({"flash_staging": {"command_id": "cmd", "firmware_sha256": "a" * 64}})})
    assert result["success"] is True and result["running"] is False
    executor._verify_cluster_post_flash.assert_not_called()


def test_flash_aoa_verify_test_order(tmp_path):
    calls = []

    class Executor(StubAutomationExecutor):
        def flash(self, run):
            calls.append("flash")
            return {"success": True}

        def aoa_enabled(self, run):
            return True

        def aoa_recover(self, run):
            calls.append("aoa")
            return {"success": True, "aoa_result": {"success": True, "adb_recovered": True, "adb_state": "device"}}

        def verify_post_flash(self, run):
            calls.append("verify")
            return {"success": True, "verified": True}

        def start_test(self, run):
            calls.append("test")
            return {"success": True}

    store = AutomationStore(tmp_path / "runs.sqlite3")
    run = AutomationRunCreateRequest().to_run_dict("run")
    run["status"] = run["current_stage"] = "flashing"
    store.create_run(run)
    orchestrator = AutomationOrchestrator(store, Executor())
    for _ in range(6):
        orchestrator.advance_run("run")
    assert calls == ["flash", "aoa", "verify", "test"]


def test_flash_only_run_completes_without_test(tmp_path):
    """test_mode=skip：烧写→AOA→固件校验后收尾为 completed，绝不进测试。"""
    calls = []

    class Executor(StubAutomationExecutor):
        def flash(self, run):
            calls.append("flash")
            return {"success": True}

        def aoa_enabled(self, run):
            return True

        def aoa_recover(self, run):
            calls.append("aoa")
            return {"success": True, "aoa_result": {"success": True, "adb_recovered": True, "adb_state": "device"}}

        def verify_post_flash(self, run):
            calls.append("verify")
            return {"success": True, "verified": True}

        def start_test(self, run):  # pragma: no cover - flash-only must not test
            calls.append("test")
            return {"success": True}

    store = AutomationStore(tmp_path / "runs.sqlite3")
    run = AutomationRunCreateRequest().to_run_dict("run")
    run["status"] = run["current_stage"] = "flashing"
    run["test_plan_json"] = json.dumps({"test_mode": "skip", "flash": {"mode": "firmware"}})
    store.create_run(run)
    orchestrator = AutomationOrchestrator(store, Executor())
    for _ in range(6):
        result = orchestrator.advance_run("run")
    assert calls == ["flash", "aoa", "verify"], "flash-only run must never start a test"
    assert result["status"] == "completed"


def test_firmware_share_queued_run_stages_artifact_before_devices(tmp_path):
    """受控固件来源：先持久化下载阶段，解析完成后再进等待设备。"""
    staged_calls = []

    class Executor(StubAutomationExecutor):
        def resolve_firmware_share(self, run, *, on_progress=None):
            staged_calls.append(run["id"])
            return {"success": True, "artifact_url": "",
                    "artifact_path": "/stage/run/firmware.img"}

    store = AutomationStore(tmp_path / "runs.sqlite3")
    run = AutomationRunCreateRequest().to_run_dict("run")
    run["status"] = run["current_stage"] = "queued"
    run["test_plan_json"] = json.dumps({
        "test_mode": "skip",
        "flash": {"mode": "firmware", "firmware_share_id": "share-1"},
    })
    store.create_run(run)
    orchestrator = AutomationOrchestrator(store, Executor())
    assert orchestrator.advance_run("run")["status"] == "artifact_fetching"
    assert staged_calls == []
    result = orchestrator.advance_run("run")
    assert staged_calls == ["run"]
    assert result["status"] == "waiting_device"
    assert result["artifact_path"] == "/stage/run/firmware.img"


def test_firmware_share_resolution_failure_fails_run_as_artifact_missing(tmp_path):
    """分享不存在/过期/下载失败：进入 artifact_missing，不静默进烧写。"""

    class Executor(StubAutomationExecutor):
        def resolve_firmware_share(self, run, *, on_progress=None):
            return {"success": False, "error": "固件分享已过期: share-1"}

    store = AutomationStore(tmp_path / "runs.sqlite3")
    run = AutomationRunCreateRequest().to_run_dict("run")
    run["status"] = run["current_stage"] = "queued"
    run["test_plan_json"] = json.dumps({
        "flash": {"mode": "firmware", "firmware_share_id": "share-1"},
    })
    store.create_run(run)
    orchestrator = AutomationOrchestrator(store, Executor())
    assert orchestrator.advance_run("run")["status"] == "artifact_fetching"
    result = orchestrator.advance_run("run")
    assert result["status"] == "artifact_missing"


def test_profile_changes_do_not_change_prepared_run(tmp_path, monkeypatch):
    from features.automation.service import AutomationService

    profile = {"id": "p1", "name": "recovery", "commands": ["home"], "wait_adb_seconds": 60, "revision": 1}
    profiles = SimpleNamespace(list_profiles=lambda owner, **_: [profile] if owner == "alice" else [])
    monkeypatch.setattr("features.devices.profile_store", lambda: profiles)
    service = AutomationService(store=AutomationStore(tmp_path / "runs.sqlite3"), profiles_path=tmp_path / "plans.json")
    run, _ = service.prepare_run({"test_plan": {"test_type": "CTS", "flash": {"mode": "skip"},
        "aoa": {"mode": "user_build_recovery", "profile": "recovery"}}},
        created_by="alice", actor_id="alice")
    profile["commands"] = ["back"]
    profile["revision"] = 2
    frozen = json.loads(run["test_plan_json"])["aoa"]
    assert frozen["commands"] == ["home"]
    assert frozen["profile_id"] == profile["id"]
    assert frozen["commands_sha256"]
    with pytest.raises(ValueError, match="creating account"):
        freeze_recovery({"aoa": {"mode": "user_build_recovery", "profile": "recovery"}}, "mallory")


def test_dispatch_timeout_preserves_operation_for_idempotent_followup():
    session = FakeSession()
    session.post = Mock(side_effect=TimeoutError("response lost"))
    executor = HttpAutomationExecutor(session=session)
    plan = {"aoa": {"mode": "user_build_recovery", "commands": ["home"]}}
    freeze_recovery(plan, "owner")
    result = executor.aoa_recover({"id": "run", "worker_id": "w",
        "devices_json": '[{"serial":"w:ABC","usb_port_path":"1-2"}]',
        "test_plan_json": json.dumps(plan)})
    assert result["success"] is True and result["running"] is True
    assert session.post.call_args.kwargs["json"]["automation_run_id"] == "run"


@pytest.mark.parametrize("capabilities", [{}, {"aoa_identity_fencing_v1": True, "aoa_usb_hid_v1": False}])
def test_flash_checks_recovery_capability_before_staging(capabilities, monkeypatch):
    session = FakeSession()
    executor = HttpAutomationExecutor(session=session)
    repository = SimpleNamespace(
        renew_reservation=lambda _: True,
        get_worker=lambda _: {"capabilities": capabilities},
        find_correlated_command=lambda *_: None,
    )
    cluster = service_double(repository=repository, config=SimpleNamespace(local_worker_id="local"))
    monkeypatch.setattr("features.cluster.get_cluster_service", lambda: cluster)
    result = executor.flash({"id": "run", "devices_json": '[{"serial":"w:ABC","usb_port_path":"1-2"}]',
        "device_reservation_id": "r", "worker_id": "w", "artifact_path": "/tmp/update.img",
        "test_plan_json": json.dumps({"aoa": {"mode": "user_build_recovery"}})})
    assert result["success"] is False
    assert "AOA" in result["error"]
    assert not session.calls


@pytest.mark.parametrize("status_code", [400, 403, 409, 422])
def test_explicit_dispatch_rejection_does_not_retry_for_entire_budget(status_code):
    session = FakeSession()
    session.queue(FakeResponse(status_code=status_code, text="request rejected"))
    executor = HttpAutomationExecutor(session=session)
    plan = {"aoa": {"mode": "user_build_recovery", "commands": ["home"]}}
    freeze_recovery(plan, "owner")
    result = executor.aoa_recover({"id": "run", "worker_id": "w",
        "devices_json": '[{"serial":"w:ABC","usb_port_path":"1-2"}]',
        "test_plan_json": json.dumps(plan)})
    assert result["success"] is False
    assert not result.get("running")
    assert result["reconcile_required"] is True
    assert str(status_code) in result["error"]


@pytest.mark.parametrize("recovery", [[], {"mode": []}, {"mode": "user_build_recovery", "commands": 123},
    {"mode": "user_build_recovery", "commands": ["home"], "wait_adb_seconds": True},
    {"mode": "user_build_recovery", "commands": ["home"], "wait_adb_seconds": 60.5}])
def test_invalid_recovery_configuration_is_rejected_before_run_creation(recovery):
    with pytest.raises(ValueError):
        freeze_recovery({"aoa": recovery}, "owner")

@pytest.mark.parametrize("fingerprints,verified", [
    (["expected"], True),
    (["expected", "expected"], True),
    (["other", "expected"], False),
    (["expected", "other"], False),
    ([], False),
])
def test_post_flash_verification_never_accepts_conflicting_fingerprints(fingerprints, verified):
    session = FakeSession()
    rows = [{"name": "sys.boot_completed", "value": "1"}]
    rows.extend({"name": "ro.build.fingerprint", "value": value} for value in fingerprints)
    session.queue(FakeResponse(json_data={"success": True, "rows": rows}))
    executor = HttpAutomationExecutor(session=session)
    result = executor._verify_cluster_post_flash(
        {"id": "run", "devices_json": '[{"serial":"w:ABC"}]'},
        "w", ["w:ABC"], {"fingerprint": "expected"},
    )
    assert result["success"] is verified
    assert bool(result.get("verified")) is verified
    if not verified:
        assert result["retry"] is True
    assert [call[0] for call in session.calls] == ["POST"]


def test_select_devices_fails_fast_when_registered_device_has_no_usb_port(monkeypatch):
    """已登记设备缺永久 USB 端口绑定是配置错误：预约前明确失败。"""
    run = {"id": "run", "worker_id": "w",
           "test_plan_json": json.dumps({
               "flash": {"mode": "firmware"},
               "aoa": {"mode": "user_build_recovery", "commands": ["home"]}})}
    repository = SimpleNamespace(
        list_devices=lambda _: [{"id": "w:ABC", "state": "available",
                                 "transport": "usb", "properties": {}}],
        get_worker=lambda _: {"capabilities": {"aoa_identity_fencing_v1": True}},
        get_reservation_by_source=lambda _: None,
        reserve_devices=Mock(side_effect=AssertionError("reservation must not be attempted")),
    )
    cluster = service_double(repository=repository,
                             config=SimpleNamespace(local_worker_id="w"),
                             has_command_agent=lambda _: True)
    monkeypatch.setattr("features.cluster.get_cluster_service", lambda: cluster)
    result = HttpAutomationExecutor().select_devices(run)
    assert result["success"] is False
    assert "retry" not in result
    assert "persistent USB port binding" in result["error"]


def test_recovered_reservation_fails_fast_without_usb_port_binding(monkeypatch):
    """恢复既有预约时同样先校验端口绑定，不动执行权威。"""
    run = {"id": "run", "worker_id": "w",
           "test_plan_json": json.dumps({
               "flash": {"mode": "firmware"},
               "aoa": {"mode": "user_build_recovery", "commands": ["home"]}})}
    repository = SimpleNamespace(
        list_devices=lambda _: [{"id": "w:ABC", "transport": "usb", "properties": {}}],
        get_reservation_by_source=lambda _: {"id": "r1", "worker_id": "w", "devices": [{"id": "w:ABC"}]},
        renew_reservation=Mock(return_value=True),
    )
    cluster = service_double(repository=repository, config=SimpleNamespace(local_worker_id="w"))
    monkeypatch.setattr("features.cluster.get_cluster_service", lambda: cluster)
    result = HttpAutomationExecutor().select_devices(run)
    assert result["success"] is False
    assert "retry" not in result
    assert "persistent USB port binding" in result["error"]
    repository.renew_reservation.assert_not_called()


def test_select_devices_keeps_limited_retry_for_offline_or_busy_devices(monkeypatch):
    """忙/离线设备不在清单中：不当作配置错误，保留既有有限重试。"""
    run = {"id": "run", "worker_id": "w",
           "test_plan_json": json.dumps({"flash": {"mode": "firmware"}})}
    repository = SimpleNamespace(
        list_devices=lambda _: [],
        get_reservation_by_source=lambda _: None,
    )
    cluster = service_double(repository=repository, config=SimpleNamespace(local_worker_id="w"),
                             has_command_agent=lambda _: True)
    monkeypatch.setattr("features.cluster.get_cluster_service", lambda: cluster)
    result = HttpAutomationExecutor().select_devices(run)
    assert result["success"] is False
    assert result["retry"] is True
    assert "not enough idle devices" in result["error"]



def test_select_devices_refuses_a_device_a_firmware_burn_is_flashing(monkeypatch):
    """A requested device another owner holds is refused with the reason."""
    run = {"id": "run", "worker_id": "w",
           "devices_json": json.dumps([{"serial": "w:ABC"}]),
           "test_plan_json": json.dumps({"flash": {"mode": "firmware"}})}
    repository = SimpleNamespace(
        list_devices=lambda _: [{
            "id": "w:ABC", "state": "available", "transport": "usb", "properties": {},
            # Projected by the shared claim registry before physical work starts.
            "claimed": True, "claim_status": "active", "claim_source_type": "firmware",
        }],
        get_reservation_by_source=lambda _: None,
        reserve_devices=Mock(side_effect=AssertionError("a claimed device is never reserved")),
    )
    cluster = service_double(repository=repository, config=SimpleNamespace(local_worker_id="w"),
                             has_command_agent=lambda _: True)
    monkeypatch.setattr("features.cluster.get_cluster_service", lambda: cluster)
    result = HttpAutomationExecutor().select_devices(run)
    assert result["success"] is False
    assert "firmware burn" in result["error"]
    repository.reserve_devices.assert_not_called()


def test_select_devices_skips_a_claimed_device_when_picking_automatically(monkeypatch):
    """Automatic selection never plans onto a device that is already taken."""
    run = {"id": "run", "worker_id": "w", "test_plan_json": json.dumps({"flash": {"mode": "skip"}})}
    repository = SimpleNamespace(
        list_devices=lambda _: [
            {"id": "w:ABC", "state": "available", "transport": "usb", "properties": {},
             "claimed": True, "claim_status": "active", "claim_source_type": "firmware"},
            {"id": "w:DEF", "state": "available", "transport": "usb", "properties": {}},
        ],
        get_reservation_by_source=lambda _: None,
    )
    cluster = service_double(repository=repository, config=SimpleNamespace(local_worker_id="w"),
                             has_command_agent=lambda _: True)
    monkeypatch.setattr("features.cluster.get_cluster_service", lambda: cluster)
    monkeypatch.setattr(
        "features.automation.executors.HttpAutomationExecutor.snapshot_devices",
        lambda self, _lister, worker_id, devices, _run: devices,
    )
    monkeypatch.setattr(
        "foundation.ports.cluster.reserve_devices",
        lambda *_args, **_kwargs: {"id": "r1", "worker_id": "w", "devices": [{"id": "w:DEF"}]},
    )
    result = HttpAutomationExecutor().select_devices(run)
    assert result["success"] is True
    assert [item["id"] for item in result["devices"]] == ["w:DEF"]


@pytest.mark.parametrize("stage", ["gsi_recovery", "bootloader_recovery"])
def test_partition_verification_waits_for_its_own_recovery_receipt(tmp_path, stage):
    calls = []

    class Executor(StubAutomationExecutor):
        def aoa_enabled(self, run):
            return True

        def aoa_recover(self, run, *, stage=""):
            calls.append(stage)
            if len(calls) == 1:
                return {"success": True, "running": True, "command_id": "second-command"}
            assert json.loads(run["result_json"])[stage]["command_id"] == "second-command"
            return {"success": True, "command_id": "second-command", "aoa_result": {
                "success": True, "adb_recovered": True, "adb_state": "device"}}

        def verify_partition_environment(self, run):
            calls.append("verify")
            return {"success": True, "verified": True}

    store = AutomationStore(tmp_path / "runs.sqlite3")
    run = AutomationRunCreateRequest().to_run_dict("run")
    run["status"] = run["current_stage"] = ("gsi_verifying" if stage == "gsi_recovery"
                                          else "bootloader_verifying")
    run["aoa_command_id"] = "base-command"
    store.create_run(run)
    for _ in range(3):
        advanced = AutomationOrchestrator(store, Executor()).advance_run("run")
    assert calls == [stage, stage, "verify"]
    assert advanced["status"] == "flash_verified"
    assert advanced["aoa_command_id"] == "base-command"
    assert json.loads(advanced["result_json"])[stage]["verified"] is True


def test_bootloader_applied_pending_boot_requires_confirmed_exit():
    from foundation.aoa.recovery_policy import confirmed_bootloader_application

    receipt = {"status": "failed", "result": {"remote_confirmation": "failed", "results": [
        {"device": "ABC", "success": False, "applied_pending_boot": True}]}}
    assert confirmed_bootloader_application(receipt, "w:ABC")
    assert not confirmed_bootloader_application(receipt, "w:OTHER")
    receipt["result"]["remote_confirmation"] = "unconfirmed"
    assert not confirmed_bootloader_application(receipt, "w:ABC")


def test_bootloader_only_verification_requires_unchanged_partition_identity():
    executor = HttpAutomationExecutor()
    executor._verify_cluster_post_flash = Mock(return_value={
        "success": True, "verified": True, "bootloader_locked": "0",
        "system_fingerprint": "different", "vendor_fingerprint": "vendor",
    })
    run = {"test_plan_json": json.dumps({"bootloader": "unlock", "flash": {"mode": "skip"}}),
           "result_json": json.dumps({"post_flash": {
               "system_fingerprint": "base", "vendor_fingerprint": "vendor"}}),
           "devices_json": '[{"serial":"w:ABC","usb_port_path":"1-2"}]', "worker_id": "w"}
    assert executor.verify_partition_environment(run)["success"] is False
    executor._verify_cluster_post_flash.return_value["system_fingerprint"] = "base"
    assert executor.verify_partition_environment(run)["verified"] is True


def test_bootloader_only_report_cannot_bypass_preparation_proof():
    from features.automation.provenance import device_preparation_evidence

    run = {"test_plan_json": json.dumps({"flash": {"mode": "skip"}, "bootloader": "unlock"}),
           "devices_json": '[{"serial":"w:ABC","usb_port_path":"1-2"}]',
           "result_json": "{}"}
    with pytest.raises(ValueError, match="final device identity"):
        device_preparation_evidence(run)


def test_partition_recovery_declared_identity_cannot_reuse_base_only():
    from foundation.aoa.recovery_policy import partition_recovery_compatibility, require_partition_recovery_identity

    assert partition_recovery_compatibility({}, ["home"]) is None
    declaration = {"version": 1, "base_sha256": "a" * 64, "sha256": {"vendor": "b" * 64},
                   "gki": True, "system_fingerprint": "", "validated_by": "owner",
                   "validated_at": "2026-12-15T00:00:00+00:00", "evidence": "device observation"}
    actual = partition_recovery_compatibility({"gsi_compatibility": declaration}, ["home"])
    require_partition_recovery_identity(actual, base_sha256="a" * 64,
                                        hashes={"vendor": "b" * 64}, gki=True, system_fingerprint="")
    with pytest.raises(ValueError, match="actual base and partition"):
        require_partition_recovery_identity(actual, base_sha256="a" * 64,
                                            hashes={"vendor": "c" * 64}, gki=True, system_fingerprint="")
    with pytest.raises(ValueError, match="target firmware context"):
        partition_recovery_compatibility({"gsi_compatibility": declaration}, ["click 1 1"])


def test_freeze_gsi_recovery_ignores_caller_snapshot():
    from features.automation.recovery_executor import freeze_gsi_recovery

    plan = {"gsi": {"recovery": {"commands": ["home"]}}}
    freeze_gsi_recovery(plan, "owner")
    assert "recovery" not in plan["gsi"]


def test_ambiguous_mutation_receipt_has_bounded_correlation_window():
    from datetime import timedelta

    from features.automation.executors import _pending_mutation_receipt
    from foundation.observability.timestamps import utc_iso, utc_now

    pending = _pending_mutation_receipt({}, reason="response lost")
    assert pending["running"] and pending["dispatch_pending"]
    polled = _pending_mutation_receipt(pending, reason="waiting for command")
    assert polled["dispatch_pending_since"] == pending["dispatch_pending_since"]
    expired = _pending_mutation_receipt(
        {"dispatch_pending_since": utc_iso(utc_now() - timedelta(minutes=6))}, reason="no command")
    assert expired["success"] is False
    assert expired["reconcile_required"] is True


def test_recovery_scene_blocks_cross_stage_even_with_caller_commands(monkeypatch):
    from features.automation.recovery_executor import freeze_gsi_recovery

    profiles = [
        {"id": "base", "name": "wizard", "commands": ["home"], "metadata": {"recovery_scene": "firmware_wizard"}},
        {"id": "draft", "name": "launcher", "commands": ["home"], "metadata": {"recovery_scene": "gsi_launcher"}},
    ]
    monkeypatch.setattr("features.devices.profile_store",
                        lambda: SimpleNamespace(list_profiles=lambda *args, **kwargs: profiles))
    with pytest.raises(ValueError, match="not eligible"):
        freeze_recovery({"aoa": {"mode": "user_build_recovery", "profile": "draft",
                                 "commands": ["home"], "metadata": {}}}, "owner")
    with pytest.raises(ValueError, match="not eligible"):
        freeze_gsi_recovery({"gsi": {"recovery_profile": "base"}}, "owner")


def test_flash_partitions_rejects_mismatched_run_id_or_usb_port(monkeypatch):
    cluster = service_double(repository=SimpleNamespace(
        renew_reservation=lambda _res: True,
        find_correlated_command=lambda *args: {
            "id": "cmd-gsi-1",
            "status": "running",
            "payload": {
                "files": [{"kind": "system", "sha256": "a" * 64}],
                "reservation_id": "res-1",
                "automation_run_id": "other-run",
                "usb_port_path": "1-9",
                "gki": True,
                "devices": ["w:ABC"],
                "stage_id": "gsi-1",
            },
        },
    ))
    monkeypatch.setattr("foundation.ports.cluster.get_cluster_service", lambda: cluster)
    run = {
        "id": "run-1",
        "worker_id": "w",
        "device_reservation_id": "res-1",
        "devices_json": '[{"serial":"w:ABC","usb_port_path":"1-2"}]',
        "test_plan_json": json.dumps({"gsi": {"system_path": "/stage/sys.img", "sha256": {"system": "a" * 64}, "gki": True}}),
        "result_json": json.dumps({"post_flash": {"verified": True}, "aoa_result": {"adb_recovered": True}}),
    }
    res = HttpAutomationExecutor().flash_partitions(run)
    assert res["success"] is False and res["reconcile_required"] is True


def test_prepare_bootloader_rejects_mismatched_run_port_or_claim(monkeypatch):
    for bad_payload in (
        {"action": "bootloader_unlock", "automation_run_id": "wrong", "devices": ["w:ABC"], "usb_port_path": "1-2"},
        {"action": "bootloader_unlock", "automation_run_id": "run-1", "devices": ["w:ABC"], "usb_port_path": "1-9"},
        {"action": "bootloader_unlock", "automation_run_id": "run-1", "devices": ["w:ABC"], "usb_port_path": "1-2", "claim_source_id": "reservation:other"},
    ):
        cluster = service_double(repository=SimpleNamespace(
            renew_reservation=lambda _res: True,
            find_correlated_command=lambda *args, p=bad_payload: {"id": "cmd-bl-1", "status": "running", "payload": p},
        ))
        monkeypatch.setattr("foundation.ports.cluster.get_cluster_service", lambda c=cluster: c)
        run = {
            "id": "run-1",
            "worker_id": "w",
            "device_reservation_id": "res-1",
            "devices_json": '[{"serial":"w:ABC","usb_port_path":"1-2"}]',
            "test_plan_json": json.dumps({"bootloader": "unlock"}),
            "result_json": "{}",
        }
        res = HttpAutomationExecutor().prepare_bootloader(run)
        assert res["success"] is False and res["reconcile_required"] is True


def test_verify_cluster_post_flash_handles_empty_devices_json():
    session = FakeSession()
    session.queue(FakeResponse(200, {
        "success": True,
        "rows": [
            {"name": "sys.boot_completed", "value": "1"},
            {"name": "ro.build.fingerprint", "value": "rockchip/rk3566/rk3566:16/RKQ1/1:userdebug/test-keys"},
        ],
    }))
    executor = HttpAutomationExecutor(session=session)
    run = {"id": "run-1", "devices_json": "[]"}
    res = executor._verify_cluster_post_flash(run, "w", ["w:ABC"], {})
    assert res["success"] is True


def test_confirmed_failed_aoa_command_releases_reservation_without_reconcile():
    """命令已终态失败且退出确认：不得要求人工对账，否则预约不能自动释放。"""
    from foundation.net.remote_execution import device_result_unconfirmed

    session = FakeSession()
    session.queue(FakeResponse(json_data={"command": {
        "id": "cmd-aoa-failed", "status": "failed",
        "error": "device is not attached to this worker: ABC",
        "result": {"success": False, "remote_confirmation": "failed"},
    }}))
    plan = {"aoa": {"mode": "user_build_recovery", "commands": ["home"]}}
    freeze_recovery(plan, "owner")
    run = {
        "id": "run-1", "worker_id": "w", "device_reservation_id": "res-1",
        "aoa_command_id": "cmd-aoa-failed", "created_by": "owner",
        "devices_json": '[{"serial":"w:ABC","usb_port_path":"1-2"}]',
        "test_plan_json": json.dumps(plan),
        "result_json": "{}",
    }
    result = HttpAutomationExecutor(session=session).aoa_recover(run)
    assert result["success"] is False
    assert result["reconcile_required"] is False
    assert not device_result_unconfirmed(result.get("aoa_result"))


def test_unconfirmed_failed_aoa_command_keeps_reconcile_required():
    session = FakeSession()
    session.queue(FakeResponse(json_data={"command": {
        "id": "cmd-aoa-unclear", "status": "failed", "error": "exit unconfirmed",
        "result": {"success": False, "remote_confirmation": "unconfirmed"},
    }}))
    plan = {"aoa": {"mode": "user_build_recovery", "commands": ["home"]}}
    freeze_recovery(plan, "owner")
    run = {
        "id": "run-1", "worker_id": "w", "device_reservation_id": "res-1",
        "aoa_command_id": "cmd-aoa-unclear", "created_by": "owner",
        "devices_json": '[{"serial":"w:ABC","usb_port_path":"1-2"}]',
        "test_plan_json": json.dumps(plan),
        "result_json": "{}",
    }
    result = HttpAutomationExecutor(session=session).aoa_recover(run)
    assert result["success"] is False
    assert result["reconcile_required"] is True


@pytest.mark.parametrize("mismatch", ["automation_run_id", "usb_port_path"])
def test_flash_partitions_rejects_each_sealed_identity_mismatch(monkeypatch, mismatch):
    payload = {
        "files": [{"kind": "system", "sha256": "a" * 64}],
        "reservation_id": "res-1",
        "automation_run_id": "run-1",
        "usb_port_path": "1-2",
        "gki": True,
        "devices": ["w:ABC"],
        "stage_id": "gsi-1",
    }
    payload[mismatch] = "other-run" if mismatch == "automation_run_id" else "1-9"
    cluster = service_double(repository=SimpleNamespace(
        renew_reservation=lambda _res: True,
        find_correlated_command=lambda *args: {
            "id": "cmd-gsi-1", "status": "running", "payload": payload,
        },
    ))
    monkeypatch.setattr("foundation.ports.cluster.get_cluster_service", lambda: cluster)
    run = {
        "id": "run-1",
        "worker_id": "w",
        "device_reservation_id": "res-1",
        "devices_json": '[{"serial":"w:ABC","usb_port_path":"1-2"}]',
        "test_plan_json": json.dumps({"gsi": {
            "system_path": "/stage/sys.img", "sha256": {"system": "a" * 64}, "gki": True}}),
        "result_json": json.dumps({
            "post_flash": {"verified": True}, "aoa_result": {"adb_recovered": True}}),
    }
    result = HttpAutomationExecutor().flash_partitions(run)
    assert result["success"] is False and result["reconcile_required"] is True


@pytest.mark.parametrize("mismatch", ["automation_run_id", "usb_port_path", "claim_source_id"])
def test_prepare_bootloader_rejects_each_identity_mismatch(monkeypatch, mismatch):
    payload = {
        "action": "bootloader_unlock",
        "automation_run_id": "run-1",
        "devices": ["w:ABC"],
        "usb_port_path": "1-2",
        "claim_source_id": "reservation:res-1",
    }
    payload[mismatch] = {
        "automation_run_id": "wrong",
        "usb_port_path": "1-9",
        "claim_source_id": "reservation:other",
    }[mismatch]
    cluster = service_double(repository=SimpleNamespace(
        renew_reservation=lambda _res: True,
        find_correlated_command=lambda *args: {
            "id": "cmd-bl-1", "status": "running", "payload": payload,
        },
    ))
    monkeypatch.setattr("foundation.ports.cluster.get_cluster_service", lambda: cluster)
    run = {
        "id": "run-1",
        "worker_id": "w",
        "device_reservation_id": "res-1",
        "devices_json": '[{"serial":"w:ABC","usb_port_path":"1-2"}]',
        "test_plan_json": json.dumps({"bootloader": "unlock"}),
        "result_json": "{}",
    }
    result = HttpAutomationExecutor().prepare_bootloader(run)
    assert result["success"] is False and result["reconcile_required"] is True


def test_verify_cluster_post_flash_empty_devices_json_binds_no_usb_port():
    session = FakeSession()
    session.queue(FakeResponse(200, {
        "success": True,
        "rows": [
            {"name": "sys.boot_completed", "value": "1"},
            {"name": "ro.build.fingerprint", "value": "rockchip/rk3566/rk3566:16/RKQ1/1:userdebug/test-keys"},
        ],
    }))
    executor = HttpAutomationExecutor(session=session)
    result = executor._verify_cluster_post_flash(
        {"id": "run-1", "devices_json": "[]"}, "w", ["w:ABC"], {})
    assert result["success"] is True
    method, _url, kwargs = session.calls[0]
    assert method == "POST" and kwargs["json"]["usb_port_path"] == ""


def test_cluster_device_actions_reject_mismatched_usb_port_path():
    from features.cluster.tests.api_hardening_fixture import ClusterApiHardeningFixture

    fixture = ClusterApiHardeningFixture()
    fixture.setUp()
    try:
        for action in ("bootloader_lock", "bootloader_unlock", "props"):
            response = fixture.client.post("/api/cluster/devices/actions", json={
                "worker_id": "worker-246",
                "devices": ["ABC"],
                "action": action,
                "usb_port_path": "9-9",
            })
            assert response.status_code == 409, (action, response.text)
    finally:
        fixture.tearDown()


def prepared_run(monkeypatch, *, target=None):
    source = verified_mapping()
    target = target or source
    monkeypatch.setattr('features.devices.aoa.mapping_service.calibration_store', lambda: SimpleNamespace(
        find_matching=lambda owner, context: {'mapping': target.to_dict(), 'mapping_policy': target.effective_policy}
        if owner == 'alice' and context == target.context else None))
    plan = {'aoa': {'mode': 'user_build_recovery', 'commands': ['click 180 320'],
                    'metadata': {'hid_touch_mode': 'direct', 'calibration': {'mapping': source.to_dict()},
                                 'firmware_compatibility': firmware_declaration(target.context)}}}
    freeze_recovery(plan, 'alice')
    run = {'id': 'run', 'worker_id': 'w', 'created_by': 'alice', 'test_plan_json': json.dumps(plan)}
    inventory = [{'id': 'w:ABC', 'properties': {'usb': '1-2', 'aoa_context': target.context}}]
    repository = SimpleNamespace(list_devices=lambda _: inventory)
    return run, repository, source, target


def test_required_legacy_coordinate_replay_uses_shared_mapping_policy():
    recovery = {
        "run_when_adb_online": True,
        "commands": ["wake", "sleep 5000", "click 180 550", "home"],
        "metadata": {"hid_touch_mode": "pointer", "hid_session_mode": "continuous",
                     "hid_settle_seconds": 2, "calibration": None},
    }
    options = HttpAutomationExecutor.recovery_mapping_options(recovery, {
        "usb_port_path": "1-2",
        "aoa_mapping_options": {"aoa_mapping_policy": "estimated"},
        "aoa_firmware_compatibility": None,
    })
    assert options["aoa_mapping_policy"] == "estimated"
    assert not options.get("aoa_semantic_plan")


def test_automatic_recovery_dispatches_frozen_source_and_target_mapping(monkeypatch):
    run, repository, source, target = prepared_run(monkeypatch, target=verified_mapping(1200, 1920))
    session = FakeSession()
    session.queue(FakeResponse(json_data={'success': True, 'command_id': 'durable-command'}))
    executor = HttpAutomationExecutor(session=session)
    snapshots = executor.snapshot_devices(repository.list_devices, 'w', [{'id': 'w:ABC'}], run)
    run['devices_json'] = json.dumps(snapshots)
    # Changes to subsequent inventory must not affect the run's saved mapping.
    repository.list_devices = lambda _: []
    assert executor.aoa_recover(run)['command_id'] == 'durable-command'
    sent = session.calls[0][2]['json']
    assert sent['aoa_source_touch_mapping'] == source.to_dict()
    assert sent['aoa_touch_mapping'] == target.to_dict()
    assert sent['aoa_mapping_policy'] == 'direct_calibrated'


def test_incompatible_target_is_rejected_before_reserving_or_flashing(monkeypatch):
    run, repository, _, _ = prepared_run(monkeypatch)
    repository.list_devices = lambda _: [{'id': 'w:ABC', 'properties': {
        'usb': '1-2', 'aoa_context': {'model': 'unknown'}}}]
    with pytest.raises(ValueError, match='target device model'):
        HttpAutomationExecutor().snapshot_devices(repository.list_devices, 'w', [{'id': 'w:ABC'}], run)


def test_legacy_run_with_missing_mapping_snapshot_cannot_inject_touch(monkeypatch):
    run, _, _, _ = prepared_run(monkeypatch)
    run['devices_json'] = '[{"serial":"w:ABC","usb_port_path":"1-2"}]'
    session = FakeSession()
    result = HttpAutomationExecutor(session=session).aoa_recover(run)
    assert result['success'] is False
    assert 'snapshot is missing' in result['error']
    assert session.calls == []


def test_mapping_capability_is_required_before_flash(monkeypatch):
    run, repository, _, _ = prepared_run(monkeypatch)
    executor = HttpAutomationExecutor()
    run['devices_json'] = json.dumps(executor.snapshot_devices(repository.list_devices, 'w', [{'id': 'w:ABC'}], run))
    capabilities = dict.fromkeys(['aoa_identity_fencing_v1', 'aoa_hid_modes_v1',
                                  'aoa_usb_hid_v1', 'aoa_record_input_v1'], True)
    repository.get_worker = lambda _: {'capabilities': capabilities}
    cluster = service_double(repository=repository)
    assert 'mapping protocol' in executor.recovery_preflash_error(cluster, 'w', run)
    capabilities['aoa_affine_mapping_v2'] = True
    assert executor.recovery_preflash_error(cluster, 'w', run) == ''


def test_invalid_mapping_does_not_leave_an_untracked_reservation(monkeypatch):
    run, repository, _, _ = prepared_run(monkeypatch)
    run['devices_json'] = '[{"serial":"w:ABC"}]'
    repository.get_reservation_by_source = lambda _: None
    repository.list_devices = lambda _: [{'id': 'w:ABC', 'properties': {'usb': '1-2'}}]
    repository.reserve_devices = Mock()
    cluster = service_double(repository=repository, config=SimpleNamespace(local_worker_id='w'),
                             has_command_agent=lambda _: True)
    monkeypatch.setattr('features.cluster.get_cluster_service', lambda: cluster)
    result = HttpAutomationExecutor().select_devices(run)
    assert result['success'] is False
    assert 'target device model' in result['error']
    repository.reserve_devices.assert_not_called()


def test_changed_firmware_declaration_cannot_reuse_a_frozen_run(monkeypatch):
    run, repository, _, _ = prepared_run(monkeypatch)
    executor = HttpAutomationExecutor(session=FakeSession())
    run['devices_json'] = json.dumps(executor.snapshot_devices(repository.list_devices, 'w', [{'id': 'w:ABC'}], run))
    plan = json.loads(run['test_plan_json'])
    plan['aoa']['metadata']['firmware_compatibility']['sha256'] = 'b' * 64
    run['test_plan_json'] = json.dumps(plan)
    result = executor.aoa_recover(run)
    assert result['success'] is False and 'snapshot changed' in result['error']
    assert executor.session.calls == []
