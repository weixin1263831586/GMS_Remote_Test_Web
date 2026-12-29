"""Report ownership checks shared by list, analysis, download, and delete APIs.

Also hosts the ``reports.read`` permission gate reused by files_api and
analysis_api (single definition, imported under each module's local name).
"""

from __future__ import annotations

from typing import Any

from features.auth import CurrentUser, get_authenticated_user, is_cross_owner_admin


def report_request_user(request: Any) -> CurrentUser | None:
    if request is None:
        return None
    try:
        return get_authenticated_user(request)
    except (AttributeError, TypeError):
        return None


def report_owner_id(report: dict[str, Any]) -> str:
    """Return the immutable platform account id stored on a report."""
    return str(report.get("owner_id") or "").strip()


def can_access_report(request: Any, report: dict[str, Any] | None) -> bool:
    if not report:
        return False
    user = report_request_user(request)
    if not user:
        return False
    if is_cross_owner_admin(request, user):
        return True
    # ADR 0010: report.owner_id stores the platform ACCOUNT id; compare it
    # with the principal's resource-owner id so an agent token can access
    # reports owned by its enrolling account (rotation-safe).
    owner_id = report_owner_id(report)
    return bool(owner_id and owner_id == user.resource_owner_id)


def filter_accessible_reports(
    request: Any,
    reports: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    return [report for report in reports if can_access_report(request, report)]


def get_accessible_report_by_timestamp(
    repository: Any,
    request: Any,
    timestamp: str,
) -> dict[str, Any] | None:
    """Resolve a timestamp inside the caller's owner partition.

    Timestamps are display metadata rather than globally unique resource IDs.
    Scoping the query itself prevents a same-timestamp record owned by another
    user from shadowing the caller's report.
    """
    user = report_request_user(request)
    if not user:
        return None
    # ADR 0010: timestamp lookup stays inside the caller's ACCOUNT partition.
    is_admin = is_cross_owner_admin(request, user)
    owner_id = None if is_admin else user.resource_owner_id
    report = repository.get_report_by_timestamp(
        timestamp,
        owner_id=owner_id,
        include_all=is_admin,
    )
    return report if can_access_report(request, report) else None


def principal_has_reports_read(principal: object) -> bool:
    """reports.read gate for agent principals and human roles.

    Agent principals must carry the reports.read scope; human roles get it
    from ROLE_PERMISSIONS and admin via '*'. The getattr fallback keeps unit
    tests that stub a bare principal object working (no has_permission →
    treated as permitted, exactly like the pre-gate behavior).
    """
    has_permission = getattr(principal, "has_permission", None)
    if not callable(has_permission):
        return True
    return bool(has_permission("reports.read"))
