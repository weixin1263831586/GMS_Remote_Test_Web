"""Exact task navigation with real Chromium and isolated API fixtures."""

from urllib.parse import parse_qs, urlparse

from tests.runtime_ui.harness import RuntimeUiHarness, expect


def detail_handler(record):
    """Bind one job record into a single-argument route handler."""
    def handle(route):
        route.fulfill(json={"success": True, "job": record})
    return handle


class TaskWorkspaceNavigationTests(RuntimeUiHarness):
    def test_cluster_details_and_ats_navigation_do_not_depend_on_the_list(self):
        page = self.new_page()
        worker = "ats-worker-controller"
        run_id = "ats_ui_off_page"

        def job(name, source, candidate=""):
            return {
                "id": name, "source_type": source, "status": "running",
                "assigned_worker_id": worker, "client_display_id": "ui-admin",
                "suite_key": "CTS:17_r3", "suite_path": "/suite/tools",
                "current_attempt_id": "attempt-current", "leases": [],
                "request": {"automation_run_id": candidate},
            }

        jobs = [
            job("job-normal", "test-ui"),
            job("job-agent", "automation", "agent-op:request-1"),
            job("job-missing", "automation", "ats_missing"),
            job("job-mismatch", "automation", "ats_mismatch"),
            job("job-ats", "automation", run_id),
        ]
        requests = []
        run = {
            "id": run_id, "cluster_job_id": "job-ats",
            "worker_id": worker, "status": "failed", "current_stage": "failed",
            "attempt_id": "attempt-current", "test_type": "CTS",
            "devices_json": "[]", "source_type": "manual",
        }

        def ats_detail(route):
            requests.append(route.request.url)
            route.fulfill(json={"success": True, "data": run})

        def reports(route):
            query = parse_qs(urlparse(route.request.url).query)
            job_id = query.get("cluster_job_id", [""])[0]
            rows = []
            if job_id == "job-normal":
                rows = [{"cluster_job_id": job_id, "attempt_id": "attempt-old",
                         "report_id": "report-old", "timestamp": "old"}]
            elif job_id == "job-ats":
                rows = [{"cluster_job_id": job_id, "attempt_id": "attempt-current",
                         "report_id": "report-current", "timestamp": "current"}]
            route.fulfill(json={"success": True, "reports": rows})

        try:
            page.route("**/api/cluster/jobs?*", lambda route: route.fulfill(
                json={"success": True, "jobs": jobs}))
            for record in jobs:
                path = "**/api/cluster/jobs/" + record["id"]
                # Playwright calls sync route handlers with (route, request), so a
                # captured record cannot ride along as a defaulted parameter.
                page.route(path, detail_handler(record))
                page.route(path + "/events", lambda route: route.fulfill(
                    json={"success": True, "events": []}))
                page.route(path + "/artifacts", lambda route: route.fulfill(
                    json={"success": True, "artifacts": []}))
            page.route("**/api/reports/list*", reports)
            page.route("**/api/automation/runs?*", lambda route: route.fulfill(
                json={"success": True, "data": {"items": [], "has_more": False}}))
            page.route("**/api/automation/runs/" + run_id, ats_detail)
            page.route("**/api/automation/runs/" + run_id + "/timeline",
                       lambda route: route.fulfill(json={"success": True, "data": {"items": []}}))
            page.route("**/api/automation/runs/" + run_id + "/trace",
                       lambda route: route.fulfill(json={"success": True, "data": {}}))
            page.route("**/api/automation/runs/" + run_id + "/progress",
                       lambda route: route.fulfill(json={"success": True, "data": {}}))
            page.route("**/api/automation/runs/ats_missing", lambda route: route.fulfill(
                status=404, json={"success": False, "error": "Automation run not found"}))
            page.route("**/api/automation/runs/ats_mismatch", lambda route: route.fulfill(
                json={"success": True, "data": {**run, "id": "ats_mismatch",
                                               "cluster_job_id": "job-other"}}))
            self.goto_shell(page)
            page.evaluate("""async () => {
                await GmsWorkspace.ready;
                GmsWorkspace.update({automation_run_id:'ats_stale',
                    report_id:'report-stale', cluster_job_id:'job-stale'});
                switchPage('cluster', null);
            }""")
            child = self.frame_for(page, "#cluster-frame")
            child.wait_for_function("typeof selectClusterDashboardTab === 'function'")
            child.evaluate("selectClusterDashboardTab('management')")
            for job_id, expected_test, expected_ats, expected_report in (
                ("job-normal", True, False, False),
                ("job-agent", True, False, False),
                ("job-missing", False, False, False),
                ("job-mismatch", False, False, False),
                ("job-ats", False, True, True),
            ):
                with self.subTest(job=job_id):
                    child.locator(f'[data-action="show-job"][data-job-id="{job_id}"]').click()
                    expect(child.locator("#job-summary")).to_contain_text(job_id)
                    for selector, visible in (
                        ("#job-open-test", expected_test),
                        ("#job-open-ats", expected_ats),
                        ("#job-open-report", expected_report),
                    ):
                        assertion = expect(child.locator(selector))
                        if visible:
                            assertion.to_be_visible()
                        else:
                            assertion.to_be_hidden()
                    if job_id != "job-ats":
                        child.locator("#close-job-detail").click()
            child.locator("#job-open-ats").click()
            ats = self.frame_for(page, "#automation-frame")
            expect(ats.locator("#task-detail-summary")).to_contain_text(run_id)
            expect(ats.locator("#workflow-pane-events")).to_be_visible()
            expect(ats.locator(f'[data-run-key="{run_id}"]')).to_have_count(0)
            self.assertGreaterEqual(len(requests), 2)
            page.wait_for_function("GmsWorkspace.get().automation_run_id === 'ats_ui_off_page'")
            self.assertEqual(page.evaluate("GmsWorkspace.get().cluster_job_id"), "job-ats")

            # A background manual-test poll cannot replace the selected ATS anchor.
            page.evaluate("""() => GmsWorkspace.update({
                cluster_job_id:'job-background', attempt_id:'attempt-background'
            }, {source:'test-poll'})""")
            self.assertEqual(page.evaluate("GmsWorkspace.get().cluster_job_id"), "job-ats")

            # Context-only Gerrit navigation cannot reopen an unrelated prior Run.
            page.evaluate("""() => GmsWorkspace.navigate('automation', {
                gerrit_change_id:'12345', gerrit_patchset:'2'
            })""")
            expect(ats.locator("#workflow-pane-events")).to_be_hidden()
            self.assertEqual(page.evaluate("GmsWorkspace.get().automation_run_id"), "")
            self.assertEqual(page.evaluate("GmsWorkspace.get().cluster_job_id"), "")
            page.evaluate("""() => GmsWorkspace.navigate('automation', {
                redmine_issue_id:'67890'
            })""")
            self.assertEqual(page.evaluate("GmsWorkspace.get().gerrit_change_id"), "")
            self.assertEqual(page.evaluate("GmsWorkspace.get().gerrit_patchset"), "")

            # A missing/unauthorized direct link must visibly fail, not show another Run.
            page.evaluate("""() => GmsWorkspace.navigate('automation', {
                automation_run_id:'ats_missing'
            })""")
            expect(ats.locator("#automation-toast")).to_contain_text("打开 ATS 任务失败")
            expect(ats.locator("#workflow-pane-events")).to_be_hidden()
        finally:
            page.close()

    def test_cluster_job_detail_fits_viewport_and_uses_authorized_report_metrics(self):
        page = self.new_page()
        job = {
            "id": "job-detail-layout", "source_type": "test-ui",
            "status": "completed", "assigned_worker_id": "ats-worker-controller",
            "client_display_id": "ui-admin", "suite_key": "CTS:17_r3",
            "current_attempt_id": "attempt-current", "leases": [], "request": {},
            "attempt": {"id": "attempt-current", "started_at": "2026-12-15T02:10:39Z",
                        "finished_at": "2026-12-15T02:14:15Z",
                        "result": {"exit_code": 0, "remote_exit_confirmed": True}},
        }
        report = {"cluster_job_id": job["id"], "attempt_id": "attempt-current",
                  "report_id": "report-current", "timestamp": "current",
                  "report_artifact_id": "xml-current", "pass": 1, "fail": 0, "total": 1}
        try:
            page.route("**/api/cluster/jobs?*", lambda route: route.fulfill(
                json={"success": True, "jobs": [job]}))
            path = "**/api/cluster/jobs/" + job["id"]
            page.route(path, detail_handler(job))
            page.route(path + "/events*", lambda route: route.fulfill(json={
                "success": True, "events": [{"source": "stdout", "message": "line " + str(i)}
                                            for i in range(300)]}))
            page.route(path + "/artifacts", lambda route: route.fulfill(json={
                "success": True, "artifacts": [{"id": "stdout", "filename": "stdout.log",
                                                 "size_bytes": 2048}]}))
            page.route("**/api/reports/list*", lambda route: route.fulfill(
                json={"success": True, "reports": [report]}))
            self.goto_shell(page)
            page.evaluate("""async () => {
                await GmsWorkspace.ready;
                switchPage('cluster', null);
            }""")
            child = self.frame_for(page, "#cluster-frame")
            child.wait_for_function("typeof selectClusterDashboardTab === 'function'")
            child.evaluate("selectClusterDashboardTab('management')")
            child.locator('[data-action="show-job"][data-job-id="job-detail-layout"]').click()
            detail = child.locator("#detail")
            expect(detail).to_be_visible()
            expect(child.locator("#job-logs")).to_be_visible()
            expect(child.locator("#job-detail")).to_be_hidden()
            expect(child.locator("#job-result-stats .ui-name")).to_have_text(
                ["1", "0", "3m 36s", "0"])
            expect(child.locator("#artifacts a")).to_contain_text("测试终端日志")
            # Metadata is two standard compact rows; artifacts occupy one.
            compact = child.locator("#detail").evaluate("""el => {
                const summary = el.querySelector('#job-summary');
                const artifacts = el.querySelector('.ui-task-artifact-panel');
                const title = artifacts.querySelector('strong');
                const link = artifacts.querySelector('a');
                const row = parseFloat(getComputedStyle(document.documentElement)
                    .getPropertyValue('--ui-workspace-toolbar-height'));
                const center = node => { const r = node.getBoundingClientRect();
                    return r.top + r.height / 2; };
                return {row, summary: summary.getBoundingClientRect().height,
                    artifacts: artifacts.getBoundingClientRect().height,
                    artifactAlignment: Math.abs(center(title) - center(link)),
                    summaryRows: summary.querySelectorAll(':scope > .ui-workspace-toolbar').length,
                    nowrap: getComputedStyle(artifacts.querySelector('#artifacts')).flexWrap};
            }""")
            self.assertEqual(compact["summaryRows"], 2)
            self.assertLessEqual(compact["summary"], 2 * compact["row"] + 4)
            self.assertLessEqual(compact["artifacts"], compact["row"] + 4)
            self.assertLessEqual(compact["artifactAlignment"], 1)
            self.assertEqual(compact["nowrap"], "nowrap")
            # Both metadata rows share the same minimum/flexible column schema,
            # independent of value text, and scroll together at narrow widths.
            page.set_viewport_size({"width": 1792, "height": 856})
            columns = child.locator("#job-summary").evaluate("""el => {
                const rows = [...el.querySelectorAll(':scope > .ui-workspace-toolbar')];
                const bounds = () => rows.map(row => [...row.querySelectorAll('.ui-detail-pair')]
                    .map(cell => { const r = cell.getBoundingClientRect();
                        return [r.left, r.width]; }));
                const original = bounds();
                const value = rows[0].querySelector('.ui-name');
                const previous = value.textContent;
                value.textContent = 'job-' + 'x'.repeat(200);
                const changed = bounds();
                const nowrap = getComputedStyle(value).whiteSpace;
                value.textContent = previous;
                const root = getComputedStyle(document.documentElement);
                const label = rows[0].querySelector('.ui-meta');
                const last = rows[0].querySelector('.ui-detail-pair:last-child').getBoundingClientRect();
                const row = rows[0].getBoundingClientRect();
                const rightPadding = parseFloat(getComputedStyle(rows[0]).paddingRight);
                return {original, changed, nowrap,
                    unused: Math.abs(row.right - rightPadding - last.right),
                    fontSize: getComputedStyle(value).fontSize,
                    labelSize: getComputedStyle(label).fontSize,
                    bodySize: getComputedStyle(document.body).fontSize,
                    labelWeight: getComputedStyle(label).fontWeight,
                    valueWeight: getComputedStyle(value).fontWeight,
                    regular: root.getPropertyValue('--ui-type-weight-regular').trim(),
                    semibold: root.getPropertyValue('--ui-type-weight-semibold').trim()};
            }""")
            self.assertEqual(len(columns["original"][0]), 6)
            self.assertEqual(columns["original"][0], columns["original"][1])
            self.assertEqual(columns["original"], columns["changed"])
            self.assertEqual(columns["nowrap"], "nowrap")
            self.assertLessEqual(columns["unused"], 1)
            self.assertEqual(columns["fontSize"], columns["bodySize"])
            self.assertEqual(columns["labelSize"], columns["bodySize"])
            self.assertEqual(columns["labelWeight"], columns["regular"])
            self.assertEqual(columns["valueWeight"], columns["semibold"])
            # The embedded detail fills the management workspace horizontally.
            edges = detail.evaluate("""el => {
                const outer = el.getBoundingClientRect();
                const pane = el.parentElement.getBoundingClientRect();
                const edge = parseFloat(getComputedStyle(document.documentElement)
                    .getPropertyValue('--ui-page-edge'));
                return [Math.abs(outer.left - pane.left), Math.abs(outer.right - pane.right),
                    Math.abs(outer.bottom - pane.bottom), Math.abs(outer.top - pane.top - edge)];
            }""")
            self.assertLessEqual(max(edges), 1)
            before = detail.bounding_box()
            log_geometry = child.locator("#job-logs").evaluate("""el => ({
                client: el.clientHeight, scroll: el.scrollHeight
            })""")
            self.assertGreater(log_geometry["client"], 0)
            self.assertGreater(log_geometry["scroll"], log_geometry["client"])
            child.locator("#job-log-search").fill("line 299")
            expect(child.locator("#job-logs")).to_have_text("[stdout] line 299")
            child.locator("#job-raw-tab").click()
            expect(child.locator("#job-detail")).to_contain_text(job["id"])
            expect(child.locator("#job-logs")).to_be_hidden()
            expect(child.locator("#job-log-search")).to_be_hidden()
            self.assertEqual(before, detail.bounding_box())
            child.locator("#job-raw-tab").press("ArrowLeft")
            expect(child.locator("#job-logs")).to_be_visible()
            child.locator("#close-job-detail").click()
            expect(detail).to_be_hidden()
            # No report for the current attempt: never show default zero counts.
            report["attempt_id"] = "attempt-old"
            child.evaluate("showJob('job-detail-layout')")
            expect(child.locator("#job-result-stats .ui-name")).to_have_text(
                ["—", "—", "3m 36s", "0"])
            expect(child.locator("#job-logs-tab")).to_have_attribute("aria-selected", "true")
            # Narrow layouts retain one row for artifacts rather than clipping files.
            page.set_viewport_size({"width": 900, "height": 720})
            narrow = child.locator("#artifacts").evaluate("""el => ({
                wrap: getComputedStyle(el).flexWrap,
                overflow: getComputedStyle(el).overflowX
            })""")
            self.assertEqual(narrow, {"wrap": "nowrap", "overflow": "auto"})
            summary_scroll = child.locator("#job-summary").evaluate("""el => {
                const rows = [...el.querySelectorAll(':scope > .ui-workspace-toolbar')];
                el.scrollLeft = el.scrollWidth;
                const starts = rows.map(row => row.querySelector('.ui-detail-pair')
                    .getBoundingClientRect().left);
                return {scroll: el.scrollLeft, aligned: Math.abs(starts[0] - starts[1])};
            }""")
            self.assertGreater(summary_scroll["scroll"], 0)
            self.assertLessEqual(summary_scroll["aligned"], 1)
        finally:
            page.close()

    def test_open_cluster_job_selects_test_log_even_when_context_is_unchanged(self):
        page = self.new_page()
        job = {
            "id": "job-log-navigation", "source_type": "test-ui",
            "status": "running", "assigned_worker_id": "ats-worker-controller",
            "client_display_id": "ui-admin", "suite_key": "CTS:17_r3",
            "suite_path": "/suite/tools", "current_attempt_id": "attempt-current",
            "leases": [], "request": {},
        }
        try:
            page.route("**/api/cluster/jobs?*", lambda route: route.fulfill(
                json={"success": True, "jobs": [job]}))
            path = "**/api/cluster/jobs/" + job["id"]
            page.route(path, detail_handler(job))
            page.route(path + "/events*", lambda route: route.fulfill(
                json={"success": True, "events": []}))
            page.route(path + "/artifacts", lambda route: route.fulfill(
                json={"success": True, "artifacts": []}))
            page.route("**/api/reports/list*", lambda route: route.fulfill(
                json={"success": True, "reports": []}))
            self.goto_shell(page)
            page.evaluate("""async () => {
                await GmsWorkspace.ready;
                switchLogTab('system');
                switchPage('cluster', null);
            }""")
            child = self.frame_for(page, "#cluster-frame")
            child.wait_for_function("typeof selectClusterDashboardTab === 'function'")
            child.evaluate("selectClusterDashboardTab('management')")
            child.locator('[data-action="show-job"][data-job-id="job-log-navigation"]').click()
            expect(child.locator("#job-summary")).to_contain_text(job["id"])
            child.locator("#job-open-test").click()
            module_tab = page.locator('#test-log-workspace [data-log-tab="module"]')
            system_tab = page.locator('#test-log-workspace [data-log-tab="system"]')
            expect(module_tab).to_have_attribute("aria-selected", "true")
            expect(page.locator("#log-tab-module")).to_be_visible()
            expect(page.locator("#log-tab-system")).to_be_hidden()
            self.assertEqual(page.evaluate("state.clusterJobId"), job["id"])

            # Reopening the exact same Job is an intent even without a context change.
            system_tab.click()
            expect(system_tab).to_have_attribute("aria-selected", "true")
            page.evaluate("GmsWorkspace.navigate('test', GmsWorkspace.get())")
            expect(module_tab).to_have_attribute("aria-selected", "true")
            expect(page.locator("#log-tab-module")).to_be_visible()

            # Routine status updates must not steal a manually selected system tab.
            system_tab.click()
            page.evaluate("""GmsWorkspace.update(
                {attempt_id:'attempt-next'}, {source:'test-poll'})""")
            expect(system_tab).to_have_attribute("aria-selected", "true")
            expect(page.locator("#log-tab-system")).to_be_visible()
        finally:
            page.close()

    def test_stop_never_uses_implicit_job_and_background_agent_cannot_replace_anchor(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof stopTest === 'function'")
            page.evaluate("""async () => {
                await GmsWorkspace.ready;
                stopTestStatusPolling();
                state.testing = true;
                state.testStopping = false;
                state.clusterJobId = '';
            }""")
            stop_requests = []
            def observe_stop(route):
                stop_requests.append(route.request.url)
                route.fulfill(json={"success": True})
            page.route("**/api/test/stop*", observe_stop)
            page.route("**/api/cluster/jobs/*/cancel", observe_stop)
            page.evaluate("stopTest()")
            self.assertEqual(stop_requests, [])
            page.evaluate("""() => {
                GmsWorkspace.navigate('cluster', {cluster_job_id:'job-selected'});
                GmsWorkspace.update({cluster_job_id:'job-agent-background',
                    automation_run_id:'ats-other'}, {source:'agent'});
            }""")
            self.assertEqual(page.evaluate("GmsWorkspace.get().cluster_job_id"), "job-selected")
            self.assertEqual(page.evaluate("GmsWorkspace.get().automation_run_id"), "")
        finally:
            page.close()
