"""Exercise first-run Gerrit setup in a browser with isolated API fixtures."""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest


playwright_api = pytest.importorskip("playwright.sync_api")
ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def dashboard():
    with playwright_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except playwright_api.Error as exc:
            pytest.skip(f"Chromium unavailable: {exc}")
        page = browser.new_page()
        page.set_default_timeout(5000)
        state = {
            "config": {"personal_profiles": [], "department_profiles": [], "default_owner": ""},
            "requests": [],
            "errors": [],
            "fail_statistics": False,
            "changes_status": 200,
        }
        page.on("pageerror", lambda error: state["errors"].append(str(error)))

        def respond(route):
            url = urlsplit(route.request.url)
            # CSP 前置迁移后页面脚本外置为 /gerrit-dashboard/page.js。
            assets = {
                "/gerrit-dashboard": (
                    ROOT / "features/gerrit/ui/page.html", "text/html",
                ),
                "/gerrit-dashboard/page.js": (
                    ROOT / "features/gerrit/ui/page.js", "text/javascript",
                ),
                "/gerrit-dashboard/tab-boot.js": (
                    ROOT / "features/gerrit/ui/tab-boot.js", "text/javascript",
                ),
                # 2026-09-30 域拆分：渲染 chunk 先于入口加载。
                "/gerrit-dashboard/render.js": (
                    ROOT / "features/gerrit/ui/render.js", "text/javascript",
                ),
            }
            if url.path in assets:
                if url.path == "/gerrit-dashboard/page.js" and state.get("before_entry"):
                    state["before_entry"]()
                path, content_type = assets[url.path]
                body = path.read_text(encoding="utf-8")
                if url.path == "/gerrit-dashboard":
                    from fastapi import Request

                    from features.auth import browser_session_page

                    body = browser_session_page(Request({"type": "http", "headers": []}), body).body.decode()
                route.fulfill(content_type=content_type, body=body)
                return
            if url.path.startswith("/static/"):
                static = ROOT / "web" / url.path.lstrip("/")
                if static.is_file():
                    route.fulfill(path=static)
                else:
                    route.fulfill(status=404)
                return
            state["requests"].append(url)
            data = {}
            if url.path.endswith("/config"):
                data = state["config"]
            elif url.path.endswith("/changes"):
                if state["changes_status"] != 200:
                    route.fulfill(status=state["changes_status"], json={"success": False, "error": "Access denied"})
                    return
                data = {"items": []}
            elif url.path.endswith("/statistics/personal"):
                if state["fail_statistics"]:
                    route.fulfill(
                        status=503, content_type="application/json",
                        body=json.dumps({"success": False, "error": "Temporary Gerrit failure"}),
                    )
                    return
                params = parse_qs(url.query)
                profiles = state["config"]["personal_profiles"]
                profile = next((p for p in profiles if p["id"] == params.get("profile_id", [""])[0]), None)
                owner = params.get("owner", [""])[0] or state["config"]["default_owner"].strip()
                if not profile:
                    profile = {"id": owner, "owner": owner} if owner else profiles[0]
                data = {"owner": profile["owner"], "profile": profile, "summary": {}, "trends": {}}
            route.fulfill(content_type="application/json", body=json.dumps({"success": True, "data": data}))

        page.route("**/*", respond)
        try:
            yield page, state
            assert state["errors"] == []
        finally:
            browser.close()


def open_dashboard(page):
    page.goto("https://gerrit-ui.test/gerrit-dashboard")
    page.evaluate("() => gerritInitPromise")


def statistics_requests(state):
    return [url for url in state["requests"] if url.path.endswith("/statistics/personal")]


