from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import PurePath

from foundation.proc.command_result import CommandResult, remote_work_unconfirmed
from foundation.proc.processes import run_local_command
from foundation.task_runtime.tasks import poll_until
from foundation.tradefed.common_utils import strip_ansi_codes


__all__ = [
    "ANDROID_17_VENDOR_API_LEVEL",
    "BootloaderBootVerification",
    "BootloaderOemProfile",
    "FastbootPreparationError",
    "FastbootPreparer",
    "PreparedFastbootDevice",
    "Runner",
    "adb_state_is_ready",
    "build_gsi_burn_argv",
    "diagnose_gsi_burn_failure",
    "fastboot_failure_detail",
    "fastboot_lists_serial",
    "resolve_bootloader_oem_profile",
    "subprocess_runner",
    "vendor_partition",
    "verify_bootloader_reboot",
]


# Android 17 的 vendor API level（日期码格式）。oem lock/unlock 命令由
# uboot 决定，而 uboot 跟随 vendor 固件发布，不跟随 SSI 系统底座：
#   * 纯 Android 17 的 vendor（ro.vendor.api_level = 202604）识别
#     `oem board:<action>`；
#   * GRF+SSI 等旧 vendor 构建（如 A17 SSI 底座 + A14 vendor 的
#     RK3562GMS1，vendor.api_level = 34）只认 `oem at-<action>-vboot`。
# 注意不能用 ro.build.version.sdk 判定：GRF+SSI 构建的 system 侧 SDK
# 跟随 SSI 底座，同样会报 37。
ANDROID_17_VENDOR_API_LEVEL = 202604


@dataclass(frozen=True)
class BootloaderOemProfile:
    """Bootloader OEM lock/unlock 能力档案（平台 hardcode → capability 化）。

    不再在流程里散落 ``if "rk3572" ...`` 平台分支；每种 uboot 家族登记为
    一个不可变 profile，``commands`` 是按优先级排列的 oem 命令模板
    （``{action}`` 占位符替换为 lock/unlock）。首个命令是按已知信号选出
    的首选；后续条目是 ``apply_oem_action`` 在 uboot 明确 unrecognized
    时的兜底候选（传输类失败不做命令级重试）。
    """

    name: str
    commands: tuple[str, ...]

    def primary(self, action: str) -> str:
        """首选 oem 命令参数（resolve 时依据 identity/vendor_api_level 选定）。"""
        self._require_action(action)
        return self.commands[0].format(action=action)

    def fallback(self, action: str) -> str:
        """unrecognized 兜底命令；profile 只登记一条命令时无兜底。"""
        self._require_action(action)
        if len(self.commands) < 2:
            raise FastbootPreparationError(
                f"bootloader profile {self.name} has no fallback oem command"
            )
        return self.commands[1].format(action=action)

    @staticmethod
    def _require_action(action: str) -> None:
        if action not in {"lock", "unlock"}:
            raise ValueError("action must be lock or unlock")


#: Rockchip 新一代 uboot（RK3572 全平台 / vendor API level 达 A17）：
#: 统一识别 `oem board:<action>`；旧命令留作兜底。
_OEM_PROFILE_ROCKCHIP_BOARD = BootloaderOemProfile(
    "rockchip_board_command",
    ("board:{action}", "at-{action}-vboot"),
)
#: Rockchip 旧 vboot uboot（vendor < A17，含 GRF+SSI 组合）：
#: 只认 `oem at-<action>-vboot`；新命令留作兜底。
_OEM_PROFILE_ROCKCHIP_VBOOT_LEGACY = BootloaderOemProfile(
    "rockchip_vboot_legacy",
    ("at-{action}-vboot", "board:{action}"),
)


