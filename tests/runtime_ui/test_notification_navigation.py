"""Notification actions should navigate to the exact owned business result."""
import json

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class NotificationNavigationTests(RuntimeUiHarness):
    def test_notification_panel_aligns_to_shared_page_perimeter(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.wait_for_function("state.authReady")
            self.close_initial_modals(page)
            for width, height in ((1792, 856), (1280, 720), (580, 800)):
                page.set_viewport_size({'width': width, 'height': height})
                for name in ('test', 'automation', 'cluster', 'reports'):
                    page.locator(f'#sidebar-nav [data-page="{name}"]').click()
                    active = page.locator(f'#page-{name}.active')
                    expect(active).to_be_visible()
                    page.locator('#notification-toggle').click()
                    panel = page.locator('#notification-panel')
                    expect(panel).to_be_visible()
                    geometry = active.evaluate("""node => {
                        const rect = node.getBoundingClientRect();
                        const style = getComputedStyle(node);
                        const frame = getComputedStyle(node, '::after');
                        const inset = frame.content !== 'none' && frame.display !== 'none'
                            ? parseFloat(frame.left) : parseFloat(style.paddingLeft);
                        return {left: rect.left + inset, bottom: rect.bottom - inset,
                                right: rect.right - inset};
                    }""")
                    box = panel.bounding_box()
                    self.assertAlmostEqual(box['x'], geometry['left'], delta=1)
                    self.assertAlmostEqual(box['y'] + box['height'], geometry['bottom'], delta=1)
                    self.assertLessEqual(box['x'] + box['width'], geometry['right'] + 1)
                    page.keyboard.press('Escape')
                    expect(panel).to_be_hidden()
            page.locator('#notification-toggle').click()
            page.set_viewport_size({'width': 1280, 'height': 720})
            box = page.locator('#notification-panel').bounding_box()
            left = page.locator('.page-content.active').evaluate(
                'node => node.getBoundingClientRect().left + parseFloat(getComputedStyle(node).paddingLeft)')
            self.assertAlmostEqual(box['x'], left, delta=1)
        finally:
            page.close()

    def test_clear_keeps_notifications_when_request_fails_then_can_retry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.wait_for_function("state.authReady")
            page.evaluate("""() => {
                state.notifications = [normalizeNotification({id: 'test', title: '待查看'})];
                renderNotificationList();
            }""")
            url = "**/api/notifications/clear"
            page.route(url, lambda route: route.abort("timedout"))
            page.evaluate("clearNotifications()")
            expect(page.locator("#toast")).to_contain_text("清空通知失败")
            self.assertEqual(page.evaluate("state.notifications.map(item => item.id)"), ["test"])

            page.unroute(url)
            page.route(url, lambda route: route.fulfill(json={"success": True}))
            # Controller reachability is owned by the shared HTTP runtime: a
            # transport failure pauses requests until its recovery probe
            # succeeds, and the first toast told the user to wait for recovery.
            page.wait_for_function("window.GmsService.available()")
            page.evaluate("clearNotifications()")
            page.wait_for_function("state.notifications.length === 0")
            self.assertEqual(page.evaluate("state.notifications"), [])
        finally:
            page.close()

    def test_completed_cts_notice_opens_matching_report_and_can_return(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.wait_for_function(
                "typeof openNotification === 'function' "
                "&& typeof focusReportFromNotification === 'function'"
            )
            wanted = {
                "report_id": "cluster:job-cts:attempt-1",
                "timestamp": "cluster-job-cts",
                "cluster_job_id": "job-cts",
                "attempt_id": "attempt-1",
                "worker_id": "ats-worker-controller",
                "test_type": "CTS",
                "suite_path": "/suite/tools",
                "report_name": "2026.11.18_14.55.10.142_9114",
                "owner_id": "hidden-from-browser",
                "pass": 10, "fail": 1, "total": 11,
            }
            requests = []

            def report_response(route):
                requests.append(route.request.url)
                if "report_id=cluster" in route.request.url:
                    route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"reports": [wanted], "next_cursor": ""}),
                    )
                else:
                    route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"reports": [], "next_cursor": ""}),
                    )

            page.route("**/api/reports/list*", report_response)
            page.evaluate("""() => {
                state.notifications = [{
                    id: 'cts-notice', category: 'cluster', level: 'success',
                    title: 'CTS:17_r2 测试完成', message: 'Worker: ats-worker-controller',
                    read: false,
                    data: {
                        job_id: 'job-cts', cluster_job_id: 'job-cts',
                        attempt_id: 'attempt-1',
                        report_id: 'cluster:job-cts:attempt-1',
                        report_timestamp: 'cluster-job-cts',
                        command_type: 'start_test', status: 'completed',
                    }
                }];
                state.unreadNotifications = 1;
                renderNotificationList();
                document.getElementById('notification-panel').classList.add('show');
            }""")
            page.locator('#notification-list [data-notification-id="cts-notice"]').click()
            page.wait_for_function(
                "() => document.getElementById('page-reports').classList.contains('active')"
            )
            row = page.locator(
                '#reports-table-body tr[data-report-id="cluster:job-cts:attempt-1"]'
            )
            expect(row).to_have_count(1)
            expect(row).to_have_class("notification-report-target")
            expect(row).to_contain_text("2026.11.18_14.55.10.142_9114")
            expect(page.get_by_role('button', name='返回全部报告')).to_be_visible()
            self.assertTrue(any("report_id=cluster" in url for url in requests))
            self.assertEqual(page.evaluate(
                "state.notifications.find(n=>n.id==='cts-notice').read"
            ), True)
            page.get_by_role('button', name='返回全部报告').click()
            expect(page.locator('.notification-report-target')).to_have_count(0)
        finally:
            page.close()

    def test_destination_uses_structured_metadata_not_message_text(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            destinations = page.evaluate("""() => {
                const make = (category, data) =>
                    notificationDestination({title: '无关标题', category, data});
                return [
                    make('cluster', {command_type: 'start_test', status: 'completed',
                                     job_id: 'job-1'}),
                    make('cluster', {command_type: 'start_test', status: 'failed',
                                     job_id: 'job-2'}),
                    make('apk', {task_id: 'apk-3'}),
                    make('automation', {run_id: 'run-4'}),
                    make('redmine', {redmine_issue_id: '12345'}),
                    make('suite-download', {worker_id: 'w-1', archive_path: 'cts.zip'}),
                    make('system', {}),
                    make('cluster', {job_id: 'job-5', status: 'running',
                                     timestamp: '2026-11-18T21:00:00'}),
                    make('report', {timestamp: '2026.11.18_14.55.10.142_9114'}),
                ];
            }""")
            self.assertEqual([d["kind"] if d else None for d in destinations], [
                "report", "workspace", "apk", "workspace", "workspace",
                "workspace", None, "workspace", "report",
            ])
            self.assertEqual(destinations[0]["anchor"]["cluster_job_id"], "job-1")
            self.assertEqual(destinations[1]["page"], "cluster")
            self.assertEqual(destinations[2]["taskId"], "apk-3")
            self.assertEqual(destinations[3]["context"]["automation_run_id"], "run-4")
            self.assertEqual(destinations[4]["context"]["redmine_issue_id"], "12345")
            self.assertEqual(destinations[5]["context"]["worker_id"], "w-1")
            self.assertEqual(destinations[7]["page"], "cluster")
            self.assertEqual(destinations[8]["anchor"]["report_timestamp"],
                             "2026.11.18_14.55.10.142_9114")
        finally:
            page.close()

    def test_agent_operation_id_is_not_an_ats_run(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            target = page.evaluate("""() => notificationDestination({
                category: 'cluster', data: {
                    cluster_job_id: 'job-agent', attempt_id: 'attempt-2',
                    automation_run_id: 'agent-op:operation-1', status: 'running'
                }
            })""")
            self.assertEqual(target["page"], "cluster")
            self.assertEqual(target["context"]["cluster_job_id"], "job-agent")
            self.assertEqual(target["context"]["attempt_id"], "attempt-2")
            self.assertNotIn("automation_run_id", target["context"])

            ats_target = page.evaluate("""() => notificationDestination({
                category: 'cluster', data: {
                    command_type: 'start_test', status: 'failed',
                    cluster_job_id: 'job-ats', attempt_id: 'attempt-3',
                    automation_run_id: 'ats_e61c417e298e', worker_id: 'w-1'
                }
            })""")
            self.assertEqual(ats_target["page"], "automation")
            self.assertEqual(ats_target["context"]["automation_run_id"], "ats_e61c417e298e")
            self.assertEqual(ats_target["context"]["cluster_job_id"], "job-ats")
        finally:
            page.close()