@pytest.mark.parametrize("message_type", ["workspace-context", "workspace-context-navigate"])
def test_workspace_events_survive_delayed_entry_script(dashboard, message_type):
    page, state = dashboard

    def before_entry():
        page.wait_for_function("typeof applyGerritWorkspaceContext === 'function'")
        page.evaluate(
            """type => window.postMessage({
                type, context: {gerrit_change_id: '123', gerrit_patchset: '2'}
            }, window.location.origin)""",
            message_type,
        )
        page.wait_for_function("GmsEmbeddedWorkspace.get().gerrit_change_id === '123'")

    state["before_entry"] = before_entry
    open_dashboard(page)
    page.wait_for_function("gerritWorkspaceContext.gerrit_change_id === '123'")
    assert page.evaluate("gerritWorkspaceContext.gerrit_patchset") == "2"
    expected_tab = "query" if message_type.endswith("-navigate") else "personal"
    playwright_api.expect(page.locator(f'[data-tab="{expected_tab}"]')).to_have_attribute(
        "aria-selected", "true"
    )
    if expected_tab == "query":
        playwright_api.expect(page.locator("#query")).to_have_value("change:123")

    # Once initialized, later navigation must still reach the requested Change.
    page.evaluate("""window.postMessage({
        type: 'workspace-context-navigate', context: {gerrit_change_id: '456'}
    }, window.location.origin)""")
    playwright_api.expect(page.locator("#query")).to_have_value("change:456")
    playwright_api.expect(page.locator('[data-tab="query"]')).to_have_attribute(
        "aria-selected", "true"
    )
    page.wait_for_function("pendingWorkspaceChangeId === ''")
    change_queries = [
        parse_qs(url.query)["query"][0]
        for url in state["requests"] if url.path.endswith("/changes")
    ]
    assert "change:456" in change_queries
    if expected_tab == "query":
        assert "change:123" in change_queries


def test_empty_setup_stays_actionable_on_refresh_and_revisit(dashboard):
    page, state = dashboard
    state["config"]["default_owner"] = "   "
    open_dashboard(page)
    for _ in range(2):
        page.evaluate("() => refreshCurrentTab()")
        page.evaluate("switchTab('query'); switchTab('personal')")
        playwright_api.expect(page.locator("#personalContent")).to_contain_text("尚未设置 Gerrit 统计邮箱")
        playwright_api.expect(page.locator("#owner")).to_be_visible()
        playwright_api.expect(page.locator("#personalContent")).to_have_attribute("aria-busy", "false")
    assert statistics_requests(state) == []
    playwright_api.expect(page.locator("#gerrit-local-toast")).to_have_count(0)
    page.locator('[title="添加成员"]').click()
    playwright_api.expect(page.locator("#addPersonalModal")).to_have_class("modal show")
    page.keyboard.press("Escape")
    page.locator("#owner").fill("  member@example.com  ")
    page.evaluate("() => refreshCurrentTab()")
    assert parse_qs(statistics_requests(state)[0].query)["owner"] == ["member@example.com"]
    playwright_api.expect(page.locator("#personalContent")).to_have_attribute("data-loaded", "true")


def test_failed_first_query_keeps_owner_and_can_retry(dashboard):
    page, state = dashboard
    state["config"]["default_owner"] = "member@example.com"
    state["fail_statistics"] = True
    open_dashboard(page)
    playwright_api.expect(page.locator("#owner")).to_have_value("member@example.com")
    playwright_api.expect(page.locator("#personalContent")).to_contain_text("Temporary Gerrit failure")
    state["fail_statistics"] = False
    page.evaluate("() => refreshCurrentTab()")
    playwright_api.expect(page.locator("#personalContent")).to_have_attribute("data-loaded", "true")
    assert len(statistics_requests(state)) == 2


