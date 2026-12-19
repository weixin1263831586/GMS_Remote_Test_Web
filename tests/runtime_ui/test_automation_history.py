"""ATS-inspired history controls with real browser navigation and read-only load."""

import base64
import json
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from tests.runtime_ui.harness import RuntimeUiHarness, expect


def _build_log_page_response(url: str, text: str, *, complete: bool = False) -> dict:
    raw = text.encode("utf-8")
    query = parse_qs(urlsplit(url).query)
    start = int(query.get("byte_offset", ["0"])[0])
    limit = int(query.get("byte_limit", [str(len(raw) or 1)])[0])
    end = min(len(raw), start + max(limit, 0))
    return {
        "success": True,
        "data": {
            "content": base64.b64encode(raw[start:end]).decode("ascii"),
            "coverage": {
                "start": start,
                "end": end,
                "total": len(raw),
                "source_complete": complete,
                "next_offset": end,
            },
        },
    }


class RuntimeAutomationHistoryTests(RuntimeUiHarness):
    def mock_history(self, page):
        calls = []
        records = [{
            'id': 'run-new', 'profile_id': 'nightly', 'project': 'rk3576',
            'status': 'completed', 'worker_id': 'worker-1', 'devices_json': '["ABC"]',
            'created_by': 'alice', 'permissions': {'can_manage': True},
            'report_timestamp': 'report-new', 'test_type': 'CTS', 'test_suite': '/opt/cts',
            'test_summary': {'outcome': 'failed', 'total': 100, 'passed': 98, 'failed': 2},
        }, {
            'id': 'run-old', 'profile_id': '<img src=x onerror=alert(1)>',
            'status': 'completed', 'worker_id': 'worker-1', 'devices_json': '[]',
            'created_by': 'bob', 'permissions': {'can_manage': False},
            'report_timestamp': 'report-old', 'test_summary': {}, 'retry_of_run_id': 'run-parent',
        }]

        def fulfill(route):
            request = route.request
            url = urlsplit(request.url)
            query = parse_qs(url.query)
            calls.append((request.method, url.path, query))
            data = {}
            if url.path.endswith('/dashboard'):
                data = {'run_total': 2, 'run_by_status': {}, 'run_by_profile': {}}
            elif url.path.endswith('/profiles'):
                data = {'items': []}
            elif url.path.endswith('/runs'):
                older = query.get('cursor') == ['older']
                data = {'items': [records[1] if older else records[0]],
                        'has_more': not older, 'next_cursor': '' if older else 'older'}
            elif url.path.endswith('/timeline'):
                data = {'items': []}
            elif url.path.endswith('/trace'):
                data = {'run_id': url.path.split('/')[-2], 'profile_id': 'nightly', 'status': 'completed'}
            elif url.path.endswith('/retry'):
                data = {'id': 'run-retry', 'status': 'queued'}
            elif '/runs/' in url.path:
                data = {'id': url.path.rsplit('/', 1)[-1], 'profile_id': 'nightly',
                        'worker_id': 'worker-1', 'status': 'queued'}
            elif url.path.endswith('/worker/status'):
                data = {'running': False, 'interval_seconds': 5, 'last_tick_seconds_ago': None}
            route.fulfill(status=200, content_type='application/json',
                          body=json.dumps({'success': True, 'data': data}))

        page.route('**/api/automation/**', fulfill)
        return calls

    def open_history(self, page):
        page.goto(f'{self.base_url}/automation?tab=runs', wait_until='domcontentloaded')
        page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
        expect(page.locator('#automation-runs .task-row')).to_have_count(1)

    def test_task_loading_survives_statistics_and_settles_on_list_response(self):
        page = self.new_page()
        self.mock_history(page)
        pending = []
        page.route('**/api/automation/runs?*', lambda route: pending.append(route))
        try:
            page.set_viewport_size({"width": 1792, "height": 856})
            with page.expect_request(lambda request: '/api/automation/runs?' in request.url):
                page.goto(f'{self.base_url}/automation?tab=runs', wait_until='domcontentloaded')
            expect(page.locator('#dashboard-stats .stat-card')).to_have_count(4)
            expect(page.locator('#task-list-empty .loading-orbit--stage')).to_be_visible()
            expect(page.locator('#task-list-empty-message')).to_be_hidden()
            self.assertEqual(page.locator('#workflow-pane-runs .loading-orbit').count(), 1)
            self.assertEqual(page.locator('html').get_attribute('data-layout-state'), 'ready')
            self.assertEqual(len(pending), 1)
            pending.pop().fulfill(status=200, content_type='application/json', body=json.dumps({
                'success': True, 'data': {'items': [], 'has_more': False}
            }))
            expect(page.locator('#task-list-empty .loading-orbit')).to_have_count(0)
            expect(page.locator('#task-list-empty-message')).to_have_text('暂无自动化任务')
            expect(page.locator('#task-list-empty-message')).to_be_visible()
        finally:
            for route in pending:
                try:
                    route.abort()
                except Exception:
                    pass
            page.close()

    def test_task_table_and_detail_evidence(self):
        page = self.new_page()
        calls = self.mock_history(page)
        try:
            page.set_viewport_size({"width": 1792, "height": 856})
            self.open_history(page)
            row = page.locator("#automation-runs .task-row")
            self.assertEqual(page.locator(".task-table thead th").all_text_contents(), [
                "任务信息", "启动时间", "设备", "主机", "测试范围", "执行进度", "用例结果", "更新时间", "操作",
            ])
            self.assertEqual(row.locator("td").count(), 9)
            expect(row.locator(".task-identity-cell")).to_contain_text("nightly")
            expect(row.locator(".task-run-id")).to_contain_text("run-new")
            expect(row.locator(".task-identity-cell")).to_have_attribute("title", re.compile(r"创建者 alice"))
            expect(row.locator(".task-start-time-cell")).not_to_be_empty()
            expect(row.locator(".task-device-cell")).to_contain_text("ABC")
            expect(row.locator(".task-host-cell")).to_contain_text("worker-1")
            expect(row.locator(".task-progress-status")).to_contain_text("完成")
            expect(row.locator(".task-result-cell .test-outcome")).to_contain_text("用例失败")
            self.assertAlmostEqual(page.locator(".task-table thead").bounding_box()["height"], 36, delta=1)
            self.assertGreaterEqual(row.bounding_box()["height"], 35)
            target = os.environ.get("GMS_UI_PREVIEW_DIR")
            folder = Path(target) / "ats-two-page" if target else None
            if folder:
                folder.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(folder / "07-task-table.png"))
            row.get_by_role("button", name="详情", exact=True).click()
            expect(page.locator("#workflow-pane-events")).to_be_visible()
            expect(page.locator("#task-detail-summary")).to_contain_text("run-new")
            expect(page.locator('#ats-run-tab-build')).to_be_hidden()
            page.locator('#ats-run-tab-trace').click()
            expect(page.locator('#ats-run-view-trace')).to_be_visible()
            expect(page.locator('#task-detail-summary')).to_contain_text('run-new')
            page.locator('#ats-run-tab-report').click()
            expect(page.locator('#ats-run-view-report')).to_be_visible()
            expect(page.locator('#ats-run-progress-section')).to_be_visible()
            expect(page.locator('#ats-run-report-section')).to_be_visible()
            page.locator('#ats-run-tab-timeline').click()
            expect(page.locator('#automation-events')).to_be_visible()
            if folder:
                page.screenshot(path=str(folder / "08-run-detail.png"))
            page.locator("#ats-run-back").click()
            expect(page.locator("#workflow-pane-events")).to_be_hidden()
            self.assertFalse([call for call in calls if call[0] != "GET"])
        finally:
            page.close()

    def test_run_build_log_stays_bound_to_run_and_restores_tab(self):
        page = self.new_page()
        self.mock_history(page)
        try:
            page.route('**/api/automation/runs/run-new', lambda route: route.fulfill(
                json={'success': True, 'data': {'id': 'run-new', 'status': 'jenkins_building',
                      'current_stage': 'jenkins_building', 'permissions': {'can_manage': True}}}))
            page.route('**/api/automation/runs/run-new/trace', lambda route: route.fulfill(
                json={'success': True, 'data': {'run_id': 'run-new', 'build_job_id': 'build-one',
                      'build_job': {'id': 'build-one', 'status': 'running', 'artifacts': [
                          {'path': '/ssd/src/rockdev/Image-rk3588/update.img'},
                          {'path': '/ssd/src/rockdev/Image-rk3588/vendor_boot-debug.img'},
                          {'path': '/ssd/src/out/target/product/rk3588/super.img'},
                          {'path': '/ssd/src/out/target/product/rk3588/boot.img'},
                          {'path': '/ssd/src/out/target/product/rk3588/vendor_boot-debug.img'},
                      ]}}}))
            page.route('**/api/build/jobs/build-one', lambda route: route.fulfill(
                json={'success': True, 'data': {'id': 'build-one', 'status': 'running',
                      'automation_run_id': 'run-new'}}))
            page.route('**/api/build/jobs/build-one/log?*', lambda route: route.fulfill(
                json=_build_log_page_response(route.request.url, 'RUN NEW BUILD LOG')))
            self.open_history(page)
            page.locator('#automation-runs button[data-click="loadEvents"]').click()
            expect(page.locator('#ats-run-tab-build')).to_have_attribute('aria-selected', 'true')
            expect(page.locator('#build-log')).to_contain_text('RUN NEW BUILD LOG')
            expect(page.locator('#ats-run-build-host #build-log')).to_have_count(1)
            expect(page.locator('#workflow-pane-build')).to_be_hidden()
            page.locator('#ats-run-tab-trace').click()
            expect(page.locator('#trace-build')).to_contain_text('build-one')
            expect(page.locator('#trace-build')).to_contain_text('主构建固件')
            expect(page.locator('#trace-build')).to_contain_text('/ssd/src/rockdev/Image-rk3588/vendor_boot-debug.img')
            expect(page.locator('#trace-build .ats-artifact-details summary')).to_contain_text('查看其余 3 个构建候选产物')
            expect(page.locator('#trace-build .ats-artifact-details .ats-trace-fields')).to_be_hidden()
            expect(page.locator('#trace-build .ats-artifact-details')).to_contain_text('/ssd/src/out/target/product/rk3588/vendor_boot-debug.img')
            page.locator('#trace-build a').click()
            expect(page.locator('#ats-run-view-build')).to_be_visible()
            expect(page.locator('#task-detail-summary')).to_contain_text('run-new')
            page.locator('#ats-run-tab-timeline').click()
            page.reload(wait_until='domcontentloaded')
            expect(page.locator('#ats-run-view-timeline')).to_be_visible()
            expect(page.locator('#task-detail-summary')).to_contain_text('run-new')
            page.locator('#ats-run-tab-build').click()
            expect(page.locator('#build-log')).to_contain_text('RUN NEW BUILD LOG')
            page.locator('#ats-run-back').click()
            expect(page.locator('#ats-independent-build-host #build-log')).to_have_count(1)
            expect(page.locator('#ats-build-toolbar-home #ats-build-log-actions')).to_have_count(1)
            expect(page.locator('#build-log')).not_to_contain_text('RUN NEW BUILD LOG')
        finally:
            page.close()

    def test_run_views_geometry_and_stage_changes_preserve_selection(self):
        page = self.new_page()
        self.mock_history(page)
        state = {'stage': 'jenkins_building', 'job': 'build-one', 'owner': 'run-new', 'suite': '/opt/cts'}

        def detail(route):
            route.fulfill(json={'success': True, 'data': {
                'id': 'run-new', 'status': state['stage'], 'current_stage': state['stage'],
                'test_type': 'CTS', 'test_suite': state['suite'],
                'has_build_stage': True,
                'permissions': {'can_manage': True},
            }})

        def timeline(route):
            route.fulfill(json={'success': True, 'data': {
                'run_id': 'run-new', 'observed_stages': ['queued', state['stage']],
                'items': [{'id': i, 'stage': state['stage'], 'message': 'event ' + str(i),
                           'level': 'info'} for i in range(100)],
            }})

        def trace(route):
            route.fulfill(json={'success': True, 'data': {
                'run_id': 'run-new', 'build_job_id': state['job'],
                'build_job': {'id': state['job'], 'status': 'running'},
            }})

        def build(route):
            route.fulfill(json={'success': True, 'data': {
                'id': route.request.url.rsplit('/', 1)[-1], 'status': 'running',
                'automation_run_id': state['owner'],
            }})

        def log(route):
            route.fulfill(json=_build_log_page_response(
                route.request.url,
                ('line ' + route.request.url.split('?', 1)[0] + '\n') * 200,
            ))

        try:
            page.route('**/api/automation/runs/run-new', detail)
            page.route('**/api/automation/runs/run-new/timeline', timeline)
            page.route('**/api/automation/runs/run-new/trace', trace)
            for job in ('build-one', 'build-two'):
                page.route('**/api/build/jobs/' + job, build)
                page.route('**/api/build/jobs/' + job + '/log?*', log)
            self.open_history(page)
            page.locator('#automation-runs button[data-click="loadEvents"]').click()
            expect(page.locator('#ats-run-view-build')).to_be_visible()
            expect(page.locator('#build-log')).to_contain_text('build-one')
            for width, height in ((1792, 856), (1280, 720), (900, 800)):
                page.set_viewport_size({'width': width, 'height': height})
                for view in ('trace', 'timeline', 'build', 'report'):
                    page.locator('#ats-run-tab-' + view).click()
                    panel = page.locator('#ats-run-view-' + view)
                    expect(panel).to_be_visible()
                    geometry = panel.bounding_box()
                    self.assertGreater(geometry['height'], 20)
                    self.assertLessEqual(geometry['y'] + geometry['height'], height + 2)
                    self.assertEqual(page.locator('#ats-run-tabs [aria-selected="true"]').count(), 1)
                    self.assertAlmostEqual(page.locator('#task-detail-summary').bounding_box()['height'], 36, delta=1)
                    self.assertAlmostEqual(page.locator('#ats-run-tabbar').bounding_box()['height'], 36, delta=1)
                    expect(page.locator('#ats-run-stages')).to_have_count(0)
                    if view in ('timeline', 'build'):
                        action_id = '#ats-timeline-log-actions' if view == 'timeline' else '#ats-build-log-actions'
                        expect(page.locator('#ats-run-tab-actions ' + action_id)).to_be_visible()
                        self.assertTrue(page.locator(action_id).evaluate("node => [...node.children].every(child => Math.abs(child.getBoundingClientRect().top + child.getBoundingClientRect().height / 2 - node.getBoundingClientRect().top - node.getBoundingClientRect().height / 2) < 2)"))
                    else:
                        expect(page.locator('#ats-run-tab-actions')).to_be_hidden()
                    if view in ('timeline', 'build'):
                        log_node = page.locator('#automation-events' if view == 'timeline' else '#build-log')
                        if view == 'build':
                            expect(log_node).to_contain_text('build-one')
                        self.assertTrue(log_node.evaluate('node => node.scrollHeight > node.clientHeight'))
            page.locator('#ats-run-tab-trace').click()
            summary_height = page.locator('#task-detail-summary').bounding_box()['height']
            tabbar_y = page.locator('#ats-run-tabbar').bounding_box()['y']
            state['suite'] = '/very/long/' + 'android-cts-suite/' * 32 + 'tools'
            page.evaluate('refreshSelectedEvents()')
            expect(page.locator('#ats-run-summary-fields')).to_contain_text(state['suite'])
            self.assertAlmostEqual(page.locator('#task-detail-summary').bounding_box()['height'], summary_height, delta=1)
            self.assertAlmostEqual(page.locator('#ats-run-tabbar').bounding_box()['y'], tabbar_y, delta=1)
            for stage, label in (('flashing', '刷机中'), ('aoa_recovering', '恢复 USB 调试'),
                                 ('test_running', '测试中')):
                state['stage'] = stage
                page.evaluate('refreshSelectedEvents()')
                expect(page.locator('#ats-run-status')).to_have_text(label)
                expect(page.locator('#ats-run-tab-trace')).to_have_attribute('aria-selected', 'true')
            state['job'] = 'build-two'
            page.evaluate('refreshSelectedEvents()')
            self.assertEqual(page.evaluate('filteredBuildLog()'), '')
            page.locator('#ats-run-tab-build').click()
            expect(page.locator('#build-log')).to_contain_text('build-two')
            expect(page.locator('#build-log')).not_to_contain_text('build-one')
            state['owner'] = 'another-run'
            page.evaluate('refreshSelectedEvents()')
            expect(page.locator('#build-log')).to_contain_text('关联不匹配')
            self.assertEqual(page.evaluate('filteredBuildLog()'), '')
        finally:
            page.close()

    def test_run_detail_uses_shared_ui_roles_and_semantic_empty_states(self):
        page = self.new_page()
        self.mock_history(page)
        try:
            page.route('**/api/automation/runs/run-new', lambda route: route.fulfill(
                json={'success': True, 'data': {'id': 'run-new', 'status': 'artifact_missing',
                      'worker_id': 'worker-1', 'error': 'Missing update.img',
                      'has_build_stage': False}}))
            page.route('**/api/automation/runs/run-new/trace', lambda route: route.fulfill(
                json={'success': True, 'data': {'run_id': 'run-new',
                      'test_configuration': {'test_type': 'CTS', 'test_suite': '/opt/cts'},
                      'dispatch_overview': {
                          'execution': {
                              'worker_id': 'worker-1',
                              'devices': ['ABC'],
                              'firmware_source': 'auto_build',
                              'flash_mode': 'flash',
                              'aoa': {'mode': 'user_build_recovery', 'profile': 'rk3588', 'wait_adb_seconds': 60},
                              'wifi_ssid': 'Lab5G',
                              'build': {'server_id': 'srv-1', 'template_id': 'tpl-1', 'lunch_target': 'rk3588-user'},
                          },
                          'test': {
                              'test_type': 'CTS',
                              'test_mode': 'normal',
                              'test_suite': '/opt/cts',
                              'test_module': 'CtsCamera',
                              'retry_policy': {'max_retries': 1, 'delay_seconds': 60},
                          },
                          'commands': [
                              {'stage': 'build', 'label': '固件编译指令', 'status': 'dispatched',
                               'command': 'lunch rk3588-user && make -j16', 'detail': '工作目录：/ssd/src'},
                              {'stage': 'test', 'label': '测试执行指令', 'status': 'planned',
                               'command': 'run_GMS_Test_Auto.sh cts CtsCamera --device-args "-s ABC" --test-suite /opt/cts',
                               'detail': ''},
                          ],
                      },
                      'result_summary': {'build_receipt': {'artifact_error': 'Missing update.img'}}}}))
            page.route('**/api/automation/runs/run-new/progress', lambda route: route.fulfill(
                json={'success': True, 'data': {'modules': [], 'preparations': [], 'artifact_download': {}}}))
            self.open_history(page)
            page.locator('#automation-runs button[data-click="loadEvents"]').click()
            expect(page.locator('#ats-run-tab-build')).to_be_hidden()
            expect(page.locator('#task-detail-summary.ui-workspace-toolbar')).to_contain_text('CTS')
            expect(page.locator('#ats-run-error.ui-task-detail-error')).to_contain_text('Missing update.img')
            expect(page.locator('#task-detail-summary')).not_to_contain_text('Missing update.img')
            expect(page.locator('#ats-run-view-trace')).to_be_visible()
            expect(page.locator('#trace-dispatch-execution')).to_contain_text('Lab5G')
            expect(page.locator('#trace-dispatch-test')).to_contain_text('CtsCamera')
            expect(page.locator('#trace-dispatch-commands')).to_contain_text('lunch rk3588-user && make -j16')
            expect(page.locator('#trace-dispatch-commands')).to_contain_text('run_GMS_Test_Auto.sh cts CtsCamera')
            expect(page.locator('#trace-evidence')).to_contain_text('Missing update.img')
            page.locator('#ats-run-tab-report').click()
            expect(page.locator('#automation-live-progress .ui-empty-state')).to_be_visible()
            expect(page.locator('#trace-report .ui-empty-state')).to_have_text('尚未生成测试报告。')
            expect(page.locator('#trace-report')).not_to_contain_text('build_receipt')
            page.locator('#ats-run-tab-timeline').click()
            for selector in ('#ats-run-back', '#events-search', '#events-level'):
                height = page.locator(selector).evaluate('node => node.getBoundingClientRect().height')
                self.assertAlmostEqual(height, 24, delta=1)
            self.assertAlmostEqual(page.locator('#ats-run-tab-timeline').bounding_box()['height'], 36, delta=1)
            self.assertAlmostEqual(page.locator('#ats-run-tab-timeline').bounding_box()['width'], 110, delta=1)
            self.assertEqual(page.locator('#task-detail-summary .ui-name').first.evaluate(
                'node => getComputedStyle(node).fontSize'), '12px')
        finally:
            page.close()

    def test_history_filters_pagination_and_reload_are_read_only(self):
        page = self.new_page()
        calls = self.mock_history(page)
        try:
            self.open_history(page)
            expect(page.locator('#automation-runs')).to_contain_text('用例失败 · 失败 2 / 100')
            expect(page.locator('#automation-runs')).to_contain_text('完成')
            page.locator('#history-next-runs').click()
            expect(page.locator('#history-page-runs')).to_contain_text('第 2 页')
            expect(page.locator('#automation-runs')).to_contain_text('结果待确认')
            expect(page.locator('#automation-runs')).to_contain_text('<img src=x onerror=alert(1)>')
            expect(page.locator('#automation-runs img')).to_have_count(0)
            expect(page.locator('#history-next-runs')).to_be_disabled()
            page.locator('#history-first-runs').click()
            expect(page.locator('#history-page-runs')).to_contain_text('第 1 页')
            page.locator('#history-next-runs').click()
            expect(page.locator('#history-page-runs')).to_contain_text('第 2 页')
            page.locator('#history-previous-runs').click()
            expect(page.locator('#automation-runs')).to_contain_text('run-new')
            page.locator('#history-query-runs').fill('rk3576')
            page.locator('#history-outcome-runs').select_option('failed')
            page.locator('#history-profile_id-runs').select_option('nightly')
            page.locator('#history-worker_id-runs').select_option('worker-1')
            page.locator('#history-query-runs').press('Enter')
            page.wait_for_function("atsHistoryViews.runs.query === 'rk3576'")
            matching = [query for _, path, query in calls if path.endswith('/runs') and query.get('query')]
            self.assertEqual(matching[-1]['outcome'], ['failed'])
            self.assertEqual(matching[-1]['profile_id'], ['nightly'])
            self.assertEqual(matching[-1]['worker_id'], ['worker-1'])

            page.reload(wait_until='domcontentloaded')
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            expect(page.locator('#history-query-runs')).to_have_value('rk3576')
            expect(page.locator('#history-outcome-runs')).to_have_value('failed')
            for _ in range(3):
                with page.expect_response(lambda r: '/api/automation/runs?' in r.url and 'reports_only=true' in r.url):
                    page.locator('#history-reports-only-runs').check()
                expect(page.locator('#automation-runs')).to_contain_text('用例失败')
                expect(page.locator('#history-query-runs')).to_have_value('rk3576')
                with page.expect_response(lambda r: '/api/automation/runs?' in r.url and 'query=rk3576' in r.url and 'reports_only=true' not in r.url):
                    page.locator('#history-reports-only-runs').uncheck()
            self.assertFalse([call for call in calls if call[0] != 'GET'])
            page.locator('#workflow-pane-runs [data-click="clearRunHistoryFilters"]').click()
            expect(page.locator('#history-query-runs')).to_have_value('')
            page.locator('#history-status-runs').select_option('testing')
            page.wait_for_function("atsStatus === 'testing'")
        finally:
            page.close()

    def test_history_controls_use_common_panel_and_pagination_roles(self):
        page = self.new_page()
        self.mock_history(page)
        try:
            page.set_viewport_size({"width": 1440, "height": 900})
            self.open_history(page)
            for name in ("runs", "plans"):
                page.locator(f'.workflow-tab[data-workflow="{name}"]').click()
                pane = page.locator(f"#workflow-pane-{name}")
                toolbar = pane.locator(".ats-list-toolbar")
                pager = pane.locator(".ui-pagination")
                expect(pager).to_be_visible()
                expect(toolbar).to_be_visible()
                self.assertEqual(pane.locator(".ui-panel-heading").count(), 0)
                self.assertLessEqual(toolbar.bounding_box()["height"], 56)
                geometry = pane.evaluate("""pane => {
                    const panel = pane.querySelector('.stage-panel');
                    const toolbar = pane.querySelector('.ats-list-toolbar');
                    const scroll = pane.querySelector('.task-table-scroll');
                    const table = scroll.querySelector('table');
                    const rect = node => node.getBoundingClientRect();
                    return {
                        panelUnframed: getComputedStyle(panel).borderTopWidth === '0px',
                        filterFramed: getComputedStyle(toolbar).borderTopWidth === '1px',
                        tableFramed: getComputedStyle(scroll).borderTopWidth === '1px',
                        gap: rect(scroll).top - rect(toolbar).bottom,
                        gutter: getComputedStyle(scroll).scrollbarGutter,
                        tableClass: table.classList.contains('list-table'),
                    };
                }""")
                self.assertTrue(geometry["panelUnframed"], geometry)
                self.assertTrue(geometry["filterFramed"], geometry)
                self.assertTrue(geometry["tableFramed"], geometry)
                self.assertTrue(geometry["tableClass"], geometry)
                self.assertAlmostEqual(geometry["gap"], 8, delta=1, msg=geometry)
                self.assertEqual(geometry["gutter"], "auto", geometry)
                for control in pager.locator("button, select").all():
                    self.assertAlmostEqual(control.bounding_box()["height"], 24, delta=1)
        finally:
            page.close()

    def test_pipeline_rerun_explains_scope_and_requires_actual_user_action(self):
        page = self.new_page()
        calls = self.mock_history(page)
        try:
            self.open_history(page)
            page.get_by_role('button', name='重新执行', exact=True).click()
            expect(page.locator('dialog[open]')).to_contain_text('构建、烧写和测试')
            page.locator('dialog[open] [data-cancel]').click()
            self.assertFalse([call for call in calls if call[0] == 'POST'])
            page.get_by_role('button', name='重新执行', exact=True).click()
            with page.expect_request(lambda r: r.method == 'POST' and r.url.endswith('/run-new/retry')):
                page.locator('dialog[open] button[type=submit]').click()
            expect(page.locator('#workflow-pane-events')).to_have_attribute('aria-hidden', 'false')
            posts = [call for call in calls if call[0] == 'POST']
            self.assertEqual(len(posts), 1)
        finally:
            page.close()

    def test_team_runs_show_creator_and_allow_only_owner_or_admin_actions(self):
        page = self.new_page()
        calls = self.mock_history(page)
        records = [
            {'id': 'peer-queued', 'status': 'queued', 'created_by': 'bob', 'permissions': {'can_manage': False}},
            {'id': 'peer-finished', 'status': 'completed', 'created_by': 'bob', 'permissions': {'can_manage': False}},
            {'id': 'own-queued', 'status': 'queued', 'created_by': 'alice', 'permissions': {'can_manage': True}},
        ]

        def runs(route):
            route.fulfill(status=200, content_type='application/json', body=json.dumps({
                'success': True, 'data': {'items': records, 'has_more': False, 'next_cursor': ''},
            }))

        try:
            page.route('**/api/automation/runs?*', runs)
            page.goto(f'{self.base_url}/automation?tab=runs', wait_until='domcontentloaded')
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            cards = page.locator('#automation-runs .task-row')
            expect(cards).to_have_count(3)
            for run_id in ['peer-queued', 'peer-finished']:
                card = cards.filter(has=page.locator(f'button[data-click="loadEvents"][data-a0="{run_id}"]'))
                expect(card.locator('.task-identity-cell')).to_have_attribute('title', re.compile(r'创建者 bob'))
                expect(card).to_contain_text('只读')
                expect(card.locator('button[data-click="cancelRun"], button[data-click="retryRun"]')).to_have_count(0)
                expect(card.locator('button[data-click="loadEvents"]')).to_be_enabled()
                expect(card.locator('button[data-click="loadTrace"]')).to_have_count(0)
            expect(page.locator('button[data-click="cancelRun"][data-a0="own-queued"]')).to_be_enabled()
            # Directly invoking the UI handler must also leave foreign runs untouched.
            page.evaluate("async () => {await cancelRun('peer-queued'); await retryRun('peer-finished');}")
            self.assertFalse([call for call in calls if call[0] == 'POST'])
            # The server supplies administrator authority; the renderer never guesses it from names.
            records[0]['permissions']['can_manage'] = True
            records[1]['permissions']['can_manage'] = True
            page.evaluate('loadRuns()')
            expect(page.locator('button[data-click="cancelRun"][data-a0="peer-queued"]')).to_be_enabled()
            expect(page.locator('button[data-click="retryRun"][data-a0="peer-finished"]')).to_be_enabled()
            self.assertFalse([call for call in calls if call[0] == 'POST'])
        finally:
            page.close()

    def test_completed_run_offers_reservation_cleanup_without_rerunning_the_pipeline(self):
        page = self.new_page()
        self.mock_history(page)
        released = []
        records = [
            {'id': 'own-completed', 'status': 'completed', 'created_by': 'alice',
             'permissions': {'can_manage': True}, 'device_reservation_id': 'reservation-old', 'resource_cleanup_state': ''},
            {'id': 'peer-completed', 'status': 'completed', 'created_by': 'bob',
             'permissions': {'can_manage': False}, 'device_reservation_id': 'reservation-peer', 'resource_cleanup_state': ''},
        ]

        def runs(route):
            route.fulfill(status=200, content_type='application/json', body=json.dumps({
                'success': True, 'data': {'items': records, 'has_more': False, 'next_cursor': ''},
            }))

        def release(route):
            released.append(route.request.url)
            records[0]['resource_cleanup_state'] = 'released'
            route.fulfill(status=200, content_type='application/json', body=json.dumps({'success': True, 'data': records[0]}))

        try:
            page.route('**/api/automation/runs?*', runs)
            page.route('**/api/automation/runs/*/release-reservation', release)
            page.goto(f'{self.base_url}/automation?tab=runs', wait_until='domcontentloaded')
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            button = page.locator('button[data-click="releaseRunReservation"]')
            expect(button).to_have_count(1)
            expect(button).to_have_attribute('data-a0', 'own-completed')
            self.assertEqual(released, [])
            page.evaluate("releaseRunReservation('peer-completed')")
            self.assertEqual(released, [])
            button.click()
            expect(page.locator('#automation-toast')).to_contain_text('设备预约已释放')
            expect(button).to_have_count(0)
            self.assertEqual(len(released), 1)
            self.assertTrue(released[0].endswith('/own-completed/release-reservation'))
            page.reload(wait_until='domcontentloaded')
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            self.assertEqual(len(released), 1)
        finally:
            page.close()

    def test_failed_run_offers_reviewed_reservation_release_with_a_note(self):
        page = self.new_page()
        self.mock_history(page)
        released = []
        records = [
            {'id': 'own-aoa-failed', 'status': 'aoa_failed', 'created_by': 'alice',
             'permissions': {'can_manage': True}, 'device_reservation_id': 'reservation-stuck',
             'resource_cleanup_state': 'reconcile_required'},
            {'id': 'peer-aoa-failed', 'status': 'aoa_failed', 'created_by': 'bob',
             'permissions': {'can_manage': False}, 'device_reservation_id': 'reservation-peer',
             'resource_cleanup_state': 'reconcile_required'},
        ]

        def runs(route):
            route.fulfill(status=200, content_type='application/json', body=json.dumps({
                'success': True, 'data': {'items': records, 'has_more': False, 'next_cursor': ''},
            }))

        def release(route):
            released.append((route.request.url, route.request.post_data))
            records[0]['resource_cleanup_state'] = 'released'
            route.fulfill(status=200, content_type='application/json',
                          body=json.dumps({'success': True, 'data': records[0]}))

        try:
            page.route('**/api/automation/runs?*', runs)
            page.route('**/api/automation/runs/*/release-reservation', release)
            page.goto(f'{self.base_url}/automation?tab=runs', wait_until='domcontentloaded')
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            button = page.locator('button[data-click="releaseReconciledReservation"]')
            expect(button).to_have_count(1)
            expect(button).to_have_attribute('data-a0', 'own-aoa-failed')
            self.assertEqual(released, [])
            page.evaluate("releaseReconciledReservation('peer-aoa-failed')")
            self.assertEqual(released, [])
            button.click()
            dialog = page.locator('dialog[open]')
            expect(dialog).to_contain_text('核对依据')
            dialog.locator('textarea').fill('现场确认设备无残留操作')
            dialog.locator('button[type=submit]').click()
            expect(page.locator('#automation-toast')).to_contain_text('设备预约已核对释放')
            expect(button).to_have_count(0)
            self.assertEqual(len(released), 1)
            url, body = released[0]
            self.assertTrue(url.endswith('/own-aoa-failed/release-reservation'))
            self.assertEqual(json.loads(body), {
                'acknowledge_unconfirmed': True, 'reason': '现场确认设备无残留操作',
            })
        finally:
            page.close()
    def test_run_unified_timeline_merges_control_plane_events_and_filters(self):
        page = self.new_page()
        self.mock_history(page)
        merged_items = [
            {'id': 1, 'created_at': '2026-12-17T12:00:01Z', 'domain': 'controller',
             'stage': 'recovery', 'level': 'info', 'event_type': 'lease',
             'message': 'Controller 回收了过期的自动化执行租约', 'payload': {}},
            {'id': 2, 'created_at': '2026-12-17T12:00:02Z', 'domain': 'controller',
             'stage': 'flashing', 'level': 'warning', 'event_type': 'command_queue',
             'message': '已派发 Worker 命令 flash_firmware 到 worker-1',
             'payload': {'command_id': 'cmd-2'}},
            {'id': 3, 'created_at': '2026-12-17T12:00:03Z', 'domain': 'worker',
             'stage': 'flashing', 'level': 'error', 'event_type': 'command_ack',
             'message': 'Worker 命令 flash_firmware failed: device disconnected',
             'payload': {'command_id': 'cmd-3'}},
        ]
        try:
            page.route('**/api/automation/runs/run-new/timeline', lambda route: route.fulfill(
                status=200, content_type='application/json', body=json.dumps({
                    'success': True,
                    'data': {'run_id': 'run-new', 'trace_id': 'run-new', 'items': merged_items},
                })))
            self.open_history(page)
            page.locator('#automation-runs button[data-click="loadEvents"]').click()
            expect(page.locator('#ats-log-mode-system')).to_have_count(0)
            page.locator('#ats-run-tab-timeline').click()
            expect(page.locator('#ats-run-view-timeline')).to_be_visible()
            expect(page.locator('#ats-run-tab-actions #ats-timeline-log-actions')).to_be_visible()
            expect(page.locator('#ats-run-tab-timeline')).to_have_attribute('data-alert-count', '2')
            expect(page.locator('#automation-events .event-line')).to_have_count(3)
            expect(page.locator('#automation-events')).to_contain_text('已派发 Worker 命令')
            expect(page.locator('#automation-events')).to_contain_text('command=cmd-2')

            page.locator('#events-level').select_option('warning')
            expect(page.locator('#automation-events .event-line')).to_have_count(1)
            expect(page.locator('#automation-events')).to_contain_text('已派发 Worker 命令')
            page.locator('#events-level').select_option('')
            page.locator('#events-search').fill('disconnected')
            expect(page.locator('#automation-events .event-line')).to_have_count(1)
            expect(page.locator('#automation-events')).to_contain_text('cmd-3')

            page.evaluate("selectRunView('progress')")
            expect(page.locator('#ats-run-view-report')).to_be_visible()
            page.evaluate("selectRunView('system')")
            expect(page.locator('#ats-run-view-timeline')).to_be_visible()
            expect(page.locator('#automation-events')).to_be_visible()
        finally:
            page.close()

    def test_build_log_incremental_append_debounced_filter_and_archived_poll_skip(self):
        page = self.new_page()
        self.mock_history(page)
        state = {
            'status': 'running',
            'archive': 'pending',
            'text': 'alpha line\n' + ('noise filler line\n' * 4200),
            'complete': False,
            'job_calls': 0,
            'log_calls': 0,
        }

        def build_job_detail(route):
            state['job_calls'] += 1
            route.fulfill(json={'success': True, 'data': {
                'id': 'build-one', 'status': state['status'],
                'automation_run_id': 'run-new',
                'log_archive': {'state': state['archive']},
            }})

        def build_job_log(route):
            state['log_calls'] += 1
            route.fulfill(json=_build_log_page_response(
                route.request.url, state['text'], complete=state['complete'],
            ))

        try:
            page.route('**/api/automation/runs/run-new', lambda route: route.fulfill(
                json={'success': True, 'data': {
                    'id': 'run-new',
                    'status': 'jenkins_building' if state['status'] == 'running' else 'completed',
                    'current_stage': 'jenkins_building' if state['status'] == 'running' else 'completed',
                    'permissions': {'can_manage': True},
                }}))
            page.route('**/api/automation/runs/run-new/trace', lambda route: route.fulfill(
                json={'success': True, 'data': {'run_id': 'run-new', 'build_job_id': 'build-one'}}))
            page.route('**/api/build/jobs/build-one', build_job_detail)
            page.route('**/api/build/jobs/build-one/log?*', build_job_log)

            self.open_history(page)
            page.locator('#automation-runs button[data-click="loadEvents"]').click()
            expect(page.locator('#build-log')).to_contain_text('alpha line')
            # Marker attached to the initial text node proves incremental appends
            # preserve existing DOM text nodes instead of rewriting the whole <pre>.
            page.evaluate("""() => {
                window.__firstBuildTextNode = document.querySelector('#build-log').firstChild;
            }""")
            state['text'] += 'Make update image ok!\n'
            page.evaluate("loadBuildLog('build-one', {silent: true})")
            expect(page.locator('#build-log')).to_contain_text('Make update image ok!')
            self.assertTrue(page.evaluate(
                "document.querySelector('#build-log').firstChild === window.__firstBuildTextNode"
            ))

            # Filtering a >=64 KiB log debounces cleanly and finds the exact line.
            page.locator('#build-log-search').fill('Make update image')
            expect(page.locator('#build-log')).to_have_text('Make update image ok!')
            page.locator('#build-log-search').fill('')
            expect(page.locator('#build-log')).to_contain_text('alpha line')

            # Once terminal & archived with source_complete=true, silent polls make 0 requests.
            state['status'] = 'completed'
            state['archive'] = 'archived'
            state['complete'] = True
            page.evaluate("loadBuildLog('build-one', {silent: true})")
            job_calls_after_complete = state['job_calls']
            log_calls_after_complete = state['log_calls']
            page.evaluate("loadBuildLog('build-one', {silent: true})")
            self.assertEqual(state['job_calls'], job_calls_after_complete)
            self.assertEqual(state['log_calls'], log_calls_after_complete)
        finally:
            page.close()

