"""ATS 向导回归：Retry 范围序列化、历史报告绑定与 SDK/Gerrit 构建绑定。

覆盖四类回归：

1. 测试模式序列化：normal/skip/retry/沿用模板互切时，隐藏的
   ``test_module``/``test_case``/``modules`` 与 extra JSON 同类值不残留。
2. 历史报告 Retry：选择报告后 Worker 与套件随目录固化并透传。
3. SDK 来源绑定：``sdk_source_id``/``sdk_revision`` 只在构建顶层透传，
   切换源码目录后旧绑定与 Revision 失效。
4. Gerrit 手动补丁：仅数字 Change/Patchset、仅编译入口被禁用、
   返回前的输入变更不写入陈旧查询结果；AOA 回放仅烧写流程可勾选。
"""

import json
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeAutomationWizardBindingTests(RuntimeUiHarness):
    def mock_wizard_api(self, page, resolve_delay_ms=0):
        calls = []
        suites = [{'test_type': 'CTS', 'suite_version': '17_r1',
                   'tools_path': '/suite/cts-17', 'available': True}]
        state = {'aoa_selected': '', 'replay_checked': False}

        def fulfill(route):
            request = route.request
            url = urlsplit(request.url)
            path = url.path
            body = request.post_data_json if request.post_data else None
            calls.append((request.method, path, body))
            data = {}
            if path.endswith('/api/automation/dashboard'):
                data = {'run_total': 0, 'run_by_status': {}, 'run_by_profile': {}}
            elif path.endswith('/api/automation/runs/preflight'):
                data = {'ready': True, 'worker_id': 'ats-worker-controller',
                        'test_type': 'CTS', 'test_suite': '/suite/cts-17',
                        'devices': ['TESTSERIAL001'], 'flash_mode': 'skip'}
            elif path.endswith('/api/automation/profiles'):
                data = {'items': []}
            elif path.endswith('/api/automation/runs'):
                data = {'items': [], 'has_more': False, 'next_cursor': ''}
            elif path.endswith('/api/automation/worker/status'):
                data = {'running': False, 'interval_seconds': 5, 'last_tick_seconds_ago': None}
            elif path.endswith('/api/automation/gerrit/patchset/resolve'):
                if resolve_delay_ms:
                    page.wait_for_timeout(resolve_delay_ms)
                data = {'project': 'rk3576_android16', 'branch': 'master',
                        'commit': 'a' * 40, 'patchset': body.get('patchset')}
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
                data = {'items': [{'id': 'tpl-1', 'name': '默认模板'}]}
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
                data = {'profiles': [{'id': 'aoa-1', 'name': '默认恢复脚本'}]}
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

    def test_retry_mode_prunes_hidden_scope_and_extra_same_kind_values(self):
        page = self.new_page()
        self.mock_wizard_api(page)
        try:
            self.open_create_wizard(page)
            # Retry：隐藏的模块输入与 extra 同类值都必须裁剪，Worker/套件固化。
            plan = self.collect_plan_with(page, inputs={
                'automation-test-mode': 'retry',
                'automation-retry-dir': '2026.12.10_10.00.00',
                'automation-retry-source': json.dumps(
                    {'worker_id': 'worker-9', 'suite_path': '/suite/cts-16'}),
                'automation-test-suite': '/suite/cts-17',
                'automation-test-plan': json.dumps(
                    {'test_module': 'CtsCamera', 'modules': ['CtsMedia'], 'keep': True}),
            })
            self.assertEqual(plan['retry_dir'], '2026.12.10_10.00.00')
            self.assertEqual(plan['test_suite'], '/suite/cts-16')
            self.assertEqual(plan['worker_id'], 'worker-9')
            for key in ('test_module', 'test_case', 'modules', 'test_mode'):
                self.assertNotIn(key, plan)
            self.assertEqual(plan['keep'], True)
            # normal：extra 里的 retry_dir 不生效，模块输入保留。
            plan = self.collect_plan_with(page, inputs={
                'automation-test-mode': 'normal',
                'automation-test-module': 'CtsCamera',
                'automation-retry-source': '',
                'automation-test-plan': json.dumps({'retry_dir': '2026.01.01_00.00.00'}),
            })
            self.assertNotIn('retry_dir', plan)
            self.assertNotIn('test_mode', plan)
            self.assertEqual(plan['test_module'], 'CtsCamera')
            # skip：任何测试范围与 Retry 目录都不携带。
            plan = self.collect_plan_with(page, inputs={
                'automation-test-mode': 'skip',
                'automation-test-plan': json.dumps(
                    {'retry_dir': '2026.01.01_00.00.00', 'test_case': 'run#1'}),
                'automation-aoa-profile': 'aoa-1',
                'automation-aoa-wait': '0',
            })
            self.assertEqual(plan['test_mode'], 'skip')
            for key in ('retry_dir', 'test_module', 'test_case', 'modules'):
                self.assertNotIn(key, plan)
            # 沿用模板：extra 的历史 retry_dir 优先，模块输入被隐藏并裁剪。
            plan = self.collect_plan_with(page, inputs={
                'automation-test-mode': '',
                'automation-retry-dir': '2026.12.09_22.00.00',
                'automation-retry-source': json.dumps(
                    {'worker_id': 'ats-worker-controller', 'suite_path': '/suite/cts-17'}),
                'automation-test-plan': json.dumps({'retry_dir': '2026.12.09_22.00.00'}),
            })
            self.assertEqual(plan['retry_dir'], '2026.12.09_22.00.00')
            self.assertNotIn('test_module', plan)
            self.assertEqual(plan['worker_id'], 'ats-worker-controller')
            self.assertEqual(plan['test_suite'], '/suite/cts-17')
        finally:
            page.close()

    # ---- 2. 历史报告选择 ---------------------------------------------------

    def test_retry_report_browser_persists_worker_and_suite(self):
        page = self.new_page()
        self.mock_wizard_api(page)
        try:
            self.open_create_wizard(page)
            page.evaluate("switchWorkflowPane('create'); setTaskWizardStep(3)")
            page.evaluate("qs('automation-test-mode').value = 'retry'; syncRetryReportFields()")
            page.locator('[data-click="browseRetryReports"]').first.click()
            options = page.locator('#automation-retry-report-options')
            expect(options).to_be_visible()
            values = options.evaluate("select => [...select.options].map(o => o.value)")
            self.assertEqual(values, ['', '2026.12.10_10.00.00', '2026.12.09_22.00.00'])
            options.select_option('2026.12.10_10.00.00')
            self.assertEqual(
                page.evaluate("qs('automation-retry-dir').value"), '2026.12.10_10.00.00')
            stored = page.evaluate("qs('automation-retry-source').value")
            self.assertEqual(json.loads(stored), {
                'worker_id': 'ats-worker-controller', 'suite_path': '/suite/cts-17'})
            expect(page.locator('#automation-retry-summary')).to_contain_text(
                '2026.12.10_10.00.00')
            expect(page.locator('#automation-retry-summary')).to_contain_text('不重新构建或烧写')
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
            qs('build-workspace').value = '/src/android16';
            qs('build-lunch-target').replaceChildren(new Option('rk3576-userdebug', 'rk3576-userdebug'));
            qs('build-lunch-target').value = 'rk3576-userdebug';
            lunchOptionsContext = buildSelectionContext('srv-1', '/src/android16');
            renderSdkSourceOptions();
            syncBuildSectionState();
            // SDK 来源与 Gerrit 补丁位于向导第 2 步面板；推进后控件才可见。
            setTaskWizardStep(2);
        }""")
        return calls, state

    def test_sdk_binding_flows_top_level_and_resets_on_workspace_switch(self):
        page = self.new_page()
        self.prepare_build_selection(page)
        try:
            select = page.locator('#build-sdk-source')
            expect(select).to_contain_text('sdk-mainline')
            select.select_option('sdk-mainline')
            self.assertEqual(
                page.evaluate("qs('build-sdk-revision').value"), 'android16-release')
            plan = self.collect_plan_with(page, inputs={'automation-test-mode': 'normal'})
            build = plan['build']
            self.assertEqual(build['sdk_source_id'], 'sdk-mainline')
            self.assertEqual(build['sdk_revision'], 'android16-release')
            self.assertNotIn('sdk_revision', build['parameters'])
            self.assertNotIn('gerrit_patch', build)
            # 切换源码目录：旧绑定与 Revision 一并失效。
            page.evaluate("""() => {
                qs('build-workspace').value = '/src/other';
                handleBuildWorkspaceChange();
                qs('build-lunch-target').replaceChildren(new Option('rk3576-userdebug', 'rk3576-userdebug'));
                qs('build-lunch-target').value = 'rk3576-userdebug';
                lunchOptionsContext = buildSelectionContext('srv-1', '/src/other');
            }""")
            self.assertEqual(page.evaluate("qs('build-sdk-source').value"), '')
            self.assertEqual(page.evaluate("qs('build-sdk-revision').value"), '')
        finally:
            page.close()

    # ---- 4. Gerrit 手动补丁与仅编译入口 ------------------------------------

    def test_gerrit_patch_requires_numbers_blocks_compile_only_and_resolves(self):
        page = self.new_page()
        calls, _state = self.prepare_build_selection(page)
        try:
            page.evaluate("qs('build-sdk-source').value = 'sdk-mainline'; syncBuildSourceBindings()")
            expect(page.locator('#gerrit-patch-section')).to_be_visible()
            page.locator('#build-gerrit-enabled').check()
            expect(page.locator('#gerrit-patch-fields')).to_be_visible()
            # 未填数字时序列化必须失败。
            page.evaluate("""() => {
                qs('build-gerrit-change').value = 'abc';
                qs('build-gerrit-patchset').value = '7';
            }""")
            with self.assertRaises(PlaywrightError):
                self.collect_plan_with(page, inputs={'automation-test-mode': 'normal'})
            page.evaluate("qs('build-gerrit-change').value = '123456'")
            # 补丁开启时「仅编译（调试）」入口被禁用且不发出构建请求。
            expect(page.locator('[data-click="compileAndJump"]')).to_be_disabled()
            posts = [item for item in calls if item[0] == 'POST'
                     and item[1].endswith('/api/build/jobs')]
            self.assertEqual(posts, [])
            # 查询补丁：展示 project/branch/commit。
            page.locator('[data-click="resolveGerritPatchset"]').click()
            expect(page.locator('#build-gerrit-patch-info')).to_contain_text('rk3576_android16')
            expect(page.locator('#build-gerrit-patch-info')).to_contain_text('master')
            plan = self.collect_plan_with(page, inputs={'automation-test-mode': 'normal'})
            self.assertEqual(plan['build']['gerrit_patch'],
                             {'change_id': '123456', 'patchset': '7'})
            # 关闭开关：字段清空、补丁不再携带、仅编译恢复可用。
            page.locator('#build-gerrit-enabled').uncheck()
            expect(page.locator('#gerrit-patch-fields')).to_be_hidden()
            self.assertEqual(
                page.evaluate("qs('build-gerrit-change').value"), '')
            plan = self.collect_plan_with(page, inputs={'automation-test-mode': 'normal'})
            self.assertNotIn('gerrit_patch', plan['build'])
            expect(page.locator('[data-click="compileAndJump"]')).to_be_enabled()
            resolve_calls = [item for item in calls
                             if item[1].endswith('/gerrit/patchset/resolve')]
            self.assertEqual(len(resolve_calls), 1)
            self.assertEqual(resolve_calls[0][2], {'change_id': '123456', 'patchset': '7'})
        finally:
            page.close()

    def test_gerrit_resolve_discards_stale_results_after_input_changes(self):
        page = self.new_page()
        _calls, _state = self.prepare_build_selection(page, resolve_delay_ms=250)
        try:
            page.evaluate("qs('build-sdk-source').value = 'sdk-mainline'; syncBuildSourceBindings()")
            page.locator('#build-gerrit-enabled').check()
            page.evaluate("""() => {
                qs('build-gerrit-change').value = '111';
                qs('build-gerrit-patchset').value = '1';
                resolveGerritPatchset();
            }""")
            page.evaluate("""() => {
                qs('build-gerrit-change').value = '222';
                qs('build-gerrit-patchset').value = '2';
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

    def test_aoa_replay_only_serializes_for_flashing_with_valid_profile(self):
        page = self.new_page()
        self.mock_wizard_api(page)
        try:
            self.open_create_wizard(page)
            expect(page.locator('#automation-aoa-profile option[value="aoa-1"]')).to_have_count(1)
            # AOA 下拉位于第 2 步设备面板：先按烧写模式进入第 2 步再选择。
            page.locator('#automation-flash-mode').select_option('firmware')
            page.locator('#task-wizard-next').click()
            page.locator('#automation-aoa-profile').select_option('aoa-1')
            expect(page.locator('#automation-aoa-replay-field')).to_be_enabled()
            page.locator('#automation-aoa-replay').check()
            plan = self.collect_plan_with(page, inputs={'automation-test-mode': 'skip'})
            self.assertEqual(plan['aoa'], {
                'mode': 'user_build_recovery', 'profile': 'aoa-1',
                'run_when_adb_online': True})
            # 跳过烧写：回到第 1 步按真实用户路径切换，回放勾选被禁用并清空。
            page.locator('#task-wizard-back').click()
            page.locator('#automation-flash-mode').select_option('skip')
            expect(page.locator('#automation-aoa-replay')).to_be_disabled()
            self.assertEqual(
                page.evaluate("qs('automation-aoa-replay').checked"), False)
            plan = self.collect_plan_with(page, inputs={'automation-test-mode': ''})
            self.assertNotIn('run_when_adb_online', plan.get('aoa') or {})
        finally:
            page.close()
