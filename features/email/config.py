"""SMTP 配置解析、构建与密码读取（单一事实源）。

``load_global_smtp_config`` / ``resolve_email_config`` 的合并规则是全仓唯一
事实来源：

1. 全局默认配置写入顶层 ``smtp`` 块，读取时兼容旧部署遗留的全局
   ``redmine_dashboard.email``（只读回退，顶层 ``smtp`` 优先）；
2. owner 传入 ``manager`` 时，按非空字段叠加 owner 运行时保存的
   规范顶层 ``smtp`` 块（兼容旧部署遗留的 ``redmine_dashboard.email``
   只读回退）；
3. 全局 ``enabled=False`` 不可被 owner 覆盖重新开启。
"""

from __future__ import annotations

import logging
from typing import Any


logger = logging.getLogger(__name__)

SECRET_MASK = "***"


def _merge_non_empty(target: dict[str, Any], source: dict[str, Any]) -> None:
    """非空字段才参与合并：空串/缺省的覆盖层不遮挡下层配置。"""
    for key, value in (source or {}).items():
        if isinstance(value, str) and not value.strip():
            continue
        if value is None:
            continue
        target[key] = value


def load_global_smtp_config() -> dict[str, Any]:
    """读取全局 SMTP 配置：兼容旧 ``redmine_dashboard.email`` 回退，顶层 ``smtp`` 优先。"""
    from foundation.config import config_manager

    merged: dict[str, Any] = {}
    try:
        global_config = config_manager.load_config() or {}
    except Exception:
        global_config = {}
    legacy_global = (global_config.get("redmine_dashboard") or {}).get("email") or {}
    _merge_non_empty(merged, legacy_global)
    _merge_non_empty(merged, global_config.get("smtp") or {})
    return merged


def resolve_email_config(manager: Any = None) -> dict[str, Any]:
    """解析生效的 SMTP 配置，无需每个 owner 重复配置账号。

    合并顺序（低 → 高，均为非空字段覆盖）：

    1. 全局遗留 ``redmine_dashboard.email``（只读迁移兜底）；
    2. 全局规范 ``smtp`` 块；
    3. owner 运行时遗留 ``redmine_dashboard.email``（只读迁移兜底）；
    4. owner 运行时规范顶层 ``smtp`` 块。

    owner 的静态默认值不属于覆盖层。全局关闭邮件时，owner 不能重新开启。
    """
    merged = load_global_smtp_config()
    globally_disabled = merged.get("enabled") is False
    if manager is not None:
        try:
            owner_config = manager.get_runtime_config() or {}
        except Exception:
            owner_config = {}
        _merge_non_empty(
            merged, (owner_config.get("redmine_dashboard") or {}).get("email") or {}
        )
        _merge_non_empty(merged, owner_config.get("smtp") or {})
    if globally_disabled:
        merged["enabled"] = False
    return merged


def build_smtp_payload(
    existing: dict[str, Any] | None,
    *,
    smtp_host: str | None = None,
    smtp_port: int | None = None,
    username: str | None = None,
    from_addr: str | None = None,
    sender_name: str | None = None,
    password: str | None = None,
    use_ssl: bool | None = None,
    enabled: bool | None = None,
) -> dict[str, Any]:
    """构建规范化的 SMTP 配置字典：统一端口校验、SSL/TLS 语义与密码加密。

    ``password`` 为 ``"***"`` 或空串时保留已存密文；明文 ``password`` 字段
    永远不会保留在返回字典中。
    """
    from foundation.security.secrets import encrypt_secret

    email = dict(existing or {})
    if smtp_host is not None:
        email["smtp_host"] = str(smtp_host or "").strip()
    if smtp_port is not None:
        try:
            port = int(smtp_port)
        except (TypeError, ValueError) as exc:
            raise ValueError("smtp_port 必须是整数") from exc
        if not (1 <= port <= 65535):
            raise ValueError("smtp_port 必须在 1 到 65535 之间")
        email["smtp_port"] = port
    if username is not None:
        email["username"] = str(username or "").strip()
    if from_addr is not None:
        clean_from = str(from_addr or "").strip()
        email["from_addr"] = clean_from or str(email.get("username") or "").strip()
    if sender_name is not None:
        email["sender_name"] = " ".join(str(sender_name or "").split())

    if use_ssl is not None:
        if use_ssl:
            email["use_ssl"] = True
            email.pop("use_tls", None)
        else:
            email["use_ssl"] = False
            email["use_tls"] = True

    if enabled is not None:
        email["enabled"] = bool(enabled)

    if password is not None:
        new_pass = str(password or "").strip()
        if new_pass and new_pass != SECRET_MASK:
            email["encrypted_password"] = encrypt_secret(new_pass)

    # 兼容迁移：若历史配置里只有明文 password，在保存路径上转为密文后清除明文。
    if email.get("password") and not email.get("encrypted_password"):
        email["encrypted_password"] = encrypt_secret(str(email["password"]))
    email.pop("password", None)
    return email


def save_owner_smtp_config(manager: Any, email: dict[str, Any]) -> bool:
    """将 owner 级规范 SMTP 配置写入顶层 ``smtp`` 键（由 email feature 统一持有写权）。"""
    return bool(manager.update_runtime_config({"smtp": email}))


def has_usable_password(email_cfg: dict[str, Any]) -> bool:
    """判断配置中是否存在已加密凭据（与 email_password 读取语义严格一致）。"""
    return bool(str((email_cfg or {}).get("encrypted_password") or "").strip())


def mask_smtp_config(
    email_cfg: dict[str, Any] | None,
    *,
    include_empty_password: bool = False,
) -> dict[str, Any]:
    """返回对外安全的 SMTP 配置视图：移除密文与明文字段，已配置密码以 ``\"***\"`` 掩码。"""
    source = email_cfg if isinstance(email_cfg, dict) else {}
    public_email = {
        key: value
        for key, value in source.items()
        if key not in {"password", "encrypted_password"}
    }
    has_secret = bool(source.get("password") or source.get("encrypted_password"))
    if has_secret:
        public_email["password"] = SECRET_MASK
    elif include_empty_password:
        public_email["password"] = ""
    return public_email


def email_password(email_cfg: dict[str, Any]) -> str:
    """SMTP 密码仅从加密字段解密读取。"""
    encrypted = str(email_cfg.get("encrypted_password") or "").strip()
    if not encrypted:
        return ""
    try:
        from foundation.security.secrets import decrypt_secret

        return decrypt_secret(encrypted).strip()
    except Exception:
        return ""
