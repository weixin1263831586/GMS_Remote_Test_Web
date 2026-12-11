"""Endpoint rows and preflight cards leave space for the actual device content."""
from __future__ import annotations

import os
from pathlib import Path

from tests.runtime_ui.harness import RuntimeUiHarness, expect


VIEWPORTS = [
    {'width': 1440, 'height': 960}, {'width': 768, 'height': 720},
    {'width': 390, 'height': 844}, {'width': 844, 'height': 390},
]


class CompactModalLayoutTests(RuntimeUiHarness):
    def capture(self, page, name):
        if output := os.getenv('GMS_MODAL_GALLERY_OUT'):
            directory = Path(output)
            directory.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(directory / f'compact-{name}-{page.viewport_size["width"]}.png'), animations='disabled')

    def test_knowledge_upload_uses_compact_stable_height(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            modal = page.locator('#kb-upload-modal')
            panel = modal.locator('.modal-content')
            status = modal.locator('#kb-upload-status')
            body = modal.locator('.modal-body')
            for viewport in VIEWPORTS:
                with self.subTest(viewport=viewport):
                    page.set_viewport_size(viewport)
                    page.evaluate("""() => {
                        const modal = document.getElementById('kb-upload-modal');
                        modal.querySelector('.tech-intro').textContent =
                            '将文件加入当前知识库目录，上传后解析为只读正文。 当前为公共知识库，文件及历史版本将向所有登录用户开放，请确认有共享授权且不含私人凭据。';
                        modal.querySelector('#kb-upload-status').textContent = '';
                        ModalManager.open(modal.id);
                    }""")
                    expect(panel).to_be_visible()
                    expect(status).to_be_hidden()
                    idle = panel.bounding_box()
                    self.assertLessEqual(idle['height'], 381)
                    for message in ('上传解析中 11/15: Rockchip_Developer_Guide_Android14_GKI_CN.md',
                                    '上传解析中 12/15: ' + 'long_file_name_' * 15 + '.md'):
                        status.evaluate("""(el, text) => {
                            const label = document.createElement('span');
                            label.className = 'kb-upload-label';
                            label.textContent = text;
                            const percent = document.createElement('span');
                            percent.className = 'kb-upload-percent';
                            percent.textContent = '85%';
                            el.replaceChildren(label, percent);
                        }""", message)
                        percent = status.locator('.kb-upload-percent')
                        expect(percent).to_have_text('85%')
                        self.assertTrue(status.evaluate("""el => {
                            const label = el.querySelector('.kb-upload-label');
                            const percent = el.querySelector('.kb-upload-percent');
                            return label.getBoundingClientRect().right <= percent.getBoundingClientRect().left
                                && percent.getBoundingClientRect().right <= el.getBoundingClientRect().right
                                && getComputedStyle(label).textOverflow === 'ellipsis';
                        }"""))
                        expect(status).to_be_visible()
                        self.assertAlmostEqual(panel.bounding_box()['height'], idle['height'], delta=1)
                        status.scroll_into_view_if_needed()
                        self.assertLessEqual(status.bounding_box()['y'] + status.bounding_box()['height'],
                                             panel.bounding_box()['y'] + panel.bounding_box()['height'] + 1)
                        self.assertTrue(body.evaluate('el => el.scrollWidth <= el.clientWidth + 1'))
                    if viewport['width'] >= 1200:
                        status.locator('.kb-upload-label').evaluate(
                            "(el) => el.textContent = '上传解析中 11/15: Rockchip_Developer_Guide_Android14_GKI_CN.md'")
                        body.evaluate("el => el.scrollTop = 0")
                        bottom_gap = panel.bounding_box()['y'] + panel.bounding_box()['height'] - (
                            status.bounding_box()['y'] + status.bounding_box()['height'])
                        self.assertLessEqual(bottom_gap, 24)
                        self.capture(page, 'knowledge-upload')
                    page.evaluate("ModalManager.close('kb-upload-modal')")
        finally:
            page.close()

    def test_horizontal_dialog_labels_fit_content_and_align(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            for modal_id in ("elevate-modal", "username-detect-modal", "device-password-modal",
                             "wifi-modal", "vpn-credential-modal", "firmware-share-password-modal",
                             "extract-suite-modal", "ut-category-modal", "category-modal", "tool-modal", "ut-tool-modal"):
                with self.subTest(modal=modal_id):
                    page.set_viewport_size({"width": 1440, "height": 960})
                    page.evaluate("id => ModalManager.open(id)", modal_id)
                    group = page.locator(f"#{modal_id} .tech-aligned-fields")
                    expect(group).to_be_visible()
                    geometry = group.evaluate("""el => [...el.querySelectorAll(':scope > .tech-field-card')].map(row => {
                      const label = row.querySelector(':scope > label');
                      const field = row.querySelector(':scope > input:not([type=hidden]),:scope > select,:scope > textarea,:scope > .password-input-wrap,:scope > .input-with-btn');
                      const range = document.createRange();
                      range.selectNodeContents(label);
                      const text = range.getBoundingClientRect();
                      return {textRight:text.right, textWidth:text.width,
                              labelRight:label.getBoundingClientRect().right,
                              inputLeft:field.getBoundingClientRect().left,
                              inputWidth:field.getBoundingClientRect().width};
                    })""")
                    self.assertTrue(geometry)
                    for row in geometry:
                        self.assertGreater(row["inputWidth"], 80)
                        self.assertLessEqual(row["labelRight"], row["inputLeft"] + 1)
                        self.assertAlmostEqual(row["inputLeft"], geometry[0]["inputLeft"], delta=2)
                    longest = max(geometry, key=lambda row: row["textWidth"])
                    self.assertLessEqual(longest["inputLeft"] - longest["textRight"], 18, geometry)
                    self.capture(page, modal_id + "-labels")
                    page.evaluate("id => ModalManager.close(id)", modal_id)
        finally:
            page.close()

    def test_routing_endpoints_share_a_row_and_leave_inventory_accessible(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            for kind, target_id, devices_id, assignments_id in [
                ('adb-proxy', 'adb-proxy-target-host', 'adb-proxy-source-devices', 'adb-proxy-assignments'),
                ('usbip-attach', 'usbip-target-worker', 'usbip-source-device', 'usbip-assignments'),
            ]:
                source_id = 'adb-proxy-source-host' if kind == 'adb-proxy' else 'usbip-source-host'
                page.evaluate('''({sourceId,targetId,devicesId,assignmentsId}) => {
                    document.getElementById(sourceId).replaceChildren(new Option('fixture@192.0.2.20 · 设备源', 'source'));
                    document.getElementById(targetId).replaceChildren(new Option('fixture-worker · 接入主机', 'target'));
                    document.getElementById(devicesId).replaceChildren(...Array.from({length:8}, (_,i) =>
                        new Option(`USB ${i + 1} · Android rendering fixture`, `fixture-${i}`)));
                    const rows = Array.from({length:8}, (_,i) => {
                        const row = document.createElement('div');
                        row.className = 'adb-proxy-assignment';
                        const info = document.createElement('div');
                        info.className = 'adb-proxy-assignment-info';
                        info.textContent = `fixture-source → fixture-worker · USB ${i + 1}`;
                        const actions = document.createElement('div');
                        actions.className = 'device-routing-actions';
                        const disconnect = document.createElement('button');
                        disconnect.type = 'button';
                        disconnect.className = 'btn-xxs btn-danger';
                        disconnect.textContent = '断开';
                        disconnect.disabled = true;
                        actions.append(disconnect);
                        row.append(info, actions);
                        return row;
                    });
                    document.getElementById(assignmentsId).replaceChildren(...rows);
                }''', {'sourceId': source_id, 'targetId': target_id, 'devicesId': devices_id, 'assignmentsId': assignments_id})
                for viewport in VIEWPORTS:
                    with self.subTest(kind=kind, viewport=viewport):
                        page.set_viewport_size(viewport)
                        page.evaluate('id => ModalManager.open(id)', kind + '-modal')
                        modal = page.locator(f'#{kind}-modal')
                        source = page.locator('#' + source_id).bounding_box()
                        target = page.locator('#' + target_id).bounding_box()
                        self.assertAlmostEqual(source['y'], target['y'], delta=1)
                        self.assertGreaterEqual(target['x'], source['x'] + source['width'])
                        self.assertGreater(source['width'], 100)
                        devices = page.locator('#' + devices_id)
                        self.assertGreaterEqual(devices.bounding_box()['height'], 100)
                        current = page.locator('#' + assignments_id)
                        expect(current.locator('.adb-proxy-assignment-info').first).to_have_css('font-size', '12px')
                        body = modal.locator('.modal-body')
                        body.evaluate('el => el.scrollTop = 0')
                        if viewport['height'] >= 720:
                            body_box = body.bounding_box()
                            self.assertLessEqual(devices.bounding_box()['y'] + devices.bounding_box()['height'], body_box['y'] + body_box['height'] + 1)
                            self.assertLess(current.bounding_box()['y'] + 40, body_box['y'] + body_box['height'])
                        current.scroll_into_view_if_needed()
                        current.evaluate('el => el.scrollTop = el.scrollHeight')
                        self.assertGreater(current.evaluate('el => el.scrollTop'), 0)
                        expect(modal.locator('.modal-buttons button').last).to_be_in_viewport()
                        body.evaluate('el => el.scrollTop = 0')
                        current.evaluate('el => el.scrollTop = 0')
                        self.capture(page, kind)
                        page.evaluate('id => ModalManager.close(id)', kind + '-modal')
        finally:
            page.close()

    def test_firmware_empty_fields_have_no_reserved_blank_rows(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.evaluate('''() => {
                document.getElementById('firmware-target-devices').textContent = 'fixture-device-01';
                document.getElementById('firmware-path').value = '';
                ModalManager.open('firmware-modal');
            }''')
            modal = page.locator('#firmware-modal')
            for viewport in VIEWPORTS:
                with self.subTest(viewport=viewport):
                    page.set_viewport_size(viewport)
                    for card_selector, field_selector in [
                        ('.firmware-target-card', '#firmware-target-devices'),
                        ('.firmware-artifact-card', '#firmware-path'),
                    ]:
                        card = modal.locator(card_selector).bounding_box()
                        field = modal.locator(field_selector).bounding_box()
                        self.assertLessEqual(card['y'] + card['height'] - field['y'] - field['height'], 14)
                    for button in modal.locator('.modal-buttons button').all():
                        expect(button).to_have_css('font-size', '12px')
                        self.assertLessEqual(button.bounding_box()['height'], 34)
                    expect(modal.locator('.modal-title')).to_have_css('font-size', '16px')
                    self.capture(page, 'firmware')
            self.assertEqual(page.locator('#firmware-file-meta').count(), 0)
            # The field itself must retain its height for both local files and
            # server paths; no auxiliary metadata row may resize the dialog.
            for viewport in VIEWPORTS:
                with self.subTest(selected_file_viewport=viewport):
                    page.set_viewport_size(viewport)
                    page.locator('#firmware-path').fill('')
                    before_modal = modal.bounding_box()['height']
                    before_card = modal.locator('.firmware-artifact-card').bounding_box()['height']
                    page.locator('#firmware-path').fill('/tmp/rendering-fixture.img')
                    self.assertAlmostEqual(modal.bounding_box()['height'], before_modal, delta=1)
                    self.assertAlmostEqual(
                        modal.locator('.firmware-artifact-card').bounding_box()['height'],
                        before_card, delta=1,
                    )
                    # Simulate native file selection without actually uploading.
                    page.evaluate("""() => {
                        const id = 'firmware-file-input';
                        let input = document.getElementById(id);
                        if (!input) {
                            input = document.createElement('input');
                            input.type = 'file';
                            input.id = id;
                            input.hidden = true;
                            document.body.append(input);
                        }
                        const transfer = new DataTransfer();
                        transfer.items.add(new File(['fixture'], 'update.img'));
                        input.files = transfer.files;
                        document.getElementById('firmware-path').value = 'update.img';
                    }""")
                    self.assertAlmostEqual(modal.bounding_box()['height'], before_modal, delta=1)
                    self.assertAlmostEqual(
                        modal.locator('.firmware-artifact-card').bounding_box()['height'],
                        before_card, delta=1,
                    )
        finally:
            page.close()


class ModalLifecycleRegressionTests(RuntimeUiHarness):
    def test_shell_analysis_replacement_and_dynamic_cleanup(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.evaluate("""() => {
                for (let i = 0; i < 10; i++)
                    createAnalysisModal('lifecycle-test', '诊断', '加载中');
            }""")
            expect(page.locator('[id^="lifecycle-test-modal-"]')).to_have_count(1)
            expect(page.locator('[id^="lifecycle-test-modal-"].show')).to_have_count(1)
            self.capture_lifecycle(page, 'shell-single')
            page.keyboard.press('Escape')
            expect(page.locator('[id^="lifecycle-test-modal-"]')).to_have_count(0)
            self.assertFalse(page.locator('body').evaluate("el => el.classList.contains('modal-open')"))
        finally:
            page.close()

    def capture_lifecycle(self, page, name):
        if output := os.getenv('GMS_MODAL_GALLERY_OUT') or os.getenv('GMS_UI_PREVIEW_DIR'):
            directory = Path(output)
            directory.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(directory / f'lifecycle-{name}.png'), animations='disabled')

    def test_shell_confirm_concurrency_has_independent_answers(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.evaluate("""() => {
                window.lifecycleAnswers = [];
                showConfirmDialog('A', 'first').then(v => lifecycleAnswers.push(['A', v]));
                showConfirmDialog('A', 'first').then(v => lifecycleAnswers.push(['duplicate', v]));
                showConfirmDialog('B', 'second').then(v => lifecycleAnswers.push(['B', v]));
            }""")
            expect(page.locator('#confirm-title')).to_have_text('A')
            page.locator('#confirm-ok-btn').click()
            expect(page.locator('#confirm-title')).to_have_text('B')
            page.locator('#confirm-cancel-btn').click()
            page.wait_for_function("lifecycleAnswers.length === 3")
            self.assertEqual(dict(page.evaluate("lifecycleAnswers")),
                             {'A': True, 'duplicate': False, 'B': False})
            expect(page.locator('#confirm-modal')).not_to_be_visible()
        finally:
            page.close()

    def test_prompt_cancels_when_auth_gate_blocks_open(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.evaluate("""() => {
                document.body.classList.add('auth-gate-open');
                window.lifecyclePrompt = 'pending';
                GmsDialogs.form('blocked', [{name:'value', label:'Value'}])
                    .then(v => window.lifecyclePrompt = v);
            }""")
            page.wait_for_function("window.lifecyclePrompt === null")
            expect(page.locator('[id^="gms-input-dialog-"]')).to_have_count(0)
        finally:
            page.close()

    def test_embedded_replacement_and_escape_preserve_parent(self):
        page = self.new_page()
        try:
            page.goto(self.base_url + '/redmine-agent', wait_until='domcontentloaded')
            page.wait_for_function("Boolean(window.EmbeddedModalController)")
            page.evaluate("""() => {
                const owner = EmbeddedModalController;
                function add(id, group) {
                    const modal = document.createElement('div');
                    modal.id = id;
                    modal.className = 'modal';
                    modal.innerHTML = '<div class="modal-content"><button>关闭</button></div>';
                    owner.registerDynamic(modal, {group});
                }
                add('lifecycle-parent', 'test-parent');
                add('lifecycle-child-a', 'test-child');
                add('lifecycle-child-b', 'test-child');
            }""")
            expect(page.locator('#lifecycle-child-a')).to_have_count(0)
            expect(page.locator('#lifecycle-child-b')).to_be_visible()
            self.assertTrue(page.locator('#lifecycle-parent').evaluate('el => el.inert'))
            self.capture_lifecycle(page, 'embedded-child')
            page.keyboard.press('Escape')
            expect(page.locator('#lifecycle-child-b')).to_have_count(0)
            self.assertFalse(page.locator('#lifecycle-parent').evaluate('el => el.inert'))
            page.keyboard.press('Escape')
            expect(page.locator('#lifecycle-parent')).to_have_count(0)
        finally:
            page.close()

    def test_request_generation_rejects_closed_and_reopened_dialogs(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            self.assertEqual(page.evaluate("""() => {
                const modal = document.getElementById('confirm-modal');
                ModalManager.open(modal.id);
                const first = ModalLifecycle.beginRequest(modal);
                const before = ModalLifecycle.isCurrentRequest(modal, first);
                ModalManager.close(modal.id);
                const after = ModalLifecycle.isCurrentRequest(modal, first);
                ModalManager.open(modal.id);
                const second = ModalLifecycle.beginRequest(modal);
                const old = ModalLifecycle.isCurrentRequest(modal, first);
                const current = ModalLifecycle.isCurrentRequest(modal, second);
                ModalManager.close(modal.id);
                return [before, after, old, current];
            }"""), [True, False, False, True])
        finally:
            page.close()

    def test_report_source_real_click_reopen_and_cleanup(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.evaluate("""() => {
                const trigger = document.createElement('button');
                trigger.id = 'lifecycle-report-trigger';
                trigger.textContent = '打开报告来源';
                trigger.addEventListener('click', () => {
                    for (let i = 0; i < 10; i++) selectReportSource();
                });
                document.body.appendChild(trigger);
            }""")
            trigger = page.locator('#lifecycle-report-trigger')
            for _ in range(3):
                trigger.click()
                modal = page.locator('#report-source-modal')
                expect(modal).to_have_count(1)
                expect(modal).to_be_visible()
                modal.locator('.modal-close').click()
                expect(modal).to_have_count(0)
                expect(trigger).to_be_focused()
        finally:
            page.close()
