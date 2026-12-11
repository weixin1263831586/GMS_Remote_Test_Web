"""Owner eligibility rules for Daily Brief execution."""

from __future__ import annotations

import logging

from features.auth import auth_service, authentication_required


logger = logging.getLogger(__name__)
ADMIN_OWNER_MESSAGE = "管理员账号不能运行每日晨报；请使用普通网页用户账号。"


def is_daily_brief_owner_eligible(owner_id: str) -> bool:
    """Allow ordinary accounts, and never dispatch analysis for platform admins.

    An authenticated deployment requires a real, enabled, non-admin account: a
    missing record means the caller's owner id does not address a person, so the
    queued analysis has no accountable recipient. Only an explicit dev-mode
    deployment (authentication globally disabled) accepts an unmanaged owner id.
    A failed lookup fails closed so a degraded auth store cannot dispatch an
    administrator's queued analysis.
    """
    owner = str(owner_id or "").strip()
    if not owner:
        return False
    try:
        user = auth_service.get_enabled_user(owner)
    except Exception:
        logger.exception("unable to verify Daily Brief owner eligibility")
        return False
    if user is None:
        return not authentication_required()
    return str(user.role or "").strip() != "admin"


__all__ = ["ADMIN_OWNER_MESSAGE", "is_daily_brief_owner_eligible"]
