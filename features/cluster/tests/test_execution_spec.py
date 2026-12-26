from __future__ import annotations

import pytest

from features.cluster.jobs.execution_spec import (
    build_argv_from_spec,
    build_default_argv,
    canonicalize_execution_spec,
    normalize_retry_dir,
    parse_gms_auto_argv,
    resolve_gms_auto_script_path,
)
from foundation.task_runtime.execution_spec import (
    ExecutionSpecError,
    build_device_args,
    build_preview_argv,
    find_tradefed_binary_in_dir,
)
from foundation.web.error_model import ApiError


def _spec(**updates):
    spec = {
        "test_type": "cts",
        "suite_path": "/srv/GMS-Suite/android-cts/tools",
        "module": "",
        "test_case": "",
        "retry_dir": "",
        "devices": ["ABC"],
        "local_server": "",
        "copy_remote": False,
        "no_retry": False,
    }
    spec.update(updates)
    return spec


@pytest.mark.parametrize(
    ("updates", "message"),
    [
        ({"test_case": "Case#test"}, "test_case requires module"),
        (
            {"module": "CtsFoo", "retry_dir": "2026.08.10_01.02.03"},
            "retry_dir cannot be combined",
        ),
        ({"copy_remote": True}, "copy_remote requires local_server"),
        ({"devices": []}, "requires at least one device"),
    ],
)
def test_invalid_execution_spec_combinations_are_rejected(updates, message):
    with pytest.raises(ApiError, match=message):
        build_argv_from_spec(_spec(**updates))


def test_execution_spec_test_type_must_match_suite_family():
    with pytest.raises(ApiError, match="incompatible with VTS"):
        canonicalize_execution_spec(
            _spec(),
            suite_path="/srv/GMS-Suite/android-vts/tools",
            suite_type="VTS",
            devices=["worker-1:ABC"],
            worker_id="worker-1",
        )


@pytest.mark.parametrize("raw_type", ["CTS-ON-GSI", "cts-on-gsi", "cts_on_gsi", "GSI"])
def test_cts_on_gsi_alias_normalizes_to_gsi(raw_type):
    canonical = canonicalize_execution_spec(
        _spec(test_type=raw_type),
        suite_path="/srv/GMS-Suite/android-cts/tools",
        suite_type="CTS",
        devices=["worker-1:ABC"],
        worker_id="worker-1",
    )
    assert canonical["test_type"] == "gsi"
    argv = build_argv_from_spec(_spec(test_type=raw_type))
    assert argv[:2] == ["/srv/GMS-Suite/run_GMS_Test_Auto.sh", "gsi"]


def test_normalize_retry_dir_and_script_path_resolution():
    assert normalize_retry_dir("/srv/GMS-Suite/android-vts/results/2026.12.22_14.57.17/") == "2026.12.22_14.57.17"
    assert normalize_retry_dir("2026.12.22_14.57.17\\") == "2026.12.22_14.57.17"
    assert normalize_retry_dir("..", strict=False) == ""
    with pytest.raises(ExecutionSpecError, match="invalid retry_dir"):
        normalize_retry_dir("..", strict=True)

    assert resolve_gms_auto_script_path("/home/hcq/GMS-Suite/android-vts-17_r3/android-vts/tools") == (
        "/home/hcq/GMS-Suite/run_GMS_Test_Auto.sh"
    )
    assert resolve_gms_auto_script_path("") == "run_GMS_Test_Auto.sh"


def test_build_preview_argv_uses_canonical_device_args_and_retry():
    assert build_device_args(["DEV1", "DEV2"]) == "--shard-count 2 -s DEV1 -s DEV2"
    preview = build_preview_argv(
        test_type="CTS-ON-GSI",
        suite_path="",
        retry_dir="/results/2026.12.22_14.57.17/",
        devices=["DEV1", "DEV2"],
    )
    assert preview == [
        "run_GMS_Test_Auto.sh",
        "gsi",
        "retry",
        "2026.12.22_14.57.17",
        "--device-args",
        "--shard-count 2 -s DEV1 -s DEV2",
    ]


def test_parse_gms_auto_argv_round_trips_module_and_retry():
    argv = build_argv_from_spec(
        _spec(
            module="CtsCameraTestCases",
            test_case="CameraTest#testOpen",
            include_filters=["CtsMediaTestCases android.media.Foo"],
        )
    )
    parsed = parse_gms_auto_argv(argv)
    assert parsed["test_type"] == "cts"
    assert parsed["is_retry"] is False
    assert parsed["module"] == "CtsCameraTestCases"
    assert parsed["test_case"] == "CameraTest#testOpen"
    assert parsed["suite_path"] == "/srv/GMS-Suite/android-cts/tools"
    assert parsed["requested_modules"] == ["CtsCameraTestCases", "CtsMediaTestCases"]

    retry_argv = build_argv_from_spec(_spec(retry_dir="/tmp/results/2026.12.22_14.57.17/"))
    retry_parsed = parse_gms_auto_argv(retry_argv)
    assert retry_parsed["is_retry"] is True
    assert retry_parsed["retry_dir"] == "2026.12.22_14.57.17"
    assert retry_parsed["requested_modules"] == []


def test_find_tradefed_binary_and_default_argv_share_discovery(tmp_path):
    tools = tmp_path / "android-apts" / "tools"
    tools.mkdir(parents=True)
    launcher = tools / "apts-tradefed"
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o755)

    assert find_tradefed_binary_in_dir(str(tools)) == str(launcher.resolve())
    argv, suite_path, _ = build_default_argv(
        suite_path=str(tools),
        suite_key="",
        worker_id="local",
        local_worker_id="local",
        available_suites=[],
    )
    assert argv == [str(launcher.resolve()), "list", "devices"]
    assert suite_path == str(tools)
