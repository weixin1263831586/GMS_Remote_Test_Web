"""
SSH管理器 - 同步SSH操作
"""
import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager, contextmanager
from contextlib import suppress as contextlib_suppress
from typing import Any

import paramiko

from foundation.command_result import CommandResult
from foundation.config import get_ubuntu_user
from foundation.networking import split_host_port
from foundation.ssh import SSHD_INSTALL_GUIDE
from foundation.ssh_connection import acquire_ssh_async, open_ssh_connection
from foundation.ssh_executor import ssh_executor
from foundation.ssh_pool import SSHConnectionPool, SSHLease, close_ssh, connection_pool_key


logger = logging.getLogger(__name__)

# SFTP 性能优化常量
SFTP_TIMEOUT_SECONDS = 300
SFTP_WINDOW_SIZE = 2147483647
SFTP_REKEY_BYTES = pow(2, 40)  # 减少重新密钥协商频率
SFTP_REKEY_PACKETS = pow(2, 40)

# Windows SSHD 安装命令常量
SSHD_INSTALL_CMD = 'Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0'
SSHD_START_CMD = 'Start-Service sshd'
SSHD_ENABLE_CMD = 'Set-Service -Name sshd -StartupType \'Automatic\''

def _connection_target(host: str, port: int | str | None = None) -> tuple[str, int]:
    host, parsed_port = split_host_port(host.strip())
    selected_port = parsed_port if port is None or port == '' else int(port)
    if not host or not 1 <= selected_port <= 65535:
        raise ValueError('Invalid SSH host or port')
    return host, selected_port


def _connection_identity(config: dict) -> tuple[str, int, str]:
    host = config.get('host') or config.get('hostname') or config.get('ubuntu_host')
    host, port = _connection_target(str(host or ''), config.get('port'))
    username = str(config.get('username') or config.get('ubuntu_user') or get_ubuntu_user())
    return host, port, username


