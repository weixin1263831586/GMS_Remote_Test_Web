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
                    legacy: formatAgentTime('2026-11-10T15:47:15'),
                    offset: formatAgentTime('2026-11-10T15:47:15+08:00'),
                    midnight: formatAgentTime('2026-11-10T16:00:00Z'),
                    empty: formatAgentTime(''), invalid: formatAgentTime('invalid'),
                    sameInstant: parseTimestampMillis('2026-11-10T15:47:15', {legacyOffset: '+08:00'})
                        === parseTimestampMillis('2026-11-10T07:47:15Z'),
                    activity: formatAgentStepDetail({data: {redmine_run_id: 'run-1'},
                        detail: '最近活动：2026-11-10T07:47:15Z'}),
                };
            }""")
            assert result == {
                'message': '23:47:15', 'run': '23:47:15', 'legacy': '23:47:15',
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
                const source = raw + '\\n\\n原始日志：\\n```\\n2026-11-30T09:09:41Z\\n```';
                const messages = [{role: 'assistant', content: source}, {role: 'user', content: raw}];
                renderAgentMessages({session_id: 'time-test', messages});
                const assistant = document.querySelector('.agent-message.assistant .agent-answer');
                const user = document.querySelector('.agent-message.user .agent-message-body');
                return {
                    visible: assistant.querySelector('p').textContent,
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
                'visible': expected, 'code': '2026-11-30T09:09:41Z', 'user': True, 'raw': True,
                'exported': expected, 'step': expected, 'offset': '2026-11-30 17:09:41',
                'unchanged': '09:17:56Z / 2026-11-30 17:09:41 / https://example.test/2026-11-30T09:09:41Z',
            }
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
                page.wait_for_function("document.body.dataset.automationReady === 'true'")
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