def resolve_bootloader_oem_profile(
    identity: str = "", vendor_api_level: int = 0
) -> BootloaderOemProfile:
    """由设备信号解析 OEM 能力档案（ADR：capability 取代平台 hardcode）。

    判定信号依次为 ``identity``（serial + ro.board.platform + getvar
    product）与 ``vendor_api_level``；两者都未知时按旧 vboot 命令起步，
    由 ``apply_oem_action`` 的 unrecognized 兜底重试纠正误判。
    """
    if "rk3572" in (identity or "").lower():
        return _OEM_PROFILE_ROCKCHIP_BOARD
    level = int(vendor_api_level or 0)
    if level >= ANDROID_17_VENDOR_API_LEVEL:
        return _OEM_PROFILE_ROCKCHIP_BOARD
    return _OEM_PROFILE_ROCKCHIP_VBOOT_LEGACY


@dataclass(frozen=True)
class PreparedFastbootDevice:
    serial: str
    identity: str
    # ro.vendor.api_level，在 ADB 阶段读取；设备已在 fastboot（无 ADB
    # 阶段）时为 0（未知），oem 命令按旧 vendor 处理，并由 unrecognized
    # 兜底重试纠正误判。
    vendor_api_level: int = 0
    # 由 identity + vendor_api_level 解析出的 OEM 能力档案；缺省按旧
    # vboot 处理（与"版本未知"语义一致）。
    profile: BootloaderOemProfile = field(
        default_factory=lambda: _OEM_PROFILE_ROCKCHIP_VBOOT_LEGACY
    )
    # ro.build.type（user / userdebug / eng），在 ADB 阶段读取；设备已在
    # fastboot（无 ADB 阶段）时为空字符串（未知）。user 固件锁定/解锁会
    # 触发 userdata 擦除并关闭 USB 调试，开机后进入 Setup Wizard 不会拉起
    # adbd，因此不能把 ADB 超时误判为未开机。
    build_type: str = ""

    @property
    def is_user_build(self) -> bool:
        return self.build_type == "user"

    def oem_argument(self, action: str) -> str:
        # 解锁/上锁命令与设备当前 uboot 版本绑定，而 uboot 随 vendor 固件
        # 发布；首选命令由 resolve_bootloader_oem_profile 按 identity +
        # vendor_api_level 决定，兜底顺序见 BootloaderOemProfile。
        return self.profile.primary(action)


class FastbootPreparationError(RuntimeError):
    pass


Runner = Callable[[list[str], int], CommandResult]
TransportResetCallback = Callable[[str, str], None]

#: fastboot 用退出码 0 报告一部分远端拒绝：`oem` 子命令不被 uboot 接受时
#: 仍然打印 `FAILED (remote: ...)` 并返回 0。只看退出码会把"命令没执行"
#: 当成成功，进而误报设备已上锁/已解锁。
_FASTBOOT_FAILURE_MARKERS = (
    "failed",
    "error",
    "not allowed",
    "not supported",
    "unknown command",
    "unrecognized",
)


def fastboot_failure_detail(result: CommandResult) -> str | None:
    """Return why a fastboot invocation failed, or ``None`` when it succeeded.

    fastboot 把远端拒绝写进输出而非退出码，因此成功判定必须同时看两者。
    """
    if result.code != 0:
        return result.output or f"exit code {result.code}"
    text = (result.output or "").lower()
    if any(marker in text for marker in _FASTBOOT_FAILURE_MARKERS):
        return result.output or text
    return None


FACTORY_RESET_FASTBOOT_WAIT_SECONDS = 120
FACTORY_RESET_FASTBOOTD_WAIT_SECONDS = 90
FACTORY_RESET_FORMAT_TIMEOUT_SECONDS = 420


@dataclass(frozen=True)
class FactoryResetResult:
    success: bool
    message: str
    output: str
    unconfirmed: bool = False
    timed_out: bool = False


class _FactoryResetExitUnconfirmedError(RuntimeError):
    def __init__(self, result: CommandResult):
        self.result = result


def fastboot_lists_serial(result: CommandResult, serial: str) -> bool:
    """Match an inventory row by its complete serial."""
    return result.ok and not remote_work_unconfirmed(result) and any(
        line.split()[:1] == [serial] for line in result.output.splitlines()
    )


