"""Exact first-row and separator geometry across Shell workspaces."""

from tests.runtime_ui.harness import RuntimeUiHarness


class WorkspaceFirstRowGeometryTests(RuntimeUiHarness):
    def test_shell_list_headers_have_one_painted_divider(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width in (1912, 1440):
                page.set_viewport_size({"width": width, "height": 914})
                for name in ("reports", "users", "security-audit", "notes"):
                    page.evaluate("(name) => switchPage(name, null)", name)
                    result = page.evaluate("""name => {
                        const root = document.getElementById('page-' + name);
                        const tables = [...root.querySelectorAll(
                            '.list-table, .users-table, .audit-table, .agent-access-table')];
                        // Exercise the real stylesheet cascade even for inactive sub-tabs.
                        return tables.flatMap(table => [...table.querySelectorAll(':scope > thead > tr > th')]
                            .map(th => {
                                const css = getComputedStyle(th);
                                const r = th.getBoundingClientRect();
                                return {table: table.className, border: css.borderBottomWidth,
                                    shadow: css.boxShadow, height: r.height};
                            }));
                    }""", name)
                    for item in result:
                        with self.subTest(page=name, width=width, table=item["table"]):
                            self.assertEqual(item["border"], "0px", item)
                            self.assertRegex(item["shadow"], r"0px -1px 0px 0px inset$", item)
                            self.assertEqual(item["shadow"].count("inset"), 1, item)
                            if item["height"]:
                                self.assertEqual(item["height"], 36, item)
                    if name == "reports":
                        self.assertTrue(result, name)
                        self.assertTrue(any(item["height"] == 36 for item in result), result)
        finally:
            page.close()

    def test_first_workspace_rows_share_exact_height_and_screen_bounds(self):
        """Compare the actual first row in every affected Shell surface."""
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width, height in ((1912, 914), (1792, 856), (1440, 900)):
                page.set_viewport_size({"width": width, "height": height})
                boxes = {}
                for name, selector in (
                    ("agent", ".agent-conversation-heading"),
                    ("notes", ".kb-editor-toolbar"),
                    ("desktop", ".host-workspace-pane-header"),
                    ("terminal", ".host-workspace-pane-header"),
                    ("reports", ".list-table thead"),
                    ("test-suites", ".suite-download-section"),
                ):
                    page.evaluate("(name) => switchPage(name, null)", name)
                    if name == "notes":
                        page.locator('#page-notes [data-kb-view="personal"]').click()
                    if name in ("desktop", "terminal"):
                        attr = "workspace" if name == "desktop" else "terminal"
                        page.locator(f'#page-{name} [data-{attr}-layout="single"]').click()
                    row = page.locator(f"#page-{name} {selector}").first
                    row.wait_for(state="visible")
                    boxes[name] = row.evaluate("""row => {
                        const rect = row.getBoundingClientRect();
                        const root = row.closest('.page-content');
                        const style = getComputedStyle(root, '::after');
                        const frameTop = root.getBoundingClientRect().top + parseFloat(style.top);
                        const controls = [...row.querySelectorAll('input:not([type=checkbox]), select, button, .host-pane-status')]
                            .filter(el => el.getClientRects().length && el.getBoundingClientRect().height > 0)
                            .map(el => {
                                const r = el.getBoundingClientRect();
                                return {height: r.height, top: r.top - rect.top,
                                    bottom: rect.bottom - r.bottom};
                            });
                        return {top: rect.top, bottom: rect.bottom, height: rect.height,
                            frameTop, controls};
                    }""")
                    with self.subTest(width=width, page=name):
                        box = boxes[name]
                        self.assertEqual(box["height"], 36, boxes)
                        self.assertEqual(box["top"], box["frameTop"], boxes)
                        self.assertEqual(box["top"], boxes["agent"]["top"], boxes)
                        self.assertEqual(box["bottom"], boxes["agent"]["bottom"], boxes)
                        if name in ("desktop", "terminal", "test-suites"):
                            self.assertTrue(box["controls"], boxes)
                            for control in box["controls"]:
                                self.assertEqual(control, {"height": 28, "top": 4, "bottom": 4}, boxes)
        finally:
            page.close()
