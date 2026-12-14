"""Browser regressions for untrusted categories and long brief content."""

import json
import re

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class DailyBriefReviewUiTests(RuntimeUiHarness):
    def test_model_tool_protocol_failure_is_readable_after_repeated_navigation(self):
        page = self.new_page()
        latest = {
            'run': {'run_id': 'brief-protocol', 'brief_date': '2026-10-09',
                    'status': 'failed', 'error': '1 issue analyses failed'},
            'issues': [{'issue_id': 644070, 'subject': 'CtsSecurityTestCases报错',
                        'status': 'failed', 'error_type': 'model_tool_protocol_error',
                        'error': '模型网关未返回原生工具调用，请更换模型路由后重试。'}],
        }

        def respond(route):
            data = latest if route.request.url.endswith('/daily-brief/latest') else {}
            route.fulfill(status=200, content_type='application/json',
                          body=json.dumps({'success': True, 'data': data}))

        page.route('**/api/redmine-agent/**', respond)
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            for _ in range(2):
                page.evaluate("switchTab('daily-brief')")
                row = page.locator('#dailyBriefCard .daily-brief-row', has_text='#644070')
                expect(row).to_contain_text('分析失败 · 模型工具调用协议异常')
                expect(row.locator('.daily-brief-state.failed')).to_have_attribute(
                    'title', latest['issues'][0]['error'],
                )
                expect(row.locator('[data-daily-brief-reanalyze="644070"]')).to_have_count(1)
                page.evaluate("switchTab('stats')")
        finally:
            page.close()

    def test_admin_account_is_unavailable_instead_of_empty_brief(self):
        page = self.new_page()

        def respond(route):
            if route.request.url.endswith('/daily-brief/latest'):
                data = {
                    'account_available': False,
                    'message': '管理员账号不能运行每日晨报；请使用普通网页用户账号。',
                    'run': None,
                    'issues': [],
                }
            else:
                data = {}
            route.fulfill(
                status=200,
                content_type='application/json',
                body=json.dumps({'success': True, 'data': data}),
            )

        page.route('**/api/redmine-agent/**', respond)
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.evaluate("switchTab('daily-brief')")
            controls = page.locator('#dailyBriefRunControls')
            expect(controls).to_contain_text('当前账号不可用')
            expect(page.locator('#dailyBriefCard')).to_contain_text('管理员账号不能运行每日晨报')
            expect(controls.get_by_text('生成每日晨报')).to_have_count(0)
            self.assertNotIn('暂无每日晨报', controls.inner_text())
        finally:
            page.close()

    def test_incomplete_evidence_is_explicit_in_row_and_analysis_modal(self):
        page = self.new_page()
        page.route('**/api/redmine-agent/**', lambda route: route.fulfill(
            status=200, content_type='application/json',
            body='{"success":true,"data":{}}',
        ))
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.wait_for_function("typeof renderDailyBriefInner === 'function'")
            page.evaluate("switchTab('daily-brief')")
            page.evaluate("""() => {
                dailyBriefCache = {
                    run: {run_id: 'brief-gate', brief_date: '2026-09-22',
                        status: 'completed', report_json: {}},
                    issues: [{issue_id: 644070, subject: 'CtsSecurityTestCases报错',
                        status: 'completed', result: {
                            result_format: 'kkagent_markdown',
                            detailed_report: '## 结论\\n\\n当前判断仍需复核。',
                            needs_human_review: true,
                            evidence_gate: {
                                analysis_mode: 'diagnostic',
                                attachments_checked: false,
                                history_search_required: true,
                                history_checked: false,
                                source_evidence_required: true,
                                source_evidence_checked: false,
                            },
                        }}],
                };
                document.getElementById('dailyBriefCard').innerHTML =
                    renderDailyBriefInner(dailyBriefCache);
            }""")
            row = page.locator('#dailyBriefCard .daily-brief-row')
            expect(row).to_contain_text('取证未闭环 · 需人工确认')
            row.get_by_text('查看分析', exact=True).click()
            modal = page.locator('[id^="singleIssueAnalysisModal-"].show')
            expect(modal.locator('.daily-brief-modal-title')).to_contain_text('取证未闭环')
            # 单行紧凑门禁条：徽章 + findings 内联（不再是 <ul> 大块）。
            expect(modal).to_contain_text('取证未闭环 · 仅供人工复核')
            expect(modal).to_contain_text('附件尚未全部读取或校验')
            expect(modal).to_contain_text('相似历史工单检索未达到要求')
            expect(modal).to_contain_text('测试失败缺少可追溯的源码级证据')
        finally:
            page.close()

    def test_single_issue_input_locates_without_filtering_history(self):
        """「Redmine 单号」输入框只定位不过滤：命中翻页高亮，未命中不隐藏列表。"""
        page = self.new_page()
        page.route('**/api/redmine-agent/**', lambda route: route.fulfill(
            status=200, content_type='application/json', body='{"success":true,"data":{}}',
        ))
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.evaluate("switchTab('daily-brief')")
            page.evaluate("""() => {
                singleIssueAnalysisHistory = Array.from({length: 9}, (_, index) => ({
                    run: {run_id: 'history-' + index, status: 'completed', started_at: '2026-09-16T10:00:00'},
                    issues: [{issue_id: 650000 + index, subject: 'Issue title ' + index, status: 'completed'}]
                }));
                renderSingleIssueAnalysisHistory();
            }""")
            history = page.locator('#singleIssueAnalysisHistory')
            expect(history).to_contain_text('#650000')
            self.assertNotIn('#650008', history.inner_text())
            page.locator('[data-single-issue-page="2"]').click()
            expect(history).to_contain_text('#650008')
            # 输入已存在的单号：自动翻回所在页并高亮（只定位，不过滤）。
            page.locator('#singleIssueAnalysisId').fill('650003')
            entry = page.locator('article[data-single-issue-id="650003"]')
            expect(entry).to_have_class(re.compile(r'\bis-indexed\b'))
            expect(history).to_contain_text('#650000')
            # 无命中：列表原样保留（不隐藏任何历史条目，分页也在）。
            page.locator('#singleIssueAnalysisId').fill('999999')
            page.wait_for_timeout(400)
            expect(history).to_contain_text('#650000')
            expect(history.locator('article[data-single-issue-id="650004"]')).to_have_count(1)
            expect(page.locator('#singleIssueAnalysisPagination')).to_contain_text('1 / 2')
        finally:
            page.close()

    def test_saved_single_issue_analysis_is_shown_above_daily_brief_per_issue(self):
        page = self.new_page()

        def respond(route):
            data = {}
            if route.request.url.endswith('/daily-brief/issue-analyses?limit=30'):
                data = {'items': [{
                    'run': {'run_id': 'saved-652654', 'status': 'completed'},
                    'issues': [{'issue_id': 652654, 'subject': 'RK3576 自动亮度调节问题',
                        'status': 'completed', 'result': {'detailed_report': '# 分析结论\n\n已直接显示'},
                        'ai_statistics': {'execution_count': 1, 'tokens': {'total_tokens': 42},
                            'timing': {'total_duration_ms': 1000}}}],
                }]}
            route.fulfill(status=200, content_type='application/json', body=json.dumps({'success': True, 'data': data}))

        page.route('**/api/redmine-agent/**', respond)
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.evaluate("switchTab('daily-brief')")
            history = page.locator('#singleIssueAnalysisHistory')
            expect(history).to_contain_text('#652654')
            self.assertNotIn('已直接显示', history.inner_text())
            self.assertNotIn('总 Tokens', history.inner_text())
            history.get_by_text('查看分析', exact=True).click()
            expect(page.locator('.daily-brief-modal').last).to_contain_text('已直接显示')
            page.locator('.daily-brief-modal').last.get_by_text('关闭', exact=True).click()
            history.get_by_text('AI 统计', exact=True).click()
            expect(page.locator('.daily-brief-statistics-modal').last).to_contain_text('总 Tokens')
            self.assertLess(
                history.bounding_box()['y'],
                page.locator('.daily-brief-summary .daily-brief-toolbar').bounding_box()['y'],
            )
        finally:
            page.close()

    def test_daily_brief_row_mirrors_single_issue_analysis_status(self):
        """同单号状态联动：单号分析运行中/停止中 → 晨报行实时镜像；
        其终态晚于晨报记录时，晨报行展示该最新结论。"""
        page = self.new_page()

        def respond(route):
            url = route.request.url
            if url.endswith('/daily-brief/latest'):
                data = {'run': {'run_id': 'brief-1', 'brief_date': '2026-09-18', 'status': 'completed'},
                        'issues': [{'issue_id': 652135, 'subject': '晨报单', 'status': 'failed',
                                    'error_type': 'evidence_gate_failed', 'error': '证据门禁未通过'}]}
            elif url.endswith('/daily-brief/issue-analyses?limit=30'):
                data = {'items': [{'run': {'run_id': 'single-1', 'status': 'analyzing',
                                           'started_at': '2026-09-18T20:05:50+08:00'},
                                   'issues': [{'issue_id': 652135, 'status': 'running'}]}]}
            else:
                data = {}
            route.fulfill(status=200, content_type='application/json',
                          body=json.dumps({'success': True, 'data': data}))

        page.route('**/api/redmine-agent/**', respond)
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.evaluate("switchTab('daily-brief')")
            row = page.locator('#dailyBriefCard .daily-brief-row', has_text='#652135')
            # 单号分析运行中：晨报行同步显示分析中，行级停止指向该独立 run。
            expect(row).to_contain_text('分析中')
            expect(row.locator('[data-daily-brief-overlay-stop="single-1"]')).to_have_count(1)
            page.evaluate("singleIssueStopRequested['single-1'] = true; renderSingleIssueAnalysisHistory();")
            expect(row).to_contain_text('停止中')
            page.evaluate("delete singleIssueStopRequested['single-1']; renderSingleIssueAnalysisHistory();")
            # 单号分析完成（started_at 晚于晨报记录）→ 晨报行镜像最新结论，
            # 并恢复 增量/全量 + 重新分析 按钮组。
            page.evaluate("""() => {
                upsertSingleIssueAnalysis({
                    run: {run_id: 'single-1', status: 'completed', started_at: '2026-09-18T20:05:50+08:00'},
                    issues: [{issue_id: 652135, status: 'completed'}],
                });
                renderSingleIssueAnalysisHistory();
            }""")
            expect(row).to_contain_text('已完成')
            expect(row.locator('[data-daily-brief-overlay-stop]')).to_have_count(0)
            expect(row.locator('[data-daily-brief-reanalyze="652135"]')).to_have_count(1)
        finally:
            page.close()

    def test_refresh_on_daily_brief_syncs_redmine_subjects_first(self):
        """刷新按钮先同步 Redmine 最新标题：改过标题的单号刷新后直接显示新标题。"""
        page = self.new_page()
        latest = {
            'run': {'run_id': 'brief-1', 'brief_date': '2026-09-18', 'status': 'completed'},
            'issues': [{'issue_id': 653167, 'subject': 'rk3588 POWER', 'status': 'completed',
                        'result': {'confidence': 0.9}}],
        }
        sync_calls = {'count': 0}

        def respond(route):
            url = route.request.url
            if url.endswith('/daily-brief/sync-subjects'):
                sync_calls['count'] += 1
                data = {'checked': 1, 'updated': 1,
                        'issues': [{'issue_id': 653167, 'subject': 'rk3588 Android16 SSI GMS测试项支持----POWER问题'}]}
            elif url.endswith('/daily-brief/latest'):
                data = dict(latest)
                if sync_calls['count']:
                    latest['issues'][0]['subject'] = 'rk3588 Android16 SSI GMS测试项支持----POWER问题'
            elif url.endswith('/daily-brief/issue-analyses?limit=30'):
                data = {'items': []}
            else:
                data = {}
            route.fulfill(status=200, content_type='application/json',
                          body=json.dumps({'success': True, 'data': data}))

        page.route('**/api/redmine-agent/**', respond)
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.evaluate("switchTab('daily-brief')")
            card = page.locator('#dailyBriefCard')
            expect(card).to_contain_text('#653167')
            self.assertIn('rk3588 POWER', card.inner_text())
            page.locator('#refreshBtn').click()
            expect(card).to_contain_text('rk3588 Android16 SSI GMS测试项支持----POWER问题')
            self.assertEqual(sync_calls['count'], 1)
        finally:
            page.close()

    def test_enter_indexes_saved_issue_and_highlights_it_without_reanalysis(self):
        page = self.new_page()
        submissions = []
        cancellations = []
        state = {'cancelled': False}

        def respond(route):
            if route.request.method == 'POST':
                if route.request.url.endswith('/cancel'):
                    cancellations.append(route.request.url)
                    state['cancelled'] = True
                    data = {'run_id': 'reanalysis-fixture', 'cancel_requested': True}
                else:
                    submissions.append(route.request.post_data_json)
                    data = {'run_id': 'reanalysis-fixture', 'issue_id': 652654}
            elif route.request.url.endswith('/daily-brief/runs/reanalysis-fixture'):
                status = 'cancelled' if state['cancelled'] else 'pending'
                data = {'run': {'run_id': 'reanalysis-fixture', 'status': status},
                        'issues': [{'issue_id': 652654, 'subject': '3562-A16-normal版GSI的CtsStatsdAtomHostTestCases',
                                    'status': status}]}
            elif route.request.url.endswith('/daily-brief/issue-analyses?limit=30'):
                data = {'items': [{
                    'run': {'run_id': 'saved-652654', 'status': 'completed'},
                    'issues': [{'issue_id': 652654, 'subject': '3562-A16-normal版GSI的CtsStatsdAtomHostTestCases',
                                'status': 'completed'}],
                }]}
            else:
                data = {}
            route.fulfill(status=200, content_type='application/json', body=json.dumps({'success': True, 'data': data}))

        page.route('**/api/redmine-agent/**', respond)
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.evaluate("switchTab('daily-brief')")
            page.locator('#singleIssueAnalysisId').fill('652654')
            page.locator('#singleIssueAnalysisId').press('Enter')
            row = page.locator('article[data-single-issue-id="652654"]')
            expect(row).to_have_class(re.compile(r'\bis-indexed\b'))
            self.assertIn('3562-A16-normal版GSI', row.inner_text())
            self.assertEqual(submissions, [])
            self.assertEqual(page.locator('#singleIssueAnalysisStart').inner_text(), '开始分析')
            row.locator('[data-single-issue-reanalysis-mode]').select_option('full')
            row.get_by_text('重新分析', exact=True).click()
            expect(page.locator('#singleIssueAnalysisHistory')).to_contain_text('排队中')
            expect(page.locator('#singleIssueAnalysisHistory').get_by_text('停止分析', exact=True)).to_be_visible()
            expect(page.locator('#singleIssueAnalysisStart')).to_be_enabled()
            expect(page.locator('#singleIssueAnalysisStop')).to_have_count(0)
            self.assertEqual(submissions, [{'issue_id': 652654, 'analysis_mode': 'full'}])
            page.locator('#singleIssueAnalysisHistory').get_by_text('停止分析', exact=True).click()
            expect(page.locator('#singleIssueAnalysisHistory').get_by_text('重新分析', exact=True)).to_be_visible()
            self.assertEqual(len(cancellations), 1)
            self.assertTrue(cancellations[0].endswith('/daily-brief/runs/reanalysis-fixture/cancel'))
        finally:
            page.close()

    def test_partial_polling_response_preserves_saved_single_issue_content(self):
        page = self.new_page()
        page.route('**/api/redmine-agent/**', lambda route: route.fulfill(
            status=200, content_type='application/json', body='{"success":true,"data":{}}',
        ))
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.evaluate("""() => {
                singleIssueAnalysisHistory = [{run: {run_id: 'old-run', status: 'completed'}, issues: [{
                    issue_id: 652654, subject: '完整标题', status: 'completed',
                    result: {detailed_report: '保留的分析结论'}, ai_statistics: {execution_count: 1}
                }]}];
                upsertSingleIssueAnalysis({run: {run_id: 'new-run', status: 'pending'}, issues: [{
                    issue_id: 652654, status: 'pending'
                }]});
            }""")
            merged = page.evaluate("""() => singleIssueAnalysisHistory[0].issues[0]""")
            self.assertEqual(merged['subject'], '完整标题')
            self.assertEqual(merged['result']['detailed_report'], '保留的分析结论')
            self.assertEqual(merged['ai_statistics']['execution_count'], 1)
            self.assertEqual(merged['status'], 'pending')
        finally:
            page.close()

    def test_concurrent_single_issue_polls_keep_history_row_order_stable(self):
        page = self.new_page()
        page.route('**/api/redmine-agent/**', lambda route: route.fulfill(
            status=200, content_type='application/json', body='{"success":true,"data":{}}',
        ))
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            order = page.evaluate("""() => {
                singleIssueAnalysisHistory = [
                    {run: {run_id: 'run-652498', status: 'pending'}, issues: [{issue_id: 652498, status: 'pending'}]},
                    {run: {run_id: 'run-652654', status: 'pending'}, issues: [{issue_id: 652654, status: 'pending'}]},
                ];
                upsertSingleIssueAnalysis({run: {run_id: 'run-652498', status: 'analyzing'}, issues: [{issue_id: 652498, status: 'running'}]});
                upsertSingleIssueAnalysis({run: {run_id: 'run-652654', status: 'analyzing'}, issues: [{issue_id: 652654, status: 'running'}]});
                return singleIssueAnalysisHistory.map(item => item.issues[0].issue_id);
            }""")
            self.assertEqual(order, [652498, 652654])
        finally:
            page.close()

    def test_persisted_cancel_request_is_not_rendered_as_queued(self):
        page = self.new_page()
        page.route('**/api/redmine-agent/**', lambda route: route.fulfill(
            status=200, content_type='application/json', body='{"success":true,"data":{}}',
        ))
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.evaluate("""() => {
                singleIssueAnalysisHistory = [{
                    run: {run_id: 'stopping-run', status: 'pending', cancel_requested: true},
                    issues: [{issue_id: 652498, status: 'pending'}],
                }];
                renderSingleIssueAnalysisHistory();
            }""")
            expect(page.locator('#singleIssueAnalysisHistory')).to_contain_text('停止中')
            self.assertNotIn('排队中', page.locator('#singleIssueAnalysisHistory').inner_text())
        finally:
            page.close()

    def test_terminal_single_issue_cancel_is_not_kept_as_stopping(self):
        page = self.new_page()
        page.route('**/api/redmine-agent/**', lambda route: route.fulfill(
            status=200, content_type='application/json', body='{"success":true,"data":{}}',
        ))
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.evaluate("""() => {
                singleIssueAnalysisHistory = [{
                    run: {run_id: 'stopped-run', status: 'cancelled', cancel_requested: true},
                    issues: [{issue_id: 652654, status: 'cancelled'}],
                }];
                renderSingleIssueAnalysisHistory();
            }""")
            history = page.locator('#singleIssueAnalysisHistory')
            expect(history).to_contain_text('已停止')
            self.assertNotIn('停止中', history.inner_text())
        finally:
            page.close()

    def test_stopped_single_issue_modal_shows_the_previous_saved_report(self):
        page = self.new_page()
        page.route('**/api/redmine-agent/**', lambda route: route.fulfill(
            status=200, content_type='application/json', body='{"success":true,"data":{}}',
        ))
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            # 历史列表在 daily-brief 页签内（默认激活 stats），需先切换才可见。
            page.evaluate("switchTab('daily-brief')")
            page.evaluate("""() => {
                singleIssueAnalysisHistory = [{
                    run: {run_id: 'stopped-run', status: 'cancelled'},
                    issues: [{issue_id: 652654, status: 'cancelled', previous_analysis: {
                        finished_at: '2026-09-16T10:00:00',
                        result: {detailed_report: '# Previous conclusion\\n\\nRetained evidence'},
                    }}],
                }];
                renderSingleIssueAnalysisHistory();
            }""")
            page.locator('#singleIssueAnalysisHistory').get_by_text('查看分析', exact=True).click()
            modal = page.locator('.daily-brief-modal').last
            expect(modal).to_contain_text('最新一次分析已停止')
            expect(modal).to_contain_text('Retained evidence')
        finally:
            page.close()

    def test_shared_markdown_retains_redmine_business_decorations(self):
        page = self.new_page()
        page.route('**/api/redmine-agent/**', lambda route: route.fulfill(
            status=200, content_type='application/json', body='{"success":true,"data":{}}',
        ))
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            result = page.evaluate("""() => {
                const raw = [
                    '## 证据', '', '- [事实][EV-001] 工单 #652777', '',
                    '## 问题概况', '', '- **模块**：GMS', '- **设备**：RK3576', '',
                    '~~~python', 'print("safe")', '~~~', '',
                    '[bad](javascript:alert(1))', '<img src=x onerror=alert(1)>',
                    '[a<b onclick="x">](https://ok.example.com/?q=1&z=2)'
                ].join('\\n');
                const node = document.createElement('div');
                node.innerHTML = renderMarkdownDoc(raw);
                return {engine: GmsMarkdown.available(),
                    claim: node.querySelector('.claim-badge')?.textContent === '事实',
                    evidence: node.querySelector('.claim-ref')?.textContent === 'EV-001',
                    issue: !!node.querySelector('[data-redmine-issue-id="652777"]'),
                    fields: node.querySelectorAll('.md-kv-row').length === 2,
                    code: !!node.querySelector('.hljs-string'),
                    label: node.querySelector('a[href^="https://ok.example.com/"]')?.textContent === 'a<b onclick="x">',
                    query: node.querySelector('a[href^="https://ok.example.com/"]')?.getAttribute('href') === 'https://ok.example.com/?q=1&z=2',
                    safe: !node.querySelector('img,script,[onerror],[onclick],a[href^="javascript:"]')};
            }""")
            self.assertTrue(all(result.values()), result)
        finally:
            page.close()

    def test_compact_gfm_table_renders_as_table_in_analysis_modal(self):
        # 「一、问题概况」表格分隔行有 |---|---|（紧凑）与 | --- | --- |（带
        # 空格）两种真实写法：紧凑式曾因分隔行检测正则的字符区间缺陷整表
        # 退化为竖线纯文本，只有带空格写法能出表格。两种写法都必须渲染表格。
        page = self.new_page()
        page.route('**/api/redmine-agent/**', lambda route: route.fulfill(
            status=200, content_type='application/json', body='{"success":true,"data":{}}',
        ))
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.evaluate("switchTab('daily-brief')")
            page.evaluate("""() => {
                singleIssueAnalysisHistory = [{
                    run: {run_id: 'compact-table-run', status: 'completed'},
                    issues: [{issue_id: 652777, status: 'completed', result: {
                        detailed_report: '## 一、问题概况\\n\\n'
                            + '| 项目 | 内容 |\\n|---|---|\\n'
                            + '| 单号 | #652777 |\\n| 设备 | RK3576 |',
                    }}],
                }];
                renderSingleIssueAnalysisHistory();
            }""")
            page.locator('#singleIssueAnalysisHistory').get_by_text('查看分析', exact=True).click()
            modal = page.locator('.daily-brief-modal').last
            table = modal.locator('table.md-table')
            expect(table).to_have_count(1)
            expect(table.locator('th')).to_have_text(['项目', '内容'])
            expect(table.locator('td')).to_have_text(['单号', '#652777', '设备', 'RK3576'])
        finally:
            page.close()

    def test_escaped_pipe_cell_renders_as_single_column_in_table(self):
        # GFM 表格单元格里的 \| 是转义管道符（如命令 `ps -A \| grep usb`），
        # 不是列分隔。直接按 | 切分会把一个单元格撕成 5 列、与 2 列表头
        # 错位（#641965 真实用例）。必须还原为单元格内的字面竖线。
        page = self.new_page()
        page.route('**/api/redmine-agent/**', lambda route: route.fulfill(
            status=200, content_type='application/json', body='{"success":true,"data":{}}',
        ))
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.evaluate("switchTab('daily-brief')")
            page.evaluate("""() => {
                singleIssueAnalysisHistory = [{
                    run: {run_id: 'escaped-pipe-run', status: 'completed'},
                    issues: [{issue_id: 641965, status: 'completed', result: {
                        detailed_report: '## 一、问题概况\\n\\n'
                            + '| 项目 | 内容 |\\n|---|---|\\n'
                            + '| 执行命令 | `ps -A \\\\| grep usb`、`logcat \\\\| grep usb` |',
                    }}],
                }];
                renderSingleIssueAnalysisHistory();
            }""")
            page.locator('#singleIssueAnalysisHistory').get_by_text('查看分析', exact=True).click()
            modal = page.locator('.daily-brief-modal').last
            table = modal.locator('table.md-table')
            expect(table).to_have_count(1)
            expect(table.locator('th')).to_have_text(['项目', '内容'])
            cells = table.locator('td')
            expect(cells).to_have_count(2)
            expect(cells.nth(1)).to_contain_text('ps -A | grep usb')
        finally:
            page.close()

    def test_ragged_table_row_is_padded_to_header_width(self):
        # AI 输出的表格行列数可能不齐（缺列）：按表头列数补空，保证
        # 弹框内网格对齐，而不是让后续行整体左移串列。
        page = self.new_page()
        page.route('**/api/redmine-agent/**', lambda route: route.fulfill(
            status=200, content_type='application/json', body='{"success":true,"data":{}}',
        ))
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.evaluate("switchTab('daily-brief')")
            page.evaluate("""() => {
                singleIssueAnalysisHistory = [{
                    run: {run_id: 'ragged-table-run', status: 'completed'},
                    issues: [{issue_id: 654663, status: 'completed', result: {
                        detailed_report: '## 一、问题概况\\n\\n'
                            + '| 证据段 | 内容 | 判定 |\\n|---|---|---|\\n'
                            + '| 日志段 | 缺一列 |\\n| 完整行 | 三列 | 正常 |',
                    }}],
                }];
                renderSingleIssueAnalysisHistory();
            }""")
            page.locator('#singleIssueAnalysisHistory').get_by_text('查看分析', exact=True).click()
            modal = page.locator('.daily-brief-modal').last
            rows = modal.locator('table.md-table tbody tr')
            expect(rows).to_have_count(2)
            expect(rows.nth(0).locator('td')).to_have_count(3)
            expect(rows.nth(1).locator('td')).to_have_count(3)
        finally:
            page.close()

    def test_full_session_button_opens_replay_modal(self):
        # 「会话回放」按钮：ai_execution 带 session_id 时出现；点击后打开
        # 回放弹框按 message/turn 聚合；上下文和成功工具结果默认折叠，
        # thinking 不下发，并支持按回合加载更多。
        page = self.new_page()

        def respond(route):
            url = route.request.url
            if '/session?' in url and 'view=raw' in url:
                data = {
                    'session_id': 'sess-x', 'format': 'raw-messages-v1',
                    'total_messages': 1, 'offset': 0, 'returned': 1,
                    'truncated': False, 'next_offset': 1,
                    'omitted_block_types': ['redacted_thinking', 'thinking'],
                    'messages': [{
                        'sequence': 0, 'message_id': 1, 'role': 'user',
                        'created_at': '2026-09-24T01:00:00', 'token_count': 9,
                        'content': [{'type': 'tool_result',
                                     'tool_use_id': 'c1',
                                     'content': ('x' * 5000) + 'RAW_END'}],
                    }],
                }
            elif '/session?' in url:
                data = {
                    'session_id': 'sess-x', 'total_messages': 3,
                    'format': 'turns-v1', 'total_turns': 3,
                    'offset': 0, 'returned': 2,
                    'truncated': True, 'next_offset': 2,
                    'turns': [
                        {'sequence': 0, 'role': 'user', 'kind': 'context',
                         'created_at': '2026-09-24T01:00:00',
                         'blocks': [{'kind': 'text',
                                     'text': 'Analyze Redmine issue #641965'}]},
                        {'sequence': 1, 'role': 'assistant', 'kind': 'assistant',
                         'created_at': '2026-09-24T01:00:01',
                         'blocks': [
                             {'kind': 'text',
                              'text': '## 开始\n\nI will read the snapshot.'},
                             {'kind': 'tool_use', 'tool_call_id': 'c1',
                              'tool_name': 'gms_rt_redmine_journals',
                              'tool_input': '{"snapshot_id": "ev_1"}',
                              'result': {'is_error': False,
                                         'output': '{"ok": true}'}},
                             {'kind': 'tool_use', 'tool_call_id': 'c2',
                              'tool_name': 'gms_rt_redmine_artifact_read',
                              'tool_input': '{"artifact_id": "a1"}',
                              'result': {'is_error': True,
                                         'output': '{"error": "not found"}'}},
                         ]},
                    ],
                }
            else:
                data = {}
            route.fulfill(status=200, content_type='application/json',
                          body=json.dumps({'success': True, 'data': data}))

        page.route('**/api/redmine-agent/**', respond)
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.evaluate("switchTab('daily-brief')")
            page.evaluate("""() => {
                singleIssueAnalysisHistory = [{
                    run: {run_id: 'sess-run-1', status: 'completed'},
                    issues: [{issue_id: 641965, status: 'completed',
                        ai_execution: {session_id: 'sess-x'},
                        result: {detailed_report: '## 一、问题概况\\n\\n正文。'} }],
                }];
                renderSingleIssueAnalysisHistory();
            }""")
            page.locator('#singleIssueAnalysisHistory').get_by_text('查看分析', exact=True).click()
            analysis_modal = page.locator('.modal[id^="singleIssueAnalysisModal-"]')
            button = analysis_modal.get_by_text('会话回放', exact=True)
            expect(button).to_be_visible()
            button.click()
            session_modal = page.locator('.modal[id^="issueFullSessionModal-"]')
            expect(session_modal).to_be_visible()
            expect(analysis_modal).to_have_count(1)
            self.assertTrue(analysis_modal.evaluate('(node) => node.inert'))
            stream = session_modal.locator('.issue-session-stream')
            expect(stream).to_contain_text('Analyze Redmine issue #641965')
            expect(stream).to_contain_text('gms_rt_redmine_journals')
            expect(stream).to_contain_text('I will read the snapshot.')
            expect(stream.locator('.issue-session-message h2')).to_have_text('开始')
            expect(stream.locator(':scope > .issue-session-context')).to_have_count(1)
            expect(stream.locator(':scope > .issue-session-turn')).to_have_count(1)
            expect(stream.locator('.issue-session-turn-header')).to_have_css(
                'position', 'static'
            )
            expect(stream.locator('.issue-session-tool')).to_have_count(2)
            self.assertFalse(stream.locator('.issue-session-context').evaluate(
                '(node) => node.open'
            ))
            self.assertFalse(stream.locator('.issue-session-tool').nth(0).evaluate(
                '(node) => node.open'
            ))
            self.assertTrue(stream.locator('.issue-session-tool').nth(1).evaluate(
                '(node) => node.open'
            ))
            expect(session_modal.locator('.daily-brief-modal-footer')).to_contain_text(
                '已显示 2 个回合'
            )
            session_modal.get_by_text('查看未裁剪原文', exact=True).click()
            raw_stream = session_modal.locator('.issue-session-raw-stream')
            expect(raw_stream).to_be_visible()
            expect(raw_stream).to_contain_text('RAW_END')
            expect(raw_stream.locator('.issue-session-raw-message')).to_have_count(1)
            expect(raw_stream.locator('.issue-session-raw-header')).to_have_css(
                'position', 'static'
            )
            expect(session_modal.get_by_text('返回会话视图', exact=True)).to_be_visible()
            expect(session_modal.locator('.daily-brief-modal-footer')).to_contain_text(
                '已全部加载（1 条原始消息）'
            )
            self.assertTrue(stream.evaluate('(node) => node.hidden'))
            session_modal.get_by_text('返回 AI 分析', exact=True).click()
            expect(session_modal).to_have_count(0)
            expect(analysis_modal).to_be_visible()
            self.assertFalse(analysis_modal.evaluate('(node) => node.inert'))
            expect(analysis_modal).to_have_attribute('aria-hidden', 'false')
        finally:
            page.close()

    def test_active_single_issue_is_restored_after_page_reload(self):
        page = self.new_page()

        def respond(route):
            if route.request.url.endswith((
                '/daily-brief/active-issue',
                '/daily-brief/runs/restored-single',
            )):
                data = {
                    'run': {'run_id': 'restored-single', 'status': 'analyzing'},
                    'issues': [{'issue_id': 652654, 'status': 'running'}],
                }
            else:
                data = {}
            route.fulfill(status=200, content_type='application/json', body=json.dumps({'success': True, 'data': data}))

        page.route('**/api/redmine-agent/**', respond)
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.evaluate("switchTab('daily-brief')")
            expect(page.locator('#singleIssueAnalysisHistory')).to_contain_text('#652654')
            expect(page.locator('#singleIssueAnalysisHistory')).to_contain_text('分析中')
            expect(page.locator('#singleIssueAnalysisStop')).to_have_count(0)
            self.assertEqual(page.locator('#singleIssueAnalysisId').input_value(), '')
        finally:
            page.close()

    def test_stale_saved_single_issue_run_is_not_requested_after_reload(self):
        page = self.new_page()
        run_requests = []

        def respond(route):
            if route.request.url.endswith('/daily-brief/runs/missing-run'):
                run_requests.append(route.request.url)
                route.fulfill(
                    status=404, content_type='application/json',
                    body=json.dumps({'success': False, 'error': '分析任务不存在。'}),
                )
                return
            route.fulfill(
                status=200, content_type='application/json',
                body=json.dumps({'success': True, 'data': {}}),
            )

        page.route('**/api/redmine-agent/**', respond)
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            state = page.evaluate("""async () => {
                sessionStorage.setItem('gms-redmine-single-issue-run-id', 'missing-run');
                await restoreSingleIssueAnalysis();
                return {
                    runId: singleIssueAnalysisRunId,
                    storedRunId: sessionStorage.getItem('gms-redmine-single-issue-run-id'),
                    startDisabled: document.getElementById('singleIssueAnalysisStart').disabled,
                    stopCount: document.querySelectorAll('#singleIssueAnalysisStop').length,
                };
            }""")
            self.assertEqual(state['runId'], '')
            self.assertIsNone(state['storedRunId'])
            self.assertFalse(state['startDisabled'])
            self.assertEqual(state['stopCount'], 0)
            self.assertEqual(run_requests, [])
        finally:
            page.close()

    def test_single_issue_input_submits_only_one_issue_on_repeated_navigation(self):
        page = self.new_page()
        submissions = []

        def respond(route):
            request = route.request
            data = {}
            if request.method == 'POST':
                self.assertTrue(request.url.endswith('/daily-brief/analyze-issue'))
                submissions.append(request.post_data_json)
                issue_id = submissions[-1]['issue_id']
                data = {'run_id': f'single-fixture-{issue_id}', 'issue_id': issue_id}
            elif '/daily-brief/runs/single-fixture-' in request.url:
                run_id = request.url.rsplit('/', 1)[-1]
                issue_id = int(run_id.removeprefix('single-fixture-'))
                data = {'run': {'run_id': run_id, 'status': 'completed'},
                        'issues': [{'issue_id': issue_id, 'status': 'completed',
                                    'result': {'detailed_report': '# 原始分析总结\n\n仅分析 #' + str(issue_id)}}]}
            route.fulfill(status=200, content_type='application/json', body=json.dumps({'success': True, 'data': data}))

        page.route('**/api/redmine-agent/**', respond)
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.wait_for_function("typeof analyzeSingleIssueFromInput === 'function'")
            for issue_id in (647338, 123):
                page.evaluate("switchTab('stats'); switchTab('daily-brief')")
                page.locator('#singleIssueAnalysisId').fill(str(issue_id))
                page.locator('#singleIssueAnalysisId').press('Enter')
                row = page.locator(f'#singleIssueAnalysisHistory article[data-single-issue-id="{issue_id}"]')
                expect(row).to_contain_text('已完成')
                row.get_by_text('查看分析', exact=True).click()
                expect(page.locator('.daily-brief-modal').last).to_contain_text('仅分析 #' + str(issue_id))
                page.locator('.daily-brief-modal').last.get_by_text('关闭', exact=True).click()
                expect(page.locator('#singleIssueAnalysisStart')).to_be_enabled()
            self.assertEqual(submissions, [
                {'issue_id': 647338, 'analysis_mode': 'full'},
                {'issue_id': 123, 'analysis_mode': 'full'},
            ])
            page.set_viewport_size({'width': 1440, 'height': 900})
            titleStyles = page.evaluate("""() => {
                document.getElementById('dailyBriefCard').innerHTML = renderDailyBriefInner({
                    run: {run_id: 'cancelled-fixture', status: 'cancelled',
                        brief_date: '2026-09-15', finished_at: '2026-09-15T21:17:00'}, issues: []
                });
                return Array.from(document.querySelectorAll('.daily-brief-toolbar .daily-brief-title'))
                    .map(node => getComputedStyle(node).fontSize);
            }""")
            self.assertEqual(titleStyles, ['16px', '16px'])
            self.assertEqual(page.locator('#singleIssueAnalysisId').input_value(), '')
        finally:
            page.close()

    def test_single_issue_device_picker_selects_multiple_available_adb_devices(self):
        page = self.new_page()
        submissions = []

        def redmine(route):
            if route.request.method == 'POST':
                submissions.append(route.request.post_data_json)
                data = {'run_id': 'device-fixture', 'issue_id': 652654}
            elif route.request.url.endswith('/daily-brief/runs/device-fixture'):
                data = {'run': {'run_id': 'device-fixture', 'status': 'pending'},
                        'issues': [{'issue_id': 652654, 'status': 'pending'}]}
            else:
                data = {}
            route.fulfill(status=200, content_type='application/json', body=json.dumps({'success': True, 'data': data}))

        page.route('**/api/redmine-agent/**', redmine)
        page.route('**/api/devices/list?force_refresh=true', lambda route: route.fulfill(
            status=200, content_type='application/json', body=json.dumps([
                {'device_id': 'ADB-OWN', 'protocol': 'adb', 'status': 'online', 'locked': False},
                {'device_id': 'ADB-SECOND', 'protocol': 'adb', 'status': 'online', 'locked': False},
                {'device_id': 'ADB-THIRD', 'protocol': 'adb', 'status': 'online', 'locked': False},
                {'device_id': 'ADB-FOURTH', 'protocol': 'adb', 'status': 'online', 'locked': False},
                {'device_id': 'ADB-OTHER', 'protocol': 'adb', 'status': 'online', 'locked': True, 'locked_by_self': False},
                {'device_id': 'FASTBOOT', 'protocol': 'fastboot', 'status': 'fastboot', 'locked': False},
            ]),
        ))
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.evaluate("switchTab('daily-brief')")
            page.wait_for_function(
                "() => document.querySelectorAll('#singleIssueAnalysisDevice input[data-device-serial]').length === 4"
            )
            picker = page.locator('#singleIssueAnalysisDevice')
            expect(picker.locator('[data-device-options]')).to_be_hidden()
            picker.locator('[data-device-toggle]').click()
            expect(picker.locator('[data-device-options]')).to_be_visible()
            expect(picker).to_contain_text('ADB-OWN')
            expect(picker).to_contain_text('ADB-SECOND')
            self.assertNotIn('ADB-OTHER', picker.inner_text())
            expect(picker.locator('input[value="ADB-FOURTH"]')).to_be_visible()
            dimensions = page.evaluate("""() => {
                const picker = document.querySelector('#singleIssueAnalysisDevice');
                const options = picker.querySelector('[data-device-options]');
                return {pickerWidth: picker.getBoundingClientRect().width,
                    optionsWidth: options.getBoundingClientRect().width,
                    pickerLeft: picker.getBoundingClientRect().left,
                    optionsLeft: options.getBoundingClientRect().left};
            }""")
            self.assertEqual(dimensions['pickerWidth'], dimensions['optionsWidth'])
            self.assertEqual(dimensions['pickerLeft'], dimensions['optionsLeft'])
            top_layer = page.evaluate("""() => {
                const input = document.querySelector('#singleIssueAnalysisDevice input[value="ADB-FOURTH"]');
                const rect = input.getBoundingClientRect();
                const top = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
                return {visible: top === input || !!top.closest('#singleIssueAnalysisDevice'),
                    point: {x: rect.left + rect.width / 2, y: rect.top + rect.height / 2},
                    top: top && {tag: top.tagName, id: top.id, className: top.className}};
            }""")
            self.assertTrue(top_layer['visible'], top_layer)
            page.locator('#singleIssueAnalysisDevice input[data-device-serial][value="ADB-OWN"]').check()
            page.locator('#singleIssueAnalysisDevice input[data-device-serial][value="ADB-SECOND"]').check()
            expect(picker.locator('[data-device-label]')).to_have_text('已选 2 台设备')
            page.locator('#singleIssueAnalysisId').fill('652654')
            page.locator('#singleIssueAnalysisId').press('Enter')
            expect(page.locator('#singleIssueAnalysisHistory')).to_contain_text('#652654')
            self.assertEqual(submissions, [{
                'issue_id': 652654, 'analysis_mode': 'full',
                'device_serials': ['ADB-OWN', 'ADB-SECOND'],
            }])
        finally:
            page.close()

    def test_single_issue_sends_optional_analysis_hint(self):
        page = self.new_page()
        submissions = []

        def redmine(route):
            if route.request.method == 'POST':
                submissions.append(route.request.post_data_json)
                data = {'run_id': 'hint-fixture', 'issue_id': 652498}
            elif route.request.url.endswith('/daily-brief/runs/hint-fixture'):
                data = {'run': {'run_id': 'hint-fixture', 'status': 'completed'},
                        'issues': [{'issue_id': 652498, 'status': 'completed'}]}
            else:
                data = {}
            route.fulfill(status=200, content_type='application/json', body=json.dumps({'success': True, 'data': data}))

        page.route('**/api/redmine-agent/**', redmine)
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.evaluate("switchTab('daily-brief')")
            page.locator('#singleIssueAnalysisId').fill('652498')
            page.locator('#singleIssueAnalysisHintButton').click()
            hint_modal = page.locator('.single-issue-analysis-hint-modal')
            hint_modal.locator('textarea').fill('Patch is ineffective; verify the runtime value.')
            hint_modal.get_by_text('保存', exact=True).click()
            expect(page.locator('#singleIssueAnalysisHintButton')).to_contain_text('已保存')
            page.locator('#singleIssueAnalysisStart').click()
            expect(page.locator('#singleIssueAnalysisHistory')).to_contain_text('#652498')
            self.assertEqual(submissions, [{
                'issue_id': 652498,
                'analysis_mode': 'full',
                'analysis_hint': 'Patch is ineffective; verify the runtime value.',
            }])
        finally:
            page.close()

    def test_user_status_cards_are_display_only(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            # 统计卡已改为纯展示（与设备/审计页一致）：无点击处理器、
            # 无状态筛选标记，渲染只走 displayUsersList → renderUsersList。
            result = page.evaluate("""() => {
                const fixtures = [
                    {client_id: 'idle-user', status: 'online', local_devices: {devices: []}},
                    {client_id: 'busy-user', status: 'testing', local_devices: {devices: []}}
                ];
                displayUsersList(fixtures);
                const rows = document.getElementById('users-table-body').textContent;
                return {
                    rows,
                    clickHandlers: ['setUsersStatusFilter', 'agentAccessSetStatusFilter']
                        .filter(name => typeof window[name] === 'function'),
                    statusCards: document.querySelectorAll('[data-user-status-card], [data-agent-token-status-card]').length,
                };
            }""")
            self.assertIn('busy-user', result['rows'])
            self.assertIn('idle-user', result['rows'])
            self.assertEqual(result['clickHandlers'], [])
            self.assertEqual(result['statusCards'], 0)
        finally:
            page.close()

    def test_issue_ai_statistics_open_from_the_daily_brief_row(self):
        page = self.new_page()
        page.route("**/api/redmine-agent/**", lambda route: route.fulfill(
            status=200, content_type="application/json", body='{"success":true,"data":{}}',
        ))
        try:
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.wait_for_function("typeof renderDailyBriefInner === 'function'")
            page.evaluate("switchTab('daily-brief')")
            page.wait_for_load_state("networkidle")
            page.evaluate("""() => {
                dailyBriefCache = {
                    run: {run_id: 'statistics-fixture', status: 'completed', report_json: {}},
                    issues: [{issue_id: 101, status: 'completed', result: {}, ai_statistics: {
                        execution_count: 2,
                        tokens: {total_tokens: 6_140_285, input_tokens: 6_085_152, output_tokens: 55_133},
                        timing: {total_duration_ms: 497_000, average_duration_ms: 497_000},
                        gms_tool_call_count: 3,
                        models: [{model_name: 'glm-4.7', execution_count: 2, total_tokens: 6_140_285,
                                  input_tokens: 6_085_152, output_tokens: 55_133}],
                        gms_tools: [{tool_name: 'gms_rt_redmine_issue_fetch', call_count: 3,
                                     succeeded_count: 2, failed_count: 1}],
                        tool_improvement_recommendations: [{
                            tool_name: 'gms_rt_redmine_issue_fetch',
                            message: '1/3 次调用失败；优先补充失败码、参数校验和重试指引。'
                        }]
                    }}]
                };
                document.getElementById('dailyBriefCard').innerHTML = renderDailyBriefInner(dailyBriefCache);
            }""")
            page.locator('#dailyBriefCard').get_by_text('AI 统计', exact=True).click()
            statistics = page.locator('.daily-brief-statistics-modal').last
            expect(statistics).to_be_visible()
            text = statistics.inner_text()
            self.assertIn('总 Tokens', text)
            self.assertIn('总耗时', text)
            self.assertIn('平均耗时', text)
            self.assertIn('8 分 17 秒', text)
            self.assertIn('glm-4.7', text)
            self.assertIn('gms_rt_redmine_issue_fetch', text)
            self.assertIn('失败码', text)
            self.assertEqual(statistics.locator('img').count(), 0)
            self.assertGreaterEqual(statistics.bounding_box()['width'], 1_000)
            self.assertEqual(
                statistics.locator('.daily-brief-stat-table td:nth-child(3)').first.evaluate(
                    '(node) => getComputedStyle(node).whiteSpace'
                ),
                'nowrap',
            )
            self.assertLess(statistics.bounding_box()['height'], 800)
        finally:
            page.close()

    def test_daily_brief_rows_match_single_issue_analysis_buttons(self):
        """晨报行与「Redmine 单号分析」按钮集对齐：重新分析 ↔ 停止分析。"""
        page = self.new_page()
        state = {"run_status": "completed", "issue101": "completed", "issue102": "running"}
        posts = []

        def respond(route):
            url = route.request.url
            if route.request.method == "POST":
                posts.append(url)
                if url.endswith("/cancel"):
                    state["run_status"] = "cancelled"
                    state["issue102"] = "cancelled"
                else:
                    state["run_status"] = "pending"
                    state["issue101"] = "pending"
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"success": True, "data": {
                                  "run_id": "brief-1", "issue_id": 101, "status": "pending"}}))
                return
            data = {
                "run": {"run_id": "brief-1", "brief_date": "2026-09-15",
                        "status": state["run_status"], "report_json": {},
                        "waiting_my_reply_count": 2, "no_reply_3_days_count": 0},
                "issues": [
                    {"issue_id": 101, "subject": "已完成项", "status": state["issue101"], "result": {}},
                    {"issue_id": 102, "subject": "进行中项", "status": state["issue102"], "result": {}},
                ],
            }
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"success": True, "data": data}))

        page.route("**/api/redmine-agent/**", respond)
        try:
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.evaluate("switchTab('daily-brief')")
            page.wait_for_load_state("networkidle")
            card = page.locator("#dailyBriefCard")
            row101 = card.locator(".daily-brief-row", has_text="#101")
            row102 = card.locator(".daily-brief-row", has_text="#102")
            # 基线：完成行有重新分析、运行行有停止分析；公共按钮集与单号分析一致。
            for label in ("查看分析", "打开 Redmine", "AI 统计"):
                expect(row101.get_by_text(label, exact=True)).to_be_visible()
            expect(row101.get_by_text("重新分析", exact=True)).to_be_visible()
            expect(row102.get_by_text("停止分析", exact=True)).to_be_visible()
            page.set_viewport_size({"width": 1440, "height": 900})
            for row in (row101, row102):
                controls = row.locator(".daily-brief-row-actions :is(button, select)")
                self.assertGreater(controls.count(), 0)
                self.assertEqual(controls.evaluate_all(
                    "nodes => nodes.map(node => node.getBoundingClientRect().height)"
                ), [24] * controls.count())
            # 行内重新分析：POST run 精确入口，行翻转为排队中 + 停止分析。
            row101.get_by_text("重新分析", exact=True).click()
            expect(row101.get_by_text("停止分析", exact=True)).to_be_visible()
            self.assertTrue(any(
                url.endswith("/daily-brief/runs/brief-1/issues/101/reanalyze") for url in posts))
            # 行内停止分析：POST run 级取消；收敛为已停止后行回到重新分析。
            row102.get_by_text("停止分析", exact=True).click()
            self.assertTrue(any(url.endswith("/daily-brief/runs/brief-1/cancel") for url in posts))
            expect(row102.get_by_text("重新分析", exact=True)).to_be_visible()
        finally:
            page.close()

    def test_daily_brief_row_full_reanalysis_creates_standalone_run(self):
        """晨报行选「全量」：走 analyze-issue 新建独立 run；晨报行与该独立
        run 状态联动（分析中 + 行级停止指向独立 run）。"""
        page = self.new_page()
        posts = []

        def respond(route):
            url = route.request.url
            if route.request.method == "POST" and url.endswith("/daily-brief/analyze-issue"):
                posts.append(route.request.post_data_json)
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"success": True, "data": {
                                  "run_id": "full-1", "issue_id": 101,
                                  "status": "pending", "queued": True}}))
                return
            if url.endswith("/daily-brief/runs/full-1"):
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"success": True, "data": {
                                  "run": {"run_id": "full-1", "status": "analyzing",
                                          "mode": "issue:101:full:x"},
                                  "issues": [{"issue_id": 101, "status": "running"}]}}))
                return
            data = {
                "run": {"run_id": "brief-1", "brief_date": "2026-09-15", "status": "completed",
                        "report_json": {}, "device_serial": "ADB-OWN", "analysis_hint": ""},
                "issues": [{"issue_id": 101, "subject": "已完成项", "status": "completed",
                            "result": {}}],
            }
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"success": True, "data": data}))

        page.route("**/api/redmine-agent/**", respond)
        try:
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.evaluate("switchTab('daily-brief')")
            page.wait_for_load_state("networkidle")
            card = page.locator("#dailyBriefCard")
            row = card.locator(".daily-brief-row", has_text="#101")
            mode = row.locator("select[data-daily-brief-reanalysis-mode]")
            expect(mode).to_be_visible()
            expect(mode).to_have_value("incremental")
            mode.select_option("full")
            row.get_by_text("重新分析", exact=True).click()
            expect(page.locator("#singleIssueAnalysisHistory")).to_contain_text("#101")
            expect(page.locator("#singleIssueAnalysisHistory")).to_contain_text("分析中")
            # 全量请求带批量 run 的取证上下文（设备）；独立 run 运行中时
            # 晨报行联动显示分析中，行级停止精确指向该独立 run。
            self.assertEqual(posts, [{"issue_id": 101, "analysis_mode": "full",
                                      "device_serial": "ADB-OWN"}])
            expect(row).to_contain_text("分析中")
            expect(row.locator('[data-daily-brief-overlay-stop="full-1"]')).to_have_count(1)
        finally:
            page.close()

    def test_daily_brief_short_content_uses_full_width_without_reserved_scrollbar(self):
        page = self.new_page()
        page.route('**/api/redmine-agent/**', lambda route: route.fulfill(
            status=200, content_type='application/json', body='{"success":true,"data":{}}',
        ))
        try:
            page.set_viewport_size({'width': 1792, 'height': 856})
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.evaluate("switchTab('daily-brief')")
            page.wait_for_function("document.querySelector('#tab-daily-brief').classList.contains('active')")
            layout = page.evaluate("""() => {
                const host = document.getElementById('tab-daily-brief');
                // Use a deterministic short-content state, retaining both actual toolbars.
                document.getElementById('singleIssueAnalysisHistory').replaceChildren();
                document.getElementById('singleIssueAnalysisPagination').replaceChildren();
                document.getElementById('dailyBriefCard').replaceChildren();
                const style = getComputedStyle(host);
                const border = parseFloat(style.borderLeftWidth) + parseFloat(style.borderRightWidth);
                const innerRight = host.getBoundingClientRect().left + host.clientLeft + host.clientWidth;
                const card = host.querySelector('.daily-brief-card');
                const cardRight = card.getBoundingClientRect().right;
                const toolbars = [...host.querySelectorAll('.daily-brief-toolbar')];
                return {
                    gutter: style.scrollbarGutter,
                    reservedWidth: host.offsetWidth - host.clientWidth - border,
                    verticalOverflow: host.scrollHeight - host.clientHeight,
                    horizontalOverflow: host.scrollWidth - host.clientWidth,
                    cardRightGap: innerRight - parseFloat(style.paddingRight) - cardRight,
                    actionsInside: toolbars.every(bar => [...bar.querySelectorAll('button, input:not([type=hidden]), select')]
                        .filter(el => el.getClientRects().length && !el.closest('[hidden]'))
                        .every(el => el.getBoundingClientRect().right <= bar.getBoundingClientRect().right + 1)),
                };
            }""")
            self.assertEqual(layout["gutter"], "auto", layout)
            self.assertLessEqual(layout["reservedWidth"], 1, layout)
            self.assertLessEqual(layout["verticalOverflow"], 1, layout)
            self.assertLessEqual(layout["horizontalOverflow"], 1, layout)
            self.assertAlmostEqual(layout["cardRightGap"], 0, delta=1, msg=str(layout))
            self.assertTrue(layout["actionsInside"], layout)
        finally:
            page.close()

    def test_daily_brief_section_toolbars_stay_visible_while_scrolling(self):
        """滚动晨报 tab：只有当前区块的工具栏吸附在页头下缘（单条常驻）。"""
        page = self.new_page()
        page.route('**/api/redmine-agent/**', lambda route: route.fulfill(
            status=200, content_type='application/json', body='{"success":true,"data":{}}',
        ))
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.set_viewport_size({'width': 1200, 'height': 500})
            page.evaluate("switchTab('daily-brief')")
            page.wait_for_function("document.querySelector('#tab-daily-brief').classList.contains('active')")
            page.evaluate("""() => {
                singleIssueAnalysisHistory = Array.from({length: 12}, (_, index) => ({
                    run: {run_id: 'history-' + index, status: 'completed', started_at: '2026-09-16T10:00:00'},
                    issues: [{issue_id: 650000 + index, subject: 'Issue title ' + index, status: 'completed'}]
                }));
                renderSingleIssueAnalysisHistory();
                // 晨报摘要区给足真实内容：工具栏下方还有多行行卡片，才能滚到吸附点。
                dailyBriefCache = {
                    run: {run_id: 'brief-1', status: 'completed', report_json: {}},
                    issues: Array.from({length: 8}, (_, index) => ({
                        issue_id: 653000 + index, subject: '待回复 ' + index,
                        status: 'completed', result: {},
                    })),
                };
                document.getElementById('dailyBriefCard').innerHTML = renderDailyBriefInner(dailyBriefCache);
            }""")
            header_h = page.evaluate(
                "Math.ceil(document.querySelector('body > header').getBoundingClientRect().height)")
            tab = page.locator('#tab-daily-brief')
            single_bar = page.locator(
                '#tab-daily-brief .daily-brief-single-section .daily-brief-toolbar')
            summary_bar = page.locator('#tab-daily-brief .daily-brief-summary .daily-brief-toolbar')
            # 晨报 tab 自己拥有滚动，吸附点是该容器的内容区上边缘：
            # 页头下缘再加容器自身的页边距，而不是文档坐标 0。
            sticky_edge = tab.evaluate("""node => node.getBoundingClientRect().top
                + node.clientTop + parseFloat(getComputedStyle(node).paddingTop)""")
            tab.evaluate("el => el.scrollTop = el.scrollHeight")
            page.wait_for_timeout(120)
            self.assertEqual(page.evaluate("window.scrollY"), 0)
            self.assertGreater(page.locator('#tab-daily-brief').evaluate("el => el.scrollTop"), 0)
            self.assertEqual(page.locator('#tab-daily-brief').evaluate(
                "el => getComputedStyle(el).scrollbarGutter"), "auto")
            # 深滚到晨报区：摘要工具栏吸附在内容区上边缘；「单号分析」工具栏
            # 随自己的区块滚出视口（top 为负）——同时只有一条工具栏驻留。
            self.assertAlmostEqual(
                summary_bar.evaluate('(node) => node.getBoundingClientRect().top'),
                sticky_edge, delta=1)
            self.assertLess(
                single_bar.evaluate('(node) => node.getBoundingClientRect().top'),
                sticky_edge - 10)
            # 回到顶部：两条工具栏都在自然位置（未被吸附，卡片上沿有间距）。
            page.locator('#tab-daily-brief').evaluate("el => el.scrollTop = 0")
            page.wait_for_timeout(120)
            self.assertGreater(
                single_bar.evaluate('(node) => node.getBoundingClientRect().top'),
                header_h + 5)
            self.assertGreater(
                summary_bar.evaluate('(node) => node.getBoundingClientRect().top'),
                header_h + 10)
            # 卡片是 clip 裁切（不产生滚动容器），工具栏 sticky 才能生效。
            self.assertEqual(
                page.locator('.daily-brief-card').evaluate(
                    '(node) => getComputedStyle(node).overflow'),
                'clip')
        finally:
            page.close()

    def test_dynamic_category_is_rendered_as_text_on_repeated_updates(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof updateCategorySelect === 'function'")
            payload = '\"><img src=x onerror="window.categoryInjected=true">'
            result = page.evaluate("""name => {
                categorizedTools = { [name]: [] };
                currentCategory = 'all';
                updateCategorySelect();
                updateCategorySelect();
                const select = document.getElementById('tool-category');
                return { count: select.options.length, value: select.options[0].value,
                    text: select.options[0].textContent, htmlNodes: select.querySelectorAll('img').length,
                    injected: Boolean(window.categoryInjected) };
            }""", payload)
            self.assertEqual(result["count"], 1)
            self.assertEqual(result["value"], payload)
            self.assertIn(payload, result["text"])
            self.assertEqual(result["htmlNodes"], 0)
            self.assertFalse(result["injected"])
        finally:
            page.close()

    def test_long_brief_modal_actions_reachable_on_small_screens(self):
        page = self.new_page()
        page.route("**/api/redmine-agent/**", lambda route: route.fulfill(
            status=200, content_type="application/json", body='{"success":true,"data":{}}',
        ))
        try:
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.wait_for_function("typeof renderDailyBriefInner === 'function'")
            page.evaluate("switchTab('daily-brief')")
            page.wait_for_load_state("networkidle")
            page.evaluate("""() => {
                dailyBriefCache = {
                    run: { run_id: 'fixture', brief_date: '2026-09-15', status: 'completed', report_json: {} },
                    issues: [{ issue_id: 101, subject: 'LongSubject'.repeat(80), status: 'completed',
                        result: {problem_summary: '需要补充日志', suggested_solution: '复现并上传 bugreport',
                            result_format: 'kkagent_markdown', evidence_gate: {analysis_mode: 'diagnostic'},
                            detailed_report: '长报告'.repeat(700) + '\\n```\\n' + 'log'.repeat(500) + '\\n```'} }]
                };
                document.getElementById('dailyBriefCard').innerHTML = renderDailyBriefInner(dailyBriefCache);
            }""")
            for width in (360, 390, 768, 1440):
                page.set_viewport_size({"width": width, "height": 800})
                page.locator('#dailyBriefCard [data-click="showDailyBriefIssue"]').click()
                modal = page.locator('[id^="singleIssueAnalysisModal-"].show')
                expect(modal).to_be_visible()
                if width >= 1000:
                    header_bottom = page.locator('body > header').bounding_box()['y'] + page.locator('body > header').bounding_box()['height']
                    reader_box = modal.locator('.daily-brief-modal').bounding_box()
                    self.assertAlmostEqual(reader_box['x'], 8, delta=1)
                    self.assertAlmostEqual(reader_box['y'], header_bottom, delta=1)
                    self.assertAlmostEqual(reader_box['width'], width - 16, delta=1)
                    self.assertAlmostEqual(reader_box['height'], 800 - header_bottom - 6, delta=1)
                self.assertEqual(modal.locator('.daily-brief-section-md summary').count(), 0)
                self.assertEqual(modal.locator('details').count(), 0)
                self.assertEqual(modal.locator('[data-daily-brief-save-case]').count(), 0)
                self.assertNotIn('结构化明细', modal.inner_text())
                title = modal.locator('.daily-brief-modal-title')
                self.assertEqual(title.evaluate('(node) => getComputedStyle(node).whiteSpace'), 'nowrap')
                self.assertEqual(title.evaluate('(node) => getComputedStyle(node).flexDirection'), 'row')
                self.assertEqual(
                    modal.locator('.daily-brief-modal-subject').evaluate(
                        '(node) => getComputedStyle(node).whiteSpace'
                    ),
                    'nowrap',
                )
                close = modal.locator('.modal-close')
                self.assertEqual(
                    close.evaluate('(node) => getComputedStyle(node).fontSize'),
                    '12px' if width < 760 else '14px',
                )
                footer_button = modal.locator('.daily-brief-modal-footer button').first
                self.assertEqual(
                    footer_button.evaluate('(node) => getComputedStyle(node).height'),
                    '40px' if width <= 760 else '24px',
                )
                action = modal.locator('[data-click="openSingleIssueAnalysisTimeline"]')
                for control in (close, action):
                    control.scroll_into_view_if_needed()
                    box = control.bounding_box()
                    self.assertGreaterEqual(box["x"], 0)
                    self.assertLessEqual(box["x"] + box["width"], width + 1)
                    self.assertLessEqual(box["y"] + box["height"], 801)
                close.click()
                expect(modal).to_have_count(0)
        finally:
            page.close()
