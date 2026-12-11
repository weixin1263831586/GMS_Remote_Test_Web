"""私人助理 会话目录（多会话管理）运行时回归。

覆盖三栏工作台：
- 会话列表侧栏：目录渲染、当前会话高亮、搜索过滤、切换、删除；
- 运行中会话禁止删除；导出空会话给出可见提示；
- 任务对话头部承载引擎/模型状态，与执行步骤头部保持 48px 等高；
- Controller 真实重启 + 页面强刷后对话记录保留（落盘恢复）。
"""

import json
import os
import subprocess
import sys
import time
from urllib.request import urlopen

from tests.runtime_ui.harness import REPO_ROOT, RuntimeUiHarness, expect


DIRECTORY_FIXTURE = [
    {
        "session_id": "sid-run", "title": "跑 CtsWifiTestCases 并 retry", "status": "running",
        "updated_at": "2026-11-12T03:05:00+00:00",
        "created_at": "2026-11-12T03:00:00+00:00", "active": True,
    },
    {
        "session_id": "sid-done", "title": "烧写固件并执行 AOA", "status": "done",
        "updated_at": "2026-11-12T03:00:00+00:00",
        "created_at": "2026-11-12T02:55:00+00:00", "active": False,
    },
    {
        "session_id": "sid-idle", "title": "分析最近报告", "status": "idle",
        "updated_at": "2026-11-12T01:00:00+00:00",
        "created_at": "2026-11-12T01:00:00+00:00", "active": False,
    },
]


