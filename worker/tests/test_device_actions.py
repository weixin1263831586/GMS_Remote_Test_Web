from __future__ import annotations

import io
import subprocess
import tarfile
import urllib.request
import zipfile
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from foundation.net.outbound import ResolvedOutboundTarget, UnsafeOutboundURLError
from foundation.proc.command_result import CommandResult
from worker.android_inspection import _aapt2_path
from worker.config import WorkerConfig
from worker.device_actions import execute_device_action, execute_usbip_action, flash_firmware
from worker.suite_actions import execute_suite_action, import_suite_report, prepare_suite_export


def test_aapt2_path_accepts_configured_worker_binary(tmp_path):
    binary = tmp_path / "aapt2"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    with patch.dict("os.environ", {"GMS_WORKER_AAPT2_PATH": str(binary)}):
        assert _aapt2_path() == str(binary)


def test_device_action_strips_worker_namespace_and_uses_argv():
    probe = [{"serial": "ABC", "state": "available"}]
    completed = CommandResult(stdout="rebooting\n", stderr="")
    with patch("worker.device_actions.probe_devices", return_value=probe), patch(
        "worker.device_actions.run_local_command", return_value=completed
    ) as run:
        result = execute_device_action("reboot_bootloader", ["worker-246:ABC"])
    assert result["summary"] == {"total": 1, "success": 1, "failed": 0}
    assert run.call_args.args[0] == ["adb", "-s", "ABC", "reboot", "bootloader"]
    assert run.call_args.kwargs == {"timeout": 30}


@pytest.mark.parametrize(("action", "target"), [
    ("reboot_recovery", "recovery"), ("reboot_fastbootd", "fastboot"),
])
def test_special_reboot_uses_typed_target_and_fencing(action, target):
    from unittest.mock import Mock

    validate = Mock()
    with patch("worker.device_actions.probe_devices", return_value=[{"serial": "ABC", "state": "available"}]), patch(
        "worker.device_actions.run_local_command", return_value=CommandResult()
    ) as run:
        result = execute_device_action(action, ["worker-246:ABC"], {"_validate_fencing": validate})
    assert result["summary"]["success"] == 1
    assert run.call_args.args[0] == ["adb", "-s", "ABC", "reboot", target]
    assert validate.call_count >= 2


def test_reboot_rockusb_loader_single_device_uses_upgrade_tool_rd_with_fencing(tmp_path):
    from unittest.mock import Mock

    tool = tmp_path / "upgrade_tool"
    tool.write_text("#!/bin/sh\n", encoding="utf-8")
    tool.chmod(0o755)
    validate = Mock()
    ld_output = "List of rockusb connected(1)\nDevNo=1\tVid=0x2207,Pid=0x350a,LocationID=101\tMode=Loader\n"
    responses = [
        CommandResult(stdout=ld_output, stderr=""),
        CommandResult(stdout="Reset Device OK.\n", stderr=""),
    ]
    with patch.dict("os.environ", {"GMS_WORKER_UPGRADE_TOOL": str(tool)}), patch(
        "worker.device_actions.probe_devices",
        return_value=[{"serial": "41386579624e37ef", "state": "rockusb-loader"}],
    ), patch("worker.device_actions.run_local_command", side_effect=responses) as run:
        result = execute_device_action(
            "reboot", ["worker-246:41386579624e37ef"], {"_validate_fencing": validate}
        )
    assert result["summary"] == {"total": 1, "success": 1, "failed": 0}
    assert [call.args[0] for call in run.call_args_list] == [
        [str(tool), "ld"],
        [str(tool), "rd"],
    ]
    assert validate.call_count >= 2


def test_reboot_rockusb_loader_fails_closed_when_multiple_loaders_present(tmp_path):
    tool = tmp_path / "upgrade_tool"
    tool.write_text("#!/bin/sh\n", encoding="utf-8")
    tool.chmod(0o755)
    ld_output = (
        "List of rockusb connected(2)\n"
        "DevNo=1\tVid=0x2207,Pid=0x350a,LocationID=101\tMode=Loader\n"
        "DevNo=2\tVid=0x2207,Pid=0x350a,LocationID=102\tMode=Loader\n"
    )
    with patch.dict("os.environ", {"GMS_WORKER_UPGRADE_TOOL": str(tool)}), patch(
        "worker.device_actions.probe_devices",
        return_value=[{"serial": "41386579624e37ef", "state": "rockusb-loader"}],
    ), patch(
        "worker.device_actions.run_local_command",
        return_value=CommandResult(stdout=ld_output, stderr=""),
    ) as run:
        result = execute_device_action("reboot", ["worker-246:41386579624e37ef"])
    assert result["summary"] == {"total": 1, "success": 0, "failed": 1}
    assert [call.args[0] for call in run.call_args_list] == [[str(tool), "ld"]]


def test_reboot_rockusb_loader_rejects_non_reboot_modes():
    with patch(
        "worker.device_actions.probe_devices",
        return_value=[{"serial": "41386579624e37ef", "state": "rockusb-loader"}],
    ), patch("worker.device_actions.run_local_command") as run:
        result = execute_device_action("reboot_bootloader", ["worker-246:41386579624e37ef"])
    assert result["summary"] == {"total": 1, "success": 0, "failed": 1}
    assert run.call_count == 0


def test_remount_runs_both_steps_on_selected_serial():
    with patch("worker.device_actions.probe_devices", return_value=[{"serial": "ABC"}]), patch(
        "worker.device_actions.run_local_command", return_value=CommandResult()
    ) as run:
        result = execute_device_action("remount", ["worker-246:ABC"])
    assert [call.args[0] for call in run.call_args_list] == [
        ["adb", "-s", "ABC", "root"],
        ["adb", "-s", "ABC", "remount"],
    ]
    assert result["summary"]["success"] == 1


def test_wake_screen_targets_only_selected_devices_and_reports_failures():
    probe = [{"serial": serial, "state": "available"} for serial in ("ABC", "DEF", "OTHER")]
    responses = [
        CommandResult(stdout="GMS_SCREEN=on\nGMS_KEYGUARD=unlocked", stderr=""),
        CommandResult(code=1, stdout="", stderr="device offline"),
    ]
    with patch("worker.device_actions.probe_devices", return_value=probe), patch(
        "worker.device_actions.run_local_command", side_effect=responses
    ) as run:
        result = execute_device_action("wake_screen", ["worker-246:ABC", "worker-246:DEF"])
    from foundation.devices.action_spec import WAKE_SCREEN_SHELL_COMMAND

    assert [call.args[0] for call in run.call_args_list] == [
        ["adb", "-s", "ABC", "shell", WAKE_SCREEN_SHELL_COMMAND],
        ["adb", "-s", "DEF", "shell", WAKE_SCREEN_SHELL_COMMAND],
    ]
    assert result["summary"] == {"total": 2, "success": 1, "failed": 1}
    assert result["results"][1]["output"] == "device offline"


def test_wake_screen_isolates_missing_device_timeout_and_locked_screen():
    probe = [{"serial": serial, "state": "available"} for serial in ("A", "B", "C")]
    responses = [
        CommandResult(code=-1, stderr="Command timed out", timed_out=True),
        CommandResult(stdout="GMS_SCREEN=on\nGMS_KEYGUARD=locked", stderr=""),
        CommandResult(stdout="GMS_SCREEN=on\nGMS_KEYGUARD=unlocked", stderr=""),
    ]
    with patch("worker.device_actions.probe_devices", return_value=probe), patch(
        "worker.device_actions.run_local_command", side_effect=responses
    ):
        result = execute_device_action("wake_screen", ["MISSING", "A", "B", "C"])
    assert result["summary"] == {"total": 4, "success": 1, "failed": 3}
    assert result["results"][2]["screen"] == "on"
    assert result["results"][2]["keyguard"] == "locked"
    assert result["results"][3]["success"]


