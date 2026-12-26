"""Source-side firmware flash dispatcher for USB/IP-owned devices.

架构结论（实机修正版）：USB/IP detach 后设备回到 Windows 源主机，
不会出现在 Controller 本机 ADB——因此烧写必须下发到 Windows 源端执行。

Windows 端无 CLI 烧写工具（RKDevTool 仅 GUI），且 SSH 会话启动的 GUI
进程没有可见窗口（session 隔离，实测 MainWindowHandle=0），无法从
Controller 直接自动化。因此采用「文件队列式 Source Agent」：

    Controller (Linux)                    Windows 源主机
    ---------------                       --------------
    1. SFTP 上传固件到        ------->    scripts/execution/windows_source_agent.py
       C:\\gms-flash\\<task>\\            （桌面会话常驻，计划任务 /IT
    2. 投递 <task>.json 任务               自启动，可操作 RKDevTool GUI）
    3. 轮询 <task>.result.json  <------    RKDevTool GUI 自动化烧写
    4. 校验结果                           轮询自身按天滚动日志判定成败

超时/失败不降级重试，由上层决定设备是否进入隔离状态。

See docs/architecture/adr/0005-usbip-firmware-ownership.md.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from foundation.net.networking import parse_host_address, split_host_port
from foundation.net.remote_execution import (
    begin_remote_execution,
    observe_remote_execution,
    public_remote_execution,
    reconcile_remote_execution,
    remote_confirmation,
)
from foundation.proc.command_result import CommandResult
from foundation.ssh_runtime.connection import open_bulk_sftp_channel, open_sftp_channel, open_ssh_connection
from foundation.ssh_runtime.pool import close_ssh
from foundation.task_runtime.tasks import run_owned_thread

from . import runtime


logger = logging.getLogger(__name__)

# 队列目录跟随 SSH 登录用户（%USERPROFILE%\gms-flash-queue），
# 与 Agent 端 Path.home() 推导一致。
WINDOWS_FIRMWARE_DIR = r"C:\gms-flash"
RESULT_POLL_INTERVAL_SECONDS = 10.0
RESULT_TIMEOUT_SECONDS = 5400
# device 串号会拼进 task_id、SSH 用户名会拼进队列目录，两者都会被
# wait_result 的 `type "..."` cmd.exe 命令插值：只放行无 cmd 元字符的
# 字符集，杜绝引号/>& 逃逸。
_SOURCE_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


def windows_queue_dir(device_host: str) -> str:
    """Return the Windows flash queue dir for the SSH login user.

    Agent 用 Path.home()/gms-flash-queue（%USERPROFILE%），SSH 登录用户
    与运行 Agent 的桌面账户一致时，等价于 C:\\Users\\<user>\\gms-flash-queue。
    Fail closed：SSH 地址必须携带显式用户名（user@host），否则拒绝猜测——
    硬编码个人账户目录会让烧写任务投递到错误的主目录。
    """
    username = str(device_host or "").split("@", 1)[0].strip()
    if not username or "@" not in str(device_host or ""):
        raise SourceFlashError(
            "Windows 源主机地址必须为 user@host 格式以定位烧写队列目录"
            f"（当前: {device_host!r}）",
            status_code=409, stage="SSH",
        )
    # username 与 device 走同一字符集白名单：它会拼进 result_path 并被
    # wait_result 的 `type "..."` cmd.exe 命令插值，元字符即命令注入。
    if not _SOURCE_DEVICE_ID_RE.fullmatch(username) or username in {".", ".."} or ":" in username:
        raise SourceFlashError(
            f"invalid source host username: {username!r}",
            status_code=422, stage="SSH",
        )
    return rf"C:\Users\{username}\gms-flash-queue"


class SourceFlashError(RuntimeError):
    """Raised when a source-side flash step fails.

    默认 502：烧写失败属源主机 / Source Agent / SSH 基础设施故障；
    客户端输入问题（如非法设备号）必须显式传 4xx。
    """

    def __init__(self, message: str, *, status_code: int = 502,
                 stage: str = "", retain_device_lock: bool = False,
                 execution_id: str = "", remote_confirmation: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.stage = stage
        self.retain_device_lock = retain_device_lock
        self.execution_id = execution_id
        self.remote_confirmation = remote_confirmation


@dataclass
class SourceFlashReport:
    device: str
    success: bool
    stage: str
    status: str = ""
    log_tail: str = ""
    error: str = ""
    elapsed_seconds: float = 0.0
    execution_id: str = ""
    remote_confirmation: str = ""


def open_windows_ssh(device_host: str):
    """Open an SSH session to the Windows source host using stored creds."""
    host = str(device_host or "").strip()
    username, hostname = parse_host_address(host)
    hostname, port = split_host_port(hostname)
    config = runtime.config_manager.load_config()
    # 凭据查找走 config_manager（foundation 层，避免跨 feature import）。
    password = (
        runtime.config_manager.find_device_host_password(host)
        or config.get("device_pswd", "")
    )
    if not password:
        raise SourceFlashError(
            f"未找到 Windows 源主机 {host} 的 SSH 凭据",
            status_code=409, stage="SSH",
        )
    try:
        client = open_ssh_connection(
            hostname, port=port, username=username or "", password=password, timeout=15,
        )
    except Exception as exc:
        raise SourceFlashError(
            f"SSH 连接 Windows 源主机 {host} 失败: {exc}",
            status_code=502, stage="SSH",
        ) from exc
    return client


def windows_exec(ssh, command: str, timeout: int = 30) -> tuple[str, int]:
    """Execute a Windows source-host command through the unified executor.

    统一收口到 :mod:`foundation.ssh_runtime.executor`：stdout/stderr 并发 drain，
    杜绝历史裸 ``exec_command`` 先读 stdout 再读 stderr 在大输出时的
    channel 窗口互锁死锁。
    """
    from foundation.ssh_runtime.executor import ssh_executor

    result = ssh_executor.run(ssh, command, timeout=timeout)
    output = (result.stdout + ("\n" + result.stderr if result.stderr else "")).strip()
    return output, result.code


def sftp_mkdir_chain(sftp, remote_dir: str) -> None:
    probe = ""
    for part in remote_dir.split("\\"):
        if not part:
            probe += "\\"
            continue
        probe = probe + part + "\\"
        try:
            sftp.stat(probe)
        except FileNotFoundError:
            sftp.mkdir(probe)


def sftp_upload(ssh, local_path: str, remote_path: str,
                remote_dir: str) -> None:
    from foundation.transfer import upload_via_sftp_pipelined

    sftp = open_bulk_sftp_channel(ssh)
    try:
        sftp_mkdir_chain(sftp, remote_dir)
    finally:
        sftp.close()
    # Remote target uses Windows backslash paths, so use pipelined SFTP directly.
    upload_via_sftp_pipelined(ssh, local_path, remote_path)


def enqueue_task(ssh, queue_dir: str, task_id: str, firmware: str,
                 device: str = "") -> None:
    sftp = open_sftp_channel(ssh)
    try:
        try:
            sftp.stat(queue_dir)
        except FileNotFoundError:
            sftp.mkdir(queue_dir)
        # 任务必须携带目标设备：Agent 端用 adb -s <device> reboot loader，
        # 多设备在线时才能烧对目标。
        task_spec = {"firmware": firmware, "device": device}
        target = f"{queue_dir}\\{task_id}.json"
        temporary = target + ".tmp"
        # The Agent scans only .json; never expose a partially written job.
        with sftp.open(temporary, "w") as f:
            f.write(json.dumps(task_spec, ensure_ascii=False))
        sftp.rename(temporary, target)
    finally:
        sftp.close()


def wait_result(ssh, queue_dir: str, task_id: str, keepalive=None) -> dict:
    result_path = f"{queue_dir}\\{task_id}.result.json"
    deadline = time.time() + RESULT_TIMEOUT_SECONDS
    while time.time() < deadline:
        time.sleep(RESULT_POLL_INTERVAL_SECONDS)
        if keepalive is not None:
            with contextlib.suppress(Exception):
                keepalive()
        out, code = windows_exec(
            ssh, f'type "{result_path}" 2>nul', timeout=15,
        )
        if code == 0 and out.strip():
            try:
                return json.loads(out)
            except json.JSONDecodeError:
                logger.warning(
                    "Source Agent result not valid JSON yet: %s", out[:120],
                )
                continue
    raise SourceFlashError(
        f"Source Agent 烧写超时（{RESULT_TIMEOUT_SECONDS}s）",
        stage="FLASHING",
        retain_device_lock=True,
    )


def _sync_flash_flow(
    *,
    device: str,
    device_host: str,
    firmware_path: str,
    loop: asyncio.AbstractEventLoop,
    on_log,
    authorize: Callable[[], None],
    keepalive=None,
    claim_id: str = "",
    claim_generation: int | None = None,
    task_id: str = "",
    task_generation: int | None = None,
    source_id: str = "",
) -> SourceFlashReport:
    started = time.time()

    if not _SOURCE_DEVICE_ID_RE.fullmatch(device or "") or device in {".", ".."}:
        raise SourceFlashError(
            f"invalid source device id: {device!r}",
            status_code=422, stage="FLASHING")

    def log(message: str) -> None:
        if on_log is not None:
            asyncio.run_coroutine_threadsafe(on_log(message), loop)

    ssh = open_windows_ssh(device_host)
    try:
        safe_device = device.replace(":", "_")
        generated_task_id = f"flash-{safe_device}-{uuid.uuid4().hex}"
        remote_dir = f"{WINDOWS_FIRMWARE_DIR}\\{generated_task_id}"
        remote_firmware = f"{remote_dir}\\{os.path.basename(firmware_path)}"
        queue_dir = windows_queue_dir(device_host)

        log(f"上传固件到 Windows 源主机: {remote_firmware}")
        sftp_upload(ssh, firmware_path, remote_firmware, remote_dir)

        log(f"投递烧写任务 {generated_task_id} 到 Source Agent（目标设备 {device}）")
        # Upload may take longer than a lease: authorize at the actual queue boundary.
        authorize()
        burn_execution = begin_remote_execution(
            "source_flash",
            claim_id=claim_id,
            claim_generation=claim_generation,
            task_id=task_id or generated_task_id,
            task_generation=task_generation,
            source_id=source_id,
        )
        try:
            enqueue_task(ssh, queue_dir, generated_task_id, remote_firmware, device=device)
            result = wait_result(ssh, queue_dir, generated_task_id, keepalive=keepalive)
        except Exception as exc:
            burn_execution = reconcile_remote_execution(burn_execution)
            exec_fields = public_remote_execution(burn_execution)
            # Once publication is attempted, even an SSH failure can mean
            # the Agent has accepted the job. Never infer a remote stop.
            raise SourceFlashError(
                "Source Agent execution outcome is unconfirmed",
                stage="FLASHING",
                retain_device_lock=True,
                execution_id=str(exec_fields["execution_id"]),
                remote_confirmation=str(exec_fields["remote_confirmation"]),
            ) from exc
        if not isinstance(result, dict) or result.get("status") not in {"SUCCESS", "FAILED", "TIMEOUT"}:
            burn_execution = reconcile_remote_execution(burn_execution)
            exec_fields = public_remote_execution(burn_execution)
            raise SourceFlashError(
                "Source Agent returned no valid terminal result",
                stage="FLASHING",
                retain_device_lock=True,
                execution_id=str(exec_fields["execution_id"]),
                remote_confirmation=str(exec_fields["remote_confirmation"]),
            )
        agent_status = str(result.get("status") or "")
        if agent_status == "TIMEOUT":
            burn_execution = observe_remote_execution(
                burn_execution,
                CommandResult(code=-1, timed_out=True, remote_exit_confirmed=False),
            )
        else:
            burn_execution = observe_remote_execution(
                burn_execution,
                CommandResult(code=0 if agent_status == "SUCCESS" else 1, remote_exit_confirmed=True),
            )
        conf_state = remote_confirmation(burn_execution)
        report = SourceFlashReport(
            device=device,
            success=agent_status == "SUCCESS",
            stage="SUCCEEDED" if agent_status == "SUCCESS" else "FLASHING",
            status=agent_status,
            log_tail=str(result.get("log_tail") or "")[-1500:],
            error=str(result.get("error") or ""),
            elapsed_seconds=time.time() - started,
            execution_id=burn_execution.execution_id,
            remote_confirmation=conf_state,
        )
        if not report.success:
            raise SourceFlashError(
                f"Source Agent 烧写失败（{report.status}）: "
                f"{report.error or report.log_tail[-300:]}",
                stage="FLASHING",
                retain_device_lock=conf_state == "unconfirmed" or bool(report.error),
                execution_id=burn_execution.execution_id,
                remote_confirmation=conf_state,
            )
        log("源端烧写完成，等待 Controller 重新导出 USB/IP")
        return report
    finally:
        close_ssh(ssh)


async def run_source_flash(
    *,
    device: str,
    device_host: str,
    firmware_path: str,
    authorize: Callable[[], None],
    on_log=None,
    keepalive=None,
    claim_id: str = "",
    claim_generation: int | None = None,
    task_id: str = "",
    task_generation: int | None = None,
    source_id: str = "",
) -> SourceFlashReport:
    """Dispatch a complete-firmware flash to the Windows source agent.

    ``device_host`` is the Windows source host in ``user@host`` form
    (e.g. ``gms@192.0.2.10``).
    ``firmware_path`` is the firmware already present on the Controller
    (Linux) filesystem; it is SFTP-uploaded to the source host first.
    ``keepalive`` is an optional no-argument callback invoked during the
    result polling loop so callers can refresh long-held locks.
    """
    loop = asyncio.get_running_loop()
    return await run_owned_thread(
        _sync_flash_flow,
        device=device,
        device_host=device_host,
        firmware_path=firmware_path,
        loop=loop,
        on_log=on_log,
        authorize=authorize,
        keepalive=keepalive,
        claim_id=claim_id,
        claim_generation=claim_generation,
        task_id=task_id,
        task_generation=task_generation,
        source_id=source_id,
    )
