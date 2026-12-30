"""Project-wide questions are schema-driven; blocked confirmation remains visible."""

import base64
import json

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeAgentQuestionTests(RuntimeUiHarness):
    def test_native_report_action_opens_the_exact_worker_suite_and_directory_on_repeated_navigation(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.evaluate("""() => {
                window.nativeBrowseVisits = [];
                window.loadSuiteWorkerSelector = async () => {
                    const select = document.getElementById('suite-worker-select');
                    select.innerHTML = '<option value="worker-a">A</option><option value="worker-b">B</option>';
                    select.value = 'worker-b';
                    select.disabled = false;
                };
                window.loadSuitesForBrowserWorker = async () => {
                    const worker = document.getElementById('suite-worker-select').value;
                    _browserSuitesWorkerId = worker;
                    _browserSuitesCache = [{worker_id: worker, test_type: 'gts', version: '14_r4',
                        tools_path: worker === 'worker-a' ? '/suites/GTS & #1/tools' : '/remote/GTS/tools'}];
                    return _browserSuitesCache;
                };
                window.loadSuiteBrowserDirectory = async path => {
                    nativeBrowseVisits.push({worker: document.getElementById('suite-worker-select').value,
                        suite: state.suiteBrowser.selectedSuitePath, path});
                };
            }""")
            targets = [
                {"worker_id": "worker-a", "suite_path": "/suites/GTS & #1/tools", "path": "results/GTSRUN~1"},
                {"worker_id": "worker-b", "suite_path": "/remote/GTS/tools", "path": "results/2026.11.13_14.22.45.723_8397"},
            ]
            for count, target in enumerate(targets, 1):
                page.evaluate("switchPage('agent', null)")
                page.evaluate("""params => renderAgentMessages({status: 'idle', messages: [{
                    role: 'assistant', content: '已找到原生结果', data: {quick_actions: [{
                        label: '查看原生报告目录', page: 'test-suites', params
                    }]}
                }]})""", target)
                button = page.get_by_role("button", name="查看原生报告目录", exact=True)
                expect(button).to_be_visible()
                expect(page.locator('#agent-chat-messages button[data-a0="reports"]')).to_have_count(0)
                button.click()
                page.wait_for_function(f"nativeBrowseVisits.length === {count}")
                expect(page.locator('#page-test-suites')).to_be_visible()
                visit = page.evaluate("nativeBrowseVisits[nativeBrowseVisits.length - 1]")
                self.assertEqual(visit, {"worker": target["worker_id"], "suite": target["suite_path"], "path": target["path"]})
                self.assertEqual(page.evaluate("getSuiteBrowserRouteParams().workerId"), target["worker_id"])
        finally:
            page.close()

    def test_background_planning_polls_until_resource_choices_are_ready(self):
        page = self.new_page()
        planning = {'session_id': 'model-background', 'status': 'thinking', 'messages': [], 'steps': [],
                    'agent_backend': {'mode': 'kkagent', 'state': 'connecting'}}
        ready = {**planning, 'status': 'idle', 'agent_backend': {'mode': 'kkagent', 'state': 'ready'},
                 'agent_question': {'id': 'background-question'}, 'messages': [{
                     'id': 'background-question', 'role': 'assistant', 'kind': 'question', 'content': '请选择报告',
                     'data': {'question': {'fields': [{'name': 'report', 'label': '报告', 'options': [
                         {'value': 'report-1', 'label': '最近失败报告'},
                     ]}]}},
                 }]}
        try:
            page.route('**/api/agent/chat', lambda route: route.fulfill(status=200, content_type='application/json',
                       body=json.dumps({'success': True, 'data': {'session': planning}})))
            page.route('**/api/agent/sessions/model-background', lambda route: route.fulfill(status=200,
                       content_type='application/json', body=json.dumps({'success': True, 'data': {'session': ready}})))
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.locator('#agent-input').fill('分析最近失败的报告')
            page.locator('#agent-input').press('Enter')
            expect(page.locator('#agent-status')).to_have_text('思考中')
            expect(page.locator('#agent-question-background-question')).to_be_visible()
            expect(page.locator('#agent-engine-status')).to_have_text('对话引擎：kkagent 已连接')
        finally:
            page.close()

    def test_blocked_plan_has_a_visible_disabled_confirmation_and_reason(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.evaluate("""() => renderAgentMessages({status: 'planning', messages: [{
                role: 'assistant', kind: 'plan', content: '工作流计划', data: {plan: {
                    type: 'workflow_draft', preflight: {ready: false, blocks: [{stage: 'device', reason: '设备被 gms 占用'}]}
                }}
            }]})""")
            button = page.locator('#agent-chat-messages button[data-click="confirmAgentPlan"]')
            expect(button).to_have_text('确认执行')
            expect(button).to_be_visible()
            expect(button).to_be_disabled()
            expect(page.locator('#agent-chat-messages')).to_contain_text('设备被 gms 占用')
            page.evaluate("""() => renderAgentMessages({status: 'planning', messages: [{
                role: 'assistant', kind: 'plan', content: '预检通过', data: {plan: {
                    type: 'workflow_draft', preflight: {ready: true, blocks: []}
                }}
            }]})""")
            expect(button).to_be_enabled()
        finally:
            page.close()

    def test_generic_resource_choices_survive_rerender_and_submit_structured_values(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.evaluate("""() => {
                window.questionSession = {status: 'idle', agent_question: {id: 'q-1'}, messages: [{
                    id: 'q-1', role: 'assistant', kind: 'question', content: '选择资源', data: {question: {fields: [
                        {name: 'device', label: '设备', required: true, options: [{value: 'DEV-1', label: '<img src=x onerror=alert(1)>'}]},
                        {name: 'report', label: '报告', required: true, options: [{value: 'REPORT-1', label: '昨天报告'}]},
                    ]}}
                }]};
                renderAgentMessages(questionSession);
                window.sendAgentAction = async (action, params) => {window.choiceSubmission = {action, ...JSON.parse(params)};};
            }""")
            form = page.locator('#agent-question-q-1')
            form.locator('[data-agent-choice="device"]').select_option('DEV-1')
            form.locator('[data-agent-choice="report"]').select_option('REPORT-1')
            page.evaluate('renderAgentMessages(questionSession)')
            expect(form.locator('[data-agent-choice="device"]')).to_have_value('DEV-1')
            expect(form.locator('[data-agent-choice="report"]')).to_have_value('REPORT-1')
            expect(form.locator('img')).to_have_count(0)
            form.locator('button').click()
            assert page.evaluate('choiceSubmission') == {
                'action': 'agent_choices', 'question_id': 'q-1', 'values': {'device': 'DEV-1', 'report': 'REPORT-1'},
            }
            page.evaluate("questionSession.agent_question = {id: 'q-2'}; renderAgentMessages(questionSession)")
            expect(form.locator('button')).to_be_disabled()
        finally:
            page.close()

    def test_engine_badge_reports_actual_backend_and_fallback(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.evaluate("renderAgentSession({status: 'idle', messages: [], steps: [], agent_backend: {mode: 'kkagent', state: 'ready'}})")
            expect(page.locator('#agent-engine-status')).to_have_text('对话引擎：kkagent 已连接')
            page.evaluate("renderAgentSession({status: 'idle', messages: [], steps: [], agent_backend: {mode: 'rules', detail: '模型暂不可用'}})")
            expect(page.locator('#agent-engine-status')).to_have_text('对话引擎：规则兜底')
            expect(page.locator('#agent-engine-status')).to_have_attribute('title', '模型暂不可用')
        finally:
            page.close()

    def test_planning_wait_and_model_failure_are_visible(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.evaluate("""() => renderAgentSession({status: 'thinking', messages: [], steps: [{
                title: 'Agent 规划', status: 'running', detail: '正在等待模型响应',
                data: {kind: 'agent_model_wait', started_at: new Date(Date.now() - 15000).toISOString()}
            }], agent_backend: {mode: 'kkagent', state: 'retrying'}})""")
            expect(page.locator('#agent-steps')).to_contain_text('已等待 00:15')
            expect(page.locator('#agent-engine-status')).to_have_text('对话引擎：kkagent 重试中')
            page.evaluate("renderAgentSession({status: 'idle', messages: [], steps: [], agent_backend: {mode: 'kkagent', state: 'timeout', detail: '模型回合超时'}})")
            expect(page.locator('#agent-engine-status')).to_have_text('对话引擎：kkagent 响应超时')
            expect(page.locator('#agent-engine-status')).to_have_attribute('title', '模型回合超时')
        finally:
            page.close()

    def test_retry_button_submits_checkpoint_and_disables_stale_actions(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.evaluate("""() => {
                window.retrySession = {status: 'idle', agent_retry: {id: 'retry-current'}, messages: [{
                    role: 'assistant', content: '模型响应超时', data: {quick_actions: [{
                        label: '重试本轮规划', action: 'agent_retry', params: {retry_id: 'retry-current'}
                    }]}
                }]};
                renderAgentMessages(retrySession);
                window.sendAgentAction = async (action, params) => {window.retrySubmission = {action, ...JSON.parse(params)};};
            }""")
            button = page.locator('#agent-chat-messages button[data-a0="agent_retry"]')
            expect(button).to_be_enabled()
            button.click()
            assert page.evaluate('retrySubmission') == {'action': 'agent_retry', 'retry_id': 'retry-current'}
            page.evaluate("retrySession.status = 'thinking'; renderAgentMessages(retrySession)")
            expect(button).to_be_disabled()
            page.evaluate("retrySession.status = 'idle'; retrySession.agent_retry = {id: 'new-retry'}; renderAgentMessages(retrySession)")
            expect(button).to_be_disabled()
        finally:
            page.close()

    def test_human_authorization_continues_the_checkpoint_only_after_grant(self):
        page = self.new_page()
        submissions = []

        def chat(route):
            submissions.append(route.request.post_data_json)
            route.fulfill(status=200, content_type='application/json', body=json.dumps({
                'success': True, 'data': {'session': {'session_id': 'auth-flow', 'status': 'idle', 'messages': [], 'steps': []}},
            }))

        try:
            page.route('**/api/agent/chat', chat)
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.evaluate("""() => {
                window.elevationCalls = 0;
                window.requestElevatedAccess = () => {
                    elevationCalls += 1;
                    return new Promise(resolve => {window.finishElevation = resolve;});
                };
                renderAgentSession({session_id: 'auth-flow', status: 'awaiting_authorization', steps: [],
                    agent_backend: {mode: 'kkagent', state: 'awaiting_authorization'},
                    agent_retry: {id: 'auth-retry'}, messages: [{role: 'assistant', content: '需要管理员临时授权',
                        data: {quick_actions: [{label: '管理员授权后继续', action: 'agent_elevate_retry', params: {retry_id: 'auth-retry'}}]}
                    }]});
            }""")
            expect(page.locator('#agent-status')).to_have_text('等待授权')
            expect(page.locator('#agent-engine-status')).to_have_text('对话引擎：kkagent 等待授权')
            button = page.locator('button[data-a0="agent_elevate_retry"]')
            button.click()
            button.click()
            assert page.evaluate('elevationCalls') == 1
            assert submissions == []
            page.evaluate('finishElevation(false)')
            assert submissions == []
            button.click()
            page.evaluate('finishElevation(true)')
            expect(button).to_have_count(0)
            assert len(submissions) == 1
            assert submissions[0]['session_id'] == 'auth-flow'
            assert submissions[0]['action'] == 'agent_retry'
            assert submissions[0]['params'] == {'retry_id': 'auth-retry'}
            assert 'password' not in json.dumps(submissions)
        finally:
            page.close()

    def test_authorization_does_not_resume_a_replaced_session_or_workspace(self):
        page = self.new_page()
        submissions = []
        try:
            page.route('**/api/agent/chat', lambda route: (submissions.append(route.request.post_data_json), route.abort()))
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            for change in ['session', 'workspace']:
                with self.subTest(change=change):
                    page.evaluate("""() => {
                        window.testWorker = 'worker-1';
                        window.getAgentWorkspaceContext = () => ({worker_id: testWorker});
                        window.requestElevatedAccess = () => new Promise(resolve => {window.finishElevation = resolve;});
                        renderAgentSession({session_id: 'auth-flow', status: 'awaiting_authorization', steps: [],
                            agent_retry: {id: 'auth-retry'}, messages: [{role: 'assistant', content: '授权', data: {quick_actions: [{
                                label: '管理员授权后继续', action: 'agent_elevate_retry', params: {retry_id: 'auth-retry'}
                            }]}}]});
                    }""")
                    page.locator('button[data-a0="agent_elevate_retry"]').click()
                    page.evaluate("newAgentSession()" if change == 'session' else "testWorker = 'worker-2'")
                    page.evaluate('finishElevation(true)')
                    assert submissions == []
        finally:
            page.close()


    def test_gms_policy_read_requires_elevation_and_retries_only_expired_grant(self):
        page = self.new_page()
        requests = []
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.evaluate("""() => {
                window.policyAuthCalls = 0;
                window.policyAuthGranted = false;
                window.requestElevatedAccess = async () => {
                    window.policyAuthCalls++;
                    return window.policyAuthGranted;
                };
                renderAgentMessages({status: 'idle', messages: [{
                    id: 'policy', role: 'assistant', content: '政策查询',
                    data: {gms_policy_lookup: 'section:Low RAM'}
                }]});
            }""")

            def reply(route):
                requests.append(route.request.url)
                if len(requests) <= 2:
                    route.fulfill(status=403, content_type='application/json',
                                  body=json.dumps({'detail': {'elevation_required': True}}))
                else:
                    route.fulfill(status=200, content_type='application/json',
                                  body=json.dumps({'success': True, 'data': {
                                      'status': 'matched', 'sections': [{'title': 'Fixture Low RAM',
                                          'text': 'Example policy', 'table_rows': []}]
                                  }}))

            page.route('**/api/gms-update-center/requirements/clauses?*', reply)
            button = page.get_by_role('button', name='读取 GMS 政策原文', exact=True)
            button.click()
            expect(page.locator('.agent-policy-evidence')).to_contain_text('需要有效的管理员授权')
            self.assertEqual(len(requests), 1)
            page.evaluate('window.policyAuthGranted = true')
            button.click()
            expect(page.locator('.agent-policy-evidence')).to_contain_text('Example policy')
            self.assertEqual(len(requests), 3)
            self.assertEqual(page.evaluate('window.policyAuthCalls'), 2)
        finally:
            page.close()

    def test_gms_policy_non_elevation_forbidden_is_not_retried(self):
        page = self.new_page()
        requests = []
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.evaluate("""() => {
                window.requestElevatedAccess = async () => true;
                renderAgentMessages({status: 'idle', messages: [{
                    id: 'policy', role: 'assistant', content: '政策查询',
                    data: {gms_policy_lookup: 'section:Low RAM'}
                }]});
            }""")

            def forbidden(route):
                requests.append(route.request.url)
                route.fulfill(status=403, content_type='application/json',
                              body=json.dumps({'detail': {'agent_forbidden': True}}))

            page.route('**/api/gms-update-center/requirements/clauses?*', forbidden)
            page.get_by_role('button', name='读取 GMS 政策原文', exact=True).click()
            expect(page.locator('.agent-policy-evidence')).to_contain_text('当前身份无权读取')
            self.assertEqual(len(requests), 1)
        finally:
            page.close()


    def test_admin_role_authority_reads_policy_without_second_password_prompt(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.route('**/api/gms-update-center/requirements/clauses?*', lambda route: route.fulfill(
                status=200, content_type='application/json', body=json.dumps({
                    'success': True, 'data': {'status': 'matched', 'sections': [{
                        'title': 'Policy fixture', 'text': 'Example policy', 'table_rows': [],
                    }]},
                })))
            page.evaluate("""() => {
                renderAgentMessages({status: 'idle', messages: [{
                    id: 'policy', role: 'assistant', content: '政策查询',
                    data: {gms_policy_lookup: 'section:Low RAM'}
                }]});
            }""")
            page.get_by_role('button', name='读取 GMS 政策原文', exact=True).click()
            expect(page.locator('.agent-policy-evidence')).to_contain_text('Example policy')
            expect(page.locator('#elevate-modal')).not_to_be_visible()
            self.assertTrue(page.evaluate('state.elevated'))
            self.assertIsNone(page.evaluate('state.elevatedUntil'))
        finally:
            page.close()


    def test_gms_policy_version_summary_and_historical_rows(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            headers = ['OS Version', 'Must be Low RAM', 'Optionally Low RAM', 'Not qualified for GMS']
            current = {'headers': headers, 'values': ['Android 16 or higher', 'Example A', 'Example B', 'Example C'],
                       'table_index': 1, 'row_index': 1}
            old = {'headers': headers, 'values': ['Android 15', 'Historical A', 'Historical B', 'Historical C'],
                   'table_index': 1, 'row_index': 2}
            data = {'status': 'matched', 'requested_android_version': 17, 'lookup_scope': 'low_ram_declaration',
                    'sections': [{'title': 'Declare Low RAM devices', 'context_limited': True,
                                  'clauses': [{'requirement_id': 'GMS-10.0-001', 'original_text': 'Example rule'}],
                                  'table_rows': [current, old], 'version_rows': [current]}],
                    'related_ram': {'scanned_sections': 5, 'section_matches': 1, 'clause_matches': 1,
                                    'sections': [{'title': 'Example page size', 'clause_matches': 1,
                                                  'clauses': [{'requirement_id': 'GMS-VSR-3.14-003',
                                                               'context_text': 'Example RAM condition',
                                                               'original_text': 'Example feature requirement'}]}]}}
            page.route('**/api/gms-update-center/requirements/clauses?*', lambda route: route.fulfill(
                status=200, content_type='application/json',
                body=json.dumps({'success': True, 'data': data})))
            page.evaluate("""() => {
                window.requestElevatedAccess = async () => true;
                renderAgentMessages({status: 'idle', messages: [{
                    id: 'policy', role: 'assistant', content: '政策查询',
                    data: {gms_policy_lookup: 'section:Low RAM;android=17'}
                }]});
            }""")
            page.get_by_role('button', name='读取 GMS 政策原文', exact=True).click()
            evidence = page.locator('.agent-policy-evidence')
            expect(evidence).to_contain_text('Android 17：政策表格对应要求')
            expect(evidence).to_contain_text('必须声明 Low RAM：Example A')
            expect(evidence).to_contain_text('不符合 GMS 资格：Example C')
            expect(evidence).to_contain_text('Go / 非 Go 设备 RAM 要求')
            expect(evidence).to_contain_text('非 Low RAM 设备：表中“可选声明 Low RAM”为 Example B')
            expect(evidence).to_contain_text('Low RAM 声明不等同于 Android Go 产品认证')
            expect(evidence).not_to_contain_text('证据有限')
            expect(evidence.locator('table tbody tr')).to_have_count(1)
            expect(evidence.locator('table')).not_to_contain_text('Historical A')
            alignment = evidence.locator('table').evaluate("""table => {
                const headers = [...table.tHead.rows[0].cells];
                const cells = [...table.tBodies[0].rows[0].cells];
                return headers.map((header, index) => {
                    const cell = cells[index];
                    const h = header.getBoundingClientRect();
                    const d = cell.getBoundingClientRect();
                    return getComputedStyle(header).textAlign === 'center'
                        && getComputedStyle(cell).textAlign === 'center'
                        && Math.abs(h.left - d.left) <= 1
                        && Math.abs(h.width - d.width) <= 1;
                });
            }""")
            self.assertEqual(alignment, [True] * 4)
            expect(evidence).to_contain_text('其他 RAM 相关政策')
            expect(evidence).to_contain_text('不能将功能触发门槛当作统一 GMS 准入门槛')
            expect(evidence.locator('details').first).not_to_have_attribute('open', '')
            evidence.locator('summary').first.click()
            expect(evidence.get_by_text('Historical A', exact=False)).to_be_visible()
            evidence.get_by_text('展开其他 RAM 相关政策（功能及适用条件）', exact=True).click()
            evidence.get_by_text('Example page size（1 条候选）', exact=True).click()
            expect(evidence.get_by_text('Example feature requirement', exact=True)).to_be_visible()
        finally:
            page.close()


    def test_gms_policy_feature_summary_preserves_independent_scopes(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            flag = 'android.software.graphics.example'
            source = 'https://docs.partner.android.com/gms/policies/domains/reqs'
            sections = []
            for label, requirement_id, condition in (
                ('CHIPSET-17', 'VSR-1-002',
                 'CHIPSETs that set ro.board.first_api_level or ro.board.api_level to 202604 and support Vulkan:'),
                ('DEVICE', 'GMS-VSR-1-001',
                 'DEVICEs running Android 17 or higher and with CHIPSETs that set '
                 'ro.board.first_api_level or ro.board.api_level to 202604 or higher:'),
            ):
                sections.append({'title': 'Graphics / ' + label, 'selector_panel': {'label': label}, 'clauses': [{
                    'requirement_id': requirement_id,
                    'change_version': 'Android 17' if label == 'CHIPSET-17' else '',
                    'change_kind': 'added' if label == 'CHIPSET-17' else '',
                    'version_match_basis': 'revision_marker' if label == 'CHIPSET-17' else 'scope_condition',
                    'context_text': condition, 'source_url': source + '#' + requirement_id,
                    'original_text': f'[{requirement_id}] MUST provide the {flag} feature flag, with version 5 '
                                     '(0x5, corresponding to YYYY-MM-DD date 2026-01-01) or higher.',
                }]})
            data = {'status': 'matched', 'requested_feature': flag, 'requested_android_version': 17,
                    'index_consistent': True, 'latest_scan_confirmed': True, 'feature_marked_matches': 1,
                    'feature_applicability_matches': 1,
                    'revision_text_scope': 'active_markup_only', 'sections': sections}
            page.route('**/api/gms-update-center/requirements/clauses?*', lambda route: route.fulfill(
                status=200, content_type='application/json',
                body=json.dumps({'success': True, 'data': data})))
            page.evaluate("""query => {
                window.requestElevatedAccess = async () => true;
                renderAgentSession({session_id: 'policy-feature', status: 'idle', messages: [{
                    id: 'policy', role: 'assistant', content: '正在读取 GMS Requirements',
                    data: {gms_policy_lookup: query}
                }]});
            }""", 'section:feature:' + flag + ';android=17')
            page.get_by_role('button', name='读取 GMS 政策原文', exact=True).click()
            evidence = page.locator('.agent-policy-evidence')
            threshold = evidence.locator('.gms-policy-threshold strong')
            expect(threshold).to_have_text('≥ 5')
            expect(threshold).to_have_css('font-size', '24px')
            expect(page.get_by_role('button', name='重新读取 GMS 政策')).to_be_enabled()
            expect(page.locator('#agent-chat-messages')).not_to_contain_text('正在读取 GMS Requirements')
            cards = evidence.locator('.gms-policy-scopes > section')
            self.assertEqual(cards.locator('h4').all_inner_texts(), ['DEVICE', 'CHIPSET-17'])
            expect(cards.first).to_contain_text('运行版本')
            expect(cards.first.get_by_text('≥ 202604', exact=True)).to_be_visible()
            expect(cards.first.get_by_text('支持 Vulkan', exact=True)).to_have_count(0)
            expect(cards.last.get_by_text('= 202604', exact=True)).to_be_visible()
            expect(cards.last.get_by_text('支持 Vulkan', exact=True)).to_be_visible()
            expect(evidence.get_by_text('Graphics / CHIPSET-17')).to_be_hidden()
            evidence.locator('summary[aria-label="查看 VSR-1-002 原文"]').click()
            expect(evidence.get_by_text('Graphics / CHIPSET-17')).to_be_visible()
            expect(evidence.get_by_role('link', name='在 Google Partner 查看 VSR-1-002')).to_have_attribute(
                'href', source + '#VSR-1-002')
            evidence.locator('summary[aria-label="查看 GMS-VSR-1-001 原文"]').click()
            expect(evidence.locator('details[open]')).to_have_count(1)
            expect(evidence.get_by_text('Graphics / CHIPSET-17')).to_be_hidden()
            expect(evidence.get_by_text('Graphics / DEVICE')).to_be_visible()

            sections[1]['clauses'][0]['original_text'] = sections[1]['clauses'][0]['original_text'].replace(
                'version 5 (0x5', 'version 6 (0x6')
            page.get_by_role('button', name='重新读取 GMS 政策').click()
            expect(evidence.get_by_text('with version 6', exact=False)).to_be_visible()
            expect(threshold).to_have_count(0)
        finally:
            page.close()

    def test_policy_comparison_keeps_public_excerpt_when_partner_sync_needs_login(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.route('**/api/gms-update-center/requirements/clauses?*', lambda route: route.fulfill(
                status=200, content_type='application/json', body=json.dumps({'success': True, 'data': {
                    'status': 'matched', 'indexed_at': '2026-12-02', 'latest_scan_confirmed': False,
                    'refresh_status': 'partner_session_unverified',
                    'sections': [{'title': 'Fixture Partner', 'text': 'Retained Partner excerpt'}],
                }})))
            page.evaluate("""() => renderAgentSession({session_id: 'policy-comparison', status: 'idle', steps: [], messages: [{
                id: 'public-and-partner', role: 'assistant', content: 'Public CDD excerpt',
                data: {gms_policy_lookup: 'section:fixture', gms_policy_with_cdd: true}
            }]})""")
            page.get_by_role('button', name='读取 GMS 政策原文', exact=True).click()
            evidence = page.locator('.agent-policy-evidence')
            expect(evidence).to_contain_text('上次成功索引')
            expect(evidence).to_contain_text('Firefox')
            expect(evidence).to_contain_text('Retained Partner excerpt')
            expect(page.locator('.agent-answer')).to_contain_text('Public CDD excerpt')
        finally:
            page.close()

    def test_knowledge_answer_feedback_only_writes_on_submit(self):
        page = self.new_page()
        submissions = []
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")

            def save(route):
                submissions.append((route.request.method, route.request.post_data_json))
                route.fulfill(status=200, content_type='application/json', body=json.dumps({
                    'success': True, 'data': {'feedback': {'reason': 'wrong_scope'}}}))

            page.route('**/api/agent/sessions/feedback-session/messages/answer/feedback', save)
            page.evaluate("""() => renderAgentSession({session_id: 'feedback-session', status: 'idle', steps: [], messages: [{
                id: 'answer', role: 'assistant', content: 'Fixture answer', data: {knowledge_route: 'reviewed'}
            }]})""")
            page.get_by_text('标记回答有误', exact=True).click()
            page.get_by_role('combobox', name='问题类型').select_option('wrong_scope')
            assert not submissions
            page.get_by_role('button', name='保存标记', exact=True).click()
            expect(page.get_by_text('已标记 · 版本或适用条件错误', exact=True)).to_be_visible()
            assert submissions == [('PUT', {'reason': 'wrong_scope'})]
        finally:
            page.close()

    def test_agent_policy_topic_poll_reads_and_renders_the_indexed_table(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            source = 'https://docs.partner.android.com/gms/policies/domains/reqs'
            headers = ['OS version (API level)', 'Window / New device', 'Window / New build',
                       'Expiration / Standard', 'Expiration / Go']
            row = {'headers': headers, 'values': ['17 (37)', 'Date A', 'Future launch', 'Date B', 'Date C'],
                   'table_index': 1, 'version_column': 0, 'android_version': '17'}
            evidence = {'status': 'matched', 'lookup_scope': 'policy_topic', 'topic_title': 'Approval windows',
                        'index_consistent': True, 'requested_policy_versions': ['17'],
                        'sections': [{'title': 'Policy / Approval windows', 'source_url': source + '#windows',
                                      'table_rows': [row], 'version_rows': [row],
                                      'structured_evidence': {'tables': [{'table_index': 1, 'footnotes': [
                                          {'anchor': 'footnote', 'label': '1', 'text': 'Policy footnote',
                                           'source_url': source + '#footnote'},
                                      ]}]}}]}
            topic_session = {'session_id': 'policy-topic', 'status': 'idle', 'messages': [{
                'id': 'topic-answer', 'role': 'assistant', 'content': '读取官方章节',
                'data': {'gms_policy_lookup': 'section:topic:Approval windows;android=17'},
            }]}
            page.route('**/api/agent/sessions/policy-topic', lambda route: route.fulfill(
                json={'success': True, 'data': {'session': topic_session}}))
            page.route('**/api/gms-update-center/requirements/clauses?*', lambda route: route.fulfill(
                json={'success': True, 'data': evidence}))
            page.evaluate("""async () => {
                window.requestElevatedAccess = async () => true;
                renderAgentSession({session_id: 'policy-topic', status: 'thinking', messages: []});
                await fetchAgentSession();
            }""")
            answer = page.locator('.gms-policy-answer')
            expect(answer.get_by_text('Future launch', exact=True)).to_be_visible()
            expect(answer.get_by_text('Date B', exact=True)).to_be_hidden()
            answer.get_by_text('Expiration', exact=True).click()
            expect(answer.get_by_text('Date B', exact=True)).to_be_visible()
            answer.get_by_text('表格脚注', exact=True).click()
            expect(answer.get_by_text('[1] Policy footnote', exact=True)).to_be_visible()
            expect(answer.get_by_role('link', name='查看脚注 1 原文')).to_have_attribute('href', source + '#footnote')
        finally:
            page.close()

    def test_gms_policy_shows_conditions_of_the_retained_clause(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            row = {
                'headers': ['OS Version', 'Must be Low RAM', 'Optionally Low RAM', 'Not qualified for GMS'],
                'values': ['Android 16 or higher', '3 GB', '4 GB', 'Less than 3 GB'],
                'table_index': 1, 'row_index': 1,
            }
            data = {'status': 'matched', 'requested_android_version': 16,
                    'lookup_scope': 'low_ram_declaration',
                    'sections': [{'title': 'Declare Low RAM devices', 'context_limited': True,
                                  'clauses': [{'requirement_id': 'GMS-10.0-001',
                                               'original_text': 'Example declaration rule'}],
                                  'table_rows': [row], 'version_rows': [row],
                                  'structured_evidence': {'notes': [
                                      {'association': 'explicit_anchor',
                                       'text': 'Note: Any Android devices with less than 3 GB RAM are NOT ALLOWED to upgrade to Android 16.'},
                                      {'association': 'adjacent_candidate',
                                       'text': 'Note: unrelated neighbouring policy'},
                                  ]}}]}
            page.route('**/api/gms-update-center/requirements/clauses?*', lambda route: route.fulfill(
                status=200, content_type='application/json',
                body=json.dumps({'success': True, 'data': data})))
            page.evaluate("""() => {
                window.requestElevatedAccess = async () => true;
                renderAgentSession({session_id: 'policy-conditions', status: 'idle', steps: [{
                    id: 'policy-step', title: 'GMS 政策来源定位', status: 'done',
                    detail: '已选择授权原文查询入口，尚未读取内容'
                }], messages: [{
                    id: 'policy', role: 'assistant', content: '政策查询',
                    data: {gms_policy_lookup: 'section:Low RAM;android=16'}
                }]});
            }""")
            page.get_by_role('button', name='读取 GMS 政策原文', exact=True).click()
            evidence = page.locator('.agent-policy-evidence')
            expect(evidence).to_contain_text('适用条件与附注（原文）')
            expect(evidence).to_contain_text('NOT ALLOWED to upgrade to Android 16')
            # The neighbouring note stays in the collapsed review section only.
            expect(evidence.locator('.agent-message-body').first).not_to_contain_text(
                'unrelated neighbouring policy')
            expect(evidence).not_to_contain_text('证据有限')
            # The step settles on the real evidence read, not on the click.
            expect(page.locator('#agent-steps')).to_contain_text('已读取 1 个政策章节原文')
            expect(page.locator('#agent-steps')).not_to_contain_text('尚未读取内容')
        finally:
            page.close()

    def test_gms_policy_non_go_summary_does_not_invent_unlisted_capacity(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            row = {
                'headers': ['OS Version', 'Must be Low RAM', 'Optionally Low RAM', 'Not qualified for GMS'],
                'values': ['Android 12', 'Example required', 'N/A', 'Example excluded'],
                'table_index': 1, 'row_index': 1,
            }
            data = {'status': 'matched', 'requested_android_version': 12,
                    'lookup_scope': 'low_ram_declaration',
                    'sections': [{'title': 'Fixture', 'table_rows': [row], 'version_rows': [row]}]}
            page.route('**/api/gms-update-center/requirements/clauses?*', lambda route: route.fulfill(
                status=200, content_type='application/json',
                body=json.dumps({'success': True, 'data': data})))
            page.evaluate("""() => {
                window.requestElevatedAccess = async () => true;
                renderAgentMessages({status: 'idle', messages: [{
                    id: 'policy', role: 'assistant', content: '政策查询',
                    data: {gms_policy_lookup: 'section:Low RAM;android=12'}
                }]});
            }""")
            page.get_by_role('button', name='读取 GMS 政策原文', exact=True).click()
            evidence = page.locator('.agent-policy-evidence')
            expect(evidence).to_contain_text('无法据此推断 Standard 设备最低 RAM')
            expect(evidence).not_to_contain_text('可以选择不声明 Low RAM')
        finally:
            page.close()


class RuntimeAgentImageInputTests(RuntimeUiHarness):
    def test_paste_preview_remove_and_image_only_send(self):
        page = self.new_page()
        requests = []
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            editor = page.locator("#agent-input")
            expect(editor).to_be_visible()

            def chat(route):
                data = route.request.post_data_json
                requests.append(data)
                route.fulfill(status=200, content_type="application/json", body=json.dumps({
                    "success": True, "data": {"session": {"session_id": "image-test",
                        "status": "idle", "messages": [{"id": "u", "role": "user",
                        "content": "请分析图片内容。", "data": {"image_count": 1,
                            "image_attachments": [{"id": "a" * 32, "mime": "image/png"}]}},
                        {"id": "a", "role": "assistant", "content": "image result"}], "steps": []}},
                }))

            page.route("**/api/agent/chat", chat)
            page.route("**/api/agent/sessions/image-test/images/*", lambda route: route.fulfill(
                status=200, content_type="image/png",
                body=base64.b64decode(requests[0]["images"][0].split(",", 1)[1])))
            paste = """async () => {
                const canvas = document.createElement('canvas');
                canvas.width = 8;
                canvas.height = 8;
                canvas.getContext('2d').fillRect(0, 0, 8, 8);
                const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/png'));
                const data = new DataTransfer();
                data.items.add(new File([blob], 'clipboard.png', {type:'image/png'}));
                document.getElementById('agent-input').dispatchEvent(new ClipboardEvent('paste', {
                    clipboardData: data, bubbles: true, cancelable: true
                }));
            }"""
            page.evaluate(paste)
            expect(page.locator("#agent-image-previews img")).to_have_count(1)
            page.wait_for_function("document.querySelector('#agent-image-previews img')?.naturalWidth === 8")
            preview = page.locator(".agent-image-preview")
            remove = page.get_by_role("button", name="移除图片 1")
            editor.hover()
            expect(remove).to_have_css("opacity", "0")
            expect(remove).to_have_css("pointer-events", "none")
            preview.hover()
            expect(remove).to_have_css("opacity", "1")
            expect(remove).to_have_css("position", "absolute")
            expect(remove).to_have_text("×")
            editor.hover()
            expect(remove).to_have_css("opacity", "0")
            remove.focus()
            expect(remove).to_have_css("opacity", "1")
            preview.hover()
            remove.click()
            expect(page.locator("#agent-image-previews")).to_be_hidden()
            page.evaluate(paste)
            expect(page.locator("#agent-image-previews img")).to_have_count(1)
            expect(page.locator(".agent-execute-action")).to_be_disabled()
            editor.press("Enter")
            expect(page.locator("#agent-chat-messages")).to_contain_text("image result")
            expect(page.locator("#agent-chat-messages")).to_contain_text("图片 1 张")
            attachment = page.locator(".agent-message-images button")
            expect(attachment).to_have_count(1)
            expect(attachment.locator("img")).to_have_attribute(
                "src", "/api/agent/sessions/image-test/images/" + "a" * 32)
            page.wait_for_function("document.querySelector('.agent-message-images img')?.naturalWidth === 8")
            url = page.url
            tabs = len(page.context.pages)
            attachment.click()
            dialog = page.get_by_role("dialog", name="图片预览")
            expect(dialog).to_be_visible()
            expect(dialog.locator("img")).to_be_visible()
            expect(dialog.locator("img")).to_have_attribute(
                "src", "/api/agent/sessions/image-test/images/" + "a" * 32)
            expect(dialog.locator(".modal-content, .modal-header, .tech-frame")).to_have_count(0)
            expect(dialog.locator("button")).to_have_count(1)
            close = dialog.get_by_role("button", name="关闭", exact=True)
            expect(close).to_be_visible()
            frame = dialog.locator(".agent-image-viewer-frame")
            expect(frame).to_have_css("outline-style", "solid")
            expect(frame).to_have_css("outline-width", "1px")
            page.wait_for_function("""() => {
                const image = document.querySelector('.agent-image-viewer-frame > img');
                if (!image || image.hidden) return false;
                const size = Math.min(innerWidth, innerHeight) * 0.8;
                const rect = image.getBoundingClientRect();
                return Math.abs(rect.width - size) <= 1 && Math.abs(rect.height - size) <= 1;
            }""")
            dialog.locator("img").click()
            expect(dialog).to_be_visible()
            for width, height in ((2400, 1600), (1600, 2400), (264, 146), (146, 264)):
                dimensions = dialog.locator("img").evaluate("""async (image, size) => {
                    const canvas = document.createElement('canvas');
                    [canvas.width, canvas.height] = size;
                    const loaded = new Promise((resolve, reject) => {
                        image.addEventListener('load', resolve, {once: true});
                        image.addEventListener('error', reject, {once: true});
                    });
                    image.src = canvas.toDataURL('image/png');
                    await loaded;
                    const rect = image.getBoundingClientRect();
                    return {width: rect.width, height: rect.height,
                            left: rect.left, top: rect.top,
                            viewportWidth: window.innerWidth, viewportHeight: window.innerHeight};
                }""", [width, height])
                self.assertLessEqual(dimensions["width"], dimensions["viewportWidth"] * 0.8 + 1)
                self.assertLessEqual(dimensions["height"], dimensions["viewportHeight"] * 0.8 + 1)
                scale = min(dimensions["viewportWidth"] * 0.8 / width,
                            dimensions["viewportHeight"] * 0.8 / height)
                self.assertAlmostEqual(dimensions["width"], width * scale, delta=1)
                self.assertAlmostEqual(dimensions["height"], height * scale, delta=1)
                self.assertAlmostEqual(dimensions["left"] + dimensions["width"] / 2,
                                       dimensions["viewportWidth"] / 2, delta=1)
                self.assertAlmostEqual(dimensions["top"] + dimensions["height"] / 2,
                                       dimensions["viewportHeight"] / 2, delta=1)
                geometry = frame.evaluate("""frame => {
                    const r = frame.getBoundingClientRect();
                    const image = frame.querySelector('img').getBoundingClientRect();
                    const close = frame.querySelector('button').getBoundingClientRect();
                    return {frameFits: Math.abs(r.width - image.width) <= 1
                                && Math.abs(r.height - image.height) <= 1,
                            closeTop: close.top - r.top,
                            closeRight: r.right - close.right};
                }""")
                self.assertTrue(geometry["frameFits"], geometry)
                self.assertGreaterEqual(geometry["closeTop"], 0)
                self.assertLessEqual(geometry["closeTop"], 12)
                self.assertGreaterEqual(geometry["closeRight"], 0)
                self.assertLessEqual(geometry["closeRight"], 12)
            close.click()
            expect(dialog).to_have_count(0)
            attachment.click()
            expect(dialog).to_be_visible()
            page.keyboard.press("Escape")
            expect(dialog).to_have_count(0)
            expect(attachment).to_be_visible()
            attachment.click()
            expect(dialog).to_be_visible()
            dialog.click(position={"x": 4, "y": 4})
            expect(dialog).to_have_count(0)
            self.assertEqual(page.url, url)
            self.assertEqual(len(page.context.pages), tabs)
            expect(page.locator("#agent-image-previews")).to_be_hidden()
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0]["message"], "")
            self.assertTrue(requests[0]["images"][0].startswith("data:image/png;base64,"))
            self.assertFalse(requests[0]["execute"])
        finally:
            page.close()


class RuntimeAgentModelProbeTests(RuntimeUiHarness):
    def test_entry_auto_probes_once_without_toast_and_manual_retry_still_works(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                const originalFetch = window.GmsApi.requestRaw;
                window.modelProbeRequests = [];
                window.modelProbeToasts = [];
                const originalToast = window.showToast;
                window.showToast = (message, ...args) => {
                    if (/模型/.test(message)) modelProbeToasts.push(message);
                    else originalToast(message, ...args);
                };
                window.GmsApi.requestRaw = (input, options) => {
                    if (String(input).startsWith('/api/config/ai')) {
                        modelProbeRequests.push(String(input));
                        return new Promise(resolve => {window.finishModelProbe = () => resolve(new Response(JSON.stringify({
                            success: true, data: {status: {local_provider: 'local', providers: [{
                                provider: 'local', name: 'Local', model: 'test-model', local: true,
                                configured: true, credential_configured: true, available: true, state: 'available', latency_ms: 42,
                            }]}}
                        }), {headers: {'Content-Type': 'application/json'}}));});
                    }
                    return originalFetch(input, options);
                };
                switchPage('agent', null);
                initAgentPage();
                initAgentPage();
            }""")
            expect(page.locator('#agent-model-check')).to_be_disabled()
            expect(page.locator('#agent-model-status')).to_have_text('分析模型：检测中…')
            assert page.evaluate('modelProbeRequests') == ['/api/config/ai?probe=true']
            page.evaluate('finishModelProbe()')
            expect(page.locator('#agent-model-status')).to_have_text('本地模型：可用 · 42ms')
            expect(page.locator('#agent-model-check')).to_be_enabled()
            assert page.evaluate('modelProbeToasts') == []
            page.evaluate("switchPage('test', null); switchPage('agent', null)")
            assert page.evaluate('modelProbeRequests.length') == 1
            page.locator('#agent-model-check').click()
            expect(page.locator('#agent-model-check')).to_be_disabled()
            assert page.evaluate('modelProbeRequests') == ['/api/config/ai?probe=true', '/api/config/ai?probe=true']
            page.evaluate('finishModelProbe()')
            expect(page.locator('#agent-model-check')).to_be_enabled()
            assert page.evaluate('modelProbeToasts') == ['AI 分析模型可用']
        finally:
            page.close()