class SSHManager:
    """提供连接池、命令执行和超时控制的同步 SSH 管理器。"""

    def __init__(self, pool_size: int = 5):
        """初始化指定容量的连接池。"""
        self.pool = SSHConnectionPool(capacity=max(64, pool_size), per_target=pool_size)

    def _load_ssh_key(self, key_path: str) -> paramiko.PKey | None:
        """尝试按多种密钥类型加载 SSH 私钥。"""
        key_path = os.path.expanduser(key_path)
        key_error = None

        # paramiko 5.0 移除了 DSSKey；按可用性过滤，避免列表构造时
        # AttributeError 让所有密钥认证连接整体失败。
        key_classes = [
            key_class
            for key_class in (
                paramiko.RSAKey,
                paramiko.Ed25519Key,
                paramiko.ECDSAKey,
                getattr(paramiko, "DSSKey", None),
            )
            if key_class is not None
        ]
        for key_class in key_classes:
            try:
                key = key_class.from_private_key_file(key_path)
                logger.info(f"[SSH] Loaded {key_class.__name__} from {key_path}")
                return key
            except Exception as e:
                key_error = e
                continue

        logger.error(f"[SSH] Failed to load SSH key from {key_path}: {key_error}")
        return None

    def create_connection(
        self, config: dict, *, raise_on_error: bool = False
    ) -> paramiko.SSHClient | None:
        """根据配置创建 SSH 连接，失败时按需返回 None 或抛出异常。"""
        ssh = None
        try:
            host, port, username = _connection_identity(config)
            password = config.get('password') or config.get('ubuntu_pswd', '')
            timeout = int(config.get('connect_timeout') or config.get('timeout') or 10)

            pool_key = connection_pool_key(host, port, username, config)
            if config.get('use_key_auth', False):
                key_path = config.get('private_key_path', '~/.ssh/id_rsa')
                key = self._load_ssh_key(key_path)
                if key:
                    ssh = open_ssh_connection(
                        host,
                        port=port,
                        username=username,
                        pkey=key,
                        allow_agent=False,
                        look_for_keys=False,
                        timeout=timeout
                    )
                else:
                    try:
                        os.lstat(os.path.expanduser(key_path))
                    except FileNotFoundError:
                        if pool_key is not None:
                            raise paramiko.SSHException("Configured SSH private key changed while loading") from None
                    else:
                        raise paramiko.SSHException("Configured SSH private key could not be loaded")
                    pool_key = None
                    logger.warning(
                        "[SSH] Configured private key is unavailable; "
                        "trying SSH agent and default key files"
                    )
                    ssh = open_ssh_connection(
                        host,
                        port=port,
                        username=username,
                        timeout=timeout,
                        banner_timeout=timeout,
                        auth_timeout=timeout,
                        allow_agent=True,
                        look_for_keys=True,
                    )
            else:
                if not password:
                    logger.error("[SSH] No SSH password configured")
                    return None
                ssh = open_ssh_connection(
                    host,
                    port=port,
                    username=username,
                    password=password,
                    timeout=timeout,
                    banner_timeout=timeout,
                    auth_timeout=timeout
                )

            logger.info(f"[SSH] Connected to {host}")
            # 保存目标身份，防止跨主机复用连接。
            ssh._gms_pool_key = pool_key if pool_key == connection_pool_key(host, port, username, config) else None
            return ssh

        except Exception as e:
            if ssh is not None:
                with contextlib_suppress(Exception):
                    ssh.close()
            logger.error(f"[SSH] Connection error: {e}")
            if raise_on_error:
                raise
            return None

    @staticmethod
    def _healthy(ssh, probe_command):
        if not probe_command:
            transport = ssh.get_transport()
            return bool(transport and transport.is_active() and transport.is_authenticated())
        channel = None
        try:
            _stdin, stdout, _stderr = ssh.exec_command(probe_command, timeout=2)
            channel = stdout.channel
            channel.settimeout(2.0)
            deadline = time.monotonic() + 3.0
            while not channel.exit_status_ready():
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.05)
            return channel.recv_exit_status() == 0
        except Exception:
            return False
        finally:
            if channel is not None:
                with contextlib_suppress(Exception):
                    channel.close()

    def get_connection(self, config: dict) -> paramiko.SSHClient | None:
        """Check out one authorized, credential-versioned SSH lease."""
        try:
            config = dict(config)
            host, port, username = _connection_identity(config)
            key = connection_pool_key(host, port, username, config)
        except (TypeError, ValueError):
            logger.warning("[SSH] Invalid connection identity")
            return None
        probe = config.get("health_probe", "true")
        return self.pool.checkout(key, lambda: self.create_connection(config),
                                  lambda client: (self._healthy(client, probe)
                                                  and key == connection_pool_key(host, port, username, config)),
                                  target=(host, port, username))

    def connection_cache_key(self, config: dict) -> tuple | None:
        """Key cacheable SSH observations by the current credential and trust policy."""
        try:
            host, port, username = _connection_identity(config)
            return connection_pool_key(host, port, username, config)
        except (TypeError, ValueError):
            return None

    def start_pool(self):
        if self.pool.closed:
            self.pool = SSHConnectionPool(
                capacity=self.pool.capacity, per_target=self.pool.per_target, idle_seconds=self.pool.idle_seconds,
            )

    def return_connection(self, ssh: paramiko.SSHClient):
        if isinstance(ssh, SSHLease):
            object.__getattribute__(ssh, "_pool").release(ssh)
            return
        origin = getattr(ssh, "_gms_lease_pool", None)
        (origin if isinstance(origin, SSHConnectionPool) else self.pool).release(ssh)

    def execute_command(
        self,
        ssh: paramiko.SSHClient,
        command: str,
        timeout: int = 30,
        get_pty: bool = False
    ) -> CommandResult:
        """执行 SSH 命令，统一返回 :class:`CommandResult`。

        同步/异步执行统一委托给
        :class:`~foundation.ssh_executor.SSHExecutor` 唯一实现，
        彻底废除 ``(stdout, stderr, exit_code)`` 裸 tuple（位置错用曾造成
        真实功能 bug）。
        """
        return ssh_executor.run(ssh, command, timeout=timeout, get_pty=get_pty)

    def check_sshd_installed(self, ssh) -> tuple[bool, str]:
        """检查 Windows SSHD 是否已安装。"""
        try:
            result = self.execute_command(ssh, 'Get-Service sshd')
            if result.code == 0 and result.stdout.strip():
                return True, result.stdout.strip()
            return False, ''
        except Exception as e:
            logger.error(f"Error checking sshd: {e}")
            return False, ''

    def install_sshd(self, ssh, config: dict[str, Any]) -> dict[str, Any]:
        """在 Windows 主机安装并启动 SSHD。"""
        try:
            installed, status = self.check_sshd_installed(ssh)
            if installed:
                return {
                    'success': True,
                    'message': 'SSHD 已安装',
                    'status': status
                }

            install_result = self.execute_command(ssh, SSHD_INSTALL_CMD, timeout=180)

            if install_result.code == 0:
                # 启动 SSHD 服务并设置开机自启（合并命令以提高效率）
                combined_cmd = f'{SSHD_START_CMD}; {SSHD_ENABLE_CMD}'
                self.execute_command(ssh, combined_cmd, timeout=60)

                installed_verify, status_verify = self.check_sshd_installed(ssh)
                if installed_verify:
                    return {
                        'success': True,
                        'message': 'SSHD 安装成功并已启动',
                        'status': status_verify
                    }
                return {
                    'success': False,
                    'error': 'SSHD 安装命令已执行，但服务未进入可查询状态',
                    'status': status_verify,
                }
            else:
                error_msg = install_result.stderr or install_result.stdout

                if 'Access denied' in error_msg or '管理员' in error_msg or 'administrator' in error_msg.lower():
                    error_msg = '需要管理员权限。请确保 Windows 上的 SSH 服务以管理员权限运行，或手动执行以下命令：\n\n' + SSHD_INSTALL_CMD

                return {
                    'success': False,
                    'error': f'安装失败: {error_msg}',
                    'install_guide': SSHD_INSTALL_GUIDE
                }

        except Exception as e:
            logger.error(f"Error installing sshd: {e}")
            return {
                'success': False,
                'error': str(e),
                'install_guide': SSHD_INSTALL_GUIDE
            }

    @contextmanager
    def connection(self, config: dict):
        """获取 SSH 连接，并在退出时归还连接池。"""
        ssh = self.get_connection(config)
        if not ssh:
            raise RuntimeError("Failed to get SSH connection")

        try:
            yield ssh
        except BaseException:
            close_ssh(ssh)
            raise
        else:
            self.return_connection(ssh)

    @contextmanager
    def optional_connection(self, config: dict):
        """允许连接为空，并在退出时归还有效连接。"""
        ssh = self.get_connection(config)
        try:
            yield ssh
        except BaseException:
            close_ssh(ssh)
            raise
        else:
            if ssh is not None:
                self.return_connection(ssh)

    @asynccontextmanager
    async def async_optional_connection(self, config: dict):
        """None-safe connection context without blocking the event loop."""
        ssh = await acquire_ssh_async(self.get_connection, config)
        try:
            yield ssh
        except BaseException:
            if ssh is not None:
                await asyncio.to_thread(close_ssh, ssh)
            raise
        else:
            if ssh is not None:
                await asyncio.to_thread(self.return_connection, ssh)

    def optimize_sftp_performance(self, sftp):
        """配置 SFTP 超时、窗口和重新密钥阈值。"""
        sftp.get_channel().settimeout(SFTP_TIMEOUT_SECONDS)
        sftp.get_channel().transport.window_size = SFTP_WINDOW_SIZE
        sftp.get_channel().transport.packetizer.REKEY_BYTES = SFTP_REKEY_BYTES
        sftp.get_channel().transport.packetizer.REKEY_PACKETS = SFTP_REKEY_PACKETS


ssh_manager = SSHManager()


class SSHAsyncManager:
    """Async facade over the same exclusive connection leases."""

    def __init__(self, manager=None):
        self.manager = manager if manager is not None else ssh_manager

    async def execute_command_simple(
        self, host: str, username: str, password: str, command: str,
        timeout: int = 30,
    ) -> CommandResult:
        config = {
            "host": host, "username": username, "password": password,
            "connect_timeout": timeout,
            "authorization_scope": "machine:windows-source",
            "health_probe": None,
        }
        async with self.manager.async_optional_connection(config) as ssh:
            if ssh is None:
                return CommandResult(code=-1, stderr="SSH connection failed")
            return await ssh_executor.run_async(ssh, command, timeout=timeout)


ssh_async_manager = SSHAsyncManager()
