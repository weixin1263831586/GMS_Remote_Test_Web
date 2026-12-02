"""External knowledge sources display the actual shared GMS scan state."""

import json

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeKnowledgeSourceStatusTests(RuntimeUiHarness):
    def test_document_details_are_collapsed_and_history_preserves_tags(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                const originalFetch = kbFetch;
                kbFetch = (url, options) => {
                    if (url === '/api/knowledge/docs/doc-1/versions') {
                        return Promise.resolve({versions: [{
                            version_id: 'v1', version_no: 1, title: '旧版本'
                        }]});
                    }
                    if (url === '/api/knowledge/docs/doc-1') {
                        return Promise.resolve({doc_id: 'doc-1', node_id: 'node-1',
                            title: '测试文档', tags: ['GMS'], content_md: '# 内容',
                            source: 'md'});
                    }
                    return originalFetch(url, options);
                };
                switchPage('notes', null);
                return kbOpenDoc('doc-1');
            }""")
            page.locator('#page-notes [data-kb-view="personal"]').click()
            toolbar = page.locator("#kb-editor .kb-editor-toolbar")
            self.assertEqual(toolbar.locator("button").all_text_contents(), ["保存", "删除"])
            self.assertEqual(page.locator('[data-click="kbAsk"], [data-click="kbToggleFavorite"]').count(), 0)
            info = page.locator("#kb-side-info")
            expect(info).to_be_hidden()
            toggle = page.locator("[data-kb-info-toggle]")
            expect(toggle).to_have_attribute("aria-expanded", "false")
            toggle.click()
            expect(info).to_be_visible()
            tags = info.locator("#kb-doc-tags")
            expect(tags).to_have_value("GMS")
            tags.fill("GMS, Android")
            page.locator('[data-click="kbShowHistory"]').click()
            expect(info.locator("[data-kb-doc-history]")).to_contain_text("旧版本")
            expect(tags).to_have_value("GMS, Android")
            expect(info.locator('[data-kb-doc-info]')).to_contain_text("md")
            toggle.click()
            expect(info).to_be_hidden()
            await_save = page.evaluate("""async () => {
                const originalFetch = kbFetch;
                let payload;
                kbFetch = (url, options) => {
                    if (url === '/api/knowledge/docs/doc-1' && options?.method === 'PUT') {
                        payload = JSON.parse(options.body);
                        return Promise.resolve({doc_id: 'doc-1'});
                    }
                    return originalFetch(url, options);
                };
                await kbSaveDoc();
                return payload;
            }""")
            self.assertEqual(await_save["tags"], "GMS, Android")
        finally:
            page.close()

    def test_gms_requirements_status_and_sync_reuse_update_center(self):
        page = self.new_page()
        requests = []
        current = {"coverage": None, "index_consistent": False,
                   "latest_confirmed": False, "latest_scan": {"state": "failed"}}
        scan = {"running": False, "state": "failed", "source": ["gms_requirements"]}

        def reply(route, data):
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"success": True, "data": data}))

        def start(route):
            requests.append((route.request.method, route.request.url))
            scan.update(running=True, state="running", sources=[{"source_key": "gms_requirements", "state": "running", "progress_done": 0, "progress_total": 0}])
            reply(route, {"status": scan})

        try:
            page.route("**/api/knowledge/external/web-sources", lambda route: reply(route, {"sources": []}))
            page.route("**/api/gms-update-center/requirements/coverage", lambda route: reply(route, current))
            page.route("**/api/gms-update-center/scan/status", lambda route: reply(route, {"status": scan}))
            page.route("**/api/gms-update-center/scan?mode=full&source=gms_requirements", start)
            self.goto_shell(page)
            page.evaluate("switchPage('notes', null)")
            page.locator('#page-notes [data-kb-view="external"]').click()
            row = page.locator('[data-kb-source="gms_requirements"]')
            expect(row.locator("td").nth(3)).to_have_text("0")
            expect(row.locator("td").nth(4)).to_have_text("同步失败")
            row.get_by_role("button", name="同步", exact=True).click()
            expect(row.locator("td").nth(4)).to_have_text("同步中 0%")
            expect(row.get_by_role("button", name="同步", exact=True)).to_be_disabled()
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0][0], "POST")
            scan["sources"][0].update(fetched=1, progress_percent=10, progress_phase="preparing")
            expect(row.locator("td").nth(4)).to_have_text("同步中 10%", timeout=10000)
            scan["sources"][0].update(progress_done=45, progress_total=100,
                                      progress_percent=50, progress_phase="parsing")
            expect(row.locator("td").nth(4)).to_have_text("同步中 50%", timeout=10000)
            # Another source may become the top-level run; use the matching active run.
            partner_run = {**scan}
            scan.update(source=["cts_downloads"], sources=[], busy_sources=["cts_downloads", "gms_requirements"],
                        active_runs=[partner_run])
            partner_run["sources"][0].update(progress_done=100, progress_percent=99, progress_phase="publishing")
            expect(row.locator("td").nth(4)).to_have_text("同步中 99%", timeout=10000)
            current.update(coverage={"clause_candidates": 8, "sections": 3, "table_rows": 4},
                           index_consistent=True, latest_confirmed=True, latest_scan={"state": "ready"},
                           selector_coverage={"indexed": 12, "observed": 12, "by_label": {"CHIPSET-17": 2}})
            partner_run.update(running=False, state="completed")
            partner_run["sources"][0].update(state="ready", progress_percent=100, progress_phase="completed")
            scan.update(running=True, busy_sources=["cts_downloads"], active_runs=[], runs=[partner_run])
            expect(row.locator("td").nth(3)).to_have_text("8")
            expect(row.locator("td").nth(4)).to_have_text("已同步（待核验）")
            expect(row.locator("td").nth(2)).to_have_text("12/12 面板")
            expect(row.locator("td").nth(2)).to_have_attribute("title", "CHIPSET-17：2")
            expect(row.get_by_role("button", name="同步", exact=True)).to_be_enabled()
        finally:
            page.close()


    def test_external_source_actions_fit_and_share_right_edge(self):
        page = self.new_page()

        def reply(route, data):
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"success": True, "data": data}))

        source = {
            "id": "cdd-17", "name": "Android 17 Compatibility Definition",
            "url": "https://source.android.com/docs/compatibility/17/android-17-cdd",
            "android_version": 17, "kind": "cdd", "enabled": True,
            "revision": "fixture", "indexed_count": 4441,
        }
        try:
            page.route("**/api/knowledge/external/web-sources",
                       lambda route: reply(route, {"sources": [source]}))
            page.route("**/api/gms-update-center/requirements/coverage",
                       lambda route: reply(route, {"coverage": None, "index_consistent": False}))
            page.route("**/api/gms-update-center/scan/status",
                       lambda route: reply(route, {"status": {"running": False}}))
            self.goto_shell(page)
            page.evaluate("switchPage('notes', null)")
            page.locator('#page-notes [data-kb-view="external"]').click()
            table = page.locator("#page-notes .kb-source-table")
            expect(table.locator("tbody tr")).to_have_count(4)
            expect(table.locator("tbody tr").first.get_by_role("button")).to_have_count(6)
            for width in (1920, 1440, 1024):
                page.set_viewport_size({"width": width, "height": 960})
                metrics = table.evaluate("""table => {
                    const wrap = table.closest('[data-kb-sources]');
                    const rows = [...table.tBodies[0].rows].map(row => {
                        const group = row.querySelector('.kb-source-actions');
                        const bounds = group.getBoundingClientRect();
                        const buttons = [...group.children].map(b => b.getBoundingClientRect());
                        return {
                            fits: buttons.every(b => b.left >= bounds.left - 1
                                && b.right <= bounds.right + 1),
                            singleLine: buttons.every(b => Math.abs(b.top - buttons[0].top) <= 1),
                            right: buttons.at(-1).right,
                            aligned: Math.abs(buttons.at(-1).right - bounds.right) <= 1,
                        };
                    });
                    const form = document.querySelector('#page-notes [data-kb-source-form]');
                    const toolbarPanel = form.closest('.ui-workspace-toolbar-panel');
                    const toolbar = toolbarPanel.getBoundingClientRect();
                    const panel = wrap.getBoundingClientRect();
                    const actionHeading = table.tHead.rows[0].cells[5];
                    const labelRange = document.createRange();
                    labelRange.selectNodeContents(actionHeading);
                    const headingRect = actionHeading.getBoundingClientRect();
                    const labelRect = labelRange.getBoundingClientRect();
                    return {rows, scrollable: wrap.scrollWidth > wrap.clientWidth,
                        actionHeadingCenterDelta: Math.abs(
                            headingRect.left + headingRect.width / 2 - (labelRect.left + labelRect.width / 2)),
                        panelGap: panel.top - toolbar.bottom,
                        leftEdgeDelta: panel.left - toolbar.left,
                        rightEdgeDelta: panel.right - toolbar.right,
                        toolbarHeight: toolbar.height,
                        toolbarBottomBorder: getComputedStyle(toolbarPanel).borderBottomWidth,
                        panelTopBorder: getComputedStyle(wrap).borderTopWidth,
                        inputWidth: form.elements.name.getBoundingClientRect().width,
                        urlWidth: form.elements.url.getBoundingClientRect().width,
                        nameWidth: table.tHead.rows[0].cells[0].getBoundingClientRect().width,
                        actionWidth: table.tHead.rows[0].cells[5].getBoundingClientRect().width};
                }""")
                self.assertAlmostEqual(metrics["panelGap"], 8, delta=0.5)
                self.assertAlmostEqual(metrics["leftEdgeDelta"], 0, delta=0.5)
                self.assertAlmostEqual(metrics["rightEdgeDelta"], 0, delta=0.5)
                self.assertAlmostEqual(metrics["toolbarHeight"], 42, delta=0.5)
                self.assertEqual(metrics["toolbarBottomBorder"], "1px")
                self.assertEqual(metrics["panelTopBorder"], "1px")
                self.assertLessEqual(metrics["inputWidth"], 301)
                if width >= 1440:
                    self.assertGreater(metrics["urlWidth"], metrics["inputWidth"])
                self.assertGreaterEqual(metrics["nameWidth"], 299)
                self.assertGreaterEqual(metrics["actionWidth"], 459)
                self.assertLessEqual(metrics["actionHeadingCenterDelta"], 1)
                for row in metrics["rows"]:
                    self.assertTrue(row["fits"] and row["singleLine"] and row["aligned"], metrics)
                    self.assertAlmostEqual(row["right"], metrics["rows"][0]["right"], delta=1)
                if width == 1024:
                    self.assertTrue(metrics["scrollable"], metrics)
                stable = table.evaluate("""table => {
                    const measure = () => [...table.querySelectorAll('.kb-source-actions > button')]
                        .map(button => {
                            const r = button.getBoundingClientRect();
                            return [r.x, r.y, r.width, r.height];
                        });
                    const same = (a, b) => a.length === b.length && a.every((rect, i) =>
                        rect.every((value, j) => Math.abs(value - b[i][j]) <= 0.5));
                    const buttons = [...table.querySelectorAll('.kb-source-actions > button')]
                        .filter(button => ['语义索引', '同步'].includes(button.textContent) && !button.disabled);
                    return buttons.map(button => {
                        const label = button.textContent;
                        const before = measure();
                        setActionButtonBusy(button, true, label === '语义索引' ? '索引中' : '同步中');
                        const during = measure();
                        const busy = button.disabled && button.getAttribute('aria-busy') === 'true';
                        setActionButtonBusy(button, false);
                        return {label, busy, stable: same(before, during) && same(before, measure()),
                            restored: button.textContent === label && !button.disabled};
                    });
                }""")
                self.assertGreaterEqual(len(stable), 5)
                for item in stable:
                    self.assertTrue(item["busy"] and item["stable"] and item["restored"], item)
            page.set_viewport_size({"width": 1920, "height": 960})
            page.evaluate("""() => {
                window.__openedSourceUrls = [];
                window.open = (...args) => { window.__openedSourceUrls.push(args); return null; };
            }""")
            table.locator("tbody tr").first.get_by_role("button", name="打开网址", exact=True).click()
            table.locator('[data-kb-source="gms_requirements"]').get_by_role(
                "button", name="打开网址", exact=True).click()
            self.assertEqual(page.evaluate("window.__openedSourceUrls"), [
                [source["url"], "_blank", "noopener,noreferrer"],
                ["https://docs.partner.android.com/gms/policies/domains/reqs",
                 "_blank", "noopener,noreferrer"],
            ])
            self.assertEqual(table.get_by_role("button", name="打开网址", exact=True).count(), 2)
        finally:
            page.close()


    def test_semantic_index_builds_remaining_batches_and_stops_without_progress(self):
        page = self.new_page()
        calls = []
        state = {"status": "empty", "indexed": 0, "total": 260, "coverage_complete": False}

        def reply(route, data):
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"success": True, "data": data}))

        def sync(route):
            calls.append(route.request.method)
            if len(calls) <= 3:
                state["indexed"] = min(260, state["indexed"] + 128)
                state["coverage_complete"] = state["indexed"] == 260
                state["status"] = "ready" if state["coverage_complete"] else "partial"
            reply(route, state)

        try:
            page.route("**/api/knowledge/external/web-sources", lambda route: reply(route, {"sources": []}))
            page.route("**/api/gms-update-center/requirements/coverage", lambda route: reply(route, {}))
            page.route("**/api/gms-update-center/scan/status", lambda route: reply(route, {}))
            page.route("**/api/knowledge/external/wiki-semantic-index", lambda route: reply(route, state))
            page.route("**/api/knowledge/external/wiki-semantic-index?batch_size=128", sync)
            self.goto_shell(page)
            page.evaluate("switchPage('notes', null)")
            page.locator('#page-notes [data-kb-view="external"]').click()
            page.evaluate("window.showConfirmDialog = async () => true")
            row = page.locator(".kb-source-table tr").filter(has_text="Android Internals Wiki")
            button = row.get_by_role("button", name="语义索引", exact=True)
            with page.expect_response(lambda response: response.url.endswith("?batch_size=128")
                                      and state["coverage_complete"]):
                button.click()
            expect(button).to_be_enabled(timeout=10000)
            self.assertEqual(calls, ["POST", "POST", "POST"])
            self.assertTrue(state["coverage_complete"])
            state.update(status="partial", indexed=128, coverage_complete=False)
            with page.expect_response("**/api/knowledge/external/wiki-semantic-index?batch_size=128"):
                button.click()
            expect(button).to_be_enabled(timeout=10000)
            self.assertEqual(len(calls), 4)
        finally:
            page.close()

    def test_scan_asks_for_elevation_before_posting_for_a_non_admin_session(self):
        """An un-elevated session must not send a request that is certain to be
        refused: browsers log every 4xx, so the expected 403 reads like a bug.
        Declining the prompt must send nothing at all."""
        page = self.new_page()
        posts = []

        def scan_status(route):
            route.fulfill(
                status=200, content_type="application/json",
                body=json.dumps({"success": True, "data": {"status": {
                    "running": False, "busy_sources": [], "active_runs": [], "runs": [],
                    "task_sources": {"requirements": ["gms_requirements"]},
                }}}),
            )

        try:
            page.route("**/api/gms-update-center/scan/status", scan_status)
            page.route(
                "**/api/gms-update-center/scan?**",
                lambda route: posts.append(route.request.url) or route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"success": True, "data": {"status": {
                        "run_id": 1, "source": ["gms_requirements"], "running": True,
                    }}}),
                ),
            )
            self.goto_shell(page)
            # A plain user without an active elevation grant, plus a prompt the
            # user cancels.
            scenario = page.evaluate("""() => {
                state.currentUser = {username: 'normal', role: 'user'};
                state.elevated = false;
                window.__prompts = [];
                window.requestElevatedAccess = label => {
                    window.__prompts.push(label);
                    return Promise.resolve(false);
                };
                return typeof GmsScanController;
            }""")
            self.assertEqual(scenario, "object")

            cancelled = page.evaluate("""async () => {
                const controller = GmsScanController.create({});
                await controller.refresh();
                const run = await controller.start('requirements', 'full', 'GMS 需求条款');
                return {run, prompts: window.__prompts, usable: controller.canStart('requirements')};
            }""")
            self.assertIsNone(cancelled["run"], cancelled)
            self.assertEqual(len(cancelled["prompts"]), 1, cancelled)
            self.assertIn("GMS 需求条款", cancelled["prompts"][0])
            self.assertEqual(posts, [], "a declined prompt must not reach the server")

            granted = page.evaluate("""async () => {
                window.requestElevatedAccess = () => Promise.resolve(true);
                const controller = GmsScanController.create({});
                await controller.refresh();
                return controller.start('requirements', 'full', 'GMS 需求条款');
            }""")
            self.assertIsNotNone(granted, granted)
            self.assertEqual(len(posts), 1, posts)
            self.assertEqual(page.evaluate("() => window.__prompts.length"), 1)
        finally:
            page.close()