def factory_reset_with_runner(
    serial: str,
    runner: Runner,
    *,
    validate_fencing: Callable[[], None] | None = None,
) -> FactoryResetResult:
    """Erase userdata from Fastbootd while maintaining the device's execution fence."""
    adb = ["adb", "-s", serial]
    fastboot = ["fastboot", "-s", serial]
    output: list[str] = []

    def outcome(
        message: str, *, success: bool = False, unconfirmed: bool = False, timed_out: bool = False,
    ) -> FactoryResetResult:
        return FactoryResetResult(
            success, message, "\n".join([*output, message]), unconfirmed, timed_out,
        )

    def dispatch(argv: list[str], timeout: int) -> bool:
        if validate_fencing is not None:
            validate_fencing()
        try:
            result = runner(argv, timeout)
        except OSError as exc:
            raise _FactoryResetExitUnconfirmedError(CommandResult(
                code=1, timed_out=isinstance(exc, TimeoutError), remote_exit_confirmed=False,
            )) from exc
        if result.output:
            output.append(result.output)
        if remote_work_unconfirmed(result):
            raise _FactoryResetExitUnconfirmedError(result)
        return fastboot_failure_detail(result) is None

    def probe(argv: list[str]) -> CommandResult:
        try:
            return runner(argv, 10)
        except OSError:
            return CommandResult(code=1, remote_exit_confirmed=False)

    def wait_for(argv: list[str], matches: Callable[[CommandResult], bool], timeout: int) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = probe(argv)
            if result.ok and not remote_work_unconfirmed(result) and matches(result):
                return True
            time.sleep(2)
        return False

    listing_command = ["fastboot", "devices"]
    try:
        if not dispatch([*adb, "reboot", "bootloader"], 30):
            return outcome("进入 bootloader 失败")
        if not wait_for(
            listing_command, lambda result: fastboot_lists_serial(result, serial),
            FACTORY_RESET_FASTBOOT_WAIT_SECONDS,
        ):
            return outcome("设备未进入 fastboot 模式，无法执行擦除")

        # Some bootloader Fastboot implementations acknowledge erase without
        # wiping data. Confirm userspace Fastboot before issuing any format.
        dispatch([*fastboot, "reboot", "fastboot"], 60)
        if not wait_for(
            [*fastboot, "getvar", "is-userspace"],
            lambda result: "is-userspace: yes" in result.output.lower(),
            FACTORY_RESET_FASTBOOTD_WAIT_SECONDS,
        ):
            return outcome("设备未进入 fastbootd，无法可靠擦除")
        if not any(
            dispatch([*fastboot, verb, "userdata"], FACTORY_RESET_FORMAT_TIMEOUT_SECONDS)
            for verb in ("format:f2fs", "format:ext4", "erase")
        ):
            return outcome("userdata 擦除失败（format/erase 均被设备拒绝）")
        dispatch([*fastboot, "erase", "cache"], 120)

        for _ in range(3):
            reboot_accepted = dispatch([*fastboot, "reboot"], 30)
            still_in_fastboot = False
            for _ in range(6):
                listing = probe(listing_command)
                if listing.ok and not remote_work_unconfirmed(listing):
                    if not fastboot_lists_serial(listing, serial):
                        if reboot_accepted:
                            return outcome("已擦除 userdata 并重启，设备正在重新开机", success=True)
                        return outcome("擦除完成，重启被拒绝且设备已离线，请核对设备", unconfirmed=True)
                    still_in_fastboot = True
                time.sleep(3)
            if not still_in_fastboot:
                break
        return outcome("擦除完成，未确认设备离开 fastboot，请核对设备", unconfirmed=True)
    except _FactoryResetExitUnconfirmedError as exc:
        return outcome(
            "恢复出厂命令退出未确认，已停止后续操作", unconfirmed=True,
            timed_out=exc.result.timed_out,
        )


def subprocess_runner(argv: list[str], timeout: int) -> CommandResult:
    """Execute the FastbootPreparer's local argv contract."""
    return run_local_command(argv, timeout=timeout)