def test_factory_reset_formats_userdata_in_fastbootd_and_verifies_reboot():
    probe = [{"serial": "ABC", "state": "available"}]

    def run_side_effect(argv, **kwargs):
        if argv[0] == "fastboot" and argv[-1] == "is-userspace":
            # 第二次轮询起报告已进入 fastbootd。
            run_side_effect.userspace = True
            return CommandResult(stdout="is-userspace: yes\n")
        if argv == ["fastboot", "devices"]:
            return CommandResult(stdout="ABC\tfastboot\n" if run_side_effect.in_fastboot else "")
        if argv[-1] == "reboot":
            # 第一次 reboot 被吞（RK bootloader 实测行为），第二次才生效。
            run_side_effect.reboots = getattr(run_side_effect, "reboots", 0) + 1
            if run_side_effect.reboots >= 2:
                run_side_effect.in_fastboot = False
            return CommandResult()
        return CommandResult(stdout="OKAY\n")

    run_side_effect.in_fastboot = True
    run_side_effect.userspace = False
    with patch("worker.device_actions.probe_devices", return_value=probe), patch(
        "worker.device_actions.run_local_command", side_effect=run_side_effect
    ) as run, patch("worker.device_actions.time.sleep"):
        result = execute_device_action("factory_reset", ["worker-246:ABC"])
    assert result["summary"] == {"total": 1, "success": 1, "failed": 0}
    argvs = [call.args[0] for call in run.call_args_list]
    assert argvs[0] == ["adb", "-s", "ABC", "reboot", "bootloader"]
    assert ["fastboot", "-s", "ABC", "reboot", "fastboot"] in argvs
    # format:f2fs 优先，erase 仅作非 RK 兜底且不重复下发。
    assert ["fastboot", "-s", "ABC", "format:f2fs", "userdata"] in argvs
    assert ["fastboot", "-s", "ABC", "erase", "userdata"] not in argvs
    # reboot 复验：第一次被吞后必须重发。
    assert argvs.count(["fastboot", "-s", "ABC", "reboot"]) >= 2


def test_factory_reset_fails_when_fastbootd_not_reachable():
    probe = [{"serial": "ABC", "state": "available"}]

    def run_side_effect(argv, **kwargs):
        if argv == ["fastboot", "devices"]:
            return CommandResult(stdout="ABC\tfastboot\n")
        # getvar is-userspace 永远不报 yes → 判定无法可靠擦除。
        return CommandResult(stdout="is-userspace: no\n", stderr="")

    # 等待窗口缩到 1s：sleep 已被置空，deadline 仍基于真实 monotonic，
    # 否则该测试会空转真实 90s。常量随共享工作流落在 foundation，
    # 必须 patch foundation.devices.fastboot_workflow 而不是 worker 模块。
    with patch("foundation.devices.fastboot_workflow.FACTORY_RESET_FASTBOOTD_WAIT_SECONDS", 1), \
        patch("worker.device_actions.probe_devices", return_value=probe), patch(
        "worker.device_actions.run_local_command", side_effect=run_side_effect
    ), patch("worker.device_actions.time.sleep"):
        result = execute_device_action("factory_reset", ["worker-246:ABC"])
    assert result["results"][0]["success"] is False
    assert "fastbootd" in result["results"][0]["output"]


def test_factory_reset_does_not_infer_reboot_from_disconnect_after_rejection():
    responses = [
        CommandResult(),
        CommandResult(stdout="ABC\tfastboot\n"),
        CommandResult(),
        CommandResult(stdout="is-userspace: yes\n"),
        CommandResult(),
        CommandResult(),
        CommandResult(code=1, stderr="FAILED (remote: reboot rejected)"),
        CommandResult(),
    ]
    with patch("worker.device_actions.probe_devices", return_value=[{"serial": "ABC", "state": "available"}]), patch(
        "worker.device_actions.run_local_command", side_effect=responses,
    ) as run:
        result = execute_device_action("factory_reset", ["worker-246:ABC"])

    assert result["results"][0]["success"] is False
    assert result["results"][0]["remote_exit_confirmed"] is False
    assert run.call_count == len(responses)


def test_factory_reset_stops_and_retains_lock_when_format_exit_is_unconfirmed():
    """format:f2fs 退出码 0 但远端退出未确认：不得继续 ext4/erase/cache/reboot。"""
    probe = [{"serial": "ABC", "state": "available"}]

    def run_side_effect(argv, **kwargs):
        if argv == ["fastboot", "devices"]:
            return CommandResult(stdout="ABC\tfastboot\n")
        if argv[-1] == "is-userspace":
            return CommandResult(stdout="is-userspace: yes\n")
        if argv[3:] == ["format:f2fs", "userdata"]:
            # 退出码 0，但通道关闭未看到远端退出状态。
            return CommandResult(stdout="OKAY\n", timed_out=True, remote_exit_confirmed=False)
        return CommandResult(stdout="OKAY\n")

    with patch("worker.device_actions.probe_devices", return_value=probe), patch(
        "worker.device_actions.run_local_command", side_effect=run_side_effect
    ) as run, patch("worker.device_actions.time.sleep"):
        result = execute_device_action("factory_reset", ["worker-246:ABC"])

    item = result["results"][0]
    assert result["summary"] == {"total": 1, "success": 0, "failed": 1}
    assert item["success"] is False
    assert item["retain_lock"] is True
    assert item["remote_exit_confirmed"] is False
    assert item["timed_out"] is True
    argvs = [call.args[0] for call in run.call_args_list]
    # 未确认即停止：后续兜底与重启副作用一律不得下发。
    assert argvs[-1] == ["fastboot", "-s", "ABC", "format:f2fs", "userdata"]
    assert [
        argv for argv in argvs
        if argv[3:4] in (["format:ext4"], ["erase"]) or argv[3:] == ["reboot"]
    ] == []


def test_factory_reset_stops_before_erase_when_fencing_is_lost():
    """Worker 在每笔副作用前复核 fencing；占用变更后不得再擦除或重启。"""
    probe = [{"serial": "ABC", "state": "available"}]
    fencing_lost = {"value": False}

    def validate_fencing():
        if fencing_lost["value"]:
            raise ValueError("device fencing changed during AOA; reconcile required")

    def run_side_effect(argv, **kwargs):
        if argv == ["fastboot", "devices"]:
            return CommandResult(stdout="ABC\tfastboot\n")
        if argv[-1] == "is-userspace":
            return CommandResult(stdout="is-userspace: yes\n")
        if argv[3:] == ["reboot", "fastboot"]:
            # 设备已切到 fastbootd，此时占用被另一个操作接管。
            fencing_lost["value"] = True
        return CommandResult(stdout="OKAY\n")

    with patch("worker.device_actions.probe_devices", return_value=probe), patch(
        "worker.device_actions.run_local_command", side_effect=run_side_effect
    ) as run, patch("worker.device_actions.time.sleep"), pytest.raises(ValueError, match="fencing"):
        execute_device_action(
            "factory_reset", ["worker-246:ABC"], {"_validate_fencing": validate_fencing},
        )

    argvs = [call.args[0] for call in run.call_args_list]
    assert ["fastboot", "-s", "ABC", "reboot", "fastboot"] in argvs
    assert ["fastboot", "-s", "ABC", "format:f2fs", "userdata"] not in argvs
    assert [argv for argv in argvs if argv[3:4] == ["erase"]] == []
    assert [argv for argv in argvs if argv[3:] == ["reboot"]] == []


def test_device_action_rejects_device_not_attached_to_worker():
    with patch("worker.device_actions.probe_devices", return_value=[]):
        try:
            execute_device_action("reboot", ["worker-246:OTHER"])
        except ValueError as exc:
            assert "not attached" in str(exc)
        else:
            raise AssertionError("expected unattached device rejection")


def test_usbip_action_uses_required_native_executor():
    expected = {"attached_busids": ["1-2"]}
    with patch(
        "worker.device_actions.resolve_native_tool",
        return_value="/opt/gms/gms-usbip-control",
    ), patch(
        "worker.device_actions.execute_external_transport",
        return_value=expected,
    ) as execute:
        result = execute_usbip_action(
            "attach", "192.0.2.10", ["1-2"], "tcp:127.0.0.1:5039", 7
        )

    assert result == expected
    execute.assert_called_once_with(
        "/opt/gms/gms-usbip-control",
        transport="usbip",
        action="attach",
        payload={
            "source_host": "192.0.2.10",
            "busids": ["1-2"],
            "adb_server_socket": "tcp:127.0.0.1:5039",
            "generation": 7,
        },
        timeout=180,
    )


def test_usbip_action_rejects_shell_metacharacters_before_native_execution():
    with patch("worker.device_actions.execute_external_transport") as execute:
        try:
            execute_usbip_action("attach", "192.0.2.10;touch", ["1-2"])
        except ValueError as exc:
            assert "source host" in str(exc)
        else:
            raise AssertionError("expected invalid host rejection")
    execute.assert_not_called()

