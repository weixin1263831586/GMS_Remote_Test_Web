"""Real-browser geometry checks for newly unified workspaces (no business actions)."""

import json
import os
from pathlib import Path

from tests.runtime_ui.harness import RuntimeUiHarness


class UiControlsMatrixTests(RuntimeUiHarness):
    def test_audit_suite_and_apk_controls_keep_one_line_and_correct_density(self):
        page = self.new_page()
        failures = []
        seen = {}
        try:
            self.goto_shell(page)
            # Use a local UI-only elevation fixture so the screenshot records
            # the underlying workbench, not an unrelated admin gate.
            page.evaluate("() => { state.elevated = true; state.elevatedUntil = Date.now() + 300000; }")
            for width, height in ((1440, 900), (1792, 900), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                for name, selector in (
                    ("security-audit", ".audit-filter-bar .audit-toolbar-button"),
                    ("test-suites", ".suite-browser-actions > button"),
                    ("apk-analysis", ".workspace-tab[data-apk-tab]"),
                ):
                    page.evaluate("(name) => switchPage(name, null)", name)
                    if name == "apk-analysis":
                        # Reuse the existing UI fixture setup, no APK processing.
                        page.evaluate("""() => {
                          setApkUploadEmpty(false);
                          document.getElementById('apk-analysis-result').style.display = 'flex';
                          document.getElementById('apk-analysis-status').style.display = 'block';
                        }""")
                    page.wait_for_timeout(120)
                    if page.locator(".modal.show").count():
                        self.close_initial_modals(page)
                    measured = page.evaluate("""({name, selector}) => {
                      const root = document.getElementById('page-' + name);
                      return [...root.querySelectorAll(selector)]
                        .filter(el => el.getBoundingClientRect().width > 0
                                   && el.getBoundingClientRect().height > 0)
                        .map(el => {
                          const range = document.createRange();
                          range.selectNodeContents(el);
                          const tops = [...range.getClientRects()]
                            .filter(rect => rect.width > 0 && rect.height > 0)
                            .map(rect => rect.top)
                            .sort((a, b) => a - b);
                          let lines = 0, lastTop = -Infinity;
                          for (const top of tops) {
                            if (top - lastTop > 4) { lines += 1; lastTop = top; }
                          }
                          return {
                            text: (el.textContent || '').trim().slice(0, 30),
                            height: el.getBoundingClientRect().height,
                            lines,
                            whiteSpace: getComputedStyle(el).whiteSpace
                          };
                        });
                    }""", {"name": name, "selector": selector})
                    seen[f"{width}/{name}"] = measured
                    if not measured:
                        failures.append(f"{width}px {name}: controls not visible")
                    for item in measured:
                        if item["lines"] != 1:
                            failures.append(f"{width}px {name}: wraps {item}")
                        if name == "apk-analysis":
                            # The workspace tab strip shares the 36px top row.
                            if item["height"] != 36:
                                failures.append(f"{width}px APK tab height {item} != 36")
                        elif item["height"] > 44:
                            failures.append(f"{width}px {name}: unexpectedly tall {item}")
                    # Inputs and their adjacent submit actions must stay aligned;
                    # a single row must not mix 24px and 36px controls.
                    pair = page.evaluate("""name => {
                      const selectors = {
                        'security-audit': ['#audit-search-input', '.audit-log-filters .audit-toolbar-button'],
                        'test-suites': ['#suite-file-search', '#btn-copy-test-report'],
                        'apk-analysis': ['#apk-file-search', '.apk-search-container > button']
                      }[name];
                      const root = document.getElementById('page-' + name);
                      const [a, b] = selectors.map(s => root.querySelector(s));
                      const isVisible = el => el && el.getBoundingClientRect().width > 0
                        && el.getBoundingClientRect().height > 0;
                      if (!isVisible(a) || !isVisible(b)) return null;
                      const x = a.getBoundingClientRect(), y = b.getBoundingClientRect();
                      return { heightDelta: Math.abs(x.height - y.height),
                        centerDelta: Math.abs((x.top + x.bottom) / 2 - (y.top + y.bottom) / 2) };
                    }""", name)
                    # Responsive audit filters intentionally occupy separate rows.
                    # Only compare centers for controls actually sharing a row.
                    if pair and (pair["heightDelta"] != 0 or (width >= 768 and pair["centerDelta"] != 0)):
                        failures.append(f"{width}px {name}: search input / button misaligned {pair}")
                    target = os.getenv("GMS_UI_PREVIEW_DIR")
                    if target and width in (1440, 390):
                        dest = Path(target)
                        dest.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(dest / f"controls-{name}-{width}.png"))
            if os.getenv("GMS_UI_PREVIEW_DIR"):
                (Path(os.environ["GMS_UI_PREVIEW_DIR"]) / "controls-computed.json").write_text(
                    json.dumps(seen, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            self.assertEqual(failures, [], "\n".join(failures) + f"\nSamples: {seen}")
        finally:
            page.close()


    def test_plain_actions_keep_their_label_and_busy_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""() => {
                const selectors = [
                    '#users-list-refresh',
                    '#refresh-suites-btn',
                    '#page-api-docs .api-search-toolbar .api-action',
                    '#page-security-audit .audit-toolbar-button',
                    '#page-devices .inventory-refresh'
                ];
                const controls = selectors.flatMap(selector => [...document.querySelectorAll(selector)]);
                const bad = controls.filter(el => el.querySelector('svg, .test-action-icon') ||
                    /[↻🔄]/u.test(el.textContent)).map(el => el.id || el.textContent.trim());
                const original = document.getElementById('users-list-refresh');
                const probe = original.cloneNode(true);
                probe.removeAttribute('id');
                probe.disabled = false;
                probe.textContent = '刷新';
                probe.style.cssText = 'position:fixed;top:8px;left:8px';
                document.body.append(probe);
                const before = probe.getBoundingClientRect().width;
                const style = getComputedStyle(probe);
                const identifiable = style.borderTopStyle === 'solid' && parseFloat(style.borderTopWidth) >= 1 && style.backgroundColor !== 'rgba(0, 0, 0, 0)';
                setActionButtonBusy(probe, true, '刷新中');
                const busy = {label: probe.textContent, disabled: probe.disabled,
                    width: probe.getBoundingClientRect().width};
                setActionButtonBusy(probe, false);
                const after = {label: probe.textContent, disabled: probe.disabled,
                    width: probe.getBoundingClientRect().width};
                probe.remove();
                return {count: controls.length, bad, before, busy, after, identifiable};
            }""")
            self.assertGreaterEqual(result["count"], 7)
            self.assertEqual(result["bad"], [])
            self.assertTrue(result["identifiable"])
            self.assertGreater(result["before"], 0)
            self.assertEqual(result["busy"]["label"], "刷新中")
            self.assertTrue(result["busy"]["disabled"])
            self.assertEqual(result["after"]["label"], "刷新")
            self.assertFalse(result["after"]["disabled"])
            self.assertEqual(result["before"], result["busy"]["width"])
            self.assertEqual(result["before"], result["after"]["width"])
        finally:
            page.close()


    def test_all_shell_geometry_inventory(self):
        """Capture the actual DOM geometry of every shell page without business actions."""
        page = self.new_page()
        evidence = {}
        try:
            self.goto_shell(page)
            ids = page.locator(".main-container > .page-content").evaluate_all(
                "roots => roots.map(root => root.id)"
            )
            self.assertGreaterEqual(len(ids), 20)
            directory = os.getenv("GMS_UI_PREVIEW_DIR")
            if directory:
                Path(directory).mkdir(parents=True, exist_ok=True)
            for width, height in ((1920, 1080), (1280, 720), (1440, 900), (1792, 900), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                evidence[str(width)] = {}
                for name in ids:
                    # Activation without network actions: runtime-specific fixture tests
                    # separately exercise dynamic lists, dialogs and iframe contents.
                    page.evaluate("""name => {
                        document.querySelectorAll('.main-container > .page-content').forEach(
                            root => root.classList.toggle('active', root.id === name));
                    }""", name)
                    sample = page.evaluate("""name => {
                        const root = document.getElementById(name);
                        const visible = node => {
                            const r = node.getBoundingClientRect();
                            return r.width > 0 && r.height > 0 &&
                                getComputedStyle(node).visibility !== 'hidden';
                        };
                        const records = selectors => [...root.querySelectorAll(selectors)]
                            .filter(visible).map(node => {
                                const style = getComputedStyle(node);
                                const r = node.getBoundingClientRect();
                                return {
                                    tag: node.tagName, id: node.id, classes: node.className,
                                    label: (node.innerText || node.getAttribute('aria-label') || '').trim().slice(0, 48),
                                    role: node.dataset.busySize || '',
                                    width: r.width, height: r.height,
                                    font: style.fontFamily, size: style.fontSize,
                                    weight: style.fontWeight, radius: style.borderTopLeftRadius,
                                    gap: style.gap, padding: style.padding, margin: style.margin,
                                    overflow: node.scrollWidth > node.clientWidth + 1,
                                    contentCenter: node.tagName === 'BUTTON' && node.childNodes.length ? (() => {
                                        const range = document.createRange();
                                        range.selectNodeContents(node);
                                        const ink = range.getBoundingClientRect();
                                        return ink.width || ink.height ? {
                                            x: (ink.left + ink.right - r.left - r.right) / 2,
                                            y: (ink.top + ink.bottom - r.top - r.bottom) / 2,
                                            display: style.display, align: style.alignItems,
                                            justify: style.justifyContent
                                        } : null;
                                    })() : null,
                                };
                            });
                        return {
                            controls: records('button,input:not([type=hidden]),select'),
                            panels: records('.ui-workspace-stack,.ui-workspace-grid,.ui-workspace-panel,.ui-panel-frame,.page-stat-row,.ui-pagination-footer'),
                            headers: records('table > thead th,.suite-file-table-head'),
                            statuses: records('.ui-status'),
                        };
                    }""", name)
                    evidence[str(width)][name] = sample
                    if directory and width == 1792:
                        page.screenshot(path=str(Path(directory) / f"geometry-{name}-{width}.png"))
            if directory:
                (Path(directory) / "all-shell-geometry.json").write_text(
                    json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
                )
        finally:
            page.close()

    def test_embedded_control_content_coverage(self):
        """Measure live standalone documents; retain unclassified/hidden controls as gaps."""
        page = self.new_page()
        evidence = {}
        routes = ("/cluster", "/redmine-agent", "/gerrit-dashboard", "/devices-console",
                  "/gms-update-center", "/gms-update-radar")
        try:
            for width, height in ((1792, 900), (1440, 900), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                evidence[str(width)] = {}
                for route in routes:
                    page.goto(self.base_url + route, wait_until="domcontentloaded")
                    page.locator("body").wait_for(state="visible")
                    page.evaluate("document.fonts.ready")
                    sample = page.evaluate("""() => {
                        const roles = '.entry-field,.combo-box,.ui-control,.ui-workspace-control,.btn-xxs,.btn-xs,.btn-small,.btn-primary,.btn-danger,.ui-icon-button,.ui-status,.device-status,.suite-type-badge';
                        const scopes = '.ui-standalone-controls,.ui-dashboard,.ui-data-table-controls,.tech-dialog,.modal-form-row,.ui-pagination-footer';
                        const nodes = [...document.querySelectorAll('button,input:not([type=hidden]),select,textarea,.ui-status,.suite-type-badge')];
                        const records = nodes.map(node => {
                            const rect = node.getBoundingClientRect(), css = getComputedStyle(node);
                            const visible = rect.width > 0 && rect.height > 0 && css.visibility !== 'hidden';
                            const explicitRole = node.matches(roles);
                            const scopeRole = !!node.closest(scopes);
                            const publicRole = explicitRole || scopeRole;
                            const pager = node.matches('button,select') && !!node.closest('.ui-pagination,.ui-pagination-footer');
                            const dense = parseFloat(css.getPropertyValue('--ui-control-height-dense'));
                            const touch = parseFloat(css.getPropertyValue('--ui-touch-target-height'));
                            const pagerHeight = innerWidth <= 560 ? touch : dense;
                            const pagerMatches = pager ? Math.abs(rect.height - pagerHeight) <= 1 &&
                                parseFloat(css.paddingTop) === 0 && parseFloat(css.paddingBottom) === 0 : null;
                            return {id: node.id, tag: node.tagName, type: node.type || '',
                                classes: typeof node.className === 'string' ? node.className : '',
                                visible, publicRole, explicitRole, scopeRole, pager, pagerMatches, width: rect.width, height: rect.height,
                                start: css.paddingInlineStart, end: css.paddingInlineEnd,
                                top: css.paddingTop, bottom: css.paddingBottom,
                                lineHeight: css.lineHeight, gap: css.gap, radius: css.borderTopLeftRadius,
                                inlineGeometry: /(?:padding|line-height|margin-right|gap)\\s*:/i.test(node.getAttribute('style') || ''),
                                clipped: node.scrollWidth > node.clientWidth + 1};
                        });
                        const visible = records.filter(x => x.visible);
                        return {total: records.length, visible: visible.length,
                            publicRoleVisible: visible.filter(x => x.publicRole).length,
                            explicitRoleVisible: visible.filter(x => x.explicitRole).length,
                            scopeOnlyVisible: visible.filter(x => x.scopeRole && !x.explicitRole).length,
                            checkedPager: visible.filter(x => x.pager).length,
                            failedPager: visible.filter(x => x.pager && !x.pagerMatches),
                            unclassifiedVisible: visible.filter(x => !x.publicRole).length,
                            hidden: records.length - visible.length,
                            styles: [...document.styleSheets].map(x => x.href || 'inline'),
                            records};
                    }""")
                    self.assertGreater(sample["visible"], 0, route)
                    self.assertGreater(sample["publicRoleVisible"], 0, route)
                    evidence[str(width)][route] = sample
                    directory = os.getenv("GMS_UI_PREVIEW_DIR")
                    if directory:
                        Path(directory).mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(Path(directory) / f"control-insets-{route.strip('/')}-{width}.png"))
            directory = os.getenv("GMS_UI_PREVIEW_DIR")
            if directory:
                (Path(directory) / "embedded-control-inset-coverage.json").write_text(
                    json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
            for width, routes_data in evidence.items():
                for route, sample in routes_data.items():
                    self.assertEqual(sample["failedPager"], [], (width, route, sample["failedPager"]))
        finally:
            page.close()

    def test_delegated_refresh_keeps_geometry_until_request_finishes(self):
        """Real mouse click, network request, list update, error and recovery."""
        from playwright.sync_api import expect

        page = self.new_page()
        evidence = []
        pending = []
        requests = []
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        def hold(route):
            requests.append(route.request.url)
            pending.append(route)
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('test-suites', null)")
            button = page.locator('#page-test-suites button[data-click="refreshTestSuiteBrowser"]')
            expect(button).to_be_visible()
            page.wait_for_function("typeof loadSuitesForBrowserWorker === 'function' && suiteBrowserInitPromise === null")
            # Use the local browsing context; no physical device writes.
            page.evaluate("""() => {
                const select = document.getElementById('suite-worker-select');
                if (select) select.value = workspaceLocalWorkerId();
                clearSuiteBrowserSelection('请选择左侧测试套件');
            }""")
            page.route("**/api/test/suites?force_refresh=1", hold)
            before = button.bounding_box()
            for index, status in enumerate((200, 200, 503, 200)):
                with page.expect_request("**/api/test/suites?force_refresh=1"):
                    button.click()
                expect(button).to_be_disabled()
                expect(button).to_have_text("刷新中")
                expect(button).to_have_attribute("aria-busy", "true")
                self.assertEqual(len(pending), 1, requests)
                during = button.bounding_box()
                self.assertEqual(before["width"], during["width"])
                directory = os.getenv("GMS_UI_PREVIEW_DIR")
                if directory:
                    page.screenshot(path=str(Path(directory) / f"suite-click-{index}-busy.png"))
                route = pending.pop()
                payload = {"success": True, "suites": [{"tools_path": "/fixture/cts/tools",
                           "test_type": "cts", "version": "17_r1"}]}
                if status != 200:
                    payload = {"success": False, "error": "fixture refresh failure"}
                route.fulfill(status=status, json=payload)
                expect(button).to_be_enabled()
                expect(button).to_have_text("刷新")
                expect(page.locator("#suite-browser-count")).to_have_text("1")
                expect(page.locator("#suite-browser-list")).to_contain_text("17_r1")
                expect(page.locator("#toast")).to_contain_text(
                    "测试套件已刷新" if status == 200 else "测试套件刷新失败")
                self.assertEqual(before["width"], button.bounding_box()["width"])
                evidence.append({"status": status, "request": requests[-1], "width": during["width"],
                                 "toast": page.locator("#toast").inner_text()})
                if directory:
                    page.screenshot(path=str(Path(directory) / f"suite-click-{index}-result.png"))
            self.assertEqual(len(requests), 4)
            self.assertEqual(errors, [])
            if os.getenv("GMS_UI_PREVIEW_DIR"):
                (Path(os.environ["GMS_UI_PREVIEW_DIR"]) / "suite-click-evidence.json").write_text(
                    json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        finally:
            page.close()

    def test_api_catalog_refresh_real_click(self):
        from playwright.sync_api import expect

        page = self.new_page()
        pending = []
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('api-docs', null)")
            expect(page.locator("#total-apis-count")).not_to_have_text("-")
            page.route("**/api/system/docs", lambda route: pending.append(route))
            button = page.locator('#page-api-docs button[data-click="loadApiDocs"]')
            before = button.bounding_box()
            with page.expect_request("**/api/system/docs"):
                button.click()
            expect(button).to_have_text("刷新中")
            expect(button).to_be_disabled()
            self.assertEqual(len(pending), 1)
            pending.pop().fulfill(status=200, json={"success": True, "apis": [
                {"path": "/api/fixture/refresh", "method": "GET", "title": "Refresh fixture",
                 "category": "other", "description": "Refresh fixture"}]})
            expect(button).to_be_enabled()
            expect(page.locator("#total-apis-count")).to_have_text("1")
            expect(page.locator("#api-docs-table-body")).to_contain_text("/api/fixture/refresh")
            expect(page.locator("#toast")).to_contain_text("系统接口已刷新")
            self.assertEqual(before["width"], button.bounding_box()["width"])
            directory = os.getenv("GMS_UI_PREVIEW_DIR")
            if directory:
                page.screenshot(path=str(Path(directory) / "api-refresh-real-click.png"))
        finally:
            page.close()

    def test_refresh_action_rendering_and_screenshots(self):
        page = self.new_page()
        samples = {}
        try:
            self.goto_shell(page)
            page.set_viewport_size({"width": 1792, "height": 900})
            targets = (
                ("users", "#users-list-refresh"),
                ("api-docs", "#page-api-docs .api-search-toolbar .api-action"),
                ("devices", "#page-devices .inventory-refresh"),
                ("test-suites", '#page-test-suites button[data-click="refreshTestSuiteBrowser"]'),
            )
            for name, selector in targets:
                page.evaluate("(name) => switchPage(name, null)", name)
                page.locator(selector).first.wait_for(state="visible")
                samples[name] = self._action_geometry(page, selector)
                self._capture_action_page(page, name)
            for name, route, selector in (
                ("cluster", "/cluster", "#refresh"),
                ("redmine", "/redmine-agent", "#refreshBtn"),
                ("gerrit", "/gerrit-dashboard", "#refreshBtn"),
                ("devices-console", "/devices-console", "#refresh-ports"),
                ("gms-update-center", "/gms-update-center", "#gms-refresh-btn"),
                ("gms-update-radar", "/gms-update-radar", "#refresh"),
            ):
                page.goto(self.base_url + route, wait_until="domcontentloaded")
                page.locator(selector).first.wait_for(state="visible")
                samples[name] = self._action_geometry(page, selector)
                self._capture_action_page(page, name)
            directory = os.getenv("GMS_UI_PREVIEW_DIR")
            if directory:
                (Path(directory) / "button-geometry.json").write_text(
                    json.dumps(samples, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            for name, records in samples.items():
                self.assertTrue(records, name)
                for record in records:
                    with self.subTest(page=name, label=record["label"]):
                        self.assertEqual(record["icons"], 0, record)
                        self.assertGreaterEqual(record["height"], 24, record)
                        self.assertLessEqual(record["height"], 44, record)
                        self.assertTrue(record["outlined"], record)
                        self.assertTrue(record["filled"], record)
                        self.assertTrue(record["fits"], record)
                        self.assertAlmostEqual(record["centerX"], 0, delta=2, msg=str(record))
                        self.assertAlmostEqual(record["centerY"], 0, delta=2, msg=str(record))
                        if record["role"] == "short":
                            self.assertEqual(record["width"], 56, msg=record)
                            self.assertIn(record["height"], (24, 36), record)
        finally:
            page.close()

    @staticmethod
    def _action_geometry(page, selector):
        return page.locator(selector).evaluate_all("""controls => controls
            .filter(button => button.getBoundingClientRect().width > 0 &&
                              button.getBoundingClientRect().height > 0)
            .map(button => {
                const style = getComputedStyle(button);
                const rect = button.getBoundingClientRect();
                const range = document.createRange();
                range.selectNodeContents(button);
                const label = range.getBoundingClientRect();
                return {
                    centerX: (label.left + label.right - rect.left - rect.right) / 2,
                    centerY: (label.top + label.bottom - rect.top - rect.bottom) / 2,
                    label: button.textContent.trim(),
                    role: button.dataset.busySize || '',
                    icons: button.querySelectorAll('svg, .test-action-icon').length,
                    width: rect.width, height: rect.height,
                    radius: style.borderTopLeftRadius,
                    color: style.color, background: style.backgroundColor,
                    border: style.borderTopColor,
                    outlined: style.borderTopStyle === 'solid' && parseFloat(style.borderTopWidth) >= 1,
                    filled: style.backgroundColor !== 'rgba(0, 0, 0, 0)',
                    fits: button.scrollWidth <= button.clientWidth + 1,
                    disabled: button.disabled,
                };
            })""")

    @staticmethod
    def _capture_action_page(page, name):
        directory = os.getenv("GMS_UI_PREVIEW_DIR")
        if directory:
            target = Path(directory)
            target.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(target / f"button-{name}-1792.png"))


    def test_action_width_reserves_longest_label_in_all_states(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for route in (None, "/redmine-agent", "/gerrit-dashboard", "/cluster"):
                if route:
                    page.goto(self.base_url + route, wait_until="domcontentloaded")
                result = page.evaluate("""() => {
                    const host = document.createElement('div');
                    host.style.cssText = 'position:fixed;left:8px;top:8px;display:flex;gap:6px';
                    document.body.append(host);
                    const records = [];
                    for (const [size, idle, busy, done, width] of [
                        ['short', '刷新', '刷新中', '已刷新', 56],
                        ['short', '重置', '重置中', '已重置', 56],
                        ['plain', '下载套件', '下载中', '下载完成', 72],
                        ['long', '确认并发送', '发送中', '发送成功', 92]
                    ]) {
                        const button = document.createElement('button');
                        button.className = 'btn-xs secondary';
                        button.dataset.busySize = size;
                        host.append(button);
                        const states = [];
                        for (const label of [idle, busy, done, idle]) {
                            button.textContent = label;
                            button.disabled = label === busy;
                            const rect = button.getBoundingClientRect();
                            const range = document.createRange();
                            range.selectNodeContents(button);
                            const labelRect = range.getBoundingClientRect();
                            states.push({width:rect.width,height:rect.height,
                                centerX:(labelRect.left+labelRect.right-rect.left-rect.right)/2,
                                centerY:(labelRect.top+labelRect.bottom-rect.top-rect.bottom)/2,
                                fits:button.scrollWidth <= button.clientWidth + 1 &&
                                     button.scrollHeight <= button.clientHeight + 1});
                        }
                        records.push({expected:width, states});
                    }
                    host.remove();
                    return records;
                }""")
                for item in result:
                    with self.subTest(route=route, width=item["expected"]):
                        for state in item["states"]:
                            self.assertEqual(state["width"], item["expected"])
                            self.assertEqual(state["height"], item["states"][0]["height"])
                            self.assertTrue(state["fits"], item)
                            self.assertAlmostEqual(state["centerX"], 0, delta=2, msg=str(item))
                            self.assertAlmostEqual(state["centerY"], 0, delta=2, msg=str(item))
        finally:
            page.close()


    def test_dashboard_compound_controls_and_trend_surface_share_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.set_viewport_size({"width": 1440, "height": 900})
            for route in ("/redmine-agent", "/gerrit-dashboard"):
                page.goto(self.base_url + route, wait_until="domcontentloaded")
                result = page.evaluate("""() => {
                    const host = document.createElement('div');
                    host.innerHTML = '<div class="trend-panel"><h3>趋势</h3></div>' +
                        '<div class="select-with-add"><select><option>部门</option></select>' +
                        '<button class="select-add-btn">＋</button></div>';
                    document.body.append(host);
                    const panel = getComputedStyle(host.querySelector('.trend-panel'));
                    const button = getComputedStyle(host.querySelector('.select-add-btn'));
                    const result = {
                        panelPadding: panel.paddingTop, panelMinHeight: panel.minHeight,
                        trendRows: panel.getPropertyValue("--ui-trend-visible-rows").trim(),
                        panelRadius: panel.borderRadius, buttonHeight: button.height,
                        buttonFont: button.fontSize, buttonPosition: button.position
                    };
                    host.remove();
                    return result;
                }""")
                with self.subTest(route=route):
                    # The panel owns no padding; the title row and trend body
                    # carry the shared 8px inset so the chart scrolls inside.
                    self.assertEqual(result["panelPadding"], "0px", result)
                    self.assertEqual(result["panelMinHeight"], "0px", result)
                    self.assertEqual(result["trendRows"], "12", result)
                    self.assertEqual(result["panelRadius"], "6px", result)
                    self.assertEqual(result["buttonHeight"], "24px", result)
                    self.assertEqual(result["buttonFont"], "14px", result)
                    self.assertEqual(result["buttonPosition"], "absolute", result)
        finally:
            page.close()

    def test_shared_filter_toolbars_use_one_desktop_row(self):
        page = self.new_page()
        samples = {}
        try:
            fixtures = {
                "knowledge/external/web-sources": {"sources": []},
                "gms-update-center/requirements/coverage": {"coverage": None},
                "gms-update-center/scan/status": {"status": {"running": False}},
            }

            def reply(route):
                endpoint = route.request.url.split("/api/", 1)[1]
                route.fulfill(json={"success": True, "data": fixtures[endpoint]})

            for endpoint in fixtures:
                page.route(f"**/api/{endpoint}", reply)
            self.goto_shell(page)
            page.evaluate("() => { state.elevated = true; state.elevatedUntil = Date.now() + 300000; }")
            targets = (
                ("users", "#users-main-view .users-list-toolbar"),
                ("users", "#agent-access-panel .agent-access-toolbar"),
                ("users", "#sdk-config-panel .agent-access-toolbar"),
                ("devices", ".inventory-toolbar"),
                ("api-docs", ".api-search-toolbar"),
                ("security-audit", ".audit-log-filters"),
                ("security-audit", ".audit-mail-filters"),
                ("security-audit", ".audit-disk-filters"),
                ("notes", "[data-kb-source-form]"),
                ("test-suites", ".suite-download-row"),
            )
            for width, height in ((1792, 900), (1440, 900), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                for name, selector in targets:
                    page.evaluate("(name) => switchPage(name, null)", name)
                    # Display the requested local UI fixture without invoking privileged
                    # mutations or external data sources.
                    page.evaluate("""({name,selector}) => {
                        if (name === 'users') {
                            for (const id of ['users-main-view','agent-access-panel','sdk-config-panel']) {
                                const panel = document.getElementById(id);
                                panel.style.display = selector.startsWith('#'+id) ? 'flex' : 'none';
                            }
                        }
                        if (name === 'security-audit') {
                            const ids = ['audit-main-view','audit-outbox-panel','audit-disk-panel'];
                            const selectors = ['.audit-log-filters','.audit-mail-filters','.audit-disk-filters'];
                            for (let i=0; i<ids.length; i++) document.getElementById(ids[i]).style.display = selectors[i]===selector ? 'flex' : 'none';
                        }
                    }""", {"name":name,"selector":selector})
                    if name == "notes":
                        page.locator('#page-notes [data-kb-view="external"]').click()
                    bar = page.locator(selector).first
                    bar.wait_for(state="visible")
                    result = bar.evaluate("""bar => {
                        const box = bar.getBoundingClientRect();
                        const frame = bar.parentElement.matches('.ui-workspace-toolbar-panel')
                            ? bar.parentElement : bar;
                        const outer = frame.getBoundingClientRect();
                        const compound = frame !== bar && frame.classList.contains('ui-workspace-content');
                        const firstRowBottom = compound ? box.bottom + 1 : outer.bottom;
                        const firstRowHeight = compound ? box.height + 2 : outer.height;
                        const controls = [...bar.querySelectorAll('input:not([type=checkbox]), select, button')]
                            .filter(el => el.getBoundingClientRect().width > 0 && el.getBoundingClientRect().height > 0);
                        const rects = controls.map(el => el.getBoundingClientRect());
                        const centers = rects.map(r => (r.top+r.bottom)/2);
                        const root = bar.closest('#users-main-view,#agent-access-panel,#sdk-config-panel,#devices-main-view,#audit-main-view,#audit-outbox-panel,#audit-disk-panel,.api-dashboard');
                        const stat = root?.querySelector(':scope > .page-stat-row');
                        const next = bar.nextElementSibling;
                        const statsBox = stat?.getBoundingClientRect();
                        const contentBox = next?.getBoundingClientRect();
                        const spacing = statsBox && contentBox ? {
                            before:(compound ? outer.top : box.top)-statsBox.bottom,
                            after:contentBox.top-box.bottom, statTop:statsBox.top,
                            toolbarTop:compound ? outer.top : box.top,
                            toolbarBottom:compound ? firstRowBottom : box.bottom,
                            left:outer.left, right:outer.right,
                        } : null;
                        return {spacing,shared:bar.classList.contains('ui-workspace-toolbar--filter'),
                            height:box.height, outerHeight:firstRowHeight, compound,
                            padding:getComputedStyle(bar).padding,
                            controls:rects.map(r=>r.height),
                            insets:rects.map(r=>({top:r.top-outer.top,bottom:firstRowBottom-r.bottom})),
                            oneRow: Math.max(...centers)===Math.min(...centers),
                            contained:rects.every(r=>r.left>=box.left && r.right<=box.right)};
                    }""")
                    samples[f"{width}/{selector}"] = result
                    with self.subTest(width=width, selector=selector):
                        self.assertTrue(result["shared"], result)
                        self.assertTrue(result["controls"], result)
                        self.assertTrue(result["contained"], result)
                        control_height = 40 if width <= 560 else 24
                        self.assertTrue(all(h == control_height for h in result["controls"]), result)
                        if width >= 1440:
                            self.assertTrue(result["oneRow"], result)
                            self.assertEqual(result["outerHeight"], 36, result)
                            self.assertEqual(result["height"], 34 if name in ("notes", "test-suites") or result["compound"] else 36, result)
                            for inset in result["insets"]:
                                self.assertEqual(inset, {"top": 6, "bottom": 6}, result)
                            if name in {"users", "devices", "security-audit", "api-docs"}:
                                self.assertIsNotNone(result["spacing"], result)
                                self.assertEqual(result["spacing"]["before"], 8)
                                self.assertEqual(result["spacing"]["after"], 0 if result["compound"] else 8)
                    if os.getenv("GMS_UI_PREVIEW_DIR") and width == 1792:
                        target=Path(os.environ["GMS_UI_PREVIEW_DIR"])
                        target.mkdir(parents=True,exist_ok=True)
                        label=selector.split()[0].strip("#.[]").replace("data-kb-source-form","external-sources")
                        page.screenshot(path=str(target / f"filter-toolbar-{name}-{label}.png"))
            for width in (1792, 1440):
                aligned = [samples[f"{width}/{selector}"]["spacing"] for name, selector in targets
                           if name in {"users", "devices", "security-audit", "api-docs"}]
                for key in ("statTop", "toolbarTop", "toolbarBottom", "left", "right"):
                    values = [record[key] for record in aligned]
                    self.assertEqual(max(values) - min(values), 0, (width, key, values))
            if os.getenv("GMS_UI_PREVIEW_DIR"):
                (Path(os.environ["GMS_UI_PREVIEW_DIR"]) / "filter-toolbar-geometry.json").write_text(
                    json.dumps(samples, ensure_ascii=False, indent=2), encoding="utf-8")
        finally:
            page.close()
