"""Dialog content, overflow, async cancellation and rendered review gallery."""
from __future__ import annotations

import html
import io
import itertools
import json
import os
from pathlib import Path

from tests.runtime_ui.harness import RuntimeUiHarness, expect


# These are rendering fixtures, never Controller/Worker operations.
DIAGNOSIS = {
    "report_name": "CTS rendering fixture", "test_name": "ConnectivityTest.testConnection",
    "module": "CtsNetTestCases", "test_type": "CTS", "suite_version": "16_r3",
    "summary": "连接超时，需要进一步核查设备与测试主机之间的网络。",
    "error_message": "java.net.SocketTimeoutException: connection timed out",
    "ai_result": {
        "root_cause": "设备连接超时；请结合原始日志验证网络状态。",
        "root_cause_status": "hypothesis", "root_cause_confidence": "medium",
        "suggestions": ["核查设备连接与主机网络。", "保留失败日志并重新执行单测。"],
    },
}

LAYOUT = """content => {
  const bounds = content.getBoundingClientRect();
  const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
  const contained = el => {
    for (let p = el.parentElement; p && p !== content; p = p.parentElement) {
      if (['auto','scroll'].includes(getComputedStyle(p).overflowX)) return true;
    }
    return false;
  };
  return {
    bounds: {left: bounds.left, right: bounds.right, top: bounds.top, bottom: bounds.bottom},
    frame: !!content.querySelector('.tech-frame'),
    typographyMismatches: [...content.querySelectorAll('.modal-title,label,input,select,textarea,button:not(.modal-close,.emoji-opt)')]
      .filter(visible).flatMap(el => {
        const wanted = el.classList.contains('modal-title') ? '16px' : '12px';
        const actual = getComputedStyle(el).fontSize;
        return actual === wanted ? [] : [{element: el.id || el.tagName, wanted, actual}];
      }),
    cutSurface: (() => {
      const frame = content.querySelector(':scope > .tech-frame');
      return !frame || getComputedStyle(content).clipPath !== 'none';
    })(),
    headerSingleOwner: (() => {
      const header = [...content.children].find(el =>
        el.matches('.modal-header,.modal-head,.section-head') && el.querySelector(':scope > .tech-header-rule'));
      if (!header) return true;
      const rule = header.querySelector(':scope > .tech-header-rule');
      const rail = rule.querySelector('path');
      const highlight = rule.querySelector('.tech-rule-highlight');
      return getComputedStyle(header).borderBottomWidth === '0px'
        && getComputedStyle(header, '::after').content === 'none'
        && !!highlight && !!rail && highlight.getTotalLength() > 0
        && rail.isPointInStroke(highlight.getPointAtLength(highlight.getTotalLength() / 2));
    })(),
    alignedCorners: (() => {
      const frame = content.querySelector('.tech-frame');
      const edge = frame?.querySelector('path');
      const accent = frame?.querySelector('.tech-frame-accent');
      if (!edge || !accent) return false;
      const length = accent.getTotalLength();
      return Array.from({length: 17}, (_, i) => accent.getPointAtLength(length * i / 16))
        .every(point => edge.isPointInStroke(point));
    })(),
    ticksOverlapClose: [...content.querySelectorAll('.tech-header-rule .tech-rule-ticks')].some(ticks => {
      const a = ticks.getBoundingClientRect();
      return [...content.querySelectorAll('.modal-close')].filter(visible).some(close => {
        const b = close.getBoundingClientRect();
        return a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
      });
    }),
    fieldCardOverlaps: (() => {
      const groups = new Map();
      for (const card of [...content.querySelectorAll('.tech-field-card')].filter(visible)) {
        if (['absolute','fixed'].includes(getComputedStyle(card).position)) continue;
        if (!groups.has(card.parentElement)) groups.set(card.parentElement, []);
        groups.get(card.parentElement).push(card);
      }
      const collisions = [];
      for (const cards of groups.values()) {
        for (let i = 0; i < cards.length; ++i) {
          for (let j = i + 1; j < cards.length; ++j) {
            const a = cards[i].getBoundingClientRect();
            const b = cards[j].getBoundingClientRect();
            const overlapX = Math.min(a.right, b.right) - Math.max(a.left, b.left);
            const overlapY = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
            if (overlapX > 4 && overlapY > 4) {
              collisions.push([
                cards[i].querySelector('label')?.textContent.trim() || cards[i].id,
                cards[j].querySelector('label')?.textContent.trim() || cards[j].id,
                Math.round(overlapX), Math.round(overlapY)
              ]);
            }
          }
        }
      }
      return collisions.slice(0, 10);
    })(),
    fieldStackOverflows: [...content.querySelectorAll('.tech-field-card.tech-field-stack')]
      .filter(visible).flatMap(card => {
        const parent = card.getBoundingClientRect();
        return [...card.children].filter(visible)
          .filter(el => !['absolute','fixed'].includes(getComputedStyle(el).position))
          .filter(el => {
            const rect = el.getBoundingClientRect();
            return rect.left < parent.left - 2 || rect.right > parent.right + 2
              || rect.top < parent.top - 2 || rect.bottom > parent.bottom + 2;
          })
          .map(el => ({
            label: card.querySelector('label')?.textContent.trim() || card.id,
            element: el.tagName.toLowerCase(), text: (el.textContent || '').trim().slice(0, 32)
          }));
      }).slice(0, 10),
    leaks: [...content.querySelectorAll('input, select, textarea, button, [role="button"]')]
      .filter(visible).filter(el => {
        const b = el.getBoundingClientRect();
        return (b.left < bounds.left - 2 || b.right > bounds.right + 2) && !contained(el);
      }).map(el => el.id || el.textContent.slice(0,40)),
    clipped: [...content.querySelectorAll('button')].filter(visible)
      .filter(el => el.clientWidth && el.scrollWidth > el.clientWidth + 2)
      .map(el => el.id || el.textContent.slice(0,40)),
    footer: [...content.children].filter(el => el.matches('.modal-buttons,.modal-actions,.modal-footer'))
      .filter(visible).map(el => {
        const b = el.getBoundingClientRect();
        return {top: b.top, bottom: b.bottom};
      })
  };
}"""


