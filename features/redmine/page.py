"""Redmine page and explicitly allowlisted UI assets."""

import re
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

from features.auth import browser_session_page
from foundation.web.browser_assets import business_asset_response
from foundation.web.error_model import ApiError


page_router = APIRouter()
_UI_DIR = Path(__file__).with_name("ui")
PAGE_SCRIPTS = (
    "core.js",
    "settings.js",
    "issues.js",
    "statistics.js",
    "knowledge.js",
    "daily-brief-session.js",
    "daily-brief-timeline.js",
    "analysis-timeline.js",
    "single-issue.js",
    "daily-brief.js",
    "page.js",
)
# 头部 boot 脚本：在 embedded-workspace.js 揭示 frame 之前选中首帧页签。
# 只有完整看板页声明它（analysis view 没有页签），不属于 PAGE_SCRIPTS 的
# 依赖顺序清单。
HEADER_BOOT_SCRIPTS = ("tab-boot.js",)
_ASSET_TYPES = {
    **{name: "application/javascript" for name in PAGE_SCRIPTS},
    **{name: "application/javascript" for name in HEADER_BOOT_SCRIPTS},
    "settings-page.js": "application/javascript",
    "page.css": "text/css; charset=utf-8",
    "daily-brief-session.css": "text/css",
    "case-library.css": "text/css",
}


@page_router.get("/redmine-agent", response_class=HTMLResponse)
async def redmine_agent_page(request: Request):
    template = "settings.html" if request.query_params.get("settings") == "1" else "page.html"
    html = (_UI_DIR / template).read_text(encoding="utf-8")
    if template == "page.html" and request.query_params.get("analysis_view") == "1":
        # Render the existing analysis components without dashboard markup.
        head, _, remaining = html.partition("<!-- REDMINE_WORKSPACE_START -->")
        _, _, scripts = remaining.partition("<!-- REDMINE_WORKSPACE_END -->")
        scripts, _, _ = scripts.partition("<!-- REDMINE_SCRIPTS_END -->")
        if "<html" in head:
            # The analysis reader needs html.redmine-analysis-view for its
            # transparent full-height overlay; match the <html> tag so later
            # class additions to page.html cannot silently drop it again.
            head = re.sub(r'(<html\b[^>]*\bclass="[^"]*)"', r'\1 redmine-analysis-view"', head, count=1)
            if "redmine-analysis-view" not in head:
                head = re.sub(r"<html\b", '<html class="redmine-analysis-view"', head, count=1)
        html = head + '<div id="redmine-analysis-loading" role="status">正在加载分析…</div>\n' + scripts + "</body></html>"
    if "{{WORKSPACE_RESIZER}}" in html:
        import asyncio

        def _load_resizer() -> str:
            component = Path(__file__).resolve().parents[2] / "web/shell/components/workspace-resizer.html"
            return component.read_text(encoding="utf-8").strip()

        resizer_html = await asyncio.to_thread(_load_resizer)
        html = html.replace("{{WORKSPACE_RESIZER}}", resizer_html)
    return browser_session_page(request, html)


def _asset_response(asset_name: str) -> Response:
    media_type = _ASSET_TYPES.get(asset_name)
    if media_type is None:
        raise ApiError.not_found("UI asset not found")
    return business_asset_response(f"/redmine-agent/assets/{asset_name}", media_type)


@page_router.get("/redmine-agent/assets/{asset_name}", include_in_schema=False)
def redmine_agent_asset(asset_name: str):
    """Serve only named JS/CSS assets; never expose directories or other sources."""
    return _asset_response(asset_name)
