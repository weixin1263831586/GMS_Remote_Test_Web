"""
设备管理 - 核心业务逻辑
"""
import logging
import re
import shlex
import subprocess
import threading
import time
from typing import Any

from foundation import adb_suppression
from foundation.adb_binary import adb_binary
from foundation.command_result import CommandResult, remote_work_unconfirmed
from foundation.error_model import ApiError
from foundation.networking import is_local_host
from foundation.processes import run_local_command
from foundation.remote_execution import (
    begin_remote_execution,
    observe_remote_execution,
    public_remote_execution,
    reconcile_remote_execution,
)
from foundation.security import is_safe_device_id

from .adb.operations import (
    FACTORY_RESET_FASTBOOT_WAIT_SECONDS,
    FACTORY_RESET_FASTBOOTD_WAIT_SECONDS,
    FACTORY_RESET_FORMAT_TIMEOUT_SECONDS,
    fastboot_reboot_with_runner,
    reboot_with_runner,
    root_and_remount,
)
from .rockusb import (
    ROCKUSB_SYSFS_PROBE_COMMAND,
    rockusb_loader_serials,
    rockusb_loader_vid_pids,
)
from .usbip.manager import parse_adb_device_states
from .utils import DeviceUtils


logger = logging.getLogger(__name__)


def _claim_binding(claim: dict[str, Any] | None) -> dict[str, Any]:
    """Journal binding for one device claim held by the calling operation.

    The caller already fenced the device through ``device_mutation_guard``;
    this maps that lease onto the durable remote execution record so a restart
    can tell which authorised claim the side effect belonged to.
    """
    token = dict(claim or {})
    return {
        "claim_id": str(token.get("lease_id") or ""),
        "claim_generation": token.get("generation"),
        "task_id": str(token.get("source_id") or ""),
        "source_id": str(token.get("source_id") or ""),
    }
_local_adb_devices_lock = threading.Lock()
# 并发刷新（自动刷新 + 手动刷新）应排队等待而不是丢弃扫描：直接跳过会让
# 前端把「0 台设备」当成真实结果。扫描自身有 5s 超时，等待上界取 8s。
_local_adb_lock_wait_seconds = 8


def _device_info_error(device_id, result, stage, *, adb_state="unknown"):
    text = f"{result.stdout}\n{result.stderr}".lower()
    if not result.timed_out and result.code != 127:
        for marker, state in (("unauthorized", "unauthorized"), ("offline", "offline"),
                              ("not found", "absent"), ("no devices", "absent")):
            if marker in text:
                adb_state = state
                break
    details = {"device": device_id, "adb_state": adb_state}
    actions = ({"action": "检查设备 USB 连接、USB 调试与授权状态，然后刷新设备列表"},)
    if result.timed_out:
        return ApiError.dependency_timeout(f"设备 {stage} 超时", details=details, next_actions=actions)
    if result.code == 127:
        return ApiError.dependency_unavailable("执行主机的 ADB 工具不可用", details=details, next_actions=actions)
    if adb_state in {"unauthorized", "offline", "absent"}:
        labels = {"unauthorized": "ADB 未授权", "offline": "ADB 离线", "absent": "ADB 未连接"}
        return ApiError.conflict(f"设备{labels[adb_state]}，无法读取设备信息", details=details, next_actions=actions)
    return ApiError.upstream_failure(f"设备{stage}失败，未获取到有效信息",
                                     service="adb", details=details, next_actions=actions)


def _require_safe_device_id(device_id: str) -> None:
    """device_id 进入 adb 命令字符串前必须过白名单校验（对齐 support.py）。"""
    if not is_safe_device_id(device_id):
        raise ValueError(f"unsafe device id: {device_id!r}")


def _is_unconfirmed_result(result) -> bool:
    if isinstance(result, CommandResult):
        return remote_work_unconfirmed(result)
    return (
        getattr(result, "timed_out", False) is True
        or getattr(result, "remote_exit_confirmed", True) is False
    )