def test_wifi_credentials_are_quoted_and_passed_through_stdin():
    probe = [{"serial": "ABC", "state": "available"}]
    completed = CommandResult(stdout="ok", stderr="")
    with patch("worker.device_actions.probe_devices", return_value=probe), patch(
        "worker.device_actions.run_local_command", return_value=completed
    ) as run:
        result = execute_device_action("wifi", ["worker-246:ABC"], {
            "ssid": "lab wifi; touch /tmp/no", "password": "p a$s",
        })
    assert result["summary"]["success"] == 1
    # `adb shell` 将参数拼成一行交给设备端 shell 二次解析，SSID/密码
    # 必须以单引号包裹后的整串下发（见 device_actions.wifi 分支）。
    assert run.call_args_list[1].args[0] == [
        "adb", "-s", "ABC", "shell",
    ]
    assert run.call_args_list[1].kwargs["input_text"] == "cmd wifi connect-network 'lab wifi; touch /tmp/no' wpa2 'p a$s'\n"
    assert all(call.kwargs.get("shell") is not True for call in run.call_args_list)


def test_wifi_action_rejects_control_characters_before_device_shell():
    probe = [{"serial": "ABC", "state": "available"}]
    with patch("worker.device_actions.probe_devices", return_value=probe), patch(
        "worker.device_actions.run_local_command"
    ) as run:
        try:
            execute_device_action("wifi", ["worker-246:ABC"], {
                "ssid": "lab\nwifi", "password": "x",
            })
        except ValueError as exc:
            assert "control characters" in str(exc)
        else:
            raise AssertionError("expected control character rejection")
    run.assert_not_called()


def test_scrcpy_action_is_scoped_to_serial_and_starts_detached_process():
    probe = [{"serial": "ABC", "state": "available"}]
    process = type("Process", (), {"pid": 1234})()
    with patch("worker.device_actions.probe_devices", return_value=probe), patch(
        "worker.device_actions.shutil.which", return_value="/usr/bin/scrcpy"
    ), patch("worker.device_actions.Path.iterdir", return_value=[]), patch(
        "worker.device_actions.start_detached_process", return_value=process
    ) as popen:
        result = execute_device_action("scrcpy_start", ["worker-246:ABC"], {"display": ":1"})
    argv = popen.call_args.args[0]
    assert argv[:3] == ["/usr/bin/scrcpy", "-s", "ABC"]
    assert popen.call_args.kwargs["stdin"] == subprocess.DEVNULL
    assert popen.call_args.kwargs["env"]["DISPLAY"] == ":1"
    assert result["results"][0]["pid"] == 1234


def test_screenshot_action_returns_png_data_url():
    probe = [{"serial": "ABC", "state": "available"}]
    completed = CommandResult(code=0, stdout_bytes=b"\x89PNG\r\n")
    with patch("worker.device_actions.probe_devices", return_value=probe), patch(
        "worker.device_actions.run_checked_command", return_value=completed
    ) as run:
        result = execute_device_action("screenshot", ["worker-246:ABC"])
    assert result["serial"] == "ABC"
    assert result["image"].startswith("data:image/png;base64,")
    assert run.call_args.args[0] == ["adb", "-s", "ABC", "exec-out", "screencap", "-p"]
    assert run.call_args.kwargs["text"] is False


def test_suite_actions_are_confined_and_return_browser_shape(tmp_path):
    suite_root = tmp_path / "android-cts-17_r1"
    tools = suite_root / "tools"
    tools.mkdir(parents=True)
    (suite_root / "results").mkdir()
    (suite_root / "test_result.xml").write_text("ok", encoding="utf-8")
    config = WorkerConfig(worker_id="w", controller_url="https://controller", token="t",
                          suite_roots=[tmp_path], data_root=tmp_path / "data")
    listing = execute_suite_action(config, {"action": "list", "suite_path": str(tools), "path": ""})
    assert {item["name"] for item in listing["items"]} == {"results", "test_result.xml", "tools"}
    search = execute_suite_action(config, {"action": "search", "suite_path": str(tools),
                                           "query": "result", "limit": 10})
    assert {item["path"] for item in search["items"]} == {"results", "test_result.xml"}
    file_result = execute_suite_action(config, {"action": "read_file", "suite_path": str(tools),
                                                "path": "test_result.xml"})
    assert file_result["filename"] == "test_result.xml"
    assert file_result["content_base64"] == "b2s="


def test_suite_action_rejects_path_outside_roots(tmp_path):
    config = WorkerConfig(worker_id="w", controller_url="https://controller", token="t",
                          suite_roots=[tmp_path / "allowed"], data_root=tmp_path / "data")
    try:
        execute_suite_action(config, {"action": "list", "suite_path": "/tmp/not-allowed"})
    except ValueError as exc:
        assert "outside" in str(exc)
    else:
        raise AssertionError("expected suite root rejection")


def _download_target(url, **_kwargs):
    parsed = urlsplit(url)
    return ResolvedOutboundTarget(url, parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80), ('93.184.216.34',))


def test_suite_download_streams_into_worker_suite_root(tmp_path):
    root = tmp_path / "suites"
    root.mkdir()
    config = WorkerConfig(worker_id="w", controller_url="https://controller", token="t",
                          suite_roots=[root], data_root=tmp_path / "data")
    with patch("worker.suite_actions.resolve_outbound_target", side_effect=_download_target), patch("worker.suite_actions.open_outbound", return_value=io.BytesIO(b"archive")):
        result = execute_suite_action(config, {
            "action": "download_url", "url": "https://example.test/android-cts-17_r1.zip"
        })
    assert (root / "android-cts-17_r1.zip").read_bytes() == b"archive"
    assert result["file_size"] == 7


def test_suite_download_preserves_explicit_original_filename(tmp_path):
    root = tmp_path / "suites"
    root.mkdir()
    config = WorkerConfig(worker_id="w", controller_url="https://controller", token="t",
                          suite_roots=[root], data_root=tmp_path / "data")
    with patch("worker.suite_actions.resolve_outbound_target", side_effect=_download_target), patch("worker.suite_actions.open_outbound", return_value=io.BytesIO(b"sts")):
        result = execute_suite_action(config, {
            "action": "download_url", "url": "https://controller/suite-123.zip",
            "filename": "android-sts-17_sts-r52-linux-arm64.zip",
        })
    expected = root / "android-sts-17_sts-r52-linux-arm64.zip"
    assert expected.read_bytes() == b"sts"
    assert result["archive_path"] == str(expected)


def test_controller_suite_download_sends_worker_token(tmp_path):
    root = tmp_path / "suites"
    root.mkdir()
    config = WorkerConfig(
        worker_id="w",
        controller_url="https://controller",
        token="worker-secret",
        suite_roots=[root],
        data_root=tmp_path / "data",
    )
    with patch("worker.suite_actions.resolve_outbound_target", side_effect=_download_target), patch(
        "worker.suite_actions.open_outbound",
        return_value=io.BytesIO(b"suite"),
    ) as opened:
        execute_suite_action(
            config,
            {
                "action": "download_url",
                "url": "https://controller/api/cluster/suite-library-download/safe/file.zip",
                "filename": "file.zip",
            },
        )

    request = opened.call_args.args[0]
    assert request.get_header("Authorization") == "Bearer worker-secret"
    redirected = urllib.request.HTTPRedirectHandler().redirect_request(
        request,
        None,
        302,
        "Found",
        {},
        "https://downloads.example.test/stolen.zip",
    )
    assert redirected.get_header("Authorization") is None


def test_controller_suite_download_routes_browser_alias_through_controller(tmp_path):
    """A browser alias is replaced by the Worker's trusted Controller origin."""
    root = tmp_path / "suites"
    root.mkdir()
    config = WorkerConfig(
        worker_id="w",
        controller_url="https://controller.internal",
        token="worker-secret",
        suite_roots=[root],
        data_root=tmp_path / "data",
    )
    with patch("worker.suite_actions.resolve_outbound_target", side_effect=_download_target), patch(
        "worker.suite_actions.open_outbound",
        return_value=io.BytesIO(b"suite"),
    ) as opened:
        execute_suite_action(
            config,
            {
                "action": "download_url",
                "url": "https://10.10.10.206/api/cluster/suite-library-download/safe/file.zip",
                "filename": "file.zip",
            },
        )

    request = opened.call_args.args[0]
    assert request.full_url == (
        "https://controller.internal/api/cluster/"
        "suite-library-download/safe/file.zip"
    )
    assert request.get_header("Authorization") == "Bearer worker-secret"


def test_external_suite_download_does_not_send_worker_token(tmp_path):
    root = tmp_path / "suites"
    root.mkdir()
    config = WorkerConfig(
        worker_id="w",
        controller_url="https://controller:8443",
        token="worker-secret",
        suite_roots=[root],
        data_root=tmp_path / "data",
    )
    with patch("worker.suite_actions.resolve_outbound_target", side_effect=_download_target), patch(
        "worker.suite_actions.open_outbound",
        return_value=io.BytesIO(b"suite"),
    ) as opened:
        execute_suite_action(
            config,
            {
                "action": "download_url",
                "url": "https://downloads.example.test/releases/file.zip",
                "filename": "file.zip",
            },
        )

    request = opened.call_args.args[0]
    assert request.get_header("Authorization") is None