def test_summary_cards_delegate_to_section_scroll(dashboard):
    """统计卡片经 act-bridge 委托跳转（此前把整条调用表达式塞进
    data-click，act-bridge 按名查表失败，点击静默失效）。"""
    page, state = dashboard
    state["config"]["default_owner"] = "member@example.com"
    open_dashboard(page)
    sections = ("sec-merged", "sec-open", "sec-pending-review", "sec-abandoned")
    for section in sections:
        playwright_api.expect(
            page.locator(f'.stat-card[data-click="scrollToSection"][data-a0="{section}"]')
        ).to_have_count(1)
    # 记录委托实际派发的 section id：点击「已合并」卡片必须以
    # sec-merged 调 scrollToSection（渲染出的列表 section 一定存在）。
    page.evaluate("() => { window.__scrollCalls = []; window.scrollToSection = (id) => window.__scrollCalls.push(id); }")
    page.locator('.stat-card[data-a0="sec-merged"]').click()
    page.wait_for_function("window.__scrollCalls.length > 0")
    assert page.evaluate("window.__scrollCalls") == ["sec-merged"]


@pytest.mark.parametrize("default_owner", ["", "default@example.com"])
def test_resolved_owner_matches_controls_reviews_and_manual_query(dashboard, default_owner):
    page, state = dashboard
    state["config"].update({
        "default_owner": default_owner,
        "personal_profiles": [
            {"id": "z", "name": "Z", "owner": "z@example.com"},
            {"id": "a", "name": "A", "owner": "a@example.com"},
        ],
    })
    open_dashboard(page)
    expected_owner = default_owner or "z@example.com"
    playwright_api.expect(page.locator("#owner")).to_have_value(expected_owner)
    review = next(url for url in state["requests"] if url.path.endswith("/review-queue"))
    assert parse_qs(review.query)["owner"] == [expected_owner]
    assert page.evaluate("trendOwners") == [expected_owner]
    page.locator("#owner").fill("custom@example.com")
    page.evaluate("() => refreshCurrentTab()")
    query = parse_qs(statistics_requests(state)[-1].query)
    assert query["owner"] == ["custom@example.com"]
    assert "profile_id" not in query
    playwright_api.expect(page.locator("#owner")).to_have_value("custom@example.com")



@pytest.mark.parametrize("width,height", [(1792, 856), (1440, 900), (1024, 720)])
def test_gerrit_query_scroll_is_owned_by_result_table_not_document(dashboard, width, height):
    page, _ = dashboard
    page.set_viewport_size({"width": width, "height": height})
    open_dashboard(page)
    page.evaluate("""() => {
        const original = api;
        api = (url, options) => url.includes('/changes?')
            ? Promise.resolve({items: Array.from({length: 100}, (_, i) => ({
                _number: i + 1, subject: 'Scroll fixture ' + i, project: 'test/project',
                branch: 'main', status: 'NEW', owner: {name: 'Tester'},
            }))})
            : original(url, options);
    }""")
    page.locator('[data-tab="query"]').click()
    playwright_api.expect(page.locator('#rows > tr')).to_have_count(100)
    geometry = page.evaluate("""() => {
        const host = document.querySelector('#tab-query .wrap');
        const header = document.querySelector('.workspace-header');
        const th = host.querySelector('thead th');
        const bounds = node => node.getBoundingClientRect();
        const before = {header: bounds(header).top, th: bounds(th).top};
        host.scrollTop = host.scrollHeight;
        return {
            documentScroll: document.scrollingElement.scrollHeight - document.scrollingElement.clientHeight,
            windowScroll: window.scrollY,
            hostScroll: host.scrollTop,
            headerDelta: bounds(header).top - before.header,
            tableHeaderDelta: bounds(th).top - before.th,
            hostBelowHeader: bounds(host).top >= bounds(header).bottom - 1,
            fitsViewport: bounds(host).bottom <= innerHeight + 1,
            headerWidth: bounds(header).width,
            viewportWidth: document.documentElement.clientWidth,
            trackMargin: getComputedStyle(host, '::-webkit-scrollbar-track:vertical').marginTop,
        };
    }""")
    assert geometry["documentScroll"] <= 1, geometry
    assert geometry["windowScroll"] == 0, geometry
    assert geometry["hostScroll"] > 0, geometry
    assert abs(geometry["headerDelta"]) <= 1, geometry
    assert abs(geometry["tableHeaderDelta"]) <= 1, geometry
    assert geometry["hostBelowHeader"] and geometry["fitsViewport"], geometry
    assert abs(geometry["headerWidth"] - geometry["viewportWidth"]) <= 1, geometry


