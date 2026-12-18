"""Agent access, enrollment UI and platform quick actions."""

import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeAgentTests(RuntimeUiHarness):
    def test_agent_execution_timeline_uses_shared_spacing(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.locator("#agent-steps").wait_for(state="visible")
            for width, height in ((1920, 1080), (1792, 856), (850, 900)):
                with self.subTest(width=width):
                    page.set_viewport_size({"width": width, "height": height})
                    geometry = page.evaluate("""async () => {
                        await document.fonts.ready;
                        renderAgentSteps({session_id: 'timeline-geometry', status: 'idle',
                            steps: Array.from({length: 18}, (_, i) => ({
                                title: '搜索外部知识源', status: i === 17 ? 'done' : 'warning',
                                detail: '查询到知识记录。外部网页规范：保留可用全文检索。',
                                created_at: '2026-11-30T06:00:00Z', duration_seconds: 4
                            }))});
                        const list = document.getElementById('agent-steps');
                        const header = document.querySelector('.agent-run-header');
                        const steps = [...list.querySelectorAll('.agent-step')];
                        const last = steps.at(-1);
                        const marker = last.querySelector('.agent-step-marker');
                        const card = last.querySelector('.agent-step-card');
                        const pads = node => {
                            const s = getComputedStyle(node);
                            return ['Top', 'Right', 'Bottom', 'Left'].map(
                                side => parseFloat(s['padding' + side]));
                        };
                        const rect = node => node.getBoundingClientRect();
                        list.scrollTop = 0;
                        const firstInset = rect(steps[0]).top - rect(list).top;
                        list.scrollTop = list.scrollHeight;
                        return {
                            list: pads(list), card: pads(card), header: pads(header),
                            gap: rect(last).top - rect(steps.at(-2)).bottom,
                            markerGap: rect(card).left - rect(marker).right,
                            radius: parseFloat(getComputedStyle(card).borderTopLeftRadius),
                            firstInset,
                            bottomInset: rect(list).bottom - rect(last).bottom,
                            leftInset: rect(marker).left - rect(list).left,
                            rightInset: rect(list).left + list.clientWidth - rect(card).right,
                            overflow: list.scrollHeight > list.clientHeight,
                            horizontalOverflow: list.scrollWidth > list.clientWidth + 1,
                            lastConnector: getComputedStyle(last, '::before').content,
                        };
                    }""")
                    self.assertEqual(geometry["list"], [8] * 4, geometry)
                    self.assertEqual(geometry["card"], [8] * 4, geometry)
                    self.assertEqual(geometry["header"], [6, 8, 6, 8], geometry)
                    self.assertEqual(geometry["radius"], 6, geometry)
                    for key in ("gap", "markerGap", "firstInset", "bottomInset", "leftInset", "rightInset"):
                        self.assertAlmostEqual(geometry[key], 8, delta=1)
                    self.assertTrue(geometry["overflow"], geometry)
                    self.assertFalse(geometry["horizontalOverflow"], geometry)
                    self.assertEqual(geometry["lastConnector"], "none")
        finally:
            page.close()

    def test_agent_composer_uses_shared_spacing(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            for width, height in ((1920, 1080), (1792, 856), (850, 900)):
                with self.subTest(width=width):
                    page.set_viewport_size({"width": width, "height": height})
                    geometry = page.locator(".agent-composer").evaluate("""async node => {
                        await document.fonts.ready;
                        const input = node.querySelector('#agent-input');
                        const actions = node.querySelector('.agent-send-actions');
                        const a = node.getBoundingClientRect();
                        const b = input.getBoundingClientRect();
                        const c = actions.getBoundingClientRect();
                        const style = getComputedStyle(node);
                        const textStyle = getComputedStyle(input);
                        const pads = s => ['Top', 'Right', 'Bottom', 'Left'].map(
                            side => parseFloat(s['padding' + side]));
                        return {
                            outer: pads(style), inner: pads(textStyle),
                            gap: c.left - b.right,
                            actionGap: parseFloat(getComputedStyle(actions).rowGap),
                            left: b.left - a.left, right: a.right - c.right,
                            top: b.top - c.top, bottom: b.bottom - c.bottom,
                            radius: parseFloat(textStyle.borderTopLeftRadius),
                        };
                    }""")
                    self.assertEqual(geometry["outer"], [8] * 4, geometry)
                    self.assertEqual(geometry["inner"], [6, 4, 6, 4], geometry)
                    self.assertAlmostEqual(geometry["gap"], 8 if width > 900 else 6, delta=1)
                    self.assertEqual(geometry["actionGap"], 8)
                    self.assertAlmostEqual(geometry["left"], 8, delta=1)
                    self.assertAlmostEqual(geometry["right"], 8, delta=1)
                    self.assertAlmostEqual(geometry["top"], 0, delta=1)
                    self.assertAlmostEqual(geometry["bottom"], 0, delta=1)
                    self.assertEqual(geometry["radius"], 6)
        finally:
            page.close()

    def test_short_agent_and_sdk_tables_have_no_reserved_blank_rows(self):
        page = self.new_page()
        tokens = [{"id": "agt_geometry_1", "name": "fixture-one", "scopes": ["devices.read"]},
                  {"id": "agt_geometry_2", "name": "fixture-two", "scopes": ["devices.read"]}]
        sources = [{"source_id": "sdk-geometry-1", "provider": "ssh_git", "android_version": "16"},
                   {"source_id": "sdk-geometry-2", "provider": "ssh_git", "android_version": "17"}]
        payloads = {"tokens": tokens}
        page.route("**/api/auth/agent-tokens", lambda route: route.fulfill(
            json={"success": True, "tokens": payloads["tokens"]}))
        page.route("**/api/sdk/sources", lambda route: route.fulfill(
            json={"success": True, "data": {"sources": sources}}))
        page.route("**/api/sdk/manage/sources?*", lambda route: route.fulfill(
            json={"success": True, "data": {"sources": sources}}))
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('users')")
            self.close_initial_modals(page)
            page.locator("#agent-access-tab").click()
            expect(page.locator("#agent-access-tokens tr")).to_have_count(2)
            expect(page.locator("#agent-access-tokens")).to_contain_text("fixture-two")
            for panel, tbody in (("#agent-access-panel", "#agent-access-tokens"),
                                 ("#sdk-config-panel", "#agent-sdk-sources-tbody")):
                if panel == "#sdk-config-panel":
                    page.evaluate("usersViewSwitch('sdk')")
                    expect(page.locator(tbody)).to_contain_text("sdk-geometry-2")
                for width in (1920, 1792, 1440, 1024):
                    page.set_viewport_size({"width": width, "height": 900})
                    for count in (2, 1, 0, 2):
                        with self.subTest(panel=panel, width=width, records=count):
                            if panel == "#agent-access-panel":
                                page.evaluate("items => agentAccessRenderTokens(items)", tokens[:count])
                            else:
                                page.evaluate("items => sdkConfigRenderSources(document.getElementById('agent-sdk-sources-tbody'), items)", sources[:count])
                            table = page.locator(panel + " .agent-access-table")
                            expect(table.locator("tbody tr")).to_have_count(max(1, count))
                            self.assertEqual(table.locator("tbody tr").evaluate_all(
                                """rows => rows.filter(row => !row.textContent.trim()
                                    && !row.querySelector('button,input,select,svg,a')).length"""
                            ), 0)
                            metrics = table.evaluate("""el => {
                                const wrap = el.parentElement;
                                const last = el.tBodies[0].rows[el.tBodies[0].rows.length - 1];
                                const heading = el.tHead.rows[0].cells[el.tHead.rows[0].cells.length - 1];
                                const range = document.createRange();
                                range.selectNodeContents(heading);
                                const h = heading.getBoundingClientRect(), label = range.getBoundingClientRect();
                                const widths = [...el.tHead.rows[0].cells].map(cell => cell.getBoundingClientRect().width);
                                return {widths, tableWidth:el.getBoundingClientRect().width,
                                        wrapWidth:wrap.clientWidth, wrapScrollWidth:wrap.scrollWidth,
                                        blank:wrap.clientHeight - el.getBoundingClientRect().height,
                                        lastRowBottomDelta:el.getBoundingClientRect().bottom - last.getBoundingClientRect().bottom,
                                        headingCenterDelta:Math.abs((h.left + h.right - label.left - label.right) / 2),
                                        empty:last.querySelector('td[colspan]')?.textContent.trim() || '',
                                        actionBudget:parseFloat(getComputedStyle(heading).getPropertyValue('--ui-action-width-short'))
                                            + parseFloat(getComputedStyle(heading).paddingLeft) + parseFloat(getComputedStyle(heading).paddingRight) + 2,
                                        actionsFit:[...el.tBodies[0].querySelectorAll('.ui-table-actions button')].every(button => {
                                            const rect=button.getBoundingClientRect(), cell=button.closest('td').getBoundingClientRect();
                                            return rect.left >= cell.left - 1 && rect.right <= cell.right + 1 &&
                                                button.scrollWidth <= button.clientWidth + 1 && getComputedStyle(button).whiteSpace === 'nowrap';
                                        })};
                            }""")
                            self.assertTrue(metrics["actionsFit"], metrics)
                            self.assertLessEqual(metrics["blank"], 2, metrics)
                            self.assertLessEqual(metrics["lastRowBottomDelta"], 2, metrics)
                            self.assertLessEqual(metrics["headingCenterDelta"], 1, metrics)
                            if panel == "#agent-access-panel":
                                widths = metrics["widths"]
                                self.assertAlmostEqual(widths[4], 340, delta=1, msg=str(metrics))
                                self.assertGreaterEqual(widths[1], 179, metrics)
                                self.assertGreaterEqual(widths[7], 149, metrics)
                                if width >= 1792:
                                    self.assertGreater(widths[0], 120, metrics)
                                    self.assertGreater(widths[5], 110, metrics)
                                    self.assertGreater(widths[7], 150, metrics)
                                self.assertLessEqual(widths[2], 77, metrics)
                                self.assertLessEqual(widths[3], 89, metrics)
                                self.assertAlmostEqual(widths[10], metrics["actionBudget"], delta=1, msg=str(metrics))
                                if width >= 1792:
                                    self.assertLessEqual(metrics["wrapScrollWidth"], metrics["wrapWidth"] + 1, metrics)
                            if count == 0:
                                self.assertTrue(metrics["empty"], metrics)
                            else:
                                self.assertFalse(metrics["empty"], metrics)
        finally:
            page.close()

    def test_sdk_first_load_keeps_toolbar_and_table_stationary(self):
        page = self.new_page()
        pending = []
        sources = [{"source_id": f"sdk-layout-{version}", "provider": "ssh_git",
                    "android_version": str(version)} for version in (14, 15, 16, 17)]
        try:
            self.goto_shell(page)
            page.set_viewport_size({"width": 1792, "height": 900})
            page.evaluate("() => { state.elevated = true; state.elevatedUntil = Date.now() + 300000; }")
            page.route("**/api/sdk/sources", lambda route: pending.append(route))
            page.route("**/api/sdk/manage/sources?*", lambda route: pending.append(route))
            page.evaluate("switchPage('users')")
            self.close_initial_modals(page)
            page.evaluate("usersViewSwitch('list')")
            page.locator("#sdk-config-tab").click()
            panel = page.locator("#sdk-config-panel")
            expect(panel.locator("#agent-sdk-stat-row")).to_have_attribute("aria-busy", "true")
            expect(panel.locator("#agent-sdk-stat-row .page-stat-card")).to_have_count(1)
            def geometry():
                return panel.evaluate("""root => {
                    const rect = selector => {
                        const r = root.querySelector(selector).getBoundingClientRect();
                        return {top:r.top, height:r.height};
                    };
                    return {stats:rect('#agent-sdk-stat-row'),
                            toolbar:rect('.agent-access-toolbar'),
                            table:rect('.agent-access-table-wrap'),
                            refresh:rect('#agent-sdk-sources-refresh')};
                }""")
            before = geometry()
            row_height = panel.evaluate("root => parseFloat(getComputedStyle(root).getPropertyValue('--ui-table-row-height'))")
            self.assertEqual(before["stats"]["height"], 80)
            expect(panel.locator("#agent-sdk-sources-refresh")).to_be_disabled()
            expect(panel.locator("#agent-sdk-sources-refresh")).to_have_text("刷新中")
            # Pump Playwright events until both deliberately deferred reads arrive.
            for _ in range(100):
                if len(pending) >= 2:
                    break
                page.wait_for_timeout(20)
            self.assertEqual(len(pending), 2)
            for route in pending:
                route.fulfill(json={"success": True, "data": {"sources": sources}})
            expect(panel.locator("#agent-sdk-stat-row")).to_have_attribute("aria-busy", "false")
            expect(panel.locator("#agent-sdk-stat-row .page-stat-card")).to_have_count(5)
            expect(panel.locator("#agent-sdk-sources-tbody tr")).to_have_count(4)
            expect(panel.locator('#agent-sdk-sources-refresh')).to_be_enabled()
            expect(panel.locator('#agent-sdk-sources-refresh')).to_have_text('刷新')
            after = geometry()
            for part in before:
                for prop in before[part]:
                    # Intrinsic tables grow with actual rows, not reserved blank rows.
                    expected = before[part][prop]
                    if part == "table" and prop == "height":
                        expected += (len(sources) - 1) * row_height
                    self.assertAlmostEqual(expected, after[part][prop], delta=1,
                                           msg=f"{part}/{prop}: {before} -> {after}")
        finally:
            page.close()

    def test_sdk_version_card_renders_literal_text(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            version = "<em>Android</em> & preview"
            page.evaluate("version => sdkConfigRenderStats([{android_version: version}])", version)
            label = page.locator("#agent-sdk-stat-row .page-stat-label").last
            expect(label).to_have_text(version)
            expect(label.locator("*")).to_have_count(0)
        finally:
            page.close()

    def test_agent_access_panel_renders_real_scopes_after_delayed_auth(self):
        """真实浏览器验收。

        - 非管理员登录态经 gms:auth-ready 事件补发（慢登录/重登路径）：入口立即显示；
        - 非管理员点击入口时弹出管理员验证，验证成功后才进入管理面板；
        - 真实登录 + 真实 /api/auth/agent-scopes 契约（{scope: 描述} 对象）：
          权限复选框按对象键渲染并保留默认勾选集。
        """
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda error: page_errors.append(error))
        try:
            # Use a real ordinary account, not a fabricated state.currentUser
            # that can be replaced by the in-flight authenticated status request.
            username = "agent-access-" + os.urandom(4).hex()
            password = "Fixture-password-2026!"
            account = page.request.post(f"{self.base_url}/api/auth/users", data={
                "username": username, "password": password, "role": "user",
            })
            self.assertTrue(account.ok, account.text())
            login = page.request.post(f"{self.base_url}/api/auth/login", data={
                "username": username, "password": password,
            })
            self.assertTrue(login.ok, login.text())
            page.goto(self.base_url, wait_until="domcontentloaded")
            page.wait_for_function("state.authReady && state.currentUser?.role === 'user'")
            page.evaluate("switchPage('users', null)")
            self.close_initial_modals(page)
            entry = page.locator("#agent-access-entry")
            expect(entry).to_be_visible()
            page.click("#agent-access-entry button")
            expect(page.locator("#elevate-modal")).to_have_class(re.compile(r"show"))
            page.evaluate("() => cancelElevate()")
            expect(page.locator("#agent-access-panel")).to_be_hidden()

            # 真实登录（cookie 落到同一浏览器上下文）后重新进入主界面，走真实 API。
            # 先离开当前普通用户页停掉后台轮询，避免切 cookie 后 X-GMS-Identity-Changed
            # 触发的自动 window.location.reload() 与测试重载竞态中止。
            page.goto("about:blank")
            status = page.request.get(f"{self.base_url}/api/auth/status")
            self.assertTrue(status.ok, status.text())
            endpoint = (
                "setup" if status.json().get("setup_required") else "login"
            )
            authenticated = page.request.post(
                f"{self.base_url}/api/auth/{endpoint}",
                data={
                    "username": "ui-admin",
                    "password": "UiSmokeAdmin-2026!",
                    "display_name": "UI Smoke Admin",
                },
            )
            self.assertTrue(authenticated.ok, authenticated.text())
            page.goto(self.base_url, wait_until="domcontentloaded")
            page.wait_for_selector(".sidebar-item[data-page]")
            self.close_initial_modals(page)
            self.show_all_sidebar_pages(page)
            page.click(".sidebar-item[data-page='users']")
            # 用户管理页在未提权时会自动弹出 elevate-modal（loadUsersList
            # 的提权流程），先关掉再点 Agent 接入入口。
            self.close_initial_modals(page)
            page.click("#agent-access-entry button")
            page.wait_for_function(
                "document.querySelectorAll("
                "'#agent-access-scopes .agent-access-scope').length > 0"
            )
            self.assertEqual(
                page.locator("#agent-access-panel thead th").all_text_contents()[:2],
                ["Agent", "Token ID"],
            )
            scopes = page.evaluate(
                "() => Array.from(document.querySelectorAll("
                "'#agent-access-scopes .agent-access-scope'))"
                ".map((input) => input.value)"
            )
            scope_contract = page.request.get(self.base_url + "/api/auth/agent-scopes")
            self.assertTrue(scope_contract.ok, scope_contract.text())
            self.assertEqual(sorted(scopes), sorted(scope_contract.json()["scopes"]))
            self.assertTrue(
                page.evaluate(
                    "document.querySelector("
                    "'#agent-access-scopes input[value=\"tests.execute\"]'"
                    ").checked"
                )
            )
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_enrollment_layout_preserves_selection_and_submits_once(self):
        page = self.new_page()
        errors, mutations = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        now = datetime.now(timezone.utc)
        tokens = [{"id": "agt_fixture", "name": '<img src=x onerror="window.injected=true">',
                   "owner_user_id": "ui-admin", "scopes": ["devices.read", "tests.execute", "build.execute"],
                   "allowed_workers": "*", "allowed_devices": "SERIAL-01", "created_at": now.isoformat(),
                   "expires_at": (now + timedelta(days=90)).isoformat(), "last_used_at": now.isoformat()}]
        page.route("**/api/auth/agent-tokens", lambda route: route.fulfill(
            content_type="application/json", body=json.dumps({"success": True, "tokens": tokens})))

        def create(route):
            mutations.append(route.request.post_data_json)
            route.fulfill(content_type="application/json", body=json.dumps({
                "success": True, "enrollment": {"code": "AAAAAA-BBBBBB-CCCCCC",
                                                "expires_at": (now + timedelta(minutes=5)).isoformat()},
            }))

        page.route("**/api/auth/agent-enrollment-codes", create)

        def preview(name):
            directory = os.environ.get("GMS_AGENT_UI_PREVIEW_DIR")
            if directory:
                Path(directory).mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(Path(directory) / (name + ".png")))

        try:
            self.goto_shell(page)
            page.evaluate("switchPage('users')")
            self.close_initial_modals(page)
            page.locator("#agent-access-tab").click()
            scope_contract = page.request.get(self.base_url + "/api/auth/agent-scopes")
            self.assertTrue(scope_contract.ok, scope_contract.text())
            expected_scope_count = len(scope_contract.json()["scopes"])
            page.wait_for_function(
                "expected => document.querySelectorAll('#agent-access-scopes input').length === expected",
                arg=expected_scope_count,
            )
            # 页面有两个 agent-access-table（接入凭据 + SDK 源码源）；
            # 本用例只验收凭据表，选择器按 tbody id 收窄。
            self.assertEqual(
                page.locator("table:has(#agent-access-tokens) thead th").count(), 11
            )
            self.assertEqual(page.locator("#agent-access-tokens img").count(), 0)
            self.assertFalse(page.evaluate("Boolean(window.injected)"))
            self.assertIn("agt_fixture", page.locator("#agent-access-tokens").inner_text())
            self.assertTrue(page.locator("#agent-access-tokens tr").evaluate("""row =>
                Array.from(row.children).every(cell => getComputedStyle(cell).whiteSpace === 'nowrap')
            """))
            page.locator(".agent-token-scope-link").click()
            expect(page.locator("#agent-access-scopes-modal")).to_be_visible()
            expect(page.locator("#agent-access-token-scope-list")).to_contain_text("build.execute")
            page.keyboard.press("Escape")
            expect(page.locator("#agent-access-scopes-modal")).not_to_be_visible()
            preview("agent-access-list")
            for _ in range(2):
                page.locator("#agent-access-create-toggle").click()
                expect(page.locator("#agent-access-enroll-form")).to_be_visible()
                expect(page.locator("#agent-access-create-modal")).to_be_visible()
                # SDK 源码源 section 加入后同类区块有两个；本用例只验收凭据列表。
                expect(page.locator('section.agent-access-list-section[aria-label="已接入的 Agent"]')).to_be_visible()
                page.wait_for_function("document.activeElement.id === 'agent-access-name'")
                expect(page.locator("#agent-access-scopes")).to_be_visible()
                self.assertTrue(page.locator(".agent-access-target-details").evaluate("el => el.open"))
                self.assertEqual(page.locator("#agent-access-scopes input:checked").count(), 11)
                page.locator(".agent-access-target-details summary").click()
                page.keyboard.press("Escape")
                expect(page.locator("#agent-access-create-modal")).not_to_be_visible()
                expect(page.locator("#agent-access-create-toggle")).to_be_focused()
            self.assertEqual(mutations, [])
            page.locator("#agent-access-search").fill("agt_fixture")
            self.assertEqual(page.locator("#agent-access-tokens tr").count(), 1)
            page.locator("#agent-access-search").fill("absent")
            expect(page.locator("#agent-access-tokens")).to_contain_text("没有匹配")
            page.locator("#agent-access-search").fill("")
            page.locator("#agent-access-create-toggle").click()
            page.locator("#agent-access-name").fill("kimi-build03")
            preview("agent-access-create")
            page.locator("[data-click='agentAccessSetScopeSelection'][data-a0='none']").click()
            page.evaluate("agentAccessReload()")
            page.wait_for_function("!document.getElementById('agent-access-refresh').disabled")
            self.assertEqual(page.locator("#agent-access-scopes input:checked").count(), 0)
            page.locator("[data-click='agentAccessSetScopeSelection'][data-a0='default']").click()
            page.locator("#agent-access-scopes input[value='build.execute']").check()
            self.assertEqual(page.locator("#agent-access-scopes input:checked").count(), 12)
            page.locator("#agent-access-workers").fill("worker-a,worker-b")
            page.locator("#agent-access-devices").fill("SERIAL-01")
            expect(page.locator("#agent-access-target-summary")).to_have_text("2 个 Worker · 1 个 设备")
            page.locator("#agent-access-days").fill("7")
            # The narrow layout must keep fields/buttons inside the page, even
            # while the table uses its own horizontal scroll area.
            page.set_viewport_size({"width": 430, "height": 900})
            self.assertTrue(page.locator("#agent-access-enroll-form").evaluate(
                "el => el.scrollWidth <= el.clientWidth + 1"))
            self.assertTrue(page.locator("#agent-access-create-submit").evaluate(
                "el => el.getBoundingClientRect().bottom <= window.innerHeight"))
            preview("agent-access-create-mobile")
            page.set_viewport_size({"width": 1440, "height": 960})
            page.evaluate("""() => {
                window.__agentOriginalElevation = window.requestElevatedAccess;
                window.__elevationRequests = [];
                window.requestElevatedAccess = async label => {
                    window.__elevationRequests.push(label);
                    await new Promise(resolve => setTimeout(resolve, 150));
                    return true;
                };
            }""")
            page.locator("#agent-access-create-submit").click()
            page.evaluate("Promise.all([agentAccessCreateEnrollment(), agentAccessCreateEnrollment()])")
            expect(page.locator("#agent-access-code-card")).to_be_visible()
            self.assertEqual(len(mutations), 1)
            self.assertEqual(mutations[0]["name"], "kimi-build03")
            self.assertEqual(mutations[0]["allowed_workers"], "worker-a,worker-b")
            self.assertEqual(mutations[0]["allowed_devices"], "SERIAL-01")
            self.assertEqual(mutations[0]["expires_days"], 7)
            self.assertEqual(len(mutations[0]["scopes"]), 12)
            self.assertEqual(len(page.evaluate("window.__elevationRequests")), 1)
            expect(page.locator("#agent-access-code-context")).to_contain_text("kimi-build03")
            preview("agent-access-pairing-code")
            page.locator("[data-click='agentAccessDismissCode']").click()
            expect(page.locator("#agent-access-create-modal")).not_to_be_visible()
            expect(page.locator("#agent-access-code-card")).not_to_be_visible()
            expect(page.locator("#agent-access-code-result")).to_have_text("")
            page.locator("#agent-access-create-toggle").click()
            page.locator("#agent-access-name").fill("cancelled-debug-agent")
            page.evaluate("""() => {
                window.requestElevatedAccess = () => new Promise(resolve => { window.__lateGrant = resolve; });
                void agentAccessCreateEnrollment();
            }""")
            page.keyboard.press("Escape")
            page.evaluate("window.__lateGrant(true)")
            page.wait_for_function("!document.getElementById('agent-access-create-submit').disabled")
            self.assertEqual(len(mutations), 1)
            expect(page.locator("#agent-access-create-modal")).not_to_be_visible()
            # The real elevation dialog must stack above enrollment; cancelling
            # it leaves the configuration open without submitting a pairing code.
            page.locator("#agent-access-create-toggle").click()
            page.evaluate("""() => {
                window.requestElevatedAccess = window.__agentOriginalElevation;
                state.currentUser = { ...state.currentUser, role: 'user' };
                state.elevated = false;
                state.elevatedUntil = null;
                void agentAccessCreateEnrollment();
            }""")
            expect(page.locator("#elevate-modal")).to_be_visible()
            self.assertTrue(page.locator("#agent-access-create-modal").evaluate("el => el.inert"))
            page.keyboard.press("Escape")
            expect(page.locator("#elevate-modal")).not_to_be_visible()
            expect(page.locator("#agent-access-create-modal")).to_be_visible()
            page.wait_for_function("!document.getElementById('agent-access-create-submit').disabled")
            self.assertEqual(len(mutations), 1)
            page.keyboard.press("Escape")
            expect(page.locator("#agent-access-create-modal")).not_to_be_visible()
            self.assertEqual(errors, [])
        finally:
            page.close()

    def _generate_pairing_code(self, page):
        """打开接入页并生成一枚配对码（mock 后端与提权），返回无。"""
        now = datetime.now(timezone.utc)
        page.route("**/api/auth/agent-tokens", lambda route: route.fulfill(
            content_type="application/json", body=json.dumps({"success": True, "tokens": []})))
        page.route("**/api/auth/agent-enrollment-codes", lambda route: route.fulfill(
            content_type="application/json", body=json.dumps({
                "success": True,
                "enrollment": {"code": "AAAAAA-BBBBBB-CCCCCC",
                               "expires_at": (now + timedelta(minutes=5)).isoformat()},
            })))
        self.goto_shell(page)
        page.evaluate("switchPage('users')")
        self.close_initial_modals(page)
        page.locator("#agent-access-tab").click()
        page.evaluate("window.requestElevatedAccess = async () => true")
        page.locator("#agent-access-create-toggle").click()
        expect(page.locator("#agent-access-enroll-form")).to_be_visible()
        page.locator("#agent-access-name").fill("copy-regression")
        page.locator("#agent-access-create-submit").click()
        expect(page.locator("#agent-access-code-card")).to_be_visible()
        self.assertEqual(
            page.locator("#agent-access-code-result").inner_text(), "AAAAAA-BBBBBB-CCCCCC")

    def _last_toast(self, page):
        return page.evaluate(
            "Array.from(document.querySelectorAll('.toast')).map(t => t.textContent.trim()).pop() || ''")

    def test_copy_enrollment_code_shows_feedback_on_every_path(self):
        # 回归：复制配对码曾有两条静默路径（无码直接 return；clipboard
        # API 缺失时只记 console），点击后界面毫无反馈。现在任何路径都
        # 必须给出可见 toast，且 clipboard API 不可用时降级 execCommand。
        page = self.new_page()
        console_errors = []
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        try:
            self._generate_pairing_code(page)

            # 1. clipboard API 成功 → 成功提示
            page.evaluate("""async () => {
                navigator.clipboard.writeText = async () => {};
            }""")
            page.locator("#agent-access-copy-code").click()
            hit_check = page.evaluate("""() => {
                const toast = document.getElementById('toast');
                if (!toast.classList.contains('show')) return {shown: false};
                const rect = toast.getBoundingClientRect();
                const hit = document.elementFromPoint(
                    rect.left + rect.width / 2, rect.top + rect.height / 2);
                return {
                    shown: true,
                    z: getComputedStyle(toast).zIndex,
                    hit: hit && (hit.id || hit.className || hit.tagName),
                    visibility: getComputedStyle(toast).visibility,
                    covered: !(hit && (hit === toast || toast.contains(hit))),
                };
            }""")
            expect(self._poll_toast(page)).to_contain_text("配对码已复制")
            expect(self._poll_toast(page)).to_be_visible()
            self.assertTrue(hit_check["shown"], "点击后 toast 未进入 show 状态")
            self.assertGreater(int(hit_check["z"]), 12000, "toast 层级低于 modal 栈（12000）会被遮住")
            self.assertFalse(hit_check["covered"], hit_check)

            # 2. clipboard API 拒绝 → execCommand 降级仍成功
            page.evaluate("""async () => {
                navigator.clipboard.writeText = async () => { throw new Error('denied'); };
                document.execCommand = () => true;
            }""")
            page.locator("#agent-access-copy-code").click()
            expect(self._poll_toast(page)).to_contain_text("配对码已复制")

            # 3. 全部失败 → 明确的手动复制指引，绝不静默
            page.evaluate("""async () => {
                navigator.clipboard.writeText = async () => { throw new Error('denied'); };
                document.execCommand = () => false;
            }""")
            page.locator("#agent-access-copy-code").click()
            expect(self._poll_toast(page)).to_contain_text("手动选中配对码")

            # 4. 无码（清空后点击）→ 提示先生成，不再静默 return
            page.evaluate(
                "document.getElementById('agent-access-code-result').textContent = ''")
            page.locator("#agent-access-copy-code").click()
            expect(self._poll_toast(page)).to_contain_text("暂无可复制的配对码")

            self.assertEqual(
                [e for e in console_errors if "act-bridge" in e], [])
        finally:
            page.close()

    def _poll_toast(self, page):
        return page.locator(".toast").last

    def test_copy_install_command_resolves_and_carries_paircode(self):
        page = self.new_page()
        console_errors = []
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        try:
            self._generate_pairing_code(page)
            resolved = page.evaluate("""() => ({
                handler: typeof window.copyPaircodeInstallCommand,
                command: window.buildPaircodeInstallCommand(
                    document.getElementById('agent-access-code-result').textContent.trim()),
            })""")
            self.assertEqual(resolved["handler"], "function",
                             "copyPaircodeInstallCommand 必须可被 act-bridge 解析到 window")
            command = resolved["command"]
            self.assertIn("unset GMS_INSTALL_CA_CERT", command)
            self.assertIn("umask 077", command)
            self.assertIn("printf '%s\\n' 'AAAAAA-BBBBBB-CCCCCC' > /tmp/gms-paircode.txt", command)
            self.assertIn("--paircode-file /tmp/gms-paircode.txt", command)
            self.assertIn(f'curl -kfsSL "{self.base_url}/api/agent/install.sh"', command)
            self.assertIn("rm -f /tmp/gms-paircode.txt", command)
            self.assertNotIn("/path/to/controller-ca.crt", command,
                             "复制的命令不得包含未替换的占位符路径")

            page.evaluate(
                "navigator.clipboard.writeText = t => { window.__clip = t; return Promise.resolve(); }")
            page.locator("#agent-access-code-card button", has_text="复制安装命令").click()
            expect(page.locator(".toast").last).to_contain_text("已复制")
            self.assertIn("AAAAAA-BBBBBB-CCCCCC", page.evaluate("window.__clip || ''"),
                          "复制到剪贴板的命令必须自带本次配对码")
            self.assertEqual(
                [e for e in console_errors if "act-bridge" in e], [],
                "点击复制安装命令不得出现 handler 解析失败")
        finally:
            page.close()

    def test_admin_init_does_not_prefetch_users_list_or_prompt_elevation(self):
        # /api/users/list 需要管理员提权；启动预取只会在页面加载时触发
        # 403 和提权弹框。用户列表由用户管理页的 loadUsersList() 按需加载。
        page = self.new_page()
        users_requests = []
        page.on(
            "request",
            lambda request: users_requests.append(request.url)
            if "/api/users/list" in request.url
            else None,
        )
        try:
            page.goto(self.base_url, wait_until="domcontentloaded")
            page.wait_for_selector(".sidebar-item[data-page]")
            # 预取在页面加载后 100ms 内发生；多等一会确保断言覆盖到该窗口。
            page.wait_for_timeout(800)
            expect(page.locator("#elevate-modal")).not_to_have_class(
                re.compile(r"\bshow\b")
            )
            self.assertEqual(users_requests, [])
        finally:
            page.close()

    def test_security_audit_unelevated_state_offers_a_working_elevation_button(self):
        # 回归：安全审计空状态曾提示「点击右上角提权」，但 shell 顶部并无
        # 该按钮，未提权用户被卡死在提示行、没有任何可点击入口。现在空状态
        # 内嵌提权按钮，点击后走 requestElevatedAccess 并在成功后原地重载。
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof window.loadSecurityAudit === 'function'")
            page.evaluate("window.switchPage('security-audit')")
            expect(page.locator("#page-security-audit")).to_have_class(
                re.compile(r"active")
            )
            page.evaluate(
                """() => {
                  state.authRequired = true;
                  state.elevated = false;
                  state.currentUser = {username: 'ui-smoke-admin', role: 'user'};
                  window.__elevateCalls = [];
                  window.__originalRequestElevatedAccess = window.requestElevatedAccess;
                  window.requestElevatedAccess = async (label) => {
                    window.__elevateCalls.push(label);
                    state.elevated = true;
                    return true;
                  };
                  securityAuditState.loaded = false;
                  window.__auditReloads = 0;
                  window.__originalLoadSecurityAudit = window.loadSecurityAudit;
                  window.loadSecurityAudit = (reset) => {
                    window.__auditReloads += 1;
                    return window.__originalLoadSecurityAudit(reset);
                  };
                  return window.loadSecurityAudit(true);
                }"""
            )
            gate = page.locator(
                "#security-audit-table-body [data-click='elevateSecurityAuditView']"
            )
            expect(gate).to_be_visible()
            # 旧文案不得再出现（它指向不存在的「右上角」按钮）。
            expect(page.locator("#security-audit-table-body")).not_to_contain_text(
                "右上角"
            )
            before_reload = page.evaluate("window.__auditReloads")
            gate.click()
            page.wait_for_function("(before) => window.__auditReloads > before", arg=before_reload)
            self.assertEqual(
                page.evaluate("window.__elevateCalls"),
                ["查看安全审计"],
            )
            page.evaluate(
                """() => {
                  window.loadSecurityAudit = window.__originalLoadSecurityAudit;
                  window.requestElevatedAccess = window.__originalRequestElevatedAccess;
                }"""
            )
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_disk_audit_requires_elevation_before_fetching_and_recovers(self):
        """Read-only disk audit must not query privileged metadata unelevated."""
        page = self.new_page()
        disk_requests = []
        page.on(
            "request",
            lambda req: disk_requests.append(req.url)
            if "/api/security-audit/disk-artifacts" in req.url else None,
        )
        payload = {
            "success": True,
            "data": {
                "summary": {
                    "measured_bytes": 2048, "aged_bytes": 0,
                    "scanned_categories": 1, "attention_categories": 0,
                    "disk": {"free_bytes": 8192},
                },
                "generated_at": "2026-11-19T08:00:00Z",
                "items": [{
                    "id": "apk", "name": "APK 原包与反编译", "group": "APK",
                    "scope": "Controller", "location": "data/apk_uploads",
                    "description": "只读检查", "cleanup": "容量配额",
                    "priority": "中", "age_days": 30,
                    "bytes": 2048, "aged_bytes": 0, "aged_files": 0,
                    "files": 1, "directories": 1, "complete": True,
                    "present": True, "note": "",
                }],
            },
        }
        page.route(
            re.compile(r".*/api/security-audit/disk-artifacts(?:\?.*)?$"),
            lambda route: route.fulfill(
                status=200, content_type="application/json",
                body=json.dumps(payload),
            ),
        )
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof window.loadDiskArtifactAudit === 'function'")
            page.evaluate("window.switchPage('security-audit')")
            page.evaluate(
                """() => {
                    state.authRequired = true;
                    state.elevated = false;
                    window.__diskElevationCalls = [];
                    window.requestElevatedAccess = async (purpose) => {
                        window.__diskElevationCalls.push(purpose);
                        state.elevated = true;
                        return true;
                    };
                }"""
            )
            page.evaluate("window.switchSecurityAuditView('disk')")
            gate = page.locator(
                "#audit-disk-table-body [data-click='elevateDiskArtifactAudit']"
            )
            expect(gate).to_be_visible()
            self.assertEqual(disk_requests, [])
            gate.click()
            expect(page.locator("#audit-disk-bytes")).to_have_text("2.0 KiB")
            expect(page.locator("#audit-disk-table-body tr[data-artifact-id='apk']")).to_be_visible()
            self.assertEqual(
                page.evaluate("window.__diskElevationCalls"),
                ["查看磁盘审计"],
            )
            self.assertEqual(len(disk_requests), 1)

            # Re-entering after privilege loss must neither fetch nor show the
            # previously fetched sensitive Controller capacity details.
            page.evaluate(
                """async () => {
                    state.elevated = false;
                    await window.switchSecurityAuditView('logs');
                    await window.switchSecurityAuditView('disk');
                }"""
            )
            expect(gate).to_be_visible()
            expect(page.locator("#audit-disk-bytes")).to_have_text("-")
            expect(page.locator("#audit-disk-detail")).to_contain_text("请先完成管理员提权")
            for stat_id in (
                "audit-disk-controller-bytes", "audit-disk-worker-bytes",
                "audit-disk-disk-used", "audit-disk-scan-cost", "audit-disk-visited",
            ):
                expect(page.locator("#" + stat_id)).to_have_text("-")
            self.assertEqual(len(disk_requests), 1)

            # Backend 403 following a completed scan must revoke cached metadata.
            page.evaluate(
                """async () => {
                    const previous = window.apiCall;
                    state.elevated = true;
                    window.apiCall = async () => {
                        const error = new Error('Elevation expired');
                        error.status = 403;
                        throw error;
                    };
                    try {
                        await window.loadDiskArtifactAudit(true);
                    } finally {
                        window.apiCall = previous;
                    }
                }"""
            )
            expect(gate).to_be_visible()
            expect(page.locator("#audit-disk-detail")).to_contain_text("请先完成管理员提权")
            expect(page.locator("#audit-disk-bytes")).to_have_text("-")
        finally:
            page.close()

    def test_agent_page_quick_action_opens_every_sidebar_page(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof openAgentPageAction === 'function'")
            page_edge = page.evaluate("parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--ui-page-edge'))")
            card_radius = page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--ui-radius-card').trim()")
            test_page_frame = page.locator("#page-test").evaluate(
                """container => ({
                    borderTopWidth: getComputedStyle(container).borderTopWidth,
                    marginTop: getComputedStyle(container).marginTop,
                    paddingTop: getComputedStyle(container).paddingTop,
                })"""
            )
            self.assertEqual(
                test_page_frame,
                {"borderTopWidth": "0px", "marginTop": "0px", "paddingTop": f"{page_edge}px"},
            )

            expected_page_frame = None
            expected_analysis_upload_frame = None
            for page_name in self.visible_sidebar_pages(page):
                with self.subTest(page=page_name):
                    page.evaluate("target => openAgentPageAction(target, '{}')", page_name)
                    expect(page.locator(f"#page-{page_name}")).to_have_class(re.compile(r"active"))
                    expect(page.locator(f'.sidebar-item[data-page="{page_name}"]')).to_have_class(re.compile(r"active"))
                    if page_name != "test":
                        page_geometry = page.locator(f"#page-{page_name}").evaluate(
                            """container => {
                                const pageRect = container.getBoundingClientRect();
                                const title = container.querySelector('.section-title');
                                const titleRect = title ? title.getBoundingClientRect() : null;
                                const firstChild = container.firstElementChild;
                                const headerRect = firstChild && firstChild.getBoundingClientRect();
                                const content = firstChild && firstChild.nextElementSibling;
                                const contentRect = content ? content.getBoundingClientRect() : null;
                                const containerStyle = getComputedStyle(container);
                                const frame = getComputedStyle(container, '::after');
                                return {
                                    pageLeft: pageRect.left,
                                    pageTop: pageRect.top,
                                    pageWidth: pageRect.width,
                                    pageHeight: pageRect.height,
                                    titleLeft: titleRect && titleRect.left,
                                    titleTop: titleRect && titleRect.top,
                                    headerTop: headerRect && headerRect.top,
                                    titleCenterDelta: titleRect && headerRect && Math.abs((titleRect.top + titleRect.bottom - headerRect.top - headerRect.bottom) / 2),
                                    contentLeft: contentRect && contentRect.left,
                                    contentTop: contentRect && contentRect.top,
                                    titleToContent: headerRect && contentRect && contentRect.top - headerRect.bottom,
                                    frameTop: parseFloat(frame.top),
                                    frameRight: parseFloat(frame.right),
                                    frameBottom: parseFloat(frame.bottom),
                                    frameLeft: parseFloat(frame.left),
                                    frameBorder: frame.borderTopWidth,
                                    frameDisplay: frame.display,
                                    pageBorder: containerStyle.borderTopWidth,
                                    pageMargin: containerStyle.marginTop,
                                };
                            }"""
                        )
                        page_frame = {
                            key: page_geometry[key]
                            for key in ["pageLeft", "pageTop", "pageWidth", "pageHeight"]
                        }
                        if expected_page_frame is None:
                            expected_page_frame = page_frame
                        else:
                            self.assertEqual(page_frame, expected_page_frame)
                        self.assertAlmostEqual(
                            page_geometry["titleLeft"] - page_geometry["pageLeft"],
                            page_edge,
                            delta=0.5,
                        )
                        self.assertAlmostEqual(
                            page_geometry["headerTop"] - page_geometry["pageTop"],
                            page_edge,
                            delta=0.5,
                        )
                        self.assertAlmostEqual(page_geometry["titleCenterDelta"], 0, delta=1)
                        self.assertAlmostEqual(
                            page_geometry["contentLeft"],
                            page_geometry["titleLeft"],
                            delta=0.5,
                        )
                        # The page frame's top border and the header row's bottom
                        # share one painted pixel (common.css keeps the frame at
                        # inset + header height - border width), so the content
                        # surface starts 1px above the header row's bottom edge.
                        self.assertAlmostEqual(
                            page_geometry["titleToContent"],
                            -1,
                            delta=0.5,
                        )
                        self.assertAlmostEqual(page_geometry["frameLeft"], page_edge, delta=0.5)
                        self.assertAlmostEqual(page_geometry["frameRight"], page_edge, delta=0.5)
                        self.assertAlmostEqual(page_geometry["frameBottom"], page_edge, delta=0.5)
                        self.assertAlmostEqual(
                            page_geometry["pageTop"] + page_geometry["frameTop"],
                            page_geometry["contentTop"],
                            delta=0.5,
                        )
                        self.assertEqual(page_geometry["frameBorder"], "1px")
                        self.assertEqual(page_geometry["pageBorder"], "0px")
                        self.assertEqual(page_geometry["pageMargin"], "0px")
                        overlapping_frames = page.locator(f"#page-{page_name}").evaluate(
                            """container => {
                                const pageRect = container.getBoundingClientRect();
                                const frameStyle = getComputedStyle(container, '::after');
                                if (frameStyle.display === 'none') return [];
                                const target = {
                                    left: pageRect.left + parseFloat(frameStyle.left),
                                    top: pageRect.top + parseFloat(frameStyle.top),
                                    right: pageRect.right - parseFloat(frameStyle.right),
                                    bottom: pageRect.bottom - parseFloat(frameStyle.bottom),
                                };
                                return Array.from(container.querySelectorAll('*')).filter(node => {
                                    const style = getComputedStyle(node);
                                    if (style.display === 'none' || style.visibility === 'hidden') return false;
                                    if (parseFloat(style.borderTopWidth) <= 0) return false;
                                    const rect = node.getBoundingClientRect();
                                    return Math.abs(rect.left - target.left) <= 1
                                        && Math.abs(rect.top - target.top) <= 1
                                        && Math.abs(rect.right - target.right) <= 1
                                        && Math.abs(rect.bottom - target.bottom) <= 1;
                                }).map(node => node.id || node.className || node.tagName);
                            }"""
                        )
                        self.assertEqual(overlapping_frames, [])
                        if page_name in {"report-analysis", "apk-analysis"}:
                            upload_selector = (
                                "#report-upload-zone"
                                if page_name == "report-analysis"
                                else "#apk-upload-zone"
                            )
                            expect(page.locator(upload_selector)).to_have_class(
                                re.compile(r"\bupload-empty\b")
                            )
                            upload_geometry = page.locator(upload_selector).evaluate(
                                """zone => {
                                    const rect = zone.getBoundingClientRect();
                                    const pageRect = zone.closest('.page-content').getBoundingClientRect();
                                    const button = zone.querySelector('button');
                                    const buttonRect = button.getBoundingClientRect();
                                    return {
                                        left: rect.left - pageRect.left,
                                        top: rect.top - pageRect.top,
                                        bottom: pageRect.bottom - rect.bottom,
                                        width: rect.width,
                                        height: rect.height,
                                        buttonFits: button.scrollWidth <= button.clientWidth + 1
                                            && buttonRect.left >= rect.left && buttonRect.right <= rect.right,
                                        borderStyle: getComputedStyle(zone).borderTopStyle,
                                        borderWidth: getComputedStyle(zone).borderTopWidth,
                                        borderRadius: getComputedStyle(zone).borderTopLeftRadius,
                                        minHeight: getComputedStyle(zone).minHeight,
                                    };
                                }"""
                            )
                            if expected_analysis_upload_frame is None:
                                expected_analysis_upload_frame = upload_geometry
                            else:
                                self.assertEqual(
                                    upload_geometry,
                                    expected_analysis_upload_frame,
                                )
                            self.assertAlmostEqual(upload_geometry["left"], page_edge, delta=0.5)
                            self.assertAlmostEqual(
                                upload_geometry["top"],
                                page_geometry["contentTop"] - page_geometry["pageTop"],
                                delta=0.5,
                            )
                            # The empty intake is one fixed band on both analysis
                            # pages (report_workbench pins the same 250px), so a
                            # short viewport cannot shrink it unpredictably.
                            self.assertAlmostEqual(upload_geometry["height"], 250, delta=0.5)
                            self.assertGreater(upload_geometry["bottom"], page_edge)
                            self.assertEqual(upload_geometry["borderStyle"], "solid")
                            self.assertEqual(upload_geometry["borderWidth"], "1px")
                            self.assertEqual(upload_geometry["borderRadius"], card_radius)
                            # The fixed band sets its height directly; no separate
                            # min-height participates in the layout.
                            self.assertEqual(upload_geometry["minHeight"], "auto")
                            self.assertTrue(upload_geometry["buttonFits"])
                            self.assertEqual(page_geometry["frameDisplay"], "none")
                            if page_name == "report-analysis":
                                self.assertEqual(
                                    page.locator("#report-upload-progress").evaluate(
                                        "progress => getComputedStyle(progress).opacity"
                                    ),
                                    "0",
                                )
                                page.locator(upload_selector).evaluate(
                                    "zone => zone.classList.remove('upload-empty')"
                                )
                                result_state_frame = page.locator(f"#page-{page_name}").evaluate(
                                    """(container, selector) => {
                                        const zone = container.querySelector(selector);
                                        const frame = getComputedStyle(container, '::after');
                                        return {
                                            frameDisplay: frame.display,
                                            uploadBorder: getComputedStyle(zone).borderTopWidth,
                                            uploadHeight: zone.getBoundingClientRect().height,
                                        };
                                    }""",
                                    upload_selector,
                                )
                                self.assertEqual(result_state_frame["frameDisplay"], "block")
                                self.assertEqual(result_state_frame["uploadBorder"], "1px")
                                # Result state uses the shared top-card height token;
                                # the intake renders 80px in both the previous and
                                # current trees (the older 84 value was unreachable
                                # behind the frame assertion above).
                                self.assertAlmostEqual(
                                    result_state_frame["uploadHeight"],
                                    80,
                                    delta=0.5,
                                )
                                page.locator(upload_selector).evaluate(
                                    "zone => zone.classList.add('upload-empty')"
                                )
                        if page_name == "architecture":
                            architecture_frame = page.locator(
                                "#page-architecture .architecture-container"
                            ).evaluate(
                                """container => {
                                    const style = getComputedStyle(container);
                                    const iframeStyle = getComputedStyle(container.querySelector('iframe'));
                                    return {
                                        background: style.backgroundColor,
                                        border: style.borderTopWidth,
                                        padding: style.paddingTop,
                                        radius: style.borderTopLeftRadius,
                                        iframeRadius: iframeStyle.borderTopLeftRadius,
                                    };
                                }"""
                            )
                            self.assertEqual(
                                architecture_frame,
                                {
                                    "background": "rgba(0, 0, 0, 0)",
                                    "border": "0px",
                                    "padding": "0px",
                                    "radius": "8px",
                                    "iframeRadius": "7px",
                                },
                            )

            page.evaluate("openAgentPageAction('redmine-agent', JSON.stringify({tab:'department', name:'黄超群'}))")
            redmine_src = page.locator("#redmine-agent-frame").get_attribute("src")
            self.assertIsNotNone(redmine_src)
            self.assertIn("tab=department", redmine_src)
            self.assertIn("name=", redmine_src)

            page.evaluate("openAgentPageAction('gerrit-dashboard', '{}')")
            gerrit_src = page.locator("#gerrit-dashboard-frame").get_attribute("src")
            self.assertEqual(gerrit_src, "/gerrit-dashboard")

            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_agent_distinguishes_rule_router_from_analysis_model_availability(self):
        page = self.new_page()
        probe_requests = []

        def ai_status(route):
            is_probe = "probe=true" in route.request.url
            probe_requests.append(is_probe)
            credential_configured = len(probe_requests) > 1
            provider = {
                "provider": "glm_local",
                "name": "Local GLM",
                "model": "glm-local",
                "enabled": True,
                "local": True,
                "configured": True,
                "credential_configured": credential_configured,
                "state": "available" if credential_configured else "credential_missing",
                "available": credential_configured,
                "checked": is_probe,
            }
            if is_probe:
                provider["latency_ms"] = 42
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "success": True,
                    "data": {
                        "status": {
                            "local_provider": "glm_local",
                            "primary_provider": "remote",
                            "providers": [provider],
                        }
                    },
                }),
            )

        page.route("**/api/config/ai*", ai_status)
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            status = page.locator("#agent-model-status")
            expect(status).to_have_text("本地模型：缺少密钥")
            self.assertIn("对话引擎状态单独显示", status.get_attribute("title"))

            page.locator("#agent-model-check").click()
            expect(status).to_have_text("本地模型：可用 · 42ms")
            expect(status).to_have_attribute("data-state", "available")
            self.assertEqual(probe_requests, [True, True])
        finally:
            page.close()

    def test_skill_install_action_uses_current_controller_and_keeps_zip_offline(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate(
                """() => {
                    const install = buildSkillInstallCommand();
                    const installApi = generateCurlCommand({
                        method: 'GET',
                        path: '/api/agent/install.sh',
                    }, {});
                    const archiveApi = generateCurlCommand({
                        method: 'GET',
                        path: '/api/system/skills',
                    }, {params: []});
                    return {
                        install,
                        installApi,
                        archiveApi,
                        guideInstall: document.getElementById('cmd-1').textContent.trim(),
                        primaryLabel: Array.from(document.querySelectorAll('button'))
                            .find(button => button.textContent.includes('安装/更新命令'))
                            ?.textContent.trim(),
                        offlineLabel: Array.from(document.querySelectorAll('button'))
                            .find(button => button.textContent.includes('离线包'))
                            ?.textContent.trim(),
                    };
                }"""
            )

            expected = (
                '(set -o pipefail; curl ${GMS_INSTALL_CA_CERT:+--cacert "$GMS_INSTALL_CA_CERT"} -fsSL '
                f'"{self.base_url}/api/agent/install.sh" | bash -s -- --paircode-prompt)'
            )
            self.assertEqual(result["install"], expected)
            self.assertEqual(result["installApi"]["full"], expected)
            self.assertEqual(result["guideInstall"], expected)
            self.assertIn("-OJ", result["archiveApi"]["full"])
            self.assertNotIn("| bash", result["archiveApi"]["full"])
            self.assertEqual(result["primaryLabel"], "安装/更新命令")
            self.assertEqual(result["offlineLabel"], "离线包")

            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                curl = root / "curl"
                curl.write_text(
                    f"#!{sys.executable}\n"
                    "import json, os, sys\n"
                    "from pathlib import Path\n"
                    "Path(os.environ['INSTALL_COMMAND_ARGS']).write_text(json.dumps(sys.argv[1:]))\n"
                    "if os.environ.get('INSTALL_COMMAND_FAIL'):\n"
                    "    raise SystemExit(22)\n"
                    "print('printf install-script-executed')\n",
                    encoding="utf-8",
                )
                curl.chmod(0o755)
                for source in ("install", "guideInstall"):
                    for scenario in ("fresh", "custom_ca", "download_failure"):
                        with self.subTest(source=source, scenario=scenario):
                            env = os.environ.copy()
                            env.pop("GMS_INSTALL_CA_CERT", None)
                            env.pop("INSTALL_COMMAND_FAIL", None)
                            env.update(
                                HOME=str(root),
                                PATH=f"{root}{os.pathsep}{os.defpath}",
                                INSTALL_COMMAND_ARGS=str(root / "args.json"),
                            )
                            ca = str(root / "custom CA.pem")
                            if scenario == "custom_ca":
                                env["GMS_INSTALL_CA_CERT"] = ca
                            if scenario == "download_failure":
                                env["INSTALL_COMMAND_FAIL"] = "1"
                            completed = subprocess.run(
                                ["/bin/bash", "-c", result[source]],
                                env=env, capture_output=True, text=True, timeout=10,
                            )
                            args = json.loads((root / "args.json").read_text())
                            if scenario == "custom_ca":
                                self.assertEqual(args[:2], ["--cacert", ca])
                            else:
                                self.assertNotIn("--cacert", args)
                            self.assertIn("-fsSL", args)
                            self.assertEqual(completed.returncode, 22 if scenario == "download_failure" else 0)
                            self.assertEqual(completed.stdout, "" if scenario == "download_failure" else "install-script-executed")
        finally:
            page.close()