def test_suite_archive_listing_and_safe_extraction(tmp_path):
    root = tmp_path / "suites"
    root.mkdir()
    archive = root / "android-cts-probe.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("android-cts/tools/cts-tradefed", "probe")
    config = WorkerConfig(worker_id="w", controller_url="https://controller", token="t",
                          suite_roots=[root], data_root=tmp_path / "data")
    listed = execute_suite_action(config, {"action": "list_archives"})
    assert listed["archives"][0]["path"] == str(archive)
    extracted = execute_suite_action(config, {"action": "extract", "archive_path": str(archive),
                                               "target_dir_name": "cts-probe"})
    assert (root / "cts-probe/android-cts/tools/cts-tradefed").read_text() == "probe"
    assert extracted["extracted_path"] == str(root / "cts-probe")


def test_suite_zip_extraction_restores_executable_mode(tmp_path):
    root = tmp_path / "suites"
    root.mkdir()
    archive = root / "android-vts.zip"
    entry = zipfile.ZipInfo("android-vts/tools/vts-tradefed")
    entry.create_system = 3
    entry.external_attr = 0o100755 << 16
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr(entry, "#!/bin/sh\n")
    config = WorkerConfig(worker_id="w", controller_url="https://controller", token="t",
                          suite_roots=[root], data_root=tmp_path / "data")
    execute_suite_action(config, {"action": "extract", "archive_path": str(archive),
                                  "target_dir_name": "android-vts"})
    assert (root / "android-vts/android-vts/tools/vts-tradefed").stat().st_mode & 0o111


def test_suite_extraction_rejects_zip_slip(tmp_path):
    root = tmp_path / "suites"
    root.mkdir()
    archive = root / "unsafe.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("../escape", "bad")
    config = WorkerConfig(worker_id="w", controller_url="https://controller", token="t",
                          suite_roots=[root], data_root=tmp_path / "data")
    try:
        execute_suite_action(config, {"action": "extract", "archive_path": str(archive),
                                      "target_dir_name": "unsafe"})
    except ValueError as exc:
        assert "unsafe path" in str(exc)
    else:
        raise AssertionError("expected zip-slip rejection")


def test_suite_extraction_rejects_special_tar_members(tmp_path):
    root = tmp_path / "suites"
    root.mkdir()
    archive = root / "unsafe.tar"
    with tarfile.open(archive, "w") as bundle:
        member = tarfile.TarInfo("android-cts/unsafe.pipe")
        member.type = tarfile.FIFOTYPE
        bundle.addfile(member)
    config = WorkerConfig(
        worker_id="w",
        controller_url="https://controller",
        token="t",
        suite_roots=[root],
        data_root=tmp_path / "data",
    )

    try:
        execute_suite_action(
            config,
            {
                "action": "extract",
                "archive_path": str(archive),
                "target_dir_name": "unsafe-tar",
            },
        )
    except ValueError as exc:
        assert "unsafe path or link" in str(exc)
    else:
        raise AssertionError("expected unsafe tar member rejection")


def test_suite_extraction_rejects_member_and_expanded_size_limits(tmp_path):
    root = tmp_path / "suites"
    root.mkdir()
    archive = root / "limited.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("one.txt", "1234")
        bundle.writestr("two.txt", "5")
    config = WorkerConfig(
        worker_id="w",
        controller_url="https://controller",
        token="t",
        suite_roots=[root],
        data_root=tmp_path / "data",
    )

    with patch.dict(
        "os.environ", {"GMS_WORKER_SUITE_EXTRACT_MAX_MEMBERS": "1"}
    ):
        try:
            execute_suite_action(config, {
                "action": "extract",
                "archive_path": str(archive),
                "target_dir_name": "too-many",
            })
        except ValueError as exc:
            assert "too many members" in str(exc)
        else:
            raise AssertionError("expected archive member limit rejection")

    with patch.dict(
        "os.environ", {"GMS_WORKER_SUITE_EXTRACT_MAX_BYTES": "4"}
    ):
        try:
            execute_suite_action(config, {
                "action": "extract",
                "archive_path": str(archive),
                "target_dir_name": "too-large",
            })
        except ValueError as exc:
            assert "configured size limit" in str(exc)
        else:
            raise AssertionError("expected archive expanded-size rejection")

    assert not (root / "too-many").exists()
    assert not (root / "too-large").exists()
    assert not list(root.glob(".*.extract-*"))


def test_suite_extraction_removes_partial_temporary_directory(tmp_path):
    root = tmp_path / "suites"
    root.mkdir()
    archive = root / "partial.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("android-cts/tools/cts-tradefed", "probe")
    config = WorkerConfig(
        worker_id="w",
        controller_url="https://controller",
        token="t",
        suite_roots=[root],
        data_root=tmp_path / "data",
    )

    def fail_after_partial_extract(_bundle, destination, *args, **kwargs):
        destination.mkdir(parents=True)
        (destination / "partial.txt").write_text("partial", encoding="utf-8")
        raise OSError("disk full")

    with patch.object(zipfile.ZipFile, "extractall", new=fail_after_partial_extract):
        try:
            execute_suite_action(config, {
                "action": "extract",
                "archive_path": str(archive),
                "target_dir_name": "partial",
            })
        except OSError as exc:
            assert "disk full" in str(exc)
        else:
            raise AssertionError("expected extraction failure")

    assert not (root / "partial").exists()
    assert not list(root.glob(".partial.extract-*"))


def test_prepare_suite_directory_export_creates_zip(tmp_path):
    root = tmp_path / "suites"
    target = root / "android-cts/results/run-1"
    target.mkdir(parents=True)
    (target / "test_result.xml").write_text("result", encoding="utf-8")
    config = WorkerConfig(worker_id="w", controller_url="https://controller", token="t",
                          suite_roots=[root], data_root=tmp_path / "data")
    archive, temporary = prepare_suite_export(config, {
        "transfer_id": "transfer-" + "a" * 32,
        "suite_path": str(root / "android-cts/tools"), "path": "results/run-1", "directory": True})
    assert temporary is True
    with zipfile.ZipFile(archive) as bundle:
        assert bundle.read("run-1/test_result.xml") == b"result"


def test_report_member_transfer_is_bound_to_the_selected_run(tmp_path):
    suite = tmp_path / "suite"
    folder = "2026.07.31_18.04.00"
    run = suite / "results" / folder
    run.mkdir(parents=True)
    outside = suite / "unrelated.txt"
    outside.write_text("unrelated")
    member = run / "result.xml"
    member.write_text("<Result/>")
    linked = run / "linked"
    linked.symlink_to(outside)
    config = WorkerConfig(
        worker_id="w", controller_url="https://controller", token="t",
        suite_roots=[tmp_path], data_root=tmp_path / "data",
    )
    payload = {"suite_path": str(suite), "report_member": True}
    path, temporary = prepare_suite_export(config, {**payload, "path": f"results/{folder}/result.xml"})
    assert path == member and not temporary
    with pytest.raises(ValueError, match="invalid report member path"):
        prepare_suite_export(config, {**payload, "path": f"results/{folder}/linked"})


def test_prepare_suite_export_rejects_unvalidated_transfer_id(tmp_path):
    """transfer_id 直接拼归档路径，"../" 可把 zip 写到 exports 之外，必须拒绝。"""
    root = tmp_path / "suites"
    target = root / "android-cts/results/run-1"
    target.mkdir(parents=True)
    config = WorkerConfig(worker_id="w", controller_url="https://controller", token="t",
                          suite_roots=[root], data_root=tmp_path / "data")
    for bad in (
        "../../escape",
        "transfer-a/b",
        "transfer-" + "g" * 32,
        "transfer-abc",
        "TRANSFER-" + "a" * 32,
        "",
    ):
        with pytest.raises(ValueError):
            prepare_suite_export(config, {"transfer_id": bad,
                "suite_path": str(root / "android-cts/tools"), "path": "results/run-1",
                "directory": True})


class _TruncatedResponse(io.BytesIO):
    """urlopen response that promises more bytes than it delivers."""

    def __init__(self, body: bytes, content_length: int):
        super().__init__(body)
        self.headers = {"Content-Length": str(content_length)}


