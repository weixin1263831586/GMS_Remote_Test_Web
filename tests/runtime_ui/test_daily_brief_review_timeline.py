"""Browser regressions for Redmine analysis timelines and reader modals."""

import json
from datetime import datetime, timedelta, timezone

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class DailyBriefTimelineUiTests(RuntimeUiHarness):
    def test_live_timeline_opens_at_latest_and_respects_manual_scroll(self):
        page = self.new_page()

        def respond(route):
            if "/events?" in route.request.url:
                events = [{
                    "sequence": index, "event_type": "progress", "stage": "kkagent",
                    "summary": f"实时进展 {index}", "created_at": "2026-11-30T08:00:00Z",
                } for index in range(1, 91)]
                data = {"events": events, "next_sequence": 90,
                        "run_status": "analyzing", "terminal": False}
            else:
                data = {}
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"success": True, "data": data}))

        page.route("**/api/redmine-agent/**", respond)
        try:
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.wait_for_function("typeof showAnalysisTimelineModal === 'function'")
            page.evaluate("showAnalysisTimelineModal('scroll-fixture', 652654, {})")
            page.wait_for_function("""() => {
                const box = document.getElementById(analysisTimelineState.modalId + '-timeline');
                const body = box && box.closest('.daily-brief-modal-body');
                return body && box.textContent.includes('实时进展 90')
                    && body.scrollHeight > body.clientHeight
                    && body.scrollTop > 0
                    && body.scrollHeight - body.clientHeight - body.scrollTop < 3;
            }""")
            positions = page.evaluate("""() => {
                clearTimeout(analysisTimelineState.timer);
                const box = document.getElementById(analysisTimelineState.modalId + '-timeline');
                const body = box.closest('.daily-brief-modal-body');
                const append = (sequence) => {
                    analysisTimelineState.events.push({
                        sequence, event_type: 'progress', stage: 'kkagent',
                        summary: '实时进展 ' + sequence,
                    });
                    renderAnalysisTimelineBox();
                };
                body.scrollTop = 80;
                const before = body.scrollTop;
                append(91);
                const after = body.scrollTop;
                body.scrollTop = body.scrollHeight;
                append(92);
                const gap = body.scrollHeight - body.clientHeight - body.scrollTop;
                return {before, after, gap};
            }""")
            self.assertGreater(positions["before"], 0)
            self.assertAlmostEqual(positions["before"], positions["after"], delta=2)
            self.assertLess(positions["gap"], 3)
        finally:
            page.close()

    def test_redmine_analysis_timestamps_follow_browser_timezone(self):
        page = self.new_page()
        try:
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.wait_for_function("typeof issueSessionTimelineTime === 'function'")
            cdp = page.context.new_cdp_session(page)
            for zone, full, clock in (
                ("Asia/Shanghai", "2026-12-01 02:19:25", "02:19:25"),
                ("America/Los_Angeles", "2026-11-30 10:19:25", "10:19:25"),
                ("UTC", "2026-11-30 18:19:25", "18:19:25"),
                ("Asia/Tokyo", "2026-12-01 03:19:25", "03:19:25"),
            ):
                with self.subTest(zone=zone):
                    cdp.send("Emulation.setTimezoneOverride", {"timezoneId": zone})
                    rendered = page.evaluate("""() => {
                        const timestamp = '2026-11-30T18:19:25.069723115+00:00';
                        return {
                            timeline: issueSessionTimelineTime(timestamp),
                            session: issueSessionTime(timestamp),
                            event: formatRedmineAnalysisTime(timestamp, 'time'),
                            zulu: issueSessionTimelineTime('2026-11-30T18:19:25Z'),
                            offset: issueSessionTimelineTime('2026-12-01T02:19:25+08:00'),
                            legacy: issueSessionTimelineTime('2026-11-30T16:19:25'),
                            invalid: issueSessionTimelineTime('invalid'),
                            empty: issueSessionTimelineTime(''),
                            schedule: formatLocalTimestamp(timestamp, {timeZone: 'Asia/Shanghai'}),
                            calendar: formatLocalTimestamp('2026-11-30'),
                            summer: formatLocalTimestamp('2026-07-01T12:00:00Z',
                                {timeZone: 'America/Los_Angeles'}),
                        };
                    }""")
                    self.assertEqual(rendered, {
                        "timeline": full, "session": full, "event": clock,
                        "zulu": full, "offset": full, "legacy": "2026-11-30 16:19:25",
                        "invalid": "invalid", "empty": "",
                        "schedule": "2026-12-01 02:19:25", "calendar": "2026-11-30",
                        "summer": "2026-07-01 05:00:00",
                    })
        finally:
            page.close()

    def test_running_issue_view_opens_live_timeline_and_switches_to_report(self):
        """运行中的分析：时间线增量轮询 → 终态后原地切换最终报告。"""
        page = self.new_page()
        state = {
            "sequence": 0,
            "events": [
                {"sequence": 1, "event_type": "analysis_started", "stage": "", "tool_name": "",
                 "status": "", "summary": "开始分析 #652654", "duration_ms": 0, "created_at": "2026-09-16T10:00:00"},
                {"sequence": 2, "event_type": "tool_started", "stage": "preflight",
                 "tool_name": "gms_rt_redmine_issue_fetch", "status": "",
                 "summary": "gms_rt_redmine_issue_fetch(issue_id=652654)", "duration_ms": 0,
                 "created_at": "2026-09-16T10:00:05"},
            ],
            "run_status": "analyzing",
        }

        def respond(route):
            url = route.request.url
            if "/events" in url:
                after = int(url.split("after_sequence=")[1].split("&")[0])
                if state["sequence"] < 2:
                    # 前两轮：仍在分析，时间线先渲染并完成实时态断言；终态
                    # 留给第三轮，避免报告原地切换吃掉断言窗口。
                    state["sequence"] += 1
                else:
                    # 第三轮轮询：推进到终态，触发原地切换。
                    state["events"] = state["events"] + [
                        {"sequence": 3, "event_type": "tool_completed", "stage": "preflight",
                         "tool_name": "gms_rt_redmine_issue_fetch", "status": "success",
                         "summary": "gms_rt_redmine_issue_fetch(issue_id=652654)", "duration_ms": 841,
                         "created_at": "2026-09-16T10:00:06"},
                        {"sequence": 4, "event_type": "analysis_completed", "stage": "",
                         "tool_name": "", "status": "success", "summary": "分析完成", "duration_ms": 0,
                         "created_at": "2026-09-16T10:05:00"},
                    ]
                    state["run_status"] = "completed"
                payload = {
                    "events": [event for event in state["events"] if event["sequence"] > after],
                    "next_sequence": state["events"][-1]["sequence"],
                    "run_status": state["run_status"],
                    "terminal": state["run_status"] in ("completed", "failed", "cancelled", "partial"),
                }
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"success": True, "data": payload}))
                return
            if url.endswith("/daily-brief/runs/timeline-fixture"):
                data = {"run": {"run_id": "timeline-fixture", "status": "completed", "mode": "issue:652654:full:x"},
                        "issues": [{"issue_id": 652654, "subject": "自动亮度异常", "status": "completed",
                                    "result": {"detailed_report": "# 最终结论\n\n已修复"}}]}
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"success": True, "data": data}))
                return
            if url.endswith("/daily-brief/issue-analyses?limit=30"):
                route.fulfill(status=200, content_type="application/json", body='{"success":true,"data":{"items":[]}}')
                return
            route.fulfill(status=200, content_type="application/json", body='{"success":true,"data":{}}')

        page.route("**/api/redmine-agent/**", respond)
        try:
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.wait_for_function("typeof showAnalysisTimelineModal === 'function'")
            page.evaluate("switchTab('daily-brief')")
            page.evaluate(
                "showAnalysisTimelineModal('timeline-fixture', 652654, {subject: '自动亮度异常'})"
            )
            timeline = page.locator('[id^="analysisTimelineModal-"] .analysis-timeline')
            expect(timeline).to_contain_text("读取 Redmine 工单详情 issue_id=652654")
            expect(timeline.locator(".analysis-timeline-tool").first).to_have_text("gms_rt_redmine_issue_fetch")
            # 终态到达后：时间线原地切换为最终报告（不关弹框重开），轮询停止，
            # 停止按钮随收尾移除；「查看报告 / 查看过程」可互相切换。
            # 终态在第三轮轮询（约 5s）才注入，给 10s 窗口避免贴边抖动。
            expect(page.locator(".analysis-timeline-final")).to_contain_text("已修复", timeout=10_000)
            expect(page.locator('[data-analysis-timeline-stop]')).to_have_count(0)
            self.assertIsNone(page.evaluate("analysisTimelineState.timer"))
            self.assertTrue(page.evaluate("analysisTimelineState.terminal"))
            # 用 .modal 前缀限定根节点，避免 [id^=] 同时命中 -title/-timeline/-meta 子元素。
            modal = page.locator('.modal[id^="analysisTimelineModal-"]')
            # 终态默认报告视图，单切换按钮显示「查看过程」，关闭按钮固定最右。
            toggle = modal.locator('[data-analysis-timeline-toggle]')
            expect(toggle).to_be_visible()
            self.assertEqual(toggle.inner_text(), '查看过程')
            # 报告视图标题是「分析总结」，不带「已结束」徽标（徽标只属过程视图）。
            report_title = modal.locator('.modal-title').inner_text()
            self.assertIn('分析总结', report_title)
            self.assertNotIn('已结束', report_title)
            footer_buttons = modal.locator('.modal-buttons > button')
            self.assertEqual(
                footer_buttons.last.evaluate('(node) => node.textContent'), '关闭')
            toggle.click()
            expect(page.locator('[id^="analysisTimelineModal-"] .analysis-timeline')).to_contain_text('分析完成')
            expect(toggle).to_have_text('查看报告')
            # 同一工具的 started/completed 合并为一行（完成翻转 ✓ 并补耗时），
            # 不再出现「同名动作占两行」的重复。
            tool_rows = timeline.locator('.analysis-timeline-item', has_text='读取 Redmine 工单详情')
            self.assertEqual(tool_rows.count(), 1)
            expect(tool_rows.first).to_contain_text('0.8s')
            # 切回过程视图：标题恢复「执行过程 + 徽标」。
            self.assertIn('执行过程', modal.locator('.modal-title').inner_text())
            toggle.click()
            expect(page.locator(".analysis-timeline-final")).to_contain_text("已修复")
            expect(toggle).to_have_text('查看过程')
            self.assertIn('分析总结', modal.locator('.modal-title').inner_text())
        finally:
            page.close()

    def test_queued_live_modal_title_follows_run_status(self):
        """排队中的实时弹框：标题从「⏳ 排队中」起步，run_status 流转到
        analyzing 后标题自动切换「🔵 正在分析」，不能全程停留在「正在分析」
        与正文「排队中，等待 Worker 领取任务…」自相矛盾。
        """
        page = self.new_page()
        polls = {"count": 0}

        def respond(route):
            url = route.request.url
            if "/events" in url:
                polls["count"] += 1
                if polls["count"] <= 2:
                    # 前两轮：Worker 尚未领取，队列排队中，无任何事件。
                    payload = {"events": [], "next_sequence": 0,
                               "run_status": "pending", "terminal": False}
                else:
                    payload = {"events": [{"sequence": 1, "event_type": "analysis_started",
                                           "stage": "", "tool_name": "", "status": "",
                                           "summary": "开始分析 #652654", "duration_ms": 0,
                                           "created_at": "2026-09-16T10:00:00"},
                                          {"sequence": 2, "event_type": "session_started",
                                           "stage": "kkagent", "tool_name": "", "status": "",
                                           "summary": "session_id=ee9b5efe-2967-4a92",
                                           "duration_ms": 0,
                                           "created_at": "2026-09-16T10:00:01"}],
                               "next_sequence": 2, "run_status": "analyzing",
                               "terminal": False}
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"success": True, "data": payload}))
                return
            route.fulfill(status=200, content_type="application/json", body='{"success":true,"data":{}}')

        page.route("**/api/redmine-agent/**", respond)
        try:
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.wait_for_function("typeof showAnalysisTimelineModal === 'function'")
            page.evaluate("switchTab('daily-brief')")
            page.evaluate(
                "showAnalysisTimelineModal('queued-fixture', 652654, {subject: '自动亮度异常'})"
            )
            modal = page.locator('.modal[id^="analysisTimelineModal-"]')
            # 初始 DOM（首轮轮询前）：排队前缀 + 排队空态正文。
            title = modal.locator('.modal-title')
            expect(title).to_contain_text('排队中')
            self.assertNotIn('正在分析', title.inner_text())
            expect(modal.locator('.analysis-timeline')).to_contain_text(
                '排队中，等待 Worker 领取任务')
            # run_status 流转到 analyzing 后标题自动跟随（约两轮轮询）。
            expect(title).to_contain_text('正在分析', timeout=15_000)
            self.assertNotIn('排队中', title.inner_text())
            expect(modal.locator('.analysis-timeline')).to_contain_text('开始分析')
            # session_started 不再裸显 session_id，只给一行友好提示。
            expect(modal.locator('.analysis-timeline')).to_contain_text(
                'AI 取证会话已启动')
            self.assertNotIn('session_id=', modal.locator('.analysis-timeline').inner_text())
        finally:
            page.close()

    def test_live_session_tail_refreshes_mutable_last_turn_without_new_events(self):
        """实时会话追尾不能把 truncated=false 当终态；同一回合的
        tool_result 回挂后，即使 Controller 没有新进度事件也要刷新。
        """
        page = self.new_page()
        session_requests = []
        event_requests = []

        def respond(route):
            url = route.request.url
            if "/events" in url:
                event_requests.append(url)
                events = [] if len(event_requests) > 1 else [{
                    "sequence": 1, "event_type": "session_started", "stage": "kkagent",
                    "tool_name": "", "status": "", "summary": "session_id=sess-live",
                    "duration_ms": 0, "created_at": "2026-09-24T10:00:00",
                }]
                payload = {
                    "events": events, "next_sequence": 1,
                    "run_status": "analyzing", "terminal": False,
                }
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"success": True, "data": payload}))
                return
            if "/session?" in url:
                session_requests.append(url)
                completed = len(session_requests) > 1
                tool = {"kind": "tool_use", "tool_call_id": "c1",
                        "tool_name": "gms_rt_redmine_journals", "tool_input": "{}"}
                if completed:
                    tool["result"] = {"is_error": False, "output": "done"}
                payload = {
                    "format": "turns-v1", "turns": [{
                        "sequence": 0, "kind": "assistant", "role": "assistant",
                        "created_at": "2026-09-24T10:00:01", "blocks": [tool],
                    }],
                    "offset": 0, "returned": 1, "next_offset": 1,
                    "total_turns": 1, "truncated": False,
                }
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"success": True, "data": payload}))
                return
            route.fulfill(status=200, content_type="application/json",
                          body='{"success":true,"data":{}}')

        page.route("**/api/redmine-agent/**", respond)
        try:
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.evaluate("switchTab('daily-brief')")
            page.evaluate(
                "showAnalysisTimelineModal('live-session-fixture', 652654, {})"
            )
            tool = page.locator(
                '.modal[id^="analysisTimelineModal-"] .analysis-session-tool'
            )
            expect(tool).to_contain_text("✓", timeout=8_000)
            self.assertGreaterEqual(len(session_requests), 2)
            # 第二次从最后一个可变回合回退重读，所以 offset 仍为 0。
            self.assertIn("offset=0", session_requests[1])
            modal_id = page.evaluate("analysisTimelineState.modalId")
            page.evaluate(f"removeDynamicModal({json.dumps(modal_id)})")
        finally:
            page.close()

    def test_history_timeline_replays_completed_run_without_polling(self):
        """历史回看：终态 run 完整时间线 + 终态徽标，不轮询，可切到报告。"""
        page = self.new_page()
        event_requests = []

        def respond(route):
            url = route.request.url
            if "/events" in url:
                event_requests.append(url)
                events = [
                    {"sequence": 1, "event_type": "analysis_started", "stage": "", "tool_name": "",
                     "status": "", "summary": "开始分析 #652654", "duration_ms": 0,
                     "created_at": "2026-09-16T10:00:00"},
                    {"sequence": 2, "event_type": "tool_started", "stage": "preflight",
                     "tool_name": "gms_rt_redmine_issue_fetch", "status": "",
                     "summary": "gms_rt_redmine_issue_fetch(issue_id=652654)", "duration_ms": 0,
                     "created_at": "2026-09-16T10:00:05"},
                    {"sequence": 3, "event_type": "analysis_completed", "stage": "", "tool_name": "",
                     "status": "success", "summary": "分析完成", "duration_ms": 0,
                     "created_at": "2026-09-16T10:05:00"},
                ]
                after = int(url.split("after_sequence=")[1].split("&")[0])
                payload = {
                    "events": [event for event in events if event["sequence"] > after],
                    "next_sequence": 3,
                    "run_status": "completed",
                    "terminal": True,
                }
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"success": True, "data": payload}))
                return
            if url.endswith("/daily-brief/runs/history-fixture"):
                data = {"run": {"run_id": "history-fixture", "status": "completed",
                                "mode": "issue:652654:full:x", "finished_at": "2026-09-16T10:05:00"},
                        "issues": [{"issue_id": 652654, "subject": "自动亮度异常", "status": "completed",
                                    "result": {"detailed_report": "# 历史结论\n\n已回看"}}]}
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"success": True, "data": data}))
                return
            route.fulfill(status=200, content_type="application/json", body='{"success":true,"data":{}}')

        page.route("**/api/redmine-agent/**", respond)
        try:
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.wait_for_function("typeof showAnalysisTimelineModal === 'function'")
            page.evaluate("switchTab('daily-brief')")
            page.evaluate(
                "showAnalysisTimelineModal('history-fixture', 652654, "
                "{subject: '自动亮度异常', history: true})"
            )
            modal = page.locator('.modal[id^="analysisTimelineModal-"]')
            timeline = modal.locator('.analysis-timeline')
            expect(timeline).to_contain_text("读取 Redmine 工单详情 issue_id=652654")
            expect(timeline.locator(".analysis-timeline-tool").first).to_have_text("gms_rt_redmine_issue_fetch")
            expect(modal.locator(".analysis-timeline-stage")).to_contain_text("Controller 证据预采集")
            expect(timeline).to_contain_text("分析完成")
            # 历史模式：标题带终态徽标，无停止按钮，默认停留完整时间线。
            self.assertIn("已结束", modal.locator(".modal-title").inner_text())
            self.assertEqual(modal.locator('[data-analysis-timeline-stop]').count(), 0)
            toggle = modal.locator('[data-analysis-timeline-toggle]')
            expect(toggle).to_be_visible()
            self.assertEqual(toggle.inner_text(), "查看报告")
            # 完整时间线一次性取完：只有一轮 after_sequence=0 请求，之后无轮询。
            page.wait_for_timeout(3200)
            self.assertEqual(len(event_requests), 1)
            self.assertIn("after_sequence=0", event_requests[0])
            # 切到报告再切回过程：同一个按钮只换文案，位置不跳动；
            # 关闭按钮始终固定在 footer 最右。
            footer_close = modal.locator('.modal-buttons [data-analysis-timeline-close]')
            toggle_box_before = toggle.bounding_box()
            self.assertGreater(
                footer_close.bounding_box()['x'], toggle_box_before['x'] + 10,
                '关闭按钮应始终位于切换按钮右侧')
            toggle.click()
            expect(page.locator(".analysis-timeline-final")).to_contain_text("已回看")
            self.assertEqual(toggle.inner_text(), "查看过程")
            # 标题跟随视图：报告视图「分析总结」，切回过程恢复「执行过程」+ 徽标。
            self.assertIn("分析总结", modal.locator(".modal-title").inner_text())
            self.assertNotIn("执行过程", modal.locator(".modal-title").inner_text())
            toggle_box_after = toggle.bounding_box()
            # 只换文案不换位置：x/y 允许亚像素抖动。
            self.assertAlmostEqual(toggle_box_after['x'], toggle_box_before['x'], delta=1)
            self.assertAlmostEqual(toggle_box_after['y'], toggle_box_before['y'], delta=1)
            toggle.click()
            expect(timeline).to_contain_text("分析完成")
            self.assertEqual(toggle.inner_text(), "查看报告")
            self.assertIn("执行过程", modal.locator(".modal-title").inner_text())
        finally:
            page.close()

    def test_report_modal_offers_execution_history_entry_within_retention(self):
        """报告弹框入口：30 天内终态 run 可回看过程，超期按钮禁用。"""
        page = self.new_page()
        recent_finished = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
        expired_finished = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec="seconds")

        def respond(route):
            url = route.request.url
            if url.endswith("/daily-brief/issue-analyses?limit=30"):
                data = {"items": [
                    {"run": {"run_id": "saved-history-1", "status": "completed",
                             "finished_at": recent_finished},
                     "issues": [{"issue_id": 652001, "subject": "近期完成", "status": "completed",
                                 "result": {"detailed_report": "近期报告"}}]},
                    {"run": {"run_id": "saved-history-2", "status": "completed",
                             "finished_at": expired_finished},
                     "issues": [{"issue_id": 652002, "subject": "早已过期", "status": "completed",
                                 "result": {"detailed_report": "过期报告"}}]},
                ]}
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"success": True, "data": data}))
                return
            if "/events" in url:
                payload = {
                    "events": [{"sequence": 1, "event_type": "analysis_completed", "stage": "",
                                "tool_name": "", "status": "success", "summary": "分析完成",
                                "duration_ms": 0, "created_at": recent_finished}],
                    "next_sequence": 1, "run_status": "completed", "terminal": True,
                }
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"success": True, "data": payload}))
                return
            if url.endswith("/daily-brief/runs/saved-history-1"):
                data = {"run": {"run_id": "saved-history-1", "status": "completed",
                                "mode": "issue:652001:full:x", "finished_at": recent_finished},
                        "issues": [{"issue_id": 652001, "subject": "近期完成", "status": "completed",
                                    "result": {"detailed_report": "近期报告"}}]}
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"success": True, "data": data}))
                return
            route.fulfill(status=200, content_type="application/json", body='{"success":true,"data":{}}')

        page.route("**/api/redmine-agent/**", respond)
        try:
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.evaluate("switchTab('daily-brief')")
            history = page.locator('#singleIssueAnalysisHistory')
            expect(history).to_contain_text('#652001')
            # 30 天内：报告弹框上的「执行过程」可点，进入历史时间线（不闪切报告）。
            page.locator('article[data-single-issue-id="652001"]').get_by_text('查看分析', exact=True).click()
            modal = page.locator('.daily-brief-modal').last
            expect(modal).to_contain_text('近期报告')
            modal.get_by_text('执行过程', exact=True).click()
            timeline = page.locator('.modal[id^="analysisTimelineModal-"]')
            expect(timeline.locator('.analysis-timeline')).to_contain_text('分析完成')
            self.assertIn('已结束', timeline.locator('.modal-title').inner_text())
            self.assertEqual(timeline.locator('.analysis-timeline-final').count(), 0)
            # 报告弹框被时间线弹框替换而非叠加：只剩一个弹框，关一次即可。
            expect(page.locator('.modal.show')).to_have_count(1)
            timeline.locator('.modal-close').click()
            expect(page.locator('.modal.show')).to_have_count(0)
            # 超期（>30 天）：按钮禁用并提示已清理。
            page.locator('article[data-single-issue-id="652002"]').get_by_text('查看分析', exact=True).click()
            expired_modal = page.locator('.daily-brief-modal').last
            expect(expired_modal).to_contain_text('过期报告')
            expired_button = expired_modal.get_by_text('执行过程', exact=True)
            expect(expired_button).to_be_disabled()
        finally:
            page.close()

    def test_reader_modal_keeps_page_header_pinned_on_scrolled_page(self):
        """滚动后打开阅读器弹框：页签栏固定在视口顶部。

        晨报 tab 自己拥有滚动，页头始终停在顶部；阅读器弹框按页头高度下移，
        顶部不会露出被裁切的正文。关闭后弹框不再持有页面的滚动状态。
        """
        page = self.new_page()
        page.route('**/api/redmine-agent/**', lambda route: route.fulfill(
            status=200, content_type='application/json', body='{"success":true,"data":{}}',
        ))
        try:
            page.goto(f'{self.base_url}/redmine-agent', wait_until='domcontentloaded')
            page.set_viewport_size({'width': 1200, 'height': 500})
            page.evaluate("switchTab('daily-brief')")
            page.evaluate("""() => {
                singleIssueAnalysisHistory = Array.from({length: 9}, (_, index) => ({
                    run: {run_id: 'history-' + index, status: 'completed', started_at: '2026-09-16T10:00:00'},
                    issues: [{issue_id: 650000 + index, subject: 'Issue title ' + index, status: 'completed'}]
                }));
                renderSingleIssueAnalysisHistory();
            }""")
            baseline_overflow = page.evaluate(
                "getComputedStyle(document.documentElement).overflowY")
            tab = page.locator('#tab-daily-brief')
            tab.evaluate("el => el.scrollTop = 300")
            self.assertGreater(
                tab.evaluate("el => el.scrollTop"), 0, '前置条件：页面应处于滚动状态')
            page.locator('#singleIssueAnalysisHistory article').first.get_by_text(
                '查看分析', exact=True).click()
            modal = page.locator('.daily-brief-analysis-overlay').last
            expect(modal).to_be_visible()
            geometry = page.evaluate("""() => {
                const header = document.querySelector('body > header');
                const reader = document.querySelector('.daily-brief-analysis-overlay .daily-brief-modal');
                return {headerTop: header.getBoundingClientRect().top,
                        headerBottom: header.getBoundingClientRect().bottom,
                        readerTop: reader.getBoundingClientRect().top};
            }""")
            # 页签栏固定在顶部，弹框从页头下缘开始，顶部不露正文。
            self.assertAlmostEqual(geometry['headerTop'], 0, delta=1)
            self.assertAlmostEqual(geometry['readerTop'], geometry['headerBottom'], delta=1)
            page.evaluate("""() => window.EmbeddedModalController.remove(
                document.querySelector('.daily-brief-analysis-overlay').id)""")
            expect(page.locator('.daily-brief-analysis-overlay')).to_have_count(0)
            # 关闭后不残留弹框对页面的滚动锁定，文档滚动模型与打开前一致。
            self.assertFalse(
                page.evaluate("document.documentElement.classList.contains('modal-open')"))
            self.assertEqual(
                page.evaluate("getComputedStyle(document.documentElement).overflowY"),
                baseline_overflow)
            self.assertAlmostEqual(
                page.evaluate("document.querySelector('body > header').getBoundingClientRect().top"),
                0, delta=1)
        finally:
            page.close()

    def test_timeline_polling_stops_after_modal_close(self):
        """关闭弹框后：abort 在途请求、自检弹框已移除并停止轮询调度。

        清理遵循页面既有的 isConnected 检查模式：轮询循环在下一拍发现
        弹框节点被移除后自行退出（ModalManager 仍是显示控制的唯一所有者）。
        """
        page = self.new_page()
        release_route = {"handler": None}
        events_after_close = {"count": 0}

        def respond(route):
            url = route.request.url
            if "/events" in url:
                # 挂起首个事件请求，模拟慢响应：关闭弹框时应被 abort。
                if release_route["handler"] is None:
                    release_route["handler"] = route
                else:
                    events_after_close["count"] += 1
                    route.fulfill(status=200, content_type="application/json",
                                  body='{"success":true,"data":{"events":[],"next_sequence":0,'
                                       '"run_status":"analyzing","terminal":false}}')
                return
            route.fulfill(status=200, content_type="application/json", body='{"success":true,"data":{}}')

        page.route("**/api/redmine-agent/**", respond)
        try:
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.wait_for_function("typeof showAnalysisTimelineModal === 'function'")
            page.evaluate("switchTab('daily-brief')")
            page.evaluate("showAnalysisTimelineModal('timeline-fixture', 652654, {})")
            page.wait_for_timeout(300)
            self.assertIsNotNone(release_route["handler"])
            modal_id = page.evaluate("analysisTimelineState.modalId")
            page.evaluate(f"removeDynamicModal({json.dumps(modal_id)})")
            # 关闭后放行挂起请求：abort 语义 → 轮询发现弹框已移除并退出。
            release_route["handler"].abort("connectionreset")
            page.wait_for_function("analysisTimelineState.runId === ''")
            self.assertIsNone(page.evaluate("analysisTimelineState.timer"))
            page.wait_for_timeout(3200)
            self.assertEqual(events_after_close["count"], 0)
        finally:
            page.close()
