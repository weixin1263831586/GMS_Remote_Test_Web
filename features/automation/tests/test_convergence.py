"""Unit and integration tests for autonomous convergence (Phases 1, 2, and 3)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from features.auth.constants import AGENT_ROLE, AGENT_SCOPES, CurrentUser
from features.automation.convergence import (
    SESSION_STATUS_AWAITING_APPROVAL,
    SESSION_STATUS_AWAITING_TRIAGE,
    SESSION_STATUS_CONVERGED,
    SESSION_STATUS_FULL_REGRESSION,
    SESSION_STATUS_HALTED,
    SESSION_STATUS_READY_FULL_REGRESSION,
    SESSION_STATUS_VERIFYING,
    ConvergencePolicy,
    ConvergenceService,
    ConvergenceSessionCreateRequest,
    PatchProposalRequest,
)
from features.automation.convergence_analysis import (
    cluster_report_failures,
    detect_flaky_cases,
    diff_failure_sets,
    plan_incremental_strategy,
    validate_patch_proposal,
)
from features.automation.models import AutomationRunCreateRequest
from features.automation.plan_store import insert_prepared_run
from features.automation.repository import AutomationStore
from features.automation.service import AutomationService
from features.automation.tests.run_seed import seed_run


VALID_FRAMEWORK_DIFF = """--- a/frameworks/base/services/core/java/com/android/server/wm/DisplayPolicy.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/DisplayPolicy.java
@@ -100,3 +100,4 @@
     void updateLayout() {
-        return;
+        applyInsets();
     }
"""

VALID_VENDOR_DIFF = """--- a/hardware/rockchip/audio/tinyalsa_hal/audio_hw.c
+++ b/hardware/rockchip/audio/tinyalsa_hal/audio_hw.c
@@ -42,3 +42,4 @@
     int ret = 0;
-    return -1;
+    return ret;
"""

CHEAT_CTS_DIFF = """--- a/cts/tests/tests/media/src/android/media/cts/AudioTest.java
+++ b/cts/tests/tests/media/src/android/media/cts/AudioTest.java
@@ -10,2 +10,3 @@
+    @Ignore
     public void testPlayback() {}
"""

CHEAT_SELINUX_DIFF = """--- a/device/rockchip/common/init.rk3588.rc
+++ b/device/rockchip/common/init.rk3588.rc
@@ -10,2 +10,3 @@
 on boot
