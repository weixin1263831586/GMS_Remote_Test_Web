"""Automation workflows, permissions and workspace selection."""

import json
import os
import re
from pathlib import Path

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeAutomationTests(RuntimeUiHarness):
    def capture_ats_evidence(self, page, name):
        target = os.environ.get("GMS_UI_PREVIEW_DIR")
        if target:
            folder = Path(target) / "ats-two-page"
            folder.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(folder / (name + ".png")))

    def test_initial_inventory_failure_keeps_create_disabled_and_refresh_retries(self):
        page = self.new_page()
        blocked = [True]
        requests = []
        def suites(route):
            requests.append(route.request.url)
            if blocked[0]:
                route.fulfill(status=503, json={"success": False, "error": "inventory unavailable"})
            else:
                route.fulfill(json={"success": True, "suites": [], "data": {"suites": []}})
        page.route("**/api/test/suites*", suites)
        page.route("**/api/cluster/suites*", suites)
        try:
            page.goto(f"{self.base_url}/automation", wait_until="domcontentloaded")
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'error'")
            self.assertTrue(requests)
            expect(page.locator('.ats-actions [data-workflow="create"]')).to_be_disabled()
            refresh = page.locator('.ats-actions [data-click="loadAll"]')
            expect(refresh).to_be_enabled()
            blocked[0] = False
            refresh.click()
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            expect(page.locator('.ats-actions [data-workflow="create"]')).to_be_enabled()
            self.assertGreaterEqual(len(requests), 2)
        finally:
            page.close()

    def test_automation_workflow_and_status_filter_survive_refresh(self):
        page = self.new_page()
        try:
            page.goto(f"{self.base_url}/automation", wait_until="domcontentloaded")
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            page.locator('[data-workflow="runs"]').focus()
            page.locator('[data-workflow="runs"]').press("ArrowRight")
            expect(page.locator('[data-workflow="plans"]')).to_have_attribute("aria-selected", "true")
            page.locator('[data-workflow="plans"]').press("Home")
            expect(page.locator('[data-workflow="runs"]')).to_have_attribute("aria-selected", "true")
            page.evaluate("switchWorkflowPane('runs'); setStatusFilter('queued')")
            expect(page.locator('[data-workflow="runs"]')).to_have_class(
                re.compile(r"\bactive\b")
            )
            expect(page.locator('#history-status-runs')).to_have_value('queued')

            page.reload(wait_until="domcontentloaded")
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")

            expect(page.locator('[data-workflow="runs"]')).to_have_attribute(
                "aria-selected", "true"
            )
            expect(page.locator("#workflow-pane-runs")).to_have_class(
                re.compile(r"\bactive\b")
            )
            expect(page.locator('#history-status-runs')).to_have_value('queued')
            self.assertEqual(
                page.evaluate("({pane: activeWorkflowPane, status: atsStatus})"),
                {"pane": "runs", "status": "queued"},
            )
            self.assertIn("tab=runs", page.url)
            self.assertIn("status=queued", page.url)
        finally:
            page.close()

    def test_ats_ops_alerts_are_single_line_without_disk_ui_and_restore_tab(self):
        page = self.new_page()
        disk_requests = []

        def fulfill_ops(route):
            path = route.request.url.split("?", 1)[0]
            if path.endswith("/api/ops/status"):
                data = {
                    "advancement_paused": False,
                    "worker": {"running": True, "interval_seconds": 15,
                               "last_tick_seconds_ago": 2},
                    "disk": {"available_gb": 73.35}, "open_alerts": 72,
                }
            elif path.endswith("/api/ops/events"):
                data = {"items": [
                    {"id": "alert-1", "severity": "critical", "kind": "worker_loop_stalled",
                     "subject": "automation-worker",
                     "message": "自动化 Worker 循环未运行，队列不会推进",
                     "status": "open", "created_at": "2026-12-14T02:00:00Z"},
                    {"id": "alert-2", "severity": "warning", "kind": "worker_offline",
                     "subject": "worker-246",
                     "message": "Worker worker-246 心跳超时，已标记离线",
                     "status": "acknowledged", "acknowledged_by": "admin",
                     "created_at": "2026-12-12T16:00:00Z"},
                ]}
            elif "/api/ops/disk" in path:
                disk_requests.append(path)
                data = {}
            else:
                data = {}
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"success": True, "data": data}))

        page.route("**/api/ops/**", fulfill_ops)
        try:
            page.set_viewport_size({"width": 1792, "height": 856})
            page.goto(f"{self.base_url}/automation?tab=ops", wait_until="domcontentloaded")
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            tab = page.locator('#ops-indicator')
            expect(tab).to_have_attribute("role", "tab")
            expect(tab).to_have_attribute("aria-selected", "true")
            expect(tab).to_have_text("运行告警")
            expect(page.locator("#workflow-pane-ops")).to_have_class(re.compile(r"\bactive\b"))
            expect(page.locator("#ops-status-strip, #ops-disk, .ats-ops-maintenance")).to_have_count(0)
            expect(page.locator("#workflow-pane-ops")).not_to_contain_text("磁盘剩余")
            expect(page.locator("#ops-kill-switch")).to_have_text("暂停推进")
            expect(page.locator("#ops-events .ats-ops-table tbody tr")).to_have_count(2)
            expect(page.locator("#ops-events .run-card")).to_have_count(0)
            expect(page.locator("#ops-events button[data-click='ackOpsEvent']")).to_have_count(1)
            # The shared list-table removes the native table border spacing that
            # otherwise leaves a visible gap below the operations toolbar.
            layout = page.evaluate("""() => {
                const table = document.querySelector('#ops-events .ats-ops-table');
                const heading = document.querySelector('#workflow-pane-ops [role="toolbar"]');
                const headerCells = [...table.tHead.rows[0].cells];
                const box = el => el.getBoundingClientRect();
                return {
                    collapse: getComputedStyle(table).borderCollapse,
                    toolbarGap: box(table).top - box(heading).bottom,
                    headerInset: box(headerCells[0]).top - box(table).top,
                    columnGaps: headerCells.slice(1).map((cell, index) =>
                        box(cell).left - box(headerCells[index]).right),
                };
            }""")
            self.assertEqual(layout["collapse"], "collapse", layout)
            self.assertLessEqual(abs(layout["toolbarGap"]), 1, layout)
            self.assertLessEqual(abs(layout["headerInset"]), 1, layout)
            self.assertTrue(all(abs(gap) <= 1 for gap in layout["columnGaps"]), layout)
            geometry = page.locator("#ops-events .ats-ops-table tbody tr").evaluate_all(
                """rows => rows.map(row => ({
                    height: row.getBoundingClientRect().height,
                    lines: [...row.cells].every(cell =>
                        getComputedStyle(cell).whiteSpace === 'nowrap'),
                }))"""
            )
            self.assertTrue(all(row["lines"] and row["height"] <= 50 for row in geometry), geometry)
            # Measure actual text/element boxes, not the ineffective
            # vertical-align computed value on blockified grid cells.
            for width, height in ((1792, 856), (1440, 900), (1280, 720), (800, 720)):
                with self.subTest(width=width):
                    page.set_viewport_size({"width": width, "height": height})
                    alignment = page.locator("#ops-events .ats-ops-table").evaluate("""table => {
                        const box = node => node.getBoundingClientRect();
                        const center = rect => (rect.top + rect.bottom) / 2;
                        return [...table.querySelectorAll('thead tr, tbody tr')].map(row => ({
                            height: box(row).height,
                            cells: [...row.cells].map(cell => {
                                const range = document.createRange();
                                range.selectNodeContents(cell);
                                const control = cell.querySelector('button, .ui-status');
                                const content = control ? box(control) : range.getBoundingClientRect();
                                return {
                                    label: cell.textContent.trim(),
                                    height: box(cell).height,
                                    offset: content.height ? center(content) - center(box(cell)) : null,
                                    align: getComputedStyle(cell).alignContent,
                                };
                            })
                        }));
                    }""")
                    for row in alignment:
                        self.assertAlmostEqual(row["height"], 36, delta=1, msg=str(alignment))
                        for cell in row["cells"]:
                            self.assertEqual(cell["align"], "center", alignment)
                            self.assertAlmostEqual(cell["height"], row["height"], delta=1, msg=str(alignment))
                            if cell["offset"] is not None:
                                self.assertLessEqual(abs(cell["offset"]), 3, alignment)
            page.set_viewport_size({"width": 1792, "height": 856})
            self.assertEqual(disk_requests, [], disk_requests)
            self.capture_ats_evidence(page, "07-ops-compact")
            # Force enough rows to overflow. Native vertical scrolling must
            # start at tbody, not at the table header or outer workspace.
            scroll = page.evaluate("""async () => {
                const table = document.querySelector('#ops-events .ats-ops-table');
                const body = table.tBodies[0];
                const head = table.tHead;
                const host = document.getElementById('ops-events');
                while (body.rows.length < 65)
                    body.appendChild(body.rows[0].cloneNode(true));
                await new Promise(resolve => requestAnimationFrame(resolve));
                const box = node => node.getBoundingClientRect();
                const headerTop = box(head).top;
                const firstTop = box(body.rows[0]).top;
                const columns = [...head.rows[0].cells].map(cell => box(cell).right);
                body.scrollTop = 120;
                const bodyColumns = [...body.rows[0].cells].map(cell => box(cell).right);
                return {
                    headerIsFixed: Math.abs(box(head).top - headerTop) <= 1,
                    rowsMoved: box(body.rows[0]).top < firstTop - 50,
                    headerAboveBody: box(head).bottom <= box(body).top + 1,
                    bodyScrollable: body.scrollHeight > body.clientHeight + 1,
                    bodyScrollTop: body.scrollTop,
                    outerOverflowY: getComputedStyle(host).overflowY,
                    bodyOverflowY: getComputedStyle(body).overflowY,
                    columnOffset: Math.max(...columns.map((x, i) => Math.abs(x - bodyColumns[i]))),
                };
            }""")
            self.assertTrue(scroll["headerIsFixed"], scroll)
            self.assertTrue(scroll["rowsMoved"], scroll)
            self.assertTrue(scroll["headerAboveBody"], scroll)
            self.assertTrue(scroll["bodyScrollable"], scroll)
            self.assertGreater(scroll["bodyScrollTop"], 0, scroll)
            self.assertEqual(scroll["outerOverflowY"], "hidden", scroll)
            self.assertEqual(scroll["bodyOverflowY"], "auto", scroll)
            self.assertLessEqual(scroll["columnOffset"], 20, scroll)
            page.reload(wait_until="domcontentloaded")
            expect(page.locator("#ops-indicator")).to_have_attribute("aria-selected", "true")
            expect(page.locator("#ops-indicator")).to_have_text("运行告警")
            expect(page.locator("#workflow-pane-ops")).to_have_class(re.compile(r"\bactive\b"))
            self.assertEqual(disk_requests, [], disk_requests)
            page.locator('[data-workflow="runs"]').click()
            expect(page.locator("#ops-indicator")).to_have_attribute("aria-selected", "false")
        finally:
            page.close()

    def test_ats_overview_icon_kpis_contain_all_content(self):
        page = self.new_page()
        page.route("**/api/automation/dashboard", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"success": True, "data": {
                "run_total": 123, "completed_total": 100, "build_total": 42,
                "run_by_status": {"completed": 100, "queued": 23},
            }}),
        ))
        try:
            page.goto(f"{self.base_url}/automation?tab=overview", wait_until="domcontentloaded")
            cards = page.locator("#dashboard-stats .ui-kpi-card--icon")
            expect(cards).to_have_count(4)
            for width, height in ((1792, 856), (1440, 900), (1280, 720), (390, 844)):
                with self.subTest(width=width):
                    page.set_viewport_size({"width": width, "height": height})
                    geometry = cards.evaluate_all("""cards => cards.map(card => {
                        const outer = card.getBoundingClientRect();
                        const icon = card.querySelector('.ui-kpi-icon').getBoundingClientRect();
                        const copy = card.querySelector('.ui-kpi-copy').getBoundingClientRect();
                        const value = card.querySelector('.stat-value').getBoundingClientRect();
                        const label = card.querySelector('.stat-label').getBoundingClientRect();
                        const contained = box => box.top >= outer.top - 0.5
                            && box.bottom <= outer.bottom + 0.5
                            && box.left >= outer.left - 0.5
                            && box.right <= outer.right + 0.5;
                        return {height: outer.height, direction: getComputedStyle(card).flexDirection,
                            horizontal: icon.right <= copy.left + 0.5,
                            contained: [icon, copy, value, label].every(contained)};
                    })""")
                    for item in geometry:
                        self.assertEqual(item["height"], 80, geometry)
                        self.assertEqual(item["direction"], "row", geometry)
                        self.assertTrue(item["horizontal"], geometry)
                        self.assertTrue(item["contained"], geometry)
        finally:
            page.close()

    def test_ats_three_tabs_sdk_reuse_and_guided_task_creation(self):
        page = self.new_page()
        try:
            page.set_viewport_size({"width": 1792, "height": 856})
            page.goto(f"{self.base_url}/automation?tab=create", wait_until="domcontentloaded")
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            expect(page.locator('.workflow-tab')).to_have_count(3)
            tab_texts = page.locator('.workflow-tab').all_text_contents()
            self.assertEqual(tab_texts[:2], ["自动化任务", "定时计划"])
            self.assertTrue(tab_texts[2].startswith("运行告警"), tab_texts)
            self.assertEqual(page.locator('#workflow-pane-reports, #workflow-pane-resources').count(), 0)
            matched = page.evaluate("""() => {
                const previous = registeredBuildSources;
                registeredBuildSources = [
                    {provider:'ssh_git', ssh_host:'build.example', ssh_username:'builder', ssh_port:22, repo_root:'/src/android16'},
                    {provider:'ssh_git', ssh_host:'other.example', ssh_username:'builder', ssh_port:22, repo_root:'/src/android17'},
                    {provider:'ssh_git', ssh_host:'build.example', ssh_username:'other', ssh_port:22, repo_root:'/src/android18'},
                    {provider:'ssh_git', ssh_host:'build.example', ssh_username:'builder', ssh_port:22, repo_root:'/src-other/android'},
                ];
                const result = registeredWorkspaces({host:'build.example', username:'builder', port:22, workspace_root:'/src'});
                registeredBuildSources = previous;
                return result;
            }""")
            self.assertEqual(matched, ["/src/android16"])
            dialog = page.locator('#workflow-pane-create')
            expect(dialog).to_be_visible()
            expect(page.locator('#automation-flash-mode')).to_have_value('skip')
            self.assertEqual(page.locator('#automation-flash-mode option').count(), 3)
            # The shared pinned frame keeps the footer in place across steps.
            frame_height = dialog.locator('.modal-content').bounding_box()["height"]
            self.assertAlmostEqual(
                frame_height,
                page.evaluate("Math.round(Math.min(0.8 * innerHeight, innerHeight - 16))"),
                delta=1,
            )
            expect(dialog.locator('.task-wizard-steps [aria-current="step"]')).to_have_count(1)
            colors = dialog.locator('.task-wizard-steps button').evaluate_all(
                "buttons => buttons.map(button => getComputedStyle(button).backgroundColor)"
            )
            self.assertNotEqual(colors[0], colors[1])
            self.capture_ats_evidence(page, '01-task-type')
            page.locator('#automation-flash-mode').select_option('firmware')
            page.locator('#task-wizard-next').click()
            expect(page.locator('#automation-artifact')).to_be_visible()
            expect(page.locator('#build-config-section')).to_be_hidden()
            self.assertAlmostEqual(
                dialog.locator('.modal-content').bounding_box()["height"], frame_height, delta=0.5
            )
            self.capture_ats_evidence(page, '02-existing-firmware')
            page.locator('#task-wizard-back').click()
            page.locator('#automation-flash-mode').select_option('build')
            page.locator('#task-wizard-next').click()
            expect(page.locator('#automation-artifact')).to_be_hidden()
            expect(page.locator('#build-config-section')).to_be_visible()
            self.capture_ats_evidence(page, '03-sdk-build')
            page.locator('#task-wizard-back').click()
            page.locator('#automation-flash-mode').select_option('skip')
            page.locator('#task-wizard-next').click()
            expect(page.locator('.build-panel')).to_be_hidden()
            self.capture_ats_evidence(page, '04-test-only')
            page.locator('#task-wizard-next').click()
            expect(page.locator('#automation-test-mode')).to_be_visible()
            expect(page.locator('#automation-device-list')).to_be_hidden()
            page.locator('#task-wizard-next').click()
            expect(page.locator('#task-review')).to_contain_text('仅执行 GMS 测试')
            expect(dialog.locator('.modal-buttons #automation-create-run')).to_be_visible()
            expect(dialog.locator('.modal-buttons #automation-preflight-run')).to_be_visible()
            expect(dialog.locator('.modal-buttons #task-wizard-next')).to_be_hidden()
            self.capture_ats_evidence(page, '05-confirmation')
            for width, height in ((1792, 856), (1440, 900), (1280, 720)):
                with self.subTest(width=width, height=height):
                    page.set_viewport_size({"width": width, "height": height})
                    launch = page.locator('#automation-create-run')
                    expect(launch).to_be_visible()
                    rect = launch.bounding_box()
                    self.assertLessEqual(rect["y"] + rect["height"], height)
                    self.assertGreaterEqual(rect["x"], 0)
                    self.assertLessEqual(rect["x"] + rect["width"], width)
            page.keyboard.press('Escape')
            expect(dialog).to_be_hidden()
            page.locator('[data-workflow="runs"]').focus()
            page.keyboard.press('ArrowRight')
            expect(page.locator('[data-workflow="plans"]')).to_have_attribute('aria-selected', 'true')
            self.capture_ats_evidence(page, '06-scheduled-plans')
            page.keyboard.press('ArrowRight')
            expect(page.locator('[data-workflow="ops"]')).to_have_attribute('aria-selected', 'true')
            page.keyboard.press('ArrowRight')
            expect(page.locator('[data-workflow="runs"]')).to_have_attribute('aria-selected', 'true')
        finally:
            page.close()

    def test_automation_workbench_buttons_create_and_advance_stub_run(self):
        page = self.new_page()
        runs = []

        def fulfill_automation(route):
            path = route.request.url.split("?", 1)[0]
            method = route.request.method
            data = {}
            if path.endswith("/api/automation/dashboard"):
                data = {"run_total": len(runs), "run_by_status": {}, "run_by_profile": {}}
            elif path.endswith("/api/automation/profiles"):
                data = {"items": []}
            elif path.endswith("/api/automation/runs/preflight"):
                data = {
                    "ready": True,
                    "worker_id": "ats-worker-controller",
                    "test_type": "CTS",
                    "test_suite": "",
                    "devices": ["TESTSERIAL001"],
                }
            elif path.endswith("/api/automation/runs") and method == "POST":
                run = {
                    "id": "ats_ui_smoke",
                    "profile_id": "manual",
                    "status": "queued",
                    "current_stage": "queued",
                    "artifact_path": "/tmp/update.img",
                    "devices_json": '["TESTSERIAL001"]',
                    "report_timestamp": "2026-07-16T10:00:00Z",
                    "report_id": "report-ui-smoke",
                }
                runs[:] = [run]
                data = run
            elif path.endswith("/api/automation/runs"):
                data = {"items": runs}
            elif path.endswith("/api/automation/worker/tick"):
                data = runs[0] if runs else None
            elif path.endswith("/timeline"):
                data = {"items": [{
                    "created_at": "2026-07-16T09:59:00Z",
                    "stage": "testing",
                    "domain": "cluster",
                    "event_type": "command.acknowledged",
                    "level": "info",
                    "message": "Tradefed started",
                }]}
            elif path.endswith("/api/automation/worker/status"):
                data = {"running": False, "interval_seconds": 5, "last_tick_seconds_ago": None}
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"success": True, "data": data}),
            )

        page.route("**/api/automation/**", fulfill_automation)
        page.route(
            "**/api/cluster/status",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body='{"success":true,"enabled":false,"local_worker_id":"ats-worker-controller"}',
            ),
        )
        page.route(
            "**/api/devices/list*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body='[{"id":"TESTSERIAL001","status":"device","locked":false}]',
            ),
        )
        page.route(
            "**/api/test/suites",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body='{"suites":[]}',
            ),
        )
        try:
            page.goto(f"{self.base_url}/automation", wait_until="domcontentloaded")
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            page.evaluate("document.querySelector('button[data-workflow=\"create\"]').click()")
            page.select_option("#automation-flash-mode", "firmware")
            page.locator("#task-wizard-next").click()
            page.fill("#automation-artifact", "/tmp/update.img")
            expect(page.locator("#artifact-mode-hint")).to_contain_text("直接使用已有固件")
            expect(page.locator("#build-server")).to_be_disabled()
            page.check('#automation-device-list input[value="TESTSERIAL001"]')
            page.locator("#task-wizard-next").click()
            page.locator("#task-wizard-next").click()
            page.locator("#automation-create-run").click()
            expect(page.locator('dialog[open]')).to_be_visible()
            self.assertEqual(runs, [])
            page.locator('dialog[open] button[type=submit]').click()
            expect(page.locator("#automation-toast")).to_contain_text("流水线已启动")
            expect(page.locator("#automation-events .event-line")).to_have_count(1)
            expect(page.locator("#automation-events .event-line-message")).to_contain_text("Tradefed started")
            page.locator('#workflow-pane-events .modal-close').click()
            page.locator('#history-reports-only-runs').check()
            expect(page.locator("#automation-runs .task-row")).to_have_count(1)
            expect(page.locator("#automation-runs")).to_contain_text("分析报告")
            expect(page.locator("#automation-runs")).to_contain_text("报告详情")
            page.locator('#history-reports-only-runs').uncheck()
            page.evaluate(
                """async () => {
                    const response = await window.GmsApi.requestRaw('/api/automation/worker/tick?executor=stub', {method: 'POST'});
                    if (!response.ok) throw new Error(`stub tick failed: ${response.status}`);
                    await loadRuns();
                }"""
            )
            page.locator("#history-status-runs").select_option("queued")
            expect(page.locator("#history-status-runs")).to_have_value("queued")
        finally:
            page.close()

    def test_automation_admin_action_prompts_and_retries_after_elevation(self):
        page = self.new_page()
        tick_attempts = []

        def fulfill_automation(route):
            path = route.request.url.split("?", 1)[0]
            if path.endswith("/api/automation/worker/tick"):
                tick_attempts.append(route.request.url)
                if len(tick_attempts) == 1:
                    route.fulfill(
                        status=403,
                        content_type="application/json",
                        body=json.dumps({
                            "detail": {
                                "message": "Elevation required",
                                "elevation_required": True,
                            }
                        }),
                    )
                    return
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"success": True, "data": (None if path.endswith("/worker/tick") else {"items": []})}),
            )

        page.route("**/api/automation/**", fulfill_automation)
        page.route(
            "**/api/cluster/status",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "success": True,
                    "enabled": False,
                    "local_worker_id": "ats-worker-controller",
                }),
            ),
        )
        page.route(
            "**/api/devices/list*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body="[]",
            ),
        )
        page.route(
            "**/api/test/suites",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body='{"suites":[]}',
            ),
        )
        try:
            page.goto(f"{self.base_url}/automation", wait_until="domcontentloaded")
            page.wait_for_function(
                "document.documentElement.dataset.initialDataState === 'settled'"
            )
            result = page.evaluate(
                """async () => {
                    window.__elevationLabels = [];
                    window.requestElevatedAccess = async label => {
                        window.__elevationLabels.push(label);
                        return true;
                    };
                    const response = await api(
                        '/api/automation/worker/tick?executor=stub',
                        {method: 'POST'}
                    );
                    return {
                        response,
                        labels: window.__elevationLabels,
                        allocatedLabel: statusLabel('allocated'),
                        failedLabel: statusLabel('test_failed')
                    };
                }"""
            )
            self.assertEqual(len(tick_attempts), 2)
            self.assertEqual(
                result["labels"],
                ["执行 GMS ATS 管理操作"],
            )
            self.assertEqual(result["allocatedLabel"], "已分配")
            self.assertEqual(result["failedLabel"], "测试失败")
        finally:
            page.close()

    def test_automation_lunch_targets_follow_selected_workspace(self):
        page = self.new_page()

        def fulfill_automation(route):
            path = route.request.url.split("?", 1)[0]
            if path.endswith("/api/automation/dashboard"):
                data = {"run_total": 0, "run_by_status": {}, "run_by_profile": {}}
            elif path.endswith("/api/automation/profiles"):
                data = {"items": [{
                    "id": "manual",
                    "name": "Manual",
                    "build": {},
                    "test_plan": {},
                }]}
            elif path.endswith("/api/automation/runs"):
                data = {"items": []}
            elif path.endswith("/api/automation/worker/status"):
                data = {"running": False, "interval_seconds": 5, "last_tick_seconds_ago": None}
            else:
                data = {"items": []}
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"success": True, "data": data}),
            )

        def fulfill_build(route):
            path = route.request.url.split("?", 1)[0]
            if path.endswith("/api/build/servers"):
                data = {"items": [{
                    "id": "mock-build",
                    "name": "Mock Build",
                    "workspace_root": "/src",
                    "auth": {"type": "env_password"},
                }]}
            elif path.endswith("/api/build/templates"):
                data = {"items": [
                    {
                        "id": "mock-template",
                        "name": "Mock Template",
                        "server_id": "mock-build",
                        "init_commands": ["source build/envsetup.sh", "lunch {lunch_target}"],
                        "command": "{build_command}",
                        "parameters_schema": {
                            "build_command": {"default": "./build.sh -UCKApu -J 8"}
                        },
                    },
                    {
                        "id": "mock-clean-template",
                        "name": "Mock Clean Template",
                        "server_id": "mock-build",
                        "init_commands": ["source build/envsetup.sh", "lunch {lunch_target}"],
                        "command": "{build_command}",
                        "parameters_schema": {
                            "build_command": {"default": "./build.sh -UACKApu -J 8"}
                        },
                    },
                ]}
            elif path.endswith("/api/build/discover/workspaces"):
                data = {"items": ["6_Android16_0623", "other_Android16"]}
            elif path.endswith("/api/build/discover/lunch-options"):
                request = json.loads(route.request.post_data or "{}")
                workspace = request.get("workspace", "")
                data = {"items": (
                    ["rk3576_u-userdebug", "rk3576_u-user"]
                    if workspace.endswith("6_Android16_0623")
                    else ["rk3566_rgo-userdebug"]
                )}
            elif path.endswith("/api/build/jobs"):
                data = {"items": []}
            else:
                data = {}
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"success": True, "data": data}),
            )

        page.route("**/api/automation/**", fulfill_automation)
        page.route("**/api/build/**", fulfill_build)
        page.route(
            "**/api/config/client",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"wifi": {"ssid": "Lab WiFi", "password": "", "has_password": True}}),
            ),
        )
        page.route(
            "**/api/cluster/**",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body='{"enabled":false,"local_worker_id":"ats-worker-controller","workers":[]}',
            ),
        )
        page.route(
            "**/api/test/suites",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"suites":[{"test_type":"CTS","tools_path":"/suite/android-cts/tools","available":True}]}),
            ),
        )
        page.route(
            "**/api/test/suites/files?*",
            lambda route: route.fulfill(
                status=200, content_type="application/json",
                body=json.dumps({"success": True, "data": {"path": "results", "items": [
                    {"name": "2026.12.12_10.09.27.529_2453", "type": "directory"},
                    {"name": "notes.txt", "type": "file"},
                ]}}),
            ),
        )
        page.route(
            "**/api/devices/list*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body="[]",
            ),
        )
        try:
            page.goto(f"{self.base_url}/automation", wait_until="domcontentloaded")
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            page.evaluate("document.querySelector('button[data-workflow=\"create\"]').click()")
            guided_copy_layout = page.locator("#workflow-pane-create .guided-copy").first.evaluate(
                """element => ({
                    display: getComputedStyle(element).display,
                    whiteSpace: getComputedStyle(element).whiteSpace,
                })"""
            )
            self.assertEqual(guided_copy_layout, {"display": "flex", "whiteSpace": "nowrap"})
            expect(page.locator("#automation-profile")).to_have_value("manual")
            page.select_option("#automation-flash-mode", "build")
            page.locator("#task-wizard-next").click()
            expect(page.locator("#build-server")).to_have_value("mock-build")
            expect(page.locator("#build-template-hint")).to_contain_text("source build/envsetup.sh")
            expect(page.locator(".build-panel-actions")).to_contain_text("仅编译（调试）")
            build_select_edges = page.locator(".build-source-row").evaluate(
                """element => {
                    const server = element.querySelector('#build-server').getBoundingClientRect();
                    const template = element.querySelector('#build-template').getBoundingClientRect();
                    return {serverTop: server.top, serverBottom: server.bottom,
                            templateTop: template.top, templateBottom: template.bottom};
                }"""
            )
            self.assertAlmostEqual(build_select_edges["serverTop"], build_select_edges["templateTop"], delta=0.5)
            self.assertAlmostEqual(build_select_edges["serverBottom"], build_select_edges["templateBottom"], delta=0.5)
            page.select_option("#build-template", "mock-clean-template")
            expect(page.locator("#build-command")).to_have_value("./build.sh -UACKApu -J 8")
            command_and_targets = page.locator("#automation-build-fields").evaluate(
                """element => {
                    const command = element.querySelector('#build-command').getBoundingClientRect();
                    const workspace = element.querySelector('#build-workspace').getBoundingClientRect();
                    const lunch = element.querySelector('#build-lunch-target').getBoundingClientRect();
                    return {commandTop: command.top, workspaceBottom: workspace.bottom,
                            workspaceLeft: workspace.left, lunchLeft: lunch.left,
                            workspaceWidth: workspace.width, lunchWidth: lunch.width,
                            lunchTop: lunch.top, lunchBottom: lunch.bottom,
                            serverTop: element.querySelector('#build-server').getBoundingClientRect().top,
                            workerTop: document.querySelector('#automation-worker').getBoundingClientRect().top};
                }"""
            )
            self.assertLess(command_and_targets["workspaceBottom"], command_and_targets["lunchTop"])
            self.assertLess(command_and_targets["lunchBottom"], command_and_targets["commandTop"])
            self.assertAlmostEqual(command_and_targets["workspaceLeft"], command_and_targets["lunchLeft"], delta=0.5)
            self.assertAlmostEqual(command_and_targets["workspaceWidth"], command_and_targets["lunchWidth"], delta=0.5)
            self.assertAlmostEqual(command_and_targets["serverTop"], command_and_targets["workerTop"], delta=0.5)
            expect(page.locator(".build-config-heading")).to_have_count(0)
            tab_texts = page.locator(".workflow-tab").all_text_contents()
            self.assertEqual(tab_texts[:2], ["自动化任务", "定时计划"])
            self.assertTrue(tab_texts[2].startswith("运行告警"), tab_texts)
            page.wait_for_function("!document.querySelector('#build-workspace-refresh').disabled")
            page.evaluate("document.querySelector('#build-workspace-refresh').click()")
            expect(page.locator("#build-password-input")).to_have_count(0)

            expect(page.locator("#build-lunch-status")).to_have_class(re.compile(r"\bready\b"))
            self.assertEqual(
                page.locator("#build-lunch-target option").all_text_contents(),
                ["rk3576_u-userdebug", "rk3576_u-user"],
            )
            expect(page.locator("#build-lunch-status")).to_contain_text("当前源码树")

            page.select_option("#build-workspace", "/src/other_Android16")
            page.wait_for_function(
                "document.querySelector('#build-lunch-target').value === 'rk3566_rgo-userdebug'"
            )
            self.assertEqual(
                page.locator("#build-lunch-target option").all_text_contents(),
                ["rk3566_rgo-userdebug"],
            )
            expect(page.locator("#build-lunch-status")).to_contain_text("当前源码树")

            # Real editable control; user input must reach the same plan used
            # by preflight, launch and independent compilation.
            custom_command = "./build.sh -UCKApu -J 12"
            page.locator("#build-command").fill(custom_command)
            page.locator('[data-click="useDefaultWorkflowWifi"]').click()
            expect(page.locator("#automation-wifi-ssid")).to_have_value("Lab WiFi")
            plan = page.evaluate("collectTestPlan()")
            self.assertEqual(plan["build"]["parameters"]["build_command"], custom_command)
            self.assertEqual(plan["wifi"], {"ssid": "Lab WiFi"})
            page.locator("#task-wizard-next").click()
            expect(page.locator("#automation-retry-fields")).to_be_hidden()
            page.locator("#automation-test-mode").select_option("retry")
            expect(page.locator("#automation-retry-fields")).to_be_visible()
            expect(page.locator("#automation-test-module")).to_be_hidden()
            page.locator('[data-click="browseRetryReports"]').click()
            options = page.locator("#automation-retry-report-options")
            expect(options).to_be_visible()
            expect(options.locator("option")).to_have_count(2)
            options.select_option("2026.12.12_10.09.27.529_2453")
            expect(page.locator("#automation-retry-dir")).to_have_value("2026.12.12_10.09.27.529_2453")
            expect(options).to_be_hidden()
            self.assertEqual(page.evaluate("collectTestPlan().retry_dir"), "2026.12.12_10.09.27.529_2453")
            page.locator("#automation-test-mode").select_option("normal")
            expect(page.locator("#automation-retry-fields")).to_be_hidden()
            expect(page.locator("#automation-test-module")).to_be_visible()
            self.assertIsNone(page.evaluate("collectTestPlan().retry_dir ?? null"))
            page.locator("#task-wizard-next").click()
            review = page.locator("#task-review")
            expect(review).to_contain_text(custom_command)
            expect(review).to_contain_text("Lab WiFi")
            expect(review.locator(".ats-wizard-group")).to_have_count(4)
        finally:
            page.close()

    def test_automation_shows_local_controller_and_responsive_device_picker(self):
        page = self.new_page()
        page.set_viewport_size({"width": 1792, "height": 856})

        def json_response(route, payload):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(payload),
            )

        def fulfill_automation(route):
            path = route.request.url.split("?", 1)[0]
            if path.endswith("/api/automation/dashboard"):
                data = {"run_total": 0, "run_by_status": {}, "run_by_profile": {}}
            elif path.endswith("/api/automation/profiles"):
                data = {"items": []}
            elif path.endswith("/api/automation/worker/status"):
                data = {"running": False, "interval_seconds": 5, "last_tick_seconds_ago": None}
            else:
                data = {"items": []}
            json_response(route, {"success": True, "data": data})

        def fulfill_cluster(route):
            path = route.request.url.split("?", 1)[0]
            if path.endswith("/api/cluster/status"):
                payload = {
                    "success": True,
                    "enabled": True,
                    "remote_dispatch_enabled": True,
                    "local_worker_id": "ats-worker-controller",
                }
            elif path.endswith("/api/cluster/workers"):
                payload = {
                    "success": True,
                    "workers": [
                        {
                            "id": "ats-worker-controller",
                            "name": "hcq@172.16.14.233",
                            "address": "172.16.14.233",
                            "status": "online",
                            "agent_version": "controller-0.1.0",
                        },
                        {
                            "id": "worker-1",
                            "name": "ATS Worker",
                            "address": "172.16.14.246",
                            "status": "online",
                            "agent_version": "0.3.1",
                        },
                    ],
                }
            elif path.endswith("/api/cluster/devices"):
                payload = {
                    "success": True,
                    "devices": [
                        {
                            "id": f"worker-1:DEVICE-{index}",
                            "state": "available",
                            "transport": "adb_proxy" if index == 1 else "local_usb",
                            "properties": {
                                "adb_proxy_source_worker_id": "worker-source"
                            } if index == 1 else {},
                        }
                        for index in range(1, 13)
                    ],
                }
            elif path.endswith("/api/cluster/suites"):
                payload = {"success": True, "suites": [
                    {"available": True, "suite_type": "CTS", "suite_version": "15_r1",
                     "tools_path": "/suite/android-cts-15_r1/tools"},
                    {"available": True, "suite_type": "CTS", "suite_version": "16_r2",
                     "tools_path": "/suite/android-cts-16_r2/tools"},
                    {"available": True, "suite_type": "GTS", "suite_version": "14.1-R1",
                     "tools_path": "/suite/android-gts-14.1-R1/tools"},
                ]}
            else:
                payload = {"success": True}
            json_response(route, payload)

        page.route("**/api/automation/**", fulfill_automation)
        page.route("**/api/cluster/**", fulfill_cluster)
        try:
            page.goto(f"{self.base_url}/automation", wait_until="domcontentloaded")
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            page.evaluate("document.querySelector('button[data-workflow=\"create\"]').click()")
            page.select_option("#automation-flash-mode", "build")
            page.locator("#task-wizard-next").click()
            page.wait_for_function(
                "document.querySelectorAll('#automation-device-list input').length === 12"
            )

            local_option = page.locator('#automation-worker option[value="ats-worker-controller"]')
            expect(local_option).to_have_attribute("disabled", "")
            expect(local_option).to_contain_text("172.16.14.233")
            expect(local_option).to_contain_text("未安装 ATS Agent")
            expect(page.locator("#automation-worker")).to_have_value("worker-1")
            expect(page.locator("#automation-devices")).to_have_count(0)
            columns = page.locator("#automation-device-list").evaluate(
                "element => getComputedStyle(element).gridTemplateColumns.split(' ').length"
            )
            self.assertEqual(columns, 2)
            device_list_size = page.locator("#automation-device-list").evaluate(
                "element => ({height: element.clientHeight, scrollHeight: element.scrollHeight})"
            )
            self.assertLessEqual(device_list_size["height"], 110)
            self.assertGreater(device_list_size["scrollHeight"], device_list_size["height"])
            device_header_layout = page.locator(".device-field-copy").evaluate(
                """element => ({
                    display: getComputedStyle(element).display,
                    whiteSpace: getComputedStyle(element).whiteSpace,
                })"""
            )
            self.assertEqual(
                device_header_layout,
                {"display": "flex", "whiteSpace": "normal"},
            )
            expect(page.locator("#automation-device-list")).to_contain_text(
                "ADB Proxy · worker-source · 仅免刷机测试"
            )
            adb_proxy = page.locator('#automation-device-list input[data-transport="adb_proxy"]')
            expect(adb_proxy).to_be_disabled()
            page.locator("#task-wizard-back").click()
            page.select_option("#automation-flash-mode", "skip")
            page.locator("#task-wizard-next").click()
            expect(adb_proxy).to_be_enabled()
            for width, expected in ((1792, 4), (860, 3), (620, 2), (390, 1)):
                with self.subTest(width=width):
                    page.set_viewport_size({"width": width, "height": 856})
                    grid = page.locator("#automation-device-list")
                    layout = grid.evaluate("""element => ({
                        columns: getComputedStyle(element).gridTemplateColumns.split(' ').length,
                        width: element.clientWidth, scrollWidth: element.scrollWidth,
                        height: element.clientHeight, scrollHeight: element.scrollHeight
                    })""")
                    self.assertEqual(layout["columns"], expected, layout)
                    self.assertLessEqual(layout["scrollWidth"], layout["width"] + 1, layout)
                    self.assertLessEqual(layout["height"], 110, layout)
                    if expected < 4:
                        self.assertGreater(layout["scrollHeight"], layout["height"], layout)
            page.set_viewport_size({"width": 1792, "height": 856})
            self.capture_ats_evidence(page, '09-four-column-devices')
            expect(page.locator("#flash-mode-hint")).to_contain_text("仅测试")
            page.locator("#task-wizard-next").click()
            self.assertEqual(
                page.locator("#automation-test-type option").all_text_contents(),
                ["CTS", "GSI", "GTS", "GTS-ROOT", "GTS-INTERACTIVE", "STS", "VTS", "APTS"],
            )
            expect(page.locator("#automation-test-suite")).to_have_value(
                "/suite/android-cts-16_r2/tools"
            )
            self.assertIn(
                "/suite/android-gts-14.1-R1/tools",
                page.locator("#automation-test-suite option").all_text_contents(),
            )
            page.select_option("#automation-test-type", "GTS-ROOT")
            expect(page.locator("#automation-test-suite")).to_have_value(
                "/suite/android-gts-14.1-R1/tools"
            )
            page.select_option("#automation-test-type", "GTS-INTERACTIVE")
            expect(page.locator("#automation-test-suite")).to_have_value(
                "/suite/android-gts-14.1-R1/tools"
            )
            page.select_option("#automation-test-type", "APTS")
            expect(page.locator("#automation-test-suite")).to_have_value(
                "/suite/android-gts-14.1-R1/tools"
            )
            # Verify geometry against the dialog rather than the removed full-page form.
            page.set_viewport_size({"width": 1440, "height": 720})
            box = page.locator("#workflow-pane-create .modal-content").bounding_box()
            footer = page.locator("#workflow-pane-create .modal-buttons").bounding_box()
            self.assertGreaterEqual(box["x"], 0)
            self.assertGreaterEqual(box["y"], 0)
            self.assertLessEqual(box["x"] + box["width"], 1440)
            self.assertLessEqual(box["y"] + box["height"], 720)
            self.assertLessEqual(footer["y"] + footer["height"], box["y"] + box["height"])
            page.locator("#task-wizard-next").click()
            expect(page.locator("#automation-create-run")).to_be_visible()
            page.locator("#workflow-pane-create .modal-close").click()
            for workflow_name in ["plans", "runs"]:
                page.locator(f'.workflow-tab[data-workflow="{workflow_name}"]').click()
                pane_top_gap = page.locator(f"#workflow-pane-{workflow_name}").evaluate(
                    """pane => {
                        const surface = pane.closest('.workflow-surface');
                        return pane.getBoundingClientRect().top - surface.getBoundingClientRect().top
                            - (parseFloat(getComputedStyle(surface).paddingTop) || 0);
                    }"""
                )
                self.assertLessEqual(abs(pane_top_gap), 1)
        finally:
            page.close()