def _make_ssh_adb_runner(ssh_manager, ssh, device_id: str, on_result=None):
    """构造 SSH 通道 ADB runner：``(args, timeout) -> (output, code)``。"""
    def run_adb(args: str, timeout: int) -> tuple[str, int]:
        result = ssh_manager.execute_command(
            ssh,
            f"adb -s {device_id} {args}",
            timeout=timeout,
        )
        if on_result is not None:
            on_result(result)
        return (result.stdout or result.stderr or ''), result.code

    return run_adb


def _make_ssh_fastboot_runner(ssh_manager, ssh, device_id: str, on_result=None):
    """构造 SSH 通道 fastboot runner：``(args, timeout) -> (output, code)``。"""
    def run_fastboot(args: str, timeout: int) -> tuple[str, int]:
        result = ssh_manager.execute_command(
            ssh,
            f"fastboot -s {shlex.quote(device_id)} {args}",
            timeout=timeout,
        )
        if on_result is not None:
            on_result(result)
        return (result.stdout or result.stderr or ''), result.code

    return run_fastboot


def _make_ssh_adb_runner_for_adb_ops(ssh_manager, ssh, device_id: str, on_result=None):
    """按 adb.operations.AdbRunner 协议 ``(device_id, args, timeout)`` 适配 SSH runner。

    SSH runner 已绑定 device_id，忽略协议传入的设备参数。
    """
    runner = _make_ssh_adb_runner(ssh_manager, ssh, device_id, on_result=on_result)

    def run_adb(_device_id: str | None, args: str, timeout: int) -> tuple[str, int]:
        return runner(args, timeout)

    return run_adb


# adb 常驻进程：server 守护进程与长连接客户端（设备监听 / logcat /
# wait-for）。它们是健康状态，不能被当作"卡住的 adb devices"。
_ADB_RESIDENT_TOKENS = frozenset({
    "fork-server", "server", "start-server", "kill-server",
    "track-devices", "logcat", "wait-for-device", "wait-for-any-device",
})
# 健康的一次性 ``adb devices`` 是毫秒级；超过该时长仍未返回才视为卡住。
_STUCK_ADB_SECONDS = 10


def _blocked_adb_from_ps(ps_output: str) -> bool:
    """按 ``ps -eo stat,etimes,args`` 输出判定本地 adb 是否真的卡死。

    只有两种情况算卡住：adb 进程处于 D（不可中断内核等待），或一次性
    ``adb devices`` 长时间不返回。常驻 server/监听/logcat 一律忽略，
    否则 ``adb track-devices`` 之类的正常客户端会把设备枚举整体短路。
    """
    slow_oneshot = 0
    for line in ps_output.splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) < 3:
            continue
        stat, elapsed_raw, args = fields
        argv = args.split()
        if not argv or (argv[0] != "adb" and not argv[0].endswith("/adb")):
            continue
        if stat.startswith("D"):
            return True
        tokens = set(argv[1:])
        if tokens & _ADB_RESIDENT_TOKENS:
            continue
        # 只把裸 ``adb devices``（全局枚举）算作探测查询；带 -s 的是一次性
        # 单设备查询，卡住不影响枚举。
        if "devices" not in tokens or "-s" in tokens:
            continue
        try:
            elapsed = int(elapsed_raw)
        except ValueError:
            continue
        if elapsed >= _STUCK_ADB_SECONDS:
            slow_oneshot += 1
    return slow_oneshot >= 2


# 卡死判定阈值为 10s；``ps -eo`` 全进程扫描约 35ms（是 ``adb devices`` 的
# 10 倍以上），设备列表刷新/USB 监控会高频调用，结果短时复用。
_BLOCKED_ADB_CACHE_SECONDS = 1.0
_blocked_adb_cache: tuple[float, bool] = (0.0, False)


