"""SMTP 传输层：一次连接、认证、发送，以及错误到策划文案的映射。

``smtplib`` 只在本模块导入（测试通过
``patch("features.email.transport.smtplib...")`` 打桩）。所有错误都映射为
``{"sent": False, "mode": "smtp", "error": <面向用户的中文文案>}``，
不向调用方泄露 SMTP 异常原文（服务端日志里才有细节）。
"""

from __future__ import annotations

import logging
import smtplib
import time
from dataclasses import dataclass, field
from email.message import Message
from typing import Any


logger = logging.getLogger(__name__)


@dataclass
class SmtpSettings:
    """管线校验后的连接参数（163 企业邮对齐规则已在管线阶段应用）。"""

    host: str
    port: int = 465
    from_addr: str = ""
    username: str = ""
    password: str = ""
    use_ssl: bool = True
    use_tls: bool = False
    timeout: int = 10
    extra: dict[str, Any] = field(default_factory=dict)


def _is_transient_smtp_error(exc: Exception) -> bool:
    """判定是否为可重试的瞬态网络/4xx 错误（认证错误与 5xx 永不重试）。"""
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return False
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        return True
    if isinstance(exc, smtplib.SMTPResponseException):
        return 400 <= getattr(exc, "smtp_code", 0) < 500
    return isinstance(exc, OSError)


def _map_smtp_error(exc: Exception, *, action: str) -> str:
    """将底层 SMTP/网络异常映射为脱敏的面向用户中文文案。"""
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        logger.warning("smtp %s authentication failed: %s", action, exc)
        return "SMTP认证失败，请在设置中填写企业邮箱SMTP授权码/密码，发件人需与账号一致"
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        logger.warning("smtp %s server disconnected: %s", action, exc)
        return "SMTP连接被服务器关闭，请检查企业邮箱SMTP授权码/密码、账号是否开启SMTP服务，发件人需与账号一致"
    logger.error("smtp %s failed: %s", action, exc, exc_info=True)
    return "邮件发送失败: SMTP/网络错误（详见服务端日志）"


def _connect_and_authenticate(settings: SmtpSettings):
    """建立 SMTP 连接并按配置执行 STARTTLS 与登录认证。"""
    if settings.use_ssl:
        client = smtplib.SMTP_SSL(
            settings.host, settings.port, timeout=settings.timeout
        )
    else:
        client = smtplib.SMTP(
            settings.host, settings.port, timeout=settings.timeout
        )
    return client


def smtp_probe(settings: SmtpSettings) -> dict[str, Any]:
    """探测 SMTP 连通性与登录认证（ehlo/login/noop），不发送真实邮件；绝不抛异常。"""
    try:
        with _connect_and_authenticate(settings) as smtp:
            if not settings.use_ssl and settings.use_tls:
                smtp.starttls()
            smtp.ehlo()
            if settings.username and settings.password:
                smtp.login(settings.username, settings.password)
            smtp.noop()
    except (smtplib.SMTPException, OSError) as exc:
        return {
            "ok": False,
            "mode": "smtp",
            "error": _map_smtp_error(exc, action="probe"),
        }
    return {"ok": True, "mode": "smtp", "error": None}


def smtp_deliver(
    settings: SmtpSettings,
    message: Message,
    recipients: list[str],
    *,
    max_retries: int = 0,
    retry_backoff_seconds: float = 0.5,
) -> dict[str, Any]:
    """Send one assembled message with optional bounded transient retries; never raises.

    SMTPAuthenticationError / SMTPServerDisconnected 的中文提示沿用历史
    send_email 文案（163 授权码等高频故障）。服务器原文只进日志。
    """
    attempts = max(0, int(max_retries)) + 1
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            with _connect_and_authenticate(settings) as smtp:
                if not settings.use_ssl and settings.use_tls:
                    smtp.starttls()
                if settings.username and settings.password:
                    smtp.login(settings.username, settings.password)
                smtp.sendmail(settings.from_addr, recipients, message.as_string())
            return {"sent": True, "mode": "smtp"}
        except (smtplib.SMTPException, OSError) as exc:
            last_exc = exc
            if attempt + 1 < attempts and _is_transient_smtp_error(exc):
                logger.warning(
                    "smtp deliver transient failure (attempt %d/%d): %s",
                    attempt + 1,
                    attempts,
                    exc,
                )
                if retry_backoff_seconds > 0:
                    time.sleep(retry_backoff_seconds * (attempt + 1))
                continue
            break

    assert last_exc is not None
    return {
        "sent": False,
        "mode": "smtp",
        "error": _map_smtp_error(last_exc, action="deliver"),
    }