class FastbootPreparer:
    """Python-side state and platform decisions for the thin shell runners."""

    def __init__(
        self,
        runner: Runner,
        *,
        sleep: Callable[[float], None] = time.sleep,
        on_transport_reset: TransportResetCallback | None = None,
        on_status: Callable[[str], None] | None = None,
        bootloader_timeout: int = 120,
        bootloader_probe_timeout: int = 8,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.runner = runner
        self.sleep = sleep
        self.on_transport_reset = on_transport_reset
        self.on_status = on_status
        self.bootloader_timeout = max(1, int(bootloader_timeout))
        # 单笔 fastboot 探测子进程的超时（fastboot devices / getvar）。
        self.bootloader_probe_timeout = max(1, int(bootloader_probe_timeout))
        # 可注入单调时钟：默认 time.monotonic；测试用假时钟确定性推进
        # deadline，不引入真实等待；必须用单调时钟而非循环次数。
        self.monotonic = monotonic

    def _emit_status(self, message: str) -> None:
        if self.on_status:
            self.on_status(message)

    def _notify_transport_reset(
        self,
        serial: str,
        target_protocol: str = "fastboot",
    ) -> None:
        if self.on_transport_reset:
            self.on_transport_reset(serial, target_protocol)

    def _execute(
        self,
        argv: list[str],
        *,
        timeout: int = 30,
        required: bool = True,
    ) -> CommandResult:
        result = self.runner(argv, timeout)
        if required and result.code != 0:
            detail = result.output or f"exit code {result.code}"
            raise FastbootPreparationError(f"{' '.join(argv[:3])} failed: {detail}")
        return result

    @staticmethod
    def _parse_fastboot_state(output: str, serial: str) -> str:
        for line in (output or "").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == serial:
                states = {part.lower() for part in parts[1:]}
                if "fastbootd" in states:
                    return "fastbootd"
                if "fastboot" in states:
                    return "fastboot"
        return ""

    @staticmethod
    def _parse_api_level(output: str) -> int:
        try:
            return max(0, int((output or "").strip().splitlines()[0].strip()))
        except (IndexError, ValueError):
            return 0

    @staticmethod
    def _parse_build_type(output: str) -> str:
        for line in (output or "").splitlines():
            value = line.strip().lower()
            if value:
                return value if value in {"user", "userdebug", "eng"} else ""
        return ""

    def fastboot_mode(self, serial: str, *, timeout: int | None = None) -> str:
        """探测设备当前 fastboot 模式；``timeout`` 是整次探测预算。"""
        call_timeout = self.bootloader_probe_timeout if timeout is None else max(1, int(timeout))
        deadline = self.monotonic() + call_timeout
        listed = self._execute(
            ["fastboot", "devices"],
            timeout=call_timeout,
            required=False,
        )
        state = self._parse_fastboot_state(listed.output, serial)
        if not state:
            return ""
        if state == "fastbootd":
            return "userspace"
        remaining = deadline - self.monotonic()
        if remaining <= 0:
            # devices 已吃完整笔预算，不再另外启动一个同样
            # 长的 getvar 子进程；本轮保守返回未知。
            return ""
        userspace = self._execute(
            ["fastboot", "-s", serial, "getvar", "is-userspace"],
            timeout=max(1, int(remaining)),
            required=False,
        )
        return (
            "userspace"
            if "is-userspace: yes" in userspace.output.lower()
            else "bootloader"
        )

    def _wait_for_mode(
        self, serial: str, target: str, label: str, timeout: int | None = None
    ) -> None:
        """以单调时钟 deadline 等待设备进入目标 fastboot 模式。

        ``fastboot_mode()`` 每次内部可能阻塞 8~16 秒（fastboot devices +
        getvar is-userspace 两笔子进程调用），按循环次数计数会让名义
        “120 秒超时”实际持续几十分钟。deadline 用
        ``time.monotonic()``，每笔探测子进程的 timeout 收紧为剩余预算。
        """
        budget = float(self.bootloader_timeout if timeout is None else max(1, int(timeout)))
        deadline = self.monotonic() + budget

        def _probe() -> tuple[bool, None]:
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                return False, None
            probe_timeout = max(
                1, int(min(float(self.bootloader_probe_timeout), remaining))
            )
            return self.fastboot_mode(serial, timeout=probe_timeout) == target, None

        ready, _ = poll_until(
            _probe,
            timeout=budget,
            interval=1.0,
            monotonic=self.monotonic,
            sleep=self.sleep,
        )
        if ready:
            return
        raise FastbootPreparationError(
            f"device {serial} did not enter {label} within {int(budget)}s"
        )

    def _wait_for_bootloader(self, serial: str, timeout: int | None = None) -> None:
        self._wait_for_mode(serial, "bootloader", "bootloader Fastboot", timeout)

    def _wait_for_fastbootd(self, serial: str, timeout: int | None = None) -> None:
        self._wait_for_mode(serial, "userspace", "Fastbootd", timeout)

    def prepare_bootloader(self, serial: str) -> PreparedFastbootDevice:
        mode = self.fastboot_mode(serial)
        board = ""
        vendor_api_level = 0
        build_type = ""
        if not mode:
            board_result = self._execute(
                ["adb", "-s", serial, "shell", "getprop", "ro.board.platform"],
                timeout=8,
                required=False,
            )
            board = board_result.output
            # uboot 随 vendor 固件发布，oem 命令选择依赖 vendor 侧版本；
            # 此刻设备还在 ADB 模式，是读取版本的唯一窗口。不能用
            # ro.build.version.sdk：GRF+SSI 构建跟随 SSI 系统底座同样报 37。
            vendor_result = self._execute(
                ["adb", "-s", serial, "shell", "getprop", "ro.vendor.api_level"],
                timeout=8,
                required=False,
            )
            vendor_api_level = self._parse_api_level(vendor_result.output)
            build_type_result = self._execute(
                ["adb", "-s", serial, "shell", "getprop", "ro.build.type"],
                timeout=8,
                required=False,
            )
            build_type = self._parse_build_type(build_type_result.output)
            self._emit_status(f"[{serial}] 正在重启设备进入 Bootloader Fastboot...")
            self._execute(["adb", "-s", serial, "reboot", "bootloader"])
            self._notify_transport_reset(serial)
            self._wait_for_bootloader(serial)
            self._emit_status(f"[{serial}] 设备已进入 Bootloader Fastboot")
        elif mode == "userspace":
            self._emit_status(f"[{serial}] 设备当前处于 Fastbootd，正在切换至 Bootloader Fastboot...")
            self._execute(
                ["fastboot", "-s", serial, "reboot", "bootloader"],
                required=False,
            )
            self._notify_transport_reset(serial)
            self._wait_for_bootloader(serial)
            self._emit_status(f"[{serial}] 设备已进入 Bootloader Fastboot")
        else:
            self._emit_status(f"[{serial}] 设备已处于 Bootloader Fastboot")

        product = self._execute(
            ["fastboot", "-s", serial, "getvar", "product"],
            timeout=10,
            required=False,
        ).output
        return PreparedFastbootDevice(
            serial=serial,
            identity=f"{serial} {board} {product}",
            vendor_api_level=vendor_api_level,
            profile=resolve_bootloader_oem_profile(
                f"{serial} {board} {product}", vendor_api_level
            ),
            build_type=build_type,
        )

    def apply_oem_action(
        self, prepared: PreparedFastbootDevice, action: str,
    ) -> str:
        """Run the platform oem lock/unlock command in bootloader Fastboot.

        版本未知（设备此前已在 fastboot、无 ADB 阶段）时默认命令可能与
        设备 uboot 不匹配：仅在明确 unrecognized 时按 profile 的候选
        顺序用备选命令重试一次。lock 与 unlock 一样保留兜底，否则 uboot
        不识别首选命令时脚本以 `set -e` 中途退出，设备会被留在 fastboot
        无法开机（RK3562 Android 17 GSI 回归）。

        返回 oem 命令的实际输出，供调用方把设备端的真实响应写进操作记录：
        uboot 拒绝命令时仍可能返回退出码 0，只凭退出码无法区分。
        """
        command = prepared.oem_argument(action)
        result = self._execute(
            [
                "fastboot",
                "-s",
                prepared.serial,
                "oem",
                command,
            ],
            timeout=30,
            required=False,
        )
        failure = fastboot_failure_detail(result)
        if failure is None:
            return result.output
        if "unrecognized" not in failure.lower():
            # 传输类失败（设备可能已接受命令）按原样抛出，不盲目重试。
            raise FastbootPreparationError(
                f"fastboot -s {prepared.serial} failed: {failure}"
            )
        alternative = prepared.profile.fallback(action)
        alt_result = self._execute(
            [
                "fastboot",
                "-s",
                prepared.serial,
                "oem",
                alternative,
            ],
            timeout=30,
            required=False,
        )
        alt_failure = fastboot_failure_detail(alt_result)
        if alt_failure is not None:
            raise FastbootPreparationError(
                f"fastboot -s {prepared.serial} failed: {alt_failure}"
            )
        return alt_result.output

    def unlock_bootloader(
        self, prepared: PreparedFastbootDevice,
    ) -> None:
        """Unlock writes while the device is in bootloader Fastboot."""
        self._emit_status(
            f"[{prepared.serial}] 正在解锁 Bootloader ({prepared.oem_argument('unlock')})..."
        )
        self.apply_oem_action(prepared, "unlock")
        self._emit_status(f"[{prepared.serial}] Bootloader 解锁完成")

    def enter_fastbootd(
        self, prepared: PreparedFastbootDevice,
    ) -> None:
        """Switch an unlocked bootloader-Fastboot device to Fastbootd."""
        # Some fastboot builds report a transport error after the reboot was
        # already accepted.  The subsequent mode wait is the source of truth.
        self._emit_status(f"[{prepared.serial}] 正在切换设备进入 Fastbootd...")
        self._execute(
            ["fastboot", "-s", prepared.serial, "reboot", "fastboot"],
            timeout=30,
            required=False,
        )
        self._notify_transport_reset(prepared.serial, "fastbootd")
        self._wait_for_fastbootd(prepared.serial)
        self._emit_status(f"[{prepared.serial}] 设备已进入 Fastbootd，开始执行 GSI 烧写")

    def prepare_gsi_fastbootd(self, serial: str) -> PreparedFastbootDevice:
        """Prepare a device for dynamic-partition flashing in Fastbootd.

        USB/IP devices re-enumerate when bootloader Fastboot switches to
        Fastbootd.  Keep that transition in Python so the controller can
        re-bind the new USB identity before the thin flashing script starts.
        """
        prepared = self.prepare_bootloader(serial)
        self.unlock_bootloader(prepared)
        self.enter_fastbootd(prepared)
        return prepared

    def settle_fastbootd_and_reboot(
        self,
        serial: str,
        *,
        fastbootd_wait_seconds: int = 60,
        reboot_fastboot_timeout: int = 60,
        reboot_timeout: int = 30,
    ) -> tuple[bool, list[str], str]:
        """Transition a Rockchip bootloader-Fastboot device through fastbootd and reboot.

        If the device already left Fastboot after the OEM command (e.g. uboot
        auto-rebooted), returns ``(True, [], "")`` immediately. Otherwise runs
        ``reboot fastboot`` -> wait ``is-userspace: yes`` -> ``reboot`` without
        erasing userdata.
        """
        outputs: list[str] = []
        listing = self.runner(["fastboot", "devices"], 10)
        if listing.ok and not fastboot_lists_serial(listing, serial):
            return True, outputs, ""

        to_fastbootd = self.runner(
            ["fastboot", "-s", serial, "reboot", "fastboot"],
            reboot_fastboot_timeout,
        )
        if to_fastbootd.output:
            outputs.append(to_fastbootd.output)
        if fastboot_failure_detail(to_fastbootd) is not None:
            return False, outputs, "进入 fastbootd 失败；OEM 命令已生效，设备仍在 fastboot"

        fastbootd_ready = False
        deadline = self.monotonic() + max(1, int(fastbootd_wait_seconds))
        while self.monotonic() < deadline:
            probe = self.runner(["fastboot", "-s", serial, "getvar", "is-userspace"], 10)
            if probe.ok and "is-userspace: yes" in (probe.output or "").lower():
                fastbootd_ready = True
                break
            self.sleep(1)
        if not fastbootd_ready:
            return (
                False,
                outputs,
                f"设备未在 {fastbootd_wait_seconds}s 内进入 fastbootd；OEM 命令已生效",
            )

        reboot = self.runner(["fastboot", "-s", serial, "reboot"], reboot_timeout)
        if reboot.output:
            outputs.append(reboot.output)
        if fastboot_failure_detail(reboot) is not None:
            return False, outputs, "重启请求被设备拒绝；OEM 命令已生效，设备仍在 fastbootd"
        return True, outputs, ""


def adb_state_is_ready(output: str, code: int) -> bool:
    """Return True only when ``adb get-state`` exited 0 with exact ``device``."""
    return code == 0 and (output or "").strip() == "device"


@dataclass(frozen=True)
class BootloaderBootVerification:
    """Outcome of post-reboot readiness verification after bootloader lock/unlock."""

    booted: bool
    detail: str


def verify_bootloader_reboot(
    serial: str,
    runner: Runner,
    *,
    is_user_build: bool = False,
    android_wait_seconds: int = 120,
    android_poll_seconds: float = 1.0,
    user_fastboot_exit_polls: int = 6,
    user_fastboot_exit_interval: float = 3.0,
    user_recovery_watch_polls: int = 7,
    user_recovery_watch_interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    adb_ready_check: Callable[[], bool] | None = None,
) -> BootloaderBootVerification:
    """Verify a device booted into Android after bootloader lock/unlock reboot.

    Shared by direct SSH (``bootloader_api``) and Cluster Worker
    (``worker.device_actions``).

    - ``user`` builds may disable USB debugging at Setup Wizard, so disappearance
      from ``fastboot devices`` is confirmed first, followed by a bounded
      ``adb get-state`` watch window that returns early on ``device`` or flags
      a delayed drop into ``recovery``.
    - ``userdebug`` / ``eng`` builds wait for ``adb get-state == device`` plus
      a live ADB shell channel within ``android_wait_seconds``.
    """
    if is_user_build:
        for attempt in range(user_fastboot_exit_polls):
            listing = runner(["fastboot", "devices"], 10)
            if (
                listing.ok
                and not remote_work_unconfirmed(listing)
                and not fastboot_lists_serial(listing, serial)
            ):
                for watch in range(user_recovery_watch_polls):
                    state_result = runner(["adb", "-s", serial, "get-state"], 5)
                    adb_state = (state_result.stdout or "").strip().lower()
                    if state_result.ok and not remote_work_unconfirmed(state_result):
                        if adb_state == "recovery":
                            return BootloaderBootVerification(
                                False,
                                "设备操作命令已生效，但设备进入 recovery 未启动到 Android（当前 adb 状态: recovery）",
                            )
                        if adb_state == "device":
                            return BootloaderBootVerification(
                                True,
                                "user 固件命令已生效，设备已启动回 Android",
                            )
                    if watch + 1 < user_recovery_watch_polls:
                        sleep(user_recovery_watch_interval)
                return BootloaderBootVerification(
                    True,
                    "user 固件命令已生效并已离开 Fastboot 正在开机（首次开机 USB 调试默认关闭，可按需完成向导或通过 AOA 开启）",
                )
            if attempt + 1 < user_fastboot_exit_polls:
                sleep(user_fastboot_exit_interval)
        return BootloaderBootVerification(
            False,
            "设备操作命令已生效，但设备仍停留在 Fastboot 模式，未启动到 Android",
        )

    deadline = monotonic() + android_wait_seconds
    last_state = ""
    while monotonic() < deadline:
        check_result = runner(["adb", "-s", serial, "get-state"], 5)
        last_state = (check_result.stdout or check_result.stderr or "").strip()
        if (
            not remote_work_unconfirmed(check_result)
            and adb_state_is_ready(check_result.stdout, check_result.code)
        ):
            if adb_ready_check is not None:
                ready = adb_ready_check()
            else:
                shell_result = runner(["adb", "-s", serial, "shell", "echo", "ready"], 10)
                ready = (
                    shell_result.ok
                    and not remote_work_unconfirmed(shell_result)
                    and shell_result.stdout.strip() == "ready"
                )
            if ready:
                return BootloaderBootVerification(
                    True,
                    "OEM 命令已生效，设备已重启并恢复 ADB",
                )
        sleep(android_poll_seconds)
    return BootloaderBootVerification(
        False,
        f"设备操作命令已生效，但设备未在 {android_wait_seconds} 秒内启动到 "
        f"Android（当前 adb 状态: {last_state or 'unknown'}）",
    )


def vendor_partition(image_path: str, *, gki: bool | None = None) -> str:
    """Explicit GKI selection survives staging renames; infer only for legacy callers."""
    if gki is not None:
        if type(gki) is not bool:
            raise ValueError("GKI mode must be a boolean")
        return "vendor_boot" if gki else "boot"
    name = PurePath(image_path).name.lower()
    return "boot" if name.startswith("boot") else "vendor_boot"


def build_gsi_burn_argv(
    script: str,
    serial: str,
    unlock_arg: str,
    *,
    system_img: str = "",
    misc_img: str = "",
    vendor_img: str = "",
    gki: bool | None = None,
    defer_reboot: bool = False,
) -> list[str]:
    """Construct the canonical ``run_GSI_Burn.sh`` argv shared by SSH and Worker paths."""
    argv: list[str] = []
    if defer_reboot:
        argv.extend(["env", "GMS_GSI_DEFER_REBOOT=1"])
    argv.extend([
        str(script),
        serial,
        unlock_arg,
        str(system_img) if system_img else "",
        str(misc_img),
    ])
    if vendor_img:
        partition = vendor_partition(str(vendor_img), gki=gki)
        argv.extend([partition, str(vendor_img)])
    return argv


def diagnose_gsi_burn_failure(output: str) -> str:
    """Convert common fastboot failures into an actionable user-facing message."""
    clean_output = strip_ansi_codes(output or "").strip()
    lowered = clean_output.lower()

    if (
        "command not available on locked devices" in lowered
        or "download is not allowed on locked devices" in lowered
        or "flashing is not allowed in lock state" in lowered
    ):
        return (
            "设备 Bootloader 自动解锁未成功，仍禁止删除、调整或写入分区。"
            "请确认设备允许 OEM 解锁并检查解锁命令输出。"
        )

    if "partition should be flashed in fastbootd" in lowered:
        return "设备未处于 Fastbootd，无法写入动态分区；请重新进入 Fastbootd 后重试。"

    if "no such file or directory" in lowered or "cannot load" in lowered:
        return "GSI 镜像文件不存在或无法读取，请检查 System/Boot/Vendor Boot 镜像路径和权限。"

    if "device " in lowered and " not found" in lowered:
        return "Fastboot 未找到目标设备，请检查 USB 连接、设备序列号和当前 Fastboot/Fastbootd 状态。"

    meaningful_lines = [
        line.strip()
        for line in clean_output.splitlines()
        if line.strip() and not line.strip().startswith("< waiting for")
    ]
    if meaningful_lines:
        return " ".join(meaningful_lines[-3:])[-600:]
    return "GSI 烧写命令执行失败，未返回有效错误信息；请检查设备连接和 Fastboot 状态。"
