"""Catalog, digest-pinned warming and telemetry in a browser."""

import json
from urllib.parse import urlsplit

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeAutomationResourceTests(RuntimeUiHarness):
    def mock_api(self, page):
        calls = []
        def fulfill(route):
            request = route.request
            path = urlsplit(request.url).path
            body = request.post_data_json if request.post_data else None
            calls.append((request.method, path, body))
            data = {}
            if path.endswith('/status') and '/api/cluster/' in path:
                data = {'enabled': True, 'remote_dispatch_enabled': True, 'local_worker_id': 'worker-1'}
            elif path.endswith('/suite-library'):
                data = {'archives': [{'name': 'cts-15_r2.zip', 'size': 100, 'modified': 42, 'complete': True}]}
            elif path.endswith('/fingerprint'):
                data = {'name': 'cts-15_r2.zip', 'size': 100, 'modified': 42, 'sha256': 'c' * 64}
            elif path.endswith('/workers'):
                data = {'workers': [{'id': 'worker-1', 'name': 'Worker One', 'status': 'online',
                                     'capabilities': {'suite_cache_sha256_v1': True, 'execution_options_v1': True}}]}
            elif path.endswith('/suites/download'):
                data = {'command_id': 'command-1', 'accepted': True}
            elif path.endswith('/commands/command-1'):
                data = {'command': {'status': 'completed', 'result': {'cache_hit': True}}}
            elif path.endswith('/runs'):
                data = {'items': [{'id': 'run-1', 'profile_id': 'manual', 'status': 'test_running',
                                   'worker_id': 'worker-1', 'cluster_job_id': 'job-1', 'attempt_id': 'attempt-1'}]}
            elif path.endswith('/profiles') or path.endswith('/timeline'):
                data = {'items': []}
            elif path.endswith('/progress'):
                data = {'modules': [{'module': '<img src=x onerror=alert(1)>', 'abi': 'arm64-v8a',
                                     'state': 'running', 'passed': 10, 'failed': 2}],
                        'preparations': [{'action': 'wifi_on', 'device': 'ABC', 'state': 'completed'}]}
            elif path.endswith('/worker/status'):
                data = {'running': False, 'interval_seconds': 5, 'last_tick_seconds_ago': None}
            payload = {'success': True, 'data': data}
            if path.endswith(('/workers', '/suite-library', '/suites/download', '/commands/command-1', '/cluster/status')):
                payload = {'success': True, **data}
            route.fulfill(status=200, content_type='application/json', body=json.dumps(payload))

        page.route('**/api/automation/**', fulfill)
        page.route('**/api/cluster/**', fulfill)
        return calls

    def test_resource_warming_only_mutates_on_explicit_actions(self):
        page = self.new_page()
        calls = self.mock_api(page)
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('cluster', null)")
            cluster = page.frame_locator('#cluster-frame')
            cluster.locator('[data-dash-tab="management"]').click()
            expect(cluster.locator('#library')).to_contain_text('cts-15_r2.zip')
            self.assertFalse([item for item in calls if item[0] != 'GET'])
            cluster.get_by_role('button', name='校验 / 指纹').click()
            expect(cluster.get_by_role('button', name='预热到 Worker')).to_be_enabled()
            cluster.get_by_role('button', name='预热到 Worker').click()
            expect(cluster.locator('#library')).to_contain_text('缓存命中')
            warm = next(body for method, path, body in calls if method == 'POST' and path.endswith('/suites/download'))
            self.assertEqual(warm['sha256'], 'c' * 64)
            self.assertEqual(warm['worker_id'], 'worker-1')
            page.evaluate("sessionStorage.setItem('gms_audit_view', 'retention')")
            page.evaluate("switchPage('security-audit', null)")
            expect(page.locator('#audit-retention-tab')).to_have_count(0)
            expect(page.locator('#audit-retention-panel')).to_have_count(0)
            expect(page.locator('#audit-main-view')).to_be_visible()
            self.assertFalse([item for item in calls if '/retention/' in item[1]])
        finally:
            page.close()

    def test_progress_is_observational_and_escapes_untrusted_module_names(self):
        page = self.new_page()
        self.mock_api(page)
        try:
            page.goto(self.base_url + '/automation?tab=runs', wait_until='domcontentloaded')
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            page.locator('#automation-runs').get_by_role('button', name='详情', exact=True).click()
            expect(page.locator('#automation-live-progress')).to_contain_text('<img src=x onerror=alert(1)>')
            expect(page.locator('#automation-live-progress')).to_contain_text('启用 Wi-Fi')
            expect(page.locator('#automation-live-progress img')).to_have_count(0)
            expect(page.locator('#automation-live-progress')).to_contain_text('运行中')
            expect(page.locator('#automation-live-progress thead th').first).to_have_css('text-align', 'left')
        finally:
            page.close()
