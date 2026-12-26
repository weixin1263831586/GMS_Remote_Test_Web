"""Browser documents bind API calls to the actor that rendered the page."""

from html import escape
from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse

from foundation.auth.constants import CurrentUser
from foundation.web.browser_assets import version_browser_assets

from .access import get_authenticated_user


_MODAL_COMPONENTS_DIR = (
    Path(__file__).resolve().parents[2]
    / "web"
    / "shell"
    / "components"
)
_MODAL_PERIMETER_PATH = _MODAL_COMPONENTS_DIR / "modal-perimeter.html"
_MODAL_HEADER_RULE_PATH = _MODAL_COMPONENTS_DIR / "modal-header-rule.html"
_MODAL_HEADER_RULE_COMPACT_PATH = _MODAL_COMPONENTS_DIR / "modal-header-rule-compact.html"


def _modal_perimeter_markup() -> str:
    return _MODAL_PERIMETER_PATH.read_text(encoding="utf-8").strip()


def _modal_header_rule_markup() -> str:
    return _MODAL_HEADER_RULE_PATH.read_text(encoding="utf-8").strip()


def _modal_header_rule_compact_markup() -> str:
    return _MODAL_HEADER_RULE_COMPACT_PATH.read_text(encoding="utf-8").strip()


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
    if "{{MODAL_PERIMETER}}" in html:
        html = html.replace("{{MODAL_PERIMETER}}", _modal_perimeter_markup())
    if "{{MODAL_HEADER_RULE}}" in html:
        html = html.replace("{{MODAL_HEADER_RULE}}", _modal_header_rule_markup())
    if "{{MODAL_HEADER_RULE_COMPACT}}" in html:
        html = html.replace("{{MODAL_HEADER_RULE_COMPACT}}", _modal_header_rule_compact_markup())
    return HTMLResponse(version_browser_assets(
        html.replace("<head>", head, 1), versioner=versioner, generation=generation,
    ),
                        headers={"Cache-Control": "private, no-store"})
