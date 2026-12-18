"""Catalog, digest-pinned warming and telemetry in a browser."""

import json
from urllib.parse import urlsplit

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeAutomationResourceTests(RuntimeUiHarness):
    def mock_api(self, page, deployment=None):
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
                if deployment is None:
                    data = {'command': {'status': 'completed', 'result': {'cache_hit': True}}}
                elif deployment.get('downloaded'):
                    data = {'command': {'status': 'completed', 'result': {'archive_path': '/tmp/cts.zip'}}}
                else:
                    data = {'command': {'status': 'running', 'result': {'downloaded_bytes': 50, 'total_bytes': 100}}}
            elif path.endswith('/suites/extract'):
                data = {'command_id': 'command-2', 'accepted': True}
            elif path.endswith('/commands/command-2'):
                if deployment.get('failed'):
                    data = {'command': {'status': 'failed', 'error': 'extract failed'}}
                else:
                    data = {'command': {'status': 'completed' if deployment.get('extracted') else 'running'}}
            elif path.endswith('/runs/run-1'):
                data = {'id': 'run-1', 'profile_id': 'manual', 'status': 'test_running',
                        'worker_id': 'worker-1', 'cluster_job_id': 'job-1', 'attempt_id': 'attempt-1'}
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
            if path.endswith(('/workers', '/suite-library', '/suites/download', '/suites/extract', '/commands/command-1', '/commands/command-2', '/cluster/status')):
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
            expect(cluster.locator('#library-progress')).to_have_text('缓存命中 100%')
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

    def test_suite_deployment_progress_stays_in_toolbar_and_rows_stay_compact(self):
        for failed in (False, True):
            with self.subTest(failed=failed):
                page = self.new_page()
                deployment = {}
                calls = self.mock_api(page, deployment)
                try:
                    self.goto_shell(page)
                    page.evaluate("switchPage('cluster', null)")
                    cluster = page.frame_locator('#cluster-frame')
                    cluster.locator('[data-dash-tab="management"]').click()
                    row = cluster.locator('#library tr').first
                    expect(row).to_contain_text('cts-15_r2.zip')
                    progress = cluster.locator('#library-progress')
                    expect(progress).to_have_text('')
                    expect(cluster.locator('#library .progress-wrap, #library .progress-bar, #library .deploy-progress')).to_have_count(0)
                    expect(row.locator('td:last-child > *')).to_have_count(1)
                    def assert_shared_row_height(current_row=row):
                        self.assertTrue(current_row.evaluate("""el => {
                            const height = parseFloat(getComputedStyle(el).getPropertyValue('--ui-table-row-height'));
                            return Number.isFinite(height) && Math.abs(el.getBoundingClientRect().height - height) <= 1;
                        }"""))
                    assert_shared_row_height()
                    row.get_by_role('button', name='下发并解压').click()
                    expect(progress).to_have_text('部署 40%')
                    expect(progress).to_have_attribute('title', 'cts-15_r2.zip → worker-1: 正在下发 50 B / 100 B')
                    self.assertTrue(progress.evaluate("""el => {
                        const refresh = el.parentElement.querySelector('#reload-library');
                        return !!refresh && el.getBoundingClientRect().right <= refresh.getBoundingClientRect().left;
                    }"""))
                    assert_shared_row_height()
                    cluster.locator('#reload-library').click()
                    expect(cluster.locator('#reload-library')).to_be_enabled()
                    expect(progress).to_have_text('部署 40%')
                    assert_shared_row_height()
                    deployment['downloaded'] = True
                    expect(progress).to_have_text('解压 82%')
                    assert_shared_row_height()
                    deployment['failed' if failed else 'extracted'] = True
                    expect(progress).to_have_text('部署失败' if failed else '部署完成 100%')
                    assert_shared_row_height()
                    self.assertEqual(sum(method == 'POST' and path.endswith('/suites/download') for method, path, _ in calls), 1)
                    self.assertEqual(sum(method == 'POST' and path.endswith('/suites/extract') for method, path, _ in calls), 1)
                finally:
                    page.close()

    def test_progress_is_observational_and_escapes_untrusted_module_names(self):
        page = self.new_page()
        self.mock_api(page)
        try:
            page.goto(self.base_url + '/automation?tab=runs', wait_until='domcontentloaded')
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            page.locator('#automation-runs').get_by_role('button', name='详情', exact=True).click()
            page.locator('#ats-run-tab-progress').click()
            expect(page.locator('#automation-live-progress')).to_contain_text('<img src=x onerror=alert(1)>')
            expect(page.locator('#automation-live-progress')).to_contain_text('启用 Wi-Fi')
            expect(page.locator('#automation-live-progress img')).to_have_count(0)
            expect(page.locator('#automation-live-progress')).to_contain_text('运行中')
            expect(page.locator('#automation-live-progress thead th').first).to_have_css('text-align', 'left')
        finally:
            page.close()