def test_suite_download_rejects_truncated_archive(tmp_path):
    root = tmp_path / "suites"
    root.mkdir()
    config = WorkerConfig(worker_id="w", controller_url="https://controller", token="t",
                          suite_roots=[root], data_root=tmp_path / "data")
    with patch("worker.suite_actions.resolve_outbound_target", side_effect=_download_target), patch("worker.suite_actions.open_outbound",
               return_value=_TruncatedResponse(b"PK-header-only", 1000)):
        try:
            execute_suite_action(config, {
                "action": "download_url",
                "url": "https://example.test/android-cts-17_r1.zip",
            })
        except ValueError as exc:
            assert "incomplete" in str(exc)
        else:
            raise AssertionError("expected truncated download rejection")
    assert not (root / "android-cts-17_r1.zip").exists()
    assert not list(root.glob(".*.part"))


def test_suite_extract_reports_truncated_zip(tmp_path):
    root = tmp_path / "suites"
    root.mkdir()
    archive = root / "android-cts-17_r1.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("android-cts/tools/cts-tradefed", "probe")
    # 截断：保留 ZIP 头、丢弃结尾 EOCD，复现传输中断的现场。
    data = archive.read_bytes()
    archive.write_bytes(data[: max(1, data.index(b"PK\x05\x06"))])
    config = WorkerConfig(worker_id="w", controller_url="https://controller", token="t",
                          suite_roots=[root], data_root=tmp_path / "data")
    try:
        execute_suite_action(config, {"action": "extract", "archive_path": str(archive),
                                       "target_dir_name": "cts-truncated"})
    except ValueError as exc:
        assert "incomplete or corrupted" in str(exc)
    else:
        raise AssertionError("expected truncated zip rejection")



def test_import_suite_report_extracts_one_timestamp_directory(tmp_path):
    report_name = "2026.08.07_15.56.09.558_3101"
    root = tmp_path / "suites"
    tools = root / "android-cts" / "tools"
    tools.mkdir(parents=True)
    data_root = tmp_path / "data"
    archive = data_root / "report-copies" / "transfer-1" / "report.zip"
    archive.parent.mkdir(parents=True)
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr(f"{report_name}/test_result.xml", "result")
        bundle.writestr(f"{report_name}/module/test.txt", "passed")
    config = WorkerConfig(
        worker_id="w",
        controller_url="https://controller",
        token="t",
        suite_roots=[root],
        data_root=data_root,
    )

    result = import_suite_report(config, archive, str(tools), report_name)

    destination = root / "android-cts" / "results" / report_name
    assert result["destination"] == str(destination)
    assert result["file_count"] == 2
    assert (destination / "test_result.xml").read_text(encoding="utf-8") == "result"
    assert (destination / "module" / "test.txt").read_text(encoding="utf-8") == "passed"


def test_import_suite_report_rejects_unsafe_or_existing_destination(tmp_path):
    report_name = "2026.08.07_15.56.09.558_3101"
    root = tmp_path / "suites"
    tools = root / "android-cts" / "tools"
    tools.mkdir(parents=True)
    data_root = tmp_path / "data"
    archive = data_root / "report-copies" / "transfer-1" / "report.zip"
    archive.parent.mkdir(parents=True)
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr(f"{report_name}/../outside.txt", "unsafe")
    config = WorkerConfig(
        worker_id="w",
        controller_url="https://controller",
        token="t",
        suite_roots=[root],
        data_root=data_root,
    )

    try:
        import_suite_report(config, archive, str(tools), report_name)
    except ValueError as exc:
        assert "unsafe path" in str(exc)
    else:
        raise AssertionError("expected unsafe report archive rejection")
    assert not (root / "android-cts" / "results" / "outside.txt").exists()

    destination = root / "android-cts" / "results" / report_name
    destination.mkdir(parents=True)
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr(f"{report_name}/test_result.xml", "result")
    try:
        import_suite_report(config, archive, str(tools), report_name)
    except ValueError as exc:
        assert "already exists" in str(exc)
    else:
        raise AssertionError("expected existing report rejection")


def test_firmware_flash_requires_worker_staging_and_exactly_one_loader(tmp_path):
    data_root = tmp_path / "data"
    image = data_root / "firmware" / "fw-1" / "update.img"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"image")
    tool = tmp_path / "upgrade_tool"
    tool.write_text("tool")
    tool.chmod(0o755)
    config = WorkerConfig(worker_id="w", controller_url="https://controller", token="t",
                          data_root=data_root, suite_roots=[tmp_path / "suites"])
    responses = [
        CommandResult(stdout="SFI OK", stderr=""),
        CommandResult(stdout="", stderr=""),
        CommandResult(stdout="List of rockusb connected(1)\n", stderr=""),
        CommandResult(stdout="Download Firmware Success", stderr=""),
    ]
    with patch.dict("os.environ", {"GMS_WORKER_UPGRADE_TOOL": str(tool)}), patch(
        "worker.device_actions.probe_devices", return_value=[{"serial": "ABC"}]
    ), patch("worker.device_actions.time.sleep"), patch(
        "worker.device_actions.run_local_command", side_effect=responses
    ) as run:
        result = flash_firmware(config, image, ["worker-246:ABC"])
    assert result["success"] is True
    assert run.call_args_list[0].args[0] == [str(tool), "SFI", str(image)]
    assert run.call_args_list[-1].args[0] == [str(tool), "uf", str(image)]


def test_firmware_flash_accepts_device_already_in_fastboot(tmp_path):
    data_root = tmp_path / "data"
    image = data_root / "firmware" / "fw-1" / "update.img"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"image")
    tool = tmp_path / "upgrade_tool"
    tool.write_text("tool")
    tool.chmod(0o755)
    config = WorkerConfig(worker_id="w", controller_url="https://controller", token="t",
                          data_root=data_root, suite_roots=[tmp_path / "suites"])
    responses = [
        CommandResult(stdout="SFI OK", stderr=""),
        CommandResult(stdout="", stderr=""),
        CommandResult(stdout="List of devices attached\nABC\tdevice\n", stderr=""),
        CommandResult(stdout="", stderr=""),
        CommandResult(stdout="List of rockusb connected(1)\n", stderr=""),
        CommandResult(stdout="Download Firmware Success", stderr=""),
    ]
    with patch.dict("os.environ", {"GMS_WORKER_UPGRADE_TOOL": str(tool)}), patch(
        "worker.device_actions.probe_devices",
        return_value=[{"serial": "ABC", "state": "fastboot"}],
    ), patch("worker.device_actions.time.sleep"), patch(
        "worker.device_actions.run_local_command", side_effect=responses
    ) as run:
        result = flash_firmware(config, image, ["worker-246:ABC"])

    commands = [call.args[0] for call in run.call_args_list]
    assert commands[:4] == [
        [str(tool), "SFI", str(image)],
        ["fastboot", "-s", "ABC", "reboot"],
        ["adb", "devices"],
        ["adb", "-s", "ABC", "reboot", "loader"],
    ]
    assert result["success"] is True


def _flash_fixture(tmp_path):
    data_root = tmp_path / "data"
    image = data_root / "firmware" / "fw-1" / "update.img"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"image")
    tool = tmp_path / "upgrade_tool"
    tool.write_text("tool")
    tool.chmod(0o755)
    config = WorkerConfig(worker_id="w", controller_url="https://controller", token="t",
                          data_root=data_root, suite_roots=[tmp_path / "suites"])
    return config, image, tool


def test_firmware_flash_polls_until_loader_is_enumerated(tmp_path):
    config, image, tool = _flash_fixture(tmp_path)
    responses = [
        CommandResult(stdout="SFI OK", stderr=""),
        CommandResult(stdout="", stderr=""),
        CommandResult(stdout="List of rockusb connected(0)\n", stderr=""),
        CommandResult(stdout="List of rockusb connected(0)\n", stderr=""),
        CommandResult(stdout="List of rockusb connected(1)\n"
                      "DevNo=1\tVid=0x2207,Pid=0x350a,LocationID=15\tMode=Loader\n", stderr=""),
        CommandResult(stdout="Download Firmware Success", stderr=""),
    ]
    with patch.dict("os.environ", {"GMS_WORKER_UPGRADE_TOOL": str(tool)}), patch(
        "worker.device_actions.probe_devices", return_value=[{"serial": "ABC"}]
    ), patch("worker.device_actions.time.sleep") as sleep, patch(
        "worker.device_actions.run_local_command", side_effect=responses
    ) as run:
        result = flash_firmware(config, image, ["worker-246:ABC"])
    assert result["success"] is True
    ld_calls = [call for call in run.call_args_list if call.args[0][1:] == ["ld"]]
    assert len(ld_calls) == 3
    assert sleep.call_count >= 2
    assert run.call_args_list[-1].args[0] == [str(tool), "uf", str(image)]


