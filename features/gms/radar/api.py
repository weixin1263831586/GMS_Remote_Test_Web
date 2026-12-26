"""Authenticated radar history and admin-owned scanning/notification settings."""

from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, Response

from features.auth import (
    browser_session_page,
    has_role,
    require_authenticated_user_when_auth_required,
    require_role_when_auth_required,
)
from foundation.web.browser_assets import business_asset_response

from .models import CATEGORIES, RadarConfig
from .repository import ACCOUNT_SCOPE, SYSTEM_SCOPE
from .service import get_service


router = APIRouter()
READ = Depends(require_authenticated_user_when_auth_required)
ADMIN = Depends(require_role_when_auth_required('admin'))


def _scan_identity(user) -> dict:
    """Declare the scan scope of one trusted entrypoint.

    An authenticated admin acts for an account and is attributed to that
    account and its acting principal. Anonymous development mode has no account
    to name, so the deployment owns the scan instead of inventing an owner.
    """
    if user is None:
        return {'scope': SYSTEM_SCOPE}
    return {
        'scope': ACCOUNT_SCOPE,
        'owner_id': getattr(user, 'resource_owner_id', ''),
        'username': getattr(user, 'username', ''),
        'actor_id': getattr(user, 'actor_id', ''),
    }


@router.get('/gms-update-radar', response_class=HTMLResponse)
def radar_page(request: Request, _user=READ):
    html = Path(__file__).with_name('ui').joinpath('page.html').read_text(encoding='utf-8')
    templates = request.app.state.shell_templates
    dialog = templates.get_template('dialogs/update-radar-settings.html').render(request=request)
    html = html.replace('{{RADAR_SETTINGS_DIALOG}}', dialog)
    return browser_session_page(request, html)


@router.get('/gms-update-radar/page.js')
def radar_script():
    return business_asset_response("/gms-update-radar/page.js", "application/javascript")


@router.get('/gms-update-radar/page.css')
def radar_style():
    return business_asset_response("/gms-update-radar/page.css", "text/css")


@router.get('/api/gms-update-radar/status')
def status(request: Request, response: Response, _user=READ):
    # The capability is session-specific; do not cache it across account changes.
    response.headers['Cache-Control'] = 'no-store'
    config = get_service().store.settings()
    # Read-only capability flag. Match the actual admin dependency, including
    # anonymous dev mode and a temporarily elevated human session. Never expose
    # private notification settings or use GET /settings as a role probe.
    can_manage = _user is None or has_role(request, _user, ('admin',))
    return {
        'success': True,
        'data': {
            **{k: config[k] for k in ('enabled', 'scan_time', 'timezone', 'next_run_at', 'tasks')},
            'can_manage': can_manage,
        },
    }


@router.get('/api/gms-update-radar/settings')
def settings(_user=ADMIN):
    return {'success': True, 'data': get_service().store.settings()}


@router.put('/api/gms-update-radar/settings')
def save_settings(body: RadarConfig, user=Depends(require_role_when_auth_required('admin'))):
    config = get_service().store.save_settings(body.model_dump(mode='json'), **_scan_identity(user))
    return {'success': True, 'data': config}


@router.post('/api/gms-update-radar/scan')
def scan(user=Depends(require_role_when_auth_required('admin'))):
    run_id = get_service().start_scan(**_scan_identity(user))
    return {'success': True, 'data': {'run_id': run_id}}


@router.get('/api/gms-update-radar/runs')
def history(
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
    kind: Literal['all', 'daily', 'weekly', 'monthly'] = 'all',
    _user=READ,
):
    return {'success': True, 'data': {**get_service().store.history(limit, offset, kind), 'categories': CATEGORIES}}


@router.get('/api/gms-update-radar/runs/{run_id}')
def detail(run_id: int, limit: int = Query(100, ge=1, le=200), offset: int = Query(0, ge=0), _user=READ):
    service = get_service()
    run = service.store.run(run_id)
    run.pop('config')
    return {'success': True, 'data': {'run': run, 'changes': service.store.changes(run_id, limit, offset)}}


@router.get('/api/gms-update-radar/runs/{run_id}/email')
def email_preview(run_id: int, _user=ADMIN):
    service = get_service()
    subject, body = service.preview(run_id)
    return {'success': True, 'data': {'subject': subject, 'body': body, 'html': service.preview_html(run_id)}}


@router.post('/api/gms-update-radar/runs/{run_id}/email')
async def retry_email(run_id: int, _user=Depends(require_role_when_auth_required('admin'))):
    await run_in_threadpool(get_service().notify, run_id, retry=True)
    return {'success': True, 'data': {'email_status': get_service().store.run(run_id)['email_status']}}
