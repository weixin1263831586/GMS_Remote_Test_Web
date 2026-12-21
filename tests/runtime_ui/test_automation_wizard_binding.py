"""ATS 向导回归：Retry 范围序列化、历史报告绑定与 SDK/Gerrit 构建绑定。

覆盖四类回归：

1. 测试模式序列化：normal/skip/retry/沿用模板互切时，隐藏的
   ``test_module``/``test_case``/``modules`` 与 extra JSON 同类值不残留。
2. 历史报告 Retry：选择报告后 Worker 与套件随目录固化并透传。
3. SDK 来源绑定：``sdk_source_id``/``sdk_revision`` 只在构建顶层透传，
   切换源码目录后旧绑定与 Revision 失效；构建序列化要求已填写编译命令。
4. Gerrit 手动补丁：仅数字 Change/Patchset、仅编译入口被禁用、
   返回前的输入变更不写入陈旧查询结果；AOA 回放仅烧写流程可勾选。
"""

import json
from itertools import pairwise
from urllib.parse import urlsplit

from features.build.models import build_environment_policy
from tests.runtime_ui.harness import RuntimeUiHarness, expect


try:
    from playwright.sync_api import Error as PlaywrightError
except ModuleNotFoundError:  # pragma: no cover - Playwright runtime optional
    PlaywrightError = Exception


