"""Native chooser regression for clickable upload surfaces."""
from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeUploadInteractionTests(RuntimeUiHarness):
    def assert_chooser(self, page, action, input_id):
        with page.expect_file_chooser() as chooser:
            action()
        self.assertEqual(chooser.value.element.get_attribute("id"), input_id)
        return chooser.value

    def test_failed_chunk_batch_drains_siblings_before_elevation_recovery(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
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
