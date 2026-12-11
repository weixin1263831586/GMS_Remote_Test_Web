"""APK workbench presentation keeps existing upload, task and source handlers."""
from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeApkWorkbenchTests(RuntimeUiHarness):
    def test_task_history_header_is_selector_only_and_recovers_after_read_failure(self):
        page = self.new_page()
        requests = []
        task = {"task_id": "history-fixture", "filename": "sample.apk", "status": "completed"}

        def history_api(route):
            requests.append(route.request.url)
            if len(requests) == 1:
                route.fulfill(json={"success": False, "error": "temporary error"})
            else:
                route.fulfill(json={"success": True, "data": {"tasks": [task]}})

        try:
            page.route("**/api/apk/tasks", history_api)
            self.goto_shell(page)
            page.set_viewport_size({"width": 1792, "height": 856})
            page.evaluate("switchPage('apk-analysis', null)")
            header = page.locator("#page-apk-analysis .apk-task-history-controls")
            selector = header.get_by_role("combobox", name="最近任务")
            expect(selector).to_be_visible()
            expect(header.locator("label, button")).to_have_count(0)
            expect(selector.locator("option")).to_have_text("读取失败，点击重试")
            expect(selector).to_have_attribute("aria-busy", "false")
            box = selector.bounding_box()
            self.assertAlmostEqual(box["width"], 300, delta=0.1)
            self.assertAlmostEqual(box["height"], 24, delta=0.1)
            selector.focus()
            expect(selector.locator("option")).to_have_count(2)
            expect(selector.locator('option[value="history-fixture"]')).to_have_text("sample.apk · 已完成")
            expect(selector).to_have_attribute("aria-busy", "false")
            self.assertEqual(len(requests), 2)
            self.assertIsNone(selector.get_attribute("data-history-failed"))
        finally:
            page.close()

    def test_manifest_metadata_uses_shared_single_row_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('apk-analysis', null)")
            page.wait_for_function("typeof loadApkManifest === 'function'")
            manifest = {
                "package": "com.google.android.features.gts",
                "versionName": "17", "versionCode": "37",
                "minSdkVersion": "24", "targetSdkVersion": "35",
            }
            raw_xml = '<manifest package="com.google.android.features.gts"/>'
            page.route("**/api/apk/manifest/ui-metadata-fixture", lambda route: route.fulfill(
                json={"success": True, "data": {"manifest": manifest, "raw_xml": raw_xml}}
            ))
            page.evaluate("""() => {
                setApkUploadEmpty(false);
                document.querySelector('#apk-analysis-status').style.display = 'block';
                document.querySelector('#apk-analysis-result').style.display = 'flex';
                switchApkTab('manifest');
                window.apkCurrentTaskId = 'ui-metadata-fixture';
            }""")
            panel = page.locator('#apk-manifest-info > .ui-panel-frame')
            fields = panel.locator('.ui-detail-pair--compact')
            strip = panel.locator('.ui-detail-strip')
            for include_activity in (False, True):
                if include_activity:
                    manifest["launchActivity"] = "com.example." + "VeryLongActivityName" * 12
                self.assertTrue(page.evaluate("loadApkManifest()"))
                expect(fields).to_have_count(4 if include_activity else 3)
                expect(page.locator('#apk-raw-xml')).to_have_text(raw_xml)
                expect(fields.first).to_contain_text(manifest["package"])
                if include_activity:
                    expect(fields.last).to_contain_text(manifest["launchActivity"])
                for width, height in ((1792, 856), (1440, 900), (1280, 800), (960, 720)):
                    with self.subTest(viewport=width, activity=include_activity):
                        page.set_viewport_size({"width": width, "height": height})
                        box = panel.bounding_box()
                        self.assertEqual(box["height"], 36)
                        self.assertEqual(page.locator('.apk-tab-actions').bounding_box()["height"], 36)
                        self.assertEqual(page.locator('#apk-tab-manifest summary').bounding_box()["height"], 36)
                        for field in fields.all():
                            rect = field.bounding_box()
                            self.assertEqual(rect["height"], 24)
                            self.assertEqual(rect["y"] - box["y"], 6)
                        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0)
                        if include_activity:
                            self.assertTrue(strip.evaluate("el => el.scrollWidth > el.clientWidth"))
                            strip.evaluate("el => { el.scrollLeft = el.scrollWidth; }")
                            self.assertGreater(strip.evaluate("el => el.scrollLeft"), 0)
        finally:
            page.close()

    def test_empty_and_active_source_workspaces_have_stable_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('apk-analysis', null)")
            page.wait_for_function("typeof switchApkTab === 'function'")
            expect(page.locator('#apk-upload-zone')).to_be_visible()
            expect(page.locator('#apk-task-history')).to_be_visible()
            self.assertEqual(page.locator('[data-apk-tab]').count(), 3)
            self.assertEqual(page.locator('#apk-file-input').get_attribute('accept'), '.apk,.jar')

            # Simulate a completed item through the same state/render methods:
            # never submit files, invoke jadx, or touch a real Controller task.
            page.evaluate("""() => {
                setApkUploadEmpty(false);
                document.querySelector('#apk-analysis-status').style.display = 'block';
                document.querySelector('#apk-analysis-result').style.display = 'flex';
                document.querySelector('#apk-file-name').textContent = 'sample.apk';
                document.querySelector('#apk-analysis-state').textContent = '分析完成';
                document.querySelector('#apk-source-tree').dataset.loaded = 'true';
                document.querySelector('#apk-permissions-list').dataset.loaded = 'true';
                switchApkTab('source');
                const item = document.createElement('div');
                item.className = 'apk-tree-item file';
                item.dataset.apkPath = 'java/com/example/Sample.java';
                item.textContent = 'Sample.java';
                document.querySelector('#apk-source-tree').appendChild(item);
                window.apkOpenFiles.set(item.dataset.apkPath, {
                    contentHtml: '<div class="apk-code-line"><span class="apk-code-line-no">1</span>'
                      + '<span class="apk-code-text">class Sample {}</span></div>'
                });
                activateApkFileTab(item.dataset.apkPath);
            }""")
            expect(page.locator('[data-apk-tab="source"]')).to_have_attribute('aria-selected', 'true')
            expect(page.locator('#apk-source-tree .apk-tree-item.selected')).to_have_count(1)
            expect(page.locator('#apk-source-placeholder')).to_be_hidden()
            expect(page.locator('#apk-file-viewer')).to_be_visible()
            expect(page.locator('#apk-file-path')).to_contain_text('Sample.java')

            # The status pane uses a 0.3s fadeIn/translate animation. Measure
            # its settled layout rather than the intermediate frame, while
            # preserving the original side-by-side geometry assertion.
            page.wait_for_timeout(380)

            for width, height in ((1792, 856), (1440, 900), (1280, 800)):
                with self.subTest(viewport=(width, height)):
                    page.set_viewport_size({'width': width, 'height': height})
                    metrics = page.evaluate("""() => {
                        // The shell also contains a hidden report-analysis upload
                        // frame. Never measure that first global match.
                        const scope = document.querySelector('#page-apk-analysis');
                        const box = name => (
                            name === '#page-apk-analysis' ? scope : scope.querySelector(name)
                        ).getBoundingClientRect();
                        const root = box('#page-apk-analysis');
                        const intake = box('.apk-intake-row');
                        const upload = box('.analysis-upload-frame');
                        const status = box('#apk-analysis-status');
                        const tabBar = box('.apk-tab-actions');
                        const workbench = box('#apk-tab-source');
                        const tree = box('.apk-source-tree-pane');
                        const viewer = box('#apk-file-viewer');
                        return {
                            outerOverflow: document.documentElement.scrollWidth - innerWidth,
                            sameTaskRow: Math.abs(upload.top - status.top),
                            uploadTop: upload.top,
                            statusTop: status.top,
                            uploadHeight: upload.height,
                            statusHeight: status.height,
                            uploadEmpty: document.getElementById('apk-upload-zone').classList.contains('upload-empty'),
                            intakeGridColumns: getComputedStyle(document.querySelector('.apk-intake-row')).gridTemplateColumns,
                            tabBelowIntake: tabBar.top >= intake.bottom - 1,
                            workbenchInside: workbench.bottom <= root.bottom + 2,
                            treeAndViewerSameTop: Math.abs(tree.top - viewer.top),
                            treeWidth: tree.width,
                            viewerWidth: viewer.width,
                            viewerHeight: viewer.height,
                        };
                    }""")
                    self.assertLessEqual(metrics['outerOverflow'], 2, metrics)
                    self.assertLessEqual(metrics['sameTaskRow'], 2, metrics)
                    self.assertTrue(metrics['tabBelowIntake'], metrics)
                    self.assertTrue(metrics['workbenchInside'], metrics)
                    self.assertEqual(metrics['treeAndViewerSameTop'], 0, metrics)
                    for selector in ('.apk-source-tree-heading', '#apk-file-tabs', '#apk-file-path', '.apk-tab-actions'):
                        self.assertEqual(page.locator(selector).bounding_box()['height'], 36, selector)
                    self.assertEqual(page.locator('.apk-source-tree-heading').bounding_box()['y'],
                                     page.locator('#apk-file-tabs').bounding_box()['y'])
                    bar = page.locator('.apk-tab-actions').bounding_box()
                    for control in page.locator('.apk-search-container > :is(input,button)').all():
                        box = control.bounding_box()
                        self.assertEqual(box['height'], 24)
                        self.assertEqual(box['y'] - bar['y'], 6)
                    self.assertEqual(metrics['treeWidth'], 250, metrics)
                    self.assertGreater(metrics['viewerWidth'], 180, metrics)
                    self.assertGreater(metrics['viewerHeight'], 200, metrics)

            # Enter through the real Shell sidebar keyboard path. No Tab click
            # or explicit Tab focus may be needed before the first arrow.
            self.show_all_sidebar_pages(page)
            page.evaluate("focusSidebarNavigationTarget('apk-analysis')")
            page.keyboard.press('ArrowUp')
            self.assertNotEqual(page.evaluate('currentPage'), 'apk-analysis')
            page.keyboard.press('ArrowDown')
            expect(page.locator('#page-apk-analysis')).to_be_visible()
            expect(page.locator('#page-apk-analysis')).to_be_focused()
            expect(page.locator('[data-apk-tab="source"]')).to_have_attribute('aria-selected', 'true')
            page.keyboard.press('ArrowRight')
            expect(page.locator('[data-apk-tab="manifest"]')).to_have_attribute('aria-selected', 'true')
            page.keyboard.press('ArrowRight')
            expect(page.locator('[data-apk-tab="permissions"]')).to_have_attribute('aria-selected', 'true')
            page.keyboard.press('ArrowLeft')
            expect(page.locator('[data-apk-tab="manifest"]')).to_have_attribute('aria-selected', 'true')
            page.keyboard.press('ArrowLeft')
            expect(page.locator('[data-apk-tab="source"]')).to_have_attribute('aria-selected', 'true')
            page.locator('#apk-file-search').focus()
            page.keyboard.press('ArrowLeft')
            expect(page.locator('[data-apk-tab="source"]')).to_have_attribute('aria-selected', 'true')
            expect(page.locator('#apk-file-search')).to_be_focused()

            handle = page.locator('#apk-tab-source > .ui-workspace-resizer')
            sidebar = page.locator('#apk-tab-source > .ui-sidebar-list')
            handle.focus()
            handle.press('ArrowRight')
            self.assertEqual(sidebar.bounding_box()['width'], 266)
            expect(page.locator('[data-apk-tab="source"]')).to_have_attribute('aria-selected', 'true')
            handle.press('Home')
            self.assertEqual(sidebar.bounding_box()['width'], 250)
            handle.dblclick(position={"x": 4, "y": 40})
            self.assertEqual(sidebar.bounding_box()['width'], 250)
            top_tabs = page.locator('#page-apk-analysis .workspace-tabs--content > [role="tab"]')
            top_tabs.first.evaluate("el => { el.parentElement.scrollLeft = 0; }")
            self.assertEqual(top_tabs.first.bounding_box()['x'],
                             page.locator('.apk-tab-actions').bounding_box()['x'])
            for tab in top_tabs.all():
                self.assertEqual(tab.bounding_box()['width'], 110)
                self.assertEqual(tab.bounding_box()['height'], 36)
            top_tabs.last.focus()
            top_tabs.last.press('ArrowRight')
            expect(top_tabs.first).to_have_attribute('aria-selected', 'true')
            self.assertEqual(page.locator('#apk-tab-manifest summary').bounding_box()['height'], 36)
            self.assertEqual(top_tabs.first.evaluate("el => getComputedStyle(el).backgroundImage"), 'none')
            self.assertEqual(top_tabs.first.evaluate("el => getComputedStyle(el).backgroundColor"), 'rgba(0, 0, 0, 0)')
            self.assertEqual(top_tabs.first.evaluate("el => getComputedStyle(el, '::after').height"), '2px')
            top_tabs.first.press('ArrowRight')
            expect(top_tabs.nth(1)).to_have_attribute('aria-selected', 'true')
            self.assertEqual(page.locator('#apk-tab-permissions .ui-workspace-toolbar').bounding_box()['height'], 36)
            top_tabs.nth(1).press('ArrowLeft')
            expect(top_tabs.first).to_have_attribute('aria-selected', 'true')
            top_tabs.first.press('End')
            expect(top_tabs.last).to_have_attribute('aria-selected', 'true')
            page.evaluate("""() => {
                window.apkOpenFiles.set('java/Other.java', {contentHtml: 'class Other {}'});
                activateApkFileTab('java/Other.java');
            }""")
            file_tabs = page.locator('#apk-file-tabs > [role="tab"]')
            file_tabs.last.focus()
            file_tabs.last.press('ArrowLeft')
            expect(file_tabs.first).to_have_attribute('aria-selected', 'true')
            expect(file_tabs.first).to_be_focused()
            expect(file_tabs.first.locator('.workspace-file-tab-close')).to_be_visible()
            expect(file_tabs.first).to_have_attribute('aria-keyshortcuts', 'Delete')
            file_tabs.first.press('Delete')
            expect(file_tabs).to_have_count(1)
            expect(file_tabs.first).to_be_focused()
            expect(file_tabs.first).to_have_attribute('aria-selected', 'true')
            page.evaluate("closeApkFileViewer()")
            expect(page.locator('#apk-source-placeholder')).to_be_visible()
            expect(page.locator('#apk-file-viewer')).to_be_hidden()
            page.evaluate("switchApkTab('permissions')")
            expect(page.locator('[data-apk-tab="permissions"]')).to_have_attribute('aria-selected', 'true')
            expect(page.locator('[data-apk-tab="source"]')).to_have_attribute('aria-selected', 'false')
        finally:
            page.close()