class AgentSessionDirectoryTests(RuntimeUiHarness):
    def test_long_agent_answer_formats_markdown_and_preserves_reading_position(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            answer = (
                "## 属性定义\n\n适用属性 **`ro.board.api_level`**，示例 `**literal**`。\n\n"
                "2. 首次发布版本\n3. 冻结版本\n\n- 核对版本\n- 保留证据\n\n"
                '<img src=x onerror="window.agentMarkdownInjected=true">\n\n'
                "```text\n    " + "x" * 600 + "\n```\n\n" + ("详细证据\n\n" * 50)
            )
            scroll = page.evaluate("""content => {
                const panel = document.getElementById('agent-chat-messages');
                const session = {session_id: 'markdown-test', messages: [
                    {role: 'user', content: '保留 `原始输入`'}, {role: 'assistant', content},
                ]};
                const atBottom = () => panel.scrollHeight - panel.clientHeight - panel.scrollTop <= 2;
                renderAgentMessages(session);
                const initial = atBottom();
                panel.scrollTop = 40;
                session.messages.push({role: 'assistant', content: '补充结果'});
                renderAgentMessages(session);
                const preserved = panel.scrollTop === 40 && !atBottom();
                panel.scrollTop = panel.scrollHeight;
                session.messages.push({role: 'assistant', content: '最新结果'});
                renderAgentMessages(session);
                return {initial, preserved, resumed: atBottom()};
            }""", answer)
            self.assertTrue(all(scroll.values()), scroll)
            body = page.locator('.agent-answer').first
            expect(body.get_by_role('heading', name='属性定义')).to_have_count(1)
            expect(body.locator('strong code')).to_have_text('ro.board.api_level')
            expect(body.locator('code').nth(1)).to_have_text('**literal**')
            expect(body.locator('ol')).to_have_attribute('start', '2')
            expect(body.locator('ol li')).to_have_count(2)
            expect(body.locator('ul li')).to_have_count(2)
            expect(body).to_contain_text('<img src=x')
            expect(body.locator('img')).to_have_count(0)
            expect(page.locator('.agent-message.user .agent-message-body')).to_have_text('保留 `原始输入`')
            for width in (1920, 1024, 390):
                with self.subTest(width=width):
                    page.set_viewport_size({"width": width, "height": 900})
                    self.assertTrue(body.locator('pre').evaluate('el => el.scrollWidth > el.clientWidth'))
                    self.assertTrue(body.evaluate('el => el.scrollWidth <= el.clientWidth'))
        finally:
            page.close()

    def test_knowledge_answer_tables_and_sources_are_safe(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.evaluate("""() => renderAgentMessages({session_id: 'knowledge-table', messages: [{
                role: 'assistant',
                content: '| 项目 | 值 |\\n| --- | --- |\\n| 等级 | <img src=x onerror=alert(1)> | [1]\\n\\n<https://example.com/path>',
                data: {knowledge_sources: [{doc_id: 'doc-1', title: 'GMS 指南',
                    heading: '安全补丁等级', reference: 'internal-ref'}]}
            }]})""")
            answer = page.locator(".agent-answer")
            expect(answer.locator("thead th")).to_have_count(2)
            expect(answer.locator("tbody td")).to_have_count(2)
            expect(answer.locator("img")).to_have_count(0)
            expect(answer.locator("tbody td").last).to_contain_text("[1]")
            expect(answer.locator("a")).to_have_attribute("href", "https://example.com/path")
            expect(answer).not_to_contain_text("internal-ref")
            details = page.locator(".agent-knowledge-sources")
            details.locator("summary").click()
            expect(details).to_contain_text("安全补丁等级")
            expect(details.get_by_role("button", name="打开引用文档")).to_be_visible()
        finally:
            page.close()

    def test_shared_markdown_engine_security_and_highlighting(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""() => {
                const raw = [
                    '# Guide', '', '## Section', '', '---', '', '> Quote', '',
                    '- Parent', '  - Child', '', '[mail](mailto:dev@example.com)',
                    '[bad](javascript:alert(1))', '[bad2](https://user:password@example.com/)',
                    '![remote](https://example.com/private.png)', '<img src=x onerror=alert(1)>',
                    '', '~~~python', 'print("hi")', '~~~', '',
                    '| A | B |', '|---|---|', '| one | two | [1]'
                ].join('\\n');
                const html = GmsMarkdown.render(raw, 'document');
                const container = document.createElement('div');
                container.innerHTML = html;
                return {
                    available: GmsMarkdown.available(),
                    headings: !!container.querySelector('h1') && !!container.querySelector('h2'),
                    separator: !!container.querySelector('hr'),
                    nested: !!container.querySelector('ul ul'),
                    quote: !!container.querySelector('blockquote'),
                    mail: !!container.querySelector('a[href="mailto:dev@example.com"]'),
                    safe: !container.querySelector('img,script,[onerror],a[href^="javascript:"]')
                        && !container.querySelector('a[href*="password"]'),
                    highlight: !!container.querySelector('pre code .hljs-string'),
                    copy: !!container.querySelector('button[data-markdown-copy]'),
                    cited: container.querySelector('tbody td:last-child').textContent.includes('[1]')
                };
            }""")
            self.assertTrue(all(result.values()), result)
        finally:
            page.close()

    def test_answer_feedback_uses_compact_shared_controls(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.evaluate("""() => renderAgentMessages({session_id: 'feedback-layout', messages: [{
                id: 'feedback-message', role: 'assistant', content: '已找到知识证据。',
                data: {knowledge_route: 'personal', knowledge_sources: [{
                    doc_id: 'doc-1', title: 'GMS 指南', heading: '安全补丁等级'
                }]}
            }]})""")
            form = page.locator('[data-agent-feedback-id="feedback-message"]')
            details = form.locator("..")
            expect(form).to_be_hidden()
            details.locator("summary").click()
            expect(form).to_be_visible()
            for width in (1920, 1280, 390):
                with self.subTest(width=width):
                    page.set_viewport_size({"width": width, "height": 900})
                    metrics = form.evaluate("""form => {
                        const details = form.parentElement;
                        const summary = details.querySelector('summary').getBoundingClientRect();
                        const select = form.querySelector('select').getBoundingClientRect();
                        const button = form.querySelector('button').getBoundingClientRect();
                        const rect = form.getBoundingClientRect();
                        return {whiteSpace: getComputedStyle(details).whiteSpace,
                            gap: rect.top - summary.bottom, height: rect.height,
                            selectHeight: select.height, buttonHeight: button.height,
                            sameRow: Math.abs(select.top - button.top) < 1,
                            overflow: form.scrollWidth > form.clientWidth + 1};
                    }""")
                    self.assertEqual(metrics["whiteSpace"], "normal", metrics)
                    self.assertLessEqual(metrics["gap"], 8, metrics)
                    self.assertAlmostEqual(metrics["selectHeight"], 24, delta=1, msg=metrics)
                    self.assertAlmostEqual(metrics["buttonHeight"], 24, delta=1, msg=metrics)
                    self.assertLessEqual(metrics["height"], 64, metrics)
                    self.assertFalse(metrics["overflow"], metrics)
                    if width >= 1280:
                        self.assertTrue(metrics["sameRow"], metrics)
            form.locator("select").select_option("wrong_source")
            expect(form.locator("select")).to_have_value("wrong_source")
            details.locator("summary").click()
            expect(form).to_be_hidden()
        finally:
            page.close()

    def test_knowledge_source_opens_the_cited_heading_in_the_current_document(self):
        page = self.new_page()
        content = (
            "## 附录\n### 谷歌包获取\n这是另一章节。\n"
            + "配置说明\n" * 55
            + "## 软件包与资源获取\n```markdown\n### 谷歌包获取\n```\n"
            + "### 谷歌包获取\n这是引用的章节。\n"
            + "其它资料\n" * 60
        )
        doc = {"doc_id": "doc-1", "node_id": "node-1", "space_id": "gms",
               "title": "GMS 指南", "content_md": content}
        page.route("**/api/knowledge/docs/doc-1", lambda route: route.fulfill(json={
            "success": True, "data": doc,
        }))

        def open_source(heading):
            page.evaluate("""heading => {
                switchPage('agent', null);
                renderAgentMessages({session_id: 'cited-document', messages: [{
                    role: 'assistant', content: '请查看指南中的下载地址。',
                    data: {knowledge_sources: [{doc_id: 'doc-1', title: 'GMS 指南', heading}]}
                }]});
            }""", heading)
            page.locator(".agent-knowledge-sources summary").click()
            page.get_by_role("button", name="打开引用文档").click()
            expect(page.locator("[data-kb-title-text]")).to_have_text("GMS 指南")

        try:
            self.goto_shell(page)
            open_source("软件包与资源获取 / 谷歌包获取")
            preview = page.locator("#kb-doc-preview")
            expect(preview).to_be_visible()
            expect(page.locator("#kb-doc-content")).to_be_hidden()
            position = preview.evaluate("""el => {
                const target = kbFindPreviewHeading(el, '软件包与资源获取 / 谷歌包获取');
                return {found: !!target, scroll: el.scrollTop,
                    offset: target.getBoundingClientRect().top - el.getBoundingClientRect().top,
                    inset: parseFloat(getComputedStyle(el).paddingTop)};
            }""")
            self.assertTrue(position["found"])
            self.assertGreater(position["scroll"], 0)
            self.assertAlmostEqual(position["offset"], position["inset"], delta=2)
            open_source("软件包与资源获取 / 已改名的章节")
            expect(page.get_by_text("无法在当前文档中准确定位引用章节。")).to_be_visible()
            self.assertEqual(preview.evaluate("el => el.scrollTop"), 0)
        finally:
            page.close()

    def test_raw_api_fetch_obeys_document_and_caller_cancellation(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""async () => {
                const caller = new AbortController();
                const check = async (input, init) => {
                    try {
                        await window.GmsApi.requestRaw(input, init);
                        return 'resolved';
                    } catch (error) {
                        return error.name;
                    }
                };
                caller.abort();
                const callerResult = await check('/api/auth/status', {signal: caller.signal});
                const requestResult = await check(new Request('/api/auth/status',
                    {signal: caller.signal}));
                window.GmsDocumentAbort.abort();
                const raw = await check('/api/auth/status');
                const explicit = await check('/api/auth/status',
                    {signal: new AbortController().signal});
                const request = await check(new Request('/api/auth/status'));
                return [callerResult, requestResult, raw, explicit, request];
            }""")
            self.assertEqual(result, ["AbortError"] * 5)
        finally:
            page.close()

    def test_directory_render_search_switch_delete(self):
        page = self.new_page()
        console_errors = []
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        deletes = []

        def directory(route):
            route.fulfill(content_type="application/json", body=json.dumps({
                "success": True, "data": {"sessions": DIRECTORY_FIXTURE}}))

        def session_detail(route):
            if route.request.method != "GET":
                route.fallback()
                return
            sid = route.request.url.rsplit("/", 1)[-1]
            route.fulfill(content_type="application/json", body=json.dumps({
                "success": True,
                "data": {"session": {"session_id": sid, "status": "idle",
                                     "messages": [], "steps": []}}}))

        def delete(route):
            if route.request.method != "DELETE":
                route.fallback()
                return
            deletes.append(route.request.url.rsplit("/", 1)[-1])
            route.fulfill(content_type="application/json", body=json.dumps({
                "success": True, "data": {"session_id": deletes[-1]}}))

        try:
            page.route("**/api/agent/sessions", directory)
            page.route("**/api/agent/sessions/sid-*", delete)
            page.route("**/api/agent/sessions/sid-*", session_detail)
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            expect(page.locator(".agent-session-item")).to_have_count(3)
            rows = page.locator(".agent-session-item").all()
            for row in rows:
                self.assertAlmostEqual(row.bounding_box()["height"], 44, delta=1)
                self.assertEqual(row.evaluate("el => getComputedStyle(el).padding"), "4px 6px")
            self.assertAlmostEqual(rows[1].bounding_box()["y"] - rows[0].bounding_box()["y"], 48, delta=1)
            # 目录按 updated_at 倒序：running 会话最新在前。
            first_title = page.locator(".agent-session-item").first.locator(".agent-session-title")
            expect(first_title).to_have_text("跑 CtsWifiTestCases 并 retry")
            expect(page.locator(".agent-session-item.live")).to_have_count(1)
            expect(page.locator(".agent-session-item.live .agent-session-status")).to_have_text("运行中")

            # 搜索过滤
            page.locator("#agent-session-search").fill("AOA")
            expect(page.locator(".agent-session-item")).to_have_count(1)
            page.locator("#agent-session-search").fill("不存在")
            expect(page.locator(".agent-session-empty")).to_have_text("没有匹配的会话")
            page.locator("#agent-session-search").fill("")
            expect(page.locator(".agent-session-item")).to_have_count(3)

            # 切换会话：拉取详情并渲染（空会话），目录保持 3 条
            page.evaluate("void switchAgentSession('sid-done')")
            page.wait_for_timeout(500)
            expect(page.locator("#agent-chat-messages .agent-chat-empty")).to_be_visible()

            # 运行中的会话不允许删除：点击后只有警告提示，无 DELETE 请求
            page.evaluate("void deleteAgentSessionItem('sid-run')")
            expect(page.locator(".toast").last).to_contain_text("先取消")
            self.assertEqual(deletes, [])

            # 空会话导出：可见提示
            page.evaluate("exportAgentSessionTranscript()")
            expect(page.locator(".toast").last).to_contain_text("没有可导出")

            # 删除空闲会话：DELETE 命中、目录刷新、当前会话不受影响
            page.evaluate("void deleteAgentSessionItem('sid-idle')")
            expect(page.locator(".toast").last).to_contain_text("会话已删除")
            page.wait_for_timeout(400)
            self.assertEqual(deletes, ["sid-idle"])

            self.assertEqual(
                [e for e in console_errors if "act-bridge" in e], [],
                "会话目录控件不得出现 handler 解析失败")
        finally:
            page.close()

    def test_three_pane_headers_share_height(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.wait_for_timeout(400)
            geometry = page.evaluate("""() => {
                const selectors = ['.agent-sessions-heading', '.agent-conversation-heading', '.agent-run-header'];
                const rows = selectors.map(s => document.querySelector(s).getBoundingClientRect());
                return {heights: rows.map(r => r.height), bottoms: rows.map(r => r.bottom),
                    controls: ['#agent-session-search', '#agent-model-check'].map(
                        s => document.querySelector(s).getBoundingClientRect().height)};
            }""")
            self.assertEqual([round(h) for h in geometry["heights"]], [36, 36, 36])
            self.assertLessEqual(max(geometry["bottoms"]) - min(geometry["bottoms"]), 1)
            self.assertEqual([round(h) for h in geometry["controls"]], [24, 24])
            expect(page.locator(".agent-sessions-heading")).to_have_text("会话列表")
        finally:
            page.close()

    def test_imported_document_is_rendered_and_manual_document_remains_editable(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('notes', null)")
            page.locator("#page-notes .kb-layout").wait_for(state="visible")
            # Use an actual authenticated upload before testing the renderer.
            uploaded = page.request.post(self.base_url + "/api/knowledge/upload", multipart={
                "space_id": "gms",
                "file": {"name": "readonly-browser-guide.md", "mimeType": "text/markdown",
                         "buffer": b"# Browser guide\n\n**Imported evidence**\n\n| A | B |\n| --- | --- |\n| one | two |"},
            })
            self.assertTrue(uploaded.ok, uploaded.text())
            doc = uploaded.json()["data"]
            self.assertTrue(doc["read_only"])
            page.evaluate("(id) => kbOpenDoc(id)", doc["doc_id"])
            expect(page.locator("#kb-doc-preview")).to_be_visible()
            expect(page.locator("#kb-doc-preview strong")).to_have_text("Imported evidence")
            expect(page.locator("#kb-doc-preview table")).to_be_visible()
            expect(page.locator("#kb-doc-preview .kb-document h1")).to_have_text("Browser guide")
            expect(page.locator("#kb-doc-title")).to_be_hidden()
            expect(page.locator("[data-kb-title-text]")).to_be_visible()
            expect(page.locator('#kb-editor [data-click="kbSaveDoc"]')).to_be_hidden()
            expect(page.locator('#kb-editor [data-click="kbOpenVersionUpload"]')).to_be_visible()
            self.assertEqual(page.request.put(
                self.base_url + "/api/knowledge/docs/" + doc["doc_id"],
                data={"content_md": "forbidden edit"},
            ).status, 409)
            result = page.evaluate("""async () => {
                const imported = {doc_id: 'readonly-fixture', node_id: 'fixture-node', title: 'Imported guide',
                    read_only: true, source_file: 'guide.pdf', original_attachment_id: 'att_fixture',
                    original_sha256: 'a'.repeat(64), tags: ['GMS'],
                    content_md: '# Guide\\n\\n**Important**\\n\\n| A | B |\\n| --- | --- |\\n| one | two |\\n\\n<img src=x onerror=alert(1)>'};
                kbApplyDocumentMode(imported);
                const preview = document.getElementById('kb-doc-preview');
                const editor = document.getElementById('kb-doc-content');
                const save = document.querySelector('#kb-editor [data-click="kbSaveDoc"]');
                const update = document.querySelector('#kb-editor [data-click="kbOpenVersionUpload"]');
                const original = document.querySelector('[data-kb-original]');
                const readOnly = editor.hidden && editor.readOnly && save.hidden && !update.hidden;
                const rendered = !!preview.querySelector('strong') && !!preview.querySelector('table')
                    && !preview.querySelector('img') && preview.textContent.includes('<img');
                const originalBound = original.href.includes('/readonly-fixture/attachments/att_fixture/download');
                kbApplyDocumentMode(imported, {version_no: 1, title: 'History', content_md: 'old'});
                const historical = update.hidden && save.hidden && !document.querySelector('[data-click="kbReturnCurrent"]').hidden;
                kbApplyDocumentMode({doc_id: 'manual', title: 'Note', read_only: false, content_md: '# Note'});
                const reader = editor.hidden && editor.readOnly && save.hidden && !preview.hidden;
                kbStartEdit();
                const editable = reader && !editor.hidden && !editor.readOnly && !save.hidden && update.hidden && preview.hidden
                    && !document.getElementById('kb-doc-title').hidden && document.querySelector('[data-kb-title-text]').hidden;
                return {readOnly, rendered, originalBound, historical, editable};
            }""")
            assert all(result.values()), result
        finally:
            page.close()

    def test_compact_knowledge_and_suite_toolbars_share_geometry(self):
        page = self.new_page()
        try:
            page.set_viewport_size({"width": 1792, "height": 960})
            self.goto_shell(page)

            def check(root, selectors, *, aligned=False, control_height=28, toolbar_height=36):
                metrics = page.locator(root).evaluate("""(root, selectors) => {
                    const rows = selectors.map(s => root.querySelector(s));
                    return rows.map(row => ({
                        height: row.getBoundingClientRect().height,
                        bottom: row.getBoundingClientRect().bottom,
                        controls: [...row.querySelectorAll('.ui-workspace-control')]
                            .filter(c => c.getClientRects().length)
                            .map(c => c.getBoundingClientRect().height)
                    }));
                }""", selectors)
                for row in metrics:
                    self.assertEqual(row["height"], toolbar_height, msg=metrics)
                    for height in row["controls"]:
                        self.assertEqual(height, control_height, msg=metrics)
                if aligned:
                    bottoms = [row["bottom"] for row in metrics]
                    self.assertEqual(max(bottoms) - min(bottoms), 0, metrics)

            def shared_layout(root):
                return page.locator(root).evaluate("""stack => {
                    const [toolbar, content] = stack.children;
                    const panels = content.matches('.ui-workspace-panel')
                        ? [toolbar, content] : [toolbar, ...content.querySelectorAll(':scope > .ui-workspace-panel')];
                    const a = toolbar.getBoundingClientRect();
                    const b = content.getBoundingClientRect();
                    return {gap: b.top - a.bottom, toolbarHeight: a.height,
                        left: b.left - a.left, right: b.right - a.right,
                        panels: panels.map(panel => {
                            const css = getComputedStyle(panel);
                            return {border: css.border, radius: css.borderRadius, background: css.backgroundColor};
                        })};
                }""")

            page.evaluate("switchPage('notes', null)")
            page.locator('#page-notes [data-kb-view="personal"]').click()
            expect(page.locator("#page-notes .kb-layout")).to_be_visible()
            check("#page-notes", [".kb-layout > .ui-workspace-panel:nth-child(1) > .pane-bar",
                                  ".kb-editor-toolbar"], aligned=True)
            # Tags belong to the collapsed details panel, never the toolbar.
            expect(page.locator("#kb-editor .kb-editor-toolbar .kb-editor-tags")).to_have_count(0)
            expect(page.locator("#kb-side-info .kb-editor-tags")).to_have_count(1)
            expect(page.locator("#kb-side-info")).to_be_hidden()
            page.locator('#page-notes [data-kb-view="external"]').click()
            expect(page.locator("#page-notes [data-kb-source-form]")).to_be_visible()
            check("#page-notes", [".ui-workspace-toolbar-panel"])
            external = shared_layout("#page-notes [data-kb-external]")
            page.evaluate("switchPage('test-suites', null)")
            expect(page.locator("#page-test-suites .suite-download-row")).to_be_visible()
            check("#page-test-suites", [".ui-workspace-toolbar-panel"])
            suites = shared_layout("#page-test-suites .ui-workspace-stack")
            for layout in (external, suites):
                self.assertAlmostEqual(layout["gap"], 8, delta=0.5)
                self.assertEqual(layout["toolbarHeight"], 36)
                self.assertAlmostEqual(layout["left"], 0, delta=0.5)
                self.assertAlmostEqual(layout["right"], 0, delta=0.5)
                for panel in layout["panels"]:
                    self.assertEqual(panel, external["panels"][0])
                self.assertEqual(layout["panels"][0]["radius"], "6px")
            check("#page-test-suites", [".suite-browser-toolbar", ".suite-browser-header"], aligned=True)
            self.assertEqual(page.locator("#page-test-suites .suite-browser-main > .ui-workspace-toolbar").count(), 1)
            toolbar = page.locator("#page-test-suites .suite-browser-header")
            self.assertEqual(toolbar.locator("#suite-file-search").count(), 1)
            self.assertEqual(toolbar.locator("#suite-browser-breadcrumb").count(), 1)
            self.assertLessEqual(toolbar.locator("#suite-file-search").bounding_box()["width"], 240)
        finally:
            page.close()

    def test_page_reload_keeps_recovered_conversation(self):
        """强刷回归：重启后 GET 返回恢复会话时，对话不得被重置为空。"""
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.wait_for_timeout(400)
            # 模拟 localStorage 里保存了一个已恢复的会话 ID，且服务端按
            # 恢复链路返回落盘对话记录（Controller 重启后的真实响应形态）。
            page.evaluate("""() => {
                window.gmsWritePrivateStorage('gms_agent_session_id', 'sid-recovered');
                agentSessionId = 'sid-recovered';
            }""")
            page.route("**/api/agent/sessions/sid-recovered", lambda route: route.fulfill(
                content_type="application/json", body=json.dumps({
                    "success": True,
                    "data": {"session": {
                        "session_id": "sid-recovered", "title": "重启前会话",
                        "status": "idle", "recovered": True,
                        "workspace_context": {},
                        "messages": [
                            {"id": "m1", "role": "user", "kind": "text",
                             "content": "跑 CtsWifiTestCases，失败 retry 2 次",
                             "created_at": "2026-11-12T03:00:10+00:00", "data": {}},
                            {"id": "m2", "role": "assistant", "kind": "text",
                             "content": "工作流已完成，报告已生成。",
                             "created_at": "2026-11-12T03:05:00+00:00", "data": {}},
                        ],
                        "steps": [],
                    }}})))
            page.evaluate("fetchAgentSession()")
            page.wait_for_timeout(400)
            # 关键断言：恢复的消息渲染出来，而不是被重置成空会话提示。
            expect(page.locator("#agent-chat-messages")).to_contain_text("跑 CtsWifiTestCases")
            expect(page.locator("#agent-chat-messages")).to_contain_text("工作流已完成")
            self.assertEqual(
                page.evaluate("window.gmsReadPrivateStorage('gms_agent_session_id')"), "sid-recovered")
        finally:
            page.close()


class AgentSessionRestartTests(RuntimeUiHarness):
    """真实服务重启回归：Controller 重启 + 页面强刷后对话保留。

    会话消息落盘（agent_transcripts/<sid>.json）后，重启 + 强刷不再把
    会话重置为空；目录里也能看到该会话。
    """

    def _restart_server(self):
        self.server.terminate()
        try:
            self.server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.server.kill()
            self.server.wait(timeout=5)
        env = os.environ.copy()
        env.update({
            "GMS_PORT": str(self.port),
            "GMS_DATA_ROOT": self.runtime_dir.name,
            "GMS_ENV": "development",
            "GMS_SKIP_RUNTIME_ENV": "1",
            "ATS_WORKER_ENABLED": "0",
            "GMS_ASSISTANT_KKAGENT_ENABLED": "0",
            "GMS_AUTH_REQUIRED": "true",
            "GMS_SECURE_COOKIES": "false",
            "UBUNTU_HOST": "127.0.0.1",
            "UBUNTU_USER": "ui-smoke",
        })
        self.server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1",
             "--port", str(self.port)],
            cwd=REPO_ROOT, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        deadline = time.time() + 30
        last_error = None
        while time.time() < deadline:
            if self.server.poll() is not None:
                raise RuntimeError("restarted test server exited early")
            try:
                with urlopen(f"{self.base_url}/api/system/health", timeout=1) as response:
                    if response.status == 200:
                        return
            except Exception as exc:
                last_error = exc
                time.sleep(0.25)
        raise RuntimeError(f"restarted test server did not start: {last_error}")

    def test_conversation_survives_server_restart_and_reload(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('agent', null)")
            page.wait_for_timeout(400)
            page.locator("#agent-input").fill("重启恢复回归：跑 CtsWifiTestCases")
            page.locator(".agent-send-actions .btn-primary").click()
            expect(page.locator("#agent-chat-messages")).to_contain_text(
                "重启恢复回归：跑 CtsWifiTestCases", timeout=8000)
            expect(page.locator("#agent-chat-messages .agent-message-row.assistant")
                   ).to_have_count(1, timeout=15000)
            session_id = page.evaluate("agentSessionId")
            self.assertTrue(session_id)

            # 真实重启 Controller（同一数据目录），模拟生产部署重启。
            self._restart_server()

            # 强刷同一页面（保持 localStorage 与 cookie，等价浏览器 F5）。
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector(".sidebar-item[data-page]")
            self.close_initial_modals(page)
            page.evaluate("switchPage('agent', null)")
            page.wait_for_timeout(600)
            self.assertEqual(
                page.evaluate("window.gmsReadPrivateStorage('gms_agent_session_id')"),
                session_id, "强刷不得清掉本地会话 ID")
            expect(page.locator("#agent-chat-messages")).to_contain_text(
                "重启恢复回归：跑 CtsWifiTestCases", timeout=8000)
            expect(page.locator("#agent-chat-messages .agent-message-row.assistant")
                   ).to_have_count(1, timeout=8000)
            # 目录里能看到重启前的会话标题。
            expect(page.locator("#agent-session-list")).to_contain_text(
                "重启恢复回归", timeout=8000)
        finally:
            page.close()
