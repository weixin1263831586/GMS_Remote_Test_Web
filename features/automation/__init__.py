from importlib import import_module

from fastapi import Query, Request
from starlette.responses import Response

from features.automation.artifacts import artifact_download_progress, flash_staging_progress
from features.automation.models import TERMINAL_STATUSES as AUTOMATION_TERMINAL_STATUSES
from features.automation.models import (
    AutomationReservationReleaseRequest,
    AutomationRunCreateRequest,
)
from features.automation.orchestrator import AutomationOrchestrator
from features.automation.service import AutomationNotFoundError, AutomationService
from foundation.ports.automation import AutomationWorkerStatus, configure_worker_status_provider


def get_worker_status() -> AutomationWorkerStatus:
    """Return scheduler state without exposing the worker module."""

    from features.automation.worker import get_worker_status as _status

    return _status()


def automation_ui_asset(ui_asset: str) -> Response:
    """Serve an automation page JS chunk (public surface for tests/tools)."""
    from features.automation.api import automation_ui_asset as _serve

    return _serve(ui_asset)


def get_automation_service() -> AutomationService:
    """Return the module-level AutomationService singleton.

    Public surface for cross-feature consumers (ops alert sweep); importing
    ``features.automation.api`` directly is an architecture violation.
    """
    from features.automation.api import automation_service

    return automation_service


async def automation_dashboard(request: Request):
    from features.automation.api import automation_dashboard as _impl

    return await _impl(request)


async def list_automation_runs(
    request: Request,
    status: str = Query(""),
    limit: int = Query(50, ge=1, le=500),
    query: str = "",
    profile_id: str = "",
    worker_id: str = "",
    outcome: str = "",
    reports_only: bool = False,
):
    from features.automation.api import list_automation_runs as _impl

    return await _impl(
        request,
        status=status,
        limit=limit,
        query=query,
        profile_id=profile_id,
        worker_id=worker_id,
        outcome=outcome,
        reports_only=reports_only,
    )


async def cancel_automation_run(run_id: str, request: Request):
    from features.automation.api import cancel_automation_run as _impl

    return await _impl(run_id, request)


async def retry_automation_run(run_id: str, request: Request):
    from features.automation.api import retry_automation_run as _impl

    return await _impl(run_id, request)


def register_worker_status_port() -> None:
    """Wire the scheduler-status provider into ``foundation.ports.automation``.

    Called by the composition root (``bootstrap.dependencies``) at startup;
    importing this package alone does not wire the port, so system health
    and metrics keep their documented degraded status.
    """
    configure_worker_status_provider(get_worker_status)


def register_run_system_event_port() -> None:
    """Wire the run system-event recorder into ``foundation.ports.system_event``.

    Cluster/Worker components record key events through the port without
    importing automation internals; unconfigured deployments simply drop them.
    """
    from features.automation.runtime import get_automation_service
    from foundation.ports.system_event import configure_run_system_event_recorder

    configure_run_system_event_recorder(
        lambda **event: get_automation_service().record_system_event(**event)
    )


_LAZY_API_EXPORTS = {
    'automation_api_router': '.api',
    'automation_plan_router': '.plan_api',
    'ConvergenceReasonRequest': '.convergence_api',
    'ConvergenceSessionCreateRequest': '.convergence',
    'PatchProposalRequest': '.convergence',
    'PlanEnabledRequest': '.plan_api',
    'TestPlanRequest': '.plan_models',
}


def __getattr__(name: str):
    if name not in _LAZY_API_EXPORTS:
        raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
    module = import_module(_LAZY_API_EXPORTS[name], __name__)
    target = 'router' if name in {'automation_api_router', 'automation_plan_router'} else name
    value = getattr(module, target)
    globals()[name] = value
    return value


__all__ = [
    'AUTOMATION_TERMINAL_STATUSES',
    'AutomationNotFoundError',
    'AutomationOrchestrator',
    'AutomationReservationReleaseRequest',
    'AutomationRunCreateRequest',
    'AutomationService',
    'ConvergenceReasonRequest',
    'ConvergenceSessionCreateRequest',
    'PatchProposalRequest',
    'PlanEnabledRequest',
    'TestPlanRequest',
    'artifact_download_progress',
    'automation_dashboard',
    'cancel_automation_run',
    'flash_staging_progress',
    'get_automation_service',
    'get_worker_status',
    'list_automation_runs',
    'register_run_system_event_port',
    'register_worker_status_port',
    'retry_automation_run',
]
