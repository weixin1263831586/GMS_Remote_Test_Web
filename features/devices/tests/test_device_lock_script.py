from __future__ import annotations

import os
import subprocess
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[3]
LOCK_SCRIPT = PROJECT_ROOT / "scripts/execution" / "run_Device_Lock.sh"


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(0o755)


def test_lock_script_does_not_issue_second_reboot_when_transition_fails(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    command_log = tmp_path / "fastboot.log"
    _write_executable(
        bin_dir / "fastboot",
        """#!/bin/bash
printf '%s\\n' "$*" >> "$FASTBOOT_LOG"
if [[ "$3" == "reboot" && "$4" == "fastboot" ]]; then
    exit 1
fi
""",
    )

    result = subprocess.run(
        ["bash", str(LOCK_SCRIPT), "RK3572GMS1", "board:unlock"],
        capture_output=True,
        text=True,
        timeout=5,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FASTBOOT_LOG": str(command_log),
        },
        check=False,
    )

    # transition 失败必须以非零退出中止（set -e）：不会下发 wait_for_fastbootd
    # 或最终 reboot；失败后的恢复重启决策统一在 Python 侧
    # （bootloader_fastboot_reboot 执行标识 + retain_lock），脚本不得自行续跑。
    assert result.returncode != 0, result.stdout
    assert command_log.read_text().splitlines() == [
        "-s RK3572GMS1 oem board:unlock",
        "-s RK3572GMS1 reboot fastboot",
    ]


def test_lock_script_skips_oem_command_for_sentinel_dash(tmp_path: Path) -> None:
    """传入 "-" 表示 oem 命令已在 Python 侧执行，脚本只做重启衔接。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    command_log = tmp_path / "fastboot.log"
    _write_executable(
        bin_dir / "fastboot",
        """#!/bin/bash
printf '%s\\n' "$*" >> "$FASTBOOT_LOG"
if [[ "$3" == "getvar" && "$4" == "is-userspace" ]]; then
    printf 'is-userspace: yes\\n' >&2
fi
exit 0
""",
    )

    result = subprocess.run(
        ["bash", str(LOCK_SCRIPT), "RK3562GMS1", "-"],
        capture_output=True,
        text=True,
        timeout=5,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FASTBOOT_LOG": str(command_log),
        },
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert command_log.read_text().splitlines() == [
        "-s RK3562GMS1 reboot fastboot",
        "-s RK3562GMS1 getvar is-userspace",
        "-s RK3562GMS1 reboot",
    ]


def test_lock_script_waits_for_fastbootd_before_final_reboot(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    command_log = tmp_path / "fastboot.log"
    _write_executable(
        bin_dir / "fastboot",
        """#!/bin/bash
printf '%s\\n' "$*" >> "$FASTBOOT_LOG"
if [[ "$3" == "getvar" && "$4" == "is-userspace" ]]; then
    printf 'is-userspace: yes\\n' >&2
fi
exit 0
""",
    )

    result = subprocess.run(
        ["bash", str(LOCK_SCRIPT), "RK3572GMS1", "board:unlock"],
        capture_output=True,
        text=True,
        timeout=5,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FASTBOOT_LOG": str(command_log),
        },
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert command_log.read_text().splitlines() == [
        "-s RK3572GMS1 oem board:unlock",
        "-s RK3572GMS1 reboot fastboot",
        "-s RK3572GMS1 getvar is-userspace",
        "-s RK3572GMS1 reboot",
    ]


def test_lock_script_standalone_lock_a17_uses_board_lock_without_wipe(tmp_path: Path) -> None:
    """独立工具模式：纯 A17 vendor 选 board:lock 且默认不执行 fastboot -w。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    command_log = tmp_path / "cli.log"
    _write_executable(
        bin_dir / "adb",
        """#!/bin/bash
printf 'adb %s\\n' "$*" >> "$CLI_LOG"
case "$*" in
    *"ro.board.platform"*) printf 'rk3588\\n' ;;
    *"ro.vendor.api_level"*) printf '202604\\n' ;;
    *"reboot bootloader"*) touch "$FASTBOOT_FLAG" ;;
esac
exit 0
""",
    )
    _write_executable(
        bin_dir / "fastboot",
        """#!/bin/bash
printf 'fastboot %s\\n' "$*" >> "$CLI_LOG"
if [[ "$1" == "devices" ]]; then
    if [[ -f "$FASTBOOT_FLAG" ]]; then
        printf 'rk3588tablet\\tfastboot\\n'
    fi
elif [[ "$3" == "getvar" && "$4" == "product" ]]; then
    printf 'product: rk3588_a17\\n' >&2
elif [[ "$3" == "getvar" && "$4" == "is-userspace" ]]; then
    printf 'is-userspace: yes\\n' >&2
fi
exit 0
""",
    )

    result = subprocess.run(
        ["bash", str(LOCK_SCRIPT), "rk3588tablet", "lock"],
        capture_output=True,
        text=True,
        timeout=5,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "CLI_LOG": str(command_log),
            "FASTBOOT_FLAG": str(tmp_path / "in_fastboot"),
        },
        check=False,
    )

    assert result.returncode == 0, result.stderr
    lines = command_log.read_text().splitlines()
    assert "adb -s rk3588tablet reboot bootloader" in lines
    assert "fastboot -s rk3588tablet oem board:lock" in lines
    assert "fastboot -s rk3588tablet -w" not in lines
    assert lines[-1] == "fastboot -s rk3588tablet reboot"


