"""SMTP 配置解析：全局默认 + 兼容兜底 + owner 覆盖，与密码读取。

``resolve_email_config`` 的合并规则是单一事实来源：automation/ops/redmine
等链路不传 manager 时自动回落全局 ``smtp`` 块，owner 传入 manager 时按
非空字段覆盖（ADR 记录见 test_email_config_resolution.py 的合并矩阵）。
"""

from __future__ import annotations

import logging
from typing import Any


logger = logging.getLogger(__name__)


def _merge_non_empty(target: dict[str, Any], source: dict[str, Any]) -> None:
    """非空字段才参与合并：空串/缺省的覆盖层不遮挡下层配置。"""
    for key, value in (source or {}).items():
        if isinstance(value, str) and not value.strip():
            continue
        if value is None:
            continue
        target[key] = value


def resolve_email_config(manager: Any = None) -> dict[str, Any]:
    """解析生效的 SMTP 配置，无需每个 owner 重复配置账号。

    合并顺序（低 → 高，均为非空字段覆盖）：

    1. 全局默认 ``smtp`` 块；
    2. owner 运行时显式保存的 ``redmine_dashboard.email``。

    owner 的静态默认值不属于覆盖层。全局关闭邮件时，owner 不能重新开启。
    """
    from foundation.config import config_manager

    merged: dict[str, Any] = {}
    try:
        global_config = config_manager.load_config()
    except Exception:
        global_config = {}
    _merge_non_empty(merged, global_config.get("smtp") or {})
    globally_disabled = merged.get("enabled") is False
    if manager is not None:
        try:
            owner_config = manager.get_runtime_config() or {}
        except Exception:
            owner_config = {}
        _merge_non_empty(
            merged, (owner_config.get("redmine_dashboard") or {}).get("email") or {}
        )
    if globally_disabled:
        merged["enabled"] = False
    return merged


def email_password(email_cfg: dict[str, Any]) -> str:
    """SMTP 密码仅从加密字段解密读取。"""
    encrypted = str(email_cfg.get("encrypted_password") or "").strip()
    if not encrypted:
        return ""
    try:
        from foundation.secrets import decrypt_secret

        return decrypt_secret(encrypted).strip()
    except Exception:
        return ""