class ModalRedesignTests(RuntimeUiHarness):
    def inspect_dialog(self, page, selector):
        content = page.locator(selector)
        expect(content).to_be_visible()
        page.wait_for_function("""selector => {
          const frame = document.querySelector(selector)?.querySelector('.tech-frame');
          if (!frame?.hasAttribute('data-frame-ready') || !frame.querySelector('.tech-frame-accent')) return false;
          const box = frame.getBoundingClientRect();
          return Math.abs(frame.viewBox.baseVal.width - box.width) < 1
            && Math.abs(frame.viewBox.baseVal.height - box.height) < 1;
        }""", arg=selector)
        report = content.evaluate(LAYOUT)
        bounds = report["bounds"]
        viewport = page.viewport_size
        self.assertGreaterEqual(bounds["left"], -1, report)
        self.assertGreaterEqual(bounds["top"], -1, report)
        self.assertLessEqual(bounds["right"], viewport["width"] + 1, report)
        self.assertLessEqual(bounds["bottom"], viewport["height"] + 1, report)
        self.assertTrue(report["frame"], report)
        self.assertEqual(report["typographyMismatches"], [], report)
        self.assertTrue(report["alignedCorners"], report)
        self.assertTrue(report["cutSurface"], report)
        self.assertTrue(report["headerSingleOwner"], report)
        self.assertFalse(report["ticksOverlapClose"], report)
        self.assertEqual(report["fieldCardOverlaps"], [], report)
        self.assertEqual(report["fieldStackOverflows"], [], report)
        self.assertEqual(report["leaks"], [], report)
        self.assertEqual(report["clipped"], [], report)
        for footer in report["footer"]:
            self.assertLessEqual(footer["bottom"], bounds["bottom"] + 1, report)
        return report

    def test_results_header_minimize_is_aligned_and_clear_of_frame(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            for viewport in (
                {"width": 1672, "height": 941},
                {"width": 920, "height": 680},
                {"width": 390, "height": 844},
            ):
                with self.subTest(viewport=viewport):
                    page.set_viewport_size(viewport)
                    page.evaluate("ModalManager.open('test-results-modal')")
                    header = page.locator(
                        "#test-results-modal .tech-dialog--test-results > .modal-header"
                    )
                    expect(header).to_be_visible()
                    page.wait_for_function("""() => {
                        const svg = document.querySelector('#test-results-modal .tech-header-rule');
                        return svg?.dataset.frameReady === 'true' &&
                            Math.abs(svg.viewBox.baseVal.width - svg.getBoundingClientRect().width) < 1;
                    }""")
                    bounds = header.evaluate("""header => {
                        const box = el => el.getBoundingClientRect();
                        const outer = box(header.closest('.modal-content'));
                        const rail = box(header);
                        const min = box(header.querySelector('.modal-window-minimize'));
                        const close = box(header.querySelector('.modal-window-header-actions > .modal-close'));
                        const svg = header.querySelector(':scope > .tech-header-rule');

                        const lineEnd = svg.querySelector('path').getBoundingClientRect().right;
                        return {
                            minimizeWidth: min.width,
                            minimizeHeight: min.height,
                            closeWidth: close.width,
                            closeHeight: close.height,
                            decorationClearance: min.left - lineEnd,
                            topInset: min.top - outer.top,
                            bottomInset: rail.bottom - min.bottom,
                            rightInset: outer.right - close.right,
                            minCloseGap: close.left - min.right,
                            centerDelta: Math.abs((min.top + min.bottom) / 2 -
                                (close.top + close.bottom) / 2),
                            closeInside: close.bottom <= rail.bottom - 8 &&
                                close.top >= rail.top + 8,
                        };
                    }""")
                    self.assertGreaterEqual(bounds["topInset"], 10, bounds)
                    self.assertGreaterEqual(bounds["bottomInset"], 9, bounds)
                    self.assertGreaterEqual(bounds["rightInset"], 12, bounds)
                    self.assertEqual(bounds["minimizeWidth"], 30, bounds)
                    self.assertEqual(bounds["minimizeHeight"], 30, bounds)
                    self.assertEqual(bounds["closeWidth"], 30, bounds)
                    self.assertEqual(bounds["closeHeight"], 30, bounds)
                    self.assertGreaterEqual(bounds["decorationClearance"], 8, bounds)
                    self.assertGreaterEqual(bounds["minCloseGap"], 6, bounds)
                    self.assertLessEqual(bounds["centerDelta"], 1.5, bounds)
                    self.assertTrue(bounds["closeInside"], bounds)
                    page.evaluate("ModalManager.close('test-results-modal')")

            page.evaluate("ModalManager.open('test-results-modal')")
            page.evaluate("minimizeTestResultsModal()")
            expect(page.locator("#test-results-modal")).to_be_hidden()
            results_chip = page.locator("#test-results-minimized")
            expect(results_chip).to_be_visible()
            page.evaluate("ModalManager.open('report-diagnosis-modal')")
            diagnosis = page.locator("#report-diagnosis-modal")
            header = diagnosis.locator(".modal-window-header-actions")
            footer = diagnosis.locator(".modal-buttons")
            expect(footer.locator("button")).to_have_count(2)
            expect(footer.locator('[data-click="rerunReportDiagnosis"]')).to_be_visible()
            expect(footer.locator('[data-click="copyReportDiagnosis"]')).to_be_visible()
            minimize = header.get_by_role("button", name="缩小报告诊断工作台")
            close = header.get_by_role("button", name="关闭报告诊断工作台")
            for control in (minimize, close):
                self.assertAlmostEqual(control.bounding_box()["width"], 30, delta=1)
                self.assertAlmostEqual(control.bounding_box()["height"], 30, delta=1)
            minimize.click()
            expect(diagnosis).to_be_hidden()
            self.assertTrue(page.evaluate("ModalManager.isMinimized('report-diagnosis-modal')"))
            diagnosis_chip = page.locator("#report-diagnosis-minimized")
            expect(diagnosis_chip).to_be_visible()
            results_box, diagnosis_box = results_chip.bounding_box(), diagnosis_chip.bounding_box()
            self.assertLessEqual(results_box["y"] + results_box["height"], diagnosis_box["y"])
            diagnosis_chip.get_by_role("button", name="报错诊断").click()
            expect(diagnosis).to_be_visible()
            expect(diagnosis_chip).to_be_hidden()
            minimize.click()
            expect(diagnosis_chip).to_be_visible()
            page.evaluate("ModalManager.closeAll()")
            expect(diagnosis_chip).to_be_hidden()
            expect(results_chip).to_be_hidden()
            page.evaluate("ModalManager.open('test-results-modal'); minimizeTestResultsModal()")
            page.evaluate("restoreTestResultsModal()")
            expect(page.locator("#test-results-modal")).to_be_visible()
            expect(results_chip).to_be_hidden()
        finally:
            page.close()

    def test_device_windows_share_minimize_restore_and_close_lifecycle(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.evaluate("""() => {
                // No physical device writes: hold read-only requests in browser fixtures.
                window.__dockReads = {packages: 0, query: 0, ui: 0};
                loadDeviceConfigPackages = () => { window.__dockReads.packages++; };
                runDeviceConfigQuery = () => { window.__dockReads.query++; };
                const originalApi = apiCall;
                window.__dockUiPending = {};
                apiCall = (url, ...args) => {
                    if (url === '/api/devices/ui/screenshot' || url === '/api/devices/ui/layout') {
                        window.__dockReads.ui++;
                        return new Promise(resolve => { window.__dockUiPending[url] = resolve; });
                    }
                    return originalApi(url, ...args);
                };
                openDeviceConfigExplorer('DOCK-A', 'ats-worker-controller');
                window.__dockConfigContext = dcfgCaptureContext();
                dcfgOvrPollTimer = setTimeout(() => {}, 60000);
                window.__dockTimer = dcfgOvrPollTimer;
            }""")
            config = page.locator("#device-config-modal")
            config_chip = page.locator("#device-config-minimized")
            config.get_by_role("button", name="缩小设备配置").click()
            expect(config).to_be_hidden()
            expect(config_chip).to_be_visible()
            expect(config_chip.locator(".modal-minimized-title")).to_contain_text("DOCK-A")
            self.assertTrue(page.evaluate("""() => ModalManager.isMinimized('device-config-modal')
                && dcfgContextIsCurrent(window.__dockConfigContext) && dcfgOvrPollTimer === window.__dockTimer"""))
            page.evaluate("() => { void openUiControl('DOCK-B'); }")
            ui = page.locator("#ui-control-modal")
            ui_chip = page.locator("#ui-control-minimized")
            page.wait_for_function("Object.keys(window.__dockUiPending).length === 2")
            page.evaluate("() => { window.__dockUiGeneration = uiControlRefreshId; }")
            ui.get_by_role("button", name="缩小智能 UI 操控").click()
            expect(ui).to_be_hidden()
            expect(ui_chip).to_be_visible()
            expect(config_chip).to_be_visible()
            self.assertTrue(page.evaluate("""() => ModalManager.isMinimized('ui-control-modal')
                && uiControlSerial === 'DOCK-B' && uiControlRefreshId === window.__dockUiGeneration"""))
            page.evaluate("""() => {
                window.__dockUiPending['/api/devices/ui/screenshot']({success: true,
                    image: 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7'});
                window.__dockUiPending['/api/devices/ui/layout']({success: true, elements: []});
            }""")
            page.wait_for_function("uiControlLayoutState === 'ready'")
            ui_chip.get_by_role("button", name="智能 UI 操控").click()
            expect(ui).to_be_visible()
            expect(ui_chip).to_be_hidden()
            expect(page.locator("#ui-control-status")).to_contain_text("已加载 0 个元素")
            self.assertEqual(page.evaluate("window.__dockReads.ui"), 2)
            page.keyboard.press("Escape")
            expect(ui).to_be_hidden()
            self.assertTrue(page.evaluate("""() => uiControlSerial === null
                && uiControlRefreshId > window.__dockUiGeneration"""))
            config_chip.get_by_role("button", name="设备配置").click()
            expect(config).to_be_visible()
            expect(config_chip).to_be_hidden()
            self.assertTrue(page.evaluate("""() => dcfgContextIsCurrent(window.__dockConfigContext)
                && dcfgOvrPollTimer === window.__dockTimer"""))
            self.assertEqual(page.evaluate("window.__dockReads.packages"), 1)
            self.assertEqual(page.evaluate("window.__dockReads.query"), 1)
            config.get_by_role("button", name="缩小设备配置").click()
            expect(config_chip).to_be_visible()
            page.evaluate("() => { void openUiControl('DOCK-C'); }")
            ui.get_by_role("button", name="缩小智能 UI 操控").click()
            expect(ui_chip).to_be_visible()
            page.evaluate("ModalManager.closeAll()")
            expect(config_chip).to_be_hidden()
            expect(ui_chip).to_be_hidden()
            self.assertTrue(page.evaluate("""() => !ModalManager.isMinimized('device-config-modal')
                && !ModalManager.isMinimized('ui-control-modal')
                && !dcfgContextIsCurrent(window.__dockConfigContext)
                && dcfgDeviceSerial === null && dcfgOvrPollTimer === null
                && uiControlSerial === null && uiControlLayoutState === 'idle'"""))
            page.evaluate("""() => {
                window.__dockUiPending['/api/devices/ui/screenshot']({success: false});
                window.__dockUiPending['/api/devices/ui/layout']({success: true, elements: [{text: 'stale'}]});
            }""")
            page.wait_for_function("uiControlSerial === null && uiControlElements.length === 0")
        finally:
            page.close()

    def test_all_minimized_dock_chips_share_fixed_responsive_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            chips = page.locator(".modal-minimized-dock > .modal-minimized-chip")
            self.assertEqual(chips.count(), 5)
            # Geometry fixture only: other tests exercise real minimize/restore.
            chips.evaluate_all("""items => items.forEach((chip, index) => {
                chip.style.display = 'flex';
                chip.querySelector('.modal-minimized-title').textContent =
                    index % 2 ? '短状态' : 'Very long upload or device status '.repeat(40);
            })""")
            for width, height in ((1920, 1080), (1792, 856), (960, 680), (390, 844), (320, 640)):
                with self.subTest(width=width):
                    page.set_viewport_size({"width": width, "height": height})
                    samples = chips.evaluate_all("""items => items.map(chip => {
                        const rect = el => {
                            const r = el.getBoundingClientRect();
                            return {x:r.x, y:r.y, width:r.width, height:r.height, right:r.right, bottom:r.bottom};
                        };
                        const status = chip.querySelector('.modal-minimized-title');
                        return {card:rect(chip), restore:rect(chip.firstElementChild),
                                close:rect(chip.lastElementChild), status:rect(status),
                                ellipsis:getComputedStyle(status).textOverflow,
                                actionWidth:parseFloat(getComputedStyle(chip).getPropertyValue('--ui-action-width-short')),
                                restoreRole:chip.firstElementChild.dataset.busySize,
                                restoreWidth:parseFloat(getComputedStyle(chip).getPropertyValue('--ui-action-width-' + chip.firstElementChild.dataset.busySize)),
                                denseHeight:parseFloat(getComputedStyle(chip).getPropertyValue('--ui-control-height-dense')),
                                restoreContentFits:(() => {
                                    const button = chip.firstElementChild;
                                    const bounds = button.getBoundingClientRect();
                                    const range = document.createRange();
                                    range.selectNodeContents(button);
                                    return [...range.getClientRects()].every(rect =>
                                        rect.left >= bounds.left + 1 - .5 && rect.right <= bounds.right - 1 + .5);
                                })(),
                                padding:['Top','Right','Bottom','Left'].map(side => parseFloat(getComputedStyle(chip)['padding'+side])),
                                border:['Top','Right','Bottom','Left'].map(side => parseFloat(getComputedStyle(chip)['border'+side+'Width'])),
                                overflow:chip.scrollWidth - chip.clientWidth};
                    })""")
                    first = samples[0]
                    for i, sample in enumerate(samples):
                        card = sample["card"]
                        self.assertAlmostEqual(card["width"], min(350, width - 36), delta=1)
                        self.assertEqual(sample["denseHeight"], 24)
                        self.assertAlmostEqual(card["height"], sample["denseHeight"] + 14, delta=1)
                        self.assertGreaterEqual(card["x"], 0)
                        self.assertLessEqual(card["right"], width)
                        self.assertLessEqual(card["bottom"], height)
                        self.assertAlmostEqual(card["x"], first["card"]["x"], delta=1)
                        self.assertEqual(sample["actionWidth"], 56)
                        self.assertTrue(sample["restoreContentFits"], sample)
                        self.assertIn(sample["restoreRole"], ("icon", "long"))
                        self.assertEqual(sample["restoreWidth"], {"icon": 82, "long": 92}[sample["restoreRole"]])
                        for key, expected in (("restore", sample["restoreWidth"]), ("close", sample["actionWidth"])):
                            self.assertAlmostEqual(sample[key]["width"], expected, delta=1)
                            self.assertAlmostEqual(sample[key]["height"], sample["denseHeight"], delta=1)
                            self.assertAlmostEqual(sample[key]["x"], first[key]["x"], delta=1)
                        self.assertEqual(sample["padding"], [6, 6, 6, 6])
                        top, right, bottom, left = sample["border"]
                        for button in (sample["restore"], sample["close"]):
                            self.assertAlmostEqual(button["y"] - card["y"] - top, 6, delta=1)
                            self.assertAlmostEqual(card["bottom"] - button["bottom"] - bottom, 6, delta=1)
                        self.assertAlmostEqual(sample["restore"]["x"] - card["x"] - left, 6, delta=1)
                        self.assertAlmostEqual(card["right"] - sample["close"]["right"] - right, 6, delta=1)
                        self.assertLessEqual(sample["restore"]["right"], sample["status"]["x"])
                        self.assertLessEqual(sample["status"]["right"], sample["close"]["x"])
                        self.assertEqual(sample["ellipsis"], "ellipsis")
                        self.assertLessEqual(sample["overflow"], 1)
                        if i:
                            self.assertLessEqual(samples[i-1]["card"]["bottom"], card["y"])
        finally:
            page.close()

    def test_six_workspace_dialogs_share_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            for viewport in ({"width": 1920, "height": 920},
                             {"width": 1280, "height": 720},
                             {"width": 390, "height": 844}):
                page.set_viewport_size(viewport)
                dimensions = []
                for modal_id in ("weekly-report-modal", "firmware-share-modal",
                                 "test-results-modal", "device-config-modal",
                                 "sidebar-visibility-modal", "ui-control-modal"):
                    with self.subTest(viewport=viewport, modal=modal_id):
                        page.evaluate("(id) => ModalManager.open(id)", modal_id)
                        content = page.locator(f"#{modal_id} > .modal-content")
                        expect(content).to_be_visible()
                        self.assertTrue(content.evaluate("el => el.classList.contains('modal-workspace')"))
                        bounds = content.bounding_box()
                        dimensions.append((round(bounds["width"], 1), round(bounds["height"], 1)))
                        page.evaluate("(id) => ModalManager.close(id)", modal_id)
                self.assertEqual(len(set(dimensions)), 1, dimensions)
        finally:
            page.close()

    def test_results_workspace_fits_all_tradefed_columns(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            for viewport in (
                {"width": 1920, "height": 920},
                {"width": 1280, "height": 720},
                {"width": 920, "height": 680},
            ):
                with self.subTest(viewport=viewport):
                    page.set_viewport_size(viewport)
                    page.evaluate("""() => {
                        ModalManager.open('test-results-modal');
                        renderTestResults(Array.from({length: 50}, (_, session) => ({
                            session, pass: 12345678, fail: 12345678, warning: 12345678,
                            modules: 1106, modules_total: 1110,
                            result_directory: '2026.11.26_15.38.54.930_5361',
                            test_plan: 'cts', device_serial: 'RK3566EVB2GMS01',
                            build_id: 'CP2A.260605.016',
                            product: 'ssi_17_arm64_release_with_long_identifier',
                            project: 'RK3566 fixture'
                        })), ['Session', 'Pass', 'Fail', 'Warning', 'Modules Complete',
                              'Result Directory', 'Test Plan', 'Device serial(s)', 'Build ID', 'Product']);
                    }""")
                    panel = page.locator("#test-results-list")
                    toolbar = page.locator("#test-results-modal .test-results-toolbar")
                    expect(toolbar).to_have_css("height", "36px")
                    refresh = toolbar.locator('button[data-click="loadTestResults"]')
                    expect(refresh).to_have_css("height", "24px")
                    for label, busy in (("刷新", False), ("刷新中", True), ("刷新", False)):
                        refresh.evaluate("(el, busy) => setActionButtonBusy(el, busy, '刷新中')", busy)
                        expect(refresh).to_have_text(label)
                        expect(refresh).to_have_css("align-items", "center")
                        expect(refresh).to_have_css("justify-content", "center")
                        centers = refresh.evaluate("""el => {
                            const button = el.getBoundingClientRect();
                            const range = document.createRange();
                            range.selectNodeContents(el);
                            const text = range.getBoundingClientRect();
                            return {x:(text.left + text.right - button.left - button.right)/2,
                                    y:(text.top + text.bottom - button.top - button.bottom)/2,
                                    height:button.height};
                        }""")
                        self.assertAlmostEqual(centers["x"], 0, delta=1, msg=str(centers))
                        self.assertAlmostEqual(centers["y"], 0, delta=2, msg=str(centers))
                        self.assertEqual(centers["height"], 24)
                    # A DOM line box may be centered while the visible font ink is not.
                    # Measure actual light foreground pixels, excluding the border.
                    from PIL import Image
                    image = Image.open(io.BytesIO(refresh.screenshot(animations="disabled"))).convert("RGB")
                    scale = image.height / 24
                    inset = max(2, round(2 * scale))
                    ink = [(x, y) for y in range(inset, image.height - inset)
                           for x in range(inset, image.width - inset)
                           if min(image.getpixel((x, y))) >= 145]
                    self.assertTrue(ink, "Refresh label has no visible foreground pixels")
                    ink_y = (min(y for _, y in ink) + max(y for _, y in ink) + 1) / 2
                    self.assertLessEqual(abs(ink_y - image.height / 2) / scale, 1.5,
                                         "Refresh label visible ink is vertically off-center")
                    geometry = toolbar.evaluate("""el => {
                        const modal = el.closest('.modal-content');
                        const header = modal.querySelector('.modal-header').getBoundingClientRect();
                        const toolbar = el.getBoundingClientRect();
                        const list = modal.querySelector('#test-results-list').getBoundingClientRect();
                        return {top: toolbar.top - header.bottom, gap: list.top - toolbar.bottom};
                    }""")
                    self.assertAlmostEqual(geometry["top"], 0, delta=1, msg=str(geometry))
                    self.assertAlmostEqual(geometry["gap"], 0, delta=1, msg=str(geometry))
                    expect(panel.locator("thead th")).to_have_count(11)
                    expect(panel.locator("tbody tr")).to_have_count(50)
                    expect(panel.locator("thead th").last).to_have_text("Project")
                    expect(panel.locator("tbody tr").first).to_contain_text(
                        "2026.11.26_15.38.54.930_5361"
                    )
                    header = panel.locator("thead th").first
                    expect(header).to_have_css("padding", "2px 10px")
                    self.assertGreaterEqual(header.bounding_box()["height"], 36)
                    expect(panel.locator(".test-results-project").first).to_have_css("font-size", "11px")
                    expect(panel.locator("td.modal-state-error").first).to_have_css("font-weight", "600")
                    bounds = panel.evaluate("""panel => {
                        const table = panel.querySelector('table');
                        const row = table.tBodies[0].rows[0];
                        const modal = panel.closest('.modal-content');
                        return {
                            width: modal.getBoundingClientRect().width,
                            horizontalOverflow: panel.scrollWidth - panel.clientWidth,
                            verticalOverflow: panel.scrollHeight - panel.clientHeight,
                            lastColumnInside: row.cells[row.cells.length - 1]
                                .getBoundingClientRect().right <=
                                panel.getBoundingClientRect().right + 1,
                            clippedCells: [...row.cells].filter(cell =>
                                cell.scrollWidth > cell.clientWidth + 1).length
                        };
                    }""")
                    if viewport["width"] == 1920:
                        self.assertGreaterEqual(bounds["width"], 1450, bounds)
                    self.assertLessEqual(bounds["horizontalOverflow"], 1, bounds)
                    self.assertGreater(bounds["verticalOverflow"], 0, bounds)
                    self.assertTrue(bounds["lastColumnInside"], bounds)
                    self.assertEqual(bounds["clippedCells"], 0, bounds)
                    page.evaluate("ModalManager.close('test-results-modal')")
        finally:
            page.close()

    def test_static_and_dynamic_dialog_gallery(self):
        page = self.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(error.stack or str(error)))
        output = Path(os.environ["GMS_MODAL_GALLERY_OUT"]) if os.getenv("GMS_MODAL_GALLERY_OUT") else None
        records = []
        if output:
            output.mkdir(parents=True, exist_ok=True)

        def capture(key, selector, *, entry=None):
            report = self.inspect_dialog(page, selector)
            report["computedControls"] = page.locator(selector).evaluate("""root =>
                [...root.querySelectorAll('input:not([type=hidden]), select, textarea, button')]
                    .filter(el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden')
                    .map(el => {
                        const css = getComputedStyle(el), r = el.getBoundingClientRect();
                        return {id: el.id || el.getAttribute('aria-label') || el.textContent.trim().slice(0, 80),
                            tag: el.tagName, type: el.type, width: r.width, height: r.height,
                            minHeight: css.minHeight, minWidth: css.minWidth, padding: css.padding,
                            border: css.border, radius: css.borderRadius, background: css.backgroundColor,
                            color: css.color, fontSize: css.fontSize, whiteSpace: css.whiteSpace,
                            overflowWrap: css.overflowWrap, disabled: el.disabled};
                    })""")
            report["computedLayout"] = page.locator(selector).evaluate("""root => {
                const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
                const rect = el => {
                    const r = el.getBoundingClientRect();
                    return {left:r.left, top:r.top, right:r.right, bottom:r.bottom, width:r.width, height:r.height};
                };
                const describe = el => {
                    const css = getComputedStyle(el);
                    return {element: el.id || String(el.className), rect: rect(el),
                        padding: css.padding, margin: css.margin, gap: css.gap,
                        alignItems: css.alignItems, overflow: css.overflow};
                };
                const paired = [];
                for (const grid of root.querySelectorAll('.tech-form-grid')) {
                    const cards = [...grid.children].filter(el =>
                        el.matches('.tech-section,.tech-field-card') && visible(el));
                    for (let i = 0; i < cards.length; i++) {
                        for (let j = i+1; j < cards.length; j++) {
                            const a = cards[i], b = cards[j], x = rect(a), y = rect(b);
                            const sideBySide = Math.min(x.right,y.right)-Math.max(x.left,y.left) <= 1
                                && Math.min(x.bottom,y.bottom)-Math.max(x.top,y.top) > 2;
                            if (!sideBySide) continue;
                            const field = card => [...card.querySelectorAll('input:not([type=hidden],[type=checkbox],[type=radio]),select,textarea,.ui-readonly-list')].find(visible);
                            const af = field(a), bf = field(b);
                            paired.push({first:describe(a), second:describe(b),
                                topDelta:Math.abs(x.top-y.top), bottomDelta:Math.abs(x.bottom-y.bottom),
                                fields:af && bf ? [describe(af),describe(bf)] : []});
                        }
                    }
                }
                const footerDecorations = [];
                for (const deco of root.querySelectorAll('.tech-footer-decoration')) {
                    if (!visible(deco)) continue;
                    const d = rect(deco), footer = deco.parentElement;
                    for (const button of footer.querySelectorAll('button')) {
                        if (!visible(button)) continue;
                        const b = rect(button);
                        const overlapX = Math.min(d.right,b.right)-Math.max(d.left,b.left);
                        const overlapY = Math.min(d.bottom,b.bottom)-Math.max(d.top,b.top);
                        if (overlapX > 1 && overlapY > 1) footerDecorations.push(button.id || button.textContent.trim());
                    }
                }
                return {regions:[...root.querySelectorAll(':scope > .modal-header,:scope > .modal-body,:scope > .modal-buttons,:scope > .modal-actions,:scope > .modal-footer')].filter(visible).map(describe),
                    paired, footerDecorations};
            }""")
            file = f"{key}-{page.viewport_size['width']}x{page.viewport_size['height']}.png"
            if output:
                page.screenshot(path=str(output / file), animations="disabled")
            records.append({"id": key, "entry": entry, "viewport": page.viewport_size, "file": file, "layout": report})
            self.assertEqual(report["computedLayout"]["footerDecorations"], [], (key, report["computedLayout"]))
            for pair in report["computedLayout"]["paired"]:
                self.assertLessEqual(pair["topDelta"], 2, (key, pair))
                self.assertLessEqual(pair["bottomDelta"], 2, (key, pair))
            # Explicit dense roles must resolve to the shared 24px token,
            # independently of the surrounding visual skin.
            dense = page.locator(selector).locator(
                'input.ui-control--dense:not([type=hidden]),select.ui-control--dense:not([multiple]):not([size]),.ui-readonly-list'
            ).evaluate_all("""els => els.filter(el => el.getClientRects().length).map(el => {
                const style = getComputedStyle(el);
                return {id: el.id, height: el.getBoundingClientRect().height,
                    minimum: parseFloat(style.minHeight),
                    touchFilter: Boolean(el.closest('.ui-workspace-toolbar--filter')),
                    multiline: el.classList.contains('ui-readonly-list')};
            })""")
            for field in dense:
                expected_height = 40 if (page.viewport_size["width"] <= 560 and field["touchFilter"]) else 24
                self.assertAlmostEqual(field["minimum"], expected_height, delta=1, msg=str((key, field)))
                if not field["multiline"]:
                    self.assertAlmostEqual(field["height"], expected_height, delta=1, msg=str((key, field)))

        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.route("**/api/config/read", lambda route: route.fulfill(json={"success": True, "ubuntu_host": "127.0.0.1"}))
            # All config subpanels use isolated GET fixtures. Otherwise a 403
            # may unexpectedly open the elevation dialog over the screenshot.
            page.route("**/api/config/client-ssh-credentials", lambda route: route.fulfill(
                json={"success": True, "credentials": []}
            ))
            page.route("**/api/config/static-routes", lambda route: route.fulfill(
                json={"success": True, "data": {"enabled": False, "routes": []}}
            ))
            page.route("**/api/email/smtp", lambda route: route.fulfill(
                json={"success": True, "data": {"enabled": False}}
            ))
            page.route("**/api/email/outbox?*", lambda route: route.fulfill(
                json={"success": True, "data": {"items": [], "total": 0}}
            ))
            page.route("**/api/security-audit/detail/*", lambda route: route.fulfill(
                json={"success": True, "data": {
                    "record": {"id": "fixture-audit-01", "timestamp": "2026-11-17T00:00:00Z",
                               "source": "ui-fixture", "operation": "render verification",
                               "method": "GET", "path": "/fixture/readonly", "status_code": 200},
                    "related_logs": {"recent_client_logs": ["render fixture: read-only"]}
                }}
            ))
            page.route("**/api/email/outbox/fixture-*", lambda route: route.fulfill(
                json={"success": True, "data": {
                    "id": "fixture-mail-01", "created_at": "2026-11-17T00:00:00Z",
                    "channel": "manual", "username": "ui-fixture", "sent": True,
                    "to_addrs": ["reader@example.invalid"], "subject": "邮件详情布局验证",
                    "body_preview": "此内容仅用于隔离的 Playwright 弹框预览。"
                }}
            ))
            ids = page.locator('.modal[id]').evaluate_all('els => els.map(el => el.id)')
            self.assertGreaterEqual(len(ids), 41)
            for viewport in ({"width": 1920, "height": 1080}, {"width": 1280, "height": 720},
                             {"width": 768, "height": 720}, {"width": 390, "height": 844}):
                page.set_viewport_size(viewport)
                page.evaluate("""() => {
                    document.getElementById('firmware-target-devices').textContent = 'fixture-device-01';
                    window.currentReportAnalysisData = {summary:{total:1240,pass:1216,fail:18},details:{test_type:'CTS'}};
                }""")
                page.evaluate("renderReportDiagnosis", DIAGNOSIS)
                for modal_id in ids:
                    with self.subTest(modal=modal_id, viewport=viewport):
                        page.evaluate('(id) => { ModalManager.closeAll(); ModalManager.open(id); }', modal_id)
                        # These two dialogs require their real controllers/data to
                        # build meaningful content. Opening only the bare template
                        # produces deceptively blank screenshots.
                        if modal_id == 'sidebar-visibility-modal':
                            page.evaluate("openSidebarVisibilityModal('system', 'runtime')")
                            expect(page.locator('#system-config-body input').first).to_be_visible()
                            expect(page.locator('#system-config-footer')).to_be_visible()
                        elif modal_id == 'guide-image-modal':
                            page.evaluate("""() => {
                                const image = document.getElementById('guide-image-preview');
                                const fixture = '<svg xmlns="http://www.w3.org/2000/svg" width="800" height="450"><rect width="800" height="450" fill="#252038"/><rect x="95" y="90" width="610" height="270" rx="16" fill="#42335b" stroke="#c28bf5" stroke-width="4"/><text x="400" y="240" text-anchor="middle" fill="#f2e0ff" font-size="32">GMS UI fixture</text></svg>';
                                image.src = 'data:image/svg+xml,' + encodeURIComponent(fixture);
                                image.alt = '隔离测试图片';
                                document.getElementById('guide-image-caption').textContent = '仅用于校验图片预览、缩放与关闭的渲染布局';
                            }""")
                            page.wait_for_function(
                                "document.getElementById('guide-image-preview').naturalWidth === 800"
                            )
                        elif modal_id == 'test-results-modal':
                            page.evaluate("""() => {
                                renderTestResults([
                                    {session: 'fixture-session-01', pass: 1216, fail: 18,
                                     project: 'RK3588 fixture', result_directory: 'fixture-results'}
                                ], ['Session', 'Pass', 'Fail', 'Result Directory', 'Project']);
                                document.getElementById('test-results-modal-status').textContent =
                                    '共 1 条测试结果 · 仅用于渲染验收';
                            }""")
                            expect(page.locator('#test-results-tbody tr').first).to_be_visible()
                        capture('shell-' + modal_id, f'#{modal_id} > .modal-content')
                        if modal_id == 'weekly-report-modal':
                            # A typo in ":first-of-type" previously disabled the
                            # toolbar's grouped panel border without tripping geometry.
                            expect(page.locator('#weekly-report-modal .modal-body > div').first).to_have_css(
                                'border-top-width', '1px'
                            )
                        page.evaluate('(id) => ModalManager.close(id)', modal_id)
                for code in [
                    'selectReportSource()',
                    "showRedmineAuthDialog('https://example.invalid/issues/1',null,null,null,null,{})",
                    "createAnalysisModal('gallery', 'Agent 分析', '正在读取分析结果')",
                    "openRedmineReplyModal('CtsNetTestCases','testConnection',0,'123')",
                    "showSecurityAuditDetail('fixture-audit-01')",
                    "showOutboxDetail('fixture-mail-01')",
                ]:
                    page.evaluate(code)
                    modal_id = page.locator('.modal.show').last.get_attribute('id')
                    with self.subTest(dynamic=modal_id, viewport=viewport):
                        capture(modal_id, f'#{modal_id} .modal-content', entry=code)
                        if modal_id == 'redmine-auth-modal':
                            panel = page.locator('#redmine-auth-modal .modal-content')
                            self.assertEqual(panel.locator(':scope > .modal-buttons').count(), 1)
                            self.assertEqual(panel.locator('.modal-body .modal-buttons').count(), 0)
                            self.assertEqual(panel.locator('.tech-field-card').count(), 2)
                            self.assertEqual(panel.locator('.tech-field-glyph').count(), 2)
                            self.assertEqual(panel.locator(':scope > .modal-buttons button').all_text_contents(),
                                             ['取消', '确定'])
                        if modal_id == 'security-audit-detail-modal':
                            expect(page.locator('#security-audit-detail-body')).to_contain_text('基本信息')
                            self.assertNotIn('加载中', page.locator('#security-audit-detail-body').inner_text())
                        if modal_id == 'outbox-detail-modal':
                            expect(page.locator('#outbox-detail-body')).to_contain_text('邮件详情布局验证')
                            self.assertNotIn('加载中', page.locator('#outbox-detail-body').inner_text())
                    page.evaluate('ModalManager.closeAll()')
                    if modal_id.startswith('redmine-reply-modal-'):
                        expect(page.locator('#' + modal_id)).to_have_count(0)
                page.evaluate('checkRouting()')
                expect(page.locator('#route-check-dialog')).to_be_visible()
                capture('route-check', '#route-check-dialog .modal-content', entry='checkRouting()')
                geometry = page.locator('#route-check-dialog').evaluate("""root => {
                    const rows = [...root.querySelectorAll('.tech-field-card')];
                    const bounds = el => el.getBoundingClientRect();
                    return {
                        rows: rows.map(row => {
                            const icon = bounds(row.querySelector('.tech-field-glyph'));
                            const label = bounds(row.querySelector('label'));
                            const input = bounds(row.querySelector('input'));
                            const help = bounds(row.querySelector('.tech-form-help'));
                            return {icon: icon.left, label: label.left, input: input.left,
                                    inputRight: input.right, help: help.left, helpTop: help.top,
                                    inputBottom: input.bottom};
                        }),
                        order: [...root.querySelectorAll('.route-check-actions button')].map(b => b.id),
                    };
                }""")
                self.assertEqual(geometry['order'], ['close-dialog-btn', 'ping-test-btn'])
                self.assertEqual(len(geometry['rows']), 2)
                for row in geometry['rows']:
                    self.assertLess(row['icon'], row['label'])
                    self.assertAlmostEqual(row['input'], row['help'], delta=1)
                    self.assertGreaterEqual(row['helpTop'], row['inputBottom'] - 1)
                self.assertAlmostEqual(geometry['rows'][0]['input'], geometry['rows'][1]['input'], delta=1)
                self.assertAlmostEqual(geometry['rows'][0]['inputRight'], geometry['rows'][1]['inputRight'], delta=1)
                page.evaluate('ModalManager.closeAll()')

            for path in ['/redmine-agent', '/gerrit-dashboard', '/cluster', '/devices-console', '/gms-update-center']:
                page.goto(self.base_url + path, wait_until='domcontentloaded')
                ids = page.locator('.modal[id],.modal-backdrop[id]').evaluate_all('els => els.map(el => el.id)')
                for viewport in ({"width": 1920, "height": 1080}, {"width": 1280, "height": 720},
                             {"width": 768, "height": 720}, {"width": 390, "height": 844}):
                    page.set_viewport_size(viewport)
                    for modal_id in ids:
                        with self.subTest(path=path, modal=modal_id, viewport=viewport):
                            page.evaluate("""id => {
                                const el = document.getElementById(id);
                                if (el instanceof HTMLDialogElement) {
                                    el.showModal();
                                } else if (el.classList.contains('modal-backdrop')) {
                                    el.hidden = false;
                                    window.syncClusterModalState?.();
                                } else EmbeddedModalController.open(id);
                            }""", modal_id)
                            capture(path.strip('/') + '-' + modal_id, f'#{modal_id} .modal-content')
                            page.evaluate("""id => {
                                const el = document.getElementById(id);
                                if (el instanceof HTMLDialogElement) {
                                    el.close();
                                } else if (el.classList.contains('modal-backdrop')) {
                                    el.hidden = true;
                                    window.syncClusterModalState?.();
                                } else EmbeddedModalController.close(id);
                            }""", modal_id)
            page.goto(self.base_url + '/redmine-agent', wait_until='domcontentloaded')
            page.route('**/api/redmine-agent/**', lambda route: route.fulfill(json={"success": True, "turns": [], "events": [], "status": "completed"}))
            for viewport in ({"width": 1920, "height": 1080}, {"width": 1280, "height": 720},
                             {"width": 768, "height": 720}, {"width": 390, "height": 844}):
                page.set_viewport_size(viewport)
                page.evaluate("dailyBriefCache = {issues:[{issue_id:123,ai_statistics:{execution_count:1}}]}")
                for code in [
                    'openSingleIssueAnalysisHint()',
                    "openRedmineReplyModal('123','渲染测试回复',{summary:'渲染测试'})",
                    'showDailyBriefIssueStatistics(123)',
                    'showDailyBriefIssueFallback(123)',
                    "showAnalysisTimelineModal('fixture-run',123,{history:true})",
                    "openSingleIssueReportModal({run:{status:'completed'},issues:[{issue_id:123,subject:'渲染测试',ai_statistics:{execution_count:1}}]},true)",
                    "showIssueFullSession('fixture-run',123,'渲染测试')",
                ]:
                    page.evaluate(code)
                    modal_id = page.locator('.modal.show').last.get_attribute('id')
                    capture('redmine-dynamic-' + modal_id, f'#{modal_id} .modal-content', entry=code)
                    page.evaluate('(id) => EmbeddedModalController.remove(id)', modal_id)
            self.assert_no_page_errors(errors)
        finally:
            if output:
                (output / 'results.json').write_text(json.dumps(records, ensure_ascii=False, indent=2))
                cards = ''.join(f'<figure><figcaption>{html.escape(r["id"])} · {r["viewport"]["width"]}px</figcaption><a href="{r["file"]}"><img loading="lazy" src="{r["file"]}"></a></figure>' for r in records)
                (output / 'index.html').write_text('<!doctype html><meta charset="utf-8"><title>弹框实际渲染核验</title><style>body{background:#15111f;color:#e9def5;font:14px sans-serif;padding:24px}main{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:20px}figure{margin:0;padding:12px;border:1px solid #64477c}img{width:100%}figcaption{padding:8px}</style><h1>弹框实际渲染核验</h1><p>隔离环境 · 渲染测试数据 · 桌面与手机尺寸 · 未执行设备操作</p><main>' + cards + '</main>')
            page.close()

    def test_redmine_internal_issue_form_labels_are_not_squeezed(self):
        """Metadata fields must not become three 100px columns on mobile."""
        page = self.new_page()
        try:
            for viewport in [
                {"width": 1672, "height": 941},
                {"width": 390, "height": 844},
                {"width": 844, "height": 390},
            ]:
                with self.subTest(viewport=viewport):
                    page.set_viewport_size(viewport)
                    page.goto(self.base_url + "/redmine-agent", wait_until="domcontentloaded")
                    page.wait_for_function("typeof EmbeddedModalController !== 'undefined'")
                    page.evaluate("EmbeddedModalController.open('internalCreateModal')")
                    modal = page.locator("#internalCreateModal .modal-content")
                    expect(modal).to_be_visible()
                    fields = page.locator(
                        "#internalCreateModal .redmine-internal-create-meta-grid > .tech-field-card"
                    ).evaluate_all("""nodes => nodes.map(node => {
                        const label = node.querySelector('label');
                        const input = node.querySelector('input');
                        const r = node.getBoundingClientRect();
                        const l = label.getBoundingClientRect();
                        const i = input.getBoundingClientRect();
                        return {text: label.textContent.trim(),
                                cardTop: r.top, cardBottom: r.bottom,
                                cardWidth: r.width, labelHeight: l.height,
                                labelBottom: l.bottom, inputTop: i.top,
                                inputBottom: i.bottom,
                                inputWidth: i.width};
                    })""")
                    self.assertEqual(len(fields), 3, fields)
                    self.assertEqual(
                        [item["text"] for item in fields],
                        ["Tracker ID", "优先级 ID", "指派人 ID"],
                    )
                    for item in fields:
                        self.assertGreater(item["cardWidth"], 160, item)
                        self.assertGreater(item["inputWidth"], 100, item)
                        self.assertLessEqual(item["labelHeight"], 26, item)
                        self.assertLessEqual(item["inputBottom"], item["cardBottom"] + 1, item)
                    for above, below in itertools.pairwise(fields):
                        self.assertLessEqual(above["cardBottom"], below["cardTop"] + 1, fields)
        finally:
            page.close()

    def test_project_guide_map_allocates_space_to_descriptions(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            for viewport in [
                {"width": 1672, "height": 941},
                {"width": 1024, "height": 768},
                {"width": 390, "height": 844},
            ]:
                with self.subTest(viewport=viewport):
                    page.set_viewport_size(viewport)
                    page.evaluate("openSidebarVisibilityModal('guide')")
                    table = page.locator(".project-guide-map")
                    expect(table).to_be_visible()
                    widths = table.evaluate("""table => {
                        const row = table.rows[0];
                        return [...row.cells].map(cell => {
                            const box = cell.getBoundingClientRect();
                            return {width:box.width, top:box.top, bottom:box.bottom,
                                    left:box.left, right:box.right};
                        });
                    }""")
                    self.assertLessEqual(abs(widths[0]["width"] - widths[2]["width"]), 1)
                    self.assertLessEqual(abs(widths[1]["width"] - widths[3]["width"]), 1)
                    if viewport["width"] > 760:
                        self.assertAlmostEqual(widths[0]["width"], 140, delta=2)
                        self.assertGreater(widths[1]["width"], widths[0]["width"])
                        self.assertAlmostEqual(widths[0]["top"], widths[2]["top"], delta=1)
                    else:
                        self.assertGreaterEqual(widths[2]["top"], widths[0]["bottom"] - 1)
                        self.assertGreater(widths[1]["width"], widths[0]["width"])
                    self.assertTrue(table.evaluate("el => el.scrollWidth <= el.clientWidth + 2"))
                    page.evaluate("closeSidebarVisibilityModal()")
        finally:
            page.close()

    def test_system_model_catalog_table_and_probe_layout(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            def model_fixture(route):
                checked = "probe=true" in route.request.url
                route.fulfill(json={"success": True, "data": {"status": {
                    "primary_provider": "local_fixture", "local_provider": "local_fixture",
                    "kkagent_installed": True,
                    "routes": {"default_text": "local_fixture", "local_rag": "local_fixture",
                               "private_vision": "local_fixture"},
                    "providers": [
                        {"provider": "local_fixture", "model": "local-model",
                         "enabled": True, "configured": True, "credential_configured": True,
                         "checked": checked, "latency_ms": 42 if checked else None,
                         "state": "available" if checked else "ready_to_probe"},
                        {"provider": "remote_fixture", "model": "remote-model",
                         "enabled": True, "configured": True, "credential_configured": False,
                         "state": "credential_missing"},
                    ],
                }}})
            page.route("**/api/config/ai*", model_fixture)
            for viewport in [{"width": 1672, "height": 941}, {"width": 390, "height": 844}]:
                with self.subTest(viewport=viewport):
                    page.set_viewport_size(viewport)
                    page.evaluate("openSidebarVisibilityModal('system', 'models')")
                    catalog = page.locator("#system-model-catalog")
                    expect(catalog.locator(".model-catalog-summary > div")).to_have_count(6)
                    expect(catalog.locator("table thead th")).to_have_count(5)
                    expect(catalog.locator("tbody tr")).to_have_count(2)
                    expect(catalog.get_by_role("button", name="检测 remote_fixture")).to_be_disabled()
                    self.assertTrue(catalog.locator(".model-catalog-table-wrap").evaluate(
                        "el => el.getBoundingClientRect().right <= el.parentElement.getBoundingClientRect().right + 1"
                    ))
                    catalog.get_by_role("button", name="检测 local_fixture").click()
                    expect(catalog.locator("tbody tr").first).to_contain_text("检测成功")
                    expect(catalog.locator("tbody tr").first).to_contain_text("42 ms")
                    page.evaluate("closeSidebarVisibilityModal()")
        finally:
            page.close()

    def test_redmine_settings_field_cards_never_overlap(self):
        """Each tall settings card must keep its controls inside its own border.

        The generic modal viewport checks cannot detect overlapping siblings,
        which previously let Redmine settings inputs sit underneath next labels.
        """
        page = self.new_page()
        try:
            for viewport in [
                {"width": 1672, "height": 941},
                {"width": 390, "height": 844},
                {"width": 844, "height": 390},
            ]:
                with self.subTest(viewport=viewport):
                    page.set_viewport_size(viewport)
                    page.goto(self.base_url + "/redmine-agent?settings=1", wait_until="domcontentloaded")
                    content = page.locator("#redmine-system-settings")
                    expect(content).to_be_visible()
                    expect(content.locator(".modal-buttons")).to_have_count(0)
                    actions = content.locator(".settings-action-row")
                    expect(actions).to_have_count(4)
                    for action in actions.all():
                        self.assertTrue(action.evaluate("""el => {
                            const box = el.getBoundingClientRect();
                            const button = el.querySelector('button').getBoundingClientRect();
                            return getComputedStyle(el).display === 'flex'
                                && button.right <= box.right + 1
                                && button.bottom <= box.bottom + 1
                                && getComputedStyle(el).paddingTop === '0px'
                                && getComputedStyle(el).paddingBottom === '0px';
                        }"""))
                        if viewport["width"] >= 1000:
                            self.assertTrue(action.evaluate("""el => {
                                const status = el.querySelector('[role="status"]');
                                const button = el.querySelector('button');
                                const field = el.querySelector('input, select');
                                // A mixed select/action field legitimately uses the full
                                // 36px form control height; compact buttons stay 24px.
                                const aligned = !field || Math.abs(
                                    (field.getBoundingClientRect().top + field.offsetHeight / 2)
                                    - (button.getBoundingClientRect().top + button.offsetHeight / 2)
                                ) <= 1;
                                return Boolean(status?.textContent.trim())
                                    || (aligned && el.clientHeight <=
                                        Math.max(button.offsetHeight, field?.offsetHeight || 0) + 4);
                            }"""))
                    rows = page.locator("#redmine-system-settings .settings-field-row").evaluate_all(
                        """nodes => nodes.map(node => {
                          const parent = node.getBoundingClientRect();
                          const children = [...node.children]
                            .filter(el => getComputedStyle(el).display !== 'none')
                            .map(el => el.getBoundingClientRect());
                          return {label: node.querySelector('label')?.textContent?.trim(),
                                  top: parent.top, bottom: parent.bottom,
                                  childBottom: Math.max(...children.map(box => box.bottom)),
                                  childRight: Math.max(...children.map(box => box.right)),
                                  right: parent.right,
                                  columns: getComputedStyle(node).gridTemplateColumns.split(' ').length};
                        })"""
                    )
                    self.assertGreaterEqual(len(rows), 8, rows)
                    for row in rows:
                        self.assertLessEqual(row["childBottom"], row["bottom"] + 1, row)
                        self.assertLessEqual(row["childRight"], row["right"] + 1, row)
                        self.assertEqual(row["columns"], 3 if viewport["width"] > 900 else 2 if viewport["width"] > 560 else 1, row)
                    for above, below in itertools.pairwise(rows):
                        self.assertLessEqual(above["bottom"], below["top"] + 1, [above, below])
                    scrolling = page.locator("html").evaluate(
                        """el => { el.scrollTop = el.scrollHeight; return {
                          scrollTop: el.scrollTop, scrollHeight: el.scrollHeight,
                          clientHeight: el.clientHeight}; }"""
                    )
                    if scrolling["scrollHeight"] > scrolling["clientHeight"]:
                        self.assertGreater(scrolling["scrollTop"], 0)
                    else:
                        self.assertEqual(scrolling["scrollTop"], 0)
        finally:
            page.close()

    def test_async_input_forms_cancel_validate_and_keep_focus(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.evaluate("""() => {
                window.promptResult = 'pending';
                GmsDialogs.form('发送邮件', [{name:'to',label:'收件人',required:true},{name:'cc',label:'抄送'}])
                  .then(result => window.promptResult = result);
            }""")
            modal = page.locator('.modal.show')
            expect(modal.locator('input').first).to_be_focused()
            modal.locator('[type=submit]').click()
            self.assertEqual(page.evaluate('window.promptResult'), 'pending')
            modal.locator('input').first.fill('reader@example.invalid')
            modal.locator('input').nth(1).fill('copy@example.invalid')
            modal.locator('[type=submit]').click()
            page.wait_for_function("window.promptResult !== 'pending'")
            self.assertEqual(page.evaluate('window.promptResult'), {'to':'reader@example.invalid','cc':'copy@example.invalid'})
            for close in ['escape', 'backdrop', 'button']:
                page.evaluate("""() => {
                    window.promptResult = 'pending';
                    GmsDialogs.form('<img src=x onerror=alert(1)>', [{name:'name',label:'<script>untrusted</script>'}])
                      .then(value => window.promptResult = value);
                }""")
                expect(page.locator('.modal.show img,.modal.show script')).to_have_count(0)
                if close == 'escape':
                    page.keyboard.press('Escape')
                elif close == 'backdrop':
                    page.mouse.click(2, 2)
                else:
                    page.locator('.modal.show [data-cancel]').click()
                page.wait_for_function("window.promptResult === null")
                expect(page.locator('.modal.show')).to_have_count(0)
            # Standalone pages without an overlay controller use a native focus trap.
            page.goto(self.base_url + '/devices-console', wait_until='domcontentloaded')
            page.evaluate("document.getElementById('binding-modal').hidden = false")
            page.evaluate("window.confirmResult = null; void GmsDialogs.confirm('删除绑定','仅验证取消流程').then(v => window.confirmResult = v)")
            expect(page.locator('dialog[open]')).to_be_visible()
            page.keyboard.press('Escape')
            page.wait_for_function('window.confirmResult === false')
            expect(page.locator('dialog[open]')).to_have_count(0)
            self.assertFalse(page.locator('#binding-modal').evaluate('el => el.hidden'))
        finally:
            page.close()

    def test_serial_binding_footer_separates_delete_from_save_actions(self):
        page = self.new_page()
        try:
            page.set_viewport_size({"width": 1440, "height": 900})
            page.goto(self.base_url + '/devices-console', wait_until='domcontentloaded')
            page.evaluate("document.getElementById('binding-modal').hidden = false")
            footer = page.locator('#binding-modal .modal-actions')
            expect(footer).to_be_visible()
            for hidden in (False, True):
                with self.subTest(delete_hidden=hidden):
                    footer.locator('#delete-binding').evaluate('(el, hidden) => el.hidden = hidden', hidden)
                    layout = footer.evaluate("""el => {
                        const rect = node => node.getBoundingClientRect();
                        const f = rect(el), style = getComputedStyle(el);
                        const left = f.left + parseFloat(style.borderLeftWidth) + parseFloat(style.paddingLeft);
                        const right = f.right - parseFloat(style.borderRightWidth) - parseFloat(style.paddingRight);
                        const del = el.querySelector('#delete-binding');
                        const d = rect(del), c = rect(el.querySelector('#cancel-binding'));
                        const s = rect(el.querySelector('button[type=submit]'));
                        const decoration = rect(el.querySelector('.tech-footer-decoration'));
                        return {
                            deleteHidden: !del.getClientRects().length,
                            leftDelta: Math.abs(d.left - left),
                            rightDelta: Math.abs(s.right - right),
                            order: c.right <= s.left,
                            deleteSeparated: d.right <= decoration.left + 1 && decoration.right <= c.left + 1,
                            aligned: Math.abs(d.top - c.top) <= 1 && Math.abs(c.top - s.top) <= 1,
                        };
                    }""")
                    self.assertEqual(layout["deleteHidden"], hidden, layout)
                    self.assertLessEqual(layout["rightDelta"], 2, layout)
                    self.assertTrue(layout["order"], layout)
                    if not hidden:
                        self.assertLessEqual(layout["leftDelta"], 2, layout)
                        self.assertTrue(layout["deleteSeparated"], layout)
                        self.assertTrue(layout["aligned"], layout)
        finally:
            page.close()

    def test_diagnosis_panels_keep_long_content_separate_and_scrollable(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.evaluate('renderReportDiagnosis', {
                **DIAGNOSIS,
                'stack_trace': 'at fixture.Class.method(Rendering.java:12)\n' * 100,
                'ai_result': {**DIAGNOSIS['ai_result'], 'suggestions': ['保留日志并核查网络。'] * 40},
            })
            page.evaluate("ModalManager.open('report-diagnosis-modal')")
            modal = page.locator('#report-diagnosis-modal')
            body = modal.locator('.report-diagnosis-body')
            for viewport in [
                {'width': 1440, 'height': 960}, {'width': 768, 'height': 720},
                {'width': 390, 'height': 844}, {'width': 844, 'height': 390},
            ]:
                with self.subTest(viewport=viewport):
                    page.set_viewport_size(viewport)
                    body.evaluate('el => el.scrollTop = 0')
                    summary = modal.locator('.report-diagnosis-summary').bounding_box()
                    result = modal.locator('.report-diagnosis-result').bounding_box()
                    if viewport['width'] <= 800:
                        self.assertLessEqual(summary['y'] + summary['height'], result['y'])
                        # All summary cards must fit before the following panel.
                        last_summary_card = modal.locator('#report-diagnostic-summary > :last-child').bounding_box()
                        self.assertLessEqual(last_summary_card['y'] + last_summary_card['height'], result['y'])
                        scroll = body
                    else:
                        self.assertLessEqual(summary['x'] + summary['width'], result['x'])
                        scroll = modal.locator('#report-diagnostic-result')
                    scroll.evaluate('el => el.scrollTop = el.scrollHeight')
                    self.assertGreater(scroll.evaluate('el => el.scrollTop'), 0)
                    last_result_card = modal.locator('#report-diagnostic-result > :last-child').bounding_box()
                    visible_body = body.bounding_box()
                    footer = modal.locator('.modal-buttons').bounding_box()
                    self.assertLessEqual(last_result_card['y'] + last_result_card['height'], visible_body['y'] + visible_body['height'] + 1)
                    self.assertLessEqual(visible_body['y'] + visible_body['height'], footer['y'] + 1)
        finally:
            page.close()


    def test_firmware_paired_cards_share_dense_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            for width, height in ((1920, 1080), (1280, 720), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                for modal_id, selectors in (
                    ("firmware-modal", [".firmware-target-card", ".firmware-artifact-card",
                                        "#firmware-target-devices", "#firmware-path"]),
                    ("gsi-modal", [".firmware-target-card", ".firmware-artifact-card",
                                   "#gsi-target-devices", "#gsi-script"]),
                    ("firmware-share-modal", [".firmware-share-form-grid > div:first-child",
                                              ".firmware-share-form-grid > div:last-child",
                                              "#firmware-share-remote", "#firmware-share-expire-days"]),
                ):
                    with self.subTest(width=width, modal=modal_id):
                        page.evaluate("id => { ModalManager.closeAll(); ModalManager.open(id); }", modal_id)
                        if modal_id in ("firmware-modal", "gsi-modal"):
                            page.locator(f"#{modal_id.removesuffix('-modal')}-target-devices").evaluate(
                                "el => { el.textContent = 'fixture-device-01'; }")
                        modal = page.locator("#" + modal_id)
                        boxes = [modal.locator(selector).bounding_box() for selector in selectors]
                        self.assertTrue(all(boxes), boxes)
                        a, b, x, y = boxes
                        self.assertAlmostEqual(x["height"], 24, delta=1, msg=str(boxes))
                        self.assertAlmostEqual(y["height"], 24, delta=1, msg=str(boxes))
                        if modal_id != "firmware-share-modal":
                            self.assertAlmostEqual(a["x"], b["x"], delta=1, msg=str(boxes))
                            self.assertAlmostEqual(a["width"], b["width"], delta=1, msg=str(boxes))
                            self.assertGreaterEqual(b["y"], a["y"] + a["height"] - 1, boxes)
                            self.assertLessEqual(a["y"] + a["height"] - x["y"] - x["height"], 14, boxes)
                        elif width >= 1280:
                            self.assertAlmostEqual(a["y"], b["y"], delta=1, msg=str(boxes))
                            self.assertAlmostEqual(a["y"] + a["height"], b["y"] + b["height"], delta=1, msg=str(boxes))
                            self.assertAlmostEqual(x["y"], y["y"], delta=1, msg=str(boxes))
                        else:
                            self.assertGreaterEqual(b["y"] + 1, a["y"] + a["height"], boxes)
                        if modal_id in ("firmware-modal", "gsi-modal"):
                            metrics = modal.locator(f"#{modal_id.removesuffix('-modal')}-target-devices").evaluate("""el => {
                                for (let i = 0; i < 30; i++) {
                                    const chip = document.createElement('span');
                                    chip.textContent = 'fixture-device-' + i + '-LongIdentifier';
                                    el.append(chip);
                                }
                                return {height: el.clientHeight, content: el.scrollHeight,
                                        overflow: el.scrollWidth - el.clientWidth};
                            }""")
                            self.assertGreater(metrics["content"], metrics["height"], metrics)
                            self.assertLessEqual(metrics["overflow"], 1, metrics)
                        page.evaluate("id => ModalManager.close(id)", modal_id)
        finally:
            page.close()

    def test_firmware_aoa_labels_and_inputs_stay_on_the_same_row(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.evaluate("ModalManager.open('firmware-modal')")
            palette = page.locator('#firmware-modal').evaluate("""modal => {
                const theme = getComputedStyle(document.documentElement);
                const token = name => {
                    const probe = document.createElement('span');
                    probe.style.color = theme.getPropertyValue(name).trim();
                    return probe.style.color;
                };
                return {surface: getComputedStyle(modal.querySelector('.modal-content')).backgroundColor,
                    shellSurface: token('--light-bg'),
                    primary: getComputedStyle(modal.querySelector('.modal-buttons .btn-primary')).backgroundColor,
                    primaryStrong: token('--primary-strong')};
            }""")
            # Modal surfaces and primary actions read from shared theme tokens.
            self.assertEqual(palette['surface'], palette['shellSurface'])
            self.assertEqual(palette['surface'], 'rgb(32, 32, 39)')
            self.assertEqual(palette['primary'], palette['primaryStrong'])
            self.assertEqual(palette['primary'], 'rgb(91, 61, 145)')
            for viewport in [{"width": 1440, "height": 960}, {"width": 768, "height": 720}, {"width": 390, "height": 844}]:
                page.set_viewport_size(viewport)
                for input_id in ['firmware-aoa-profile', 'firmware-aoa-boot-wait']:
                    with self.subTest(viewport=viewport, field=input_id):
                        label = page.locator(f'label[for="{input_id}"]').bounding_box()
                        field = page.locator('#' + input_id).bounding_box()
                        self.assertAlmostEqual(label['y'] + label['height'] / 2, field['y'] + field['height'] / 2, delta=2)
                        self.assertGreater(field['x'], label['x'] + label['width'])
        finally:
            page.close()