def test_lock_script_standalone_legacy_vendor_uses_at_lock_vboot(tmp_path: Path) -> None:
    """独立工具模式：旧 vendor / GRF+SSI (api_level=34) 选 at-lock-vboot 且不执行 fastboot -w。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    command_log = tmp_path / "cli.log"
    _write_executable(
        bin_dir / "adb",
        """#!/bin/bash
printf 'adb %s\\n' "$*" >> "$CLI_LOG"
case "$*" in
    *"ro.board.platform"*) printf 'rk3562\\n' ;;
    *"ro.vendor.api_level"*) printf '34\\n' ;;
    *"reboot bootloader"*) touch "$FASTBOOT_FLAG" ;;
esac
exit 0
""",
    )
    _write_executable(
        bin_dir / "fastboot",
        """#!/bin/bash
printf 'fastboot %s\\n' "$*" >> "$CLI_LOG"
if [[ "$1" == "devices" ]]; then
    if [[ -f "$FASTBOOT_FLAG" ]]; then
        printf 'RK3562GMS1\\tfastboot\\n'
    fi
elif [[ "$3" == "getvar" && "$4" == "product" ]]; then
    printf 'product: rk3562\\n' >&2
elif [[ "$3" == "getvar" && "$4" == "is-userspace" ]]; then
    printf 'is-userspace: yes\\n' >&2
fi
exit 0
""",
    )

    result = subprocess.run(
        ["bash", str(LOCK_SCRIPT), "RK3562GMS1", "lock"],
        capture_output=True,
        text=True,
        timeout=5,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "CLI_LOG": str(command_log),
            "FASTBOOT_FLAG": str(tmp_path / "in_fastboot"),
        },
        check=False,
    )

    assert result.returncode == 0, result.stderr
    lines = command_log.read_text().splitlines()
    assert "fastboot -s RK3562GMS1 oem at-lock-vboot" in lines
    assert "fastboot -s RK3562GMS1 -w" not in lines
    assert lines[-1] == "fastboot -s RK3562GMS1 reboot"


def test_lock_script_prefers_platform_tools_over_usr_bin_fastboot(tmp_path: Path) -> None:
    """非交互式 SSH 仅带 /usr/bin PATH 时，脚本优先使用 $HOME/Software/platform-tools/fastboot。"""
    fake_home = tmp_path / "home"
    pt_dir = fake_home / "Software" / "platform-tools"
    pt_dir.mkdir(parents=True)
    command_log = tmp_path / "pt_fastboot.log"
    _write_executable(
        pt_dir / "fastboot",
        """#!/bin/bash
printf 'pt-fastboot %s\\n' "$*" >> "$CLI_LOG"
if [[ "$3" == "getvar" && "$4" == "is-userspace" ]]; then
    printf 'is-userspace: yes\\n' >&2
fi
exit 0
""",
    )

    result = subprocess.run(
        ["bash", str(LOCK_SCRIPT), "RK3588GMS1", "-"],
        capture_output=True,
        text=True,
        timeout=5,
        env={
            "HOME": str(fake_home),
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "CLI_LOG": str(command_log),
        },
        check=False,
    )

    assert result.returncode == 0, result.stderr
    lines = command_log.read_text().splitlines()
    assert lines == [
        "pt-fastboot -s RK3588GMS1 reboot fastboot",
        "pt-fastboot -s RK3588GMS1 getvar is-userspace",
        "pt-fastboot -s RK3588GMS1 reboot",
    ]
