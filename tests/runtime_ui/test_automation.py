"""Automation workflows, permissions and workspace selection."""

import json
import os
import re
from pathlib import Path

from features.build.models import build_environment_policy
from tests.runtime_ui.button_geometry import BUTTON_GAP_INVENTORY
from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeAutomationTests(RuntimeUiHarness):
    def capture_ats_evidence(self, page, name):
        target = os.environ.get("GMS_UI_PREVIEW_DIR")
        if target:
            folder = Path(target) / "ats-two-page"
            folder.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(folder / (name + ".png")))
            original = page.viewport_size
            samples = {}
            try:
                for width in (1920, 1792, 1440, 1280, 768, 390):
                    page.set_viewport_size({"width": width, "height": 856})
                    samples[str(width)] = page.locator("body").evaluate(BUTTON_GAP_INVENTORY)
            finally:
                if original:
                    page.set_viewport_size(original)
                (folder / (name + "-button-gaps.json")).write_text(
                    json.dumps(samples, ensure_ascii=False, indent=2), encoding="utf-8"
                )

    def test_build_log_selection_does_not_expose_previous_job_or_prompt_for_archive(self):
        page = self.new_page()
        try:
            page.goto(f"{self.base_url}/automation", wait_until="domcontentloaded")
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            result = page.evaluate("""async () => {
                const originalApi = api;
                const originalPassword = getBuildPassword;
                const originalLoadJobs = loadBuildJobs;
                let prompts = 0;
                let unblock;
                const encodePage = text => {
                    const bytes = new TextEncoder().encode(text);
                    let binary = '';
                    for (let index = 0; index < bytes.length; index += 0x8000) {
                        binary += String.fromCharCode(...bytes.subarray(index, index + 0x8000));
                    }
                    return {
                        content: btoa(binary), encoding: 'base64', attempt_generation: 0,
                        log_state: 'final',
                        coverage: {
                            start: 0, end: bytes.length, total: bytes.length,
                            next_offset: null, source_complete: true,
                        },
                    };
                };
                try {
                    getBuildPassword = async () => { prompts++; throw new Error('unexpected password prompt'); };
                    loadBuildJobs = async () => {};
                    api = async path => {
                        if (path === '/api/build/jobs/first') return {
                            id: 'first', status: 'failed', attempt_generation: 0,
                            can_execute: true, server_id: 'remote',
                            log_archive: {state: 'archived'}
                        };
                        if (path.startsWith('/api/build/jobs/first/log?')) return encodePage('FIRST PRIVATE LOG');
                        if (path === '/api/build/jobs/second') {
                            await new Promise(resolve => { unblock = resolve; });
                            return {id: 'second', status: 'failed', attempt_generation: 0};
                        }
                        if (path.startsWith('/api/build/jobs/second/log?')) throw new Error('read failed');
                        return originalApi(path);
                    };
                    const signal = new AbortController().signal;
                    await readBuildLog('first', false, signal);
                    const first = filteredBuildLog();
                    const loading = readBuildLog('second', true, signal);
                    const pending = {
                        text: qs('build-log').textContent,
                        snapshot: filteredBuildLog(),
                        archive: selectedBuildArchiveState
                    };
                    unblock();
                    await loading;
                    return {
                        first, pending, prompts,
                        final: qs('build-log').textContent,
                        snapshot: filteredBuildLog(),
                        hasTitleControl: Boolean(qs('build-log-title')),
                    };
                } finally {
                    api = originalApi;
                    getBuildPassword = originalPassword;
                    loadBuildJobs = originalLoadJobs;
                }
            }""")
            self.assertEqual(result["first"], "FIRST PRIVATE LOG")
            self.assertEqual(result["prompts"], 0)
            self.assertNotIn("FIRST PRIVATE LOG", result["pending"]["text"])
            self.assertEqual(result["pending"]["snapshot"], "")
            self.assertEqual(result["pending"]["archive"], "")
            self.assertIn("读取失败", result["final"])
            self.assertEqual(result["snapshot"], "")
            self.assertFalse(result["hasTitleControl"])
        finally:
            page.close()

    def test_build_log_reads_full_history_and_resumes_incrementally(self):
        page = self.new_page()
        try:
            page.goto(f"{self.base_url}/automation", wait_until="domcontentloaded")
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            result = page.evaluate("""async () => {
                const originalApi = api;
                const originalLoadJobs = loadBuildJobs;
                const signal = new AbortController().signal;
                let complete = false;
                let bytes = new TextEncoder().encode(
                    Array.from({length: 12000}, (_, index) =>
                        String(index + 1).padStart(5, '0') + ' ' + 'x'.repeat(36) + '\\n'
                    ).join('')
                );
                const initialText = new TextDecoder().decode(bytes);
                const offsets = [];
                const toBase64 = value => {
                    let binary = '';
                    for (let index = 0; index < value.length; index += 0x8000) {
                        binary += String.fromCharCode(...value.subarray(index, index + 0x8000));
                    }
                    return btoa(binary);
                };
                try {
                    loadBuildJobs = async () => {};
                    api = async path => {
                        if (path === '/api/build/jobs/large') return {
                            id: 'large', status: complete ? 'completed' : 'running',
                            attempt_generation: 3, can_execute: false,
                            log_archive: {state: 'local'}
                        };
                        if (path.startsWith('/api/build/jobs/large/log?')) {
                            const url = new URL(path, location.origin);
                            const offset = Number(url.searchParams.get('byte_offset'));
                            const limit = Number(url.searchParams.get('byte_limit'));
                            offsets.push(offset);
                            const end = Math.min(offset + limit, bytes.length);
                            const chunk = bytes.subarray(offset, end);
                            return {
                                content: toBase64(chunk), encoding: 'base64',
                                attempt_generation: 3,
                                log_state: complete && end === bytes.length ? 'final' : 'writing',
                                coverage: {
                                    start: offset, end, total: bytes.length,
                                    next_offset: complete && end === bytes.length ? null : end,
                                    source_complete: complete && end === bytes.length,
                                },
                            };
                        }
                        return originalApi(path);
                    };
                    await readBuildLog('large', false, signal);
                    const first = filteredBuildLog();
                    const firstOffset = buildLogByteOffset;
                    const firstOffsets = offsets.slice();
                    const appended = new TextEncoder().encode('APPENDED AFTER REFRESH\\n');
                    const extended = new Uint8Array(bytes.length + appended.length);
                    extended.set(bytes);
                    extended.set(appended, bytes.length);
                    bytes = extended;
                    await readBuildLog('large', true, signal);
                    const afterAppend = filteredBuildLog();
                    const appendRequestOffset = offsets[offsets.length - 1];
                    complete = true;
                    await readBuildLog('large', true, signal);
                    const finalComplete = buildLogSourceComplete;
                    const requestsAtCompletion = offsets.length;
                    await readBuildLog('large', true, signal);
                    return {
                        first, initialText, firstOffset, firstOffsets, afterAppend,
                        appendRequestOffset, finalComplete, requestsAtCompletion,
                        requestsAfterStableRefresh: offsets.length,
                        lineCount: first.trimEnd().split('\\n').length,
                        hasTitleControl: Boolean(qs('build-log-title')),
                    };
                } finally {
                    api = originalApi;
                    loadBuildJobs = originalLoadJobs;
                }
            }""")
            self.assertEqual(result["first"], result["initialText"])
            self.assertGreater(result["lineCount"], 5000)
            self.assertEqual(result["firstOffsets"][0], 0)
            self.assertGreaterEqual(len(result["firstOffsets"]), 2)
            self.assertEqual(result["appendRequestOffset"], result["firstOffset"])
            self.assertTrue(result["afterAppend"].endswith("APPENDED AFTER REFRESH\n"))
            self.assertTrue(result["finalComplete"])
            self.assertEqual(result["requestsAfterStableRefresh"], result["requestsAtCompletion"])
            self.assertFalse(result["hasTitleControl"])
        finally:
            page.close()

    def test_final_build_log_paginates_after_source_is_closed(self):
        page = self.new_page()
        try:
            page.goto(f"{self.base_url}/automation", wait_until="domcontentloaded")
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            result = page.evaluate("""async () => {
                const originalApi = api;
                const originalLoadJobs = loadBuildJobs;
                const signal = new AbortController().signal;
                const lines = Array.from({length: 12000}, (_, index) =>
                    String(index + 1).padStart(5, '0') + ' ' + 'y'.repeat(36)
                ).join(String.fromCharCode(10)) + String.fromCharCode(10);
                // Split the three-byte character across the first 256 KiB page.
                const bytes = new TextEncoder().encode(
                    'y'.repeat(262143) + '中' + String.fromCharCode(10) + lines
                );
                const expected = new TextDecoder().decode(bytes);
                const offsets = [];
                const toBase64 = value => {
                    let binary = '';
                    for (let index = 0; index < value.length; index += 0x8000) {
                        binary += String.fromCharCode(...value.subarray(index, index + 0x8000));
                    }
                    return btoa(binary);
                };
                try {
                    loadBuildJobs = async () => {};
                    api = async path => {
                        if (path === '/api/build/jobs/final-large') return {
                            id: 'final-large', status: 'completed', attempt_generation: 4,
                            can_execute: false, log_archive: {state: 'local'}
                        };
                        if (path.startsWith('/api/build/jobs/final-large/log?')) {
                            const url = new URL(path, location.origin);
                            const offset = Number(url.searchParams.get('byte_offset'));
                            const limit = Number(url.searchParams.get('byte_limit'));
                            offsets.push(offset);
                            const end = Math.min(offset + limit, bytes.length);
                            const chunk = bytes.subarray(offset, end);
                            return {
                                content: toBase64(chunk), encoding: 'base64',
                                attempt_generation: 4, log_state: 'final',
                                coverage: {
                                    start: offset, end, total: bytes.length,
                                    next_offset: end < bytes.length ? end : null,
                                    source_complete: true,
                                    response_complete: offset === 0 && end === bytes.length,
                                },
                            };
                        }
                        return originalApi(path);
                    };
                    await readBuildLog('final-large', true, signal);
                    return {
                        actual: filteredBuildLog(), expected, offsets,
                        sourceComplete: buildLogSourceComplete,
                        byteOffset: buildLogByteOffset,
                    };
                } finally {
                    api = originalApi;
                    loadBuildJobs = originalLoadJobs;
                }
            }""")
            self.assertEqual(result["actual"], result["expected"])
            self.assertGreaterEqual(len(result["offsets"]), 2)
            self.assertEqual(result["offsets"][0], 0)
            self.assertTrue(result["sourceComplete"])
            self.assertEqual(result["byteOffset"], len(result["expected"].encode("utf-8")))
        finally:
            page.close()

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
            # The shared pinned frame remains unchanged at a given viewport.
            def geometry():
                return [dialog.locator(selector).bounding_box()
                        for selector in ('.modal-content', '.modal-header',
                                         '.task-wizard-steps', '.modal-buttons')]

            baseline = geometry()
            def assert_fixed():
                for before, after in zip(baseline, geometry()):
                    for axis in ('x', 'y', 'width', 'height'):
                        self.assertAlmostEqual(before[axis], after[axis], delta=1)

            frame_height = baseline[0]["height"]
            self.assertAlmostEqual(frame_height,
                page.evaluate("Math.min(0.8 * innerHeight, innerHeight - 16)"), delta=1)
            expect(dialog.locator('.profile-panel > .panel-header')).to_contain_text('固件选择与基础配置')
            expect(dialog.locator('#task-review-flow')).to_have_count(0)
            expect(dialog.locator('.task-wizard-steps button')).to_have_count(4)
            self.assertEqual(dialog.locator('.task-wizard-steps button').all_text_contents(),
                             ['1 固件', '2 测试', '3 设备', '4 执行'])

            def assert_step_widths():
                layout = dialog.locator('.task-wizard-steps').evaluate("""nav => {
                    const rect = nav.getBoundingClientRect();
                    const toolbar = nav.parentElement.getBoundingClientRect();
                    const tokens = getComputedStyle(nav);
                    return {
                        width: rect.width, available: toolbar.width,
                        standard: parseFloat(tokens.getPropertyValue('--ui-action-width-long')),
                        height: rect.height,
                        dense: parseFloat(tokens.getPropertyValue('--ui-control-height-dense')),
                        buttons: [...nav.querySelectorAll('button')].map(btn => {
                            const box = btn.getBoundingClientRect();
                            return {width: box.width, height: box.height, top: box.top,
                                    left: box.left, right: box.right,
                                    clipped: btn.scrollWidth > btn.clientWidth + 1};
                        })
                    };
                }""")
                self.assertAlmostEqual(layout['width'], min(4 * layout['standard'], layout['available']), delta=1)
                self.assertAlmostEqual(layout['height'], layout['dense'], delta=1)
                for button in layout['buttons']:
                    self.assertAlmostEqual(button['width'], layout['width'] / 4, delta=1)
                    self.assertAlmostEqual(button['height'], layout['height'], delta=1)
                    self.assertAlmostEqual(button['top'], layout['buttons'][0]['top'], delta=1)
                    self.assertFalse(button['clipped'], layout)
                for left, right in zip(layout['buttons'], layout['buttons'][1:]):
                    self.assertAlmostEqual(left['right'], right['left'], delta=1)

            assert_step_widths()
            for viewport in (1280, 960, 390):
                with self.subTest(step_viewport=viewport):
                    page.set_viewport_size({'width': viewport, 'height': 856})
                    assert_step_widths()
            page.set_viewport_size({'width': 1792, 'height': 856})
            assert_fixed()
            self.assert_native_text_selection(page, dialog.locator('.modal-title'))
            expect(page.locator('#automation-worker')).to_be_hidden()
            expect(page.locator('#automation-aoa-profile')).to_be_hidden()
            expect(page.locator('#automation-test-enabled')).to_be_hidden()
            expect(page.locator('#automation-create-run')).to_be_hidden()
            expect(dialog.locator('.task-wizard-steps [aria-current="step"]')).to_have_count(1)
            colors = dialog.locator('.task-wizard-steps button').evaluate_all(
                "buttons => buttons.map(button => getComputedStyle(button).backgroundColor)"
            )
            self.assertNotEqual(colors[0], colors[1])
            expect(page.locator('#task-wizard-next')).to_have_text('下一步')
            self.capture_ats_evidence(page, '01-task-type')
            page.locator('#automation-flash-mode').select_option('firmware')
            expect(page.locator('#automation-artifact')).to_be_visible()
            expect(page.locator('#automation-artifact-browse')).to_be_visible()
            expect(page.locator('#build-config-section')).to_be_hidden()
            assert_fixed()
            self.capture_ats_evidence(page, '02-existing-firmware')
            page.locator('#task-wizard-next').click()
            expect(page.locator('#automation-artifact')).to_be_focused()
            expect(page.locator('.task-wizard')).to_have_attribute('data-wizard-step', '1')
            page.locator('#automation-flash-mode').select_option('build')
            expect(page.locator('#automation-artifact')).to_be_hidden()
            expect(page.locator('#build-config-section')).to_be_visible()
            assert_fixed()
            self.capture_ats_evidence(page, '03-sdk-build')
            expect(dialog.locator('.task-section-links').get_by_text('AOA / Wi-Fi')).to_have_count(0)
            dialog.locator('.task-section-links').get_by_text('准备方式').click()
            expect(dialog.locator('#automation-flash-mode')).to_be_focused()
            page.locator('#automation-flash-mode').select_option('skip')
            expect(page.locator('.build-panel')).to_be_hidden()
            assert_fixed()
            self.capture_ats_evidence(page, '04-test-only')
            page.locator('#task-wizard-next').click()
            expect(page.locator('.task-wizard')).to_have_attribute('data-wizard-step', '2')
            expect(page.locator('#task-wizard-next')).to_have_text('下一步')
            expect(page.locator('#automation-test-enabled')).to_be_visible()
            expect(page.locator('#automation-aoa-profile')).to_be_hidden()
            expect(page.locator('#automation-create-run')).to_be_hidden()
            page.locator('#automation-test-enabled').uncheck()
            expect(page.locator('#automation-max-retries')).to_be_hidden()
            page.locator('#automation-test-enabled').check()
            expect(page.locator('#automation-max-retries')).to_be_visible()
            expect(page.locator('#automation-test-mode')).to_be_hidden()
            expect(page.locator('#automation-retry-delay')).to_be_disabled()
            expect(page.locator('#automation-retry-delay')).to_be_visible()
            expect(page.locator('#automation-preparations')).to_be_hidden()
            fields = [page.locator('#' + field).bounding_box() for field in
                      ('automation-test-type', 'automation-test-suite', 'automation-test-module', 'automation-test-case')]
            test_type, suite, module, case = fields
            self.assertAlmostEqual(test_type['y'], suite['y'], delta=1)
            self.assertLess(test_type['x'], suite['x'])
            self.assertAlmostEqual(module['x'], test_type['x'], delta=1)
            self.assertAlmostEqual(module['width'], suite['x'] + suite['width'] - test_type['x'], delta=1)
            self.assertAlmostEqual(case['width'], module['width'], delta=1)
            self.assertAlmostEqual(case['x'], module['x'], delta=1)
            self.assertGreater(case['y'], module['y'])
            report = page.locator('#automation-retry-dir').bounding_box()
            report_actions = page.locator('.ats-retry-report-row .ui-action-group').bounding_box()
            self.assertAlmostEqual(report['x'], module['x'], delta=1)
            self.assertGreater(report['y'], case['y'])
            self.assertAlmostEqual(report_actions['x'] + report_actions['width'],
                                   module['x'] + module['width'], delta=1)
            for field in ('automation-test-type', 'automation-test-suite',
                          'automation-test-module', 'automation-test-case', 'automation-retry-dir'):
                control = page.locator('#' + field).bounding_box()
                label = page.locator(f'label[for="{field}"]').bounding_box()
                self.assertLessEqual(label['x'] + label['width'], control['x'])
                self.assertAlmostEqual(label['y'] + label['height'] / 2,
                                       control['y'] + control['height'] / 2, delta=1)
            expect(page.locator('#automation-device-list')).to_be_hidden()
            expect(page.locator('[data-task-step="2"] [data-stage-retry-fields]')).to_have_count(0)
            expect(page.locator('#automation-selector-count')).to_be_hidden()
            expect(page.locator('#automation-queue-timeout, #automation-test-plan')).to_have_count(0)
            assert_fixed()
            expect(page.locator('#automation-shard-count')).to_be_visible()
            expect(page.locator('[data-advanced-test-options] summary')).to_have_count(0)
            assert_fixed()
            page.locator('.task-wizard').evaluate("element => { element.scrollTop = element.scrollHeight; }")
            assert_fixed()
            page.locator('#task-wizard-next').click()
            expect(page.locator('.task-wizard')).to_have_attribute('data-wizard-step', '3')
            expect(page.locator('#automation-worker')).to_be_visible()
            expect(page.locator('#automation-device-list')).to_be_visible()
            expect(page.locator('#automation-aoa-profile')).to_be_visible()
            expect(page.locator('#automation-wifi-enabled')).to_be_visible()
            expect(page.locator('[data-task-step="3"] #automation-selector-count')).to_have_count(1)
            expect(page.locator('.device-selector-panel')).to_be_visible()
            expect(page.locator('.device-selector-panel details')).to_have_count(0)
            expect(page.locator('#automation-selector-count')).to_be_visible()
            expect(page.locator('#automation-selector-serial_prefix')).to_be_visible()
            left_panel = page.locator('.device-execution-column')
            execution_card = left_panel.get_by_role('region', name='执行设备', exact=True)
            environment_card = left_panel.get_by_role('region', name='测试前设备环境（可选）')
            expect(execution_card.locator('#automation-device-list')).to_be_visible()
            expect(execution_card.locator('#automation-preparations')).to_have_count(0)
            expect(environment_card.locator('#automation-preparations')).to_be_visible()
            expect(environment_card.locator('#automation-wifi-ssid')).to_be_visible()
            expect(environment_card.get_by_text('Wi-Fi 连接重试（可选）', exact=True)).to_have_count(0)
            expect(left_panel.locator('details')).to_have_count(0)
            preparation_edges = page.evaluate("""() => {
                const devices = document.querySelector('#automation-device-list').getBoundingClientRect();
                const preparations = document.querySelector('#automation-preparations').getBoundingClientRect();
                return {devicesBottom: devices.bottom, preparationsTop: preparations.top,
                        devicesLeft: devices.left, preparationsLeft: preparations.left};
            }""")
            self.assertGreaterEqual(preparation_edges['preparationsTop'], preparation_edges['devicesBottom'])
            self.assertAlmostEqual(preparation_edges['devicesLeft'], preparation_edges['preparationsLeft'], delta=1)
            selector_edges = page.evaluate("""() => {
                const prep = document.querySelector('#automation-aoa-profile').closest('.panel').getBoundingClientRect();
                const rules = document.querySelector('.device-selector-panel').getBoundingClientRect();
                return {prepLeft: prep.left, prepRight: prep.right, prepBottom: prep.bottom,
                        rulesLeft: rules.left, rulesRight: rules.right, rulesTop: rules.top};
            }""")
            self.assertAlmostEqual(selector_edges['prepLeft'], selector_edges['rulesLeft'], delta=1)
            self.assertAlmostEqual(selector_edges['prepRight'], selector_edges['rulesRight'], delta=1)
            self.assertGreaterEqual(selector_edges['rulesTop'], selector_edges['prepBottom'])
            for width in (1792, 1280, 960, 390):
                with self.subTest(device_cards_width=width):
                    page.set_viewport_size({'width': width, 'height': 856})
                    cards = left_panel.locator(':scope > section').evaluate_all("""els => els.map(el => {
                        const r = el.getBoundingClientRect();
                        return {left:r.left,right:r.right,top:r.top,bottom:r.bottom};
                    })""")
                    self.assertEqual(len(cards), 2)
                    self.assertAlmostEqual(cards[0]['left'], cards[1]['left'], delta=1)
                    self.assertAlmostEqual(cards[0]['right'], cards[1]['right'], delta=1)
                    self.assertAlmostEqual(cards[1]['top'] - cards[0]['bottom'], 8, delta=1)
                    expect(environment_card.locator('#automation-wifi-ssid')).to_be_visible()
            page.set_viewport_size({'width': 1792, 'height': 856})
            expect(page.locator('#automation-flash-mode')).to_be_hidden()
            expect(page.locator('#automation-test-enabled')).to_be_hidden()
            expect(page.locator('#automation-create-run')).to_be_hidden()
            expect(dialog.locator('.task-section-links')).to_be_hidden()
            expect(dialog.locator('.task-section-links').get_by_text('目标设备')).to_have_count(0)
            expect(dialog.locator('#automation-aoa-profile')).to_be_in_viewport()
            aoa = dialog.locator('#automation-aoa-profile').bounding_box()
            ssid = dialog.locator('#automation-wifi-ssid')
            wifi_retry = dialog.locator('[data-stage-retry-options="device"]')
            attempts = wifi_retry.locator('[data-stage="wifi_connecting"][data-policy-key="max_attempts"]')
            delay = wifi_retry.locator('[data-stage="wifi_connecting"][data-policy-key="delay_seconds"]')
            expect(dialog.locator('[data-task-step="3"] details')).to_have_count(0)
            expect(ssid).to_be_visible()
            expect(ssid).to_be_disabled()
            expect(wifi_retry).to_be_visible()
            for field in (attempts, delay):
                expect(field).to_be_visible()
                expect(field).to_be_disabled()
            def retry_geometry():
                return wifi_retry.locator('.modal-form-row').evaluate_all("""rows => rows.map(row => {
                    const label = row.querySelector('label').getBoundingClientRect();
                    const input = row.querySelector('input').getBoundingClientRect();
                    return {labelY: label.y + label.height / 2, inputY: input.y + input.height / 2,
                            labelRight: label.right, inputLeft: input.left, inputHeight: input.height,
                            dense: parseFloat(getComputedStyle(row).getPropertyValue('--ui-control-height-dense'))};
                })""")
            retry_before = retry_geometry()
            self.assertEqual(len(retry_before), 2)
            for item in retry_before:
                self.assertAlmostEqual(item['labelY'], item['inputY'], delta=1)
                self.assertLessEqual(item['labelRight'], item['inputLeft'])
                self.assertAlmostEqual(item['inputHeight'], item['dense'], delta=1)
            self.assertAlmostEqual(retry_before[0]['inputY'], retry_before[1]['inputY'], delta=1)
            dialog.locator('#automation-wifi-enabled').check()
            expect(ssid).to_be_enabled()
            wifi_row = ssid.bounding_box()
            worker_row = dialog.locator('#automation-worker').bounding_box()
            aoa_wait = dialog.locator('#automation-aoa-wait').bounding_box()
            self.assertAlmostEqual(worker_row['x'], wifi_row['x'], delta=1)
            self.assertAlmostEqual(worker_row['width'], wifi_row['width'], delta=1)
            self.assertAlmostEqual(aoa['x'], aoa_wait['x'], delta=1)
            self.assertAlmostEqual(aoa['width'], aoa_wait['width'], delta=1)
            self.assertLess(wifi_row['x'], aoa['x'])
            expect(left_panel.locator('[data-stage-retry-options="device"]')).to_have_count(1)
            expect(attempts).to_be_enabled()
            expect(delay).to_be_enabled()
            attempts.fill("2")
            delay.fill("15")
            assert_fixed()
            dialog.locator('#automation-wifi-enabled').uncheck()
            expect(wifi_retry).to_be_visible()
            expect(ssid).to_be_disabled()
            expect(attempts).to_be_disabled()
            expect(delay).to_be_disabled()
            self.assertEqual(retry_geometry(), retry_before)
            dialog.locator('#automation-wifi-enabled').check()
            expect(attempts).to_have_value("2")
            expect(delay).to_have_value("15")
            attempts.fill("")
            delay.fill("")
            dialog.locator('#automation-wifi-enabled').uncheck()
            expect(wifi_retry).to_be_visible()
            expect(dialog.locator('#automation-gsi-recovery-profile')).to_be_hidden()
            assert_fixed()
            expect(page.locator('#task-wizard-next')).to_have_text('下一步')
            self.capture_ats_evidence(page, '04-device-configuration')
            page.locator('#task-wizard-next').click()
            expect(page.locator('.task-wizard')).to_have_attribute('data-wizard-step', '4')
            expect(page.locator('#task-review')).to_contain_text('设备当前固件')
            expect(dialog.locator('.launch-panel.panel')).to_have_count(0)
            expect(dialog.locator('.launch-panel details')).to_have_count(0)
            expect(dialog.locator('.launch-panel > .panel-header')).to_have_count(0)
            expect(dialog.locator('#task-review-flow')).to_have_count(0)
            expect(dialog.locator('.task-wizard-toolbar .task-wizard-steps')).to_be_visible()
            expect(dialog.locator('.task-wizard-toolbar .task-section-links')).to_be_hidden()
            launch_layout = page.evaluate("""() => {
                const panel = document.querySelector('.launch-panel');
                const body = panel.querySelector('.launch-body').getBoundingClientRect();
                const bounds = panel.getBoundingClientRect();
                const nav = document.querySelector('.task-wizard-steps').getBoundingClientRect();
                return {navBottom: nav.bottom,
                        bodyTop: body.top, bodyLeft: body.left, bodyWidth: body.width,
                        panelLeft: bounds.left, panelWidth: bounds.width};
            }""")
            self.assertLessEqual(launch_layout['navBottom'], launch_layout['bodyTop'])
            self.assertAlmostEqual(launch_layout['bodyLeft'], launch_layout['panelLeft'], delta=1)
            self.assertAlmostEqual(launch_layout['bodyWidth'], launch_layout['panelWidth'], delta=1)
            expect(dialog.locator('[data-preflight-status]')).to_have_text('等待预检')
            expect(dialog.locator('[data-review-group="test"]')).to_contain_text('自动 Retry')
            expect(page.locator('#automation-worker')).to_be_hidden()
            expect(page.locator('#automation-test-enabled')).to_be_hidden()
            expect(dialog.locator('.modal-buttons #automation-create-run')).to_be_visible()
            expect(dialog.locator('#automation-preflight #automation-preflight-run')).to_be_visible()
            expect(dialog.locator('.modal-buttons #task-wizard-next')).to_be_hidden()
            assert_fixed()
            self.capture_ats_evidence(page, '05-confirmation')
            for width, height in ((1792, 856), (1440, 900), (1280, 720), (960, 720)):
                with self.subTest(width=width, height=height):
                    page.set_viewport_size({"width": width, "height": height})
                    run_card = dialog.locator('[data-review-group="run"]').bounding_box()
                    device_card = dialog.locator('[data-review-group="device"]').bounding_box()
                    test_card = dialog.locator('[data-review-group="test"]').bounding_box()
                    self.assertAlmostEqual(run_card["x"], device_card["x"], delta=1)
                    self.assertGreater(device_card["y"], run_card["y"] + run_card["height"])
                    if width > 980:
                        self.assertAlmostEqual(device_card["y"], test_card["y"], delta=1)
                        self.assertLess(device_card["x"] + device_card["width"], test_card["x"])
                        self.assertAlmostEqual(run_card["x"] + run_card["width"],
                                               test_card["x"] + test_card["width"], delta=1)
                    else:
                        self.assertAlmostEqual(device_card["x"], test_card["x"], delta=1)
                        self.assertGreater(test_card["y"], device_card["y"] + device_card["height"])
                    launch = page.locator('#automation-create-run')
                    expect(launch).to_be_visible()
                    rect = launch.bounding_box()
                    footer = dialog.locator('.modal-buttons')
                    actions = footer.locator('button:visible')
                    self.assertEqual(actions.all_text_contents(), ['取消', '上一步', '运行预检', '加入定时计划', '预检并启动'])
                    self.assertTrue(footer.locator('.tech-footer-decoration').evaluate(
                        "el => getComputedStyle(el).order === getComputedStyle(el.parentElement.querySelector('button')).order"))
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
        # 新的持久预检任务协议：提交 + 轮询共享同一份已完成任务记录；
        # 旧 /runs/preflight 同步 stub 保留为兼容路由映射。
        preflight_task = {
            "task_id": "pf-ui-smoke",
            "status": "completed",
            "receipt_id": "pfr-ui-smoke",
            "result": {
                "ready": True,
                "worker_id": "ats-worker-controller",
                "test_type": "CTS",
                "test_suite": "",
                "devices": ["TESTSERIAL001"],
                "runtime_checked": True,
                "available_device_count": 1,
                "flash_mode": "firmware",
                "artifact_configured": True,
                "build_configured": False,
                "preflight_receipt_expires_at": "2030-01-01T00:00:00Z",
            },
        }

        def fulfill_automation(route):
            path = route.request.url.split("?", 1)[0]
            method = route.request.method
            data = {}
            if path.endswith("/api/automation/dashboard"):
                data = {"run_total": len(runs), "run_by_status": {}, "run_by_profile": {}}
            elif path.endswith("/api/automation/profiles"):
                data = {"items": []}
            elif path.endswith("/api/automation/runs/preflight/tasks") and method == "POST":
                data = preflight_task
            elif "/api/automation/runs/preflight/tasks/" in path:
                data = preflight_task if path.endswith("/preflight/tasks/pf-ui-smoke") else {}
            elif path.endswith("/api/automation/runs/preflight"):
                data = {
                    "ready": True,
                    "worker_id": "ats-worker-controller",
                    "test_type": "CTS",
                    "test_suite": "",
                    "devices": ["TESTSERIAL001"],
                    "runtime_checked": True,
                    "available_device_count": 1,
                    "flash_mode": "firmware",
                    "artifact_configured": True,
                    "build_configured": False,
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
            elif path.endswith("/api/automation/runs/ats_ui_smoke"):
                data = runs[0] if runs else {}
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
            page.fill("#automation-artifact", "/tmp/update.img")
            expect(page.locator("#artifact-mode-hint")).to_have_count(0)
            expect(page.locator("#build-server")).to_be_disabled()
            page.locator("#task-wizard-next").click()
            page.check('#automation-device-list input[value="TESTSERIAL001"]')
            page.locator("#task-wizard-next").click()
            page.locator("#task-wizard-next").click()
            page.locator("#automation-preflight-run").click()
            preflight = page.locator('#automation-preflight')
            expect(preflight.locator('[data-preflight-status]')).to_have_text('预检通过')
            expect(preflight.locator('[data-preflight-body]')).to_contain_text('TESTSERIAL001')
            expect(preflight.locator('[data-preflight-body]')).to_contain_text('已执行')
            expect(preflight.locator('[data-preflight-body]')).to_contain_text('1 台')
            self.assertEqual(runs, [])
            page.evaluate("invalidateRunPreflight()")
            expect(preflight.locator('[data-preflight-status]')).to_have_text('需要重新预检')
            expect(preflight.locator('[data-preflight-body]')).not_to_contain_text('TESTSERIAL001')
            page.locator("#automation-create-run").click()
            expect(page.locator('dialog[open]')).to_be_visible()
            self.assertEqual(runs, [])
            page.locator('dialog[open] button[type=submit]').click()
            expect(page.locator("#automation-toast")).to_contain_text("流水线已启动")
            expect(page.locator("#automation-events .event-line")).to_have_count(1)
            expect(page.locator("#automation-events .event-line-message")).to_contain_text("Tradefed started")
            page.locator('#ats-run-back').click()
            page.locator('#history-reports-only-runs').check()
            expect(page.locator("#automation-runs .task-row")).to_have_count(1)
            expect(page.locator("#automation-runs .task-row td > .task-line")).to_have_count(9)
            expect(page.locator("#automation-runs .task-line").first).to_have_css("flex-wrap", "nowrap")
            expect(page.locator("#automation-runs")).not_to_contain_text("分析报告")
            expect(page.locator("#automation-runs")).not_to_contain_text("报告详情")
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
            elif path.endswith("/profiles/manual/dry-run"):
                links = json.loads(route.request.post_data or "{}")["change_urls"]
                data = {"results": [
                    {"change_id": link.rsplit("/", 1)[-1], "patchset": "1",
                     "project": "rk/rkbin", "branch": "master", "matched": True}
                    for link in links
                ]}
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
                    "host": "build.example",
                    "username": "builder",
                    "port": 22,
                    "workspace_root": "/src",
                    "auth": {"type": "env_password"},
                }]}
            elif path.endswith("/api/build/templates"):
                data = {"items": [
                    {
                        "id": "mock-template",
                        "environment_schema": {"BUILD_NUMBER": {"pattern": "[0-9]{6}"}},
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
                        "environment_schema": {
                            "BUILD_NUMBER": {"pattern": "[0-9]{6}"},
                            "EXAMPLE_BUILD_FLAG": {"choices": ["true", "false"]},
                        },
                        "name": "Mock Clean Template",
                        "server_id": "mock-build",
                        "init_commands": ["source build/envsetup.sh", "lunch {lunch_target}"],
                        "command": "{build_command}",
                        "parameters_schema": {
                            "build_command": {"default": "./build.sh -UACKApu -J 8"}
                        },
                    },
                ]}
                for template in data["items"]:
                    template["environment_policy"] = build_environment_policy(template)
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
        page.route("**/api/sdk/manage/sources", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"success": True, "data": {"sources": [
                {"source_id": source_id, "provider": "ssh_git", "ssh_host": host,
                 "ssh_username": "builder", "ssh_port": 22, "repo_root": root}
                for source_id, host, root in [
                    ("sdk-a", "build.example", "/src/6_Android16_0623"),
                    ("sdk-b", "build.example", "/src/other_Android16"),
                    ("wrong-host", "other.example", "/src/other_Android16"),
                ]
            ]}}),
        ))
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
            expect(page.locator("#automation-profile")).to_have_value("")
            expect(page.locator("#automation-profile")).to_be_visible()
            expect(page.locator(".profile-dryrun")).to_be_hidden()
            edges = page.locator(".task-intent-fields").evaluate(
                """element => {
                    const firmware = element.querySelector('#automation-flash-mode').getBoundingClientRect();
                    const template = element.querySelector('#automation-profile').getBoundingClientRect();
                    return {firmwareTop: firmware.top, templateTop: template.top,
                            firmwareHeight: firmware.height, templateHeight: template.height,
                            firmwareWidth: firmware.width, templateWidth: template.width,
                            firmwareRight: firmware.right, templateLeft: template.left};
                }"""
            )
            self.assertAlmostEqual(edges["firmwareTop"], edges["templateTop"], delta=0.5)
            self.assertAlmostEqual(edges["firmwareHeight"], edges["templateHeight"], delta=0.5)
            self.assertAlmostEqual(edges["firmwareWidth"], edges["templateWidth"], delta=1)
            self.assertLess(edges["firmwareRight"], edges["templateLeft"])
            page.select_option("#automation-profile", "manual")
            expect(page.locator("#automation-flash-mode")).to_have_value("skip")
            expect(page.locator(".profile-dryrun")).to_be_hidden()
            page.select_option("#automation-flash-mode", "firmware")
            page.fill("#automation-artifact", "/firmware/update.img")
            page.select_option("#automation-profile", "")
            page.select_option("#automation-profile", "manual")
            expect(page.locator("#automation-flash-mode")).to_have_value("firmware")
            expect(page.locator("#automation-artifact")).to_have_value("/firmware/update.img")
            expect(page.locator(".profile-dryrun")).to_be_hidden()
            page.select_option("#automation-flash-mode", "build")
            page.select_option("#automation-profile", "")
            page.select_option("#automation-profile", "manual")
            expect(page.locator("#automation-flash-mode")).to_have_value("build")
            expect(page.locator(".profile-dryrun")).to_be_visible()
            expect(page.locator("#build-server")).to_have_value("mock-build")
            expect(page.locator("#build-template-hint")).to_contain_text("source build/envsetup.sh")
            expect(page.locator(".build-panel-actions")).to_contain_text("仅编译（调试）")
            build_select_edges = page.locator(".build-source-row").evaluate(
                """element => {
                    const server = element.querySelector('#build-server').getBoundingClientRect();
                    const template = element.querySelector('#build-sdk-source').getBoundingClientRect();
                    return {serverTop: server.top, serverBottom: server.bottom,
                            templateTop: template.top, templateBottom: template.bottom};
                }"""
            )
            self.assertAlmostEqual(build_select_edges["serverTop"], build_select_edges["templateTop"], delta=0.5)
            self.assertAlmostEqual(build_select_edges["serverBottom"], build_select_edges["templateBottom"], delta=0.5)
            env = page.locator('[data-build-environment="BUILD_NUMBER"]')
            rows = page.locator('#build-environment-fields .build-environment-row')
            add = page.locator('#build-environment-add')
            expect(rows).to_have_count(0)
            add.click()
            expect(rows).to_have_count(1)
            name = rows.first.locator('[data-build-environment-name]')
            value = rows.first.locator('[data-build-environment]')
            expect(name).to_be_focused()
            name.fill("BUILD_NUMBER")
            value.fill("202610")
            expect(env).to_have_value("202610")
            expect(add).to_be_enabled()
            expect(page.locator("#build-environment-availability")).to_have_text("1/32")
            expect(page.locator(".firmware-settings-panel")).to_be_visible()
            row = env.locator("..")
            geometry = row.evaluate("""row => {
                const [name, value, remove] = [...row.children].map(el => el.getBoundingClientRect());
                return {ys: [name, value, remove].map(r => r.y + r.height / 2),
                        nameRight: name.right, valueLeft: value.left,
                        valueRight: value.right, removeLeft: remove.left,
                        nameWidth: name.width, valueWidth: value.width,
                        rowLeft: row.getBoundingClientRect().left,
                        nameLeft: name.left,
                        gap: parseFloat(getComputedStyle(row).columnGap)};
            }""")
            for y in geometry["ys"]:
                self.assertAlmostEqual(y, geometry["ys"][1], delta=1)
            self.assertLessEqual(geometry["nameRight"], geometry["valueLeft"])
            self.assertLessEqual(geometry["valueRight"], geometry["removeLeft"])
            self.assertAlmostEqual(geometry["valueLeft"] - geometry["nameRight"], geometry["gap"], delta=1)
            self.assertAlmostEqual(geometry["removeLeft"] - geometry["valueRight"], geometry["gap"], delta=1)
            self.assertAlmostEqual(geometry["nameLeft"], geometry["rowLeft"], delta=1)
            self.assertLessEqual(geometry["nameWidth"], 220)
            self.assertLessEqual(geometry["valueWidth"], 340)
            self.assertEqual(geometry["gap"], 12)
            add.click()
            second = rows.nth(1)
            second.locator('[data-build-environment-name]').fill("BUILD_NUMBER")
            second.locator('[data-build-environment]').fill("202611")
            expect(page.locator("#build-environment-status")).to_contain_text("重复")
            page.locator("#task-wizard-next").click()
            expect(page.locator(".task-wizard")).to_have_attribute("data-wizard-step", "1")
            second.locator('[data-build-environment-name]').fill("PATH")
            expect(page.locator("#build-environment-status")).to_contain_text("禁止修改")
            second.locator('[data-build-environment-name]').fill("CUSTOM_BUILD_FLAG")
            second.locator('[data-build-environment]').fill("enable feature")
            self.assertEqual(page.evaluate("collectBuildEnvironment()"), {
                "BUILD_NUMBER": "202610", "CUSTOM_BUILD_FLAG": "enable feature",
            })
            page.evaluate("renderBuildEnvironment()")
            expect(page.locator('[data-build-environment="CUSTOM_BUILD_FLAG"]')).to_have_value("enable feature")
            page.get_by_role("button", name="移除 CUSTOM_BUILD_FLAG").click()
            env.fill("202612")
            page.evaluate("renderBuildEnvironment()")
            expect(env).to_have_value("202612")
            env.fill("")
            self.assertEqual(page.evaluate("collectBuildEnvironment()"), {})
            env.fill("202610")
            page.select_option("#build-template", "mock-clean-template")
            expect(env).to_have_count(0)
            add.click()
            rows.first.locator('[data-build-environment-name]').fill("BUILD_NUMBER")
            rows.first.locator('[data-build-environment]').fill("202611")
            page.select_option("#build-template", "mock-template")
            expect(env).to_have_value("202610")
            page.select_option("#build-template", "mock-clean-template")
            expect(env).to_have_value("202611")
            page.get_by_role("button", name="移除 BUILD_NUMBER").click()
            expect(env).to_have_count(0)
            page.evaluate("renderBuildEnvironment()")
            expect(rows).to_have_count(0)
            add.click()
            rows.first.locator('[data-build-environment-name]').fill("BUILD_NUMBER")
            rows.first.locator('[data-build-environment]').fill("202611")
            expect(env).to_have_value("202611")
            expect(page.locator("#build-command")).to_have_value("./build.sh -UACKApu -J 8")
            command_and_targets = page.locator("#automation-build-fields").evaluate(
                """element => {
                    const command = element.querySelector('#build-command').getBoundingClientRect();
                    const workspace = element.querySelector('#build-sdk-source').getBoundingClientRect();
                    const lunch = element.querySelector('#build-lunch-target').getBoundingClientRect();
                    return {commandTop: command.top, workspaceBottom: workspace.bottom,
                            workspaceLeft: workspace.left, lunchLeft: lunch.left,
                            workspaceWidth: workspace.width, lunchWidth: lunch.width,
                            lunchTop: lunch.top, lunchBottom: lunch.bottom,
                            buildLeft: element.closest('.panel').getBoundingClientRect().left,
                            buildWidth: element.closest('.panel').getBoundingClientRect().width};
                }"""
            )
            self.assertLess(command_and_targets["workspaceBottom"], command_and_targets["lunchTop"])
            self.assertAlmostEqual(command_and_targets["lunchTop"], command_and_targets["commandTop"], delta=0.5)
            self.assertLess(command_and_targets["lunchLeft"], command_and_targets["workspaceLeft"])
            expect(page.locator("#build-workspace, #build-sdk-revision, #build-workspace-scan-root")).to_have_count(0)
            expect(page.locator("#automation-worker")).to_be_hidden()
            expect(page.locator("#automation-aoa-profile")).to_be_hidden()
            expect(page.locator(".build-config-heading")).to_have_count(0)
            tab_texts = page.locator(".workflow-tab").all_text_contents()
            self.assertEqual(tab_texts[:2], ["自动化任务", "定时计划"])
            self.assertTrue(tab_texts[2].startswith("运行告警"), tab_texts)
            page.wait_for_function("!document.querySelector('#build-sdk-source-refresh').disabled")
            page.evaluate("document.querySelector('#build-sdk-source-refresh').click()")
            expect(page.locator("#build-password-input")).to_have_count(0)

            expect(page.locator("#build-lunch-status")).to_have_class(re.compile(r"\bready\b"))
            self.assertEqual(
                page.locator("#build-lunch-target option").all_text_contents(),
                ["rk3576_u-userdebug", "rk3576_u-user"],
            )
            expect(page.locator("#build-lunch-status")).to_contain_text("当前源码树")
            expect(page.locator("#build-lunch-status")).to_be_hidden()
            expect(page.locator("#build-sdk-source-status")).to_be_hidden()
            self.assertEqual(
                page.evaluate("collectBuildPlan().parameters.environment"),
                {"BUILD_NUMBER": "202611"},
            )
            env.fill("")
            self.assertNotIn("environment", page.evaluate("collectBuildPlan().parameters"))
            env.fill("202611")
            add.click()
            rows.last.locator('[data-build-environment-name]').fill("CUSTOM_BUILD_FLAG")
            rows.last.locator('[data-build-environment]').fill("enable feature")

            self.assertFalse(page.locator(".profile-dryrun").evaluate("el => el.open"))
            page.locator(".profile-dryrun > summary").click()
            links = page.locator("#dryrun-links input")
            expect(links).to_have_count(1)
            links.first.fill("https://gerrit.example/c/rk/rkbin/+/337413")
            page.get_by_role("button", name="添加 Gerrit 提交").click()
            expect(links).to_have_count(2)
            links.nth(1).fill("https://gerrit.example/c/rk/rkbin/+/337414")
            page.locator('[data-click="dryRunProfile"]').click()
            expect(page.locator("#dryrun-result")).to_contain_text("337413")
            expect(page.locator("#dryrun-result")).to_contain_text("337414")
            page.get_by_role("button", name="删除提交 2").click()
            expect(links).to_have_count(1)
            expect(links.first).to_have_value("https://gerrit.example/c/rk/rkbin/+/337413")
            expect(page.locator("#dryrun-result")).to_be_empty()
            page.select_option("#automation-flash-mode", "skip")
            expect(page.locator(".profile-dryrun")).to_be_hidden()
            expect(page.locator("#dryrun-result")).to_be_empty()
            expect(links).to_have_count(1)
            expect(links.first).to_have_value("")
            page.select_option("#automation-flash-mode", "firmware")
            expect(page.locator(".profile-dryrun")).to_be_hidden()
            page.select_option("#automation-flash-mode", "build")
            expect(page.locator(".profile-dryrun")).to_be_visible()
            self.assertFalse(page.locator(".profile-dryrun").evaluate("el => el.open"))
            page.select_option("#build-sdk-source", "sdk-b")
            expect(page.locator("#build-sdk-source option[value='wrong-host']")).to_have_count(0)
            expect(page.locator("#build-sdk-source")).to_have_value("sdk-b")
            page.wait_for_function(
                "document.querySelector('#build-lunch-target').value === 'rk3566_rgo-userdebug'"
            )
            self.assertEqual(
                page.locator("#build-lunch-target option").all_text_contents(),
                ["rk3566_rgo-userdebug"],
            )
            expect(page.locator("#build-lunch-status")).to_contain_text("当前源码树")
            expect(page.locator("#build-lunch-status")).to_be_hidden()
            expect(page.locator("#build-sdk-source-status")).to_be_hidden()

            # Real editable control; user input must reach the same plan used
            # by preflight, launch and independent compilation.
            custom_command = "./build.sh -UCKApu -J 12 --example-long-build-option-for-review"
            page.locator("#build-command").fill(custom_command)
            expect(page.locator("#automation-partition-section")).to_be_hidden()
            page.locator("#task-wizard-next").click()
            expect(page.locator(".task-wizard")).to_have_attribute("data-wizard-step", "2")
            expect(page.locator("#build-command")).to_be_hidden()
            device_edges = page.evaluate("""() => {
                const device = document.querySelector('#automation-worker').closest('.panel').getBoundingClientRect();
                const connection = document.querySelector('#automation-aoa-profile').closest('.panel').getBoundingClientRect();
                return {deviceLeft: device.left, deviceRight: device.right, deviceTop: device.top,
                        connectionLeft: connection.left, connectionRight: connection.right,
                        connectionTop: connection.top};
            }""")
            self.assertAlmostEqual(command_and_targets["buildLeft"], device_edges["deviceLeft"], delta=0.5)
            self.assertLess(device_edges["deviceRight"], device_edges["connectionLeft"])
            self.assertAlmostEqual(device_edges["deviceTop"], device_edges["connectionTop"], delta=0.5)
            self.assertAlmostEqual(command_and_targets["buildLeft"] + command_and_targets["buildWidth"],
                                   device_edges["connectionRight"], delta=0.5)
            page.locator('[data-click="useDefaultWorkflowWifi"]').click()
            expect(page.locator("#automation-wifi-ssid")).to_have_value("Lab WiFi")
            plan = page.evaluate("collectTestPlan()")
            self.assertEqual(plan["build"]["parameters"]["build_command"], custom_command)
            self.assertEqual(plan["build"]["parameters"]["environment"], {
                "BUILD_NUMBER": "202611", "CUSTOM_BUILD_FLAG": "enable feature",
            })
            self.assertEqual(plan["build"]["sdk_source_id"], "sdk-b")
            self.assertEqual(plan["wifi"], {"ssid": "Lab WiFi"})
            page.locator("#task-wizard-next").click()
            expect(page.locator("#automation-partition-section")).to_be_visible()
            preset = page.locator("#automation-gsi-preset")
            gki = page.locator("#automation-gsi-gki")
            expect(preset).to_have_value("none")
            expect(gki).to_be_hidden()
            page.locator("#automation-test-type").select_option("GTS-ROOT")
            expect(preset).to_have_value("gts_root")
            expect(gki).to_be_enabled()
            self.assertTrue(page.evaluate("collectPartitionPlan().vendor_from_build"))
            gki.uncheck()
            self.assertFalse(page.evaluate("collectPartitionPlan().gki"))
            gki.check()
            page.locator("#automation-test-type").select_option("VTS")
            expect(preset).to_have_value("vts")
            expect(page.locator("#automation-gsi-system-row")).to_be_visible()
            page.locator("#automation-test-type").select_option("GSI")
            expect(preset).to_have_value("cts_on_gsi")
            expect(gki).to_be_hidden()
            page.locator("#automation-test-type").select_option("CTS")
            expect(preset).to_have_value("none")
            expect(gki).to_be_disabled()
            expect(gki).to_be_hidden()
            expect(page.locator("#automation-retry-fields")).to_be_visible()
            expect(page.locator("#automation-test-module")).to_be_enabled()
            report_field = page.locator("#automation-retry-dir")
            expect(report_field).to_be_editable()
            self.assertIsNone(report_field.get_attribute("list"))
            expect(page.locator("#automation-retry-report-options")).to_have_count(0)
            report_field.fill("2026.12.12_10.09.27.529_2453")
            expect(report_field).to_have_value("2026.12.12_10.09.27.529_2453")
            self.assertEqual(page.evaluate("collectTestPlan().retry_dir"), "2026.12.12_10.09.27.529_2453")
            expect(page.locator("#automation-test-module")).to_be_enabled()
            expect(page.locator("#automation-test-case")).to_be_enabled()
            expect(page.locator("#automation-test-module")).to_have_value("")
            expect(page.locator("#automation-test-case")).to_have_value("")
            page.locator('[data-click="clearRetryReportSelection"]').click()
            expect(page.locator("#automation-retry-fields")).to_be_visible()
            expect(page.locator("#automation-test-module")).to_be_enabled()
            expect(page.locator("#automation-test-case")).to_be_enabled()
            self.assertIsNone(page.evaluate("collectTestPlan().retry_dir ?? null"))
            page.locator("#task-wizard-next").click()
            review = page.locator("#task-review")
            expect(review).to_contain_text(custom_command)
            firmware_review = review.locator('[data-review-group="run"]')
            environment = firmware_review.locator('.task-review-fields > div').filter(
                has=page.get_by_text("环境变量", exact=True)
            )
            expect(environment).to_have_count(1)
            expect(environment.locator("dt")).to_have_text("环境变量")
            expect(environment.locator("dd > div")).to_have_text([
                "BUILD_NUMBER := 202611", "CUSTOM_BUILD_FLAG := enable feature",
            ])
            expect(review).to_contain_text("sdk-b")
            page.set_viewport_size({"width": 1792, "height": 856})
            wizard = page.locator("#workflow-pane-create")
            before = page.evaluate("collectTestPlan()")
            before_frame = wizard.locator(".modal-content").bounding_box()
            self.assertAlmostEqual(wizard.locator(".modal-window-header-actions").evaluate("""el => {
                const [a,b] = [...el.querySelectorAll('button')].map(node => node.getBoundingClientRect());
                return b.left - a.right;
            }"""), 8, delta=0.1)
            wizard.get_by_role("button", name="缩小新建自动化任务").click()
            expect(wizard).to_be_hidden()
            expect(page.locator("#ats-create-minimized")).to_be_visible()
            expect(page.locator("#ats-create-minimized .modal-minimized-title")).to_contain_text("新建自动化任务")
            self.assertFalse(page.locator(".ats-shell").evaluate("el => el.inert"))
            self.assertTrue(page.evaluate("ModalLifecycle.isMinimized('workflow-pane-create')"))
            page.get_by_role("tab", name="定时计划").click()
            expect(page.locator("#ats-create-minimized")).to_be_visible()
            page.locator("#ats-create-minimized").get_by_role("button", name="新建任务").click()
            expect(wizard).to_be_visible()
            expect(page.locator("#ats-create-minimized")).to_be_hidden()
            self.assertFalse(page.evaluate("ModalLifecycle.isMinimized('workflow-pane-create')"))
            expect(wizard.locator(".task-wizard")).to_have_attribute("data-wizard-step", "4")
            self.assertEqual(page.evaluate("collectTestPlan()"), before)
            after_frame = wizard.locator(".modal-content").bounding_box()
            for axis in ("x", "y", "width", "height"):
                self.assertAlmostEqual(before_frame[axis], after_frame[axis], delta=1)
            for width in (1792, 1280, 768, 390):
                with self.subTest(review_width=width):
                    page.set_viewport_size({"width": width, "height": 856})
                    geometry = firmware_review.evaluate("""card => {
                        const rows = [...card.querySelectorAll('.task-review-fields > div')];
                        const rect = label => {
                            const row = rows.find(el => el.querySelector('dt').textContent === label);
                            const {x, y, width, height, right} = row.getBoundingClientRect();
                            return {x, y, width, height, right};
                        };
                        const env = rows.find(el => el.querySelector('dt').textContent === '环境变量');
                        const lines = [...env.querySelectorAll('dd > div')].map(el => {
                            const {x, y, height} = el.getBoundingClientRect();
                            return {x, y, height};
                        });
                        return {lunch: rect('Lunch Target'), command: rect('编译命令'),
                            server: rect('编译服务器'), sdk: rect('SDK 来源'),
                            mode: rect('固件准备'), profile: rect('运行模板'), lines,
                            overflow: document.documentElement.scrollWidth - innerWidth};
                    }""")
                    self.assertLessEqual(geometry["overflow"], 1)
                    self.assertAlmostEqual(geometry["lines"][0]["x"], geometry["lines"][1]["x"], delta=1)
                    self.assertGreaterEqual(geometry["lines"][1]["y"],
                                            geometry["lines"][0]["y"] + geometry["lines"][0]["height"] - 1)
                    if width > 980:
                        self.assertAlmostEqual(geometry["server"]["y"], geometry["sdk"]["y"], delta=1)
                        self.assertAlmostEqual(geometry["server"]["x"], geometry["mode"]["x"], delta=1)
                        self.assertAlmostEqual(geometry["sdk"]["x"], geometry["profile"]["x"], delta=1)
                        self.assertAlmostEqual(geometry["lunch"]["y"], geometry["command"]["y"], delta=1)
                        self.assertAlmostEqual(geometry["lunch"]["x"], geometry["mode"]["x"], delta=1)
                        self.assertAlmostEqual(geometry["command"]["x"], geometry["profile"]["x"], delta=1)
                        self.assertLessEqual(geometry["lunch"]["right"], geometry["command"]["x"])
                    else:
                        self.assertAlmostEqual(geometry["server"]["x"], geometry["sdk"]["x"], delta=1)
                        self.assertGreaterEqual(geometry["sdk"]["y"],
                                                geometry["server"]["y"] + geometry["server"]["height"] - 1)
                        self.assertAlmostEqual(geometry["lunch"]["x"], geometry["command"]["x"], delta=1)
                        self.assertGreaterEqual(geometry["command"]["y"],
                                                geometry["lunch"]["y"] + geometry["lunch"]["height"] - 1)
            expect(review).to_contain_text("Lab WiFi")
            # Step 4 review consolidates run/firmware/flash fields into one
            # numbered firmware card, in wizard step order.
            self.assertEqual(review.locator(".ats-wizard-group > .ui-panel-heading").all_text_contents(),
                             ["1. 固件配置", "2. 设备配置", "3. 测试配置"])
            page.set_viewport_size({"width": 1280, "height": 856})
            wizard.get_by_role("button", name="缩小新建自动化任务").click()
            expect(page.locator("#ats-create-minimized")).to_be_visible()
            page.locator("#ats-create-minimized").get_by_role("button", name="关闭").click()
            expect(wizard).to_be_hidden()
            self.assertEqual(page.evaluate("ModalLifecycle.minimizedIds()"), [])
            page.get_by_role("tab", name="自动化任务").click()
            page.get_by_role("button", name="新建任务", exact=True).click()
            expect(wizard.locator(".task-wizard")).to_have_attribute("data-wizard-step", "1")
            expect(page.locator("#automation-flash-mode")).to_have_value("skip")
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
            page.wait_for_function(
                "document.querySelectorAll('#automation-device-list input').length === 12"
            )
            expect(page.locator('#automation-device-list input[data-transport="adb_proxy"]')).to_be_disabled()
            page.select_option("#automation-flash-mode", "firmware")
            page.fill("#automation-artifact", "/firmware/update.img")
            page.locator("#task-wizard-next").click()
            expect(page.locator(".task-wizard")).to_have_attribute("data-wizard-step", "2")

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
            expect(adb_proxy).to_be_enabled()
            expect(page.locator("#flash-mode-hint")).to_have_count(0)
            page.locator("#task-wizard-next").click()
            expect(page.locator("#automation-device-list")).to_be_visible()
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
            expect(page.locator("#flash-mode-hint")).to_have_count(0)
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

    def test_ats_existing_firmware_uses_shared_controller_browser(self):
        page = self.new_page()
        try:
            page.route("**/api/files/list", lambda route: route.fulfill(json={
                "success": True, "path": "/firmware", "files": [
                    {"name": "update.img", "type": "file", "size": 4096},
                    {"name": "notes.txt", "type": "file", "size": 24},
                    {"name": "archive", "type": "directory", "size": 0},
                ],
            }))
            self.goto_shell(page)
            page.evaluate("switchPage('automation', null)")
            ats = self.frame_for(page, "#automation-frame")
            ats.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            ats.locator('[data-workflow="create"]').click()
            ats.locator("#automation-flash-mode").select_option("firmware")
            edges = ats.locator("#automation-artifact").evaluate("""input => {
                const a = input.getBoundingClientRect();
                const local = document.querySelector('#automation-artifact-browse').getBoundingClientRect();
                const server = document.querySelector('[data-click="browseAutomationFirmware"]').getBoundingClientRect();
                return {inputY: a.y + a.height / 2, localY: local.y + local.height / 2,
                        serverY: server.y + server.height / 2, inputRight: a.right,
                        localLeft: local.left, localRight: local.right, serverLeft: server.left};
            }""")
            self.assertAlmostEqual(edges["inputY"], edges["localY"], delta=1)
            self.assertAlmostEqual(edges["localY"], edges["serverY"], delta=1)
            self.assertLess(edges["inputRight"], edges["localLeft"])
            self.assertLess(edges["localRight"], edges["serverLeft"])
            ats.locator('[data-click="browseAutomationFirmware"]').click()
            browser = page.locator("#file-browser-modal")
            expect(browser).to_be_visible()
            expect(browser.locator("#file-browser-title")).to_contain_text("Controller")
            expect(browser.locator("#file-browser-list")).to_contain_text("update.img")
            expect(browser.locator("#file-browser-list")).not_to_contain_text("notes.txt")
            browser.locator(".file-browser-item").filter(has_text="update.img").click()
            browser.locator('[data-click="confirmFileSelection"]').click()
            expect(browser).to_be_hidden()
            expect(ats.locator("#automation-artifact")).to_have_value("/firmware/update.img")
            expect(ats.locator("#build-config-section")).to_be_hidden()
            ats.locator("#task-wizard-next").click()
            expect(ats.locator("#automation-worker")).to_be_visible()
            expect(ats.locator("#automation-test-enabled")).to_be_hidden()
            ats.locator("#task-wizard-next").click()
            expect(ats.locator("#automation-test-enabled")).to_be_visible()
            ats.locator("#task-wizard-back").click()
            ats.locator("#task-wizard-back").click()
            expect(ats.locator("#automation-artifact")).to_be_visible()
            expect(ats.locator("#automation-artifact")).to_have_value("/firmware/update.img")
            ats.locator("#automation-flash-mode").select_option("skip")
            expect(ats.locator("#automation-artifact-browse")).to_be_hidden()
        finally:
            page.close()


    def test_ats_retry_report_opens_shared_file_browser(self):
        page = self.new_page()
        try:
            page.route("**/api/test/suites/files?*", lambda route: route.fulfill(json={
                "success": True, "data": {"path": "results", "items": [
                    {"name": "2026.12.15_16.54.21.402_1281", "type": "directory"},
                    {"name": "notes", "type": "directory"},
                    {"name": "notes.txt", "type": "file"},
                ]},
            }))
            self.goto_shell(page)
            page.evaluate("switchPage('automation', null)")
            ats = self.frame_for(page, "#automation-frame")
            ats.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            ats.locator('[data-workflow="create"]').click()
            ats.locator("#task-wizard-next").click()
            ats.locator("#task-wizard-next").click()
            ats.locator("#automation-test-module").fill("CtsCamera")
            ats.locator('[data-click="browseRetryReports"]').click()
            browser = page.locator("#file-browser-modal")
            expect(browser).to_be_visible()
            expect(browser.locator("#file-browser-title")).to_have_text("选择测试报告")
            expect(browser.locator(".file-browser-item")).to_have_count(1)
            browser.locator(".file-browser-item").click()
            browser.locator('[data-click="confirmFileSelection"]').click()
            expect(browser).to_be_hidden()
            expect(ats.locator("#automation-retry-dir")).to_have_value("2026.12.15_16.54.21.402_1281")
            expect(ats.locator("#automation-test-module")).to_have_value("")
            ats.locator('[data-click="clearRetryReportSelection"]').click()
            expect(ats.locator("#automation-retry-dir")).to_have_value("")
        finally:
            page.close()

    def test_ats_existing_firmware_local_picker_publishes_before_advancing(self):
        page = self.new_page()
        try:
            page.goto(f"{self.base_url}/automation?tab=create", wait_until="domcontentloaded")
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            page.select_option("#automation-flash-mode", "firmware")
            page.fill("#automation-artifact", "/old/update.img")
            page.evaluate("""() => {
                window.getFirmwareUploadFingerprint = async () => 'test-fingerprint';
                window.uploadChunksWithElevationRecovery = (file, url, options) => {
                    window.testUpload = {name: file.name, url, fields: options.extraFormData};
                    return new Promise(resolve => { window.completeTestUpload = resolve; });
                };
            }""")
            published = "/firmware/browser-uploads/owner/digest/update.img"
            def publish(route):
                self.assertIn('name="ats_upload"', route.request.post_data)
                self.assertIn("publish", route.request.post_data)
                route.fulfill(json={"success": True, "data": {
                    "artifact_path": published, "sha256": "a" * 64,
                }})
            page.route("**/api/burn/firmware", publish)
            with page.expect_file_chooser() as chooser:
                page.locator("#automation-artifact-browse").click()
            chooser.value.set_files({"name": "update.img", "mimeType": "application/octet-stream", "buffer": b"firmware"})
            page.wait_for_function("typeof window.completeTestUpload === 'function'")
            expect(page.locator("#automation-artifact")).to_have_value("")
            page.locator("#task-wizard-next").click()
            expect(page.locator(".task-wizard")).to_have_attribute("data-wizard-step", "1")
            self.assertEqual(page.evaluate("window.testUpload"), {
                "name": "update.img", "url": "/api/burn/firmware",
                "fields": {"stage_only": "1", "ats_upload": "stage", "ats_image_kind": "firmware"},
            })
            page.evaluate("window.completeTestUpload({staged: true, upload_complete: true})")
            expect(page.locator("#automation-artifact")).to_have_value(published)
            expect(page.locator("#artifact-mode-hint")).to_have_count(0)
            page.locator("#task-wizard-next").click()
            expect(page.locator(".task-wizard")).to_have_attribute("data-wizard-step", "2")
        finally:
            page.close()

    def test_ats_create_minimize_uses_shell_unified_dock_without_overlap(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.set_viewport_size({"width": 1792, "height": 856})
            page.evaluate("""() => {
                ModalManager.open('test-results-modal');
                ModalManager.minimize('test-results-modal', '· CTS android-cts-17_r3');
            }""")
            results_chip = page.locator("#test-results-minimized")
            expect(results_chip).to_be_visible()
            page.evaluate("switchPage('automation', null)")
            ats = self.frame_for(page, "#automation-frame")
            ats.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            ats.locator('[data-workflow="create"]').click()
            wizard = ats.locator("#workflow-pane-create")
            expect(wizard).to_be_visible()
            wizard.get_by_role("button", name="缩小新建自动化任务").click()
            expect(wizard).to_be_hidden()
            expect(ats.locator("#ats-create-minimized")).to_be_hidden()
            shell_chip = page.locator(
                '.modal-minimized-dock > .modal-minimized-chip[data-embedded-minimized-for="workflow-pane-create"]'
            )
            expect(shell_chip).to_be_visible()
            expect(shell_chip.locator(".modal-minimized-title")).to_contain_text("新建自动化任务")
            results_box = results_chip.bounding_box()
            ats_box = shell_chip.bounding_box()
            self.assertAlmostEqual(results_box["x"], ats_box["x"], delta=1)
            self.assertAlmostEqual(results_box["width"], ats_box["width"], delta=1)
            self.assertAlmostEqual(results_box["height"], ats_box["height"], delta=1)
            self.assertLess(results_box["y"] + results_box["height"], ats_box["y"])
            page.evaluate("switchPage('report-analysis', null)")
            expect(shell_chip).to_be_visible()
            shell_chip.get_by_role("button", name="新建任务").click()
            expect(page.locator("#page-automation")).to_have_class(re.compile(r"\bactive\b"))
            expect(wizard).to_be_visible()
            expect(shell_chip).to_have_count(0)
            wizard.get_by_role("button", name="缩小新建自动化任务").click()
            expect(shell_chip).to_be_visible()
            shell_chip.get_by_role("button", name="关闭").click()
            expect(shell_chip).to_have_count(0)
            self.assertEqual(ats.evaluate("ModalLifecycle.minimizedIds()"), [])
        finally:
            page.close()
