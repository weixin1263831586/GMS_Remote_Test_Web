"""Rendered action group spacing contract tests split from test_ui_sizing_rendered.py."""

from tests.runtime_ui.harness import RuntimeUiHarness


class UiSizingRenderedActionGroupTests(RuntimeUiHarness):
    def test_independent_action_groups_use_shared_eight_pixel_spacing(self):
        """Measure actual border-box gaps, including nested action groups."""
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.evaluate("switchPage('test-suites', null)")
            for width in (1792, 1440, 1280, 768, 390):
                page.set_viewport_size({"width": width, "height": 856})
                for selector in (".suite-download-row", ".suite-browser-actions"):
                    group = page.locator("#page-test-suites " + selector)
                    group.wait_for(state="visible")
                    metrics = group.evaluate("""el => {
                        const boxes = [...el.children].filter(node =>
                            node.matches('button') && node.getClientRects().length)
                            .map(node => node.getBoundingClientRect());
                        return {gap: getComputedStyle(el).columnGap, count: boxes.length,
                            gaps: boxes.slice(1).map((b,i) => b.top === boxes[i].top
                                ? b.left - boxes[i].right : null).filter(g => g !== null)};
                    }""")
                    self.assertEqual(metrics["gap"], "8px", (width, selector, metrics))
                    self.assertGreaterEqual(metrics["count"], 2)
                    for gap in metrics["gaps"]:
                        self.assertAlmostEqual(gap, 8, delta=0.1)
            page.set_viewport_size({"width": 1792, "height": 856})
            page.evaluate("ModalManager.open('test-results-modal')")
            group = page.locator("#test-results-modal .modal-window-header-actions")
            group.wait_for(state="visible")
            gap = group.evaluate("""el => {
                const [a,b] = [...el.querySelectorAll('button')].map(x => x.getBoundingClientRect());
                return b.left - a.right;
            }""")
            self.assertAlmostEqual(gap, 8, delta=0.1)
            page.evaluate("ModalManager.close('test-results-modal')")
            result = page.evaluate("""() => {
                const root = document.createElement('div');
                document.body.append(root);
                try {
                    return ['ui-action-group','ui-table-actions','ui-segmented'].map(role => {
                        const group = document.createElement('div');
                        group.className = role;
                        group.innerHTML = '<button class="btn-xs">一</button><button class="btn-xs">二</button>';
                        root.append(group);
                        const [a,b] = [...group.children].map(x => x.getBoundingClientRect());
                        return [role, b.left - a.right];
                    });
                } finally { root.remove(); }
            }""")
            self.assertEqual(result, [["ui-action-group", 8], ["ui-table-actions", 4], ["ui-segmented", 0]])
        finally:
            page.close()
