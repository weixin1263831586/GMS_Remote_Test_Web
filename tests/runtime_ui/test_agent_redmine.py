"""A Redmine background analysis returns progress and evidence to the same chat."""

import base64
import json
import os
from pathlib import Path

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeAgentRedmineTests(RuntimeUiHarness):
    def test_analysis_step_click_opens_exact_redmine_run_without_resubmission(self):
        page = self.new_page()
        page.set_viewport_size({"width": 1792, "height": 856})
        requests = []
        delayed = []
        run_id = "linked-run-1"
        issue_id = 664457

        def redmine(route):
            url = route.request.url
            requests.append((route.request.method, url))
            data = {}
            if url.endswith("/runs/" + run_id):
                if not delayed:
                    delayed.append(route)
                    return
                data = {"run": {"run_id": run_id, "status": "analyzing"},
                        "issues": [{"issue_id": issue_id, "subject": "认证BTS测试不过", "status": "analyzing"}]}
            elif "/events?" in url:
                data = {"events": [{"sequence": 1, "event_type": "progress", "summary": "实时取证",
                                    "created_at": "2026-11-30T08:00:00Z"}],
                        "next_sequence": 1, "run_status": "analyzing", "terminal": False}
            elif url.endswith("/daily-brief/latest"):
                data = {"run": {}, "issues": []}
            route.fulfill(content_type="application/json", body=json.dumps({"success": True, "data": data}))

        page.route("**/api/redmine-agent/**", redmine)
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.locator("#agent-steps").wait_for(state="visible")
            page.evaluate("""() => renderAgentSteps({
                session_id: 'link-test', status: 'monitoring',
                active_run: {redmine_run_id: 'linked-run-1', redmine_step_id: 'analysis'},
                steps: [{id: 'analysis', title: 'Redmine #664457 分析', status: 'running', detail: '正在取证',
                         data: {redmine_run_id: 'linked-run-1', redmine_issue_id: 664457}},
                        {title: 'Agent 规划', status: 'done', detail: '本轮规划已结束'},
                        {title: '按 run_id 查询 Redmine 工单分析的进度和结果', status: 'done',
                         detail: 'Redmine #664457：正在分析。',
                         data: {kind: 'redmine_status_query', queried_run_id: 'linked-run-1'}}]
            })""")
            expect(page.locator("#agent-steps .agent-step").last).to_contain_text("Redmine #664457 分析")
            target = os.getenv("GMS_UI_PREVIEW_DIR")
            if target:
                out = Path(target)
                out.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(out / "assistant-redmine-active-step.png"))
            page.locator("#agent-steps").get_by_role("button", name="查看 Redmine #664457 分析").click()
            outer = page.locator("#agent-redmine-analysis-modal")
            expect(outer.locator(".modal-embedded-loading")).to_be_visible()
            expect(outer.get_by_role("status", name="正在加载分析…")).to_be_visible()
            expect(outer.locator(".modal-close")).to_be_visible()
            expect(outer.locator("iframe")).to_be_hidden()
            expect(outer).to_have_attribute("aria-busy", "true")
            for _ in range(100):
                if delayed:
                    break
                page.wait_for_timeout(50)
            assert len(delayed) == 1
            if target:
                page.screenshot(path=str(Path(target) / "assistant-redmine-analysis-loading.png"))
            delayed[0].fulfill(content_type="application/json", body=json.dumps({"success": True, "data": {
                "run": {"run_id": run_id, "status": "analyzing"},
                "issues": [{"issue_id": issue_id, "subject": "认证BTS测试不过", "status": "analyzing"}],
            }}))
            expect(outer.locator("iframe")).to_be_visible()
            expect(outer.locator(".modal-embedded-loading")).to_have_count(0)
            frame = page.frame_locator("#agent-redmine-analysis-frame")
            expect(page.locator("#page-agent")).to_be_visible()
            expect(frame.locator("#tab-daily-brief")).to_have_count(0)
            expect(frame.locator(".daily-brief-analysis-overlay")).to_be_visible()
            expect(frame.locator(".daily-brief-analysis-overlay")).to_contain_text("正在分析")
            expect(frame.locator(".daily-brief-analysis-overlay")).to_contain_text("实时取证")
            expect(page.locator("#agent-redmine-analysis-modal > .modal-content")).to_have_count(0)
            expect(page.locator("#agent-redmine-analysis-modal > iframe.modal-workspace")).to_have_count(1)
            frame.locator(".daily-brief-analysis-overlay .tech-frame[data-frame-ready='true']").wait_for(state="visible")
            geometry = frame.locator(".daily-brief-analysis-overlay").evaluate("""overlay => {
                const panel = overlay.querySelector('.modal-content');
                const header = panel.querySelector('.modal-header').getBoundingClientRect();
                const body = panel.querySelector('.modal-body').getBoundingClientRect();
                const footer = panel.querySelector('.modal-buttons').getBoundingClientRect();
                const box = panel.getBoundingClientRect();
                const style = getComputedStyle(overlay);
                const root = document.documentElement;
                const svg = panel.querySelector(':scope > .tech-frame');
                const edge = svg.getBoundingClientRect();
                return {
                    fills: Math.abs(box.left) < 1 && Math.abs(box.top) < 1
                        && Math.abs(box.right - root.clientWidth) < 1 && Math.abs(box.bottom - root.clientHeight) < 1,
                    noViewportGutter: root.clientWidth === innerWidth && root.clientHeight === innerHeight
                        && getComputedStyle(root).scrollbarGutter === 'auto',
                    visibleFrame: edge.left >= -1 && edge.top >= -1
                        && edge.right <= root.clientWidth + 1 && edge.bottom <= root.clientHeight + 1,
                    singleFrame: panel.querySelectorAll(':scope > .tech-frame').length === 1,
                    transparent: style.backgroundColor === 'rgba(0, 0, 0, 0)' && style.backdropFilter === 'none',
                    separated: header.bottom <= body.top + 1 && body.bottom <= footer.top + 1,
                };
            }""")
            if target:
                page.screenshot(path=str(out / "assistant-redmine-analysis-modal.png"))
                (out / "assistant-redmine-analysis-geometry.json").write_text(
                    json.dumps(geometry, ensure_ascii=False, indent=2), encoding="utf-8",
                )
            assert all(geometry.values()), geometry
            # A bounding box alone cannot detect a painted SVG edge clipped by
            # the iframe's viewport. Inspect actual Chromium screenshot pixels.
            image = page.locator("#agent-redmine-analysis-frame").screenshot(scale="css")
            # Use the theme's resolved SVG stroke color for the pixel check.
            edges = page.evaluate("""async encoded => {
                const frame = document.getElementById('agent-redmine-analysis-frame');
                const svg = frame.contentDocument
                    .querySelector('.daily-brief-analysis-overlay .modal-content > .tech-frame');
                const stroke = getComputedStyle(svg).stroke;
                if (!CSS.supports('color', stroke)) throw new Error(`Invalid frame stroke ${stroke}`);
                const canvas = document.createElement('canvas');
                const ctx = canvas.getContext('2d');
                ctx.fillStyle = stroke;
                ctx.fillRect(0, 0, 1, 1);
                const target = ctx.getImageData(0, 0, 1, 1).data;
                const image = new Image();
                image.src = 'data:image/png;base64,' + encoded;
                await image.decode();
                canvas.width = image.width;
                canvas.height = image.height;
                ctx.drawImage(image, 0, 0);
                const {width, height} = canvas;
                const data = ctx.getImageData(0, 0, width, height).data;
                // Subpixel coverage blends the stroke with the panel background.
                const stroked = (x, y) => {
                    const i = (y * width + x) * 4;
                    return Math.abs(data[i] - target[0]) <= 24
                        && Math.abs(data[i + 1] - target[1]) <= 24
                        && Math.abs(data[i + 2] - target[2]) <= 24;
                };
                const coverage = right => {
                    let count = 0;
                    const start = Math.floor(height * .2), end = Math.floor(height * .8);
                    for (let y = start; y < end; y++) {
                        for (let offset = 0; offset < 5; offset++) {
                            if (stroked(right ? width - 1 - offset : offset, y)) {
                                count++;
                                break;
                            }
                        }
                    }
                    return count / (end - start);
                };
                return {left: coverage(false), right: coverage(true)};
            }""", base64.b64encode(image).decode("ascii"))
            assert edges["left"] > .9 and edges["right"] > .9, edges
            self.assertTrue(any("/runs/linked-run-1/issues/664457/events?" in url for _, url in requests))
            self.assertTrue(all(method == "GET" for method, _ in requests))
            frame.locator(".daily-brief-analysis-overlay").get_by_role("button", name="关闭", exact=True).last.click()
            expect(page.locator("#agent-redmine-analysis-modal")).to_have_count(0)
            expect(page.locator("#page-agent")).to_be_visible()
            expect(page.locator("#agent-steps")).to_contain_text("Redmine #664457 分析")
            self.assertTrue(all(method == "GET" for method, _ in requests))
        finally:
            page.close()

    def test_analysis_progress_and_report_render_in_the_original_session(self):
        page = self.new_page()
        session_id = 'redmine-analysis-session'
        issued = []
        polls = []
        timestamp = '2026-11-12T09:00:00Z'
        message = '分析 https://redmine.example.test/issues/661332'
        report = '工单 #661332 分析完成：kernel_vendor.log 已作为普通日志取证。'

        def session(complete=False, running=False):
            return {
                'session_id': session_id, 'status': 'idle' if complete else 'monitoring',
                'agent_backend': {'mode': 'kkagent', 'state': 'ready'},
                'active_run': None if complete else {'redmine_run_id': 'run-1', 'redmine_issue_id': 661332},
                'messages': [
                    {'id': 'user-1', 'role': 'user', 'content': message, 'created_at': timestamp},
                    {'id': 'queued-1', 'role': 'assistant', 'content': '已提交 Redmine #661332 分析，正在跟踪任务进度。',
                     'created_at': timestamp},
                ] + ([{'id': 'report-1', 'role': 'assistant', 'created_at': timestamp,
                       'content': report + '\n<svg onload="window.redmineInjected=true"></svg>',
                       'data': {'redmine_run_id': 'run-1', 'redmine_issue_id': 661332}}] if complete else []),
                'steps': [{'id': 'analysis-step', 'title': 'Redmine #661332 分析',
                           'status': 'done' if complete else 'running',
                           'detail': '分析完成' if complete else '正在取证和分析' if running else '排队中',
                           'created_at': timestamp, 'data': {'redmine_run_id': 'run-1'}}],
            }

        def chat(route):
            issued.append(route.request.post_data_json)
            route.fulfill(content_type='application/json', body=json.dumps({'success': True, 'data': {'session': session()}}))

        def poll(route):
            polls.append(route.request.url)
            route.fulfill(content_type='application/json', body=json.dumps({
                'success': True, 'data': {'session': session(complete=len(polls) > 1, running=True)},
            }))

        try:
            page.route('**/api/agent/chat', chat)
            page.route(f'**/api/agent/sessions/{session_id}', poll)
            page.route('**/api/agent/sessions', lambda route: route.fulfill(
                content_type='application/json', body='{"success":true,"data":{"sessions":[]}}'))
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.locator('#agent-input').fill(message)
            page.locator('#page-agent').get_by_role('button', name='发送', exact=True).click()
            expect(page.locator('#agent-steps')).to_contain_text('排队中')
            expect(page.locator('#agent-steps')).to_contain_text('正在取证和分析')
            expect(page.locator('#agent-chat-messages')).to_contain_text(report)
            expect(page.locator('.agent-step[data-status="done"]')).to_have_count(1)
            expect(page.locator('#agent-chat-messages [onload]')).to_have_count(0)
            self.assertFalse(page.evaluate('Boolean(window.redmineInjected)'))
            self.assertEqual(len(issued), 1)
            self.assertEqual(issued[0]['message'], message)
            self.assertTrue(all(url.endswith(session_id) for url in polls))
            expect(page.locator('#agent-chat-messages')).not_to_contain_text('Missing issue_url')
        finally:
            page.close()
