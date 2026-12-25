"""Automation shared file browser and shell minimized dock tests."""

import re

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeAutomationBrowserTests(RuntimeUiHarness):
    def test_ats_existing_firmware_uses_shared_controller_browser(self):
        page = self.new_page()
        try:
            page.route("**/api/files/list", lambda route: route.fulfill(json={
                "success": True, "path": "/firmware", "files": [
                    {"name": "update.img", "type": "file", "size": 4096},
                    {"name": "notes.txt", "type": "file", "size": 24},
                    {"name": "archive", "type": "directory", "size": 0},
                ],
            }))
            self.goto_shell(page)
            page.evaluate("switchPage('automation', null)")
            ats = self.frame_for(page, "#automation-frame")
            ats.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            ats.locator('[data-workflow="create"]').click()
            ats.locator("#automation-flash-mode").select_option("firmware")
            edges = ats.locator("#automation-artifact").evaluate("""input => {
                const a = input.getBoundingClientRect();
                const local = document.querySelector('#automation-artifact-browse').getBoundingClientRect();
                const server = document.querySelector('[data-click="browseAutomationFirmware"]').getBoundingClientRect();
                return {inputY: a.y + a.height / 2, localY: local.y + local.height / 2,
                        serverY: server.y + server.height / 2, inputRight: a.right,
                        localLeft: local.left, localRight: local.right, serverLeft: server.left};
            }""")
            self.assertAlmostEqual(edges["inputY"], edges["localY"], delta=1)
            self.assertAlmostEqual(edges["localY"], edges["serverY"], delta=1)
            self.assertLess(edges["inputRight"], edges["localLeft"])
            self.assertLess(edges["localRight"], edges["serverLeft"])
            ats.locator('[data-click="browseAutomationFirmware"]').click()
            browser = page.locator("#file-browser-modal")
            expect(browser).to_be_visible()
            expect(browser.locator("#file-browser-title")).to_contain_text("Controller")
            expect(browser.locator("#file-browser-list")).to_contain_text("update.img")
            expect(browser.locator("#file-browser-list")).not_to_contain_text("notes.txt")
            browser.locator(".file-browser-item").filter(has_text="update.img").click()
            browser.locator('[data-click="confirmFileSelection"]').click()
            expect(browser).to_be_hidden()
            expect(ats.locator("#automation-artifact")).to_have_value("/firmware/update.img")
            expect(ats.locator("#build-config-section")).to_be_hidden()
            ats.locator("#task-wizard-next").click()
            expect(ats.locator("#automation-test-enabled")).to_be_visible()
            expect(ats.locator("#automation-worker")).to_be_hidden()
            ats.locator("#task-wizard-next").click()
            expect(ats.locator("#automation-worker")).to_be_visible()
            expect(ats.locator("#automation-test-enabled")).to_be_hidden()
            ats.locator("#task-wizard-back").click()
            ats.locator("#task-wizard-back").click()
            expect(ats.locator("#automation-artifact")).to_be_visible()
            expect(ats.locator("#automation-artifact")).to_have_value("/firmware/update.img")
            ats.locator("#automation-flash-mode").select_option("skip")
            expect(ats.locator("#automation-artifact-browse")).to_be_hidden()
        finally:
            page.close()

    def test_ats_retry_report_opens_shared_file_browser(self):
        page = self.new_page()
        try:
            page.route("**/api/test/suites/files?*", lambda route: route.fulfill(json={
                "success": True, "data": {"path": "results", "items": [
                    {"name": "2026.12.15_16.54.21.402_1281", "type": "directory"},
                    {"name": "notes", "type": "directory"},
                    {"name": "notes.txt", "type": "file"},
                ]},
            }))
            self.goto_shell(page)
            page.evaluate("switchPage('automation', null)")
            ats = self.frame_for(page, "#automation-frame")
            ats.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            ats.locator('[data-workflow="create"]').click()
            ats.locator("#task-wizard-next").click()
            ats.locator("#automation-test-module").fill("CtsCamera")
            ats.locator('[data-click="browseRetryReports"]').click()
            browser = page.locator("#file-browser-modal")
            expect(browser).to_be_visible()
            expect(browser.locator("#file-browser-title")).to_have_text("选择测试报告")
            expect(browser.locator(".file-browser-item")).to_have_count(1)
            browser.locator(".file-browser-item").click()
            browser.locator('[data-click="confirmFileSelection"]').click()
            expect(browser).to_be_hidden()
            expect(ats.locator("#automation-retry-dir")).to_have_value("2026.12.15_16.54.21.402_1281")
            expect(ats.locator("#automation-test-module")).to_have_value("")
            ats.locator('[data-click="clearRetryReportSelection"]').click()
            expect(ats.locator("#automation-retry-dir")).to_have_value("")
        finally:
            page.close()

    def test_ats_existing_firmware_local_picker_publishes_before_advancing(self):
        page = self.new_page()
        try:
            page.goto(f"{self.base_url}/automation?tab=create", wait_until="domcontentloaded")
            page.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            page.select_option("#automation-flash-mode", "firmware")
            page.fill("#automation-artifact", "/old/update.img")
            page.evaluate("""() => {
                window.getFirmwareUploadFingerprint = async () => 'test-fingerprint';
                window.uploadChunksWithElevationRecovery = (file, url, options) => {
                    window.testUpload = {name: file.name, url, fields: options.extraFormData};
                    return new Promise(resolve => { window.completeTestUpload = resolve; });
                };
            }""")
            published = "/firmware/browser-uploads/owner/digest/update.img"
            def publish(route):
                self.assertIn('name="ats_upload"', route.request.post_data)
                self.assertIn("publish", route.request.post_data)
                route.fulfill(json={"success": True, "data": {
                    "artifact_path": published, "sha256": "a" * 64,
                }})
            page.route("**/api/burn/firmware", publish)
            with page.expect_file_chooser() as chooser:
                page.locator("#automation-artifact-browse").click()
            chooser.value.set_files({"name": "update.img", "mimeType": "application/octet-stream", "buffer": b"firmware"})
            page.wait_for_function("typeof window.completeTestUpload === 'function'")
            expect(page.locator("#automation-artifact")).to_have_value("")
            page.locator("#task-wizard-next").click()
            expect(page.locator(".task-wizard")).to_have_attribute("data-wizard-step", "1")
            self.assertEqual(page.evaluate("window.testUpload"), {
                "name": "update.img", "url": "/api/burn/firmware",
                "fields": {"stage_only": "1", "ats_upload": "stage", "ats_image_kind": "firmware"},
            })
            page.evaluate("window.completeTestUpload({staged: true, upload_complete: true})")
            expect(page.locator("#automation-artifact")).to_have_value(published)
            expect(page.locator("#artifact-mode-hint")).to_have_count(0)
            page.locator("#task-wizard-next").click()
            expect(page.locator(".task-wizard")).to_have_attribute("data-wizard-step", "2")
        finally:
            page.close()

    def test_ats_create_minimize_uses_shell_unified_dock_without_overlap(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.set_viewport_size({"width": 1792, "height": 856})
            page.evaluate("""() => {
                ModalManager.open('test-results-modal');
                ModalManager.minimize('test-results-modal', '· CTS android-cts-17_r3');
            }""")
            results_chip = page.locator("#test-results-minimized")
            expect(results_chip).to_be_visible()
            page.evaluate("switchPage('automation', null)")
            ats = self.frame_for(page, "#automation-frame")
            ats.wait_for_function("document.documentElement.dataset.initialDataState === 'settled'")
            ats.locator('[data-workflow="create"]').click()
            wizard = ats.locator("#workflow-pane-create")
            expect(wizard).to_be_visible()
            wizard.get_by_role("button", name="缩小新建自动化任务").click()
            expect(wizard).to_be_hidden()
            expect(ats.locator("#ats-create-minimized")).to_be_hidden()
            shell_chip = page.locator(
                '.modal-minimized-dock > .modal-minimized-chip[data-embedded-minimized-for="workflow-pane-create"]'
            )
            expect(shell_chip).to_be_visible()
            expect(shell_chip.locator(".modal-minimized-title")).to_contain_text("新建自动化任务")
            results_box = results_chip.bounding_box()
            ats_box = shell_chip.bounding_box()
            self.assertAlmostEqual(results_box["x"], ats_box["x"], delta=1)
            self.assertAlmostEqual(results_box["width"], ats_box["width"], delta=1)
            self.assertAlmostEqual(results_box["height"], ats_box["height"], delta=1)
            self.assertLess(results_box["y"] + results_box["height"], ats_box["y"])
            page.evaluate("switchPage('report-analysis', null)")
            expect(shell_chip).to_be_visible()
            shell_chip.get_by_role("button", name="新建任务").click()
            expect(page.locator("#page-automation")).to_have_class(re.compile(r"\bactive\b"))
            expect(wizard).to_be_visible()
            expect(shell_chip).to_have_count(0)
            wizard.get_by_role("button", name="缩小新建自动化任务").click()
            expect(shell_chip).to_be_visible()
            shell_chip.get_by_role("button", name="关闭").click()
            expect(shell_chip).to_have_count(0)
            self.assertEqual(ats.evaluate("ModalLifecycle.minimizedIds()"), [])
        finally:
            page.close()
