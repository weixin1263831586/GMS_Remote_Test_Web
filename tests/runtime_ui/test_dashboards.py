"""Embedded dashboards, refresh lifecycle and shell integration."""

import json
import re
from urllib.parse import parse_qs, urlsplit

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeDashboardsTests(RuntimeUiHarness):
    def test_redmine_daily_brief_analysis_button_opens_modal(self):
        page = self.new_page()

        def fulfill_redmine(route):
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"success":true,"data":{}}',
            )

        page.route("**/api/redmine-agent/**", fulfill_redmine)
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.wait_for_function("typeof renderDailyBriefInner === 'function'")
            page.evaluate("switchTab('daily-brief')")
            page.evaluate(
                """() => {
                    dailyBriefCache = {
                        run: {brief_date: '2026-09-15', status: 'completed', report_json: {}},
                        issues: [{
                            issue_id: 101,
                            status: 'completed',
                            subject: 'Legacy daily brief modal',
                            result: {
                                problem_summary: '分析摘要',
                                evidence: '旧版取证文本',
                                recommended_actions: {action: '复查日志'},
                                similar_issues: {issue_id: 100},
                                missing_information: '完整日志'
                            }
                        }]
                    };
                    document.getElementById('dailyBriefCard').innerHTML = renderDailyBriefInner(dailyBriefCache);
                }"""
            )
            page.locator('#dailyBriefCard [data-click="showDailyBriefIssue"]').click()
            # 「查看分析」已与单号分析统一为 singleIssueAnalysisModal 布局
            # （openSingleIssueReportModal）；dailyBriefIssueModal- 前缀仅
            # 剩旧格式 fallback 路径会创建。动态报告弹框关闭后从 DOM 移除。
            modal = page.locator('[id^="singleIssueAnalysisModal-"]')
            expect(modal).to_have_class(re.compile(r"\bshow\b"))
            page.keyboard.press("Escape")
            expect(modal).to_have_count(0)
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_redmine_case_view_survives_refresh(self):
        page = self.new_page()
        try:
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.wait_for_function("typeof switchCaseView === 'function'")
            page.evaluate("switchTab('cases'); switchCaseView('cases')")
            expect(page.locator("#viewBtnCases")).to_have_class(
                re.compile(r"\bactive\b")
            )

            page.reload(wait_until="domcontentloaded")
            page.wait_for_function("currentTab === 'cases' && caseView === 'cases'")

            expect(page.locator('[data-tab="cases"]')).to_have_class(
                re.compile(r"\bactive\b")
            )
            expect(page.locator("#viewBtnCases")).to_have_class(
                re.compile(r"\bactive\b")
            )
            # The view persists through the identity-scoped tab store the page
            # itself uses; a bare key would cross accounts.
            self.assertEqual(
                page.evaluate(
                    "({top: currentTab, inner: caseView, saved: "
                    "gmsPrivateSessionStorage.getItem('redmineCaseView'), "
                    "unscoped: sessionStorage.getItem('redmineCaseView')})"
                ),
                {"top": "cases", "inner": "cases", "saved": "cases", "unscoped": None},
            )
            self.assertIn("tab=cases", page.url)
            self.assertIn("case_view=cases", page.url)
        finally:
            page.close()

    def test_gerrit_dashboard_tab_survives_refresh(self):
        page = self.new_page()
        try:
            page.goto(f"{self.base_url}/gerrit-dashboard", wait_until="domcontentloaded")
            page.wait_for_function("typeof switchTab === 'function'")
            page.evaluate("switchTab('query')")
            expect(page.locator('[data-tab="query"]')).to_have_class(
                re.compile(r"\bactive\b")
            )

            page.reload(wait_until="domcontentloaded")
            page.wait_for_function("currentTab === 'query'")

            expect(page.locator('[data-tab="query"]')).to_have_class(
                re.compile(r"\bactive\b")
            )
            expect(page.locator("#tab-query")).to_have_class(re.compile(r"\bactive\b"))
            self.assertEqual(
                page.evaluate("gmsPrivateSessionStorage.getItem('gerritCurrentTab')"),
                "query",
            )
            self.assertIn("tab=query", page.url)
        finally:
            page.close()

    def test_arrow_right_selects_personal_dashboard_after_hard_reload(self):
        page = self.new_page()
        cdp = page.context.new_cdp_session(page)
        try:
            account_id = page.request.get(f"{self.base_url}/api/auth/status").json()["user"]["id"]
            tab_key = "gerritCurrentTab:user%3A" + account_id
            page.route(
                "**/api/gerrit-dashboard/**",
                lambda route: route.fulfill(json={"success": True, "data": {}}),
            )
            page.route(
                "**/api/redmine-agent/**",
                lambda route: route.fulfill(json={"success": True, "data": {}}),
            )
            page.add_init_script(
                """(() => {
                    if (window === window.top) localStorage.setItem('gms_username_127.0.0.1', 'ui-admin');
                    if (location.pathname !== '/gerrit-dashboard'
                        || sessionStorage.getItem(SCOPED_TAB_KEY) !== 'department') return;
                    const gate = new Promise(resolve => { window.releaseGerritConfig = resolve; });
                    const originalFetch = window.GmsApi.requestRaw;
                    window.GmsApi.requestRaw = async (url, options) => {
                        if (url === '/api/gerrit-dashboard/config') await gate;
                        return originalFetch(url, options);
                    };
                })();""".replace("SCOPED_TAB_KEY", json.dumps(tab_key))
            )
            self.goto_shell(page)
            for workspace, personal in (("gerrit-dashboard", "personal"), ("redmine-agent", "stats")):
                with self.subTest(workspace=workspace):
                    page.evaluate("name => switchPage(name, null)", workspace)
                    selector = f"#{workspace}-frame"
                    frame = page.frame_locator(selector)
                    department = frame.get_by_role("tab", name="部门看板")
                    department.click()
                    expect(department).to_have_attribute("aria-selected", "true")

                    with page.expect_event("domcontentloaded"):
                        cdp.send("Page.reload", {"ignoreCache": True})
                    page.wait_for_function(
                        "selector => document.querySelector(selector).closest("
                        "'.embedded-frame-shell').dataset.frameState === 'ready'",
                        arg=selector,
                    )
                    if workspace == "gerrit-dashboard":
                        expect(frame.locator('[role="tab"]:focus')).to_have_count(1)
                        self.frame_for(page, selector).evaluate("window.releaseGerritConfig()")
                    expect(department).to_have_attribute("aria-selected", "true")
                    page.keyboard.press("ArrowRight")
                    selected = frame.locator('[role="tab"][aria-selected="true"]')
                    expect(selected).to_have_attribute("data-tab", personal)
                    expect(selected).to_be_focused()
        finally:
            page.close()

    def test_hidden_embedded_pages_pause_background_refresh(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            frames = [
                ("cluster", "#cluster-frame", "clusterRefreshInterval"),
                ("automation", "#automation-frame", "automationRefreshInterval"),
                ("redmine-agent", "#redmine-agent-frame", "redmineStatusRefreshInterval"),
            ]
            for page_name, selector, timer_name in frames:
                with self.subTest(page=page_name):
                    page.evaluate("name => switchPage(name, null)", page_name)
                    page.wait_for_function(
                        "selector => document.querySelector(selector).closest("
                        "'.embedded-frame-shell').dataset.frameState === 'ready'",
                        arg=selector,
                    )
                    frame = self.frame_for(page, selector)
                    page.wait_for_function(
                        "selector => document.querySelector(selector).contentWindow."
                        "GmsEmbeddedWorkspace?.isVisible() === true",
                        arg=selector,
                    )
                    self.assertTrue(frame.evaluate(f"Boolean({timer_name})"))
                    frame.evaluate(f'window.previousPoll = {timer_name}')

                    page.evaluate("switchPage('test', null)")
                    page.wait_for_function(
                        "selector => document.querySelector(selector).contentWindow."
                        "GmsEmbeddedWorkspace?.isVisible() === false",
                        arg=selector,
                    )
                    self.assertFalse(frame.evaluate(f"Boolean({timer_name})"))
                    self.assertTrue(frame.evaluate('window.previousPoll.signal.aborted'))

                    page.evaluate("name => switchPage(name, null)", page_name)
                    page.wait_for_function(
                        "selector => document.querySelector(selector).contentWindow."
                        "GmsEmbeddedWorkspace?.isVisible() === true",
                        arg=selector,
                    )
                    self.assertTrue(frame.evaluate(f"Boolean({timer_name})"))
                    self.assertTrue(frame.evaluate(f'{timer_name} !== window.previousPoll && !{timer_name}.signal.aborted'))
        finally:
            page.close()

    def test_non_embedded_page_refresh_timers_stop_after_navigation(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            polls = [
                ("users", "usersPolling"),
                ("devices", "devicesPolling"),
                ("reports", "reportsPolling"),
            ]
            for page_name, poll_name in polls:
                with self.subTest(page=page_name):
                    page.evaluate("name => switchPage(name, null)", page_name)
                    page.wait_for_function(f"{poll_name} && !{poll_name}.signal.aborted")
                    page.evaluate(f"window.retiringPollSignal = {poll_name}.signal")
                    page.evaluate("switchPage('test', null)")
                    page.wait_for_function(f"!{poll_name} && window.retiringPollSignal.aborted")
        finally:
            page.close()

    def test_embedded_dashboards_avoid_initial_shift_and_horizontal_leaks(self):
        page = self.new_page()
        try:
            page.add_init_script(
                """
                window.__initialLayoutShifts = [];
                try {
                  new PerformanceObserver(list => {
                    for (const entry of list.getEntries()) {
                      if (!entry.hadRecentInput) {
                        window.__initialLayoutShifts.push(entry.value);
                      }
                    }
                  }).observe({type: 'layout-shift', buffered: true});
                } catch (_error) {}
                """
            )
            self.goto_shell(page)
            page.evaluate("switchPage('cluster', null)")
            page.wait_for_function(
                "document.querySelector('#cluster-frame').closest("
                "'.embedded-frame-shell').dataset.frameState === 'ready'"
            )
            frame = self.frame_for(page, "#cluster-frame")
            # 首轮 /api/cluster/suites 需扫描套件根目录，冷启动远超固定
            # 时长；等 aria-busy 翻转而不是猜一个 sleep，再断言面板终态。
            frame.wait_for_function(
                "document.querySelector('#dashboard-stats').getAttribute('aria-busy') === 'false'",
                timeout=15000,
            )
            cluster_layout = frame.evaluate(
                """() => ({
                  score: (window.__initialLayoutShifts || [])
                    .reduce((sum, value) => sum + value, 0),
                  cardCount: document.querySelectorAll(
                    '#dashboard-stats .dash-stat-card'
                  ).length,
                  busy: document.querySelector('#dashboard-stats')
                    .getAttribute('aria-busy'),
                })"""
            )
            self.assertLess(cluster_layout["score"], 0.001, cluster_layout)
            self.assertEqual(cluster_layout["cardCount"], 5, cluster_layout)
            self.assertEqual(cluster_layout["busy"], "false", cluster_layout)

            page.evaluate("switchPage('redmine-agent', null)")
            page.wait_for_function(
                "document.querySelector('#redmine-agent-frame').closest("
                "'.embedded-frame-shell').dataset.frameState === 'ready'"
            )
            redmine = self.frame_for(page, "#redmine-agent-frame")
            redmine.wait_for_timeout(600)
            for viewport in [
                {"width": 1440, "height": 960},
                {"width": 960, "height": 720},
            ]:
                with self.subTest(viewport=viewport):
                    page.set_viewport_size(viewport)
                    page.wait_for_timeout(120)
                    widths = redmine.evaluate(
                        """() => ({
                          viewport: innerWidth,
                          body: document.body.scrollWidth,
                          html: document.documentElement.scrollWidth,
                          header: document.querySelector('header').scrollWidth,
                        })"""
                    )
                    self.assertLessEqual(widths["body"], widths["viewport"] + 1, widths)
                    self.assertLessEqual(widths["html"], widths["viewport"] + 1, widths)
                    self.assertLessEqual(widths["header"], widths["viewport"] + 1, widths)
        finally:
            page.close()

    def test_redmine_and_gerrit_refresh_failures_preserve_current_dashboards(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.wait_for_function("typeof loadStatistics === 'function'")
            page.evaluate(
                """() => {
                  const content = document.querySelector('#statsContent');
                  content.innerHTML = '<section>old-redmine-dashboard</section>';
                  content.dataset.loaded = 'true';
                  _statsConfigCacheTs = Date.now();
                  statsConfig.stale_days = 3;
                  window.__originalRedmineApiForStableRefresh = api;
                  const failedRefresh = new Promise((resolve, reject) => {
                      window.__rejectStableRedmine = reject;
                  });
                  api = url => String(url).includes('/statistics/workload')
                    ? failedRefresh : Promise.resolve({});
                  void loadStatistics(true);
                }"""
            )
            expect(page.locator("#statsContent")).to_contain_text(
                "old-redmine-dashboard"
            )
            expect(page.locator("#statsContent")).to_have_attribute(
                "aria-busy", "true"
            )
            page.evaluate(
                "window.__rejectStableRedmine(new Error('simulated refresh failure'))"
            )
            expect(page.locator("#statsContent")).to_have_attribute("aria-busy", "false")
            page.evaluate("() => { api = window.__originalRedmineApiForStableRefresh; }")
            expect(page.locator("#statsContent")).to_contain_text(
                "old-redmine-dashboard"
            )
            expect(page.locator("#statsContent")).to_have_attribute(
                "aria-busy", "false"
            )

            page.goto(f"{self.base_url}/gerrit-dashboard", wait_until="domcontentloaded")
            page.wait_for_function("typeof loadPersonal === 'function'")
            page.evaluate(
                """() => {
                  const content = document.querySelector('#personalContent');
                  content.innerHTML = '<section>old-gerrit-dashboard</section>';
                  content.dataset.loaded = 'true';
                  currentTab = 'personal';
                  config.default_owner = 'ui-admin@example.com';
                  window.__originalGerritApiForStableRefresh = api;
                  const failedRefresh = new Promise((resolve, reject) => {
                      window.__rejectStableGerrit = reject;
                  });
                  api = url => String(url).includes('/statistics/personal')
                    ? failedRefresh : Promise.resolve({});
                  void loadPersonal(true);
                }"""
            )
            expect(page.locator("#personalContent")).to_contain_text(
                "old-gerrit-dashboard"
            )
            expect(page.locator("#personalContent")).to_have_attribute(
                "aria-busy", "true"
            )
            page.evaluate(
                "window.__rejectStableGerrit(new Error('simulated refresh failure'))"
            )
            expect(page.locator("#personalContent")).to_have_attribute("aria-busy", "false")
            page.evaluate("() => { api = window.__originalGerritApiForStableRefresh; }")
            expect(page.locator("#personalContent")).to_contain_text(
                "old-gerrit-dashboard"
            )
            expect(page.locator("#personalContent")).to_have_attribute(
                "aria-busy", "false"
            )
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_sidebar_arrow_navigation_focuses_embedded_active_tab(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof window.switchPage === 'function'")
            # 保持用户实际的侧栏排序：从 Gerrit 的真实上一个可见页面按
            # Down 到 Gerrit，验证完整跨 iframe 焦点链路。
            previous_page = page.evaluate(
                """() => {
                    const pages = Array.from(document.querySelectorAll('.sidebar-item'))
                        .filter(item => item.style.display !== 'none')
                        .map(item => item.dataset.page);
                    const index = pages.indexOf('gerrit-dashboard');
                    if (index === -1) throw new Error('Gerrit sidebar item is hidden');
                    return pages[(index - 1 + pages.length) % pages.length];
                }"""
            )
            page.evaluate("target => switchPage(target, null)", previous_page)
            page.wait_for_function(f"currentPage === {json.dumps(previous_page)}")
            page.locator("body").focus()
            page.keyboard.press("ArrowDown")
            page.wait_for_function("currentPage === 'gerrit-dashboard'")

            gerrit = self.frame_for(page, "#gerrit-dashboard-frame")
            gerrit.wait_for_function(
                """() => document.activeElement?.matches(
                    '[role=tab][aria-selected="true"]:not([disabled])'
                )"""
            )
            gerrit.locator('[role="tab"][aria-selected="true"]').press("ArrowRight")
            expect(gerrit.locator('[data-tab="query"]')).to_have_attribute(
                "aria-selected", "true"
            )
            # 离开 Tab iframe 到普通页面时，焦点必须归还给 Shell；随后
            # 无需点击即可继续上下切换，不能残留在已隐藏的 Gerrit iframe。
            next_page = page.evaluate(
                """() => {
                    const pages = Array.from(document.querySelectorAll('.sidebar-item'))
                        .filter(item => item.style.display !== 'none')
                        .map(item => item.dataset.page);
                    return pages[(pages.indexOf(currentPage) + 1) % pages.length];
                }"""
            )
            gerrit.locator('[data-tab="query"]').press("ArrowDown")
            page.wait_for_function(f"currentPage === {json.dumps(next_page)}")
            self.assertEqual(
                page.evaluate("document.activeElement.id"), f"page-{next_page}"
            )
            following_page = page.evaluate(
                """() => {
                    const pages = Array.from(document.querySelectorAll('.sidebar-item'))
                        .filter(item => item.style.display !== 'none')
                        .map(item => item.dataset.page);
                    return pages[(pages.indexOf(currentPage) + 1) % pages.length];
                }"""
            )
            page.keyboard.press("ArrowDown")
            page.wait_for_function(f"currentPage === {json.dumps(following_page)}")
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_cluster_dashboard_half_screen_panels_do_not_overlap(self):
        page = self.new_page()
        try:
            page.goto(f"{self.base_url}/cluster", wait_until="domcontentloaded")
            page.wait_for_function(
                "document.querySelectorAll('#dashboard-stats .dash-stat-card').length === 5"
            )

            for viewport in [
                {"width": 960, "height": 720},
                {"width": 760, "height": 720},
            ]:
                with self.subTest(viewport=viewport):
                    page.set_viewport_size(viewport)
                    page.wait_for_timeout(150)
                    report = page.evaluate(
                        """() => {
                          const visible = element => {
                            const style = getComputedStyle(element);
                            return style.display !== 'none'
                              && style.visibility !== 'hidden'
                              && element.getClientRects().length > 0;
                          };
                          const rect = element => {
                            const value = element.getBoundingClientRect();
                            return {
                              id: element.id || String(element.className || ''),
                              left: value.left, right: value.right,
                              top: value.top, bottom: value.bottom,
                              width: value.width, height: value.height,
                            };
                          };
                          const intersections = selector => {
                            const items = Array.from(document.querySelectorAll(selector))
                              .filter(visible).map(rect);
                            const overlaps = [];
                            for (let left = 0; left < items.length; left += 1) {
                              for (let right = left + 1; right < items.length; right += 1) {
                                const a = items[left], b = items[right];
                                const width = Math.min(a.right, b.right) - Math.max(a.left, b.left);
                                const height = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
                                if (width > 1 && height > 1) overlaps.push([a, b]);
                              }
                            }
                            return overlaps;
                          };
                          const panels = Array.from(document.querySelectorAll('.dash-panel'))
                            .filter(visible).map(rect);
                          const pane = document.querySelector('#tab-dashboard');
                          return {
                            cardOverlaps: intersections('.dash-stat-card'),
                            panelOverlaps: intersections('.dash-panel'),
                            panels,
                            paneOverflowY: getComputedStyle(pane).overflowY,
                            documentWidth: document.documentElement.scrollWidth,
                            viewportWidth: innerWidth,
                          };
                        }"""
                    )
                    self.assertEqual(report["cardOverlaps"], [], report)
                    self.assertEqual(report["panelOverlaps"], [], report)
                    self.assertEqual(len(report["panels"]), 4, report)
                    self.assertTrue(
                        all(panel["height"] >= 239 for panel in report["panels"]),
                        report,
                    )
                    self.assertEqual(report["paneOverflowY"], "auto", report)
                    self.assertLessEqual(
                        report["documentWidth"], report["viewportWidth"] + 1, report
                    )

            resize_count = page.evaluate(
                """async () => {
                  window.__dashResizeCount = 0;
                  dashCharts.__test = {
                    isDisposed: () => false,
                    resize: () => { window.__dashResizeCount += 1; },
                  };
                  scheduleDashboardChartsResize();
                  await new Promise(resolve => requestAnimationFrame(() => resolve()));
                  return window.__dashResizeCount;
                }"""
            )
            self.assertGreaterEqual(resize_count, 1)
            page.set_viewport_size({"width": 820, "height": 720})
            page.wait_for_function("window.__dashResizeCount >= 2")
            page.evaluate("delete dashCharts.__test")
        finally:
            page.close()

    def test_embedded_dashboard_notification_bridge_reaches_main_shell(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            # Navigate through the shell API so unrelated first-run modals do
            # not intercept the sidebar pointer action in isolated runs.
            page.evaluate("switchPage('gerrit-dashboard', null)")
            gerrit = self.frame_for(page, "#gerrit-dashboard-frame")
            # frame_for may briefly observe the lazy iframe's initial
            # about:blank document (origin "null") under a busy full-suite
            # run; wait for the real same-origin dashboard before posting.
            gerrit.wait_for_function("window.location.origin !== 'null'")
            gerrit.evaluate(
                """
                window.parent.postMessage({
                    type: 'gms-dashboard-notification',
                    title: '运行时通知测试',
                    message: 'iframe bridge ok',
                    level: 'success'
                }, window.location.origin);
                """
            )
            expect(page.locator(".notification-badge")).to_be_visible()
        finally:
            page.close()

    def test_redmine_and_gerrit_iframe_modals_close_with_escape(self):
        page = self.new_page()
        try:
            self.goto_shell(page)

            page.locator('.sidebar-item[data-page="redmine-agent"]').click()
            redmine = self.frame_for(page, "#redmine-agent-frame")
            redmine.wait_for_function("typeof showSettingsModal === 'function'")
            redmine.evaluate("showSettingsModal()")
            expect(page.locator("#sidebar-visibility-modal")).to_be_visible()
            settings = page.frame_locator("#system-redmine-settings-frame")
            expect(settings.locator("#settingStaleDays")).to_be_visible()
            page.locator("#sidebar-visibility-modal .modal-close").click()
            expect(page.locator("#sidebar-visibility-modal")).to_be_hidden()

            page.locator('.sidebar-item[data-page="gerrit-dashboard"]').click()
            gerrit = self.frame_for(page, "#gerrit-dashboard-frame")
            gerrit.wait_for_function("typeof showSettings === 'function'")
            gerrit.evaluate("showSettings()")
            expect(gerrit.locator("#settingsModal")).to_have_class(re.compile(r"show"))
            gerrit.wait_for_function(
                "document.activeElement?.id === 'settingBaseUrl'"
            )
            gerrit.evaluate("document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape'}))")
            expect(gerrit.locator("#settingsModal")).not_to_have_class(re.compile(r"show"))
        finally:
            page.close()

    def test_iframe_notify_user_reaches_main_shell_from_real_frames(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.locator('.sidebar-item[data-page="redmine-agent"]').click()
            redmine = self.frame_for(page, "#redmine-agent-frame")
            redmine.wait_for_function("typeof notifyUser === 'function'")
            redmine.evaluate("notifyUser('Redmine iframe 通知测试', 'ok', 'success')")
            expect(page.locator(".notification-badge")).to_be_visible()

            page.locator('.sidebar-item[data-page="gerrit-dashboard"]').click()
            gerrit = self.frame_for(page, "#gerrit-dashboard-frame")
            gerrit.wait_for_function("typeof notifyUser === 'function'")
            gerrit.evaluate("notifyUser('Gerrit iframe 通知测试', 'ok', 'success')")
            expect(page.locator(".notification-badge")).to_be_visible()
        finally:
            page.close()

    def test_redmine_dashboard_safe_controls_and_modals(self):
        page = self.new_page()
        def fulfill_redmine(route):
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"success":true,"running":false,"last_result":{},"data":{},"items":[]}',
            )

        page.route("**/api/redmine/**", fulfill_redmine)
        page.route("**/api/redmine-agent/**", fulfill_redmine)
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            page.locator('.sidebar-item[data-page="redmine-agent"]').click()
            expect(page.locator("#redmine-agent-frame").locator("..")).to_have_attribute("data-frame-state", "ready")
            redmine = self.frame_for(page, "#redmine-agent-frame")
            redmine.wait_for_load_state('domcontentloaded')
            redmine.wait_for_function("typeof switchTab === 'function'")

            for tab_name in ["department", "stats", "project", "issues", "runs"]:
                redmine.evaluate("tab => switchTab(tab)", tab_name)
                expect(redmine.locator(f'.tab[data-tab="{tab_name}"]')).to_have_class(re.compile(r"active"))

            redmine.locator('.tab[data-tab="stats"]').focus()
            redmine.locator('.tab[data-tab="stats"]').press("ArrowRight")
            expect(redmine.locator('.tab[data-tab="project"]')).to_have_class(re.compile(r"active"))
            redmine.locator('.tab[data-tab="project"]').press("End")
            expect(redmine.locator('.tab[data-tab="runs"]')).to_have_class(re.compile(r"active"))
            redmine.locator('.tab[data-tab="runs"]').press("Home")
            expect(redmine.locator('.tab[data-tab="department"]')).to_have_class(re.compile(r"active"))

            self.assert_frame_modal_closes_with_escape(redmine, "showAddUserModal()", "#addUserModal")
            self.assert_frame_modal_closes_with_escape(redmine, "showAddDepartmentModal()", "#addDepartmentModal")
            self.assert_frame_modal_closes_with_escape(redmine, "showAddProjectModal()", "#addProjectModal")

            redmine.wait_for_function("typeof setTrendStartDate === 'function'")
            redmine.evaluate("setTrendStartDate('daily', '每日')")
            expect(redmine.locator("#trendStartModal")).to_have_class(re.compile(r"show"))
            self.press_escape_in_frame(redmine)
            expect(redmine.locator("#trendStartModal")).not_to_have_class(re.compile(r"show"))

            redmine.evaluate("refreshCurrentTab()")
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_gerrit_dashboard_safe_controls_and_modals(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            page.locator('.sidebar-item[data-page="gerrit-dashboard"]').click()
            gerrit = self.frame_for(page, "#gerrit-dashboard-frame")
            gerrit.wait_for_function("typeof switchTab === 'function'")

            for tab_name in ["personal", "department", "query"]:
                gerrit.evaluate("tab => switchTab(tab)", tab_name)
                expect(gerrit.locator(f'.tab[data-tab="{tab_name}"]')).to_have_class(re.compile(r"active"))

            gerrit.locator('.tab[data-tab="personal"]').focus()
            gerrit.locator('.tab[data-tab="personal"]').press("ArrowRight")
            expect(gerrit.locator('.tab[data-tab="query"]')).to_have_class(re.compile(r"active"))
            gerrit.locator('.tab[data-tab="query"]').press("Home")
            expect(gerrit.locator('.tab[data-tab="department"]')).to_have_class(re.compile(r"active"))

            self.assert_frame_modal_closes_with_escape(gerrit, "showSettings()", "#settingsModal")
            self.assert_frame_modal_closes_with_escape(gerrit, "showAddPersonalModal()", "#addPersonalModal")
            self.assert_frame_modal_closes_with_escape(gerrit, "showAddDepartmentModal()", "#addDepartmentModal")
            self.assert_frame_modal_closes_with_escape(gerrit, "showAddDepartmentOwnerModal()", "#addDepartmentOwnerModal")

            gerrit.wait_for_function("typeof setTrendStartDate === 'function'")
            gerrit.evaluate("setTrendStartDate('daily', '每日')")
            expect(gerrit.locator("#trendStartModal")).to_have_class(re.compile(r"show"))
            self.press_escape_in_frame(gerrit)
            expect(gerrit.locator("#trendStartModal")).not_to_have_class(re.compile(r"show"))

            gerrit.evaluate("refreshCurrentTab()")
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_gerrit_route_check_reuses_test_page_dialog(self):
        page = self.new_page()
        page_errors = []
        ping_requests = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        page.route(
            "**/api/config/read",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body='{"success":true,"ubuntu_host":"hcq@172.16.14.233"}',
            ),
        )
        page.route(
            "**/api/ssh/ping",
            lambda route: (
                ping_requests.append(route.request.post_data_json),
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=(
                        '{"success":true,"reachable":true,"same_network":true,'
                        '"test_host_ip":"172.16.14.233","client_ip":"172.16.14.88",'
                        '"test_network":"172.16.14.0","client_network":"172.16.14.0",'
                        '"latency":"1ms"}'
                    ),
                ),
            )[-1],
        )
        try:
            self.goto_shell(page)
            page.evaluate(
                """() => {
                    state.clusterMode = false;
                    state.clusterEnabled = false;
                }"""
            )

            page.locator("#check-routing-btn").click()
            expect(page.locator("#route-check-dialog")).to_be_visible()
            test_dialog = page.locator("#route-check-dialog").evaluate(
                """dialog => ({
                    className: dialog.className,
                    contentClass: dialog.firstElementChild.className,
                    title: dialog.querySelector('h3').textContent.trim(),
                    labels: [...dialog.querySelectorAll('label')].map(node => node.textContent.trim()),
                    actions: [...dialog.querySelectorAll('.route-check-actions button')]
                        .map(node => node.textContent.trim())
                })"""
            )
            page.locator("#route-check-dialog .route-check-close").click()
            expect(page.locator("#route-check-dialog")).to_have_count(0)

            page.locator('.sidebar-item[data-page="gerrit-dashboard"]').click()
            gerrit = self.frame_for(page, "#gerrit-dashboard-frame")
            gerrit.wait_for_function("typeof checkGerritRoute === 'function'")
            gerrit.evaluate(
                """() => {
                    const banner = document.getElementById('connBanner');
                    banner.classList.add('show');
                    banner.querySelector('button').click();
                }"""
            )

            expect(page.locator("#route-check-dialog")).to_be_visible()
            gerrit_dialog = page.locator("#route-check-dialog").evaluate(
                """dialog => ({
                    className: dialog.className,
                    contentClass: dialog.firstElementChild.className,
                    title: dialog.querySelector('h3').textContent.trim(),
                    labels: [...dialog.querySelectorAll('label')].map(node => node.textContent.trim()),
                    actions: [...dialog.querySelectorAll('.route-check-actions button')]
                        .map(node => node.textContent.trim())
                })"""
            )
            self.assertEqual(gerrit_dialog, test_dialog)
            expect(gerrit.locator("#routeCheckModal")).not_to_have_class(
                re.compile(r"\bshow\b")
            )
            expect(page.locator("#test-host-ip")).to_have_value("172.16.14.233")
            page.locator("#client-ip").fill("172.16.14.88")
            page.locator("#ping-test-btn").click()
            expect(page.locator("#ping-result")).to_contain_text("连通性测试通过")
            self.assertEqual(
                ping_requests,
                [{
                    "test_host_ip": "172.16.14.233",
                    "client_ip": "172.16.14.88",
                }],
            )
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_auxiliary_dashboards_safe_buttons_do_not_throw(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            page.goto(f"{self.base_url}/gms-update-center", wait_until="domcontentloaded")
            page.wait_for_selector("button")
            for tab_name in ["changes", "artifacts", "packages", "requirements", "mainline", "exemptions", "patch", "critical"]:
                page.evaluate("tab => setTab(tab)", tab_name)
                expect(page.locator(f'button[data-tab="{tab_name}"]')).to_have_class(re.compile(r"active"))
                page.evaluate("reload(true)")
                page.evaluate("page(1)")
                page.evaluate("page(-1)")

            page.goto(f"{self.base_url}/gms-update-center?tab=exemptions", wait_until="domcontentloaded")
            page.wait_for_selector("button")
            page.evaluate("reload(true)")
            page.evaluate("page(1)")
            page.evaluate("page(-1)")

            page.goto(f"{self.base_url}/automation", wait_until="domcontentloaded")
            page.locator('html[data-initial-data-state="settled"]').wait_for()
            page.locator('button[data-workflow="runs"]').click()
            status_filter = page.locator('#history-status-runs')
            expect(status_filter).to_be_visible()
            for status in ['queued', 'testing', 'completed', '']:
                def matches_filter(request, expected=status):
                    url = urlsplit(request.url)
                    return (
                        request.method == 'GET'
                        and url.path == '/api/automation/runs'
                        and parse_qs(url.query).get('status', [''])[0] == expected
                    )

                with page.expect_request(matches_filter):
                    status_filter.select_option(status)
                expect(status_filter).to_have_value(status)
                self.assertEqual(parse_qs(urlsplit(page.url).query).get('status', [''])[0], status)
            page.evaluate("loadAll()")

            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_ats_loading_text_stays_below_orbit_during_header_and_data_load(self):
        page = self.new_page()
        try:
            scripts, requests = [], []
            self.goto_shell(page)
            page.route("**/automation/page.js*", lambda route: scripts.append(route))
            page.route("**/api/automation/runs?*", lambda route: requests.append(route))
            page.evaluate("switchPage('automation')")
            shell = page.locator("#page-automation")
            expect(shell).to_have_attribute("data-layout-state", "painted")
            expect(shell.locator(".embedded-frame-shell")).to_have_attribute("data-frame-progress", "visible")

            def check_position(bar, label):
                expect(bar).to_be_visible()
                expect(label).to_be_visible()
                orbit, text = bar.bounding_box(), label.bounding_box()
                self.assertAlmostEqual(orbit["x"] + orbit["width"] / 2, text["x"] + text["width"] / 2, delta=2)
                self.assertGreater(text["y"], orbit["y"] + orbit["height"])

            check_position(shell.locator(".embedded-frame-skeleton-bar"), shell.locator(".embedded-frame-skeleton .loading-orbit-text"))
            self.assertTrue(scripts)
            scripts.pop().continue_()
            expect(shell.locator(".embedded-frame-loading")).to_be_hidden()
            frame = page.frame_locator("#automation-frame")
            stage = frame.locator("#task-list-empty .loading-orbit--stage")
            check_position(stage.locator(".loading-orbit-bar"), stage.locator(".loading-orbit-text"))
            for _ in range(50):
                if requests:
                    break
                page.wait_for_timeout(100)
            self.assertTrue(requests)
            requests.pop().fulfill(status=503, json={"success": False, "error": "任务服务暂不可用"})
            expect(stage).to_have_count(0)
            expect(frame.locator("#task-list-empty-message")).to_contain_text("加载失败")
            page.route("**/api/automation/runs?*", lambda route: route.fulfill(
                json={"success": True, "data": {"items": []}},
            ))
            self.frame_for(page, "#automation-frame").evaluate("loadRuns()")
            expect(frame.locator("#task-list-empty-message")).to_have_text("暂无自动化任务")
        finally:
            page.close()

    def test_redmine_tab_loading_stage_center_matches_shell_skeleton(self):
        """首帧布局不等待业务接口，交接时加载动画圆心保持一致。"""
        page = self.new_page()
        try:
            pending_api = []
            pending_document = []
            page.route("**/api/redmine-agent/**", lambda route: pending_api.append(route))
            page.route(re.compile(r"/redmine-agent(?:\?.*)?$"), lambda route: pending_document.append(route))
            self.goto_shell(page)
            page.evaluate("switchPage('redmine-agent', null)")
            expect(page.locator("#redmine-agent-frame")).to_be_attached()
            for _ in range(60):
                if pending_document:
                    break
                page.wait_for_timeout(100)
            self.assertTrue(pending_document, "Redmine iframe document request missing")

            shell_geometry = page.evaluate(
                """() => {
                    const frame = document.querySelector('#redmine-agent-frame');
                    const shell = frame.closest('.embedded-frame-shell');
                    const bar = shell.querySelector('.embedded-frame-skeleton-bar')
                        .getBoundingClientRect();
                    const text = shell.querySelector('.loading-orbit-text');
                    const viewport = frame.getBoundingClientRect();
                    return {
                        frameState: shell.dataset.frameState,
                        bar: {x: bar.x, y: bar.y, width: bar.width, height: bar.height},
                        textLineHeight: text ? getComputedStyle(text).lineHeight : '',
                        viewportCenterX: viewport.x + viewport.width / 2,
                    };
                }"""
            )
            self.assertEqual(shell_geometry["frameState"], "loading", shell_geometry)
            for route in pending_document:
                route.continue_()
            expect(page.locator("#redmine-agent-frame").locator("..")).to_have_attribute("data-frame-state", "ready")
            frame = self.frame_for(page, "#redmine-agent-frame")
            expect(frame.locator(".workspace-tabs")).to_be_visible()
            expect(frame.locator("#refreshBtn")).to_be_visible()
            expect(frame.locator(".loading-orbit--stage .loading-orbit-bar")).to_be_visible()
            self.assertTrue(pending_api, "Business requests must still be pending")
            stage_box = frame.query_selector(
                ".loading-orbit--stage .loading-orbit-bar"
            ).bounding_box()
            stage_text_line_height = frame.evaluate(
                """() => getComputedStyle(
                    document.querySelector('.loading-orbit--stage .loading-orbit-text')
                ).lineHeight"""
            )
            scrollbar_width = frame.evaluate(
                "window.innerWidth - document.documentElement.clientWidth"
            )
            frame_debug = frame.evaluate(
                """() => ({
                    innerWidth: window.innerWidth,
                    clientWidth: document.documentElement.clientWidth,
                    scrollbarWidthProp: getComputedStyle(document.documentElement).scrollbarWidth,
                    stageWidth: document.querySelector('.loading-orbit--stage')
                        .getBoundingClientRect().width,
                })"""
            )

            stage_center = (
                stage_box["x"] + stage_box["width"] / 2,
                stage_box["y"] + stage_box["height"] / 2,
            )
            skeleton_center = (
                shell_geometry["bar"]["x"] + shell_geometry["bar"]["width"] / 2,
                shell_geometry["bar"]["y"] + shell_geometry["bar"]["height"] / 2,
            )
            context = (
                f"shell={shell_geometry} stage={stage_box} "
                f"scrollbar={scrollbar_width} frame_debug={frame_debug}"
            )
            # 骨架屏（shell 侧）↔ 舞台（iframe 侧）：切 Tab 瞬间圆心零位移。
            self.assertAlmostEqual(
                skeleton_center[0], stage_center[0], delta=0.6,
                msg=f"交接瞬间圆心横向偏移: {context}",
            )
            self.assertAlmostEqual(
                skeleton_center[1], stage_center[1], delta=0.6,
                msg=f"交接瞬间圆心纵向偏移: {context}",
            )
            # 动画统一按完整视口居中，独立于内容列的滚动条预留量。
            self.assertAlmostEqual(
                stage_center[0], shell_geometry["viewportCenterX"], delta=0.6,
                msg=f"舞台与完整视口圆心横向偏移: {context}",
            )
            self.assertAlmostEqual(
                shell_geometry["bar"]["width"], stage_box["width"], delta=1,
                msg=f"星轨尺寸不一致: {context}",
            )
            self.assertEqual(shell_geometry["textLineHeight"], stage_text_line_height, shell_geometry)
            # Exercise another fixed tab before any initial statistics response.
            frame.get_by_role("tab", name="部门看板").click()
            expect(frame.get_by_role("tab", name="部门看板")).to_have_attribute("aria-selected", "true")
        finally:
            page.close()

    def test_embedded_view_read_scopes_cancel_on_replacement_and_navigation(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('gerrit-dashboard')")
            frame = self.frame_for(page, "#gerrit-dashboard-frame")
            frame.wait_for_function("Boolean(window.GmsEmbeddedWorkspace?.beginViewRequest)")
            result = frame.evaluate("""() => {
                const lifecycle = GmsEmbeddedWorkspace;
                lifecycle.activateView('scope-a');
                const first = lifecycle.beginViewRequest('scope-a', 'list');
                const independent = lifecycle.beginViewRequest('scope-a', 'summary');
                const second = lifecycle.beginViewRequest('scope-a', 'list');
                lifecycle.finishViewRequest('list', first);
                const replacement = first.aborted && !second.aborted && !independent.aborted;
                const completed = lifecycle.beginViewRequest('scope-a', 'completed');
                lifecycle.finishViewRequest('completed', completed);
                lifecycle.activateView('scope-b');
                const retired = second.aborted && independent.aborted && !completed.aborted;
                const rejected = lifecycle.beginViewRequest('scope-a').aborted;
                const current = lifecycle.beginViewRequest('scope-b');
                window.__lifecycleTestSignal = current;
                return {replacement, retired, rejected, current: !current.aborted};
            }""")
            self.assertEqual(result, {"replacement": True, "retired": True, "rejected": True, "current": True})
            page.evaluate("switchPage('notes')")
            frame.wait_for_function("window.__lifecycleTestSignal.aborted")
        finally:
            page.close()

    def test_ats_reads_cancel_on_replacement_and_pane_switch(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('automation')")
            frame = self.frame_for(page, "#automation-frame")
            frame.wait_for_function("typeof withAtsRead === 'function' && typeof atsInitialFlight !== 'undefined' && ['settled', 'error', 'cancelled'].includes(document.documentElement.dataset.initialDataState)")
            result = frame.evaluate("""async () => {
                await atsInitialFlight;
                switchWorkflowPane('runs', {load: false});
                let first, second, completed;
                const wait = signal => new Promise(resolve =>
                    signal.addEventListener('abort', resolve, {once: true}));
                const pending = withAtsRead('trace', undefined, signal => {
                    first = signal;
                    return wait(signal);
                });
                const replacement = withAtsRead('trace', undefined, signal => {
                    second = signal;
                    return wait(signal);
                });
                await pending;
                await withAtsRead('finished', undefined, signal => { completed = signal; });
                let listSignal;
                const list = withAtsRead('runs', undefined, signal => {
                    listSignal = signal;
                    return wait(signal);
                });
                const replaced = first.aborted && !second.aborted;
                switchWorkflowPane('plans', {load: false});
                const outcomes = await Promise.all([replacement, list]);
                return {replaced, retired: second.aborted && listSignal.aborted,
                        completed: !completed.aborted, cancelled: outcomes.every(value => value === false)};
            }""")
            self.assertEqual(result, {"replaced": True, "retired": True, "completed": True, "cancelled": True})
        finally:
            page.close()

    def test_hard_reload_renders_first_workspace_tab_before_page_script(self):
        for workspace, script_path, key, saved, private in (
            ("redmine-agent", "/redmine-agent/assets/page.js", "redmineLastTab", "issues", False),
            ("cluster", "/cluster/page.js", "gms_cluster_active_tab", "management", False),
            ("gerrit-dashboard", "/gerrit-dashboard/page.js", "gerritCurrentTab", "query", True),
            ("automation", "/automation/page.js", "gms_automation_workflow_pane", "plans", True),
            ("devices-console", "/devices-console/page.js", "gms_serial_console_workspace_v1", json.dumps({
                "portKeys": ["ttyUSB0"], "activeView": "console", "activeKey": "ttyUSB0",
            }), True),
        ):
            with self.subTest(workspace=workspace):
                page = self.new_page()
                held_dialog = []
                held_page = []
                try:
                    self.goto_shell(page)
                    if workspace == "devices-console":
                        page.route("**/api/devices/console/ports", lambda route: route.fulfill(json={
                            "success": True, "data": {"ports": [{
                                "port_key": "ttyUSB0", "devname": "/dev/ttyUSB0", "online": True,
                                "binding": {"label": "Test serial port", "baudrate": 115200},
                            }]},
                        }))
                    selector = f"#{workspace}-frame"
                    page.evaluate("name => switchPage(name)", workspace)
                    expect(page.locator(selector).locator("..")).to_have_attribute("data-frame-state", "ready")
                    frame = self.frame_for(page, selector)
                    if workspace == "devices-console":
                        frame.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
                    frame.evaluate("""args => {
                        const [key, value, privateKey] = args;
                        (privateKey ? gmsPrivateSessionStorage : sessionStorage).setItem(key, value);
                    }""", [key, saved, private])
                    shortcut_target = frame if private else page
                    shortcut_target.evaluate("""() => window.dispatchEvent(new KeyboardEvent('keydown', {
                        key: 'R', ctrlKey: true, shiftKey: true, bubbles: true
                    }))""")
                    page.route(
                        "**/static/js/modal-lifecycle.js?*",
                        lambda route, _request, held_dialog=held_dialog: (
                            held_dialog.append(route) if route.request.frame.parent_frame else route.fallback()
                        ),
                    )
                    page.route(
                        "**" + script_path + "?*",
                        lambda route, _request, held_page=held_page: held_page.append(route),
                    )
                    page.reload(wait_until="domcontentloaded")

                    tabs = page.frame_locator(selector).locator("header .workspace-tabs")
                    first = tabs.locator('[role="tab"]').first
                    expect(tabs).to_be_visible()
                    expect(first).to_have_attribute("aria-selected", "true")
                    expect(page.locator(selector).locator("..")).to_have_attribute("data-frame-state", "loading")
                    expect(page.locator(f"#page-{workspace}")).to_have_attribute("data-layout-state", "painted")
                    for routes in (held_dialog, held_page):
                        for _ in range(50):
                            if routes:
                                break
                            page.wait_for_timeout(100)
                        self.assertTrue(routes, "The iframe script must still be intercepted")
                        expect(tabs).to_be_visible()
                        for route in routes:
                            route.continue_()
                    expect(page.locator(selector).locator("..")).to_have_attribute("data-frame-state", "ready")
                    frame = self.frame_for(page, selector)
                    self.assertTrue(frame.evaluate("window.gmsForceFirstTab"))
                    expect(first).to_have_attribute("aria-selected", "true")
                    if workspace == "devices-console":
                        expect(frame.locator(".console-tab")).to_have_count(1)
                        expect(first).to_have_attribute("aria-selected", "true")
                finally:
                    page.close()

    def test_plain_reload_paints_the_restored_tab_before_page_script(self):
        """F5 on a non-default tab must not flash the HTML default tab first.

        The header is revealed before the deferred page scripts run, so the
        first-paint tab has to be resolved by the header boot script for the
        Redmine, Gerrit and ATS workspaces.
        """
        for workspace, page_script, storage_key, private, saved, default, panel, initial_global, dataset in (
            ("redmine-agent", "/redmine-agent/assets/page.js", "redmineLastTab", True, "project",
             "stats", "#tab-project", "__redmineInitialTab", "redmineInitialTab"),
            ("gerrit-dashboard", "/gerrit-dashboard/page.js", "gerritCurrentTab", True, "department",
             "personal", "#tab-department", "__gerritInitialTab", "gerritInitialTab"),
            ("automation", "/automation/page.js", "gms_automation_workflow_pane", True, "plans",
             "runs", "#workflow-pane-plans", "__automationInitialPane", "automationInitialPane"),
        ):
            with self.subTest(workspace=workspace):
                page = self.new_page()
                held_page = []
                try:
                    self.goto_shell(page)
                    page.evaluate("name => switchPage(name)", workspace)
                    selector = f"#{workspace}-frame"
                    expect(page.locator(selector).locator("..")).to_have_attribute("data-frame-state", "ready")
                    frame = self.frame_for(page, selector)
                    # Every workspace keeps its last tab in the identity-scoped
                    # private store; its own switch code owns that key.
                    frame.evaluate(
                        "args => (args[2] ? gmsPrivateSessionStorage : sessionStorage).setItem(args[0], args[1])",
                        [storage_key, saved, private],
                    )
                    page.route("**" + page_script + "?*", lambda route, _request, held_page=held_page: held_page.append(route))
                    page.reload(wait_until="domcontentloaded")
                    frame = self.frame_for(page, selector)

                    tabs = page.frame_locator(selector).locator("header .workspace-tabs")
                    restored = saved
                    selected = tabs.locator(f'[data-tab="{restored}"], [data-workflow="{restored}"]')
                    html_default = tabs.locator(f'[data-tab="{default}"], [data-workflow="{default}"]')
                    expect(tabs).to_be_visible()
                    for _ in range(50):
                        if held_page:
                            break
                        page.wait_for_timeout(100)
                    self.assertTrue(held_page, "The page script must still be intercepted")
                    if workspace == "automation":
                        shell = page.locator(selector).locator("..")
                        expect(shell.locator(".embedded-frame-skeleton")).to_be_visible()
                        expect(shell.locator(".embedded-frame-loading-chip")).to_be_hidden()
                        expect(shell.locator(".embedded-frame-loading-spinner")).to_have_count(0)
                        expect(frame.locator("#plan-list-empty .loading-orbit")).to_have_count(1)
                        expect(frame.locator("#plan-list-empty-message")).to_be_hidden()
                    # Header and pane follow the saved tab before the page script ran.
                    expect(selected).to_have_attribute("aria-selected", "true")
                    expect(html_default).to_have_attribute("aria-selected", "false")
                    expect(page.locator(f"#page-{workspace}")).to_have_attribute("data-layout-state", "painted")
                    self.assertEqual(frame.evaluate(f"window.{initial_global}"), restored)
                    pane_visibility = frame.evaluate("""args => ({
                        restored: getComputedStyle(document.querySelector(args[0])).display,
                        default: getComputedStyle(document.querySelector(args[1])).display,
                        initial: document.documentElement.dataset[args[2]] || '',
                    })""", [panel, panel.replace(restored, default), dataset])
                    self.assertNotEqual(pane_visibility["restored"], "none")
                    self.assertEqual(pane_visibility["default"], "none")
                    self.assertEqual(pane_visibility["initial"], restored)

                    for route in held_page:
                        route.continue_()
                    expect(page.locator(selector).locator("..")).to_have_attribute("data-frame-state", "ready")
                    frame.wait_for_function("document.documentElement.dataset.layoutState === 'ready'")
                    expect(selected).to_have_attribute("aria-selected", "true")
                    self.assertTrue(frame.evaluate(
                        "selector => document.querySelector(selector).classList.contains('active')", panel))
                    # The first-paint override is gone once the page script owns the tabs.
                    self.assertEqual(frame.evaluate(f"document.documentElement.dataset.{dataset} || ''"), "")
                finally:
                    page.close()

    def test_embedded_layout_ready_while_initial_business_requests_are_pending(self):
        """Fixed headers must not depend on a successful business response."""
        for workspace, api_path, tab_selector in (
            ("redmine-agent", "redmine-agent", ".workspace-tabs"),
            ("gerrit-dashboard", "gerrit-dashboard", ".workspace-tabs"),
            ("automation", "automation", ".workspace-header:not(.workspace-header--content) > .workspace-tabs"),
            ("devices-console", "devices/console", "#console-view-tabs"),
            ("cluster", "cluster", ".workspace-tabs"),
        ):
            with self.subTest(workspace=workspace):
                page = self.new_page()
                pending = []
                try:
                    page.route(
                        "**/api/" + api_path + "/**",
                        lambda route, _request, pending=pending: pending.append(route),
                    )
                    self.goto_shell(page)
                    page.evaluate("name => switchPage(name, null)", workspace)
                    selector = "#" + workspace + "-frame"
                    page.wait_for_function(
                        "selector => document.querySelector(selector).closest('.embedded-frame-shell').dataset.frameState === 'ready'",
                        arg=selector,
                    )
                    frame = self.frame_for(page, selector)
                    expect(frame.locator(tab_selector)).to_be_visible()
                    frame.wait_for_function("document.documentElement.dataset.layoutState === 'ready'")
                    frame.wait_for_function("document.documentElement.dataset.initialDataState === 'loading'")
                    for _ in range(50):
                        if pending:
                            break
                        page.wait_for_timeout(100)
                    self.assertTrue(pending, "The business request must remain unresolved")
                    header = frame.locator(tab_selector)
                    before = header.bounding_box()
                    page.wait_for_timeout(300)
                    after = header.bounding_box()
                    for key in ("x", "y", "width", "height"):
                        self.assertAlmostEqual(before[key], after[key], delta=1)
                finally:
                    page.close()

    def test_cluster_initial_loading_skeleton_stays_in_panel(self):
        """The management loading skeleton must not overflow its viewport."""
        page = self.new_page()
        try:
            page.route("**/api/cluster/**", lambda route: None)
            self.goto_shell(page)
            page.evaluate("switchPage('cluster', null)")
            frame = self.frame_for(page, "#cluster-frame")
            frame.wait_for_selector("#workers .cluster-loading-message", state="attached")
            # The loading rows are static markup; the tab switch API is defined
            # by the page scripts, which may execute after the rows are parsed.
            frame.wait_for_function("typeof selectClusterDashboardTab === 'function'")
            geometry = frame.evaluate(
                """() => {
                    const pane = document.getElementById('tab-management');
                    if (pane.hidden && typeof selectClusterDashboardTab === 'function') {
                        selectClusterDashboardTab('management', {persist: false});
                    }
                    const workers = document.getElementById('workers').getBoundingClientRect();
                    const label = document.querySelector('#workers .cluster-loading-message')
                        .getBoundingClientRect();
                    return {
                        viewportWidth: window.innerWidth,
                        workersLeft: workers.left,
                        workersRight: workers.right,
                        workersWidth: workers.width,
                        labelHeight: label.height,
                        bodyOverflow: document.documentElement.scrollWidth - window.innerWidth,
                    };
                }"""
            )
            self.assertGreater(geometry["workersWidth"], 0, geometry)
            self.assertGreater(geometry["labelHeight"], 0, geometry)
            self.assertGreaterEqual(geometry["workersLeft"], -1, geometry)
            self.assertLessEqual(geometry["workersRight"], geometry["viewportWidth"] + 1, geometry)
            self.assertLessEqual(geometry["bodyOverflow"], 1, geometry)
        finally:
            page.close()

