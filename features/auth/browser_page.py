"""Browser documents bind API calls to the actor that rendered the page."""

from html import escape

from fastapi import Request
from fastapi.responses import HTMLResponse

from foundation.browser_assets import version_browser_assets

from .access import get_authenticated_user
from .service import CurrentUser


def browser_actor_key(user: CurrentUser | None) -> str:
    return f"user:{user.actor_id}" if user else "anonymous"


def browser_session_page(request: Request, html: str) -> HTMLResponse:
    """Attach the shared browser session runtime before workspace scripts."""
    actor = escape(browser_actor_key(get_authenticated_user(request)), quote=True)
    state = getattr(request.scope.get("app"), "state", None)
    generation = escape(getattr(state, "browser_generation", ""), quote=True)
    head = (f'<head><meta name="gms-document-actor" content="{actor}">\n'
            f'<meta name="gms-browser-generation" content="{generation}">\n'
            '<script src="/static/js/browser-session.js"></script>\n')
    versioner = getattr(state, "browser_assets", None)
    return HTMLResponse(version_browser_assets(
        html.replace("<head>", head, 1), versioner=versioner, generation=generation,
    ),
                        headers={"Cache-Control": "private, no-store"})
