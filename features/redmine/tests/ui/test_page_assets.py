"""Resource routing stays allowlisted and independent of the business API schema."""

import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.redmine.page import _ASSET_TYPES, HEADER_BOOT_SCRIPTS, PAGE_SCRIPTS, page_router
from foundation.error_model import register_api_error_handler


@pytest.fixture
def client():
    app = FastAPI()
    register_api_error_handler(app)
    app.include_router(page_router)
    with TestClient(app) as client:
        yield client


def test_page_declares_all_scripts_once_in_dependency_order(client):
    html = client.get("/redmine-agent")
    assert html.status_code == 200
    # 脚本 URL 允许带 ?v= 缓存戳（弹框重构后引入）；剥掉后比对清单。
    scripts = [
        name.split("?v=", 1)[0]
        for name in re.findall(r'<script src="/redmine-agent/assets/([^"]+)"', html.text)
    ]
    # The header boot script runs before the bundle; the bundle keeps its order.
    assert tuple(scripts) == HEADER_BOOT_SCRIPTS + PAGE_SCRIPTS
    assert len(scripts) == len(set(scripts))
    assert scripts[-1] == "page.js"
    for name, media_type in _ASSET_TYPES.items():
        response = client.get(f"/redmine-agent/assets/{name}")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith(media_type)
        cache = {part.strip() for part in response.headers["cache-control"].split(",")}
        assert {"private", "no-store"} <= cache
        assert re.fullmatch(r'"[a-f0-9]{64}"', response.headers["etag"])
        assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("name", ["page.html", "page.css", "page.py", "unknown.js", "%2e%2e%2fpage.py", "core.js.map"])
def test_assets_do_not_expose_unlisted_files_or_paths(client, name):
    assert client.get(f"/redmine-agent/assets/{name}").status_code == 404


def test_resources_are_not_business_openapi_operations(client):
    paths = client.get("/openapi.json").json()["paths"]
    assert not any(path.startswith("/redmine-agent/assets/") for path in paths)
    assert "/redmine-agent/{asset_name}" not in paths


def test_legacy_asset_route_is_retired(client):
    """旧版无 assets/ 前缀的资源 URL 不再提供，未知资源保持 404。"""
    for name in ("page.js", "daily-brief-session.js", "daily-brief-diagnosis.js"):
        response = client.get(f"/redmine-agent/{name}")
        assert response.status_code == 404
    # 未登记文件依旧不得经 assets/ 路由泄漏。
    assert client.get("/redmine-agent/assets/markdown-table.js").status_code == 404


def test_redmine_uses_shared_markdown_renderer(client):
    core = client.get("/redmine-agent/assets/core.js")
    assert core.status_code == 200
    assert "GmsMarkdown.fragment" in core.text
    assert "function _splitMarkdownTableRow" not in core.text
    html = client.get("/redmine-agent").text
    assert html.index("/static/vendor/markdown/markdown-it.min.js") < html.index("/static/js/markdown-renderer.js")
    assert html.index("/static/js/markdown-renderer.js") < html.index("/redmine-agent/assets/core.js")


def test_shared_diagnosis_helpers_serve_from_core_js(client):
    core = client.get("/redmine-agent/assets/core.js")
    assert core.status_code == 200
    assert "function dailyBriefEvidenceTag(" in core.text
    assert "function dailyBriefEvidenceGateNotice(" in core.text
    assert "function dailyBriefSystemMetadata(" in core.text
    assert "function dailyBriefQualityChip(" in core.text
    assert "function singleIssueAnalysisMeta(" in core.text
    assert "function dailyBriefPolicyEvidence(" in core.text
    assert client.get("/redmine-agent/assets/daily-brief-diagnosis.js").status_code == 404


def test_redmine_settings_has_dedicated_view(client):
    page = client.get("/redmine-agent").text
    settings = client.get("/redmine-agent?settings=1").text
    assert 'id="settingsModal"' not in page
    assert 'id="settingStaleDays"' not in page
    assert 'id="redmine-system-settings"' in settings
    assert 'id="settingStaleDays"' in settings
    assert 'data-daily-brief-setting="model"' in settings
    assert 'assets/page.js' not in settings


def test_analysis_view_uses_existing_assets_without_dashboard(client):
    response = client.get("/redmine-agent?analysis_view=1&analysis_run_id=run&analysis_issue_id=1")
    assert response.status_code == 200
    assert 'id="redmine-analysis-loading"' in response.text
    assert 'id="tab-daily-brief"' not in response.text
    scripts = [name.split("?v=", 1)[0] for name in re.findall(r'<script src="/redmine-agent/assets/([^"]+)"', response.text)]
    assert tuple(scripts) == PAGE_SCRIPTS
    # No dashboard tabs, so the header boot script is not declared either.
    assert all(f"/redmine-agent/assets/{name}" not in response.text for name in HEADER_BOOT_SCRIPTS)


def test_header_boot_script_runs_before_the_frame_is_revealed(client):
    """The first-paint tab is chosen on the parsed header, before page.js.

    page.html marks 个人看板 active; without the boot script a plain reload
    on another tab paints that default until the deferred page script runs.
    """
    html = client.get("/redmine-agent").text
    header_end = html.index("</header>")
    boot = html.index('/redmine-agent/assets/tab-boot.js')
    workspace = html.index('/static/js/embedded-workspace.js')
    first_bundle = html.index(f"/redmine-agent/assets/{PAGE_SCRIPTS[0]}")
    assert boot < header_end < workspace < first_bundle
    assert html.count('/redmine-agent/assets/tab-boot.js') == 1


def test_redmine_reuses_shell_workspace_separator(client):
    from pathlib import Path

    component = Path(__file__).resolve().parents[4] / "web/shell/components/workspace-resizer.html"
    html = client.get("/redmine-agent").text
    assert html.count(component.read_text(encoding="utf-8").strip()) == 2
    assert html.count("/static/js/workspace-resizer.js") == 1
    assert "{{WORKSPACE_RESIZER}}" not in html
    analysis = client.get("/redmine-agent?analysis_view=1").text
    assert "/static/js/workspace-resizer.js" not in analysis