# 本机最后一次成功 ``adb devices`` 的 serial 列表。AOA 回放期间 adb daemon
# 被压制（见 foundation.adb_suppression），此时不能也不该再跑 adb；沿用
# 这份观测，让回放目标之外的设备保持原有状态。
_LAST_LOCAL_ADB_SERIALS: list[str] = []
_last_local_adb_lock = threading.Lock()


def remember_local_adb_serials(serials: list[str]) -> None:
    with _last_local_adb_lock:
        _LAST_LOCAL_ADB_SERIALS[:] = list(serials)


def remembered_local_adb_serials() -> list[str]:
    with _last_local_adb_lock:
        return list(_LAST_LOCAL_ADB_SERIALS)


def local_adb_suppressed() -> bool:
    """True while an AOA session on this host holds the adb daemon."""
    return adb_suppression.suppressed()


def has_blocked_adb_process() -> bool:
    global _blocked_adb_cache
    now = time.monotonic()
    checked_at, cached = _blocked_adb_cache
    if now - checked_at < _BLOCKED_ADB_CACHE_SECONDS:
        return cached
    blocked = False
    result = run_local_command(['ps', '-eo', 'stat,etimes,args'], timeout=1)
    if result.ok and _blocked_adb_from_ps(result.stdout):
        logger.warning(
            "[Device] Detected hung local adb process; skipping local adb scan"
        )
        blocked = True
    _blocked_adb_cache = (now, blocked)
    return blocked


