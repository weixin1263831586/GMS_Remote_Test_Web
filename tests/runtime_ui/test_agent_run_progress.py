"""Completed workflow cards must render terminal status without a false wait."""

from tests.runtime_ui.harness import RuntimeUiHarness


class RuntimeAgentRunProgressTests(RuntimeUiHarness):
    def test_steps_follow_latest_without_interrupting_history_review(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.locator("#agent-steps").wait_for(state="visible")
            result = page.evaluate("""() => {
                const panel = document.getElementById('agent-steps');
                const steps = Array.from({length: 30}, (_, i) => ({
                    title: 'Step ' + i, status: 'done',
                    detail: 'Execution detail '.repeat(8),
                }));
                const render = (sessionId = 'follow-test') => renderAgentSteps({
                    session_id: sessionId, status: 'running', steps,
                });
                const atBottom = () => panel.scrollHeight - panel.clientHeight - panel.scrollTop <= 2;
                render();
                const overflow = panel.scrollHeight > panel.clientHeight;
                const initial = atBottom();
                steps.push({title: 'Latest', status: 'running', detail: 'New detail '.repeat(8)});
                render();
                const appended = atBottom();
                steps[steps.length - 1].detail = 'Updated detail '.repeat(80);
                render();
                const updated = atBottom();
                panel.scrollTop = 0;
                steps.push({title: 'Another step', status: 'done'});
                render();
                const historyPreserved = panel.scrollTop === 0 && !atBottom();
                panel.scrollTop = panel.scrollHeight;
                steps.push({title: 'Resumed following', status: 'running'});
                render();
                const resumed = atBottom();
                panel.scrollTop = 0;
                render('different-session');
                const switched = atBottom();
                renderAgentSteps({session_id: 'different-session', status: 'idle', steps: []});
                return {overflow, initial, appended, updated, historyPreserved, resumed, switched,
                        cleared: panel.scrollTop === 0};
            }""")
            assert all(result.values()), result
        finally:
            page.close()

    def test_redmine_main_step_owns_latest_state_after_read_only_queries(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.locator("#agent-steps").wait_for(state="visible")
            result = page.evaluate("""() => {
                const main = {id: 'main', title: 'Redmine #664457 分析', status: 'running',
                    created_at: '2026-11-30T09:09:41Z',
                    data: {redmine_run_id: 'run-1', redmine_issue_id: 664457}};
                const steps = [main,
                    {id: 'recovery', title: '任务监控恢复', status: 'running',
                     created_at: '2026-11-30T09:14:45Z',
                     data: {kind: 'agent_recovery_monitor', redmine_run_id: 'run-1'}},
                    {id: 'plan', title: 'Agent 规划', status: 'done',
                     created_at: '2026-11-30T09:18:08Z'},
                    {id: 'query', title: '按 run_id 查询 Redmine 工单分析的进度和结果', status: 'done',
                     detail: 'Redmine #664457：正在分析。', created_at: '2026-11-30T09:18:17Z',
                     data: {kind: 'redmine_status_query', queried_run_id: 'run-1'}}];
                const session = {session_id: 'redmine-status', status: 'monitoring', steps,
                    active_run: {redmine_run_id: 'run-1', redmine_step_id: 'main'}};
                const last = () => document.querySelector('#agent-steps .agent-step:last-child');
                renderAgentSteps(session);
                const running = last().dataset.status === 'running'
                    && last().textContent.includes('Redmine #664457 分析');
                const queryLabel = document.getElementById('agent-steps').textContent.includes('已查询');
                const noRecoveryCard = !document.getElementById('agent-steps').textContent.includes('任务监控恢复');
                session.active_run.monitor_recovering = true;
                session.active_run.monitor_step_id = 'main';
                renderAgentSteps(session);
                const recovering = last().textContent.includes('恢复监控中')
                    && last().textContent.includes('Redmine #664457 分析')
                    && last().textContent.includes('已进行');
                delete session.active_run.monitor_recovering;
                delete session.active_run.monitor_step_id;
                renderAgentSteps(session);
                const reconnected = !last().textContent.includes('恢复监控中')
                    && last().textContent.includes('进行中');
                const unchanged = steps[0] === main && steps[3].id === 'query';
                main.status = 'done';
                main.finished_at = '2026-11-30T09:20:00Z';
                session.active_run = null;
                session.status = 'idle';
                session.steps = steps.filter(step => step.id !== 'recovery');
                renderAgentSteps(session);
                const terminal = last().dataset.status === 'done'
                    && last().textContent.includes('Redmine #664457 分析');
                session.steps.push({title: '后续独立操作', status: 'done',
                    created_at: '2026-11-30T09:21:00Z'});
                renderAgentSteps(session);
                const laterTask = last().textContent.includes('后续独立操作');
                return {running, queryLabel, noRecoveryCard, recovering, reconnected, unchanged, terminal, laterTask};
            }""")
            assert all(result.values()), result
        finally:
            page.close()

    def test_all_step_types_follow_activity_and_terminal_order(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.locator("#agent-steps").wait_for(state="visible")
            result = page.evaluate("""() => {
                const plan = {id: 'plan', title: 'Agent 规划', status: 'running',
                    detail: '正在规划第 3 步', activity_seq: 4};
                const search = {id: 'search', title: '搜索知识空间', status: 'done', activity_seq: 2};
                const review = {id: 'review', title: '证据复核', status: 'warning', activity_seq: 3};
                const steps = [plan, search, review];
                const session = {session_id: 'generic-order', status: 'thinking', steps};
                const order = () => agentExecutionSteps(session).map(s => s.id).join(',');
                renderAgentSteps(session);
                const activeLast = order() === 'search,review,plan'
                    && document.querySelector('#agent-steps .agent-step:last-child').textContent.includes('Agent 规划');
                plan.status = 'done';
                plan.activity_seq = 5;
                plan.duration_seconds = 18;
                session.status = 'idle';
                renderAgentSteps(session);
                const completedLast = order() === 'search,review,plan';
                steps.push({id: 'next', title: '下一轮任务', status: 'running', activity_seq: 6});
                const nextTurn = order() === 'search,review,plan,next';
                const unchanged = steps[0] === plan && steps[1] === search;
                steps.unshift({id: 'legacy', title: '历史任务', status: 'done'});
                const mixedHistory = order() === 'legacy,search,review,plan,next';
                const first = beginAgentMutation();
                const second = beginAgentMutation();
                const staleIgnored = !isCurrentAgentRequest(first) && isCurrentAgentRequest(second);
                finishAgentMutation(first);
                const newerStillPending = agentMutationPending === second;
                finishAgentMutation(second);
                invalidateAgentRequests();
                const switchedIgnored = !isCurrentAgentRequest(second);
                return {activeLast, completedLast, nextTurn, unchanged, mixedHistory, staleIgnored, newerStillPending, switchedIgnored};
            }""")
            assert all(result.values()), result
        finally:
            page.close()

    def test_cancelled_step_rejects_late_poll_snapshot(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.locator("#agent-steps").wait_for(state="visible")
            result = page.evaluate("""async () => {
                const originalFetch = window.GmsApi.requestRaw;
                const running = {session_id: 'step-race', status: 'thinking', messages: [],
                    steps: [{id: 'plan', title: 'Agent 规划', status: 'running', detail: '等待模型'}]};
                const cancelled = {...running, status: 'cancelled',
                    steps: [{...running.steps[0], status: 'warning', detail: '已取消本轮规划'}]};
                let release;
                let pollCalls = 0;
                const response = session => ({ok: true, json: async () => ({success: true, data: {session}})});
                window.GmsApi.requestRaw = (url, options) => {
                    if (String(url).endsWith('/api/agent/sessions/step-race/cancel')) {
                        return Promise.resolve(response(cancelled));
                    }
                    if (String(url).endsWith('/api/agent/sessions/step-race')) {
                        pollCalls += 1;
                        return new Promise(resolve => {release = () => resolve(response(running));});
                    }
                    return originalFetch(url, options);
                };
                try {
                    invalidateAgentRequests();
                    const cancelBtn = document.getElementById('agent-cancel-btn');
                    const idleDisabled = Boolean(cancelBtn && cancelBtn.disabled && !cancelBtn.classList.contains('btn-danger-quiet'));
                    renderAgentSession(running);
                    const activeEnabled = Boolean(cancelBtn && !cancelBtn.disabled && cancelBtn.classList.contains('btn-danger-quiet'));
                    const pending = fetchAgentSession();
                    await fetchAgentSession();
                    await cancelAgentSession();
                    release();
                    await pending;
                    const card = document.querySelector('#agent-steps .agent-step:last-child');
                    const cancelledDisabled = Boolean(cancelBtn && cancelBtn.disabled && !cancelBtn.classList.contains('btn-danger-quiet'));
                    const unwindingCancelledDisabled = !isAgentSessionCancellable({...cancelled, agent_thinking: true, agent_image_busy: true});
                    return {singleFlight: pollCalls === 1,
                        idleDisabled,
                        activeEnabled,
                        cancelledDisabled,
                        unwindingCancelledDisabled,
                        cancelled: agentCurrentSession.status === 'cancelled',
                        terminal: card.dataset.status === 'warning' && card.textContent.includes('已取消本轮规划'),
                        noPolling: agentPollTimer === null};
                } finally {
                    window.GmsApi.requestRaw = originalFetch;
                    stopAgentPolling();
                    invalidateAgentRequests();
                }
            }""")
            assert all(result.values()), result
        finally:
            page.close()

    def test_agent_times_follow_browser_timezone(self):
        page = self.new_page()
        try:
            devtools = page.context.new_cdp_session(page)
            devtools.send('Emulation.setTimezoneOverride', {'timezoneId': 'America/Los_Angeles'})
            self.goto_shell(page)
            result = page.evaluate("""() => {
                const timestamp = '2026-11-10T07:47:15.123456Z';
                renderAgentMessages({messages: [{role: 'assistant', content: '工作流已完成',
                    created_at: timestamp}]});
                renderAgentSteps({status: 'done', steps: [{title: 'ATS 工作流结束', status: 'done',
                    data: {automation_run_id: 'ats_time', progress: {status: 'completed', updated_at: timestamp}}
                }]});
                return {
                    message: document.querySelector('.agent-time').textContent,
                    run: document.querySelector('.agent-run-stage-time').textContent,
                    unqualified: Number.isNaN(parseTimestampMillis('2026-11-10T15:47:15')),
                    offset: formatAgentTime('2026-11-10T15:47:15+08:00'),
                    midnight: formatAgentTime('2026-11-10T16:00:00Z'),
                    empty: formatAgentTime(''), invalid: formatAgentTime('invalid'),
                    sameInstant: parseTimestampMillis('2026-11-10T15:47:15+08:00')
                        === parseTimestampMillis('2026-11-10T07:47:15Z'),
                    activity: formatAgentStepDetail({data: {redmine_run_id: 'run-1'},
                        detail: '最近活动：2026-11-10T07:47:15Z'}),
                };
            }""")
            assert result == {
                'message': '23:47:15', 'run': '23:47:15', 'unqualified': True,
                'offset': '23:47:15', 'midnight': '08:00:00', 'empty': '', 'invalid': '',
                'sameInstant': True,
                'activity': '最近活动：23:47:15',
            }
        finally:
            page.close()

    def test_agent_prose_timestamps_render_and_export_in_browser_timezone(self):
        page = self.new_page()
        try:
            devtools = page.context.new_cdp_session(page)
            devtools.send('Emulation.setTimezoneOverride', {'timezoneId': 'Asia/Shanghai'})
            self.goto_shell(page)
            result = page.evaluate("""() => {
                const raw = '开始时间 2026-11-30T09:09:41Z（工单 attempt 启动 09:17:56Z），结束时间 2026-11-30T23:00:00+00:00';
                const wall = '统计生成时间 `2026-12-02T10:12:41`，客户最后回复时间 2026-10-23T03:31:58';
                const source = raw + '\\n\\n' + wall + '\\n\\n原始日志：\\n```\\n2026-11-30T09:09:41Z\\n```';
                const messages = [{role: 'assistant', content: source}, {role: 'user', content: raw}];
                renderAgentMessages({session_id: 'time-test', messages});
                const assistant = document.querySelector('.agent-message.assistant .agent-answer');
                const user = document.querySelector('.agent-message.user .agent-message-body');
                return {
                    visible: assistant.querySelector('p').textContent,
                    wall: assistant.querySelectorAll('p')[1].textContent,
                    inlineWall: assistant.querySelector('p code').textContent,
                    wallExport: formatAgentMessageContent(messages[0]).split('\\n\\n')[1],
                    wallStep: formatAgentStepDetail({data: {kind: 'redmine_status_query'}, detail: wall}),
                    wallProtected: formatAgentProseTimestamps('https://example.test/2026-12-02T10:12:41 / report-2026-12-02T10:12:41 / `date 2026-12-02T10:12:41`'),
                    code: assistant.querySelector('pre code').textContent,
                    user: user.textContent === raw,
                    raw: messages[0].content === source,
                    exported: formatAgentMessageContent(messages[0]).split('\\n')[0],
                    unchanged: formatAgentProseTimestamps('09:17:56Z / 2026-11-30 17:09:41 / https://example.test/2026-11-30T09:09:41Z'),
                    offset: formatAgentProseTimestamps('2026-11-30T17:09:41+08:00'),
                    step: formatAgentStepDetail({data: {kind: 'redmine_status_query'}, detail: raw}),
                };
            }""")
            expected = '开始时间 2026-11-30 17:09:41（工单 attempt 启动 17:17:56），结束时间 2026-12-01 07:00:00'
            assert result == {
                'wall': '统计生成时间 2026-12-02 10:12:41，客户最后回复时间 2026-10-23 03:31:58',
                'inlineWall': '2026-12-02 10:12:41',
                'wallExport': '统计生成时间 `2026-12-02 10:12:41`，客户最后回复时间 2026-10-23 03:31:58',
                'wallStep': '统计生成时间 `2026-12-02 10:12:41`，客户最后回复时间 2026-10-23 03:31:58',
                'wallProtected': 'https://example.test/2026-12-02T10:12:41 / report-2026-12-02T10:12:41 / `date 2026-12-02T10:12:41`',
                'visible': expected, 'code': '2026-11-30T09:09:41Z\n', 'user': True, 'raw': True,
                'exported': expected, 'step': expected, 'offset': '2026-11-30 17:09:41',
                'unchanged': '09:17:56Z / 2026-11-30 17:09:41 / https://example.test/2026-11-30T09:09:41Z',
            }
        finally:
            page.close()

    def test_timestamped_summary_and_raw_evidence_in_multiple_timezones(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            cdp = page.context.new_cdp_session(page)
            for zone, expected, summer in (
                ('Asia/Shanghai', '2026-12-02 07:59:58', '2026-07-01 20:00:00'),
                ('UTC', '2026-12-01 23:59:58', '2026-07-01 12:00:00'),
                ('America/Los_Angeles', '2026-12-01 15:59:58', '2026-07-01 05:00:00'),
                ('Asia/Tokyo', '2026-12-02 08:59:58', '2026-07-01 21:00:00'),
                ('Asia/Kolkata', '2026-12-02 05:29:58', '2026-07-01 17:30:00'),
            ):
                with self.subTest(zone=zone):
                    cdp.send('Emulation.setTimezoneOverride', {'timezoneId': zone})
                    result = page.evaluate("""() => {
                        const raw = '2026-12-01T23:59:58Z';
                        const wall = '2026-12-02T10:12:41';
                        const summary = {detail: '统计时间：' + raw,
                            data: {kind: 'timestamped_summary'}};
                        const legacy = {detail: 'Redmine 统计结果（未回复阈值 3 天）：' + wall};
                        const audit = {detail: '安全审计日志 1 条： [' + raw + '] user'};
                        return {
                            message: formatAgentMessageContent({role: 'assistant', content: raw}),
                            step: formatAgentStepDetail(summary),
                            legacy: formatAgentStepDetail(legacy),
                            audit: formatAgentStepDetail(audit),
                            rawStep: formatAgentStepDetail({detail: raw}),
                            user: formatAgentMessageContent({role: 'user', content: raw}),
                            source: summary.detail,
                            wall: formatAgentProseTimestamps(wall),
                            fractional: formatLocalTimestamp('2026-12-01T23:59:58.123456789Z'),
                            offset: formatLocalTimestamp('2026-12-02T07:59:58+08:00'),
                            summer: formatLocalTimestamp('2026-07-01T12:00:00Z'),
                            date: formatLocalTimestamp('2026-12-01'),
                            invalid: formatLocalTimestamp('invalid', {fallback: '-'}),
                        };
                    }""")
                    self.assertEqual(result, {
                        'message': expected, 'step': '统计时间：' + expected,
                        'legacy': 'Redmine 统计结果（未回复阈值 3 天）：2026-12-02 10:12:41',
                        'audit': '安全审计日志 1 条： [' + expected + '] user',
                        'rawStep': '2026-12-01T23:59:58Z', 'user': '2026-12-01T23:59:58Z',
                        'source': '统计时间：2026-12-01T23:59:58Z',
                        'wall': '2026-12-02 10:12:41',
                        'fractional': expected, 'offset': expected, 'summer': summer,
                        'date': '2026-12-01', 'invalid': '-',
                    })
        finally:
            page.close()

    def test_download_card_updates_bytes_speed_and_percent(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""() => {
                const progress = {status: 'artifact_fetching', artifact_download: {
                    total_bytes: 4 * 1024**3, downloaded_bytes: 1024**3, bytes_per_second: 20 * 1024**2,
                }};
                const render = () => renderAgentSteps({status: 'running', steps: [{
                    title: '创建 ATS 工作流', status: 'running',
                    data: {automation_run_id: 'ats_download', progress},
                }]});
                render();
                const before = document.getElementById('agent-steps').textContent;
                progress.artifact_download.downloaded_bytes = 2 * 1024**3;
                render();
                const steps = document.getElementById('agent-steps');
                return {before, after: steps.textContent, bars: steps.querySelectorAll('progress').length};
            }""")
            assert '固件下载中' in result['before']
            assert '25.0%' in result['before']
            assert '50.0%' in result['after']
            assert '2 GB / 4 GB' in result['after']
            assert '20 MB/s' in result['after']
            assert result['bars'] == 1
        finally:
            page.close()

    def test_ats_download_progress_survives_repeated_navigation(self):
        page = self.new_page()
        try:
            for _ in range(2):
                page.goto(self.base_url + '/automation?tab=runs', wait_until='domcontentloaded')
                page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
                result = page.evaluate("""() => {
                    const download = {total_bytes: 4 * 1024**3, downloaded_bytes: 2 * 1024**3,
                        bytes_per_second: 20 * 1024**2};
                    renderLiveProgress({artifact_download: download});
                    return {text: document.getElementById('automation-live-progress').textContent,
                        label: statusLabel('artifact_fetching'),
                        bars: document.querySelectorAll('#automation-live-progress progress').length,
                        unsafe: renderArtifactDownload({total_bytes: '<script>', downloaded_bytes: 1})};
                }""")
                assert result['label'] == '固件下载中'
                assert '50.0%' in result['text']
                assert '2.00 GiB / 4.00 GiB' in result['text']
                assert '20.0 MiB/s' in result['text']
                assert result['bars'] == 1
                assert result['unsafe'] == ''
                self.goto_shell(page)
        finally:
            page.close()

    def test_terminal_card_with_legacy_status_does_not_wait_for_reporting(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            text = page.evaluate("""() => {
                renderAgentSteps({status: 'error', steps: [{
                    title: 'ATS 工作流结束', status: 'error', detail: '固件缺失',
                    data: {automation_run_id: 'ats_test', status: 'flash_failed'},
                }]});
                return document.getElementById('agent-steps').textContent;
            }""")
            assert '刷机失败' in text
            assert '等待状态上报' not in text
            assert '刷机失败：失败' not in text
        finally:
            page.close()

    def test_failed_run_reason_is_visible_and_escaped(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""() => {
                renderAgentSteps({status: 'error', steps: [{
                    title: '创建 ATS 工作流', status: 'error',
                    detail: '原因：<script>unsafe</script> missing image',
                    data: {automation_run_id: 'ats_test', progress: {status: 'flash_failed'}},
                }]});
                const steps = document.getElementById('agent-steps');
                return {text: steps.textContent, scripts: steps.querySelectorAll('script').length};
            }""")
            assert 'missing image' in result['text']
            assert result['scripts'] == 0
        finally:
            page.close()

    def test_incomplete_workflow_and_quick_actions_render_cleanly(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.locator("#agent-steps").wait_for(state="visible")
            result = page.evaluate("""() => {
                renderAgentSession({
                    session_id: 'ui-phase4-check',
                    status: 'warning',
                    steps: [{
                        title: '创建 ATS 工作流',
                        status: 'done',
                        detail: 'Run ats_ui_1 · 当前阶段：测试中 · 实时进展：[Test] BtPerformanceTest PASS',
                    }, {
                        title: 'ATS 工作流结束',
                        status: 'warning',
                        detail: 'Run ats_ui_1 → completed；测试结果不完整（已完成 0/1 个模块）',
                        data: {automation_run_id: 'ats_ui_1', status: 'completed', outcome: 'incomplete'},
                    }],
                    messages: [{
                        id: 'msg-inc',
                        role: 'assistant',
                        kind: 'text',
                        content: '工作流 ats_ui_1 流程已结束（completed），但测试结果不完整（已完成 0/1 个模块）。',
                        data: {
                            automation_run_id: 'ats_ui_1',
                            status: 'completed',
                            outcome: 'incomplete',
                            report_timestamp: '2026.12.30_16.00.00_0001',
                            quick_actions: [
                                {label: '仅重测失败用例', action: 'automation_retry_failed_cases', params: {run_id: 'ats_ui_1'}},
                                {label: '重跑流水线', action: 'automation_run_retry', params: {run_id: 'ats_ui_1'}},
                                {label: '打开报告分析', page: 'reports', params: {report_timestamp: '2026.12.30_16.00.00_0001'}},
                            ],
                        },
                    }],
                });
                const stepsText = document.getElementById('agent-steps').textContent;
                const msgButtons = Array.from(document.querySelectorAll('#agent-chat-messages .agent-actions button'))
                    .map(btn => btn.textContent.trim());
                const warningSteps = document.querySelectorAll('#agent-steps .agent-step[data-status="warning"]').length;
                return {stepsText, msgButtons, warningSteps};
            }""")
            assert '测试结果不完整' in result['stepsText']
            assert result['warningSteps'] == 1
            assert '仅重测失败用例' in result['msgButtons']
            assert '重跑流水线' in result['msgButtons']
            assert '打开报告分析' in result['msgButtons']
        finally:
            page.close()

    def test_step_durations_use_clock_format(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.locator("#agent-steps").wait_for(state="visible")
            result = page.evaluate("""() => {
                const startIso = new Date(Date.now() - 452 * 1000).toISOString();
                renderAgentSteps({
                    session_id: 'clock-format-check',
                    status: 'running',
                    steps: [
                        {id: 's0', title: '零秒步骤', status: 'done', duration_seconds: 0, created_at: startIso},
                        {id: 's1', title: '一秒步骤', status: 'done', duration_seconds: 1, created_at: startIso},
                        {id: 's2', title: '分钟步骤', status: 'done', duration_seconds: 452, created_at: startIso},
                        {id: 's3', title: '小时步骤', status: 'done', duration_seconds: 3905, created_at: startIso},
                        {id: 's4', title: '进行中步骤', status: 'running', started_at: startIso, created_at: startIso},
                    ],
                });
                const nodes = Array.from(document.querySelectorAll('#agent-steps .agent-step-duration'));
                return nodes.map(el => ({
                    text: el.textContent.trim(),
                    liveFormat: el.dataset.liveElapsedFormat || '',
                    livePrefix: el.dataset.liveElapsedPrefix || '',
                }));
            }""")
            assert [row['text'] for row in result[:4]] == [
                '耗时 00:00',
                '耗时 00:01',
                '耗时 07:32',
                '耗时 1h 05m',
            ], result
            assert result[4]['liveFormat'] == 'clock', result
            assert result[4]['livePrefix'] == '已进行 ', result
            assert result[4]['text'].startswith('已进行 07:3'), result

            shared = page.evaluate("""() => {
                const now = Date.now();
                return {
                    dur0: formatDuration(0),
                    durSec: formatDuration(452),
                    durHr: formatDuration(3905),
                    durMsShort: formatDuration(450, {unit: 'ms', style: 'ms'}),
                    durMsLong: formatDuration(125000, {unit: 'ms', style: 'ms'}),
                    liveClock: window.GmsLiveClock.format(3905),
                    latSmall: formatLatencyMs(122),
                    latLarge: formatLatencyMs(1234),
                    latEmpty: formatLatencyMs(null),
                    relJustNow: formatRelativeTime(new Date(now - 5000).toISOString()),
                    relMins: formatRelativeTime(new Date(now - 3 * 60000).toISOString()),
                    relHours: formatRelativeTime(new Date(now - 2 * 3600000).toISOString()),
                    relOld: formatRelativeTime('2026-01-15T08:05:00+08:00'),
                    hm: formatLocalTimestamp('2026-12-02T07:59:58+08:00', {precision: 'hour_minute', timeZone: 'Asia/Shanghai'}),
                    shortDt: formatLocalTimestamp('2026-12-02T07:59:58+08:00', {precision: 'short_datetime', timeZone: 'Asia/Shanghai'}),
                };
            }""")
            assert shared['dur0'] == '00:00', shared
            assert shared['durSec'] == '07:32', shared
            assert shared['durHr'] == '1h 05m', shared
            assert shared['durMsShort'] == '450 ms', shared
            assert shared['durMsLong'] == '02:05', shared
            assert shared['liveClock'] == '1h 05m', shared
            assert shared['latSmall'] == '122 ms', shared
            assert shared['latLarge'] == '1,234 ms', shared
            assert shared['latEmpty'] == '—', shared
            assert shared['relJustNow'] == '刚刚', shared
            assert shared['relMins'] == '3分钟前', shared
            assert shared['relHours'] == '2小时前', shared
            assert len(shared['relOld']) == 11 and '-' in shared['relOld'], shared
            assert shared['hm'] == '07:59', shared
            assert shared['shortDt'] == '12-02 07:59', shared
        finally:
            page.close()
