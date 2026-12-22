"""Report workbench: preserve failure indices, actions and APK dimensions."""
import os
from pathlib import Path

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeReportWorkbenchTests(RuntimeUiHarness):
    def test_report_diagnosis_replacement_cancels_and_discards_old_response(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""async () => {
                window.currentReportAnalysisData = {
                    report_name: 'fixture', failures: [{name: 'first'}, {name: 'second'}]
                };
                const original = window.apiCall;
                const originalRender = window.renderReportDiagnosis;
                const originalNotify = window.notifyOperationResult;
                const requests = [];
                const rendered = [];
                window.apiCall = (url, method, body, options) => {
                    if (url !== '/api/reports/diagnose') return original(url, method, body, options);
                    return new Promise(resolve => requests.push({resolve, signal: options.signal}));
                };
                window.renderReportDiagnosis = data => rendered.push(data.test_name);
                window.notifyOperationResult = () => {};
                try {
                    const first = runReportDiagnosis(0);
                    const second = runReportDiagnosis(1);
                    requests[1].resolve({success: true, data: {test_name: 'second'}});
                    await second;
                    requests[0].resolve({success: true, data: {test_name: 'first'}});
                    await first;
                    const third = runReportDiagnosis(0);
                    clearReportAnalysisActivity();
                    requests[2].resolve({success: true, data: {test_name: 'cleared'}});
                    await third;
                    return {replaced: requests[0].signal.aborted,
                            cleared: requests[2].signal.aborted, rendered};
                } finally {
                    window.apiCall = original;
                    window.renderReportDiagnosis = originalRender;
                    window.notifyOperationResult = originalNotify;
                }
            }""")
            self.assertEqual(result, {"replaced": True, "cleared": True, "rendered": ["second"]})
        finally:
            page.close()

    def test_dynamic_report_provenance_uses_shared_dense_controls(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.set_viewport_size({"width": 1440, "height": 900})
            page.evaluate("switchPage('report-analysis', null)")
            page.evaluate("""() => displayReportAnalysis({
                report_name: 'provenance-fixture.xml',
                summary: {total: 1, pass: 1, fail: 0, pass_rate: '100%'},
                provenance: {cluster_job_id: 'job', automation_run_id: 'run',
                    gerrit_change_id: 'change', redmine_issue_id: '123'},
                failures: []
            })""")
            controls = page.locator("#report-details [data-provenance-page]")
            expect(controls).to_have_count(4)
            for control in controls.all():
                expect(control).to_be_visible()
                self.assertEqual(control.bounding_box()["height"], 24)
                self.assertIn("ui-control--dense", control.get_attribute("class"))
        finally:
            page.close()

    def test_report_failure_selection_and_reentry(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('report-analysis', null)")
            expect(page.locator("#report-upload-zone")).to_be_visible()
            self.assertTrue(page.locator("#report-upload-zone").evaluate(
                "element => element.classList.contains('upload-empty')"
            ))
            self.assertEqual(
                page.locator("#report-file-input").get_attribute("accept"),
                ".xml,.zip,.rar,.tar,.tar.gz,.txt,.log",
            )

            page.evaluate("""() => displayReportAnalysis({
                report_name: 'Redmine-48231-2026.11.16_17.04.22.327_8108_CtsWindowManagerDeviceActivity.zip',
                summary: {total: 17, pass: 15, fail: 2, pass_rate: '88.24%'},
                details: {
                    test_type: 'CTS', suite_version: '16_r2',
                    android_version: '16', soc_platform: 'RK3588'
                },
                failures: [{
                    module: 'CtsAppTestCases',
                    name: 'com.example.ActivityManagerTest#testBackground',
                    reason: 'AssertionError: expected true\\n at Example.java:42'
                }, {
                    module: 'CtsSecurityTestCases',
                    name: 'com.example.PackageSignatureTest#testSignature',
                    reason: 'SecurityException: invalid signature\\n at Verify.java:88'
                }],
            })""")
            expect(page.locator("#report-active-file")).to_be_visible()
            expect(page.locator("#report-active-name")).to_contain_text("48231")
            expect(page.locator("#report-summary")).to_contain_text("88.24%")
            expect(page.locator(".report-overview-heading")).to_have_count(0)
            expect(page.get_by_role("button", name="发送邮件")).to_be_visible()
            expect(page.locator("#report-active-file").get_by_role("button", name="关闭")).to_be_visible()
            self.assertEqual(page.locator(".report-overview-line").count(), 1)
            expect(page.locator("#report-failure-list .report-failure-card")).to_have_count(2)
            expect(page.locator("#report-failure-list .report-failure-preview")).to_have_count(0)
            expect(page.locator("#report-failure-detail .report-detail-fields")).to_have_count(0)
            expect(page.locator("#report-failure-detail .report-detail-source")).to_contain_text(
                "未发现原始 host_log"
            )
            self.assertIsNotNone(page.locator("#report-file-input").get_attribute("multiple"))
            page.evaluate("""() => {
                window.currentReportAnalysisData.analysis_sources = {
                    host_logs: ['logs/inv_1/host_log_1.txt']
                };
                selectReportFailure(0);
            }""")
            expect(page.locator("#report-failure-detail .report-detail-source")).to_contain_text(
                "已发现 host_log，但未匹配该用例"
            )
            expect(page.locator("#report-failure-detail")).to_be_visible()
            expect(page.locator("#report-failure-detail .report-stack")).to_contain_text("Example.java:42")
            expect(page.locator("#report-failure-header-actions .report-failure-action")).to_have_count(3)
            expect(page.locator("#report-failure-detail .report-failure-action")).to_have_count(0)
            self.assertEqual(
                page.locator("#report-failure-header-actions .report-failure-action.diagnose").get_attribute("data-a0"),
                "0",
            )
            page.evaluate("""() => {
                window.currentReportAnalysisData.failures[1].raw_log = [
                    '11-16 17:13:33 I/ModuleListener: [1/1] m10r0800015 '
                        + 'CtsSecurityTestCases com.example.PackageSignatureTest#testSignature '
                        + 'FAILURE: SecurityException: invalid signature',
                    ' at Verify.java:88'
                ].join('\\n');
            }""")
            page.locator('[data-report-failure-index="1"]').click()
            expect(page.locator("#report-failure-detail .report-stack")).to_contain_text("Verify.java:88")
            expect(page.locator("#report-failure-detail .report-stack")).to_contain_text(
                "11-16 17:13:33 I/ModuleListener:"
            )
            expect(page.locator("#report-failure-detail .report-stack")).to_contain_text("FAILURE:")
            expect(page.locator("#report-failure-detail .report-detail-source")).to_have_count(0)
            expect(page.locator("#report-failure-detail .report-detail-fields")).to_have_count(0)
            expect(page.locator("#report-failure-detail .report-detail-heading")).to_contain_text(
                "PackageSignatureTest"
            )
            self.assertEqual(
                page.locator("#report-failure-header-actions .report-failure-action.diagnose").get_attribute("data-a0"),
                "1",
            )
            self.assertEqual(
                page.locator("#report-failure-header-actions .report-failure-action.reply").get_attribute("data-a3"),
                "48231",
            )
            expect(page.locator('#report-failure-list .report-failure-card.selected')).to_have_count(1)
            expect(page.locator('#report-failure-header-actions .report-failure-action.test')).to_be_visible()
            expect(page.locator('#report-failure-header-actions .report-failure-action.diagnose')).to_be_visible()

            for width, height in ((1792, 856), (1440, 900), (1280, 800)):
                with self.subTest(viewport=(width, height)):
                    page.set_viewport_size({"width": width, "height": height})
                    metrics = page.evaluate("""() => {
                        const rect = selector =>
                            document.querySelector(selector).getBoundingClientRect();
                        const page = rect('#page-report-analysis');
                        const drop = rect('#report-upload-zone');
                        const current = rect('#report-active-file');
                        const results = rect('#report-failures');
                        const list = rect('#report-failure-list');
                        const detail = rect('#report-failure-detail');
                        return {
                            control: getComputedStyle(
                                document.querySelector('#report-active-file [data-click="sendReportAnalysisEmail"]')
                            ).height,
                            summaryHeight: rect('.report-overview-line').height,
                            overviewHeight: rect('.report-overview').height,
                            logLeftGap: rect('.report-stack').left - detail.left,
                            logRightGap: detail.right - rect('.report-stack').right,
                            logBottomGap: detail.bottom - rect('.report-stack').bottom,
                            logTopGap: rect('.report-stack').top - rect('.report-detail-heading').bottom,
                            logNumberShared: document.querySelector('.report-stack-number').classList.contains('ui-source-line-number'),
                            groupDisplays: [...document.querySelectorAll('#report-summary > .ui-detail-strip-group')].map(node => getComputedStyle(node).display),
                            summaryDisplay: getComputedStyle(document.querySelector('#report-summary')).display,
                            summaryMargin: getComputedStyle(document.querySelector('#report-summary')).marginBottom,
                            paneGap: detail.left - list.right,
                            headingHeight: rect('.report-failure-heading').height,
                            headingGap: list.top - rect('.report-failure-heading').bottom,
                            paneOrigin: list.left - rect('.report-overview').left,
                            paneRightInset: rect('.report-overview').right - detail.right,
                            splitterOrigin: rect('.report-failure-layout > .ui-workspace-resizer').left - rect('.report-overview').left,
                            rightPaneOrigin: detail.left - rect('.report-overview').left,
                            splitterWidth: rect('.report-failure-layout > .ui-workspace-resizer').width,
                            listBorder: getComputedStyle(document.querySelector('#report-failure-list')).borderRight,
                            detailBorder: getComputedStyle(document.querySelector('#report-failure-detail')).borderLeft,
                            detailBorderWidth: parseFloat(getComputedStyle(document.querySelector('#report-failure-detail')).borderLeftWidth),
                            summaryItems: [...document.querySelectorAll(
                                '#report-summary .report-summary-stats > div,'
                                + '#report-summary .report-summary-context > div'
                            )].map(node => ({
                                top: node.getBoundingClientRect().top,
                                height: node.getBoundingClientRect().height,
                                width: node.getBoundingClientRect().width,
                                labelWidth: node.querySelector('.summary-label').getBoundingClientRect().width,
                                valueWidth: node.querySelector('.summary-value').getBoundingClientRect().width
                            })),
                            reportNameTitle: document.querySelector(
                                '#report-summary .report-summary-report'
                            ).title,
                            reportNameWrap: getComputedStyle(document.querySelector(
                                '#report-summary .report-summary-report'
                            )).whiteSpace,
                            actionCenter: (() => { const b = rect('#report-active-file [data-click="sendReportAnalysisEmail"]'); return b.top + b.height / 2; })(),
                            statusCenter: (() => { const b = rect('#report-active-file .analysis-status-row'); return b.top + b.height / 2; })(),
                            summaryWidth: rect('#report-summary').width,
                            summaryContentRight: rect('#report-summary .report-summary-report').right,
                            summaryRight: rect('#report-summary').right,
                            headerRight: rect('.report-failure-heading').right,
                            headerActionsRight: rect('.report-failure-header-actions').right,
                            headerActionsTop: rect('.report-failure-header-actions').top,
                            headingTop: rect('.report-failure-heading').top,
                            summaryOverflow: document.querySelector('#report-summary').scrollWidth
                                > document.querySelector('#report-summary').clientWidth + 2,
                            uploadHeight: drop.height,
                            uploadSameRow: Math.abs(drop.top - current.top),
                            listSameRow: Math.abs(list.top - detail.top),
                            listWidth: list.width, detailWidth: detail.width,
                            resultsWithinPage: results.bottom <= page.bottom + 2,
                            rootOverflow: document.documentElement.scrollWidth - innerWidth
                        };
                    }""")
                    self.assertEqual(metrics["control"], "24px", metrics)
                    # The parent frame contributes its two border pixels.
                    self.assertEqual(metrics["summaryHeight"], 34, metrics)
                    self.assertEqual(metrics["overviewHeight"], 36, metrics)
                    self.assertEqual(metrics["groupDisplays"], ["contents", "contents"], metrics)
                    self.assertEqual(metrics["summaryDisplay"], "flex", metrics)
                    self.assertEqual(metrics["summaryMargin"], "0px", metrics)
                    self.assertEqual(metrics["paneGap"], metrics["splitterWidth"], metrics)
                    self.assertEqual(metrics["paneGap"], 8, metrics)
                    self.assertEqual(metrics["headingHeight"], 36, metrics)
                    self.assertEqual(metrics["headingGap"], 0, metrics)
                    self.assertEqual(metrics["paneOrigin"], 0, metrics)
                    self.assertEqual(metrics["paneRightInset"], 0, metrics)
                    self.assertEqual(metrics["splitterOrigin"], 250, metrics)
                    self.assertEqual(metrics["rightPaneOrigin"], 258, metrics)
                    self.assertEqual(metrics["listBorder"], metrics["detailBorder"], metrics)
                    self.assertEqual(metrics["detailBorderWidth"], 1, metrics)
                    # A single public frame pixel, with no additional content margin.
                    for key in ("logLeftGap", "logRightGap", "logBottomGap"):
                        self.assertEqual(metrics[key], 1, metrics)
                    self.assertEqual(metrics["logTopGap"], 0, metrics)
                    self.assertTrue(metrics["logNumberShared"], metrics)
                    for item in metrics["summaryItems"]:
                        self.assertEqual(item["height"], 24, metrics)
                    self.assertEqual(len(metrics["summaryItems"]), 9, metrics)
                    # Fail / pass-rate cells are 130px, the test-type cell is
                    # 190px, and every other semantic cell stays at 150px.
                    expected_widths = (150, 150, 130, 130, 190, 150, 150, 150)
                    for item, cell_width in zip(metrics["summaryItems"][:-1], expected_widths):
                        self.assertAlmostEqual(item["width"], cell_width, delta=1, msg=metrics)
                        self.assertGreaterEqual(
                            item["width"], item["labelWidth"] + item["valueWidth"], metrics
                        )
                    self.assertGreaterEqual(metrics["summaryItems"][-1]["width"], 300, metrics)
                    self.assertEqual(metrics["reportNameWrap"], "nowrap", metrics)
                    self.assertEqual(
                        metrics["reportNameTitle"],
                        "Redmine-48231-2026.11.16_17.04.22.327_8108_CtsWindowManagerDeviceActivity.zip",
                    )
                    if width == 1280:
                        self.assertTrue(metrics["summaryOverflow"], metrics)
                    self.assertLessEqual(
                        max(item["top"] for item in metrics["summaryItems"])
                        - min(item["top"] for item in metrics["summaryItems"]), 0, metrics
                    )
                    self.assertLessEqual(
                        abs(metrics["statusCenter"] - metrics["actionCenter"]), 1, metrics
                    )
                    self.assertLessEqual(metrics["uploadSameRow"], 2, metrics)
                    self.assertGreater(metrics["summaryWidth"], 550, metrics)
                    self.assertLessEqual(metrics["headerRight"] - metrics["headerActionsRight"], 16, metrics)
                    self.assertLessEqual(abs(metrics["headerActionsTop"] - metrics["headingTop"]), 14, metrics)
                    if not metrics["summaryOverflow"]:
                        self.assertLessEqual(metrics["summaryRight"] - metrics["summaryContentRight"], 16, metrics)
                    self.assertEqual(metrics["listSameRow"], 0, metrics)
                    self.assertEqual(metrics["listWidth"], 250, metrics)
                    self.assertGreater(metrics["detailWidth"], 220, metrics)
                    handle = page.locator('.report-failure-layout > .ui-workspace-resizer')
                    handle.focus()
                    handle.press('ArrowRight')
                    self.assertEqual(page.locator('#report-failure-list').bounding_box()['width'], 266)
                    handle.press('Home')
                    self.assertEqual(page.locator('#report-failure-list').bounding_box()['width'], 250)
                    self.assertEqual(page.locator(
                        "#report-failure-detail .report-stack-text"
                    ).first.evaluate("el => getComputedStyle(el).whiteSpace"), "pre-wrap")
                    self.assertTrue(metrics["resultsWithinPage"], metrics)
                    self.assertLessEqual(metrics["rootOverflow"], 2, metrics)
                    preview_dir = os.getenv("GMS_UI_PREVIEW_DIR")
                    if preview_dir and width == 1792:
                        target = Path(preview_dir)
                        target.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(target / "report-workbench.png"))

            page.evaluate("resetReportAnalysis()")
            expect(page.locator("#report-analysis-result")).to_be_hidden()
            expect(page.locator("#report-failure-header-actions .report-failure-action")).to_have_count(0)
            expect(page.locator("#report-active-file")).to_be_hidden()
            expect(page.locator("#report-upload-zone")).to_be_visible()
            self.assertTrue(page.locator("#report-upload-zone").evaluate(
                "element => element.classList.contains('upload-empty')"
            ))
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_large_cts_counts_fit_fixed_single_row_summary_chips(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('report-analysis', null)")
            page.evaluate("""() => displayReportAnalysis({
                report_name: '2026.10.14_15.28.47.806_5426',
                summary: {total: 3038784, pass: 3036568, fail: 2216, pass_rate: '99.93%'},
                details: {
                    test_type: 'CTS', suite_version: '17_r2',
                    android_version: '17', soc_platform: 'RK3572S'
                },
                failures: [{module: 'CtsAppOps2TestCases',
                            name: 'android.app.appops2.cts.AppOpsLoggingTest#requestInstall',
                            reason: 'java.lang.IndexOutOfBoundsException'}]
            })""")
            expected = (
                (".report-summary-total", "3038784", 150),
                (".report-summary-pass", "3036568", 150),
                (".report-summary-fail", "2216", 130),
                (".report-summary-pass-rate", "99.93%", 130),
                (".report-summary-test-type", "CTS", 190),
                (".report-summary-suite-version", "17_r2", 150),
                (".report-summary-android-version", "17", 150),
                (".report-summary-soc-platform", "RK3572S", 150),
            )
            for selector, value, width in expected:
                cell = page.locator("#report-summary " + selector)
                expect(cell).to_have_count(1)
                expect(cell.locator(".summary-value")).to_have_text(value)
                geom = cell.evaluate("""el => ({
                    width: el.getBoundingClientRect().width,
                    valueFits: el.querySelector('.summary-value').scrollWidth
                        <= el.querySelector('.summary-value').clientWidth + 1
                })""")
                self.assertAlmostEqual(geom["width"], width, delta=1, msg=(selector, geom))
                self.assertTrue(geom["valueFits"], (selector, geom))
            self.assertEqual(page.locator("#report-summary").evaluate(
                "el => getComputedStyle(el).flexWrap"
            ), "nowrap")
        finally:
            page.close()


    def test_gts_eight_fixed_summary_cells_on_lab_chromium(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('report-analysis', null)")
            page.evaluate("""() => displayReportAnalysis({
                report_name: 'Redmine-662309-GtsAppBindingTestCases.zip',
                summary: {total: 1, pass: 0, fail: 1, pass_rate: '0.00%'},
                details: {
                    test_type: 'GTS', suite_version: '14_r3',
                    android_version: '17', soc_platform: 'RK3572S'
                },
                failures: [{
                    module: 'GtsAppBindingTestCases',
                    name: 'com.google.android.gts.appbinding.AppBindingTest#testDispatchAppService',
                    reason: 'FAILURE: expected not to be: 2'
                }]
            })""")
            expected = (
                ("总用例数：", "1", 150), ("通过：", "0", 150), ("失败：", "1", 130),
                ("通过率：", "0.00%", 130), ("测试类型：", "GTS", 190),
                ("套件版本：", "14_r3", 150), ("Android版本：", "17", 150),
                ("SOC平台：", "RK3572S", 150),
            )
            for width in (1792, 1440, 1280):
                with self.subTest(viewport_width=width):
                    page.set_viewport_size({"width": width, "height": 856})
                    measured = page.locator(
                        "#report-summary .report-summary-stats > div, "
                        "#report-summary .report-summary-context > div"
                    ).evaluate_all("""nodes => nodes.map(node => ({
                        label: node.querySelector('.summary-label')?.textContent,
                        value: node.querySelector('.summary-value')?.textContent,
                        width: node.getBoundingClientRect().width,
                        top: node.getBoundingClientRect().top,
                        valueFits: node.querySelector('.summary-value').scrollWidth
                            <= node.querySelector('.summary-value').clientWidth + 1
                    }))""")
                    self.assertEqual(len(measured), 9, measured)
                    for item, (label, value, cell_width) in zip(measured[:8], expected):
                        self.assertEqual((item["label"], item["value"]), (label, value))
                        self.assertAlmostEqual(
                            item["width"], cell_width, delta=1, msg=measured
                        )
                        self.assertTrue(item["valueFits"], (item, measured))
                    self.assertEqual(measured[8]["label"], "测试报告：")
                    self.assertGreaterEqual(measured[8]["width"], 300)
                    self.assertLessEqual(
                        max(item["top"] for item in measured)
                        - min(item["top"] for item in measured), 1, measured
                    )
                    self.assertLessEqual(page.evaluate(
                        "document.documentElement.scrollWidth - innerWidth"
                    ), 2)
                    screenshot_dir = os.getenv("GMS_UI_PREVIEW_DIR")
                    if screenshot_dir:
                        target = Path(screenshot_dir)
                        target.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(target / f"report-gts-cell-widths-{width}.png"))
        finally:
            page.close()

    def test_empty_upload_surfaces_match_apk_workbench(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('apk-analysis', null)")
            apk = page.evaluate("""() => ({
                surface: getComputedStyle(document.querySelector('#apk-upload-zone')).backgroundColor,
                frame: getComputedStyle(
                    document.querySelector('#page-apk-analysis .analysis-upload-frame')
                ).backgroundColor,
                page: getComputedStyle(document.querySelector('#page-apk-analysis')).backgroundColor
            })""")
            page.evaluate("switchPage('report-analysis', null)")
            report = page.evaluate("""() => ({
                surface: getComputedStyle(document.querySelector('#report-upload-zone')).backgroundColor,
                frame: getComputedStyle(
                    document.querySelector('#page-report-analysis .analysis-upload-frame')
                ).backgroundColor,
                page: getComputedStyle(document.querySelector('#page-report-analysis')).backgroundColor
            })""")
            self.assertEqual(report, apk, (report, apk))
        finally:
            page.close()

    def test_apk_and_report_share_empty_and_active_intake_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.set_viewport_size({"width": 1792, "height": 960})

            def measure(name, active):
                return page.evaluate("""({name, active}) => {
                    const root = document.getElementById('page-' + name);
                    const lane = root.querySelector('.analysis-intake');
                    const zone = lane.querySelector('.analysis-upload-surface');
                    const row = zone.querySelector('.analysis-upload-row');
                    const symbol = row.querySelector('.analysis-upload-symbol');
                    const button = row.querySelector('button');
                    const card = lane.querySelector('.analysis-status-card');
                    const z = zone.getBoundingClientRect();
                    const r = row.getBoundingClientRect();
                    const c = card.getBoundingClientRect();
                    const rect = el => el.getBoundingClientRect();
                    const style = getComputedStyle(zone);
                    const cardStyle = getComputedStyle(card);
                    const tokens = getComputedStyle(document.documentElement);
                    const token = name => parseFloat(tokens.getPropertyValue(name));
                    const title = card.querySelector('.analysis-status-name');
                    const track = card.querySelector('.analysis-status-track');
                    const status = card.querySelector('.analysis-status-text');
                    const main = card.querySelector('.analysis-status-main');
                    return {
                        sharedFrame: zone.classList.contains('ui-panel-frame') && card.classList.contains('ui-panel-frame'),
                        iconWidth: rect(symbol.querySelector('.ui-icon')).width,
                        iconToken: token('--ui-control-icon-size'),
                        iconContainerToken: token('--ui-workspace-toolbar-height'),
                        uploadPadding: [parseFloat(style.paddingTop), parseFloat(style.paddingLeft)],
                        cardPadding: [parseFloat(cardStyle.paddingTop), parseFloat(cardStyle.paddingLeft)],
                        spacing: [token('--ui-spacing-sm'), token('--ui-spacing-md')],
                        titleLine: parseFloat(getComputedStyle(title).lineHeight),
                        expectedTitleLine: parseFloat(getComputedStyle(title).fontSize) * token('--ui-type-line-heading'),
                        statusLine: parseFloat(getComputedStyle(status).lineHeight),
                        expectedStatusLine: parseFloat(getComputedStyle(status).fontSize) * token('--ui-type-line-body'),
                        gridGap: [parseFloat(getComputedStyle(main).rowGap), parseFloat(getComputedStyle(main).columnGap)],
                        expectedGridGap: [token('--ui-spacing-xs'), token('--ui-spacing-sm')],
                        progressAlignment: active ? Math.abs(rect(track).left - rect(title).left) : null,
                        height: z.height, width: z.width,
                        centerX: Math.abs((z.left + z.right - r.left - r.right) / 2),
                        centerY: Math.abs((z.top + z.bottom - r.top - r.bottom) / 2),
                        iconHeight: rect(symbol).height, buttonHeight: rect(button).height,
                        border: style.border, radius: style.borderRadius,
                        columns: getComputedStyle(lane).gridTemplateColumns,
                        instructionsVisible: getComputedStyle(row.querySelector('.upload-instructions')).display !== 'none',
                        statusHeight: active ? c.height : null,
                        statusTopDelta: active ? Math.abs(z.top - c.top) : null,
                        gap: active ? c.left - z.right : null,
                        statusIcon: active ? rect(card.querySelector('.analysis-upload-symbol')).height : null
                    };
                }""", {"name": name, "active": active})

            empty = {}
            active = {}
            for name in ("apk-analysis", "report-analysis"):
                page.evaluate("(name) => switchPage(name, null)", name)
                expect(page.locator(f"#page-{name} .analysis-upload-surface.upload-empty")).to_be_visible()
                empty[name] = measure(name, False)
                if name == "apk-analysis":
                    page.evaluate("""() => {
                        setApkUploadEmpty(false);
                        document.getElementById('apk-analysis-status').style.display = 'block';
                        document.getElementById('apk-file-name').textContent = 'sample.apk';
                        document.getElementById('apk-analysis-state').textContent = '分析完成';
                        document.getElementById('apk-analysis-progress-container').style.display = 'block';
                    }""")
                else:
                    page.evaluate("""() => displayReportAnalysis({
                        report_name: 'sample.xml',
                        summary: {total: 1, pass: 1, fail: 0, pass_rate: '100.00%'},
                        failures: []
                    })""")
                expect(page.locator(f"#page-{name} .analysis-status-card")).to_be_visible()
                active[name] = measure(name, True)

            for geometry in empty.values():
                self.assertEqual(geometry["height"], 250, geometry)
                self.assertLessEqual(geometry["centerX"], 1, geometry)
                self.assertLessEqual(geometry["centerY"], 1, geometry)
                self.assertTrue(geometry["instructionsVisible"], geometry)
            for geometry in active.values():
                self.assertTrue(geometry["sharedFrame"], geometry)
                self.assertEqual(geometry["iconWidth"], geometry["iconToken"], geometry)
                self.assertEqual(geometry["statusIcon"], geometry["iconContainerToken"], geometry)
                self.assertEqual(geometry["uploadPadding"], geometry["spacing"], geometry)
                self.assertEqual(geometry["cardPadding"], geometry["spacing"], geometry)
                self.assertEqual(geometry["gridGap"], geometry["expectedGridGap"], geometry)
                self.assertAlmostEqual(geometry["titleLine"], geometry["expectedTitleLine"], delta=0.1, msg=geometry)
                self.assertAlmostEqual(geometry["statusLine"], geometry["expectedStatusLine"], delta=0.1, msg=geometry)
                self.assertLessEqual(geometry["progressAlignment"], 1, geometry)
                self.assertEqual(geometry["height"], 80, msg=geometry)
                self.assertEqual(geometry["statusHeight"], geometry["height"], msg=geometry)
                self.assertEqual(geometry["statusTopDelta"], 0, geometry)
                self.assertLessEqual(geometry["centerY"], 1, geometry)
                self.assertAlmostEqual(geometry["gap"], 8, delta=1, msg=geometry)
                self.assertEqual(geometry["statusIcon"], 36)
                self.assertFalse(geometry["instructionsVisible"], geometry)
            for states in (empty, active):
                apk, report = states["apk-analysis"], states["report-analysis"]
                for key in ("height", "width", "iconHeight", "buttonHeight"):
                    self.assertAlmostEqual(apk[key], report[key], delta=1, msg=(key, apk, report))
                for key in ("columns", "border", "radius"):
                    self.assertEqual(apk[key], report[key], (key, apk, report))
        finally:
            page.close()

    def test_all_passed_report_keeps_single_column_and_no_stale_failure(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('report-analysis', null)")
            page.evaluate("""() => {
                displayReportAnalysis({
                    report_name: 'sample.xml',
                    summary: {total: 2, pass: 1, fail: 1, pass_rate: '50.00%'},
                    failures: [{module: 'ModuleA', name: 'Suite#testA', reason: 'fail'}]
                });
                displayReportAnalysis({
                    report_name: 'passing.xml',
                    summary: {total: 2, pass: 2, fail: 0, pass_rate: '100.00%'},
                    failures: []
                });
            }""")
            expect(page.locator("#report-failure-list")).to_contain_text("全部通过")
            expect(page.locator("#report-failure-detail")).to_be_hidden()
            expect(page.locator("#report-failure-header-actions .report-failure-action")).to_have_count(0)
            expect(page.locator("#report-failure-list .report-failure-card")).to_have_count(0)
            expect(page.locator("#report-active-name")).to_contain_text("passing.xml")
        finally:
            page.close()

    def test_analysis_processing_and_completed_share_task_card_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            measure = """prefix => {
                const root = document.getElementById('page-' + prefix + '-analysis');
                const card = root.querySelector('.analysis-status-card');
                const lane = root.querySelector('.analysis-intake');
                const upload = lane.querySelector('.analysis-upload-surface');
                const box = card.getBoundingClientRect();
                const relative = selector => {
                    const node = card.querySelector(selector);
                    const r = node.getBoundingClientRect();
                    return [r.left - box.left, r.top - box.top, r.width, r.height];
                };
                return {height: box.height, uploadHeight: upload.getBoundingClientRect().height,
                    cardWidth: box.width,
                    uploadWidth: upload.getBoundingClientRect().width,
                    columns: getComputedStyle(lane).gridTemplateColumns.split(' ').length,
                    icon: relative('.analysis-status-main > .analysis-upload-symbol'),
                    name: relative('.analysis-status-name'),
                    titleFont: getComputedStyle(card.querySelector('.analysis-status-name')).fontSize,
                    titleLineHeight: getComputedStyle(card.querySelector('.analysis-status-name')).lineHeight,
                    status: relative('.analysis-status-text:not([hidden])' + (prefix === 'report' ? (card.dataset.phase === 'completed' ? ':not(.analysis-status-activity)' : '.analysis-status-activity') : '')),
                    buttons: [...card.querySelectorAll('.analysis-status-actions > button')].filter(b => b.getClientRects().length).map(b => { const r = b.getBoundingClientRect(); return [r.top - box.top, r.height, r.right - box.right]; }),
                    track: relative('.analysis-status-track'),
                    actions: relative('.analysis-status-actions'),
                    overflow: document.documentElement.scrollWidth - innerWidth};
            }"""
            for width, height in ((1920, 1080), (1280, 720), (1024, 720), (390, 844)):
                with self.subTest(viewport=(width, height)):
                    page.set_viewport_size({"width": width, "height": height})
                    page.evaluate("""() => {
                        switchPage('apk-analysis', null);
                        setApkUploadEmpty(false);
                        $('apk-analysis-status').style.display = 'block';
                        $('apk-file-name').textContent = 'sample.apk';
                        $('apk-analysis-state').textContent = '正在反编译... (10%)';
                        $('apk-analysis-progress-container').style.display = 'block';
                        $('apk-analysis-progress-bar').style.width = '10%';
                        $('apk-btn-analyze').style.display = 'inline-flex';
                        $('apk-btn-analyze').disabled = true;
                        $('apk-btn-download').style.display = 'none';
                    }""")
                    apk = page.evaluate(measure, "apk")
                    page.evaluate("""() => {
                        switchPage('report-analysis', null);
                        window.reportGeometryToken = beginReportAnalysisActivity(
                            '正在获取报告附件', '正在验证下载地址', 'sample.zip');
                    }""")
                    expect(page.locator("#report-active-file")).to_be_visible()
                    expect(page.locator("#report-upload-zone .analysis-upload-row")).to_be_visible()
                    expect(page.locator("#report-active-file .analysis-status-track--indeterminate")).to_be_visible()
                    expect(page.locator("#report-active-file [data-click='sendReportAnalysisEmail']")).to_be_hidden()
                    expect(page.locator("#report-active-file .report-analysis-cancel")).to_be_visible()
                    report = page.evaluate(measure, "report")
                    for geometry in (apk, report):
                        if width > 850:
                            self.assertEqual(geometry["columns"], 2, geometry)
                            total = geometry["uploadWidth"] + geometry["cardWidth"]
                            expected = 0.3 if width > 1100 else 0.4
                            self.assertAlmostEqual(geometry["uploadWidth"], total * expected,
                                                   delta=1, msg=geometry)
                        else:
                            self.assertEqual(geometry["columns"], 1, geometry)
                            self.assertAlmostEqual(geometry["uploadWidth"], geometry["cardWidth"],
                                                   delta=1, msg=geometry)
                    for key in ("height", "uploadHeight", "cardWidth"):
                        self.assertAlmostEqual(apk[key], report[key], delta=1, msg=(key, apk, report))
                    for key in ("icon", "track"):
                        for x, y in zip(apk[key], report[key]):
                            self.assertAlmostEqual(x, y, delta=1, msg=(key, apk, report))
                    for key in ("titleFont", "titleLineHeight"):
                        self.assertEqual(apk[key], report[key], (key, apk, report))
                    self.assertEqual(report["titleFont"], "14px", report)
                    for key in ("name", "status"):
                        for index in (0, 1, 3):
                            self.assertAlmostEqual(apk[key][index], report[key][index], delta=1, msg=(key, apk, report))
                    self.assertEqual(len(apk["buttons"]), len(report["buttons"]))
                    for x, y in zip(apk["buttons"][-1], report["buttons"][-1]):
                        self.assertAlmostEqual(x, y, delta=1, msg=(apk, report))
                    self.assertLessEqual(report["overflow"], 1, report)
                    page.evaluate("""() => {
                        setReportAnalysisActivityPhase(window.reportGeometryToken, '正在上传 60%', '实际传输', 60);
                    }""")
                    self.assertEqual(page.locator("#report-active-file .analysis-status-fill").evaluate(
                        "el => el.style.width"), "60%")
                    page.evaluate("""() => {
                        displayReportAnalysis({report_name: 'sample.zip',
                            summary: {total: 1, pass: 1, fail: 0, pass_rate: '100%'}, failures: []});
                        finishReportAnalysisActivity(window.reportGeometryToken);
                    }""")
                    expect(page.locator("#report-analysis-result")).to_be_visible()
                    expect(page.locator("#report-active-file [data-click='sendReportAnalysisEmail']")).to_be_visible()
                    expect(page.locator("#report-active-file .report-analysis-cancel")).to_be_hidden()
                    done = page.evaluate(measure, "report")
                    for key in ("height", "uploadHeight", "cardWidth"):
                        self.assertAlmostEqual(report[key], done[key], delta=1, msg=(key, report, done))
                    for key in ("icon", "track"):
                        for x, y in zip(report[key], done[key]):
                            self.assertAlmostEqual(x, y, delta=1, msg=(key, report, done))
                    self.assertEqual(report["titleFont"], done["titleFont"], (report, done))
                    for key in ("name", "status"):
                        for index in (0, 1, 3):
                            self.assertAlmostEqual(report[key][index], done[key][index], delta=1, msg=(key, report, done))
                    for x, y in zip(report["buttons"][-1], done["buttons"][-1]):
                        self.assertAlmostEqual(x, y, delta=1, msg=(report, done))
                    self.assertEqual(page.locator("#report-active-file .analysis-status-fill").evaluate(
                        "el => el.style.width"), "100%")
                    page.evaluate("resetReportAnalysis()")
                    expect(page.locator("#report-active-file")).to_be_hidden()
                    expect(page.locator("#report-upload-zone.upload-empty")).to_be_visible()
                    self.assertAlmostEqual(page.locator("#report-upload-zone").bounding_box()["height"],
                                           250, delta=1)
        finally:
            page.close()


    def test_report_diagnosis_runs_while_minimized_and_close_rejects_late_response(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.evaluate("""() => {
                window.currentReportAnalysisData = {
                    report_name:'minimize-fixture', failures:[{name:'first'}, {name:'second'}]
                };
                const original = window.apiCall;
                window.__diagnosisRequests = [];
                window.__diagnosisRendered = [];
                window.apiCall = (url, method, body, options) => {
                    if (url !== '/api/reports/diagnose') return original(url, method, body, options);
                    return new Promise(resolve => window.__diagnosisRequests.push({resolve, signal:options.signal}));
                };
                window.renderReportDiagnosis = data => {
                    window.__diagnosisRendered.push(data.test_name);
                    window.reportDiagnosis.data = data;
                    document.getElementById('report-diagnostic-result').textContent = data.test_name;
                };
                window.notifyOperationResult = () => {};
                openReportDiagnosisModal(0);
            }""")
            modal = page.locator("#report-diagnosis-modal")
            chip = page.locator('[data-modal-for="report-diagnosis-modal"]')
            modal.locator(".modal-window-minimize").click()
            expect(chip).to_be_visible()
            self.assertFalse(page.evaluate("window.__diagnosisRequests[0].signal.aborted"))
            page.evaluate("""() => window.__diagnosisRequests[0].resolve(
                {success:true, data:{test_name:'first'}})""")
            page.wait_for_function("window.__diagnosisRendered.length === 1")
            expect(modal).to_be_hidden()
            chip.locator("button").first.click()
            expect(modal).to_be_visible()
            expect(page.locator("#report-diagnostic-result")).to_have_text("first")
            page.evaluate("openReportDiagnosisModal(1)")
            modal.locator(".modal-window-minimize").click()
            chip.get_by_role("button", name="关闭", exact=True).click()
            expect(chip).to_be_hidden()
            self.assertTrue(page.evaluate("window.__diagnosisRequests[1].signal.aborted"))
            page.evaluate("""async () => {
                window.__diagnosisRequests[1].resolve({success:true, data:{test_name:'late'}});
                await Promise.resolve();
                await Promise.resolve();
            }""")
            self.assertEqual(page.evaluate("window.__diagnosisRendered"), ["first"])
            self.assertEqual(page.evaluate("ModalLifecycle.minimizedIds()"), [])
        finally:
            page.close()
