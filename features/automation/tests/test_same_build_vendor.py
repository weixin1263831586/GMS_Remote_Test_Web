"""Regression coverage for the same-build partition contract."""
import json
from unittest.mock import Mock, patch

import pytest

from features.automation.plan_models import partition_expected_hashes, validate_partition_plan
from features.build.executor import SshTmuxBuildBackend


def _plan():
    return {"build": {"server_id": "server"}, "flash": {"mode": "firmware"},
            "aoa": {"mode": "user_build_recovery"},
            "gsi": {"vendor_from_build": True, "gki": True, "sha256": {}}}


def test_auto_vendor_requires_registered_build_and_frozen_receipt():
    plan = _plan()
    validate_partition_plan(plan)
    with pytest.raises(ValueError, match="Missing sealed"):
        partition_expected_hashes(plan, {})
    state = {"build_receipt": {"job_id": "job", "artifact_sha256": "a" * 64,
                              "vendor_artifact": {"path": "/build/vendor_boot-debug.img", "sha256": "b" * 64}}}
    assert partition_expected_hashes(plan, state) == {"vendor": "b" * 64}
    assert plan["gsi"]["sha256"] == {}
    plan["gsi"]["vendor_path"] = "/other/vendor_boot-debug.img"
    with pytest.raises(ValueError, match="no manual"):
        validate_partition_plan(plan)


def test_poll_build_waits_for_background_sealing_before_same_build_check():
    from features.automation.executors import HttpAutomationExecutor

    artifacts = [
        {"path": "/sdk/update.img", "sha256": "a" * 64, "fresh_for_attempt": True},
        {"path": "/sdk/vendor_boot-debug.img", "sha256": "b" * 64, "fresh_for_attempt": True},
    ]
    run = {"id": "run", "jenkins_build_number": "job-1",
           "test_plan_json": json.dumps({
               "build": {"provider": "ssh"}, "flash": {"mode": "firmware"},
               "gsi": {"vendor_from_build": True},
           })}
    build = Mock()
    build.poll_job.return_value = {
        "id": "job-1", "status": "completed", "artifacts": artifacts,
        "evidence_seal": {"state": "pending", "attempts": 0},
    }
    with patch("features.build.get_build_service", return_value=build):
        pending = HttpAutomationExecutor().poll_build(run)
    assert pending["success"] is True
    assert pending["building"] is True
    assert pending["evidence_pending"] is True
    assert not pending.get("artifact_error")

    build.poll_job.return_value = {
        "id": "job-1", "status": "completed", "artifacts": artifacts,
        "evidence_seal": {"state": "sealed", "attempts": 1},
    }
    with patch("features.build.get_build_service", return_value=build):
        sealed = HttpAutomationExecutor().poll_build(run)
    assert sealed["building"] is False
    assert sealed["vendor_artifact"]["sha256"] == "b" * 64


def test_discovery_registers_only_fresh_sibling():
    backend = SshTmuxBuildBackend()
    update = {"path": "/sdk/rockdev/Image-1/update.img", "size": 10}
    vendor = {"path": "/sdk/rockdev/Image-1/vendor_boot-debug.img", "size": 5}
    other = {"path": "/sdk/rockdev/Image-2/vendor_boot-debug.img", "size": 5}
    job = {"automation_run_id": "run", "remote_workspace": "/sdk",
           "manifest_json": json.dumps({"require_vendor_boot": True})}
    backend.discover_artifacts = Mock(return_value=[update, vendor, other])
    result = backend._ats_partition_artifacts({}, job, [update], "/sdk/.start")
    assert result == [{**update, "fresh_for_attempt": True}, {**vendor, "fresh_for_attempt": True}]
    backend.discover_artifacts.assert_called_once_with(
        server={}, workspace="/sdk",
        patterns=["rockdev/Image-1/update.img", "rockdev/Image-1/vendor_boot-debug.img"], newer_than="/sdk/.start")
    backend.discover_artifacts.return_value = [update]
    result = backend._ats_partition_artifacts({}, job, [update, vendor], "/sdk/.start")
    assert result == [{**update, "fresh_for_attempt": True}, vendor]
    backend.discover_artifacts.reset_mock()
    job["manifest_json"] = "{}"
    assert backend._ats_partition_artifacts({}, job, [update], "/sdk/.start") == [update]
    backend.discover_artifacts.assert_not_called()