class RuntimeAutomationWizardBindingTests(RuntimeUiHarness):
    def mock_wizard_api(self, page, resolve_delay_ms=0):
        calls = []
        suites = [{'test_type': 'CTS', 'suite_version': '17_r1',
                   'tools_path': '/suite/cts-17', 'available': True}]
        state = {'aoa_selected': '', 'replay_checked': False}
        # 持久预检任务 stub：提交即完成，供轮询端点读取；旧的
        # /runs/preflight 同步 stub 原样保留作为兼容路由映射。
        preflight_task = {
            'task_id': 'pf-wizard-stub', 'status': 'completed',
            'receipt_id': 'pfr-wizard-stub',
            'result': {'ready': True, 'worker_id': 'ats-worker-controller',
                       'test_type': 'CTS', 'test_suite': '/suite/cts-17',
                       'devices': ['TESTSERIAL001'], 'flash_mode': 'skip',
                       'preflight_receipt_expires_at': '2030-01-01T00:00:00Z'},
        }

        def fulfill(route):
            request = route.request
            url = urlsplit(request.url)
            path = url.path
            body = request.post_data_json if request.post_data else None
            calls.append((request.method, path, body))
            data = {}
            if path.endswith('/api/automation/dashboard'):
                data = {'run_total': 0, 'run_by_status': {}, 'run_by_profile': {}}
            elif path.endswith('/api/automation/runs/preflight/tasks') and request.method == 'POST':
                data = preflight_task
            elif '/api/automation/runs/preflight/tasks/' in path:
                data = preflight_task if path.endswith('/preflight/tasks/pf-wizard-stub') else {}
            elif path.endswith('/api/automation/runs/preflight'):
                data = {'ready': True, 'worker_id': 'ats-worker-controller',
                        'test_type': 'CTS', 'test_suite': '/suite/cts-17',
                        'devices': ['TESTSERIAL001'], 'flash_mode': 'skip'}
            elif path.endswith('/api/automation/profiles'):
                data = {'items': []}
            elif path.endswith('/api/automation/runs'):
                data = {'id': 'run-wizard-stub'} if request.method == 'POST' else {
                    'items': [], 'has_more': False, 'next_cursor': ''}
            elif path.endswith('/api/automation/worker/status'):
                data = {'running': False, 'interval_seconds': 5, 'last_tick_seconds_ago': None}
            elif path.endswith('/api/automation/gerrit/patchset/resolve'):
                if resolve_delay_ms:
                    page.wait_for_timeout(resolve_delay_ms)
                change = str(body.get('change_url', '').rstrip('/').split('/')[-1] or '123456')
                data = {'project': 'rk3576_android16', 'branch': 'master',
                        'commit': 'a' * 40, 'change_id': change, 'patchset': '7',
                        'project_identity': {'projects': [{
                            'project': 'rk3576_android16', 'repo_path': 'device/rockchip/common',
                            'remote_verified': True,
                        }]}}
                if change == '333983':
                    candidates = [{'project': data['project'], 'repo_path': path, 'remote_verified': True}
                                  for path in ('device/rockchip/common', 'vendor/duplicate')]
                    if body.get('repo_path'):
                        data['project_identity'] = {'projects': [
                            row for row in candidates if row['repo_path'] == body['repo_path']
                        ]}
                    else:
                        data['project_identity'] = {'match_status': 'selection_required', 'candidates': candidates}
            elif path.endswith('/api/automation/ops/status'):
                data = {'advancement_paused': False, 'worker': {'running': True},
                        'open_alerts': 0, 'disk': {'available_gb': 10}}
            elif path.endswith('/api/automation/ops/events'):
                data = {'items': []}
            elif path.endswith('/api/automation/ops/disk'):
                data = {}
            elif path.endswith('/api/build/servers'):
                data = {'items': [{'id': 'srv-1', 'host': 'build.example',
                                   'username': 'builder', 'port': 22,
                                   'workspace_root': '/src',
                                   'auth': {'type': 'env_password'}}]}
            elif path.endswith('/api/build/templates'):
                template = {'id': 'tpl-1', 'name': '默认模板',
                            'environment_schema': {'BUILD_NUMBER': {'pattern': '[0-9]{6}'}}}
                data = {'items': [{**template, 'environment_policy': build_environment_policy(template)}]}
            elif path.endswith('/api/sdk/manage/sources'):
                data = {'sources': [{'provider': 'ssh_git', 'source_id': 'sdk-mainline',
                                     'repo_root': '/src/android16',
                                     'default_revision': 'android16-release',
                                     'ssh_host': 'build.example', 'ssh_username': 'builder',
                                     'ssh_port': 22}]}
            elif path.endswith('/api/build/discover/lunch-options'):
                data = {'items': ['rk3576-userdebug']}
            elif path.endswith('/api/test/suites/files'):
                data = {'items': [{'type': 'directory', 'name': '2026.12.10_10.00.00'},
                                  {'type': 'directory', 'name': '2026.12.09_22.00.00'},
                                  {'type': 'file', 'name': 'notes.txt'}]}
            elif path.endswith('/api/test/suites'):
                return route.fulfill(status=200, content_type='application/json',
                                     body=json.dumps({'suites': suites}))
            elif path.endswith('/api/devices/aoa/profiles'):
                data = {'profiles': [{'id': 'aoa-1', 'name': '默认恢复脚本', 'recovery_stages': ['firmware_wizard']}]}
            elif path.endswith('/api/automation/worker/tick'):
                data = None
            route.fulfill(status=200, content_type='application/json',
                          body=json.dumps({'success': True, 'data': data}))

        page.route('**/api/**', fulfill)
        page.route('**/api/cluster/status', lambda route: route.fulfill(
            status=200, content_type='application/json',
            body=json.dumps({'success': True, 'enabled': False,
                             'local_worker_id': 'ats-worker-controller'})))
        page.route('**/api/devices/list*', lambda route: route.fulfill(
            status=200, content_type='application/json',
            body='[{"id":"TESTSERIAL001","status":"device","locked":false}]'))
        page.route('**/api/config/client', lambda route: route.fulfill(
            status=200, content_type='application/json',
            body=json.dumps({'success': True, 'data': {'wifi': {'ssid': 'lab-net'}}})))
        return calls, state

    def open_create_wizard(self, page):
        page.goto(f'{self.base_url}/automation?tab=create', wait_until='domcontentloaded')
        page.wait_for_function(
            "document.documentElement.dataset.initialDataState === 'settled'")
        # settled 只代表首批数据加载完成；向导依赖的 chunk 函数与控件
        # 必须实际就绪，否则 evaluate 会间歇性命中未完成的 bootstrap。
        page.wait_for_function(
            "typeof qs === 'function' && typeof collectTestPlan === 'function'"
            " && typeof renderSdkSourceOptions === 'function'"
            " && typeof syncAoaReplayState === 'function'"
            " && document.getElementById('build-sdk-source') !== null"
            " && document.getElementById('automation-aoa-replay') !== null")
        expect(page.locator('#workflow-pane-create')).to_be_visible()

    # ---- 1. 测试模式序列化 -------------------------------------------------

    def collect_plan_with(self, page, **fields):
        script = """
            overrides => {
                for (const [id, value] of Object.entries(overrides.inputs || {})) {
                    qs(id).value = value;
                }
                for (const [id, value] of Object.entries(overrides.checks || {})) {
                    qs(id).checked = value;
                }
                return collectTestPlan();
            }
        """
        return page.evaluate(script, fields)

    def test_retry_mode_prunes_hidden_scope_and_inherited_same_kind_values(self):
        page = self.new_page()
        self.mock_wizard_api(page)
        try:
            self.open_create_wizard(page)
            # Use a historical template, not an arbitrary JSON editing surface.
            page.evaluate("""() => {
                const profile = {id: 'legacy-scope', test_plan: {
                    test_module: 'CtsCamera', modules: ['CtsMedia'], keep: true,
                    retry_dir: '2026.12.09_22.00.00'
                }};
                atsProfiles.push(profile);
                qs('automation-profile').append(new Option('Legacy scope', profile.id));
                qs('automation-profile').value = profile.id;
            }""")
            # Retry：隐藏的模块输入与模板同类值都必须裁剪，Worker/套件固化。
            plan = self.collect_plan_with(page, inputs={
                'automation-test-mode': 'retry',
                'automation-retry-dir': '2026.12.10_10.00.00',
                'automation-retry-source': json.dumps(
                    {'worker_id': 'worker-9', 'suite_path': '/suite/cts-16'}),
                'automation-test-suite': '/suite/cts-17',
            })
            self.assertEqual(plan['retry_dir'], '2026.12.10_10.00.00')
            self.assertEqual(plan['test_suite'], '/suite/cts-16')
            self.assertEqual(plan['worker_id'], 'worker-9')
            for key in ('test_module', 'test_case', 'modules', 'test_mode'):
                self.assertNotIn(key, plan)
            self.assertEqual(plan['keep'], True)
            # normal：模板里的 retry_dir 不生效，模块输入保留。
            plan = self.collect_plan_with(page, inputs={
                'automation-test-mode': 'normal',
                'automation-test-module': 'CtsCamera',
                'automation-test-case': 'com.android.CameraTest#testCapture',
                'automation-retry-source': '',
            })
            self.assertNotIn('retry_dir', plan)
            self.assertNotIn('test_mode', plan)
            self.assertEqual(plan['test_module'], 'CtsCamera')
            self.assertEqual(plan['test_case'], 'com.android.CameraTest#testCapture')
            # skip：任何测试范围与 Retry 目录都不携带。
            plan = self.collect_plan_with(page, inputs={
                'automation-test-mode': 'skip',
                'automation-aoa-profile': 'aoa-1',
                'automation-aoa-wait': '0',
            })
            self.assertEqual(plan['test_mode'], 'skip')
            for key in ('retry_dir', 'test_module', 'test_case', 'modules'):
                self.assertNotIn(key, plan)
            # 沿用模板：历史 retry_dir 优先，模块输入被隐藏并裁剪。
            plan = self.collect_plan_with(page, inputs={
                'automation-test-mode': '',
                'automation-retry-dir': '2026.12.09_22.00.00',
                'automation-retry-source': json.dumps(
                    {'worker_id': 'ats-worker-controller', 'suite_path': '/suite/cts-17'}),
            })
            self.assertEqual(plan['retry_dir'], '2026.12.09_22.00.00')
            self.assertNotIn('test_module', plan)
            self.assertEqual(plan['worker_id'], 'ats-worker-controller')
            self.assertEqual(plan['test_suite'], '/suite/cts-17')
            page.evaluate("selectedProfile().test_plan.test_mode = 'skip'")
            plan = self.collect_plan_with(page, inputs={'automation-test-mode': '', 'automation-aoa-profile': 'aoa-1'})
            self.assertEqual(page.evaluate('effectiveAutomationTestMode()'), 'skip')
            self.assertEqual(plan['test_mode'], 'skip')
            self.assertNotIn('retry_dir', plan)
        finally:
            page.close()

    def test_firmware_review_has_one_artifact_field_for_each_mode(self):
        page = self.new_page()
        self.mock_wizard_api(page)
        try:
            self.open_create_wizard(page)
            for mode, artifact in (
                ('build', '完整 update.img（编译后自动选取唯一产物）'),
                ('firmware', '/firmware/update.img'),
                ('skip', '不烧写'),
            ):
                page.evaluate("""mode => {
                    qs('automation-flash-mode').value = mode;
                    qs('automation-artifact').value = '/firmware/update.img';
                    qs('automation-firmware-source').value = 'direct';
                    const original = collectTestPlan;
                    collectTestPlan = () => ({
                        flash: {mode}, device_selector: {}, retry_policy: {},
                        build: mode === 'build' ? {parameters: {}} : undefined,
                        test_mode: 'skip'
                    });
                    try { renderTaskReview(); } finally { collectTestPlan = original; }
                }""", mode)
                review = page.locator('#task-review [data-review-group="run"]')
                expect(review.locator('dt').filter(has_text='烧写产物')).to_have_count(1)
                expect(review.locator('dt').filter(has_text='镜像类型')).to_have_count(0)
                expect(review.locator('div').filter(
                    has=page.locator('dt', has_text='烧写产物')).locator('dd')).to_have_text(artifact)
                if mode != 'skip':
                    expect(review).to_contain_text('SHA-256')
                    expect(review).to_contain_text('烧写后校验')
                else:
                    expect(review).not_to_contain_text('烧写后校验')
        finally:
            page.close()

    def test_preflight_stage_panel_uses_server_snapshot(self):
        page = self.new_page()
        self.mock_wizard_api(page)
        try:
            self.open_create_wizard(page)
            # 预检面板位于确认与启动步骤；progressbar 是无障碍角色，只有
            # 所在步骤面板实际显示后才会进入无障碍树（display:none 的
            # 子树会被辅助技术忽略），因此先按真实流程前进到该步骤。
            page.locator('#automation-flash-mode').select_option('skip')
            for _ in range(3):
                page.locator('#task-wizard-next').click()
            expect(page.locator('#automation-preflight')).to_be_visible()
            page.evaluate("""() => {
                renderPreflightResult(null, 'loading');
                renderPreflightTask({
                    task_id: 'pf-test', status: 'running', progress: 25,
                    elapsed_seconds: 18,
                    stages: [
                        {id: 'validation', label: '任务参数及权限', state: 'passed', elapsed_seconds: 1},
                        {id: 'patch', label: 'Gerrit 补丁兼容性', state: 'running', elapsed_seconds: 17},
                        {id: 'receipt', label: '生成可信预检回执', state: 'waiting', elapsed_seconds: null}
                    ]
                });
            }""")
            panel = page.locator('#automation-preflight')
            expect(panel.locator('[data-preflight-metrics]')).to_have_text('耗时 18 秒 · 25%')
            expect(panel.get_by_role('progressbar')).to_have_attribute('aria-valuenow', '25')
            expect(panel.locator('[data-task-stage="patch"]')).to_contain_text('检查中')
            expect(panel.locator('[data-task-stage="receipt"]')).to_contain_text('等待')
            expect(panel.locator('[data-preflight-body]')).to_contain_text('Gerrit 补丁兼容性')
            page.evaluate("renderPreflightResult(null, 'stale')")
            expect(panel.locator('[data-preflight-progress]')).to_be_hidden()
        finally:
            page.close()

    def test_launch_reuses_successful_preflight_or_refreshes_expired_receipt(self):
        for scenario in ('fresh', 'reuse', 'expired', 'expired_during_confirmation'):
            with self.subTest(scenario=scenario):
                page = self.new_page()
                calls, _ = self.mock_wizard_api(page)
                try:
                    self.open_create_wizard(page)
                    page.evaluate("""scenario => {
                        qs('automation-flash-mode').value = 'skip';
                        qs('automation-test-mode').value = 'normal';
                        qs('automation-test-module').value = 'CtsCameraTestCases';
                        atsWizardStep = ATS_WIZARD_STEP.EXECUTE;
                        window.showConfirmDialog = async (title, summary) => {
                            window.launchConfirmation = {title, summary};
                            if (scenario === 'expired_during_confirmation') {
                                lastPreflightData.preflight_receipt_expires_at = '2000-01-01T00:00:00Z';
                            }
                            return true;
                        };
                    }""", scenario)
                    if scenario != 'fresh':
                        page.evaluate('runPreflight()')
                        expect(page.locator('#automation-preflight [data-preflight-status]')).to_have_text('预检通过')
                    if scenario == 'expired':
                        page.evaluate("lastPreflightData.preflight_receipt_expires_at = '2000-01-01T00:00:00Z'")
                    page.evaluate('createRun()')
                    summary = page.evaluate('window.launchConfirmation.summary')
                    self.assertEqual(summary['confirmLabel'], '启动流水线')
                    fields = {field['label']: field['value']
                              for section in summary['sections'] for field in section['fields']}
                    self.assertEqual(fields['测试套件'], '/suite/cts-17')
                    self.assertEqual(fields['Worker'], 'ats-worker-controller')
                    self.assertEqual(fields['烧写策略'], '跳过固件烧写')
                    self.assertEqual(summary['risks'], [])
                    submissions = [body for method, path, body in calls
                                   if method == 'POST' and path.endswith('/api/automation/runs/preflight/tasks')]
                    launches = [body for method, path, body in calls
                                if method == 'POST' and path.endswith('/api/automation/runs')]
                    self.assertEqual(len(submissions), 2 if scenario == 'expired' else 1)
                    if scenario == 'expired_during_confirmation':
                        self.assertEqual(launches, [])
                        self.assertTrue(page.evaluate('lastPreflightData === null'))
                    else:
                        self.assertEqual(len(launches), 1)
                        self.assertEqual(launches[0]['preflight_receipt_id'], 'pfr-wizard-stub')
                        self.assertEqual(launches[0]['test_plan'], submissions[-1]['test_plan'])
                        self.assertEqual(launches[0]['devices'], submissions[-1]['devices'])
                finally:
                    page.close()

    def test_standalone_structured_confirmation_cancel_and_reopen(self):
        page = self.new_page()
        self.mock_wizard_api(page)
        try:
            self.open_create_wizard(page)
            page.evaluate("""() => {
                window.confirmResult = GmsDialogs.confirm('独立确认', {
                    confirmLabel: '执行操作',
                    sections: [{fields: [{label: '路径', value: '/path/'.repeat(50), fullWidth: true}]}],
                    risks: ['操作风险'],
                });
            }""")
            dialog = page.locator('.tech-dialog--confirm')
            expect(dialog).to_be_visible()
            expect(dialog.locator('.ui-confirm-risk')).to_contain_text('操作风险')
            expect(dialog.locator('button[type=submit]')).to_have_text('执行操作')
            dialog.locator('[data-cancel]').click()
            self.assertFalse(page.evaluate('window.confirmResult'))
            expect(dialog).to_have_count(0)
            page.evaluate("""() => {
                window.confirmResult = GmsDialogs.confirm('普通确认', '普通文本');
            }""")
            expect(dialog.locator('.tech-danger-message')).to_have_text('普通文本')
            expect(dialog.locator('button[type=submit]')).to_have_text('确定')
            dialog.locator('button[type=submit]').click()
            self.assertTrue(page.evaluate('window.confirmResult'))
            expect(dialog).to_have_count(0)
        finally:
            page.close()

    def test_late_preflight_failure_cannot_replace_new_success(self):
        page = self.new_page()
        self.mock_wizard_api(page)
        try:
            self.open_create_wizard(page)
            result = page.evaluate("""async () => {
                const original = api;
                let rejectOld;
                const started = new Promise(resolve => {
                    api = (path, options) => {
                        if (path.endsWith('/runs/preflight/tasks/pf-current')) {
                            return Promise.resolve({task_id: 'pf-current', status: 'completed',
                                result: {ready: true, worker_id: 'current'}});
                        }
                        if (!path.endsWith('/runs/preflight/tasks') || options?.method !== 'POST') {
                            return original(path, options);
                        }
                        if (rejectOld) return Promise.resolve({task_id: 'pf-current', status: 'completed'});
                        return new Promise((_, reject) => { rejectOld = reject; resolve(); });
                    };
                });
                try {
                    const old = runPreflight().catch(error => error.name);
                    await Promise.race([started, old.then(error => { throw new Error(error); })]);
                    await runPreflight();
                    rejectOld(new Error('stale rejection'));
                    return [await old, lastPreflightData?.worker_id];
                } finally {
                    api = original;
                }
            }""")
            self.assertEqual(result, ['AbortError', 'current'])
            expect(page.locator('#automation-preflight [data-preflight-status]')).to_have_text('预检通过')
        finally:
            page.close()

    # ---- 2. 历史报告选择 ---------------------------------------------------

    def test_retry_report_browser_persists_worker_and_suite(self):
        page = self.new_page()
        self.mock_wizard_api(page)
        try:
            self.open_create_wizard(page)
            page.locator("#task-wizard-next").click()
            page.locator("#task-wizard-next").click()
            page.locator('#automation-test-module').fill('CtsCamera')
            page.locator('#automation-test-case').fill('com.android.CameraTest#testCapture')
            # Standalone ATS fixture exercises the shared shell callback contract.
            page.evaluate("""() => {
                window.browseSuiteRetryReport = async options => {
                    window.retryPickerScope = [options.workerId, options.suitePath, options.local];
                    options.onSelect('2026.12.10_10.00.00');
                };
            }""")
            page.locator('[data-click="browseRetryReports"]').first.click()
            expect(page.locator('#automation-retry-dir')).to_have_value('2026.12.10_10.00.00')
            self.assertEqual(page.evaluate("window.retryPickerScope"),
                             ['ats-worker-controller', '/suite/cts-17', True])
            expect(page.locator('#automation-retry-dir')).to_be_editable()
            self.assertEqual(
                page.evaluate("qs('automation-retry-dir').value"), '2026.12.10_10.00.00')
            stored = page.evaluate("qs('automation-retry-source').value")
            self.assertEqual(json.loads(stored), {
                'worker_id': 'ats-worker-controller', 'suite_path': '/suite/cts-17'})
            expect(page.locator('#automation-test-module')).to_have_value('')
            expect(page.locator('#automation-test-case')).to_have_value('')
            expect(page.locator('#automation-test-module')).to_be_enabled()
            expect(page.locator('#automation-test-case')).to_be_enabled()
            plan = page.evaluate('collectTestPlan()')
            self.assertNotIn('test_module', plan)
            self.assertNotIn('test_case', plan)
            page.locator('#automation-test-module').fill('CtsCamera')
            expect(page.locator('#automation-retry-dir')).to_have_value('')
            expect(page.locator('#automation-test-case')).to_have_value('')
            page.locator('#automation-test-case').fill('com.android.CameraTest#testCapture')
            self.assertEqual(page.evaluate('collectTestPlan().test_case'), 'com.android.CameraTest#testCapture')
            self.assertIsNone(page.evaluate('collectTestPlan().retry_dir ?? null'))
        finally:
            page.close()

    # ---- 3. SDK 来源绑定 ---------------------------------------------------

    def prepare_build_selection(self, page, resolve_delay_ms=0):
        calls, state = self.mock_wizard_api(page, resolve_delay_ms)
        self.open_create_wizard(page)
        page.evaluate("""() => {
            qs('automation-flash-mode').value = 'build';
            handleFlashModeChange({invalidate: false});
            qs('build-server').value = 'srv-1';
            qs('build-template').value = 'tpl-1';
            // 编译命令是构建计划必填参数；空模板引导会清空页面默认值。
            qs('build-command').value = './build.sh -UCKApu -J 8';
            renderSdkSourceOptions({preferredId: 'sdk-mainline', reset: true});
            qs('build-lunch-target').replaceChildren(new Option('rk3576-userdebug', 'rk3576-userdebug'));
            qs('build-lunch-target').value = 'rk3576-userdebug';
            lunchOptionsContext = buildSelectionContext('srv-1', '/src/android16');
            renderSdkSourceOptions();
            syncBuildSectionState();
            setTaskWizardStep(1);
        }""")
        return calls, state

    def test_lunch_scan_uses_existing_button_and_keeps_only_error_diagnostics(self):
        page = self.new_page()
        held = []
        try:
            self.prepare_build_selection(page)
            button = page.locator('#build-lunch-refresh')
            status = page.locator('#build-lunch-status')
            expect(button).to_be_enabled()
            page.route('**/api/build/discover/lunch-options', lambda route: held.append(route))
            for success in (True, False):
                button.click()
                expect(button).to_have_text('扫描中')
                expect(button).to_be_disabled()
                expect(button).to_have_attribute('aria-busy', 'true')
                expect(status).to_be_hidden()
                for _ in range(50):
                    if held:
                        break
                    page.wait_for_timeout(50)
                self.assertTrue(held, 'Lunch discovery request was not dispatched')
                route = held.pop()
                if success:
                    route.fulfill(json={'success': True, 'data': {'items': ['rk3576-userdebug']}})
                else:
                    route.fulfill(status=400, json={'success': False, 'error': '测试扫描失败'})
                expect(button).to_have_text('重新扫描')
                expect(button).to_be_enabled()
                if success:
                    expect(status).to_be_hidden()
                    expect(page.locator('#build-lunch-target')).to_have_value('rk3576-userdebug')
                else:
                    expect(status).to_be_visible()
                    expect(status).to_have_class('field-status error')
        finally:
            for route in held:
                try:
                    route.abort()
                except PlaywrightError:
                    pass
            page.close()

    def test_sdk_binding_flows_top_level_and_resets_on_workspace_switch(self):
        page = self.new_page()
        self.prepare_build_selection(page)
        try:
            select = page.locator('#build-sdk-source')
            expect(select).to_contain_text('sdk-mainline')
            select.select_option('sdk-mainline')
            # 切换 SDK 来源后产品会自动重读 Lunch Target；序列化要求读取
            # 上下文与当前选择一致，等待自动读取落地后再收集。
            page.wait_for_function(
                "lunchOptionsContext === buildSelectionContext('srv-1', selectedBuildWorkspace())")
            self.assertEqual(
                page.evaluate("selectedBuildRevision()"), 'android16-release')
            plan = self.collect_plan_with(page, inputs={'automation-test-mode': 'normal'})
            build = plan['build']
            self.assertEqual(build['sdk_source_id'], 'sdk-mainline')
            self.assertEqual(build['sdk_revision'], 'android16-release')
            self.assertNotIn('sdk_revision', build['parameters'])
            self.assertNotIn('gerrit_patch', build)
            # 切换到历史兼容目录：旧来源、Revision 和补丁绑定均失效。
            page.evaluate("""() => {
                discoveredBuildWorkspaces = ['/src/other'];
                renderSdkSourceOptions();
            }""")
            select.select_option('legacy:/src/other')
            self.assertEqual(page.evaluate("selectedBuildSourceId()"), '')
            self.assertEqual(page.evaluate("selectedBuildRevision()"), '')
            self.assertEqual(page.evaluate("selectedBuildWorkspace()"), '/src/other')
            expect(page.locator('#gerrit-patch-section')).to_be_hidden()
        finally:
            page.close()

    # ---- 4. Gerrit 手动补丁与仅编译入口 ------------------------------------

    def test_gerrit_patch_requires_resolved_link_blocks_compile_only_and_pins_patchset(self):
        page = self.new_page()
        calls, _state = self.prepare_build_selection(page)
        try:
            page.evaluate("qs('build-sdk-source').value = 'sdk-mainline'; syncBuildSourceBindings()")
            expect(page.locator('#gerrit-patch-section')).to_be_visible()
            page.locator('#build-gerrit-enabled').check()
            expect(page.locator('#gerrit-patch-fields')).to_be_visible()
            # 未解析链接时序列化必须失败，数字身份不再由用户输入。
            page.locator('#build-gerrit-url').fill('https://gerrit.example/c/rk3576_android16/+/123456')
            expect(page.locator('#build-gerrit-change')).to_be_hidden()
            expect(page.locator('#build-gerrit-patchset')).to_be_hidden()
            with self.assertRaises(PlaywrightError):
                self.collect_plan_with(page, inputs={'automation-test-mode': 'normal'})
            # 补丁开启时「仅编译（调试）」入口被禁用且不发出构建请求。
            expect(page.locator('[data-click="compileAndJump"]')).to_be_disabled()
            posts = [item for item in calls if item[0] == 'POST'
                     and item[1].endswith('/api/build/jobs')]
            self.assertEqual(posts, [])
            # 离开链接输入框时自动解析，并固定返回的补丁集身份。
            page.locator('#build-gerrit-url').blur()
            expect(page.locator('#build-gerrit-patch-info')).to_contain_text('rk3576_android16')
            expect(page.locator('#build-gerrit-patch-info')).to_contain_text('master')
            expect(page.locator('#build-gerrit-patch-info')).to_contain_text('device/rockchip/common')
            expect(page.locator('#build-gerrit-patch-info')).to_contain_text('Remote 已校验')
            expect(page.locator('#build-gerrit-keep')).to_be_visible()
            expect(page.locator('#build-gerrit-keep')).to_be_checked()
            plan = self.collect_plan_with(page, inputs={'automation-test-mode': 'normal'})
            self.assertEqual(plan['build']['gerrit_patch'],
                             {'change_id': '123456', 'patchset': '7'})
            self.assertTrue(plan['build']['gerrit_keep_patch'])
            # 取消勾选后改为编译完成后自动移除，并触发预检失效。
            before_sig = page.evaluate('runFormSignature()')
            page.locator('#build-gerrit-keep').uncheck()
            expect(page.locator('#build-gerrit-keep')).not_to_be_checked()
            after_sig = page.evaluate('runFormSignature()')
            self.assertNotEqual(before_sig, after_sig)
            plan = self.collect_plan_with(page, inputs={'automation-test-mode': 'normal'})
            self.assertFalse(plan['build']['gerrit_keep_patch'])
            # 关闭开关：字段清空、补丁不再携带、保留选项重置、仅编译恢复可用。
            page.locator('#build-gerrit-enabled').uncheck()
            expect(page.locator('#gerrit-patch-fields')).to_be_hidden()
            expect(page.locator('#build-gerrit-keep')).to_be_checked()
            self.assertEqual(
                page.evaluate("qs('build-gerrit-change').value"), '')
            plan = self.collect_plan_with(page, inputs={'automation-test-mode': 'normal'})
            self.assertNotIn('gerrit_patch', plan['build'])
            expect(page.locator('[data-click="compileAndJump"]')).to_be_enabled()
            resolve_calls = [item for item in calls
                             if item[1].endswith('/gerrit/patchset/resolve')]
            self.assertEqual(len(resolve_calls), 1)
            self.assertEqual(resolve_calls[0][2], {
                'change_url': 'https://gerrit.example/c/rk3576_android16/+/123456',
                'discover_candidates': True,
                'build': {'server_id': 'srv-1', 'sdk_source_id': 'sdk-mainline',
                          'parameters': {'workspace': '/src/android16'}},
            })
        finally:
            page.close()

    def test_gerrit_candidate_requires_selection_and_persists_path(self):
        page = self.new_page()
        calls, _state = self.prepare_build_selection(page)
        try:
            page.evaluate("qs('build-sdk-source').value = 'sdk-mainline'; syncBuildSourceBindings()")
            page.locator('#build-gerrit-enabled').check()
            link = page.locator('#build-gerrit-url')
            link.fill('https://gerrit.example/c/rk3576_android16/+/333983')
            link.blur()
            select = page.locator('[data-patch-candidate]')
            expect(select).to_be_visible()
            with self.assertRaises(PlaywrightError):
                self.collect_plan_with(page)
            select.select_option('vendor/duplicate')
            expect(page.locator('#build-gerrit-patch-info')).to_contain_text('已匹配')
            patch = self.collect_plan_with(page)['build']['gerrit_patch']
            self.assertEqual(patch, {'change_id': '333983', 'patchset': '7', 'repo_path': 'vendor/duplicate'})
            page.evaluate('patch => resetBuildGerritRows([patch])', patch)
            self.assertEqual(self.collect_plan_with(page)['build']['gerrit_patch'], patch)
            selected = [item[2] for item in calls if item[1].endswith('/gerrit/patchset/resolve')]
            self.assertEqual(selected[-1]['repo_path'], 'vendor/duplicate')
            page.locator('#build-gerrit-url').fill('https://gerrit.example/c/rk3576_android16/+/123456')
            page.locator('#build-gerrit-url').blur()
            expect(page.locator('#build-gerrit-patch-info')).to_contain_text('已匹配')
            self.assertNotIn('repo_path', self.collect_plan_with(page)['build']['gerrit_patch'])
        finally:
            page.close()

    def test_gerrit_multiple_links_preserve_order_and_reject_duplicates(self):
        page = self.new_page()
        self.prepare_build_selection(page)
        try:
            page.evaluate("qs('build-sdk-source').value = 'sdk-mainline'; syncBuildSourceBindings()")
            page.locator('#build-gerrit-enabled').check()
            rows = page.locator('[data-gerrit-row]')
            first = rows.nth(0).locator('[data-patch-url]')
            first.fill('https://gerrit.example/c/rk3576_android16/+/123456')
            first.blur()
            expect(rows.nth(0).locator('[data-patch-status]')).to_contain_text('Patchset 7')
            page.locator('[data-click="addBuildGerritPatch"]:visible').click()
            expect(rows).to_have_count(2)
            with self.assertRaises(PlaywrightError):
                self.collect_plan_with(page, inputs={'automation-test-mode': 'normal'})
            second = rows.nth(1).locator('[data-patch-url]')
            second.fill('https://gerrit.example/c/rk3576_android16/+/123457')
            second.blur()
            expect(rows.nth(1).locator('[data-patch-status]')).to_contain_text('Patchset 7')
            expected = [{'change_id': '123456', 'patchset': '7'}, {'change_id': '123457', 'patchset': '7'}]
            self.assertEqual(self.collect_plan_with(page)['build']['gerrit_patch'], expected)
            rows.nth(1).get_by_role('button', name='上移补丁').click()
            self.assertEqual(self.collect_plan_with(page)['build']['gerrit_patch'], expected[::-1])
            rows.nth(1).locator('[data-patch-url]').fill('https://gerrit.example/c/rk3576_android16/+/123457')
            rows.nth(1).locator('[data-patch-url]').blur()
            expect(rows.nth(1).locator('[data-patch-status]')).to_contain_text('Patchset 7')
            with self.assertRaises(PlaywrightError):
                self.collect_plan_with(page)
            rows.nth(1).get_by_role('button', name='移除补丁').click()
            expect(rows).to_have_count(1)
            self.assertEqual(self.collect_plan_with(page)['build']['gerrit_patch'], expected[1])
            page.locator('#build-gerrit-enabled').uncheck()
            expect(rows).to_have_count(1)
            self.assertNotIn('gerrit_patch', self.collect_plan_with(page)['build'])
        finally:
            page.close()

    def test_gerrit_resolve_discards_stale_results_after_input_changes(self):
        page = self.new_page()
        _calls, _state = self.prepare_build_selection(page, resolve_delay_ms=250)
        try:
            page.evaluate("qs('build-sdk-source').value = 'sdk-mainline'; syncBuildSourceBindings()")
            page.locator('#build-gerrit-enabled').check()
            page.evaluate("""() => {
                qs('build-gerrit-url').value = 'https://gerrit.example/c/rk3576_android16/+/111';
                resolveGerritPatchset();
            }""")
            page.evaluate("""() => {
                qs('build-gerrit-url').value = 'https://gerrit.example/c/rk3576_android16/+/222';
                onBuildGerritLinkInput();
            }""")
            # 响应到达时输入已变化：陈旧的 project/branch/commit 不得写入。
            page.wait_for_timeout(700)
            info = page.locator('#build-gerrit-patch-info')
            expect(info).not_to_contain_text('rk3576_android16')
            self.assertEqual(
                page.evaluate("qs('build-gerrit-patch-info').classList.contains('ready')"),
                False)
        finally:
            page.close()

    # ---- 5. AOA 回放 -------------------------------------------------------

    def test_device_step_aoa_uses_full_card_width_in_all_profile_states(self):
        page = self.new_page()
        self.mock_wizard_api(page)
        try:
            page.set_viewport_size({'width': 1792, 'height': 856})
            self.open_create_wizard(page)
            dialog = page.locator('#workflow-pane-create')
            links = dialog.locator('.task-section-links')
            expect(links).to_be_visible()
            page.locator('#task-wizard-next').click()
            expect(dialog.locator('.task-wizard')).to_have_attribute('data-wizard-step', '2')
            expect(links).to_be_hidden()
            expect(links.locator('[data-a0="automation-worker"], [data-a0="automation-aoa-profile"]')).to_have_count(0)
            aoa = dialog.locator('#automation-aoa-profile')
            wait = dialog.locator('#automation-aoa-wait')
            ssid = dialog.locator('#automation-wifi-ssid')
            # 9b015f69f：Wi-Fi SSID 默认可见但禁用，勾选后启用。
            expect(ssid).to_be_visible()
            expect(ssid).to_be_disabled()
            dialog.locator('#automation-wifi-enabled').check()
            worker = dialog.locator('#automation-worker')
            left_panel = dialog.locator('.device-execution-column')
            environment_card = left_panel.get_by_role('region', name='测试前设备环境（可选）')
            expect(environment_card.locator('#automation-wifi-ssid')).to_have_count(1)
            expect(environment_card.get_by_text('Wi-Fi 连接重试（可选）', exact=True)).to_have_count(0)
            right_panel = aoa.locator('xpath=ancestor::section[1]')
            expect(left_panel.locator('#automation-wifi-ssid')).to_have_count(1)
            expect(left_panel.locator('#automation-wifi-enabled')).to_have_count(1)
            expect(left_panel.locator('[data-click="useDefaultWorkflowWifi"]')).to_have_count(1)
            expect(left_panel.locator('[data-stage-retry-options="device"]')).to_have_count(1)
            expect(right_panel.locator('#automation-wifi-enabled')).to_have_count(0)
            expect(right_panel.locator('#automation-wifi-ssid')).to_have_count(0)
            expect(aoa.locator('option[value=""]')).to_have_count(0)
            expect(aoa.locator('option[value="off"]')).to_have_text('不执行 AOA')
            for value, waiting in [('off', False), ('aoa-1', True), ('off', False)]:
                aoa.select_option(value)
                if waiting:
                    expect(wait).to_be_visible()
                    expect(wait).to_be_enabled()
                else:
                    # AOA 等待字段与 SSID 同规范：保持可见布局，仅禁用。
                    expect(wait).to_be_visible()
                    expect(wait).to_be_disabled()
                box, row = aoa.bounding_box(), wait.bounding_box()
                self.assertAlmostEqual(box['x'], row['x'], delta=1)
                self.assertAlmostEqual(box['width'], row['width'], delta=1)
                wifi_box, worker_box = ssid.bounding_box(), worker.bounding_box()
                self.assertAlmostEqual(wifi_box['x'], worker_box['x'], delta=1)
                self.assertAlmostEqual(wifi_box['width'], worker_box['width'], delta=1)
                self.assertLess(wifi_box['x'], box['x'])
            for viewport in (1280, 960):
                page.set_viewport_size({'width': viewport, 'height': 856})
                expect(ssid).to_be_visible()
                expect(aoa).to_be_visible()
                expect(left_panel.locator('[data-stage-retry-options="device"]')).to_have_count(1)
                edges = page.evaluate("""() => {
                    const left = document.querySelector('.device-execution-column').getBoundingClientRect();
                    const right = qs('automation-aoa-profile').closest('.panel').getBoundingClientRect();
                    const wifi = qs('automation-wifi-ssid').getBoundingClientRect();
                    const rules = document.querySelector('.device-selector-panel').getBoundingClientRect();
                    return {left: left.left, right: left.right, wifiLeft: wifi.left,
                            wifiRight: wifi.right, prepBottom: right.bottom,
                            rulesTop: rules.top};
                }""")
                self.assertGreaterEqual(edges['wifiLeft'], edges['left'])
                self.assertLessEqual(edges['wifiRight'], edges['right'] + 1)
                self.assertGreaterEqual(edges['rulesTop'] + 1, edges['prepBottom'])
            page.locator('#task-wizard-back').click()
            expect(links).to_be_visible()
            expect(links.get_by_text('准备方式')).to_be_visible()
        finally:
            page.close()

    def test_saved_aoa_is_explicit_and_off_never_inherits_hidden_replay(self):
        page = self.new_page()
        self.mock_wizard_api(page)
        try:
            self.open_create_wizard(page)
            expect(page.locator('#automation-aoa-profile option[value="aoa-1"]')).to_have_count(1)
            page.evaluate("""() => {
                qs('automation-flash-mode').value = 'firmware';
                const profile = {id: 'saved-aoa', test_plan: {aoa: {
                    mode: 'user_build_recovery', profile: 'aoa-1',
                    wait_adb_seconds: 25, run_when_adb_online: true,
                    commands: ['stale snapshot']
                }}};
                atsProfiles.push(profile);
                qs('automation-profile').append(new Option('Saved AOA', profile.id));
                qs('automation-profile').value = profile.id;
                applySelectedProfile();
            }""")
            aoa = page.locator('#automation-aoa-profile')
            expect(aoa).to_have_value('aoa-1')
            expect(page.locator('#automation-aoa-wait')).to_have_value('25')
            expect(page.locator('#automation-aoa-replay')).to_have_value('always')
            plan = page.evaluate('collectTestPlan()')
            self.assertEqual(plan['aoa'], {
                'mode': 'user_build_recovery', 'profile': 'aoa-1',
                'wait_adb_seconds': 25, 'run_when_adb_online': True,
            })
            page.evaluate("qs('automation-aoa-profile').value = 'off'; onAoaProfileChange()")
            self.assertEqual(page.evaluate("collectTestPlan().aoa"), {'mode': 'off'})
            page.evaluate("""() => {
                selectedProfile().test_plan.aoa.profile = 'missing-profile';
                applySelectedProfile();
            }""")
            expect(aoa).to_have_value('missing-profile')
            # Playwright 的 disabled 语义只针对可聚焦控件；<option> 的
            # 禁用态以 HTML disabled 属性 + IDL 布尔值双重严格校验。
            missing_option = aoa.locator('option:checked')
            expect(missing_option).to_have_attribute('disabled', '')
            self.assertTrue(page.evaluate(
                "document.querySelector('#automation-aoa-profile option:checked').disabled"))
            with self.assertRaisesRegex(PlaywrightError, 'AOA 配置不可用'):
                page.evaluate('collectTestPlan()')
            page.evaluate("qs('automation-aoa-profile').value = 'off'; onAoaProfileChange()")
            self.assertEqual(page.evaluate("collectTestPlan().aoa"), {'mode': 'off'})
        finally:
            page.close()

    def test_aoa_replay_only_serializes_for_flashing_with_valid_profile(self):
        page = self.new_page()
        self.mock_wizard_api(page)
        try:
            self.open_create_wizard(page)
            expect(page.locator('#automation-aoa-profile option[value="aoa-1"]')).to_have_count(1)
            # 固件准备完成后，独立设备步骤配置 AOA。
            page.locator('#automation-flash-mode').select_option('firmware')
            page.locator('#automation-artifact').fill('/firmware/update.img')
            page.locator('#task-wizard-next').click()
            page.locator('#automation-aoa-profile').select_option('aoa-1')
            expect(page.locator('#automation-aoa-replay-field')).to_be_enabled()
            page.locator('#automation-aoa-replay').select_option('always')
            plan = self.collect_plan_with(page, inputs={'automation-test-mode': 'skip'})
            self.assertEqual(plan['aoa'], {
                'mode': 'user_build_recovery', 'profile': 'aoa-1',
                'run_when_adb_online': True})
            # 返回固件步骤切换为仅测试，强制回放被禁用并清空。
            page.locator('#task-wizard-back').click()
            page.locator('#automation-flash-mode').select_option('skip')
            page.locator('#task-wizard-next').click()
            expect(page.locator('#automation-aoa-replay')).to_be_disabled()
            self.assertEqual(
                page.evaluate("qs('automation-aoa-replay').value"), 'auto')
            plan = self.collect_plan_with(page, inputs={'automation-test-mode': ''})
            self.assertNotIn('run_when_adb_online', plan.get('aoa') or {})
        finally:
            page.close()

    def test_gsi_recovery_is_configured_on_device_step_independently(self):
        page = self.new_page()
        self.mock_wizard_api(page)
        profiles = [
            {'id': 'aoa-1', 'name': '完整固件恢复脚本', 'recovery_stages': ['firmware_wizard']},
            {'id': 'aoa-gsi', 'name': 'GSI 恢复脚本', 'recovery_stages': ['gsi_launcher']},
            {'id': 'draft', 'name': '未验证 GSI 草稿', 'recovery_stages': []},
        ]
        page.route('**/api/devices/aoa/profiles', lambda route: route.fulfill(
            json={'success': True, 'data': {'profiles': profiles}}))
        try:
            page.set_viewport_size({'width': 1792, 'height': 856})
            self.open_create_wizard(page)
            page.locator('#automation-flash-mode').select_option('firmware')
            page.locator('#automation-artifact').fill('/firmware/update.img')
            source = page.locator('#automation-firmware-source').bounding_box()
            artifact = page.locator('#automation-artifact').bounding_box()
            self.assertAlmostEqual(source['y'], artifact['y'], delta=1)
            self.assertLess(source['x'] + source['width'], artifact['x'])
            expect(page.locator('#automation-partition-section')).to_be_hidden()
            expect(page.locator('#automation-gsi-recovery-profile')).to_be_hidden()
            page.locator('#task-wizard-next').click()
            expect(page.locator('.task-wizard')).to_have_attribute('data-wizard-step', '2')
            expect(page.locator('#automation-partition-section')).to_be_visible()
            page.locator('#automation-gsi-preset').select_option('cts_on_gsi')
            page.locator('#automation-gsi-system').fill('/firmware/system.img')
            expect(page.locator('#automation-gsi-gki')).to_be_hidden()
            expect(page.locator('#automation-gsi-aoa-warning')).to_be_visible()
            expect(page.locator('#automation-gsi-recovery-profile')).to_be_visible()
            expect(page.locator('#automation-gsi-recovery-profile option[value=""]')).to_have_count(1)
            expect(page.locator('#automation-gsi-recovery-profile option[value=""]')).to_have_text('不执行 AOA（仅检测 ADB）')
            expect(page.locator('#automation-gsi-recovery-profile option[value="aoa-1"]')).to_have_count(0)
            expect(page.locator('#automation-gsi-recovery-profile option[value="draft"]')).to_have_count(0)
            page.locator('#automation-gsi-recovery-profile').select_option('aoa-gsi')
            expect(page.locator('#automation-shard-count')).to_be_visible()
            page.locator('#task-wizard-next').click()
            expect(page.locator('.task-wizard')).to_have_attribute('data-wizard-step', '3')
            expect(page.locator('#automation-aoa-profile option[value="aoa-gsi"]')).to_have_count(0)
            expect(page.locator('#automation-aoa-caption')).to_have_text('完整固件后 AOA（必选）')
            page.locator('#task-wizard-next').click()
            expect(page.locator('.task-wizard')).to_have_attribute('data-wizard-step', '3')
            expect(page.locator('#automation-aoa-profile')).to_be_focused()
            page.locator('#automation-aoa-profile').select_option('aoa-1')
            plan = page.evaluate('collectTestPlan()')
            self.assertEqual(plan['aoa']['profile'], 'aoa-1')
            self.assertEqual(plan['gsi']['recovery_profile'], 'aoa-gsi')
            self.assertNotIn('vendor_from_build', plan['gsi'])
            page.locator('#task-wizard-next').click()
            review = page.locator('#task-review')
            expect(review.locator('[data-review-group="device"] dt').filter(
                has_text='开机向导AOA')).to_have_text('开机向导AOA')
            expect(review).not_to_contain_text('完整固件后 AOA')
            expect(review).to_contain_text('GSI 后 AOA')
            expect(review).to_contain_text('完整固件恢复脚本')
            expect(review).to_contain_text('GSI 恢复脚本')
            expect(review).to_contain_text('google/test/system:17/test:user/release-keys')
        finally:
            page.close()

    def test_explicit_wifi_and_stage_retry_policy_are_independent(self):
        page = self.new_page()
        self.mock_wizard_api(page)
        try:
            self.open_create_wizard(page)
            page.evaluate("""() => {
                atsStageRetryConfiguration = {
                    wifi_connecting: {max_attempts:3, delay_seconds:10, max_delay_seconds:3600}
                };
                renderStageRetryFields({});
            }""")
            page.locator('#task-wizard-next').click()
            wifi_retry = page.locator('[data-stage-retry-options="device"]')
            attempts = page.locator('[data-stage="wifi_connecting"][data-policy-key="max_attempts"]')
            expect(wifi_retry).to_be_visible()
            expect(attempts).to_be_disabled()
            page.locator('#automation-wifi-enabled').check()
            expect(wifi_retry).to_be_visible()
            expect(attempts).to_be_enabled()
            expect(page.locator('[data-stage-retry-fields="device"] .ui-panel-heading')).to_have_count(0)
            page.locator('#task-wizard-next').click()
            expect(page.locator('.task-wizard')).to_have_attribute('data-wizard-step', '2')
            expect(page.locator('#automation-wifi-ssid')).to_be_focused()
            page.locator('#automation-wifi-ssid').fill('lab-net')
            attempts.fill('2')
            page.locator('#task-wizard-next').click()
            plan = page.evaluate('collectTestPlan()')
            self.assertEqual(plan['wifi'], {'ssid': 'lab-net'})
            self.assertEqual(plan['stage_retries'], {'wifi_connecting': {'max_attempts': 2}})
            page.locator('#task-wizard-back').click()
            page.locator('#automation-wifi-enabled').uncheck()
            expect(page.locator('#automation-wifi-ssid')).to_be_disabled()
            expect(wifi_retry).to_be_visible()
            expect(attempts).to_be_disabled()
            plan = page.evaluate('collectTestPlan()')
            self.assertNotIn('wifi', plan)
            self.assertEqual(plan['stage_retries'], {'wifi_connecting': {'max_attempts': 2}})
            page.locator('#automation-wifi-enabled').check()
            expect(attempts).to_have_value('2')
        finally:
            page.close()


    def assert_dense_wizard_fields(self, page, *, expect_visible=True):
        result = page.locator('.task-wizard').evaluate("""wizard => {
            const fields = [...wizard.querySelectorAll(
                'input:not([type="checkbox"],[type="radio"],[type="hidden"],[type="file"],[type="range"],[type="color"],[type="button"],[type="submit"],[type="reset"],[type="image"]), select:not([multiple]):is(:not([size]),[size="1"])'
            )];
            const name = field => field.id || field.getAttribute('aria-label') || field.outerHTML;
            return {
                missing: fields.filter(field => !field.classList.contains('ui-control') ||
                    !field.classList.contains('ui-control--dense')).map(name),
                visible: fields.filter(field => field.getClientRects().length)
                    .map(field => {
                        const style = getComputedStyle(field);
                        const ordinary = (field.tagName === 'SELECT' ||
                            ['text','number','search','email','url','tel','password'].includes(field.type)) &&
                            !field.closest('.ui-icon-select') &&
                            !field.closest('.ui-search-field')?.querySelector(':scope > .ui-icon');
                        return {name:name(field),height:field.getBoundingClientRect().height,
                            ordinary, start:parseFloat(style.paddingInlineStart) +
                                (field.tagName === 'SELECT' && style.appearance !== 'base-select' ? 4 : 0)};
                    }),
                wronglyDense: [...wizard.querySelectorAll('input:is([type="checkbox"],[type="radio"],[type="hidden"],[type="file"]), textarea, select[multiple]')]
                    .filter(field => field.classList.contains('ui-control--dense')).map(name),
                expected: parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--ui-compact-heading-height'))
            };
        }""")
        self.assertEqual(result['missing'], [], result)
        self.assertEqual(result['wronglyDense'], [], result)
        self.assertEqual(result['expected'], 24)
        if expect_visible:
            self.assertTrue(result['visible'], result)
        else:
            self.assertEqual(result['visible'], [], result)
        for field in result['visible']:
            self.assertAlmostEqual(field['height'], result['expected'], delta=1, msg=str(field))
            if field['ordinary']:
                self.assertAlmostEqual(field['start'], 4, delta=0.5, msg=str(field))

    def test_stage_settings_live_in_owning_wizard_steps_and_keep_one_payload(self):
        page = self.new_page()
        self.prepare_build_selection(page)
        try:
            page.evaluate("""() => {
                atsStageRetryConfiguration = {
                    artifact_fetching: {max_attempts: 3, delay_seconds: 30, max_delay_seconds: 3600},
                    jenkins_building: {max_attempts: 6, delay_seconds: 30, max_delay_seconds: 3600},
                    wifi_connecting: {max_attempts: 3, delay_seconds: 10, max_delay_seconds: 3600},
                    report_collecting: {max_attempts: 60, delay_seconds: 10, max_delay_seconds: 3600}
                };
                renderStageRetryFields({});
            }""")
            def fill_retry(stage, value):
                field = page.locator('[data-stage="' + stage + '"][data-policy-key="max_attempts"]')
                expect(field).to_be_visible()
                field.fill(str(value))
            firmware = page.locator('[data-stage-retry-options="firmware"]')
            expect(firmware).to_be_visible()
            self.assert_dense_wizard_fields(page)
            expect(firmware.locator('summary, .ui-panel-frame')).to_have_count(0)
            for stage in ('artifact_fetching', 'jenkins_building'):
                group = firmware.locator('[data-retry-stage="' + stage + '"]')
                expect(group).to_be_visible()
                geometry = group.evaluate("""group => {
                    const fields = [...group.querySelectorAll('input')];
                    const [a, b] = fields.map(field => field.getBoundingClientRect());
                    const source = document.querySelector('#build-command');
                    const styles = getComputedStyle(fields[0]);
                    const reference = getComputedStyle(source);
                    const container = group.parentElement.getBoundingClientRect();
                    const row = group.getBoundingClientRect();
                    const grid = getComputedStyle(group.parentElement);
                    return {rowWidth: row.width, containerWidth: container.width,
                            columns: grid.gridTemplateColumns.split(' ').filter(Boolean).length,
                            gap: parseFloat(grid.columnGap) || 0,
                            firstY: a.y, secondY: b.y, firstWidth: a.width, secondWidth: b.width,
                            firstHeight: a.height, secondHeight: b.height,
                            font: styles.fontSize, referenceFont: reference.fontSize,
                            family: styles.fontFamily, referenceFamily: reference.fontFamily,
                            referenceHeight: source.getBoundingClientRect().height,
                            radius: styles.borderRadius, referenceRadius: reference.borderRadius};
                }""")
                # 两个可见策略组共享两列网格并各占一列；单策略可见时才占满整行。
                self.assertEqual(geometry['columns'], 2)
                paired_width = (geometry['containerWidth'] - geometry['gap']) / 2
                self.assertAlmostEqual(geometry['rowWidth'], paired_width, delta=1)
                self.assertAlmostEqual(geometry['firstY'], geometry['secondY'], delta=1)
                self.assertAlmostEqual(geometry['firstWidth'], geometry['secondWidth'], delta=1)
                self.assertAlmostEqual(geometry['firstHeight'], geometry['referenceHeight'], delta=1)
                self.assertAlmostEqual(geometry['secondHeight'], geometry['referenceHeight'], delta=1)
                self.assertEqual(geometry['font'], geometry['referenceFont'])
                self.assertEqual(geometry['family'], geometry['referenceFamily'])
                self.assertEqual(geometry['radius'], geometry['referenceRadius'])
            page.select_option('#automation-flash-mode', 'firmware')
            expect(firmware.locator('[data-retry-stage="artifact_fetching"]')).to_be_visible()
            expect(firmware.locator('[data-retry-stage="jenkins_building"]')).to_be_hidden()
            # 仅剩一个可见策略组时独占整行宽度。
            full = firmware.locator('[data-retry-stage="artifact_fetching"]').evaluate(
                """group => ({rowWidth: group.getBoundingClientRect().width,
                             containerWidth: group.parentElement.getBoundingClientRect().width})""")
            self.assertAlmostEqual(full['rowWidth'], full['containerWidth'], delta=1)
            page.select_option('#automation-flash-mode', 'skip')
            expect(firmware).to_be_hidden()
            page.select_option('#automation-flash-mode', 'build')
            expect(firmware).to_be_visible()
            fill_retry('artifact_fetching', 2)
            fill_retry('jenkins_building', 4)
            page.set_viewport_size({'width': 1792, 'height': 856})
            retry_boxes = page.locator('[data-stage-retry-fields="firmware"] input').evaluate_all(
                "inputs => inputs.filter(input => input.getClientRects().length).map(input => ({x: input.getBoundingClientRect().x, y: input.getBoundingClientRect().y, right: input.getBoundingClientRect().right}))"
            )
            self.assertEqual(len(retry_boxes), 4)
            for box in retry_boxes:
                self.assertAlmostEqual(box['y'], retry_boxes[0]['y'], delta=1)
            for left, right in pairwise(retry_boxes):
                self.assertLessEqual(left['right'], right['x'])
            page.locator('#task-wizard-next').click()
            expect(page.locator('.task-wizard')).to_have_attribute('data-wizard-step', '2')
            expect(page.locator('[data-task-step="2"] [data-stage-retry-fields]')).to_have_count(0)
            expect(page.locator('#automation-selector-product')).to_be_hidden()
            expect(page.locator('#automation-shard-count')).to_be_visible()
            expect(page.locator('[data-advanced-test-options] summary')).to_have_count(0)
            for width, columns in ((1792, 3), (1280, 3), (960, 1), (390, 1)):
                with self.subTest(width=width):
                    page.set_viewport_size({'width': width, 'height': 856})
                    self.assert_dense_wizard_fields(page)
                    geometry = page.locator('.ats-test-advanced-grid').evaluate("""grid => {
                        const fields = [...grid.querySelectorAll('input')].map(input => input.getBoundingClientRect());
                        return {columns: getComputedStyle(grid).gridTemplateColumns.split(' ').length,
                                ys: fields.map(r => r.y), widths: fields.map(r => r.width),
                                heights: fields.map(r => r.height), overflow: grid.scrollWidth > grid.clientWidth + 1};
                    }""")
                    self.assertEqual(geometry['columns'], columns)
                    self.assertFalse(geometry['overflow'])
                    if columns == 3:
                        self.assertLessEqual(max(geometry['ys']) - min(geometry['ys']), 1)
                        self.assertLessEqual(max(geometry['widths']) - min(geometry['widths']), 1)
                    self.assertLessEqual(max(geometry['heights']) - min(geometry['heights']), 1)
            page.set_viewport_size({'width': 1792, 'height': 856})
            page.locator('#automation-shard-count').fill('2')
            page.locator('#task-wizard-next').click()
            expect(page.locator('.task-wizard')).to_have_attribute('data-wizard-step', '3')
            expect(page.locator('#automation-selector-product')).to_be_visible()
            page.locator('#automation-selector-product').fill('rk3576')
            page.locator('#automation-wifi-enabled').check()
            page.locator('#automation-wifi-ssid').fill('lab-net')
            fill_retry('wifi_connecting', 2)
            self.assert_dense_wizard_fields(page)
            page.locator('#task-wizard-next').click()
            expect(page.locator('.task-wizard')).to_have_attribute('data-wizard-step', '4')
            self.assert_dense_wizard_fields(page, expect_visible=False)
            expect(page.locator('[data-stage-retry-options="execute"]')).to_have_count(0)
            expect(page.locator('#automation-queue-timeout, #automation-test-plan')).to_have_count(0)
            plan = page.evaluate('collectTestPlan()')
            self.assertEqual(plan['device_selector']['product'], 'rk3576')
            self.assertEqual(plan['shard_count'], 2)
            self.assertEqual(plan['queue_timeout_seconds'], 0)
            self.assertEqual(plan['stage_retries'], {
                'artifact_fetching': {'max_attempts': 2},
                'jenkins_building': {'max_attempts': 4},
                'wifi_connecting': {'max_attempts': 2},
            })
            # Existing templates retain their supported execution policies,
            # even though these internal settings have no wizard controls.
            page.evaluate("""() => {
                const profile = {id: 'legacy-execution', test_plan: {
                    queue_timeout_seconds: 120, keep: true,
                    stage_retries: {report_collecting: {max_attempts: 5}}
                }};
                atsProfiles.push(profile);
                qs('automation-profile').append(new Option('Legacy execution', profile.id));
                qs('automation-profile').value = profile.id;
                refreshExecutionReview();
            }""")
            plan = page.evaluate('collectTestPlan()')
            self.assertEqual(plan['queue_timeout_seconds'], 120)
            self.assertTrue(plan['keep'])
            self.assertEqual(plan['stage_retries']['report_collecting'], {'max_attempts': 5})
            expect(page.locator('#task-review')).to_contain_text('120 秒')
            page.locator('#task-wizard-back').click()
            page.locator('#task-wizard-next').click()
            expect(page.locator('.task-wizard')).to_have_attribute('data-wizard-step', '4')
            self.assertEqual(page.evaluate("collectTestPlan().stage_retries.report_collecting.max_attempts"), 5)
        finally:
            page.close()

    def test_existing_firmware_sources_are_mutually_exclusive(self):
        page = self.new_page()
        self.mock_wizard_api(page)
        page.route("**/api/firmware-shares", lambda route: route.fulfill(json={
            "success": True, "data": {"records": [{"id": "share-1", "name": "RK firmware"}]},
        }))
        try:
            self.open_create_wizard(page)
            page.locator('#automation-flash-mode').select_option('firmware')
            page.locator('#automation-artifact').fill('/firmware/update.img')
            expect(page.locator('#automation-partition-section')).to_be_hidden()
            expect(page.locator('#automation-gsi-recovery-profile')).to_be_hidden()
            page.locator('#automation-firmware-source').select_option('share')
            expect(page.locator('#automation-artifact')).to_be_hidden()
            page.locator('[data-click="loadAutomationFirmwareShares"]').click()
            page.locator('#automation-firmware-share').select_option('share-1')
            payload = page.evaluate("collectRunPayload().then(result => result.payload)")
            self.assertEqual(payload['test_plan']['flash']['firmware_share_id'], 'share-1')
            self.assertEqual(payload['artifact_path'], '')
            page.locator('#automation-firmware-source').select_option('direct')
            payload = page.evaluate("collectRunPayload().then(result => result.payload)")
            self.assertNotIn('firmware_share_id', payload['test_plan']['flash'])
            self.assertEqual(payload['artifact_path'], '/firmware/update.img')
            page.locator('#automation-flash-mode').select_option('skip')
            self.assertNotIn('firmware_share_id', page.evaluate('collectTestPlan()')['flash'])
        finally:
            page.close()

    def test_build_source_removal_invalidates_lunch_and_sdk_binding(self):
        page = self.new_page()
        self.prepare_build_selection(page)
        try:
            expect(page.locator('#build-template')).to_be_hidden()
            expect(page.locator('#build-workspace, #build-sdk-revision, #build-workspace-scan-root')).to_have_count(0)
            page.evaluate("""() => {
                registeredBuildSources = [];
                renderSdkSourceOptions();
            }""")
            expect(page.locator('#build-sdk-source')).to_have_value('')
            expect(page.locator('#build-lunch-target')).to_be_disabled()
            self.assertEqual(page.evaluate("selectedBuildRevision()"), '')
            self.assertEqual(page.evaluate("selectedBuildWorkspace()"), '')
        finally:
            page.close()


    def test_device_preparation_compact_order_and_public_field_sizes(self):
        page = self.new_page()
        try:
            self.mock_wizard_api(page)
            self.open_create_wizard(page)
            page.set_viewport_size({"width": 1792, "height": 900})
            page.evaluate("setTaskWizardStep(2)")
            options = page.locator('#automation-preparations')
            options.locator('input[value="stay_awake"]').check()
            options.locator('input[value="animations_off"]').check()
            order = page.locator('#automation-preparation-order')
            rows = order.get_by_role('listitem')
            expect(rows).to_have_count(2)
            expect(rows.nth(0).get_by_role('button', name='上移充电时常亮')).to_be_disabled()
            expect(rows.nth(1).get_by_role('button', name='下移关闭系统动画')).to_be_disabled()
            geometry = order.evaluate("""order => {
                const rect = el => el.getBoundingClientRect();
                const groups = [...order.querySelectorAll('.ui-action-group')];
                const fields = ['automation-worker', 'automation-bootloader',
                    'automation-aoa-profile', 'automation-aoa-wait',
                    'automation-selector-count', 'automation-selector-product'];
                const root = getComputedStyle(document.documentElement);
                return {
                    xs: groups.map(group => [...group.querySelectorAll('button')].map(b => rect(b).x)),
                    buttonHeights: [...order.querySelectorAll('button')].map(b => rect(b).height),
                    fieldHeights: fields.map(id => rect(document.getElementById(id)).height),
                    dense: parseFloat(root.getPropertyValue('--ui-compact-heading-height')),
                    fieldRole: root.getPropertyValue('--ui-control-height-dense').trim(),
                };
            }""")
            for a, b in zip(*geometry['xs']):
                self.assertAlmostEqual(a, b, delta=1)
            for height in geometry['buttonHeights']:
                self.assertAlmostEqual(height, geometry['dense'], delta=1)
            self.assertTrue(geometry['fieldRole'])
            for height in geometry['fieldHeights']:
                self.assertAlmostEqual(height, geometry['dense'], delta=1)
            rows.nth(1).get_by_role('button', name='上移关闭系统动画').click()
            expect(rows.nth(0)).to_contain_text('1. 关闭系统动画')
            self.assertEqual(page.evaluate('atsPreparationOrder'), ['animations_off', 'stay_awake'])
            options.locator('input[value="stay_awake"]').uncheck()
            expect(rows).to_have_count(1)
            options.locator('input[value="animations_off"]').uncheck()
            expect(order).to_be_hidden()
        finally:
            page.close()


    def test_dynamic_build_fields_use_the_same_dense_role(self):
        page = self.new_page()
        try:
            self.prepare_build_selection(page)
            page.locator('#build-gerrit-enabled').check()
            page.evaluate("""() => {
                appendBuildEnvironmentRow('BUILD_NUMBER', '202610');
                const row = appendBuildGerritRow();
                refreshBuildGerritRows();
                showGerritCandidates(row, [
                    {remote_verified: true, repo_path: 'frameworks/base'},
                    {remote_verified: true, repo_path: 'vendor/example'}
                ], gerritRowFields(row).url);
            }""")
            expect(page.locator('[data-build-environment="BUILD_NUMBER"]')).to_be_visible()
            expect(page.locator('[data-patch-url]')).to_have_count(2)
            expect(page.locator('[data-patch-candidate]')).to_be_visible()
            for width in (1792, 1280, 768, 390):
                with self.subTest(width=width):
                    page.set_viewport_size({'width': width, 'height': 856})
                    self.assert_dense_wizard_fields(page)
                    row = page.locator('[data-build-environment="BUILD_NUMBER"]').locator('..')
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
                    for y in geometry['ys']:
                        self.assertAlmostEqual(y, geometry['ys'][1], delta=1)
                    self.assertLessEqual(geometry['nameRight'], geometry['valueLeft'])
                    self.assertLessEqual(geometry['valueRight'], geometry['removeLeft'])
                    self.assertEqual(geometry['gap'], 12)
                    self.assertAlmostEqual(geometry['valueLeft'] - geometry['nameRight'], geometry['gap'], delta=1)
                    self.assertAlmostEqual(geometry['removeLeft'] - geometry['valueRight'], geometry['gap'], delta=1)
                    self.assertAlmostEqual(geometry['nameLeft'], geometry['rowLeft'], delta=1)
                    self.assertLessEqual(geometry['nameWidth'], 220)
                    self.assertLessEqual(geometry['valueWidth'], 340)
        finally:
            page.close()

    def test_bootloader_aoa_gate_and_password_signature(self):
        page = self.new_page()
        try:
            self.prepare_build_selection(page)
            result = page.evaluate("""() => {
                const beforePw = runFormSignature();
                const serverId = document.getElementById('build-server').value || 'srv-test';
                if (!document.getElementById('build-server').value) {
                    const opt = new Option('srv-test', 'srv-test');
                    document.getElementById('build-server').add(opt);
                    document.getElementById('build-server').value = 'srv-test';
                }
                const sigClean = runFormSignature();
                buildPasswordCache[serverId] = 'pw-123';
                const sigWithPw = runFormSignature();
                delete buildPasswordCache[serverId];
                document.getElementById('automation-bootloader').value = 'unlock';
                let bootloaderError = '';
                try {
                    collectTestPlan();
                } catch (err) {
                    bootloaderError = err.message;
                }
                return {
                    beforePwChanged: sigClean !== sigWithPw,
                    bootloaderError,
                    beforePwPresent: Boolean(beforePw),
                };
            }""")
            self.assertTrue(result['beforePwChanged'])
            self.assertTrue(result['beforePwPresent'])
            self.assertIn('Bootloader', result['bootloaderError'])
            self.assertIn('AOA', result['bootloaderError'])
        finally:
            page.close()

    def test_gerrit_patch_section_disables_checkbox_when_server_disables_gerrit_patch_builds(self):
        page = self.new_page()
        try:
            self.prepare_build_selection(page)
            page.evaluate("""() => {
                const srv = buildServers.find(item => item.id === qs('build-server').value);
                srv.gerrit_patch_builds = false;
                syncBuildSourceBindings();
                syncBuildSectionState();
            }""")
            expect(page.locator('#gerrit-patch-section')).to_be_visible()
            expect(page.locator('#build-gerrit-enabled')).to_be_disabled()
            expect(page.locator('#build-sdk-source-status')).to_contain_text('gerrit_patch_builds')
            page.evaluate("""() => {
                const srv = buildServers.find(item => item.id === qs('build-server').value);
                srv.gerrit_patch_builds = true;
                syncBuildSourceBindings();
                syncBuildSectionState();
            }""")
            expect(page.locator('#gerrit-patch-section')).to_be_visible()
            expect(page.locator('#build-gerrit-enabled')).to_be_enabled()
        finally:
            page.close()
