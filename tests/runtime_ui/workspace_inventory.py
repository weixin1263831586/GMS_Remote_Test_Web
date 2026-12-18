"""Rendered workspace inventory checks shared with the sizing test suite."""

import json
import os
from pathlib import Path

from tests.runtime_ui.button_geometry import BUTTON_GAP_INVENTORY, summarize_button_gaps


class WorkspaceInventoryMixin:
    def test_visible_workspace_table_geometry_inventory(self):
        """Record actual tables, including same-origin embedded workspaces."""
        page = self.new_page()
        evidence = {}
        component_evidence = {}
        button_evidence = {}
        failures = []
        measure_components = """() => {
            const visible = el => {
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden';
            };
            return [...document.querySelectorAll(
                'button,input:not([type=hidden]),select,textarea,.ui-status,.ui-empty-state,' +
                '.ui-log-toolbar,.ui-log-actions,.ui-log-content,.ui-file-preview,.log-frame-header,.log-text,' +
                '.ui-card,.ui-action-group,.ui-table-actions,.ui-panel-heading,.page-stat-card,.ui-kpi-card--compact'
            )].filter(visible).map(el => {
                const r = el.getBoundingClientRect(), css = getComputedStyle(el);
                return {id:el.id, tag:el.tagName, role:String(el.className),
                    sourceRoot:document.documentElement.dataset.uiTypeRoot || '',
                    componentRoles:[...el.classList].filter(name => name.startsWith('ui-')),
                    sourcePath:location.pathname,
                    label:(el.getAttribute('aria-label') || el.textContent || '').trim().slice(0,60),
                    width:r.width,height:r.height,font:css.fontSize,radius:css.borderTopLeftRadius,
                    whiteSpace:css.whiteSpace,overflowX:css.overflowX,overflowY:css.overflowY,
                    scrollWidth:el.scrollWidth,clientWidth:el.clientWidth,
                    scrollHeight:el.scrollHeight,clientHeight:el.clientHeight};
            });
        }"""
        measure = """() => [...document.querySelectorAll('table')].flatMap((table, i) => {
            const rect = el => el.getBoundingClientRect();
            const visible = el => rect(el).width > 0 && rect(el).height > 0
                && getComputedStyle(el).visibility !== 'hidden';
            if (!visible(table) || !table.tHead ||
                table.closest('.md-table,.info-table,.input-table,.analysis-doc,.markdown-body,.aoa-command-table')) return [];
            const header = [...table.tHead.rows];
            const rows = [...table.tBodies].flatMap(body => [...body.rows]);
            const ordinary = header.length === 1 && [...header[0].cells].every(c => c.colSpan === 1 && c.rowSpan === 1);
            const cells = ordinary ? [...header[0].cells] : [];
            const blank = rows.filter(row => !row.matches('.group-row,[contenteditable],[aria-busy=true]')
                && !row.closest('[contenteditable=true]')
                && !row.textContent.trim()
                && !row.querySelector('input,select,textarea,button,svg,img,canvas,[role],a,.cluster-skeleton-line,[title],[aria-label],[contenteditable]'));
            const comparable = ordinary ? rows.filter(row => visible(row)
                && row.cells.length === cells.length
                && [...row.cells].every(c => c.colSpan === 1 && c.rowSpan === 1)) : [];
            const delta = comparable.flatMap(row => [...row.cells].map((cell, j) =>
                Math.max(Math.abs(rect(cell).left - rect(cells[j]).left),
                    Math.abs(rect(cell).right - rect(cells[j]).right))));
            return [{name: table.id || table.className || 'table-' + i,
                headerTheme: header.flatMap(row => [...row.cells]).filter(visible).every(c => {
                    const css = getComputedStyle(c);
                    return css.backgroundColor === 'rgb(43, 38, 55)' && css.color === 'rgb(255, 255, 255)' && css.backgroundImage === 'none';
                }),
                columns: cells.map(c => ({label:c.textContent.trim(),align:getComputedStyle(c).textAlign,
                    x:rect(c).left,width:rect(c).width})),
                rows: rows.length, blankDom: blank.length, blankVisible: blank.filter(visible).length,
                compared: comparable.length, maxColumnDelta: Math.max(0,...delta)}];
        })"""
        try:
            self.goto_shell(page)
            names = self.visible_sidebar_pages(page)
            # The declared acceptance matrix: 1080p, a 720p laptop, the two
            # desktop widths the workspace design targets, and a narrow window.
            for width, height in ((1920, 1080), (1792, 1008), (1440, 900), (1280, 720), (1024, 768)):
                page.set_viewport_size({"width": width, "height": height})
                for name in names:
                    page.evaluate("(name) => switchPage(name, null)", name)
                    page.wait_for_function(
                        "(name) => document.getElementById('page-' + name)?.classList.contains('active')",
                        arg=name,
                    )
                    page.wait_for_timeout(200)
                    key = f"{name}-{width}"
                    tables = page.evaluate(measure)
                    components = page.evaluate(measure_components)
                    samples = [page.locator("body").evaluate(BUTTON_GAP_INVENTORY)]
                    for frame in list(page.frames):
                        if frame == page.main_frame or frame.is_detached():
                            continue
                        try:
                            owner = frame.frame_element()
                            if owner.is_visible() and frame.url.startswith(self.base_url):
                                tables.extend(frame.evaluate(measure))
                                components.extend(frame.evaluate(measure_components))
                                samples.append(frame.locator("body").evaluate(BUTTON_GAP_INVENTORY))
                        except Exception as exc:
                            if 'detached' in str(exc).lower() or 'destroyed' in str(exc).lower():
                                continue
                            raise
                    evidence[key] = tables
                    component_evidence[key] = components
                    button_evidence[key] = samples
                    for table in tables:
                        if (table["blankVisible"] or table["maxColumnDelta"] > (2 if name == "test" else 0)
                                or not table["headerTheme"]):
                            failures.append(f"{key}: {table}")
                        for column in table["columns"]:
                            if (column["label"] in {"操作", "动作", "Action", "Actions"}
                                    and column["align"] in {"right", "end"}):
                                failures.append(f"{key}: {table['name']} action header aligned {column['align']}")
                    target = os.getenv("GMS_UI_PREVIEW_DIR")
                    if target:
                        directory = Path(target)
                        directory.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(directory / f"table-inventory-{key}.png"))
            self.assertTrue(any(evidence.values()), "No rendered tables recorded")
            self.assertTrue(any(component_evidence.values()), "No rendered controls recorded")
            self.assertEqual(failures, [], "\n".join(failures))
        finally:
            target = os.getenv("GMS_UI_PREVIEW_DIR")
            if target:
                directory = Path(target)
                directory.mkdir(parents=True, exist_ok=True)
                (directory / "table-inventory.json").write_text(
                    json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
                (directory / "component-inventory.json").write_text(
                    json.dumps(component_evidence, ensure_ascii=False, indent=2), encoding="utf-8")
                (directory / "button-gap-active-workspaces.json").write_text(
                    json.dumps(button_evidence, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                summary = summarize_button_gaps(
                    (f"{key}:{index}", sample)
                    for key, samples in button_evidence.items() for index, sample in enumerate(samples)
                )
                (directory / "button-gap-active-workspaces-summary.json").write_text(
                    json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                coverage = {key: sorted({role for item in items for role in item.get("componentRoles", [])})
                            for key, items in component_evidence.items()}
                (directory / "component-role-coverage.json").write_text(
                    json.dumps(coverage, ensure_ascii=False, indent=2), encoding="utf-8")
            page.close()

    def test_navigation_scroll_gutter_only_occupies_width_on_overflow(self):
        page = self.new_page()
        try:
            page.set_content("""
                <div class="ui-sidebar-list" style="width:250px">
                    <div id="nested" class="ui-sidebar-body ui-workspace-scroll" style="height:100px">
                        <div style="height:24px">document</div>
                    </div>
                </div>
                <div id="page-report-analysis">
                    <div id="report-failure-list" class="ui-workspace-panel ui-sidebar-list ui-workspace-scroll"
                         style="width:250px;height:100px">
                        <div style="height:24px;flex:none">failure</div>
                    </div>
                </div>
                <div id="detail" class="ui-workspace-scroll" style="width:250px;height:100px"></div>
            """)
            for filename in ("common-components.css", "ui-foundations.css",
                             "report-workbench.css", "ui-sizing.css"):
                page.add_style_tag(content=(Path(__file__).resolve().parents[2] / "web/static/css" / filename).read_text(encoding="utf-8"))
            for selector in ("#nested", "#report-failure-list"):
                with self.subTest(selector=selector):
                    result = page.locator(selector).evaluate("""el => {
                        const css = getComputedStyle(el);
                        const gutter = () => el.offsetWidth - el.clientWidth
                            - parseFloat(css.borderLeftWidth) - parseFloat(css.borderRightWidth);
                        const before = {gutter: gutter(), overflow: el.scrollHeight > el.clientHeight};
                        const child = el.firstElementChild;
                        child.style.height = '400px';
                        el.scrollTop = 50;
                        const after = {overflow: el.scrollHeight > el.clientHeight, top: el.scrollTop};
                        child.style.height = '24px';
                        return {before, after, restored: gutter(), policy: css.scrollbarGutter,
                            left: css.paddingLeft, right: css.paddingRight};
                    }""")
                    self.assertEqual(result["policy"], "auto", result)
                    self.assertEqual((result["left"], result["right"]), ("4px", "4px"), result)
                    self.assertFalse(result["before"]["overflow"], result)
                    self.assertEqual(result["before"]["gutter"], 0, result)
                    self.assertTrue(result["after"]["overflow"], result)
                    self.assertGreater(result["after"]["top"], 0, result)
                    self.assertEqual(result["restored"], 0, result)
            # Stable gutters are explicit: an ordinary scroll owner stays auto
            # until it opts in with the shared stable role.
            detail = page.locator("#detail")
            self.assertEqual(detail.evaluate(
                "el => getComputedStyle(el).scrollbarGutter"), "auto")
            detail.evaluate("el => el.classList.add('ui-scroll--stable')")
            self.assertEqual(detail.evaluate(
                "el => getComputedStyle(el).scrollbarGutter"), "stable")
        finally:
            page.close()

    def test_shared_select_prefers_below_and_flips_at_viewport_bottom(self):
        """Measure real picker rows with the same available space as modal fields."""
        page = self.new_page()
        try:
            page.set_viewport_size({"width": 800, "height": 600})
            page.set_content("""
                <select id="picker" style="position:absolute;left:100px;top:340px;width:240px">
                    <option value="a">AOA profile A</option>
                    <option value="b">AOA profile B</option>
                    <option value="c">AOA profile C</option>
                </select>
            """)
            css = Path(__file__).resolve().parents[2] / "web/static/css"
            for filename in ("theme.css", "form-controls.css"):
                page.add_style_tag(content=(css / filename).read_text(encoding="utf-8"))
            control = page.locator("#picker")
            for top, direction in ((340, "below"), (550, "above")):
                with self.subTest(direction=direction):
                    control.evaluate("(el, top) => el.style.top = top + 'px'", top)
                    control.click()
                    page.wait_for_function("document.querySelector('#picker').matches(':open')")
                    metrics = control.evaluate("""el => {
                        const rect = el.getBoundingClientRect();
                        const first = el.options[0].getBoundingClientRect();
                        const last = el.options[el.options.length - 1].getBoundingClientRect();
                        return {top: rect.top, bottom: rect.bottom,
                                first: first.top, last: last.bottom, viewport: innerHeight};
                    }""")
                    if direction == "below":
                        self.assertGreaterEqual(metrics["first"], metrics["bottom"] - 1, metrics)
                    else:
                        self.assertLessEqual(metrics["last"], metrics["top"] + 1, metrics)
                    self.assertGreaterEqual(metrics["first"], 0, metrics)
                    self.assertLessEqual(metrics["last"], metrics["viewport"], metrics)
                    control.locator('option[value="b"]').click()
                    self.assertEqual(control.input_value(), "b")
        finally:
            page.close()
