"""Native chooser regression for clickable upload surfaces."""
from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeUploadInteractionTests(RuntimeUiHarness):
    def assert_chooser(self, page, action, input_id):
        with page.expect_file_chooser() as chooser:
            action()
        self.assertEqual(chooser.value.element.get_attribute("id"), input_id)
        return chooser.value

    def test_shared_xhr_outage_blocks_followup_transport(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            attempted = []

            def fail_transport(route):
                attempted.append(route.request.url)
                route.abort("connectionrefused")

            page.route("**/api/test/status?xhr-outage-regression=1", fail_transport)
            result = page.evaluate("""async () => {
                const url = '/api/test/status?xhr-outage-regression=1';
                const errors = [];
                for (let i = 0; i < 2; i++) {
                    try {
                        await window.gmsSendXhr(window.gmsCreateXhr(), 'GET', url);
                        errors.push(null);
                    } catch (error) {
                        errors.push({network: error.network, code: error.code || null});
                    }
                }
                return {errors, phase: window.GmsService.state()};
            }""")
            self.assertEqual(len(attempted), 1)
            self.assertEqual(result, {
                "errors": [
                    {"network": True, "code": None},
                    {"network": True, "code": "CONTROLLER_UNAVAILABLE"},
                ],
                "phase": "unavailable",
            })
        finally:
            page.close()

    def test_failed_chunk_batch_drains_siblings_before_elevation_recovery(self):
        page = self.new_page(bypass_csp=False)
        try:
            module_requests = []
            page.on("request", lambda request: (
                module_requests.append(request.url) if "/uploads/chunk-transfer.js" in request.url else None
            ))
            self.goto_shell(page)
            self.assertEqual(module_requests, [])
            result = page.evaluate("""async () => {
                const original = window.gmsSendXhr;
                const calls = [];
                let siblingAborted = false;
                window.gmsSendXhr = (xhr, method, url, body, {signal}) => {
                    const index = Number(body.get('chunk_index'));
                    calls.push(index);
                    if (index === 0) {
                        const error = new Error('elevation required');
                        error.status = 403;
                        error.elevationRequired = true;
                        return Promise.reject(error);
                    }
                    return new Promise((resolve, reject) => {
                        signal.addEventListener('abort', () => {
                            siblingAborted = true;
                            reject(signal.reason);
                        }, {once: true});
                    });
                };
                try {
                    const file = new File(['abc'], 'test.bin');
                    await uploadFileInChunks(file, '/api/fixture', {
                        chunkSize: 1, concurrent: 2, maxRetries: 0
                    });
                    return {unexpectedSuccess: true};
                } catch (error) {
                    return {calls, siblingAborted, status: error.status,
                            elevationRequired: error.elevationRequired};
                } finally {
                    window.gmsSendXhr = original;
                }
            }""")
            self.assertEqual(result, {"calls": [0, 1], "siblingAborted": True,
                                      "status": 403, "elevationRequired": True})
            self.assertEqual(len(module_requests), 1)
        finally:
            page.close()

    def test_analysis_surfaces_open_chooser_from_icon_text_and_blank_area(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for name, prefix in (("report-analysis", "report"), ("apk-analysis", "apk")):
                with self.subTest(page=name):
                    page.evaluate("name => switchPage(name, null)", name)
                    zone = page.locator(f"#{prefix}-upload-zone")
                    expect(zone).to_be_visible()
                    for action in (
                        zone.locator(".analysis-upload-symbol").click,
                        zone.locator(".analysis-upload-title").click,
                        lambda zone=zone: zone.click(position={"x": 12, "y": 12}),
                        zone.locator('button[data-click="_actClickById"]').click,
                    ):
                        self.assert_chooser(page, action, f"{prefix}-file-input")
            page.evaluate("""() => {
                window.__apkSelections = [];
                window.handleApkFile = file => window.__apkSelections.push(file.name);
            }""")
            zone = page.locator("#apk-upload-zone")
            for count in (1, 2):
                chooser = self.assert_chooser(
                    page, lambda: zone.locator(".analysis-upload-symbol").click(),
                    "apk-file-input",
                )
                chooser.set_files({
                    "name": "retry.apk", "mimeType": "application/vnd.android.package-archive",
                    "buffer": b"test fixture",
                })
                page.wait_for_function("count => window.__apkSelections.length === count", arg=count)
            self.assertEqual(page.evaluate("window.__apkSelections"), ["retry.apk", "retry.apk"])
        finally:
            page.close()

    def test_test_workspace_field_and_upload_share_border_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage(\'test\', null)")
            expect(page.locator("#drop-zone")).to_be_visible()
            borders = page.evaluate("""() => ["test-type", "test-module", "test-case", "drop-zone"].map(id => {
                const style = getComputedStyle(document.getElementById(id));
                return [style.borderTopWidth, style.borderTopStyle, style.borderTopColor,
                        style.borderRightColor, style.borderBottomColor, style.borderLeftColor,
                        style.borderTopLeftRadius];
            })""")
            self.assertEqual(borders, [["1px", "solid", "rgb(53, 53, 64)",
                                        "rgb(53, 53, 64)", "rgb(53, 53, 64)",
                                        "rgb(53, 53, 64)", "6px"]] * 4)
        finally:
            page.close()

    def test_shared_field_hover_focus_and_blur_colors(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.evaluate("switchPage('test', null)")
            for selector in ("#test-type", "#test-module", "#test-case", "#drop-zone"):
                control = page.locator(selector)
                control.hover()
                for edge in ("top", "right", "bottom", "left"):
                    expect(control).to_have_css(f"border-{edge}-color", "rgb(74, 74, 88)")
                control.focus()
                for edge in ("top", "right", "bottom", "left"):
                    expect(control).to_have_css(f"border-{edge}-color", "rgb(139, 116, 232)")
                control.evaluate("el => el.blur()")
                page.mouse.move(0, 0)
                for edge in ("top", "right", "bottom", "left"):
                    expect(control).to_have_css(f"border-{edge}-color", "rgb(53, 53, 64)")
            zone = page.locator("#drop-zone")
            zone.hover()
            zone.evaluate("el => el.classList.add('drag-over')")
            expect(zone).to_have_css("border-top-color", "rgb(139, 116, 232)")
            expect(zone).to_have_css("border-bottom-color", "rgb(139, 116, 232)")
            zone.evaluate("el => el.classList.remove('drag-over')")
            page.mouse.move(0, 0)
            expect(zone).to_have_css("border-top-color", "rgb(53, 53, 64)")
            field = page.locator("#test-module")
            field.evaluate("el => el.setAttribute('aria-invalid', 'true')")
            expect(field).to_have_css("border-top-color", "rgb(240, 107, 120)")
            expect(field).to_have_css("border-bottom-color", "rgb(240, 107, 120)")
            field.evaluate("el => el.removeAttribute('aria-invalid')")
            expect(field).to_have_css("border-top-color", "rgb(53, 53, 64)")
        finally:
            page.close()

    def test_fields_respect_high_contrast_preference(self):
        page = self.new_page()
        try:
            page.emulate_media(contrast="more")
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.evaluate("switchPage('test', null)")
            self.assertTrue(page.evaluate("matchMedia('(prefers-contrast: more)').matches"))
            for selector in ("#test-type", "#test-module", "#test-case", "#drop-zone"):
                control = page.locator(selector)
                control.hover()
                for edge in ("top", "right", "bottom", "left"):
                    expect(control).to_have_css(f"border-{edge}-color", "rgb(107, 107, 115)")
                control.focus()
                for edge in ("top", "right", "bottom", "left"):
                    expect(control).to_have_css(f"border-{edge}-color", "rgb(139, 116, 232)")
                control.evaluate("el => el.blur()")
                page.mouse.move(0, 0)
                for edge in ("top", "right", "bottom", "left"):
                    expect(control).to_have_css(f"border-{edge}-color", "rgb(107, 107, 115)")
            page.emulate_media(contrast="no-preference")
            for selector in ("#test-type", "#test-module", "#test-case", "#drop-zone"):
                for edge in ("top", "right", "bottom", "left"):
                    expect(page.locator(selector)).to_have_css(
                        f"border-{edge}-color", "rgb(53, 53, 64)")
        finally:
            page.close()

    def test_modal_fields_share_page_border_and_focus(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.evaluate("switchPage('test', null)")
            page.evaluate("ModalManager.open('wifi-modal')")
            wifi = page.locator("#wifi-modal")
            expect(wifi).to_be_visible()
            wifi.locator("button[data-click='closeWifiModal']").last.focus()
            metrics = wifi.evaluate("""root => {
                const panel = root.querySelector('.modal-content');
                const body = panel.querySelector('.modal-body');
                const card = body.querySelector('.tech-field-card:last-child');
                const footer = panel.querySelector('.modal-buttons');
                const b = footer.querySelector('button[type=submit]').getBoundingClientRect();
                const p = panel.getBoundingClientRect();
                return {
                    gap: footer.getBoundingClientRect().top - card.getBoundingClientRect().bottom,
                    padding: parseFloat(getComputedStyle(body).paddingBottom),
                    right: p.right - b.right,
                    bottom: p.bottom - b.bottom,
                };
            }""")
            self.assertAlmostEqual(metrics["gap"], metrics["padding"], delta=1)
            self.assertEqual(metrics["padding"], 12)
            self.assertGreaterEqual(metrics["right"], 19)
            self.assertGreaterEqual(metrics["bottom"], 11)

            borders = page.evaluate("""() => ["test-module", "drop-zone", "wifi-ssid", "wifi-password"].map(id => {
                const style = getComputedStyle(document.getElementById(id));
                return [style.borderTopWidth, style.borderTopStyle, style.borderTopColor,
                        style.borderRightColor, style.borderBottomColor, style.borderLeftColor,
                        style.borderTopLeftRadius];
            })""")
            self.assertEqual(borders, [["1px", "solid", "rgb(53, 53, 64)",
                                        "rgb(53, 53, 64)", "rgb(53, 53, 64)",
                                        "rgb(53, 53, 64)", "6px"]] * 4)
            # Text fields retain a keyboard-visible outline, coincident with
            # the border instead of a second, brighter inner ring.
            for field in ("#wifi-ssid", "#wifi-password"):
                control = wifi.locator(field)
                control.focus()
                self.assertEqual(control.evaluate("""el => {
                    const s = getComputedStyle(el);
                    return [el.matches(':focus-visible'), s.borderTopWidth,
                            s.borderTopColor, s.outlineWidth, s.outlineStyle,
                            s.outlineColor, s.outlineOffset];
                }"""), [True, "1px", "rgb(139, 116, 232)", "1px",
                         "solid", "rgb(139, 116, 232)", "-1px"])
        finally:
            page.close()

    def test_test_workspace_local_file_chooser_is_keyboard_accessible(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('test', null)")
            zone = page.locator("#drop-zone")
            expect(zone).to_be_visible()
            for action in (
                lambda: zone.click(),
                lambda: zone.press("Enter"),
                lambda: zone.press("Space"),
            ):
                self.assert_chooser(page, action, "local-file")
        finally:
            page.close()

    def test_redmine_attachment_choosers_preserve_native_default_action(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("openRedmineReplyModal('CtsNetTestCases','testConnection',0,'123')")
            modal = page.locator(".modal.show").last
            zone = modal.locator(".redmine-drop-zone")
            expect(zone).to_be_visible()
            input_id = modal.locator("input[data-redmine-files]").get_attribute("id")
            self.assert_chooser(page, zone.click, input_id)
            self.assert_chooser(page, lambda: zone.press("Enter"), input_id)
            page.goto(self.base_url + "/redmine-agent", wait_until="domcontentloaded")
            page.wait_for_function("typeof openRedmineReplyModal === 'function' && typeof _actClickById === 'function'")
            page.evaluate("openRedmineReplyModal('123','UI test reply',{})")
            modal = page.locator(".modal.show").last
            zone = modal.locator(".redmine-reply-drop")
            expect(zone).to_be_visible()
            input_id = modal.locator("input[data-redmine-files]").get_attribute("id")
            self.assert_chooser(page, zone.click, input_id)
            self.assert_chooser(page, lambda: zone.press("Space"), input_id)
        finally:
            page.close()
