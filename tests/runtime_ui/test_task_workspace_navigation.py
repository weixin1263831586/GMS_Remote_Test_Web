"""Exact task navigation with real Chromium and isolated API fixtures."""

from urllib.parse import parse_qs, urlparse

from tests.runtime_ui.harness import RuntimeUiHarness, expect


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
                page.route(path, lambda route, value=record: route.fulfill(
                    json={"success": True, "job": value}))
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