def test_poll_build_non_gki_matches_boot_debug_img():
    from features.automation.executors import HttpAutomationExecutor

    artifacts = [
        {"path": "/sdk/update.img", "sha256": "a" * 64, "fresh_for_attempt": True},
        {"path": "/sdk/boot-debug.img", "sha256": "c" * 64, "fresh_for_attempt": True},
    ]
    run = {"id": "run-nongki", "jenkins_build_number": "job-2",
           "test_plan_json": json.dumps({
               "build": {"provider": "ssh"}, "flash": {"mode": "firmware"},
               "gsi": {"vendor_from_build": True, "gki": False},
           })}
    build = Mock()
    build.poll_job.return_value = {
        "id": "job-2", "status": "completed", "artifacts": artifacts,
        "evidence_seal": {"state": "sealed", "attempts": 1},
    }
    with patch("features.build.get_build_service", return_value=build):
        sealed = HttpAutomationExecutor().poll_build(run)
    assert sealed["building"] is False
    assert not sealed.get("artifact_error")
    assert sealed["vendor_artifact"]["path"] == "/sdk/boot-debug.img"
    assert sealed["vendor_artifact"]["sha256"] == "c" * 64


def test_partition_matrix_vts_cts_on_gsi_gts_root():
    base = {"flash": {"mode": "firmware"}, "aoa": {"mode": "user_build_recovery"}}
    # CTS-ON-GSI: system.img only (system_fingerprint is optional)
    validate_partition_plan({**base, "gsi": {
        "system_path": "/srv/gsi/system.img", "gki": True,
    }})
    validate_partition_plan({**base, "gsi": {
        "system_path": "/srv/gsi/system.img", "system_fingerprint": "google/gsi:16/BP4A", "gki": True,
    }})
    # VTS (manual debug boot, GKI=True)
    validate_partition_plan({**base, "gsi": {
        "system_path": "/srv/gsi/system.img", "system_fingerprint": "google/gsi:16/BP4A",
        "vendor_path": "/srv/gsi/vendor_boot-debug.img", "gki": True,
    }})
    # GTS-ROOT (manual debug boot, non-GKI boot-debug.img)
    validate_partition_plan({**base, "gsi": {
        "vendor_path": "/srv/gsi/boot-debug.img", "gki": False,
    }})


def test_build_clean_mode_and_grf_ssi_parameters():
    from features.automation.build_inputs import build_parameters, effective_build_command

    params = build_parameters({
        "parameters": {
            "workspace": "/home/hcq/6_Android16_0623",
            "lunch_target": "ssi_16_arm64-bp4a-userdebug",
            "build_command": "rkbuild_build all",
            "clean_mode": "make_clean",
            "build_architecture": "grf_ssi",
            "vendor_workspace": "/home/hcq/4_Android14_0302",
            "vendor_lunch_target": "rk3562_u-userdebug",
            "grf_config": {
                "Android_SYSTEM_SDK": "/home/hcq/6_Android16_0623",
                "Android_VENDOR_SDK": "/home/hcq/4_Android14_0302",
                "images_dir": "/home/hcq/6_Android16_0623/rockdev/Image-rk3562_u",
            },
        },
    })
    assert params["clean_mode"] == "make_clean"
    assert params["build_architecture"] == "grf_ssi"
    assert effective_build_command(params) == "make clean && rkbuild_build all"
    assert effective_build_command({"build_command": "./build.sh -UCKApu -J 8", "clean_mode": "incremental"}) == "./build.sh -UCKApu -J 8"

    with pytest.raises(ValueError, match="Vendor SDK"):
        build_parameters({"parameters": {"build_architecture": "grf_ssi", "vendor_lunch_target": "rk3562_u-userdebug"}})
    with pytest.raises(ValueError, match="清理模式"):
        build_parameters({"parameters": {"clean_mode": "invalid_mode"}})
