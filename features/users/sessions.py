#!/usr/bin/env python3
"""
客户端管理模块
处理客户端IP检测、用户识别等功能
"""

import logging
from typing import Any

import paramiko

from foundation.security.secrets import decrypt_secret
from foundation.ssh_runtime.connection import open_ssh_connection
from foundation.tradefed.common_utils import CommonUtils
from foundation.web.error_model import record_internal_error


logger = logging.getLogger(__name__)


class ClientManager:
    """客户端管理器"""

    SSH_TIMEOUT = 3
    SSH_AUTH_TIMEOUT = 3

    def __init__(self):
        self.config_manager = None
        self.client_hosts: dict[str, str] = {}  # {client_ip: username}
        self.ssh_credentials: list = []

    def load_client_info(self) -> dict[str, Any]:
        """加载客户端信息"""
        config = self.config_manager.load_config()
        self.client_hosts = config.get('client_hosts', {})
        self.ssh_credentials = config.get('client_ssh_credentials', [])
        return config

    def _save_client_runtime(self, client_ip: str) -> bool:
        """保存客户端运行时配置"""
        return self.config_manager.save_client_host(client_ip, self.client_hosts[client_ip])

    def _ssh_whoami(self, client_ip: str, username: str, password: str) -> str:
        """Connect via SSH, run whoami, return username. Raises on failure."""
        ssh = open_ssh_connection(
            client_ip,
            username=username,
            password=password,
            timeout=self.SSH_TIMEOUT,
            banner_timeout=self.SSH_TIMEOUT,
            auth_timeout=self.SSH_AUTH_TIMEOUT,
        )
        try:
            # 统一执行层：whoami 探测走 SSHExecutor，禁止裸 exec_command
            # （stdout/stderr 双流 drain 由执行器保证，无窗口互锁风险）。
            from foundation.ssh_runtime.executor import ssh_executor

            raw = ssh_executor.run(ssh, "whoami", timeout=10).stdout
            return raw.strip().split("\\")[-1]
        finally:
            ssh.close()

    def detect_username(
        self,
        client_ip: str,
        username: str | None = None,
        password: str | None = None
    ) -> tuple[bool, str, str | None]:
        """
        自动检测客户端用户名

        返回: (success, username, error_message)
        """
        config = self.load_client_info()

        # 手动SSH凭据
        if username and password:
            try:
                detected_username = self._ssh_whoami(client_ip, username, password)

                self.client_hosts[client_ip] = detected_username

                self._save_client_runtime(client_ip)

                return True, detected_username, None
            except Exception as e:
                error_msg = str(e)
                # 主机密钥不匹配（客户端重装系统/更换 SSH 服务端）不是密码
                # 错误，单独归类，避免登录层把它吞成「用户名或密码错误」。
                lowered = error_msg.lower()
                if (
                    isinstance(e, paramiko.BadHostKeyException)
                    or 'known_hosts' in lowered
                    or 'host key' in lowered
                ):
                    return False, '', (
                        '客户端 SSH 主机密钥校验失败：客户端可能重装过系统或更换了'
                        ' SSH 服务端，请管理员核对客户端主机密钥指纹并更新'
                        ' known_hosts 信任记录'
                    )
                if 'banner' in error_msg.lower() or 'timeout' in error_msg.lower():
                    return False, '', f'SSH 连接超时：请检查 {client_ip} 是否开启 SSH 服务，或网络是否通畅'
                elif 'authentication' in error_msg.lower() or 'password' in error_msg.lower():
                    return False, '', 'SSH 认证失败：请检查用户名和密码是否正确'
                elif 'connection refused' in error_msg.lower():
                    return False, '', f'SSH 连接被拒绝：{client_ip} 未开启 SSH 服务（端口 22）'
                # 未分类 SSH 异常的原文可能内嵌主机/路径细节，不外显；
                # 原文带 exc_info 进日志，客户端拿统一文案凭 request_id 回查。
                message = record_internal_error(
                    logger,
                    "SSH 登录校验",
                    "SSH credential check failed",
                    context={"client_ip": client_ip},
                )
                return False, '', message

        if client_ip in self.client_hosts:
            detected_username = self.client_hosts[client_ip]
            return True, detected_username, None

        for cred in self.ssh_credentials:
            if not isinstance(cred, dict):
                continue
            cred_user = str(cred.get('username') or '').strip()
            cred_password = self._resolve_cred_password(cred)
            if not cred_user or not cred_password:
                continue
            try:
                detected_username = self._ssh_whoami(client_ip, cred_user, cred_password)

                self.client_hosts[client_ip] = detected_username

                self._save_client_runtime(client_ip)

                return True, detected_username, None
            except Exception as exc:
                # 身份探测失败只影响该凭据候选，逐条留 debug 痕迹：
                # 静默会让"客户端一直识别成 unknown"无从排查。
                logger.debug(
                    "ssh whoami probe failed for client %s with stored credential %s",
                    client_ip, cred_user, exc_info=exc,
                )
                continue

        # 如果客户端 IP 与 local_server 中的 IP 匹配，通过 SSH 获取真实登录用户
        local_server = config.get('local_server', '')
        if '@' in local_server:
            local_ip = CommonUtils.extract_ip_from_host(local_server)
            if client_ip == local_ip:
                for cred in self.ssh_credentials:
                    if not isinstance(cred, dict):
                        continue
                    cred_user = str(cred.get('username') or '').strip()
                    cred_password = self._resolve_cred_password(cred)
                    if not cred_user or not cred_password:
                        continue
                    try:
                        real_username = self._ssh_whoami(client_ip, cred_user, cred_password)
                        return True, real_username, None
                    except Exception as exc:
                        logger.debug(
                            "ssh whoami probe (local server) failed for client %s "
                            "with stored credential %s",
                            client_ip, cred_user, exc_info=exc,
                        )
                        continue

        # 客户端用户名不使用 ubuntu_user 默认值。
        # ubuntu_user 只用于服务器端操作，不应该用于客户端身份识别
        return False, '', '无法自动检测用户名'

    @staticmethod
    def _resolve_cred_password(cred: dict[str, Any]) -> str:
        encrypted = cred.get('encrypted_password')
        if encrypted:
            try:
                return decrypt_secret(str(encrypted)) or ''
            except RuntimeError:
                return ''
        return str(cred.get('password') or '')

    def get_client_id(self, client_ip: str, username: str = 'unknown') -> str:
        """获取客户端ID"""
        return f"{username}@{client_ip}"


client_manager = ClientManager()