def test_firmware_flash_rejects_multiple_loaders_with_their_listing(tmp_path):
    config, image, tool = _flash_fixture(tmp_path)
    responses = [
        CommandResult(stdout="SFI OK", stderr=""),
        CommandResult(stdout="", stderr=""),
        CommandResult(stdout="List of rockusb connected(2)\n"
                      "DevNo=1\tVid=0x2207\tMode=Loader\n"
                      "DevNo=2\tVid=0x2207\tMode=Loader\n", stderr=""),
    ]
    with patch.dict("os.environ", {"GMS_WORKER_UPGRADE_TOOL": str(tool)}), patch(
        "worker.device_actions.probe_devices", return_value=[{"serial": "ABC"}]
    ), patch("worker.device_actions.time.sleep") as sleep, patch(
        "worker.device_actions.run_local_command", side_effect=responses
    ) as run, pytest.raises(RuntimeError) as exc:
        flash_firmware(config, image, ["worker-246:ABC"])
    message = str(exc.value)
    assert "count=2" in message
    assert "DevNo=2" in message
    assert all(call.args[0][1:] != ["uf"] for call in run.call_args_list)
    sleep.assert_not_called()


def test_firmware_flash_pins_location_id_when_extra_maskrom_device_present(tmp_path):
    config, image, tool = _flash_fixture(tmp_path)
    ld_output = (
        "List of rockusb connected(2)\n"
        "DevNo=1\tVid=0x2207,Pid=0x350b,LocationID=27\tMode=Loader\tSerialNo=RK3588GMS1\n"
        "DevNo=2\tVid=0x2207,Pid=0x350b,LocationID=16\tMode=Maskrom\tSerialNo=\n"
    )
    responses = [
        CommandResult(stdout=ld_output, stderr=""),
        CommandResult(stdout="Upgrade Firmware ok.", stderr=""),
    ]
    with patch.dict("os.environ", {"GMS_WORKER_UPGRADE_TOOL": str(tool)}), patch(
        "worker.device_actions.probe_devices",
        return_value=[{"serial": "RK3588GMS1", "state": "rockusb-loader"}],
    ), patch("worker.device_actions.time.sleep") as sleep, patch(
        "worker.device_actions.run_local_command", side_effect=responses
    ) as run:
        result = flash_firmware(config, image, ["ats-worker-controller:RK3588GMS1"])
    assert result["success"] is True
    assert [call.args[0] for call in run.call_args_list] == [
        [str(tool), "ld"],
        [str(tool), "-s", "27", "uf", str(image)],
    ]
    sleep.assert_not_called()


def test_reboot_rockusb_loader_pins_location_id_when_extra_maskrom_device_present(tmp_path):
    tool = tmp_path / "upgrade_tool"
    tool.write_text("#!/bin/sh\n", encoding="utf-8")
    tool.chmod(0o755)
    ld_output = (
        "List of rockusb connected(2)\n"
        "DevNo=1\tVid=0x2207,Pid=0x350b,LocationID=27\tMode=Loader\tSerialNo=RK3588GMS1\n"
        "DevNo=2\tVid=0x2207,Pid=0x350b,LocationID=16\tMode=Maskrom\tSerialNo=\n"
    )
    responses = [
        CommandResult(stdout=ld_output, stderr=""),
        CommandResult(stdout="Reset Device OK.\n", stderr=""),
    ]
    with patch.dict("os.environ", {"GMS_WORKER_UPGRADE_TOOL": str(tool)}), patch(
        "worker.device_actions.probe_devices",
        return_value=[{"serial": "RK3588GMS1", "state": "rockusb-loader"}],
    ), patch("worker.device_actions.run_local_command", side_effect=responses) as run:
        result = execute_device_action("reboot", ["ats-worker-controller:RK3588GMS1"])
    assert result["summary"] == {"total": 1, "success": 1, "failed": 0}
    assert [call.args[0] for call in run.call_args_list] == [
        [str(tool), "ld"],
        [str(tool), "-s", "27", "rd"],
    ]


def test_firmware_flash_reports_listing_when_loader_never_appears(tmp_path):
    config, image, tool = _flash_fixture(tmp_path)
    responses = [
        CommandResult(stdout="SFI OK", stderr=""),
        CommandResult(stdout="", stderr=""),
        CommandResult(stdout="List of rockusb connected(0)\n", stderr=""),
    ]
    with patch.dict("os.environ", {"GMS_WORKER_UPGRADE_TOOL": str(tool)}), patch(
        "worker.device_actions.probe_devices", return_value=[{"serial": "ABC"}]
    ), patch("worker.device_actions.time.sleep"), patch(
        "worker.device_actions.time.monotonic", side_effect=[0, 61],
    ), patch("worker.device_actions.run_local_command", side_effect=responses) as run, pytest.raises(
        RuntimeError) as exc:
        flash_firmware(config, image, ["worker-246:ABC"])
    message = str(exc.value)
    assert "count=0" in message
    assert "List of rockusb connected(0)" in message
    ld_calls = [call for call in run.call_args_list if call.args[0][1:] == ["ld"]]
    assert len(ld_calls) == 1


def test_firmware_flash_rejects_invalid_image_before_reboot(tmp_path):
    config, image, tool = _flash_fixture(tmp_path)
    with patch.dict("os.environ", {"GMS_WORKER_UPGRADE_TOOL": str(tool)}), patch(
        "worker.device_actions.probe_devices", return_value=[{"serial": "ABC"}]
    ), patch(
        "worker.device_actions.run_local_command",
        return_value=CommandResult(code=1, stdout="", stderr="invalid RKFW header"),
    ) as run, pytest.raises(RuntimeError, match="firmware validation failed before reboot"):
        flash_firmware(config, image, ["worker-246:ABC"])
    assert len(run.call_args_list) == 1
    assert run.call_args_list[0].args[0] == [str(tool), "SFI", str(image)]


def _getaddrinfo_response(address):
    import socket

    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]


@pytest.mark.parametrize("address", [
    "127.0.0.1", "::1", "10.1.2.3", "192.168.1.5", "172.16.0.9",
    "169.254.169.254", "100.64.0.7", "0.0.0.0",
])
def test_suite_download_rejects_hosts_resolving_to_local_addresses(tmp_path, address):
    """SSRF 防护：下载主机解析到环回/私网/链路本地/CGNAT 等本地侧地址时拒绝。

    断言明确的异常类型（UnsafeOutboundURLError），不绑定具体英文文案
    （不绑定具体文案：文案随安全传输接口演进，异常类型才是稳定契约）。
    """
    root = tmp_path / "suites"
    root.mkdir()
    config = WorkerConfig(worker_id="w", controller_url="https://controller", token="t",
                          suite_roots=[root], data_root=tmp_path / "data")
    with patch(
        "socket.getaddrinfo",
        return_value=_getaddrinfo_response(address),
    ):
        try:
            execute_suite_action(config, {
                "action": "download_url", "url": "https://rebind.test/file.zip",
            })
        except UnsafeOutboundURLError as exc:
            assert isinstance(exc, ValueError)
        else:
            raise AssertionError("expected local-address download rejection")
    assert not list(root.glob("*.zip"))
    assert not list(root.glob(".*.part"))


def test_controller_suite_download_exempts_configured_private_controller(tmp_path):
    """配置的 Controller 同源下载端点豁免本地地址检查（管理员显式信任）。"""
    root = tmp_path / "suites"
    root.mkdir()
    config = WorkerConfig(
        worker_id="w",
        controller_url="https://10.10.10.206",
        token="worker-secret",
        suite_roots=[root],
        data_root=tmp_path / "data",
    )
    with patch(
        "socket.getaddrinfo",
        return_value=_getaddrinfo_response("10.10.10.206"),
    ), patch(
        "worker.suite_actions.open_outbound",
        return_value=io.BytesIO(b"suite"),
    ) as opened:
        execute_suite_action(config, {
            "action": "download_url",
            "url": "https://10.10.10.206/api/cluster/suite-library-download/safe/file.zip",
            "filename": "file.zip",
        })

    assert (root / "file.zip").read_bytes() == b"suite"
    assert opened.call_args.args[0].get_header("Authorization") == "Bearer worker-secret"