+    exec -- /system/bin/setenforce 0
"""


def _make_human(user_id: str = "user-1", username: str = "hcq") -> CurrentUser:
    return CurrentUser(id=user_id, username=username, role="user")


def _make_agent(owner_id: str = "user-1") -> CurrentUser:
    return CurrentUser(
        id="agent:conv-1",
        username="agent:conv-1",
        role=AGENT_ROLE,
        resource_owner_id=owner_id,
        extra_permissions=frozenset({"automation.read", "automation.convergence"}),
    )


def _seed_baseline_run(service: AutomationService, owner_id: str = "user-1", status: str = "completed") -> dict:
    run_id = service.new_run_id()
    req = AutomationRunCreateRequest(
        profile_id="manual",
        source_type="manual",
        source_key=f"manual:{run_id}",
        project="rk3588-sdk",
        branch="android15",
        devices=["RK3588DEV01"],
        test_plan={
            "test_type": "CTS",
            "test_suite": "android-cts",
            "build": {"provider": "ssh", "server_id": "srv-1", "clean_mode": "incremental"},
            "flash": {"mode": "auto"},
        },
    )
    run_dict = req.to_run_dict(run_id)
    run_dict["created_by"] = owner_id
    run_dict["created_by_username"] = "hcq"
    run_dict["actor_id"] = owner_id
    with service.store._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        insert_prepared_run(conn, {"run": run_dict, "secrets": {}})
        conn.commit()
    return seed_run(service.store, run_id, status=status, report_id=f"rep-{run_id}")


# ---------------------------------------------------------------------------
# Phase 1: Failure clustering, env triage & anti-cheat patch guardrails
# ---------------------------------------------------------------------------


def test_agent_scopes_include_automation_convergence():
    assert "automation.read" in AGENT_SCOPES
    assert "automation.convergence" in AGENT_SCOPES


def test_cluster_report_failures_deduplicates_and_separates_env_errors():
    report = {
        "report_id": "rep-1",
        "failures": [
            {
                "module": "CtsWindowManagerDeviceTestCases",
                "test_class": "android.server.wm.DisplayPolicyTests",
                "test_name": "testInsetsA",
                "error_message": "AssertionError: expected insets at 0x7f881122 pid=1234",
                "stack_trace": "at com.android.server.wm.DisplayPolicy.updateLayout(DisplayPolicy.java:101)",
            },
            {
                "module": "CtsWindowManagerDeviceTestCases",
                "test_class": "android.server.wm.DisplayPolicyTests",
                "test_name": "testInsetsB",
                "error_message": "AssertionError: expected insets at 0x7f993344 pid=5678",
                "stack_trace": "at com.android.server.wm.DisplayPolicy.updateLayout(DisplayPolicy.java:101)",
            },
            {
                "module": "CtsMediaAudioTestCases",
                "test_class": "android.media.audio.cts.AudioTrackTest",
                "test_name": "testRouting",
                "error_message": "IllegalStateException: audio route not ready",
                "stack_trace": "",
            },
        ],
    }
    triage = cluster_report_failures(report, run={"status": "completed"})
    assert triage["triage_kind"] == "code_failure"
    assert triage["actionable_failures"] == 3
    assert len(triage["clusters"]) == 2
    assert triage["clusters"][0]["count"] == 2
    assert "com.android.server.wm.DisplayPolicy" in triage["clusters"][0]["class_hints"]

    env_triage = cluster_report_failures({}, run={"status": "aoa_failed", "error": "AOA timeout"})
    assert env_triage["triage_kind"] == "environment_failure"
    assert "AOA timeout" in env_triage["environment_reason"]


def test_validate_patch_proposal_blocks_anti_cheat_and_checks_allowlist():
    ok = validate_patch_proposal(VALID_FRAMEWORK_DIFF, allowed_path_prefixes=["frameworks/"])
    assert ok["valid"] is True
    assert ok["allowlist_matched"] is True
    assert ok["touched_files"] == ["frameworks/base/services/core/java/com/android/server/wm/DisplayPolicy.java"]

    outside = validate_patch_proposal(VALID_VENDOR_DIFF, allowed_path_prefixes=["frameworks/"])
    assert outside["valid"] is True
    assert outside["allowlist_matched"] is False

    cts_cheat = validate_patch_proposal(CHEAT_CTS_DIFF)
    assert cts_cheat["valid"] is False
    assert any("test_suite_modification" in v for v in cts_cheat["violations"])
    assert any("test_ignore_annotation" in v for v in cts_cheat["violations"])

    selinux_cheat = validate_patch_proposal(CHEAT_SELINUX_DIFF)
    assert selinux_cheat["valid"] is False
    assert any("selinux_permissive" in v for v in selinux_cheat["violations"])


# ---------------------------------------------------------------------------
# Phase 3: Incremental build/flash mapping & flaky oscillation detection
# ---------------------------------------------------------------------------


def test_plan_incremental_strategy_maps_layers():
    fw = plan_incremental_strategy(["frameworks/base/services/core/java/com/android/server/wm/DisplayPolicy.java"])
    assert fw["build_targets"] == ["systemimage"]
    assert fw["flash_partitions"] == ["system"]
    assert fw["full_flash_required"] is False

    vendor = plan_incremental_strategy(["hardware/rockchip/audio/tinyalsa_hal/audio_hw.c"])
    assert vendor["build_targets"] == ["vendorimage"]
    assert vendor["flash_partitions"] == ["vendor"]
    assert vendor["full_flash_required"] is False

    kernel = plan_incremental_strategy(["kernel/drivers/gpu/drm/rockchip/dw_hdmi.c"])
    assert kernel["build_targets"] == ["bootimage"]
    assert kernel["flash_partitions"] == ["boot"]

    fallback = plan_incremental_strategy(["unknown_top_level/custom.mk"])
    assert fallback["full_flash_required"] is True
    assert fallback["flash_partitions"] == ["full"]


def test_detect_flaky_cases_identifies_oscillation():
    history = [
        ["ModA::CaseStable", "ModB::CaseFlaky"],
        ["ModA::CaseStable"],
        ["ModA::CaseStable", "ModB::CaseFlaky"],
    ]
    assert detect_flaky_cases(history, flip_threshold=2) == ["ModB::CaseFlaky"]

    diff = diff_failure_sets(
        ["ModA::Case1", "ModB::CaseFlaky"],
        ["ModB::CaseFlaky"],
        quarantined_flaky=["ModB::CaseFlaky"],
    )
    assert diff["fixed"] == ["ModA::Case1"]
    assert diff["current_count"] == 0


# ---------------------------------------------------------------------------
# Phase 1 + 2 + 3 End-to-End Convergence State Machine
# ---------------------------------------------------------------------------


def test_full_convergence_loop_with_approval_targeted_rerun_and_export(tmp_path: Path):
    store = AutomationStore(tmp_path / "automation.sqlite3")
    auto_svc = AutomationService(store=store, profiles_path=tmp_path / "profiles.json")
    human = _make_human()
    agent = _make_agent()

    reports: dict[str, dict] = {}
    conv = ConvergenceService(auto_svc, report_loader=lambda run: reports.get(run["id"]))

    base_run = _seed_baseline_run(auto_svc)
    reports[base_run["id"]] = {
        "report_id": base_run["report_id"],
        "failures": [
            {
                "module": "CtsWindowManagerDeviceTestCases",
                "test_class": "android.server.wm.DisplayPolicyTests",
                "test_name": "testInsetsA",
                "error_message": "AssertionError: missing inset",
            }
        ],
    }

    # Human creates session (Agent is forbidden from creating sessions)
    with pytest.raises(PermissionError):
        conv.create_session(
            ConvergenceSessionCreateRequest(name="Agent attempt", base_run_id=base_run["id"]),
            agent,
        )

    session = conv.create_session(
        ConvergenceSessionCreateRequest(
            name="RK3588 CTS Convergence",
            base_run_id=base_run["id"],
            policy=ConvergencePolicy(
                auto_approve_within_allowlist=False,
                allowed_path_prefixes=["frameworks/"],
            ),
        ),
        human,
    )
    assert session["status"] == SESSION_STATUS_AWAITING_TRIAGE
    assert session["baseline_failure_count"] == 1

    # Agent fetches structured evidence bundle
    evidence = conv.get_evidence_bundle(session["id"], agent)
    assert len(evidence["clusters"]) == 1
    cluster_id = evidence["clusters"][0]["cluster_id"]

    # Agent proposes fix -> queued for human approval (Phase 1 HITL)
    proposal_res = conv.submit_patch_proposal(
        session["id"],
        PatchProposalRequest(
            summary="Fix DisplayPolicy inset layout",
            unified_diff=VALID_FRAMEWORK_DIFF,
            target_cluster_ids=[cluster_id],
            verification_phase="targeted",
        ),
        agent,
    )
    assert proposal_res["auto_approved"] is False
    assert proposal_res["session"]["status"] == SESSION_STATUS_AWAITING_APPROVAL
    iter_id = proposal_res["iteration"]["id"]

    # Human approves -> dispatches targeted verification run with incremental strategy
    approved = conv.approve_iteration(session["id"], iter_id, human)
    assert approved["session"]["status"] == SESSION_STATUS_VERIFYING
    verify_run_id = approved["run_id"]
    verify_run = auto_svc.get_run(verify_run_id)
    verify_plan = json.loads(verify_run["test_plan_json"])
    assert verify_plan["modules"] == ["CtsWindowManagerDeviceTestCases"]
    assert verify_plan["build"]["clean_mode"] == "incremental"
    assert verify_plan["convergence_incremental_strategy"]["flash_partitions"] == ["system"]
    assert len(verify_plan["build"]["convergence_patches"]) == 1

    # Targeted verification passes -> worker tick advances to ready_full_regression
    seed_run(store, verify_run_id, status="completed", report_id="rep-verify-1")
    reports[verify_run_id] = {"report_id": "rep-verify-1", "failures": []}
    tick_res = conv.tick()
    assert tick_res["transitioned_sessions"] == 1
    session = conv.get_session(session["id"], agent, sync=False)
    assert session["status"] == SESSION_STATUS_READY_FULL_REGRESSION

    # Agent triggers final full regression -> passes -> converged!
    full_res = conv.trigger_full_regression(session["id"], agent)
    assert full_res["session"]["status"] == SESSION_STATUS_FULL_REGRESSION
    full_run_id = full_res["run_id"]
    full_plan = json.loads(auto_svc.get_run(full_run_id)["test_plan_json"])
    assert "modules" not in full_plan

    seed_run(store, full_run_id, status="completed", report_id="rep-full-1")
    reports[full_run_id] = {"report_id": "rep-full-1", "failures": []}
    session = conv.get_session(session["id"], agent, sync=True)
    assert session["status"] == SESSION_STATUS_CONVERGED

    # Phase 3: Export clean verified patch series
    exported = conv.export_patch_series(session["id"], agent)
    assert exported["converged"] is True
    assert exported["summary"]["fixed_failures"] == 1
    assert len(exported["patch_series"]) == 1
    assert "DisplayPolicy.java" in exported["combined_unified_diff"]


def test_regression_triggers_automatic_patch_rollback_and_auto_approve(tmp_path: Path):
    store = AutomationStore(tmp_path / "automation.sqlite3")
    auto_svc = AutomationService(store=store, profiles_path=tmp_path / "profiles.json")
    human = _make_human()
    agent = _make_agent()

    reports: dict[str, dict] = {}
    conv = ConvergenceService(auto_svc, report_loader=lambda run: reports.get(run["id"]))

    base_run = _seed_baseline_run(auto_svc)
    reports[base_run["id"]] = {
        "report_id": base_run["report_id"],
        "failures": [
            {
                "module": "CtsWindowManagerDeviceTestCases",
                "test_class": "android.server.wm.DisplayPolicyTests",
                "test_name": "testInsetsA",
                "error_message": "AssertionError: missing inset",
            }
        ],
    }

    session = conv.create_session(
        ConvergenceSessionCreateRequest(
            name="Auto-approve Regression Rollback Test",
            base_run_id=base_run["id"],
            policy=ConvergencePolicy(
                auto_approve_within_allowlist=True,
                allowed_path_prefixes=["frameworks/"],
                max_stagnant_rounds=3,
            ),
        ),
        human,
    )

    # Auto-approved because path is inside allowlist
    res = conv.submit_patch_proposal(
        session["id"],
        PatchProposalRequest(
            summary="Bad patch causing regression",
            unified_diff=VALID_FRAMEWORK_DIFF,
            verification_phase="module_regression",
        ),
        agent,
    )
    assert res["auto_approved"] is True
    run_id = res["run_id"]

    # Verification introduces a NEW regression failure
    seed_run(store, run_id, status="completed", report_id="rep-reg-1")
    reports[run_id] = {
        "report_id": "rep-reg-1",
        "failures": [
            {
                "module": "CtsWindowManagerDeviceTestCases",
                "test_class": "android.server.wm.DisplayPolicyTests",
                "test_name": "testNewRegression",
                "error_message": "NullPointerException: regression",
            }
        ],
    }
    synced = conv.get_session(session["id"], agent, sync=True)
    assert synced["status"] == SESSION_STATUS_AWAITING_TRIAGE
    assert synced["active_patch_count"] == 0
    assert len(synced["rolled_back_patches"]) == 1
    assert "regression" in synced["rolled_back_patches"][0]["rollback_reason"]


def test_environment_failure_halts_without_code_edit(tmp_path: Path):
    store = AutomationStore(tmp_path / "automation.sqlite3")
    auto_svc = AutomationService(store=store, profiles_path=tmp_path / "profiles.json")
    human = _make_human()
    conv = ConvergenceService(auto_svc, report_loader=lambda _run: {})

    base_run = _seed_baseline_run(auto_svc, status="flash_failed")
    session = conv.create_session(
        ConvergenceSessionCreateRequest(name="Env Failure Session", base_run_id=base_run["id"]),
        human,
    )
    assert session["status"] == SESSION_STATUS_HALTED
    assert "Environment/device failure" in session["halt_reason"]


def test_convergence_patch_apply_and_rollback_on_real_tree(tmp_path: Path):
    import subprocess

    from features.build.convergence_patch import (
        convergence_patch_receipt_path,
        prepare_convergence_patch_build,
    )
    from features.build.executor import PreparedCommand

    sdk_root = tmp_path / "sdk"
    target = sdk_root / "frameworks/base/services/core/java/com/android/server/wm/DisplayPolicy.java"
    target.parent.mkdir(parents=True, exist_ok=True)
    original_content = (
        "class DisplayPolicy {\n"
        "    int layoutWindow() {\n"
        "        return oldInset();\n"
        "    }\n"
        "}\n"
    )
    target.write_text(original_content, encoding="utf-8")

    diff = (
        "--- a/frameworks/base/services/core/java/com/android/server/wm/DisplayPolicy.java\n"
        "+++ b/frameworks/base/services/core/java/com/android/server/wm/DisplayPolicy.java\n"
        "@@ -1,5 +1,5 @@\n"
        " class DisplayPolicy {\n"
        "     int layoutWindow() {\n"
        "-        return oldInset();\n"
        "+        return fixedInset();\n"
        "     }\n"
        " }\n"
    )
    base_cmd = PreparedCommand(
        command="make -j4",
        workspace=str(sdk_root),
        artifact_patterns=["out/update.img"],
        init_commands=[],
    )
    wrapped = prepare_convergence_patch_build(
        base_cmd,
        [{"patch_id": "p1", "iteration_index": 1, "summary": "Fix inset", "unified_diff": diff}],
        job_id="build_conv_test1",
        keep_patch=False,
    )
    assert len(wrapped.init_commands) == 1
    assert len(wrapped.exit_trap_commands) == 1

    apply_res = subprocess.run(wrapped.init_commands[0], shell=True, capture_output=True, text=True)
    assert apply_res.returncode == 0, apply_res.stderr
    assert "fixedInset()" in target.read_text(encoding="utf-8")

    receipt_file = Path(convergence_patch_receipt_path("build_conv_test1", str(sdk_root)))
    assert receipt_file.is_file()
    receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert receipt["applied_convergence_patches"][0]["patch_id"] == "p1"

    cleanup_res = subprocess.run(wrapped.exit_trap_commands[0], shell=True, capture_output=True, text=True)
    assert cleanup_res.returncode == 0, cleanup_res.stderr
    assert target.read_text(encoding="utf-8") == original_content


def test_convergence_run_inherits_encrypted_secrets_and_singular_gerrit_patch(tmp_path: Path):
    store = AutomationStore(tmp_path / "automation.sqlite3")
    auto_svc = AutomationService(store=store, profiles_path=tmp_path / "profiles.json")
    human = _make_human()
    agent = _make_agent()

    reports: dict[str, dict] = {}
    conv = ConvergenceService(auto_svc, report_loader=lambda run: reports.get(run["id"]))
    base_run = _seed_baseline_run(auto_svc)
    with store._connect() as conn:
        conn.execute(
            "INSERT INTO automation_run_secrets (run_id, name, encrypted_value, updated_at) VALUES (?, ?, ?, ?)",
            (base_run["id"], "build_server_password", "enc:secret-ciphertext-xyz", "2026-12-22T00:00:00Z"),
        )
        conn.commit()
    reports[base_run["id"]] = {
        "report_id": base_run["report_id"],
        "failures": [
            {
                "module": "CtsWindowManagerDeviceTestCases",
                "test_class": "android.server.wm.DisplayPolicyTests",
                "test_name": "testInsetsA",
                "error_message": "AssertionError: missing inset",
            }
        ],
    }

    session = conv.create_session(
        ConvergenceSessionCreateRequest(
            name="Secret & Gerrit Alignment Test",
            base_run_id=base_run["id"],
            policy=ConvergencePolicy(auto_approve_within_allowlist=True, allowed_path_prefixes=["frameworks/"]),
        ),
        human,
    )
    res = conv.submit_patch_proposal(
        session["id"],
        PatchProposalRequest(
            summary="Apply Gerrit + diff patch",
            unified_diff=VALID_FRAMEWORK_DIFF,
            gerrit_patch={"change_id": "12345", "patchset": "2", "project": "platform/frameworks/base"},
        ),
        agent,
    )
    new_run_id = res["run_id"]
    assert store.get_run_secret(new_run_id, "build_server_password") == "enc:secret-ciphertext-xyz"
    new_plan = json.loads(auto_svc.get_run(new_run_id)["test_plan_json"])
    assert isinstance(new_plan["build"]["gerrit_patch"], dict)
    assert new_plan["build"]["gerrit_patch"]["change_id"] == "12345"
    assert new_plan["build"]["gerrit_keep_patch"] is False
    assert new_plan["build"]["convergence_keep_patch"] is False


def test_apply_incremental_build_strategy_rewrites_make_and_exports_env():
    from features.automation.build_inputs import apply_incremental_build_strategy

    strategy = {
        "build_targets": ["systemimage"],
        "flash_partitions": ["system"],
        "full_flash_required": False,
    }
    direct = apply_incremental_build_strategy({"build_command": "m -j16"}, strategy)
    assert "GMS_CONVERGENCE_BUILD_TARGETS='systemimage'" in direct["build_command"]
    assert "GMS_CONVERGENCE_FLASH_PARTITIONS='system'" in direct["build_command"]
    assert direct["build_command"].endswith("m -j16 systemimage")

    script = apply_incremental_build_strategy({"build_command": "./build.sh -AUCKu"}, strategy)
    assert "GMS_CONVERGENCE_BUILD_TARGETS='systemimage'" in script["build_command"]
    assert script["build_command"].endswith("./build.sh -AUCKu")


def test_multi_case_and_multi_module_include_filters_end_to_end():
    from foundation.execution_spec import ExecutionSpecError, build_argv_from_spec

    argv = build_argv_from_spec({
        "test_type": "cts",
        "suite_path": "/opt/GMS-Suite/android-cts/tools",
        "devices": ["DEV001"],
        "include_filters": [
            "CtsWindowManagerDeviceTestCases android.server.wm.DisplayPolicyTests#testA",
            "CtsSensorTestCases android.hardware.cts.SensorTest#testB",
        ],
    })
    assert "--include-filter" in argv
    assert "CtsWindowManagerDeviceTestCases android.server.wm.DisplayPolicyTests#testA" in argv
    assert "CtsSensorTestCases android.hardware.cts.SensorTest#testB" in argv

    with pytest.raises(ExecutionSpecError):
        build_argv_from_spec({
            "test_type": "cts",
            "suite_path": "/opt/GMS-Suite/android-cts/tools",
            "devices": ["DEV001"],
            "retry_dir": "2026.12.21_10.00.00",
            "include_filters": ["CtsSensorTestCases"],
        })
