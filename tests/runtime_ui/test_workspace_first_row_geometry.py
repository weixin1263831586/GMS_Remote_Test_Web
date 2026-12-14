"""Exact first-row and separator geometry across Shell workspaces."""

from tests.runtime_ui.harness import RuntimeUiHarness


class WorkspaceFirstRowGeometryTests(RuntimeUiHarness):
    def test_audit_tables_start_at_panel_top_without_duplicate_title_rows(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('security-audit', null)")
            for width, height in ((1792, 856), (1440, 900)):
                page.set_viewport_size({"width": width, "height": height})
                for view in ("audit-main-view", "audit-outbox-panel", "audit-disk-panel"):
                    with self.subTest(view=view, width=width):
                        geometry = page.evaluate("""view => {
                            for (const id of ['audit-main-view', 'audit-outbox-panel', 'audit-disk-panel']) {
                                document.getElementById(id).style.display = id === view ? 'flex' : 'none';
                            }
                            const root = document.getElementById(view);
                            const panel = root.querySelector('.audit-log-panel');
                            const host = panel.querySelector('.audit-table-wrap');
                            const header = host.querySelector('thead');
                            host.scrollTop = 0;
                            const p = panel.getBoundingClientRect();
                            const h = header.getBoundingClientRect();
                            const aside = root.querySelector('.audit-side-panels').getBoundingClientRect();
                            const meta = root.querySelector('.audit-mail-meta');
                            return {
                                firstChild: panel.firstElementChild === host,
                                headerOffset: h.top - p.top - parseFloat(getComputedStyle(panel).borderTopWidth),
                                panelAlignment: p.top - aside.top,
                                headerHeight: h.height,
                                metaInToolbar: view === 'audit-main-view' || !!meta?.closest('.audit-filter-bar'),
                                metaVisible: !meta || meta.getBoundingClientRect().height > 0,
                            };
                        }""", view)
                        self.assertTrue(geometry["firstChild"], geometry)
                        self.assertAlmostEqual(geometry["headerOffset"], 0, delta=1, msg=str(geometry))
                        self.assertAlmostEqual(geometry["panelAlignment"], 0, delta=1, msg=str(geometry))
                        self.assertAlmostEqual(geometry["headerHeight"], 36, delta=1, msg=str(geometry))
                        self.assertTrue(geometry["metaInToolbar"], geometry)
                        self.assertTrue(geometry["metaVisible"], geometry)
        finally:
            page.close()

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
                    ("websites", ".category-header"),
                    ("tools", ".category-header"),
                ):
                    page.evaluate("(name) => switchPage(name, null)", name)
                    if name == "notes":
                        page.locator('#page-notes [data-kb-view="personal"]').click()
                    if name in ("desktop", "terminal"):
                        # Cluster scope owns the per-pane header and the layout
                        # group; single scope hides both behind the status bar.
                        page.evaluate(
                            "async () => { applyClusterMode(true);"
                            " await new Promise(r => setTimeout(r, 200)); }"
                        )
                        attr = "workspace" if name == "desktop" else "terminal"
                        page.locator(f'#page-{name} [data-{attr}-layout="single"]').click()
                    if name in ("websites", "tools"):
                        page.evaluate("""name => {
                            const grid = document.querySelector('#page-' + name + ' .tools-grid-frame');
                            if (!grid.querySelector('.category-header')) {
                                grid.innerHTML = toolsRenderCategorySection({
                                    category: 'Geometry fixture', catIndex: 0,
                                    icon: '📁', count: 0, cardsHtml: '',
                                });
                            }
                        }""", name)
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
                        if name in ("desktop", "terminal", "test-suites", "websites", "tools"):
                            self.assertTrue(box["controls"], boxes)
                            for control in box["controls"]:
                                self.assertEqual(control, {"height": 24, "top": 6, "bottom": 6}, boxes)
        finally:
            page.close()