def test_suite_download_part_file_carries_unique_suffix(tmp_path):
    """并发下载同一文件名时 .part 临时文件互不覆盖。"""
    from types import SimpleNamespace

    root = tmp_path / "suites"
    root.mkdir()
    config = WorkerConfig(worker_id="w", controller_url="https://controller", token="t",
                          suite_roots=[root], data_root=tmp_path / "data")
    captured = []

    def fake_open(_request, _target, *, timeout=None, context=None):
        # open_outbound 先于 temporary.open("wb") 执行，此时 .part 尚未
        # 创建；改为在首个读块时捕获，与「流式下载期间临时文件存在」的
        # 原断言语义一致。
        class _CaptureOnRead(io.BytesIO):
            def read(self, *args):
                if not captured:
                    captured.extend(path.name for path in root.glob(".*.part"))
                return super().read(*args)

        return _CaptureOnRead(b"archive")

    with patch(
        "worker.suite_actions.uuid.uuid4",
        return_value=SimpleNamespace(hex="0123abcd"),
    ), patch(
        "worker.suite_actions.resolve_outbound_target",
        side_effect=_download_target,
    ), patch(
        "worker.suite_actions.open_outbound",
        side_effect=fake_open,
    ):
        execute_suite_action(config, {
            "action": "download_url", "url": "https://example.test/suite.zip",
        })

    assert captured == [".suite.zip.0123abcd.part"]
    assert (root / "suite.zip").read_bytes() == b"archive"


def test_adb_reconnect_rebuilds_half_dead_transport():
    from worker.device_actions import _adb_reconnect

    with patch("worker.device_actions.run_local_command",
               return_value=CommandResult()) as run:
        assert _adb_reconnect("ABC") is True
    assert run.call_args.args[0] == ["adb", "-s", "ABC", "reconnect"]


def test_adb_reconnect_survives_missing_or_hung_adb():
    from worker.device_actions import _adb_reconnect

    with patch("foundation.proc.processes.subprocess.Popen", side_effect=OSError("no adb")):
        assert _adb_reconnect("ABC") is False
    with patch("worker.device_actions.run_local_command",
               return_value=CommandResult(code=-1, stderr="Command timed out", timed_out=True)):
        assert _adb_reconnect("ABC") is False


def test_post_flash_boot_kick_disabled_while_adb_daemon_suppressed(monkeypatch):
    """AOA 会话抑制 adb daemon 时禁止 reconnect 踢腿（会拉起被压制的 server）。"""
    from worker import device_actions

    monkeypatch.setattr(device_actions, "_adb_daemon_suppressed", lambda: True)
    assert device_actions._post_flash_boot_kick() is None
    monkeypatch.setattr(device_actions, "_adb_daemon_suppressed", lambda: False)
    assert device_actions._post_flash_boot_kick() is device_actions._adb_reconnect


def test_automation_aoa_sequence_waits_for_boot_before_probe():
    """自动化主 AOA 恢复面对烧写后枚举竞态必须先等设备回位再回放。

    设备烧写后重启期间按串号探测会缺席；一次缺席不得直接判
    ``device is not attached``（真实故障：烧写完成 35 秒后 AOA 阶段即失败，
    而设备随后自行恢复在线）。自动化链路改走与恢复阶段共用的
    wait_for_boot_identity：缺席属于等待窗口内的预期状态。
    """
    gate = {}

    def fake_gate(device_ids, port, delay, command_count, validate, probe, on_event=None, *,
                  kick=None, boot_completed=None):
        gate.update(port=port, delay=delay, serial=str(device_ids[0]).split(":", 1)[-1])
        raise RuntimeError("gate sentinel")

    with patch("worker.device_actions.probe_devices", return_value=[]), patch(
        "worker.device_actions._post_flash_boot_kick", return_value=None,
    ), patch("worker.firmware_recovery.wait_for_boot_identity", fake_gate), pytest.raises(
        RuntimeError, match="gate sentinel"
    ):
        execute_device_action("aoa_sequence", ["worker-246:ABC"],
                              {"automation_run_id": "ats_abc123", "usb_port_path": "1-13",
                               "aoa_commands": ["sleep 100"]})
    assert gate == {"port": "1-13", "delay": 60, "serial": "ABC"}


def test_automation_aoa_sequence_boot_wait_flag_triggers_gate():
    """Controller 剥离 automation_run_id 后通过 automation_boot_wait 触发启动等待门。

    回归 ats_acac4e8d6a9d：主 AOA 恢复阶段 payload 不带 automation_run_id，
    Worker 必须识别 automation_boot_wait=True 进入 wait_for_boot_identity，
    避免刷机完成 4 秒后设备尚未重枚举即报 device is not attached。
    """
    gate = {}

    def fake_gate(device_ids, port, delay, command_count, validate, probe, on_event=None, *,
                  kick=None, boot_completed=None):
        gate.update(port=port, delay=delay, serial=str(device_ids[0]).split(":", 1)[-1])
        raise RuntimeError("gate sentinel")

    with patch("worker.device_actions.probe_devices", return_value=[]), patch(
        "worker.device_actions._post_flash_boot_kick", return_value=None,
    ), patch("worker.firmware_recovery.wait_for_boot_identity", fake_gate), pytest.raises(
        RuntimeError, match="gate sentinel"
    ):
        execute_device_action("aoa_sequence", ["worker-246:ABC"],
                              {"automation_boot_wait": True, "usb_port_path": "1-13",
                               "aoa_commands": ["sleep 100"]})
    assert gate == {"port": "1-13", "delay": 60, "serial": "ABC"}


def test_manual_aoa_sequence_without_run_id_keeps_attached_check():
    """非自动化 aoa_sequence 保持一次性在场校验：不经过启动等待门。

    手动 AOA 排查面对的设备本应在位，缺席即真实故障，立即报错更利于
    人工定位；等待门只圈定自动化链路（automation_run_id 仅由其携带）。
    """
    with patch("worker.device_actions.probe_devices", return_value=[]), pytest.raises(
        ValueError, match="device is not attached to this worker"
    ):
        execute_device_action("aoa_sequence", ["worker-246:ABC"],
                              {"aoa_commands": ["sleep 100"]})


class _BootloaderScript:
    """Bootloader 锁定/解锁流程的确定性设备应答，记录完整调用序列。

    建模真实阶段：ADB 读平台信号 → adb reboot bootloader → 等待进入
    fastboot（devices 列表 + getvar is-userspace）→ getvar product →
    OEM/flashing → reboot → get-state/shell 确认 Android 恢复。未预期的
    调用直接断言失败，保证"不多发一条命令"可被静态验证。
    """

    def __init__(self, *, serial="ABC", board="rk3562", vendor_api="34",
                 product="RK3562", fastboot_visible=False,
                 android_after_reboot=True):
        self.serial = serial
        self.board = board
        self.vendor_api = vendor_api
        self.product = product
        self.fastboot_visible = fastboot_visible
        self.android_after_reboot = android_after_reboot
        self.android_ready = False
        self.calls: list[list[str]] = []
        self.oem_responses: list[CommandResult] = []
        self.flashing_response: CommandResult | None = None
        self.reboot_fastboot_response: CommandResult = CommandResult(stdout="Rebooting into fastboot OKAY\n")
        self.reboot_response: CommandResult | None = None
        self.in_fastbootd = False
        self.auto_reboot_after_oem = False

    def __call__(self, argv, timeout=30, **kwargs):
        argv = list(argv)
        self.calls.append(argv)
        if argv[0] == "adb":
            if argv[3:5] == ["shell", "getprop"]:
                prop = argv[5]
                value = self.board if prop == "ro.board.platform" else self.vendor_api
                return CommandResult(stdout=f"[{value}]\n")
            if argv[3:] == ["shell", "true"]:
                return CommandResult() if self.android_ready else CommandResult(code=1)
            if argv[3:] == ["reboot", "bootloader"]:
                self.fastboot_visible = True
                return CommandResult(stdout="rebooting\n")
            if argv[3:] == ["get-state"]:
                if not self.android_ready:
                    return CommandResult(code=1, stderr="error: no devices/emulators found")
                return CommandResult(stdout="device\n")
            raise AssertionError(f"unexpected adb argv: {argv}")
        if argv[0] == "fastboot":
            if argv == ["fastboot", "devices"]:
                listing = f"{self.serial}\tfastboot Android\n" if self.fastboot_visible else ""
                return CommandResult(stdout=listing)
            if argv[3:] == ["reboot", "bootloader"]:
                raise AssertionError("fastbootd→bootloader path not exercised")
            if argv[3:] == ["reboot", "fastboot"]:
                if self.reboot_fastboot_response.ok:
                    self.in_fastbootd = True
                return self.reboot_fastboot_response
            if argv[3:] == ["getvar", "is-userspace"]:
                flag = "yes" if self.in_fastbootd else "no"
                return CommandResult(stdout=f"is-userspace: {flag}\n")
            if argv[3:] == ["getvar", "product"]:
                return CommandResult(stdout=f"(product) {self.product}\n")
            if argv[3:4] == ["oem"]:
                if self.auto_reboot_after_oem:
                    self.fastboot_visible = False
                    self.android_ready = True
                if not self.oem_responses:
                    raise AssertionError("unexpected oem command")
                return self.oem_responses.pop(0)
            if argv[3:4] == ["flashing"]:
                if self.flashing_response is None:
                    raise AssertionError("unexpected flashing command")
                return self.flashing_response
            if argv[3:] == ["reboot"]:
                if self.reboot_response is None:
                    raise AssertionError("unexpected fastboot reboot")
                self.fastboot_visible = False
                self.in_fastbootd = False
                self.android_ready = self.android_after_reboot
                return self.reboot_response
        raise AssertionError(f"unexpected argv: {argv}")