class DeviceManager:
    """
    设备管理器

    特性：
    - 设备列表查询
    - 设备信息获取
    - 设备锁定管理
    - 设备操作（重启、remount等）
    """

    def __init__(self, ssh_manager=None, config_manager=None):
        """初始化设备管理器"""
        self.ssh_manager = ssh_manager
        self.config_manager = config_manager

    def get_connected_devices(
        self,
        force_refresh: bool = False,
        ssh=None
    ) -> list[str]:
        """返回已连接 Android 设备 ID 列表。"""
        config = self.config_manager.load_config()

        if ssh is None and is_local_host(config.get('ubuntu_host', '')):
            acquired = False
            try:
                if has_blocked_adb_process():
                    return []
                if local_adb_suppressed():
                    # AOA 回放独占主机 adb daemon：本机任何 `adb devices`
                    # 都会把被压制的 server 拉起来并与 pyusb 抢 accessory
                    # 设备。沿用最后一次成功枚举——回放期间其余设备的 ADB
                    # 状态并未变化，按空结果上报会让整机清单变「待确认」。
                    logger.info(
                        "[Device] Local adb scan沿用最后一次观测：AOA 回放正在抑制 adb daemon"
                    )
                    return remembered_local_adb_serials()
                acquired = _local_adb_devices_lock.acquire(timeout=_local_adb_lock_wait_seconds)
                if not acquired:
                    logger.warning("[Device] Local adb devices query skipped because a previous query is still running")
                    return []
                result = run_local_command([adb_binary(), 'devices'], timeout=5)
                if not result.ok:
                    logger.warning('[Device] Local adb devices failed: %s', result.stderr.strip())
                    return []
                serials = DeviceUtils.parse_adb_devices(result.stdout)
                remember_local_adb_serials(serials)
                return serials
            except Exception as e:
                logger.error(f"[Device] Error getting local devices: {e}")
                return []
            finally:
                if acquired:
                    _local_adb_devices_lock.release()

        if ssh is None:
            ssh = self.ssh_manager.get_connection(config)
            if not ssh:
                logger.error("[Device] Failed to get SSH connection")
                return []
            created_ssh = True
        else:
            created_ssh = False

        try:
            result = self.ssh_manager.execute_command(
                ssh,
                "adb devices",
                timeout=10
            )

            # 使用 DeviceUtils 解析设备列表
            return DeviceUtils.parse_adb_devices(result.stdout)

        except Exception as e:
            logger.error(f"[Device] Error getting devices: {e}")
            return []
        finally:
            if created_ssh and ssh:
                self.ssh_manager.return_connection(ssh)

    def get_fastboot_devices(self, ssh=None) -> list[str]:
        """返回当前主机上由 ``fastboot devices`` 枚举到的设备 ID。"""
        config = self.config_manager.load_config()

        if ssh is None and is_local_host(config.get("ubuntu_host", "")):
            result = run_local_command(['fastboot', 'devices'], timeout=5)
            if not result.ok:
                logger.warning('[Device] Local fastboot devices failed: %s', result.stderr.strip())
                return []
            return DeviceUtils.parse_fastboot_devices(result.stdout)

        if ssh is None:
            ssh = self.ssh_manager.get_connection(config)
            if not ssh:
                logger.error("[Device] Failed to get SSH connection for fastboot scan")
                return []
            created_ssh = True
        else:
            created_ssh = False

        try:
            result = self.ssh_manager.execute_command(
                ssh,
                "fastboot devices",
                timeout=10,
            )
            if not result.ok and not result.stdout:
                logger.warning(
                    "[Device] Remote fastboot devices failed: %s",
                    result.stderr.strip(),
                )
                return []
            return DeviceUtils.parse_fastboot_devices(
                result.stdout or result.stderr
            )
        except Exception as exc:
            logger.error("[Device] Error getting remote fastboot devices: %s", exc)
            return []
        finally:
            if created_ssh and ssh:
                self.ssh_manager.return_connection(ssh)

    def get_rockusb_loader_devices(self, exclude_serials=None, ssh=None) -> list[str]:
        """返回测试主机上处于 Loader/MaskROM 烧写模式的 Rockchip 设备序列号。

        通过 sysfs 枚举 VID 2207 设备；烧写模式身份为「PID 属于平台配置
        usbip_vid_pids 中 VID 2207 的条目，或产品名命中 BootROM 烧写标记
        （见 features/devices/rockusb.py）」，且任何出现在 adb 输出（含
        unauthorized/offline 等任意状态）或调用方给定排除集中的序列号都
        视为非烧写模式，避免把健康设备暴露成可烧写目标。探测命令失败
        （adb/sshd 异常）时 fail-closed 返回空列表：空排除集会把健康的
        marker 命中设备暴露成 Loader，宁可不识别也不冒错烧风险。
        """
        exclude = {
            str(serial).strip()
            for serial in (exclude_serials or ())
            if str(serial).strip()
        }
        config = self.config_manager.load_config()
        loader_pids = rockusb_loader_vid_pids(config)

        if ssh is None and is_local_host(config.get("ubuntu_host", "")):
            if has_blocked_adb_process():
                logger.warning(
                    '[Device] Local adb server is blocked in kernel state; skipping rockusb loader scan',
                )
                return []
            try:
                adb = adb_binary()
            except RuntimeError as exc:
                logger.warning('[Device] ADB unavailable; treating loader scan as indeterminate: %s', exc)
                return []
            adb_raw = run_local_command([adb, 'devices'], timeout=5)
            if not adb_raw.ok:
                logger.warning('[Device] ADB probe failed (rc=%s); treating loader scan as indeterminate', adb_raw.code)
                return []
            probe = run_local_command(['bash', '-c', ROCKUSB_SYSFS_PROBE_COMMAND], timeout=5)
            if not probe.ok:
                logger.warning('[Device] sysfs probe failed (rc=%s); treating loader scan as indeterminate', probe.code)
                return []
            return rockusb_loader_serials(
                probe.stdout,
                exclude_serials=exclude | set(parse_adb_device_states(adb_raw.stdout or "")),
                loader_pids=loader_pids,
            )

        if ssh is None:
            ssh = self.ssh_manager.get_connection(config)
            if not ssh:
                logger.error("[Device] Failed to get SSH connection for rockusb loader scan")
                return []
            created_ssh = True
        else:
            created_ssh = False

        try:
            adb_raw = self.ssh_manager.execute_command(ssh, "adb devices", timeout=10)
            probe = self.ssh_manager.execute_command(
                ssh,
                ROCKUSB_SYSFS_PROBE_COMMAND,
                timeout=15,
            )
            if not adb_raw.ok or not probe.ok:
                logger.warning(
                    "[Device] Remote probe failed (adb rc=%s, sysfs rc=%s); "
                    "treating loader scan as indeterminate",
                    adb_raw.code, probe.code,
                )
                return []
            return rockusb_loader_serials(
                probe.stdout or "",
                exclude_serials=exclude | set(parse_adb_device_states(adb_raw.stdout or "")),
                loader_pids=loader_pids,
            )
        except Exception as exc:
            logger.error("[Device] Error scanning remote rockusb loader devices: %s", exc)
            return []
        finally:
            if created_ssh and ssh:
                self.ssh_manager.return_connection(ssh)

    def get_device_info(
        self,
        device_id: str,
        ssh=None
    ) -> dict[str, Any]:
        """返回指定设备的详细信息。"""
        _require_safe_device_id(device_id)
        config = self.config_manager.load_config()

        if ssh is None:
            ssh = self.ssh_manager.get_connection(config)
            if not ssh:
                raise ApiError.upstream_failure("无法连接设备执行主机", service="ssh",
                                                details={"device": device_id, "adb_state": "unknown"})
            created_ssh = True
        else:
            created_ssh = False

        try:
            info = {}

            state = self.ssh_manager.execute_command(
                ssh, shlex.join(["adb", "-s", device_id, "get-state"]), timeout=10)
            if state.timed_out or state.code != 0 or state.stdout.strip() != "device":
                raise _device_info_error(device_id, state, "ADB 状态检查")

            # 属性名到输出键名的映射
            prop_map = {
                'ro.serialno': 'serial_no',
                'ro.product.model': 'model',
                'ro.product.name': 'product',
                'ro.product.device': 'device',
                'ro.product.board': 'board',
                'ro.build.version.release': 'android_version',
                'ro.build.type': 'build_type',
                'ro.build.tags': 'build_tags',
                'ro.build.date': 'build_date',
                'ro.build.version.sdk': 'sdk_version',
                'ro.build.version.security_patch': 'security_patch',
                'ro.build.fingerprint': 'fingerprint',
                'ro.soc.model': 'soc_model',
            }

            # 使用 getprop 不带参数输出所有属性（key=value 格式），按 key 解析更健壮
            getprop_cmd = shlex.join(["adb", "-s", device_id, "shell", "getprop"])

            getprop_result = self.ssh_manager.execute_command(ssh, getprop_cmd, timeout=15)
            if getprop_result.timed_out or getprop_result.code != 0:
                raise _device_info_error(device_id, getprop_result, "属性读取")
            for line in getprop_result.stdout.strip().split('\n'):
                m = re.match(r'\[([\w.]+)\]:\s*\[(.*)\]', line)
                if m:
                    prop_name, value = m.group(1), m.group(2)
                    if prop_name in prop_map:
                        info[prop_map[prop_name]] = value or "未知"
            if not any(str(value).strip().lower() not in {"", "未知", "unknown", "n/a"}
                       for value in info.values()):
                raise _device_info_error(device_id, getprop_result, "属性读取", adb_state="device")
            for key in prop_map.values():
                info.setdefault(key, "未知")

            return info

        except ApiError:
            raise
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            raise ApiError.dependency_timeout(
                "读取设备信息超时", details={"device": device_id, "adb_state": "unknown"}) from exc
        except Exception as exc:
            raise ApiError.upstream_failure(
                "读取设备信息失败", service="adb",
                details={"device": device_id, "adb_state": "unknown"}) from exc
        finally:
            if created_ssh and ssh:
                self.ssh_manager.return_connection(ssh)

    def reboot_device(
        self,
        device_id: str,
        ssh=None,
        wait_for_online: bool = True,
        claim: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """重启指定设备，并可等待设备重新上线。"""
        _require_safe_device_id(device_id)
        exec_rec = begin_remote_execution("device_reboot", **_claim_binding(claim))
        config = self.config_manager.load_config()

        if ssh is None:
            ssh = self.ssh_manager.get_connection(config)
            if not ssh:
                return {'success': False, 'error': 'SSH连接失败'}
            created_ssh = True
        else:
            created_ssh = False

        unconfirmed = False

        def _track_result(cmd_result) -> None:
            nonlocal unconfirmed
            if _is_unconfirmed_result(cmd_result):
                unconfirmed = True

        try:
            # adb.operations.AdbRunner 协议为 (device_id, args, timeout) 三参，
            # SSH 通道实现已绑定 device_id，由适配工厂做协议转发。
            run_adb = _make_ssh_adb_runner_for_adb_ops(
                self.ssh_manager, ssh, device_id, on_result=_track_result,
            )
            run_fastboot = _make_ssh_fastboot_runner(
                self.ssh_manager, ssh, device_id, on_result=_track_result,
            )

            # 停在 Fastboot/Fastbootd（如烧写后等待人工处理）的设备没有
            # ADB 通道，改用 fastboot reboot 重启。
            if device_id in self.get_fastboot_devices(ssh):
                reboot = fastboot_reboot_with_runner(
                    run_fastboot,
                    run_adb,
                    device_id,
                    wait_for_online=wait_for_online,
                    wait_timeout=120,
                    poll_interval=2,
                )
            else:
                reboot = reboot_with_runner(
                    run_adb,
                    device_id,
                    wait_for_online=wait_for_online,
                    wait_timeout=60,
                    poll_interval=2,
                )
            if unconfirmed:
                exec_rec = reconcile_remote_execution(exec_rec)
                return {
                    'success': False,
                    'error': reboot.output or '重启命令远端退出未确认，设备锁已隔离',
                    'retain_lock': True,
                    **public_remote_execution(exec_rec),
                }
            exec_rec = observe_remote_execution(
                exec_rec,
                CommandResult(code=0 if reboot.success else 1, remote_exit_confirmed=True),
            )
            if not reboot.success:
                return {
                    'success': False,
                    'error': reboot.output or '重启命令执行失败',
                    **public_remote_execution(exec_rec),
                }
            if not wait_for_online:
                return {
                    'success': True,
                    'back_online': False,
                    'wait_time': 0.0,
                    'message': '重启命令已发送，设备恢复由后台监控确认',
                    **public_remote_execution(exec_rec),
                }
            return {
                'success': True,
                'back_online': reboot.back_online,
                'wait_time': reboot.wait_time,
                **public_remote_execution(exec_rec),
            }

        except ApiError:
            raise
        except Exception as e:
            logger.error(f"[Device] Error rebooting device: {e}")
            return {'success': False, 'error': str(e)}
        finally:
            if created_ssh and ssh:
                self.ssh_manager.return_connection(ssh)

    def factory_reset_device(
        self,
        device_id: str,
        ssh=None,
        claim: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """擦除 userdata 恢复出厂（fastbootd format 路径，SSH 通道）。

        与 worker.device_actions._factory_reset_via_fastboot 同构：
        user build 丢 MASTER_CLEAR、RK bootloader fastboot 的 erase 不落盘，
        必须 reboot bootloader → reboot fastboot 进 userspace fastboot →
        format:f2fs userdata → reboot 并复验离开 fastboot（吞 reboot 时
        最多重发 3 次）。耗时可达数分钟，调用方已用 to_thread 隔离事件循环。
        """
        _require_safe_device_id(device_id)
        exec_rec = begin_remote_execution("device_factory_reset", **_claim_binding(claim))
        config = self.config_manager.load_config()

        if ssh is None:
            ssh = self.ssh_manager.get_connection(config)
            if not ssh:
                exec_rec = observe_remote_execution(exec_rec, CommandResult(code=1, remote_exit_confirmed=True))
                return {'success': False, 'error': 'SSH连接失败', **public_remote_execution(exec_rec)}
            created_ssh = True
        else:
            created_ssh = False

        unconfirmed = False

        def _track_result(cmd_result) -> None:
            nonlocal unconfirmed
            if _is_unconfirmed_result(cmd_result):
                unconfirmed = True

        try:
            run_adb = _make_ssh_adb_runner(
                self.ssh_manager, ssh, device_id, on_result=_track_result,
            )
            run_fastboot = _make_ssh_fastboot_runner(
                self.ssh_manager, ssh, device_id, on_result=_track_result,
            )

            reboot = run_adb('reboot bootloader', 30)
            if unconfirmed:
                exec_rec = reconcile_remote_execution(exec_rec)
                return {
                    'success': False,
                    'error': reboot[0] or '恢复出厂命令远端退出未确认，设备锁已隔离',
                    'retain_lock': True,
                    **public_remote_execution(exec_rec),
                }
            if reboot[1] != 0:
                exec_rec = observe_remote_execution(exec_rec, CommandResult(code=reboot[1], remote_exit_confirmed=True))
                return {'success': False, 'error': reboot[0] or '进入 bootloader 失败', **public_remote_execution(exec_rec)}
            # 等待设备在 fastboot 枚举（bootloader 启动可达数十秒）。
            in_fastboot = False
            deadline = time.monotonic() + FACTORY_RESET_FASTBOOT_WAIT_SECONDS
            while time.monotonic() < deadline:
                if device_id in self.get_fastboot_devices(ssh):
                    in_fastboot = True
                    break
                time.sleep(2)
            if not in_fastboot:
                exec_rec = observe_remote_execution(exec_rec, CommandResult(code=1, remote_exit_confirmed=True))
                return {'success': False, 'error': '设备未进入 fastboot 模式，无法执行擦除', **public_remote_execution(exec_rec)}
            # 切入 fastbootd：bootloader 模式的擦除命令不落盘（RK 实测）。
            run_fastboot('reboot fastboot', 60)
            in_fastbootd = False
            deadline = time.monotonic() + FACTORY_RESET_FASTBOOTD_WAIT_SECONDS
            while time.monotonic() < deadline:
                out, code = run_fastboot('getvar is-userspace', 10)
                if code == 0 and 'is-userspace: yes' in out:
                    in_fastbootd = True
                    break
                time.sleep(2)
            if not in_fastbootd:
                exec_rec = observe_remote_execution(exec_rec, CommandResult(code=1, remote_exit_confirmed=True))
                return {'success': False, 'error': '设备未进入 fastbootd，无法可靠擦除', **public_remote_execution(exec_rec)}
            wiped = False
            for fs_args in ('format:f2fs userdata', 'format:ext4 userdata', 'erase userdata'):
                out, code = run_fastboot(fs_args, FACTORY_RESET_FORMAT_TIMEOUT_SECONDS)
                if code == 0:
                    wiped = True
                    break
            if not wiped:
                if unconfirmed:
                    exec_rec = reconcile_remote_execution(exec_rec)
                    return {
                        'success': False,
                        'error': 'userdata 擦除远端退出未确认，设备锁已隔离',
                        'retain_lock': True,
                        **public_remote_execution(exec_rec),
                    }
                exec_rec = observe_remote_execution(exec_rec, CommandResult(code=1, remote_exit_confirmed=True))
                return {
                    'success': False,
                    'error': 'userdata 擦除失败（format/erase 均被设备拒绝）',
                    **public_remote_execution(exec_rec),
                }
            # cache 可能不存在（super 动态分区板型），失败不阻断。
            run_fastboot('erase cache', 120)
            # bootloader 可能吞掉 reboot：复验离开 fastboot，最多重发 3 次。
            # get_fastboot_devices 在探测失败时返回空列表；这里不能把
            # 一次失败的 fastboot devices 当成「已经离开 fastboot」。
            for _ in range(3):
                run_fastboot('reboot', 30)
                for _ in range(6):
                    probe = self.ssh_manager.execute_command(
                        ssh, "fastboot devices", timeout=10,
                    )
                    if probe.ok and device_id not in DeviceUtils.parse_fastboot_devices(
                        probe.stdout or probe.stderr
                    ):
                        exec_rec = observe_remote_execution(exec_rec, CommandResult(code=0, remote_exit_confirmed=True))
                        return {
                            'success': True,
                            'message': '已擦除 userdata 并重启，设备正在重新开机（首次开机需数分钟）',
                            **public_remote_execution(exec_rec),
                        }
                    time.sleep(3)
            exec_rec = reconcile_remote_execution(exec_rec)
            return {
                'success': False,
                'error': '擦除完成，但设备多次 reboot 请求后仍停留在 fastboot，请手动重启',
                **public_remote_execution(exec_rec),
            }
        except ApiError:
            raise
        except Exception as e:
            logger.error(f"[Device] Error factory-resetting device: {e}")
            return {'success': False, 'error': str(e)}
        finally:
            if created_ssh and ssh:
                self.ssh_manager.return_connection(ssh)

    def remount_device(
        self,
        device_id: str,
        ssh=None,
        claim: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """以 root 权限重新挂载指定设备。"""
        _require_safe_device_id(device_id)
        exec_rec = begin_remote_execution("device_remount", **_claim_binding(claim))
        config = self.config_manager.load_config()

        if ssh is None:
            ssh = self.ssh_manager.get_connection(config)
            if not ssh:
                return {'success': False, 'error': 'SSH连接失败'}
            created_ssh = True
        else:
            created_ssh = False

        unconfirmed = False

        def _track_result(cmd_result) -> None:
            nonlocal unconfirmed
            if _is_unconfirmed_result(cmd_result):
                unconfirmed = True

        try:
            run_adb = _make_ssh_adb_runner_for_adb_ops(
                self.ssh_manager, ssh, device_id, on_result=_track_result,
            )

            remount = root_and_remount(
                run_adb,
                device_id,
                root_timeout=15,
                remount_timeout=15,
            )
            if unconfirmed:
                exec_rec = reconcile_remote_execution(exec_rec)
                return {
                    'success': False,
                    'error': 'remount 远端退出未确认，设备锁已隔离',
                    'retain_lock': True,
                    **public_remote_execution(exec_rec),
                }
            exec_rec = observe_remote_execution(
                exec_rec,
                CommandResult(code=0 if remount.success else 1, remote_exit_confirmed=True),
            )
            remount_output = remount.remount_output

            # 检查 veritymode
            verity_result = self.ssh_manager.execute_command(
                ssh,
                f"adb -s {device_id} shell getprop ro.boot.veritymode",
                timeout=10
            )
            verity_mode = verity_result.stdout.strip()

            needs_reboot = remount.needs_reboot
            overlayfs_enabled = remount.overlayfs_enabled
            if overlayfs_enabled:
                verity_mode = 'disabled'  # 逻辑上设置为 disabled

            result = {
                'success': remount.success,
                'verity_mode': verity_mode,
                'needs_reboot': needs_reboot,
                'overlayfs_enabled': overlayfs_enabled,
                'output': remount_output[-500:] if remount_output else remount.root_output[-500:],
                **public_remote_execution(exec_rec),
            }

            if needs_reboot:
                result['warning'] = '设备需要重启才能使 remount 生效'
            elif overlayfs_enabled:
                result['info'] = '设备已启用 overlayfs，处于读写模式'

            return result

        except ApiError:
            raise
        except Exception as e:
            logger.error(f"[Device] Error remounting device: {e}")
            return {'success': False, 'error': str(e)}
        finally:
            if created_ssh and ssh:
                self.ssh_manager.return_connection(ssh)


# 全局设备管理器实例
device_manager = DeviceManager()