def test_query_loading_reuses_button_without_layout_shift(dashboard):
    page, _ = dashboard
    open_dashboard(page)
    page.evaluate("""() => {
        const originalApi = api;
        window.pendingQueries = [];
        api = (url, options) => url.includes('/changes?')
            ? new Promise((resolve, reject) => pendingQueries.push({resolve, reject}))
            : originalApi(url, options);
    }""")
    button = page.locator('#queryBtn')
    table = page.locator('#tab-query .wrap')
    panel = page.locator('#tab-query')
    page.locator('[data-tab="query"]').click()
    playwright_api.expect(button).to_have_text('查询中')
    playwright_api.expect(button).to_be_disabled()
    playwright_api.expect(panel).to_have_attribute('aria-busy', 'true')
    playwright_api.expect(panel.locator('.status-line')).to_have_count(0)
    busy_button = button.bounding_box()
    busy_table = table.bounding_box()
    page.evaluate("pendingQueries[0].resolve({items: []})")
    playwright_api.expect(button).to_have_text('查询')
    playwright_api.expect(button).to_be_enabled()
    playwright_api.expect(panel).to_have_attribute('aria-busy', 'false')
    playwright_api.expect(page.locator('#rows')).to_contain_text('无记录')
    assert button.bounding_box() == busy_button
    assert table.bounding_box()['y'] == busy_table['y']

    page.locator('#refreshBtn').click()
    playwright_api.expect(button).to_have_text('查询中')
    playwright_api.expect(page.locator('#rows')).to_contain_text('无记录')
    assert table.bounding_box()['y'] == busy_table['y']
    page.evaluate("pendingQueries[1].reject(new Error('Temporary query failure'))")
    playwright_api.expect(button).to_be_enabled()
    playwright_api.expect(button).to_have_text('查询')
    playwright_api.expect(page.locator('#gerrit-local-toast')).to_contain_text('Temporary query failure')
    playwright_api.expect(page.locator('#rows')).to_contain_text('无记录')
    assert table.bounding_box()['y'] == busy_table['y']


def test_query_latest_response_owns_busy_state(dashboard):
    page, _ = dashboard
    open_dashboard(page)
    page.evaluate("""() => {
        window.pendingQueries = [];
        api = () => new Promise(resolve => pendingQueries.push(resolve));
        switchTab('query');
        loadChanges();
    }""")
    button = page.locator('#queryBtn')
    playwright_api.expect(button).to_be_disabled()
    page.evaluate("pendingQueries[0]({items: [], error: 'obsolete result'})")
    playwright_api.expect(button).to_have_text('查询中')
    playwright_api.expect(button).to_be_disabled()
    playwright_api.expect(page.locator('#gerrit-local-toast')).to_have_count(0)
    page.evaluate("pendingQueries[1]({items: []})")
    playwright_api.expect(button).to_have_text('查询')
    playwright_api.expect(button).to_be_enabled()
    playwright_api.expect(page.locator('#rows')).to_contain_text('无记录')


@pytest.mark.parametrize("status", [401, 403])
def test_denied_same_scope_query_clears_previous_rows(dashboard, status):
    page, state = dashboard
    open_dashboard(page)
    page.locator('[data-tab="query"]').click()
    rows = page.locator("#rows")
    playwright_api.expect(rows).to_contain_text("无记录")
    state["changes_status"] = status
    page.locator("#refreshBtn").click()
    playwright_api.expect(rows).to_contain_text("查询失败，请重试")