def _run_bootloader_action(action: str, script: _BootloaderScript, validate=None):
    probe = [{"serial": script.serial, "state": "available"}]
    options = {"_validate_fencing": validate} if validate is not None else {}
    with patch("worker.device_actions.probe_devices", return_value=probe), patch(
        "worker.device_actions.subprocess_runner", script
    ), patch("worker.device_actions.run_local_command", script):
        return execute_device_action(action, [f"worker-246:{script.serial}"], options)


def _bootloader_reboots(script):
    return [argv for argv in script.calls if argv[0] == "fastboot" and argv[3:] == ["reboot"]]


def _bootloader_oems(script):
    return [argv for argv in script.calls if argv[3:4] == ["oem"]]


def test_bootloader_unlock_rockchip_enters_fastboot_runs_oem_then_reboots():
    from unittest.mock import Mock

    script = _BootloaderScript(vendor_api="34")  # GRF+SSI 旧 vendor → at-unlock-vboot
    script.oem_responses = [CommandResult(stdout="(oem at-unlock-vboot) OKAY")]
    script.reboot_response = CommandResult(stdout="OKAY\n")
    validate = Mock()
    result = _run_bootloader_action("bootloader_unlock", script, validate)
    assert result["summary"] == {"total": 1, "success": 1, "failed": 0}
    item = result["results"][0]
    assert item["success"] is True
    assert "at-unlock-vboot" in item["output"]
    assert "恢复 ADB" in item["output"]
    assert _bootloader_oems(script) == [["fastboot", "-s", "ABC", "oem", "at-unlock-vboot"]]
    assert [argv for argv in script.calls if argv[3:] in (["reboot", "fastboot"], ["-w"], ["reboot"])] == [
        ["fastboot", "-s", "ABC", "reboot", "fastboot"],
        ["fastboot", "-s", "ABC", "reboot"],
    ]
    assert _bootloader_reboots(script) == [["fastboot", "-s", "ABC", "reboot"]]
    # get-state + shell true 各确认一次 Android 已启动。
    assert [argv for argv in script.calls if argv[3:] == ["get-state"]] == [["adb", "-s", "ABC", "get-state"]]
    # 副作用前各有一次 fencing 校验：adb reboot bootloader / oem / reboot fastboot / reboot。
    assert validate.call_count == 5  # execute 入口 1 次 + 四个副作用前置


def test_bootloader_lock_non_rockchip_keeps_standard_flashing_without_oem_or_reboot():
    script = _BootloaderScript(board="lahaina", vendor_api="35", product="SM8550")
    script.flashing_response = CommandResult(stdout="OKAY\n")
    result = _run_bootloader_action("bootloader_lock", script)
    item = result["results"][0]
    assert item["success"] is True
    assert _bootloader_oems(script) == []
    assert _bootloader_reboots(script) == []
    assert [argv for argv in script.calls if argv[3:4] == ["flashing"]] == [
        ["fastboot", "-s", "ABC", "flashing", "lock"],
    ]


def test_bootloader_code0_unconfirmed_stops_before_fallback():
    """code=0 且输出含 unrecognized 但退出未确认：Preparer 看到前截断。"""
    script = _BootloaderScript()
    script.oem_responses = [
        CommandResult(stdout="(oem) FAILED (remote: 'unrecognized command')",
                      code=0, remote_exit_confirmed=False),
    ]
    result = _run_bootloader_action("bootloader_unlock", script)
    item = result["results"][0]
    assert item["success"] is False
    assert item["remote_exit_confirmed"] is False
    assert item["retain_lock"] is True
    assert item["output"].endswith("退出未确认，停止后续命令")
    # 未确认不参与兜底判定：备选命令与重启都没有发生。
    assert len(_bootloader_oems(script)) == 1
    assert _bootloader_reboots(script) == []
    assert script.calls[-1][3] == "oem"


def test_bootloader_explicit_rejection_falls_back_once_then_rejects_cleanly():
    script = _BootloaderScript()
    script.oem_responses = [
        CommandResult(stdout="(oem at-unlock-vboot) FAILED (remote: 'unrecognized command')"),
        CommandResult(stdout="(oem board:unlock) FAILED (remote: 'not allowed')"),
    ]
    result = _run_bootloader_action("bootloader_unlock", script)
    item = result["results"][0]
    assert item["success"] is False
    assert "remote_exit_confirmed" not in item
    assert "retain_lock" not in item
    assert [argv[4] for argv in _bootloader_oems(script)] == ["at-unlock-vboot", "board:unlock"]
    assert _bootloader_reboots(script) == []


def test_bootloader_flashing_timeout_reports_unconfirmed_and_stops():
    script = _BootloaderScript(board="lahaina", vendor_api="35", product="SM8550")
    script.flashing_response = CommandResult(code=-1, stderr="Command timed out", timed_out=True)
    result = _run_bootloader_action("bootloader_lock", script)
    item = result["results"][0]
    assert item["success"] is False
    assert item["remote_exit_confirmed"] is False
    assert item["timed_out"] is True
    assert item["retain_lock"] is True
    assert _bootloader_oems(script) == []
    assert _bootloader_reboots(script) == []


def test_bootloader_reboot_unconfirmed_keeps_lock_and_never_repeats():
    script = _BootloaderScript()
    script.oem_responses = [CommandResult(stdout="(oem at-unlock-vboot) OKAY")]
    script.reboot_response = CommandResult(code=-1, stderr="Command timed out", timed_out=True)
    result = _run_bootloader_action("bootloader_unlock", script)
    item = result["results"][0]
    assert item["success"] is False
    assert item["remote_exit_confirmed"] is False
    assert item["retain_lock"] is True
    assert item["applied_pending_boot"] is True  # OEM 已生效，重启退出未确认
    assert _bootloader_reboots(script) == [["fastboot", "-s", "ABC", "reboot"]]
    assert script.calls[-1] == ["fastboot", "-s", "ABC", "reboot"]


def test_bootloader_android_not_booted_reports_applied_pending_boot():
    class _FakeClock:
        def __init__(self):
            self.now = 0.0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    script = _BootloaderScript(android_after_reboot=False)
    script.oem_responses = [CommandResult(stdout="(oem at-unlock-vboot) OKAY")]
    script.reboot_response = CommandResult(stdout="OKAY\n")
    with patch("worker.device_actions.time", _FakeClock()):
        result = _run_bootloader_action("bootloader_unlock", script)
    item = result["results"][0]
    assert item["success"] is False
    assert item["applied_pending_boot"] is True
    assert "remote_exit_confirmed" not in item
    assert _bootloader_reboots(script) == [["fastboot", "-s", "ABC", "reboot"]]
    assert script.calls[-1][3:] == ["get-state"]  # 只在等待观察，不再下发命令


def test_bootloader_auto_reboot_after_oem_confirms_android_without_reboot():
    script = _BootloaderScript()
    script.oem_responses = [CommandResult(stdout="(oem at-unlock-vboot) OKAY")]
    script.auto_reboot_after_oem = True  # uboot 解锁擦除后自行重启
    result = _run_bootloader_action("bootloader_unlock", script)
    item = result["results"][0]
    assert item["success"] is True
    assert _bootloader_reboots(script) == []
    assert [argv for argv in script.calls if argv[3:] == ["get-state"]] == [["adb", "-s", "ABC", "get-state"]]


def test_bootloader_lease_expiry_before_oem_touches_no_further_device():
    from unittest.mock import Mock

    script = _BootloaderScript()
    # 通过 execute 入口与 adb reboot bootloader 两次校验后，oem 前失效。
    validate = Mock(side_effect=[None, None, ValueError("fence lost")])
    with pytest.raises(ValueError, match="fence lost"):
        _run_bootloader_action("bootloader_unlock", script, validate)
    assert _bootloader_oems(script) == []  # oem 前置校验先于执行
    assert _bootloader_reboots(script) == []
    assert script.calls[-1][3:] == ["getvar", "product"]  # 停在最后一条探测
