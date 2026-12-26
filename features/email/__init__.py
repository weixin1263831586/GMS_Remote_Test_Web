"""通用邮件发送 feature。

提供 ``POST /api/email/send``、``GET/POST /api/email/smtp``、
``POST /api/email/smtp/test`` 与 ``GET /api/email/outbox``。
"""
from __future__ import annotations

from . import api
from .api import (
    MAX_BODY_CHARS,
    MAX_SUBJECT_CHARS,
    configure_attachment_resolver,
    configure_manager_provider,
    enforce_send_rate_limit,
)
from .config import (
    build_smtp_payload,
    mask_smtp_config,
    resolve_email_config,
    save_owner_smtp_config,
)
from .service import EMAIL_CHANNELS, normalize_email_addresses, probe_smtp_config, send_email


__all__ = [
    "EMAIL_CHANNELS",
    "MAX_BODY_CHARS",
    "MAX_SUBJECT_CHARS",
    "api",
    "build_smtp_payload",
    "configure_attachment_resolver",
    "configure_manager_provider",
    "enforce_send_rate_limit",
    "mask_smtp_config",
    "normalize_email_addresses",
    "probe_smtp_config",
    "resolve_email_config",
    "save_owner_smtp_config",
    "send_email",
]
