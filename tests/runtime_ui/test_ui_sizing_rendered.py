"""Rendered geometry regression: preserve one-line controls."""

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from tests.runtime_ui.harness import RuntimeUiHarness


class UiSizingRenderedTests(RuntimeUiHarness):
    def test_shared_control_content_insets_in_chromium(self):
        """Exercise the shared styles for Shell, standalone and modal roles."""
        page = self.new_page()
        css = Path(__file__).resolve().parents[2] / "web/static/css"
        try:
            page.set_content("""
                <style>
                    * { box-sizing: border-box; margin: 0; padding: 0; }
                    input, select, button, textarea { font: 12px/1.4 sans-serif; }
                    [data-pair] { display: flex; align-items: center; gap: 8px; }
                    [data-pair] > :is(input,select) { width: 180px; flex: none; }
                </style>
                <div class="form-row" data-pair="normal">
                    <input class="entry-field" value="Android">
                    <select class="combo-box"><option>Android</option></select>
                </div>
                <div class="ui-form--dense">
                    <div class="form-row" data-pair="compact">
                        <input class="entry-field" value="Android">
                        <select class="combo-box"><option>Android</option></select>
                    </div>
                </div>
                <div class="ui-standalone-controls" data-pair="standalone">
                    <input value="Android"><select><option>Android</option></select>
                </div>
                <div class="ui-dashboard" data-pair="dashboard">
                    <input value="Android"><select><option>Android</option></select>
                </div>
                <div class="ui-data-table-controls" data-pair="data-table">
                    <input value="Android"><select><option>Android</option></select>
                </div>
                <div class="modal-form-row" data-pair="legacy-dialog">
                    <input type="text" value="Android"><select><option>Android</option></select>
                </div>
                <div class="tech-dialog" data-pair="dialog">
                    <input value="Android"><select><option>Android</option></select>
                </div>
                <div class="input-with-btn" id="compound">
                    <input class="entry-field" value="Android"><button class="btn-small">刷新</button>
                </div>
                <div class="tech-dialog tech-dialog--firmware"><div class="input-with-btn" id="dialog-compound">
                    <input class="entry-field" value="Android"><button class="btn-small">选择</button>
                </div></div>
                <div class="ui-standalone-controls">
                    <nav class="ui-pagination ui-pagination-footer" id="standalone-pager"><label>每页<select><option>25 条</option></select></label><button>下一页</button></nav>
                    <textarea id="multiline">Android</textarea>
                    <select id="multiple" multiple size="3"><option>A</option><option>B</option><option>C</option></select>
                    <select id="single-size" size="1"><option>A</option></select>
                    <input id="time" type="time" value="04:00">
                    <input id="number" type="number" value="12">
                </div>
            """)
            for filename in ("theme.css", "form-controls.css", "modal.css", "common-components.css", "ui-foundations.css",
                             "modal-tech-dialogs.css", "modal-tech-cases.css", "ui-sizing.css"):
                page.add_style_tag(content=(css / filename).read_text(encoding="utf-8"))
            result = page.evaluate("""() => {
                const measure = node => {
                    const css = getComputedStyle(node);
                    const rect = node.getBoundingClientRect();
                    return {start: parseFloat(css.paddingInlineStart),
                        top: parseFloat(css.paddingTop), bottom: parseFloat(css.paddingBottom),
                        height: rect.height, center: (rect.top + rect.bottom) / 2, appearance: css.appearance};
                };
                return {
                    pairs: [...document.querySelectorAll('[data-pair]')].map(row => ({
                        role: row.dataset.pair, input: measure(row.querySelector('input')),
                        select: measure(row.querySelector('select'))
                    })),
                    compound: [...document.querySelector('#compound').children].map(measure),
                    dialogCompound: [...document.querySelector('#dialog-compound').children].map(measure),
                    multiline: measure(document.querySelector('#multiline')),
                    multiple: measure(document.querySelector('#multiple')),
                    singleSize: measure(document.querySelector('#single-size')),
                    time: measure(document.querySelector('#time')),
                    number: measure(document.querySelector('#number')),
                    pager: [...document.querySelectorAll('#standalone-pager select,#standalone-pager button')].map(measure),
                };
            }""")
            for pair in result["pairs"]:
                with self.subTest(role=pair["role"]):
                    field, select = pair["input"], pair["select"]
                    self.assertEqual(field["start"], 4 if pair["role"] == "compact" else 8, pair)
                    self.assertEqual(select["start"] + (0 if select["appearance"] == "base-select" else 4), 4, pair)
                    self.assertEqual(field["top"], field["bottom"], pair)
                    self.assertEqual(select["top"], select["bottom"], pair)
                    self.assertEqual(field["height"], select["height"])
                    self.assertEqual(field["center"], select["center"])
            field, button = result["compound"]
            self.assertEqual(field["height"], 28)
            self.assertEqual(button["height"], 28)
            self.assertEqual(field["center"], button["center"])
            for node in result["dialogCompound"]:
                self.assertEqual(node["height"], 32)
            self.assertEqual(result["dialogCompound"][0]["center"], result["dialogCompound"][1]["center"])
            self.assertEqual(result["multiline"]["top"], 6)
            self.assertEqual(result["multiline"]["bottom"], 6)
            self.assertEqual(result["multiple"]["start"], 8)
            self.assertGreater(result["multiple"]["height"], 32)
            self.assertEqual(result["singleSize"]["start"], 4 if result["singleSize"]["appearance"] == "base-select" else 0)
            for control in result["pager"]:
                self.assertEqual(control["height"], 28, result["pager"])
                self.assertEqual(control["top"], 0)
                self.assertEqual(control["bottom"], 0)
            self.assertEqual(result["pager"][0]["center"], result["pager"][1]["center"])
            for key in ("time", "number"):
                self.assertEqual(result[key]["height"], 32)
                self.assertEqual(result[key]["start"], 8)
        finally:
            page.close()


    def test_select_picker_and_content_surface_insets(self):
        """Open a real customizable picker; check option geometry and shared surface padding."""
        page = self.new_page()
        css = Path(__file__).resolve().parents[2] / "web/static/css"
        try:
            page.set_content("""
                <div class="page-header-actions" style="justify-content:flex-end"><select id="reports-worker-filter" class="header-host-select entry-field">
                    <option value="a">ats-worker-controller-with-long-name</option><option value="b">ats-worker-118</option>
                </select></div>
                <div class="page-header-actions"><select id="suite-worker-select" class="header-host-select entry-field">
                    <option value="a">ats-worker-controller</option><option value="b">ats-worker-118</option>
                </select></div>
                <div class="page-header-actions"><select id="apk-task-history" class="entry-field" style="width:330px">
                    <option value="a">暂无历史任务</option><option value="b">APK task</option>
                </select></div>
                <div class="ui-form--dense"><div class="form-row"><select id="cluster-worker" class="combo-box" style="width:200px">
                    <option value="a">ats-worker-controller</option><option value="b">ats-worker-118</option>
                </select></div></div>
                <div class="ui-dashboard"><select id="dashboard-select">
                    <option value="a">Android</option><option value="b">Linux</option>
                </select></div>
                <div><select id="unclassed-select">
                    <option value="a">Android</option><option value="b">Linux</option>
                </select></div>
                <div class="log-text">system log</div>
                <pre class="ui-log-content">history</pre>
                <pre class="ui-file-preview">file</pre>
                <div class="ui-terminal-content">terminal mount</div>
            """)
            for filename in ("theme.css", "form-controls.css", "common.css", "common-components.css",
                             "ui-foundations.css", "ui-sizing.css"):
                page.add_style_tag(content=(css / filename).read_text(encoding="utf-8"))
            self.assertTrue(page.evaluate("CSS.supports('appearance', 'base-select') && CSS.supports('selector(::picker(select))')"))
            for selector in ("#cluster-worker", "#reports-worker-filter", "#suite-worker-select",
                             "#apk-task-history", "#dashboard-select", "#unclassed-select"):
                inset = 4
                control = page.locator(selector)
                control.click()
                page.wait_for_function("(selector) => document.querySelector(selector).matches(':open')", arg=selector)
                # Chromium animates the customizable picker open; measuring while
                # it runs yields fractional insets. Wait for the animation and for
                # two identical readings before asserting exact geometry.
                page.evaluate("""() => Promise.all(
                    document.getAnimations({subtree: true}).map(a => a.finished.catch(() => {})))""")
                page.wait_for_function(
                    """selector => {
                        const el = document.querySelector(selector);
                        const read = () => {
                            const c = getComputedStyle(el), box = el.getBoundingClientRect();
                            return [c.paddingInlineStart, box.width, box.height].join('|');
                        };
                        const first = read();
                        return new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(
                            () => resolve(read() === first))));
                    }""",
                    arg=selector,
                )
                metrics = control.evaluate("""el => {
                    const option = el.options[0], c = getComputedStyle(el), o = getComputedStyle(option);
                    const box = el.getBoundingClientRect(), row = option.getBoundingClientRect();
                    return {appearance: c.appearance, control: parseFloat(c.paddingInlineStart),
                            option: parseFloat(o.paddingInlineStart), rowHeight: row.height,
                            triggerWidth: box.width, pickerWidth: parseFloat(getComputedStyle(el, "::picker(select)").width),
                            startDelta: row.left + parseFloat(o.paddingLeft) -
                              (box.left + parseFloat(c.borderLeftWidth) + parseFloat(c.paddingLeft))};
                }""")
                self.assertEqual(metrics["appearance"], "base-select", metrics)
                self.assertEqual(metrics["control"], inset, metrics)
                self.assertEqual(metrics["option"], inset, metrics)
                self.assertGreaterEqual(metrics["rowHeight"], 28, metrics)
                self.assertAlmostEqual(metrics["startDelta"], 0, delta=1, msg=str(metrics))
                self.assertEqual(metrics["triggerWidth"], metrics["pickerWidth"], msg=str(metrics))
                if selector in ("#reports-worker-filter", "#suite-worker-select"):
                    self.assertEqual(metrics["triggerWidth"], 200, msg=str(metrics))
                if selector == "#suite-worker-select":
                    # The real controller label must fit in one 28px row, including the selection mark.
                    self.assertEqual(metrics["rowHeight"], 28, msg=str(metrics))
                target = os.getenv("GMS_UI_PREVIEW_DIR")
                if target:
                    Path(target).mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(Path(target) / f"select-picker-{selector[1:]}.png"))
                control.locator('option[value="b"]').click()
                self.assertEqual(control.input_value(), "b")
            for selector in (".log-text", ".ui-log-content", ".ui-file-preview", ".ui-terminal-content"):
                self.assertEqual(page.locator(selector).evaluate("el => getComputedStyle(el).padding"), "8px", selector)
        finally:
            page.close()



    def test_single_select_rendered_label_vertical_center(self):
        """Inspect Chromium's actual rendered UA text node, not just the control box."""
        page = self.new_page()
        css = Path(__file__).resolve().parents[2] / "web/static/css"
        session = None
        try:
            page.set_content("""
                <style>
                    * { box-sizing:border-box; margin:0; padding:0; }
                    body { font:12px/1.6 Arial,sans-serif; }
                    label { display:flex; align-items:center; gap:6px; }
                    select { font:12px/1.4 Arial,sans-serif; }
                    [data-center-sample] { width:200px; height:28px; border:1px solid #555; flex:none; }
                </style>
                <div class="page-header-actions"><label>Host<select id="center-header" class="header-host-select entry-field" data-center-sample><option>ats-worker-controller</option></select></label></div>
                <div class="ui-form--dense"><div class="form-row"><label>Host</label><select id="center-dense" class="combo-box" data-center-sample><option>ats-worker-controller</option></select></div></div>
                <div class="ui-standalone-controls"><label>Host<select id="center-standalone" data-center-sample><option>ats-worker-controller</option></select></label></div>
                <div class="ui-dashboard"><label>Host<select id="center-dashboard" data-center-sample><option>ats-worker-controller</option></select></label></div>
                <div class="tech-dialog"><label>Host<select id="center-dialog" data-center-sample><option>ats-worker-controller</option></select></label></div>
                <div><label>Host<select id="center-bare" data-center-sample><option>ats-worker-controller</option></select></label></div>
            """)
            for filename in ("theme.css", "form-controls.css", "common.css", "common-components.css",
                             "ui-foundations.css", "modal-tech-dialogs.css", "ui-sizing.css"):
                page.add_style_tag(content=(css / filename).read_text(encoding="utf-8"))
            page.evaluate("document.fonts.ready")
            session = page.context.new_cdp_session(page)
            session.send("DOM.enable")
            root = session.send("DOM.getDocument", {"depth": -1, "pierce": True})["root"]

            def walk(node):
                yield node
                for child in node.get("children", []) + node.get("shadowRoots", []):
                    yield from walk(child)

            def center_y(node):
                quad = session.send("DOM.getBoxModel", {"nodeId": node["nodeId"]})["model"]["border"]
                return (min(quad[1::2]) + max(quad[1::2])) / 2

            selects = [node for node in walk(root) if node["nodeName"] == "SELECT"]
            self.assertEqual(len(selects), 6)
            for node in selects:
                attrs = dict(zip(node["attributes"][::2], node["attributes"][1::2]))
                name = attrs["id"]
                with self.subTest(role=name):
                    self.assertEqual(page.locator("#" + name).evaluate("el => getComputedStyle(el).alignItems"), "center")
                    rendered = []
                    for shadow in node.get("shadowRoots", []):
                        for child in walk(shadow):
                            if child["nodeName"] == "#text" and child.get("nodeValue") == "ats-worker-controller":
                                try:
                                    rendered.append(center_y(child))
                                except Exception as exc:
                                    if "Could not compute box model" not in str(exc):
                                        raise
                    self.assertEqual(len(rendered), 1, name)
                    self.assertAlmostEqual(rendered[0], center_y(node), delta=1.5, msg=name)
            target = os.getenv("GMS_UI_PREVIEW_DIR")
            if target:
                Path(target).mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(Path(target) / "single-select-vertical-centering.png"))
        finally:
            if session is not None:
                session.detach()
            page.close()

    def test_redmine_short_filter_keeps_longest_label_on_one_row(self):
        page = self.new_page()
        css = Path(__file__).resolve().parents[2] / "web/static/css"
        feature_css = css.parents[2] / "features/redmine/ui/page.css"
        try:
            # Mirror the served Redmine document: the filter bar select takes its
            # text role from the redmine UI root, which the picker inherits.
            page.set_content("""
                <html lang="zh-CN" class="loading-orbit-page ui-dashboard" data-ui-type-root="redmine">
                <header class="ui-dashboard"><div class="filter-bar">
                    <select id="priorityFilter"><option>全部优先级</option><option>紧急</option></select>
                </div></header>
                </html>
            """)
            for filename in (css / "theme.css", feature_css, css / "form-controls.css", css / "ui-sizing.css"):
                page.add_style_tag(content=filename.read_text(encoding="utf-8"))
            # Typography is an entrypoint of @import chunks; an injected <style>
            # cannot resolve them, so add the token block and the chunks the
            # document actually loads.
            entrypoint = (css / "typography.css").read_text(encoding="utf-8")
            page.add_style_tag(content="\n".join(
                line for line in entrypoint.splitlines() if not line.startswith("@import")
            ))
            for chunk in sorted((css / "typography").glob("*.css")):
                page.add_style_tag(content=chunk.read_text(encoding="utf-8"))
            select = page.locator("#priorityFilter")
            self.assertEqual(select.bounding_box()["width"], 112)
            select.click()
            page.wait_for_function("document.getElementById('priorityFilter').matches(':open')")
            self.assertEqual(select.locator("option").first.bounding_box()["height"], 28)
        finally:
            page.close()

    def test_actual_shell_selects_use_test_workspace_leading_inset(self):
        """Check the four real Shell markup roles, including disabled/empty state."""
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width in (1920, 1792, 1440, 960, 390):
                page.set_viewport_size({"width": width, "height": 856})
                metrics = page.evaluate("""() => {
                    const ids = ['cluster-worker', 'reports-worker-filter', 'apk-task-history', 'suite-worker-select'];
                    return ids.map(id => {
                        const el = document.getElementById(id);
                        if (!el) throw Error('Missing select: ' + id);
                        const c = getComputedStyle(el);
                        return {id, appearance: c.appearance, align: c.alignItems, start: parseFloat(c.paddingInlineStart),
                                option: parseFloat(getComputedStyle(el.options[0]).paddingInlineStart)};
                    });
                }""")
                for item in metrics:
                    with self.subTest(width=width, select=item["id"]):
                        self.assertEqual(item["appearance"], "base-select", item)
                        self.assertEqual(item["align"], "center", item)
                        self.assertEqual(item["start"], 4, item)
                        self.assertEqual(item["option"], 4, item)
        finally:
            page.close()


    def test_compact_suite_list_uses_shared_two_line_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.set_viewport_size({"width": 1792, "height": 856})
            metrics = page.evaluate("""async () => {
                await document.fonts.ready;
                const root = document.getElementById('page-test-suites');
                const list = document.getElementById('suite-browser-list');
                const pages = [...document.querySelectorAll('.main-container > .page-content')];
                const active = pages.map(el => el.classList.contains('active'));
                const oldNodes = [...list.childNodes];
                const oldCache = _browserSuitesCache;
                try {
                    pages.forEach(el => el.classList.toggle('active', el === root));
                    _browserSuitesCache = Array.from({length:9}, (_,i) => ({
                        test_type: 'cts', version: '17_r' + i,
                        tools_path: '/home/hcq/GMS-Suite/android-cts-17_r' + i + '/android-cts/tools',
                        binary: 'cts-tradefed'
                    }));
                    renderTestSuiteBrowserList();
                    const rows = [...list.querySelectorAll('.ui-compact-list-item')];
                    const rect = el => el.getBoundingClientRect();
                    const style = el => getComputedStyle(el);
                    return {count: rows.length, inset: style(list).padding,
                        gap: style(list).gap, width: rect(list).width,
                        rows: rows.map((row,i) => ({
                            height: rect(row).height, padding: style(row).padding,
                            gap: i ? rect(row).top - rect(rows[i-1]).bottom : null,
                            text: [...row.querySelectorAll('.ui-compact-list-copy > *')].map(el => ({
                                height: rect(el).height, font: style(el).fontSize, nowrap: style(el).whiteSpace
                            }))
                        }))};
                } finally {
                    _browserSuitesCache = oldCache;
                    list.replaceChildren(...oldNodes);
                    pages.forEach((el,i) => el.classList.toggle('active',active[i]));
                }
            }""")
            self.assertEqual(metrics["count"], 9, metrics)
            self.assertEqual(metrics["inset"], "4px", metrics)
            self.assertEqual(metrics["gap"], "4px", metrics)
            for row in metrics["rows"]:
                self.assertEqual(row["height"], 44, msg=str(row))
                self.assertEqual(row["padding"], "4px 6px", row)
                if row["gap"] is not None:
                    self.assertEqual(row["gap"], 4)
                for line in row["text"]:
                    self.assertEqual(line["font"], "12px", row)
                    self.assertEqual(line["nowrap"], "nowrap", row)
                    self.assertEqual(line["height"], 16)
        finally:
            page.close()

    def test_all_shell_headers_reserve_control_height_without_frame_overlap(self):
        page = self.new_page()
        evidence = {}
        try:
            self.goto_shell(page)
            for width, height in ((1920, 1080), (1792, 856), (1440, 900),
                                  (960, 720), (680, 800), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                samples = page.evaluate("""async () => {
                    await document.fonts.ready;
                    const pages = [...document.querySelectorAll('.main-container > .page-content')];
                    const active = pages.map(node => node.classList.contains('active'));
                    const results = [];
                    try {
                        for (const root of pages) {
                            const header = root.querySelector(':scope > .page-header-row');
                            if (!header) continue;
                            pages.forEach(node => node.classList.toggle('active', node === root));
                            const actions = header.querySelector('.page-header-actions');
                            const rect = node => node.getBoundingClientRect();
                            const b = rect(header);
                            const title = rect(header.querySelector('.section-title'));
                            const frame = getComputedStyle(root, '::after');
                            const frameTop = rect(root).top + parseFloat(frame.top);
                            const controls = actions ? [...actions.querySelectorAll('button, select, label')]
                                .filter(node => rect(node).width > 0 && rect(node).height > 0) : [];
                            const a = actions && rect(actions);
                            results.push({
                                id: root.id, headerHeight: b.height,
                                expectedHeight: root.id === 'page-apk-analysis' && innerWidth <= 600 ? 56 : 28,
                                frameGap: frameTop - b.bottom,
                                titleInside: title.top >= b.top - .5 && title.bottom <= b.bottom + .5,
                                titleSeparated: !a || a.width === 0 || (a.top >= title.bottom - .5 ||
                                    a.left >= title.right - .5),
                                actionInside: !a || (a.top >= b.top - .5 && a.bottom <= b.bottom + .5
                                    && a.right <= b.right + .5),
                                controlsInside: controls.every(node => rect(node).top >= b.top - .5
                                    && rect(node).bottom <= b.bottom + .5),
                                frameOverlap: controls.some(node => rect(node).bottom > frameTop + .5),
                            });
                        }
                    } finally {
                        pages.forEach((node, index) => node.classList.toggle('active', active[index]));
                    }
                    return results;
                }""")
                evidence[str(width)] = samples
                self.assertGreaterEqual(len(samples), 21)
                for sample in samples:
                    with self.subTest(width=width, page=sample["id"]):
                        self.assertEqual(sample["headerHeight"], sample["expectedHeight"])
                        self.assertEqual(sample["frameGap"], 1)
                        self.assertTrue(sample["titleInside"], sample)
                        self.assertTrue(sample["titleSeparated"], sample)
                        self.assertTrue(sample["actionInside"], sample)
                        self.assertTrue(sample["controlsInside"], sample)
                        self.assertFalse(sample["frameOverlap"], sample)
            target = os.getenv("GMS_UI_PREVIEW_DIR")
            if target:
                out = Path(target)
                out.mkdir(parents=True, exist_ok=True)
                (out / "all-shell-header-geometry.json").write_text(
                    json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        finally:
            page.close()

    def test_sidebar_account_footer_uses_compact_shared_spacing(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width, height in ((1792, 856), (1440, 900), (960, 720), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                geometry = page.evaluate("""() => {
                    const panel = document.querySelector('.client-info-panel');
                    const sidebar = panel.closest('.sidebar');
                    const style = getComputedStyle(panel);
                    const rect = node => node.getBoundingClientRect();
                    const box = rect(panel);
                    const header = rect(panel.querySelector('.client-info-header'));
                    const identity = rect(panel.querySelector('.client-identity-line'));
                    const button = rect(panel.querySelector('.client-account-switch-trigger'));
                    const bell = rect(panel.querySelector('.notification-toggle'));
                    return {
                        top: parseFloat(style.paddingTop),
                        bottom: parseFloat(style.paddingBottom),
                        height: box.height,
                        gap: identity.height ? identity.top - header.bottom : 0,
                        bottomOffset: rect(sidebar).bottom - box.bottom,
                        bellWidth: bell.width,
                        bellHeight: bell.height,
                        controlsInside: button.width > 0 && button.left >= box.left - .5 &&
                            button.right <= bell.left + .5 && bell.right <= box.right + .5,
                        identityVisible: identity.height > 0,
                    };
                }""")
                with self.subTest(width=width):
                    self.assertEqual(geometry["top"], 8, geometry)
                    self.assertEqual(geometry["bottom"], 8, geometry)
                    self.assertEqual(geometry["bottomOffset"], 0)
                    self.assertEqual(geometry["bellWidth"], 24)
                    self.assertEqual(geometry["bellHeight"], 24)
                    self.assertTrue(geometry["controlsInside"], geometry)
                    self.assertEqual(geometry["identityVisible"], width > 600, geometry)
                    self.assertLessEqual(geometry["height"], 64 if width > 600 else 44, geometry)
                    if width > 600:
                        self.assertEqual(geometry["gap"], 2)
        finally:
            page.close()

    def test_sidebar_notification_badge_stays_inside_footer_at_all_counts(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof updateNotificationBadge === 'function'")
            for width, height in ((1920, 1080), (1792, 856), (1440, 900),
                                  (960, 720), (680, 800), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                samples = page.evaluate("""async () => {
                    await document.fonts.ready;
                    const badge = document.getElementById('notification-badge');
                    const bell = document.getElementById('notification-toggle');
                    const footer = bell.closest('.client-info-panel');
                    const sidebar = bell.closest('.sidebar');
                    const original = state.unreadNotifications;
                    const rect = node => node.getBoundingClientRect();
                    const contains = (outer, inner) => inner.left >= outer.left - .5 &&
                        inner.right <= outer.right + .5 && inner.top >= outer.top - .5 &&
                        inner.bottom <= outer.bottom + .5;
                    try {
                        return [0, 1, 9, 10, 99, 100, 999].map(count => {
                            state.unreadNotifications = count;
                            updateNotificationBadge();
                            const box = rect(badge);
                            const toggle = rect(bell);
                            return {
                                count, text: badge.textContent,
                                hidden: getComputedStyle(badge).display === 'none',
                                footerInside: contains(rect(footer), box),
                                sidebarInside: contains(rect(sidebar), box),
                                rightInside: box.right <= toggle.right + .5,
                                textFits: badge.scrollWidth <= badge.clientWidth + 1,
                                bellWidth: toggle.width, bellHeight: toggle.height,
                            };
                        });
                    } finally {
                        state.unreadNotifications = original;
                        updateNotificationBadge();
                    }
                }""")
                for sample in samples:
                    with self.subTest(width=width, count=sample["count"]):
                        self.assertEqual(sample["bellWidth"], 24)
                        self.assertEqual(sample["bellHeight"], 24)
                        self.assertEqual(sample["hidden"], sample["count"] == 0)
                        if sample["count"]:
                            self.assertEqual(sample["text"], "99+" if sample["count"] > 99 else str(sample["count"]))
                            self.assertTrue(sample["footerInside"], sample)
                            self.assertTrue(sample["sidebarInside"], sample)
                            self.assertTrue(sample["rightInside"], sample)
                            self.assertTrue(sample["textFits"], sample)
        finally:
            page.close()

    def test_sidebar_account_label_stays_on_one_line_for_each_role(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width, height in ((1920, 1080), (1792, 856), (1440, 900),
                                  (960, 720), (680, 800), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                samples = page.evaluate("""async () => {
                    await document.fonts.ready;
                    const label = document.getElementById('client-account-switch-label');
                    const header = label.closest('.client-info-header');
                    const bell = header.querySelector('.notification-toggle');
                    const originalUser = state.currentUser;
                    const originalText = label.textContent;
                    const originalAttributes = [...label.attributes].map(a => [a.name, a.value]);
                    const rect = node => node.getBoundingClientRect();
                    try {
                        return [
                            {role: 'admin', username: 'gms', expected: '👑 管理员'},
                            {role: 'user', username: 'hcq@172.16.14.66', expected: '👤 普通用户'},
                            {role: 'user', username: 'very-long-account-username@192.0.2.10',
                                expected: '👤 普通用户'},
                        ].map(user => {
                            state.currentUser = user;
                            updateLoginAccountDisplay();
                            return {
                                expected: user.expected,
                                username: user.username,
                                text: label.textContent,
                                title: label.title,
                                nowrap: getComputedStyle(label).whiteSpace === 'nowrap',
                                ellipsis: getComputedStyle(label).textOverflow === 'ellipsis',
                                fits: label.scrollWidth <= label.clientWidth + 1,
                                labelHeight: rect(label).height,
                                height: rect(header).height,
                                bellWidth: rect(bell).width,
                                bellHeight: rect(bell).height,
                                separated: rect(label).right <= rect(bell).left + .5,
                            };
                        });
                    } finally {
                        state.currentUser = originalUser;
                        label.textContent = originalText;
                        [...label.attributes].forEach(a => label.removeAttribute(a.name));
                        originalAttributes.forEach(([name, value]) => label.setAttribute(name, value));
                    }
                }""")
                for sample in samples:
                    with self.subTest(width=width, label=sample["expected"]):
                        self.assertEqual(sample["text"], sample["expected"], sample)
                        self.assertIn(sample["username"], sample["title"])
                        self.assertTrue(sample["nowrap"], sample)
                        self.assertTrue(sample["ellipsis"], sample)
                        self.assertLessEqual(sample["labelHeight"], 24.5, sample)
                        self.assertEqual(sample["height"], 24)
                        self.assertEqual(sample["bellWidth"], 24)
                        self.assertEqual(sample["bellHeight"], 24)
                        self.assertTrue(sample["separated"], sample)
                        if width > 600:
                            self.assertTrue(sample["fits"], sample)
        finally:
            page.close()

    def test_test_config_spacing_is_compact_on_desktop(self):
        """Keep the configuration rows aligned and leave more space for logs."""
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width, height in ((1280, 720), (1440, 900), (1792, 856), (1920, 1080)):
                page.set_viewport_size({"width": width, "height": height})
                page.evaluate("switchPage('test', null)")
                page.wait_for_function(
                    "document.getElementById('page-test').classList.contains('active')"
                )
                geometry = page.evaluate(
                    """() => {
                      const root = document.querySelector('#page-test');
                      const config = root.querySelector('.input-container');
                      const style = getComputedStyle(config);
                      const columns = [...config.querySelectorAll(
                        '.left-frame, .middle-frame, .right-frame')];
                      return {
                        top: parseFloat(style.paddingTop),
                        bottom: parseFloat(style.paddingBottom),
                        margin: parseFloat(style.marginBottom),
                        gaps: columns.map(col => parseFloat(getComputedStyle(col).rowGap)),
                        rows: columns.map(col => [...col.querySelectorAll('.form-row')]
                          .map(row => row.getBoundingClientRect().top)),
                        rowHeights: [...config.querySelectorAll('.form-row')]
                          .map(row => row.getBoundingClientRect().height),
                        controls: [...config.querySelectorAll('input,select,button')]
                          .map(el => ({
                            id: el.id || el.textContent.trim(),
                            height: el.getBoundingClientRect().height,
                            fontSize: parseFloat(getComputedStyle(el).fontSize),
                          })),
                        hosts: ['cluster-worker', 'device-host', 'local-server'].map(id => {
                          const control = document.getElementById(id);
                          const box = control.getBoundingClientRect();
                          const css = getComputedStyle(control);
                          return {id, left: box.left, right: box.right, height: box.height,
                            paddingStart: parseFloat(css.paddingInlineStart),
                            borderStart: parseFloat(css.borderInlineStartWidth),
                            appearance: css.appearance};
                        }),
                        panelHeight: config.getBoundingClientRect().height,
                        logHeight: root.querySelector('.log-frame').getBoundingClientRect().height,
                        logInsets: [...root.querySelectorAll('.log-text')].map(el => getComputedStyle(el).padding),
                      };
                    }"""
                )
                with self.subTest(width=width):
                    self.assertEqual(geometry["top"], 4, geometry)
                    self.assertEqual(geometry["bottom"], 4, geometry)
                    self.assertEqual(geometry["margin"], 6, geometry)
                    self.assertEqual(geometry["gaps"], [4, 4, 4], geometry)
                    self.assertEqual(geometry["rowHeights"], [28] * 9, geometry)
                    self.assertEqual(len(geometry["controls"]), 11, geometry)
                    for control in geometry["controls"]:
                        self.assertEqual(control["height"], 28, msg=str(control))
                        self.assertEqual(control["fontSize"], 12, control)
                    self.assertEqual(geometry["panelHeight"], 102, msg=str(geometry))
                    for column in geometry["rows"]:
                        self.assertEqual(len(column), 3, geometry)
                        for actual, expected in zip(column, geometry["rows"][0]):
                            self.assertAlmostEqual(actual, expected, delta=1, msg=str(geometry))
                    worker, device, local = geometry["hosts"]
                    for host in (device, local):
                        for key in ("left", "right", "height", "borderStart"):
                            self.assertAlmostEqual(worker[key], host[key], delta=.5, msg=str(geometry))
                        # Legacy native select has an intrinsic label inset; base-select does not.
                        self.assertEqual(worker["paddingStart"] + (0 if worker["appearance"] == "base-select" else 4), host["paddingStart"], geometry)
                    self.assertNotEqual(worker["appearance"], "none", geometry)
                    self.assertGreater(geometry["logHeight"], 0, geometry)
                    self.assertEqual(geometry["logInsets"], ["8px", "8px"], geometry)
        finally:
            page.close()

    def test_suite_and_analysis_page_frames_follow_header_geometry(self):
        """Three workspace frames start directly below the actual title row."""
        page = self.new_page()
        evidence = {}
        try:
            self.goto_shell(page)
            for width, height in ((1440, 900), (680, 800), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                snapshots = {}
                for name, first_selector in (
                    ("test-suites", ".suite-download-section"),
                    ("report-analysis", ".report-workbench-upload"),
                    ("apk-analysis", ".apk-intake-row"),
                ):
                    page.evaluate("(name) => switchPage(name, null)", name)
                    geometry = page.evaluate(
                        """({name, firstSelector}) => {
                          const root = document.getElementById('page-' + name);
                          const header = root.querySelector('.page-header-row');
                          const first = root.querySelector(firstSelector);
                          const frame = getComputedStyle(root, '::after');
                          const emptyUpload = root.querySelector(
                            '#report-upload-zone.upload-empty, #apk-upload-zone.upload-empty');
                          const uploadBorder = emptyUpload && getComputedStyle(emptyUpload);
                          if (!header || !first) throw Error('Missing workspace header/content');
                          return {
                            frameContent: frame.content,
                            frameDisplay: frame.display,
                            emptyUpload: Boolean(emptyUpload),
                            uploadBorderStyle: uploadBorder?.borderTopStyle,
                            uploadBorderWidth: uploadBorder && parseFloat(uploadBorder.borderTopWidth),
                            frameTop: parseFloat(frame.top),
                            headerHeight: header.getBoundingClientRect().height,
                            pagePaddingTop: parseFloat(getComputedStyle(root).paddingTop),
                            contentGap: first.getBoundingClientRect().top -
                              header.getBoundingClientRect().bottom,
                          };
                        }""",
                        {"name": name, "firstSelector": first_selector},
                    )
                    snapshots[name] = geometry
                    target = os.getenv("GMS_UI_PREVIEW_DIR")
                    if target and width in (1440, 390):
                        out = Path(target)
                        out.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(out / f"frame-{name}-{width}.png"))
                    with self.subTest(width=width, page=name):
                        self.assertNotEqual(geometry["frameContent"], "none", geometry)
                        if name == "test-suites":
                            self.assertNotEqual(geometry["frameDisplay"], "none", geometry)
                        elif geometry["emptyUpload"]:
                            # Empty analysis pages draw the same solid 1px border
                            # as the shell's other page frames, without a second outline.
                            self.assertEqual(geometry["frameDisplay"], "none", geometry)
                            self.assertEqual(geometry["uploadBorderStyle"], "solid", geometry)
                            self.assertEqual(
                                geometry["uploadBorderWidth"], 1, msg=str(geometry),
                            )
                        self.assertEqual(
                            geometry["frameTop"],
                            geometry["pagePaddingTop"] + geometry["headerHeight"] + 1,
                            msg=str(geometry),
                        )
                        expected_gap = 1
                        self.assertEqual(
                            geometry["contentGap"], expected_gap, msg=str(geometry),
                        )
                evidence[str(width)] = snapshots
            target = os.getenv("GMS_UI_PREVIEW_DIR")
            if target:
                out = Path(target)
                out.mkdir(parents=True, exist_ok=True)
                (out / "computed-workspace-frame-geometry.json").write_text(
                    json.dumps(evidence, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
        finally:
            page.close()

    def test_utility_cards_and_footer_match_8px_outer_frame_inset(self):
        """Tools and Websites: first category card and footer stay 8px inside the frame."""
        page = self.new_page()
        evidence = {}
        try:
            self.goto_shell(page)
            for width, height in ((1440, 900), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                for name in ("tools", "websites"):
                    with self.subTest(width=width, page=name):
                        page.evaluate("(name) => switchPage(name, null)", name)
                        page.wait_for_function(
                            f"document.getElementById('page-{name}').classList.contains('active')"
                        )
                        geometry = page.evaluate(
                            """(name) => {
                              const root = document.getElementById('page-' + name);
                              const header = root.querySelector('.page-header-row');
                              const host = root.querySelector('.tools-container');
                              const grid = root.querySelector('.tools-grid-frame');
                              const footerButton = root.querySelector('.tools-add-category');
                              if (!header || !host || !grid || !footerButton) {
                                throw Error('Missing shared utilities page structure');
                              }
                              // Selectors survive initToolsPageBody(), which deletes data-* attrs.
                              // Render many real category-section elements to exercise the
                              // same overflow and scrollbar geometry as populated pages.
                              const category = document.createElement('section');
                              category.className = 'category-section';
                              category.textContent = 'geometry fixture';
                              grid.replaceChildren(category,
                                ...Array.from({length: 36}, () => category.cloneNode(true)));
                              const scroll = root.querySelector('.tools-scroll');
                              scroll.scrollTop = 0;
                              const scrollbarWidth = scroll.offsetWidth - scroll.clientWidth;
                              const frame = getComputedStyle(root, '::after');
                              const rootRect = root.getBoundingClientRect();
                              const cardRect = category.getBoundingClientRect();
                              const footerRect = footerButton.getBoundingClientRect();
                              const outer = {
                                top: rootRect.top + parseFloat(frame.top),
                                left: rootRect.left + parseFloat(frame.left),
                                right: rootRect.right - parseFloat(frame.right),
                                bottom: rootRect.bottom - parseFloat(frame.bottom),
                              };
                              return {
                                top: cardRect.top - outer.top,
                                left: cardRect.left - outer.left,
                                right: outer.right - cardRect.right - scrollbarWidth,
                                renderedRight: outer.right - cardRect.right,
                                scrollbarWidth,
                                scrollable: scroll.scrollHeight > scroll.clientHeight,
                                footerBottom: outer.bottom - footerRect.bottom,
                                headerMarginBottom: parseFloat(getComputedStyle(header).marginBottom),
                                hostPadding: getComputedStyle(host).padding,
                                gridPadding: getComputedStyle(grid).padding,
                                frameBorderWidth: parseFloat(frame.borderTopWidth),
                                overflowX: root.scrollWidth - root.clientWidth,
                              };
                            }""",
                            name,
                        )
                        evidence[f"{name}-{width}"] = geometry
                        for side in ("top", "left", "right", "footerBottom"):
                            self.assertEqual(geometry[side], 8, msg=str(geometry))
                        self.assertTrue(geometry["scrollable"], msg=str(geometry))
                        self.assertEqual(
                            geometry["renderedRight"] - geometry["scrollbarWidth"],
                            8, msg=str(geometry),
                        )
                        self.assertEqual(geometry["headerMarginBottom"], 1)
                        self.assertEqual(geometry["hostPadding"], "8px")
                        self.assertEqual(geometry["gridPadding"], "0px")
                        self.assertEqual(geometry["frameBorderWidth"], 1)
                        self.assertLessEqual(geometry["overflowX"], 1)
                target = os.getenv("GMS_UI_PREVIEW_DIR")
                if target:
                    output = Path(target)
                    output.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(output / f"utility-insets-{width}.png"))
            target = os.getenv("GMS_UI_PREVIEW_DIR")
            if target:
                (Path(target) / "computed-utility-insets.json").write_text(
                    json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
                )
        finally:
            page.close()

    def test_shared_workspace_toolbars_and_document_details(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("async () => { switchPage('notes', null); await initNotesPage(); }")
            page.locator('#page-notes [data-kb-view="personal"]').click()
            imported = page.request.post(self.base_url + "/api/knowledge/upload", multipart={
                "file": {"name": "geometry.md", "mimeType": "text/markdown",
                         "buffer": b"# Geometry\n\nToolbar document"},
            })
            self.assertTrue(imported.ok, imported.text())
            doc = imported.json()["data"]
            page.evaluate("async doc => { await kbSelectSpace(doc.space_id); await kbOpenDoc(doc.doc_id); }", doc)
            page.locator('[data-kb-more-trigger]').wait_for(state="visible")
            for width in (1920, 1792, 1440):
                page.set_viewport_size({"width": width, "height": 856})
                for expanded in (False, True):
                    with self.subTest(width=width, expanded=expanded):
                        geometry = page.evaluate("""async expanded => {
                            await document.fonts.ready;
                            const details = document.getElementById('kb-side-info');
                            const toggle = document.querySelector('[data-kb-info-toggle]');
                            const more = document.querySelector('[data-kb-more-menu]');
                            if (details.hidden === expanded) {
                                more.querySelector('[data-kb-more-trigger]').click();
                                toggle.click();
                            }
                            // Force real overflow even on the widest viewport;
                            // a short fixture can legitimately fit without scrolling.
                            details.querySelector('[data-kb-doc-info]').textContent = expanded ? '关联与附件详情 '.repeat(400) : '';
                            const bars = [...document.querySelectorAll('#page-notes .kb-directory-heading, #page-notes .kb-editor-toolbar')];
                            const controls = bars.flatMap(bar => [...bar.querySelectorAll('button, a.ui-workspace-control, summary.ui-more-trigger')]
                                .filter(control => control.getClientRects().length).map(control => {
                                    const rect = control.getBoundingClientRect(), parent = bar.getBoundingClientRect();
                                    return {height: rect.height, contained: rect.left >= parent.left - 1 &&
                                        rect.right <= parent.right + 1 && rect.top >= parent.top - 1 && rect.bottom <= parent.bottom + 1};
                                }));
                            const panel = details.closest('.ui-workspace-panel').getBoundingClientRect();
                            return {
                                toolbarHeights: bars.map(bar => bar.getBoundingClientRect().height),
                                footers: document.querySelectorAll('#page-notes .kb-layout .ui-workspace-footer').length,
                                menuClosed: !more.open,
                                controls,
                                detailsVisible: details.getBoundingClientRect().height > 0,
                                detailsBottom: details.getBoundingClientRect().bottom,
                                previewTop: document.getElementById('kb-doc-preview').getBoundingClientRect().top,
                                panelBottom: panel.bottom,
                                overflow: details.scrollHeight > details.clientHeight,
                            };
                        }""", expanded)
                        self.assertEqual(geometry["footers"], 0, geometry)
                        self.assertTrue(geometry["menuClosed"], geometry)
                        self.assertEqual(len(geometry["toolbarHeights"]), 2, geometry)
                        self.assertEqual(geometry["toolbarHeights"][0], 36)
                        self.assertEqual(geometry["toolbarHeights"][1], 36)
                        self.assertTrue(geometry["controls"], geometry)
                        for control in geometry["controls"]:
                            self.assertEqual(control["height"], 28)
                            self.assertTrue(control["contained"], geometry)
                        self.assertEqual(geometry["detailsVisible"], expanded, geometry)
                        if expanded:
                            self.assertLessEqual(geometry["detailsBottom"], geometry["panelBottom"] + 1)
                            self.assertTrue(geometry["overflow"], geometry)
                            self.assertLessEqual(geometry["detailsBottom"], geometry["previewTop"] + 1)
            page.evaluate("switchPage('test-suites', null)")
            footer = page.locator('#page-test-suites .suite-sidebar-footer.ui-workspace-footer')
            footer.wait_for(state="visible")
            self.assertEqual(footer.bounding_box()["height"], 36)
        finally:
            page.close()


    def test_three_sidebar_templates_share_header_search_and_content_insets(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width in (1792, 1440, 960):
                page.set_viewport_size({"width": width, "height": 856})
                result = page.evaluate("""() => {
                    const pages = [...document.querySelectorAll('.main-container > .page-content')];
                    const active = pages.map(el => el.classList.contains('active'));
                    const result = {};
                    try {
                        for (const name of ['test-suites', 'agent', 'notes']) {
                            const root = document.getElementById('page-' + name);
                            pages.forEach(el => el.classList.toggle('active', el === root));
                            const panel = root.querySelector('.ui-sidebar-list');
                            const heading = panel.querySelector('.ui-sidebar-heading');
                            const search = panel.querySelector('.ui-sidebar-search');
                            const body = panel.querySelector('.ui-sidebar-body');
                            const box = el => el.getBoundingClientRect();
                            const css = el => getComputedStyle(el);
                            const input = search.querySelector('input');
                            result[name] = { heading: box(heading).height, search: box(search).height,
                                input: box(input).height, inset: css(search).paddingInlineStart,
                                searchOffset: box(search).top - box(panel).top,
                                inputOffset: box(input).top - box(panel).top,
                                bodyAfterSearch: box(body).top >= box(search).bottom - 1,
                                searchImmediatelyAfterHeading: heading.nextElementSibling === search,
                                bodyInset: css(body).paddingInlineStart,
                                background: css(heading).backgroundColor,
                                headingBorder: css(heading).borderBottomWidth,
                                searchBorder: css(search).borderBottomWidth,
                                bodyOverflow: css(body).overflowY,
                                panelWidth: box(panel).width,
                                inputFits: box(input).right <= box(panel).right + 1 };
                        }
                    } finally {
                        pages.forEach((el, i) => el.classList.toggle('active', active[i]));
                    }
                    return result;
                }""")
                for name, item in result.items():
                    with self.subTest(width=width, page=name):
                        self.assertEqual(item["heading"], 36, msg=str(item))
                        self.assertEqual(item["search"], 36, msg=str(item))
                        self.assertEqual(item["input"], 28, msg=str(item))
                        self.assertEqual(item["inset"], "4px", item)
                        self.assertEqual(item["bodyInset"], "4px", item)
                        self.assertEqual(item["bodyOverflow"], "auto", item)
                        self.assertTrue(item["inputFits"], item)
                        self.assertTrue(item["searchImmediatelyAfterHeading"], item)
                        self.assertTrue(item["bodyAfterSearch"], item)
                        self.assertEqual(item["searchOffset"], result["test-suites"]["searchOffset"], msg=str(item))
                        self.assertEqual(item["inputOffset"], result["test-suites"]["inputOffset"], msg=str(item))
                        self.assertEqual(item["background"], result["test-suites"]["background"], item)
                        self.assertEqual(item["headingBorder"], result["test-suites"]["headingBorder"], item)
                        self.assertEqual(item["searchBorder"], result["test-suites"]["searchBorder"], item)
        finally:
            page.close()

    def test_knowledge_two_panes_and_long_directory_names(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('notes', null)")
            page.locator('#page-notes [data-kb-view="personal"]').click()
            root = page.locator("#page-notes .kb-layout")
            self.assertEqual(root.locator(":scope > .ui-workspace-panel").count(), 2)
            page.route("**/api/knowledge/tree?*", lambda route: route.fulfill(json={
                "success": True, "data": {"nodes": [{"node_id": "node-long", "doc_id": "doc-long",
                    "type": "doc", "title": "Rockchip Android VBA " + "区域化配置使用说明" * 8}]},
            }))
            page.evaluate("kbLoadTree()")
            node = page.locator("#kb-tree .kb-nav-node")
            node.wait_for(state="visible")
            geometry = node.evaluate("""node => {
                const label = node.querySelector('.kb-nav-label');
                const box = node.getBoundingClientRect();
                const tree = node.closest('#kb-tree');
                return {overflow: label.scrollWidth > label.clientWidth,
                        height: box.height, shared: node.classList.contains("ui-sidebar-entry"),
                        paddingStart: getComputedStyle(node).paddingInlineStart,
                        paddingEnd: getComputedStyle(node).paddingInlineEnd,
                        ellipsis: getComputedStyle(label).textOverflow,
                        contained: box.right <= tree.getBoundingClientRect().right,
                        horizontal: tree.scrollWidth - tree.clientWidth};
            }""")
            self.assertTrue(geometry["overflow"], geometry)
            self.assertTrue(geometry["shared"], geometry)
            self.assertEqual(geometry["height"], 28)
            self.assertEqual(geometry["paddingStart"], "6px", geometry)
            self.assertEqual(geometry["paddingEnd"], "6px", geometry)
            self.assertEqual(geometry["ellipsis"], "ellipsis")
            self.assertTrue(geometry["contained"], geometry)
            self.assertLessEqual(geometry["horizontal"], 1, geometry)
            page.route("**/api/knowledge/search?*", lambda route: route.fulfill(json={
                "success": True, "data": {"items": [{"doc_id": "doc-long", "title": "VBA 文档"}]},
            }))
            search = page.locator("#kb-search-input")
            self.assertEqual(page.locator('#page-notes .ui-sidebar-search button').count(), 0)
            search.fill("VBA")
            page.locator("#kb-doc-list .kb-nav-node").wait_for(state="visible")
            self.assertFalse(page.locator("#kb-tree").is_visible())
            search.fill("")
            page.locator("#kb-tree").wait_for(state="visible")
            self.assertFalse(page.locator("#kb-doc-list").is_visible())
        finally:
            page.close()

    def test_shared_workspace_sidebar_widths(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.set_viewport_size({"width": 1792, "height": 960})

            def columns(name, selector):
                page.evaluate("(name) => switchPage(name, null)", name)
                grid = page.locator(selector).first
                grid.wait_for(state="visible")
                return grid.evaluate(r"""el => getComputedStyle(el).gridTemplateColumns
                    .split(/\s+/).map(parseFloat)""")

            for name, selector in (
                ("agent", "#page-agent .agent-layout"),
                ("notes", "#page-notes .kb-layout"),
                ("test-suites", "#page-test-suites .suite-browser-layout"),
            ):
                if name == "notes":
                    page.evaluate("switchPage('notes', null)")
                    page.locator('#page-notes [data-kb-view="personal"]').click()
                self.assertEqual(columns(name, selector)[0], 250)

            for width, expected in ((1792, 350), (1280, 310), (1100, None)):
                page.set_viewport_size({"width": width, "height": 960})
                api = columns("api-docs", "#page-api-docs .api-body-grid")
                audit = columns("security-audit", "#page-security-audit .audit-content-grid:visible")
                if expected is None:
                    self.assertEqual(len(api), 1)
                    self.assertEqual(len(audit), 1)
                else:
                    self.assertEqual(len(api), 2)
                    self.assertEqual(len(audit), 2)
                    self.assertAlmostEqual(api[-1], expected, delta=1)
                    self.assertAlmostEqual(audit[-1], expected, delta=1)
        finally:
            page.close()

    def test_redmine_sidebar_templates_and_temporary_splitter(self):
        page = self.new_page()
        try:
            page.set_viewport_size({"width": 1440, "height": 900})
            page.route("**/api/redmine-agent/**", lambda route: route.fulfill(
                status=200, content_type="application/json", body='{"success":true,"data":{}}',
            ))
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            for tab in ("cases", "runs"):
                page.evaluate("(tab) => switchTab(tab)", tab)
                grid = page.locator(f"#tab-{tab} .ui-workspace-grid--navigation")
                sidebar = grid.locator(":scope > .ui-sidebar-list")
                heading = sidebar.locator(".ui-sidebar-heading")
                handle = grid.locator(":scope > .ui-workspace-resizer")
                handle.wait_for(state="visible")
                self.assertEqual(sidebar.bounding_box()["width"], 250)
                self.assertEqual(heading.bounding_box()["height"], 36)
                self.assertEqual(sidebar.locator(".ui-sidebar-body").evaluate(
                    "el => getComputedStyle(el).paddingInlineStart"), "4px")
                if tab == "cases":
                    search = sidebar.locator("#caseSearchInput")
                    self.assertEqual(search.bounding_box()["height"], 28)
                    self.assertEqual(sidebar.locator(".ui-sidebar-search button").count(), 0)
                    search.fill("CtsWifi")
                    with page.expect_response(lambda response: "/api/redmine-agent/" in response.url
                                              and "search=CtsWifi" in response.url):
                        search.press("Enter")
                    search.fill("")
                    with page.expect_response(lambda response: "/api/redmine-agent/" in response.url
                                              and "search=" in response.url):
                        search.press("Enter")
                    self.assertTrue(sidebar.locator(".ui-segmented").is_visible())
                    page.evaluate("""() => renderFactsList([{
                        issue_id: 123, subject: 'Long case title '.repeat(30),
                        error_signature: 'signature '.repeat(30), confidence: 0.9,
                        problem_summary: 'summary'
                    }], 1)""")
                    entry = sidebar.locator(".ui-compact-list-item").first
                    self.assertTrue(entry.is_visible())
                    geometry = entry.evaluate("""el => {
                        const title = el.querySelector('.case-title');
                        const body = el.closest('.ui-sidebar-body');
                        return { contained: el.getBoundingClientRect().right <= body.getBoundingClientRect().right,
                            ellipsis: getComputedStyle(title).textOverflow,
                            overflow: title.scrollWidth > title.clientWidth };
                    }""")
                    self.assertTrue(geometry["contained"], geometry)
                    self.assertTrue(geometry["overflow"], geometry)
                    self.assertEqual(geometry["ellipsis"], "ellipsis")
                    page.evaluate("selectCaseEntry('showCaseFact', 123)")
                    self.assertTrue(entry.evaluate("el => el.classList.contains('active')"))
                box = handle.bounding_box()
                page.mouse.move(box["x"] + box["width"] / 2, box["y"] + 80)
                page.mouse.down()
                page.mouse.move(box["x"] + box["width"] / 2 + 120, box["y"] + 80, steps=8)
                page.mouse.up()
                self.assertAlmostEqual(sidebar.bounding_box()["width"], 370, delta=2)
                handle.dblclick(position={"x": 4, "y": 80})
                self.assertEqual(sidebar.bounding_box()["width"], 250)
                handle.focus()
                handle.press("ArrowRight")
                self.assertEqual(sidebar.bounding_box()["width"], 266)
            page.reload(wait_until="domcontentloaded")
            for tab in ("cases", "runs"):
                page.evaluate("(tab) => switchTab(tab)", tab)
                self.assertEqual(page.locator(f"#tab-{tab} .ui-sidebar-list").bounding_box()["width"], 250)
            page.set_viewport_size({"width": 800, "height": 900})
            self.assertFalse(page.locator("#tab-runs .ui-workspace-resizer").is_visible())
        finally:
            page.close()

    def test_redmine_daily_brief_uses_regular_form_control_height(self):
        page = self.new_page()
        try:
            page.set_viewport_size({"width": 1440, "height": 900})
            page.route("**/api/redmine-agent/**", lambda route: route.fulfill(
                status=200, content_type="application/json", body='{"success":true,"data":{}}',
            ))
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.evaluate("switchTab('daily-brief')")
            for selector in ("#singleIssueAnalysisId", "#singleIssueAnalysisMode",
                             "#singleIssueAnalysisDevice [data-device-toggle]",
                             "#singleIssueAnalysisStart"):
                control = page.locator(selector)
                control.wait_for(state="visible")
                with self.subTest(selector=selector):
                    self.assertEqual(control.bounding_box()["height"], 32)
        finally:
            page.close()

    def test_daily_brief_compact_kpi_and_status_geometry(self):
        page = self.new_page()
        try:
            page.set_viewport_size({"width": 1440, "height": 900})
            page.route("**/api/redmine-agent/**", lambda route: route.fulfill(
                status=200, content_type="application/json", body='{"success":true,"data":{}}',
            ))
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.evaluate("switchTab('daily-brief')")
            geometry = page.evaluate(
                """() => {
                    const root = document.getElementById('dailyBriefCard');
                    root.innerHTML = renderDailyBriefInner({
                        run: {status: 'completed', issue_count: 12},
                        issues: []
                    });
                    const grid = root.querySelector('.ui-kpi-grid');
                    const cards = [...grid.querySelectorAll('.ui-kpi-card--compact')];
                    const badge = document.querySelector('.daily-brief-status.ui-status.is-success');
                    return {
                        gap: parseFloat(getComputedStyle(grid).columnGap),
                        cards: cards.map(el => ({
                            height: el.getBoundingClientRect().height,
                            radius: parseFloat(getComputedStyle(el).borderTopLeftRadius)
                        })),
                        badge: badge ? badge.textContent : null
                    };
                }"""
            )
            self.assertEqual(geometry["badge"], "完成")
            self.assertEqual(geometry["gap"], 8)
            self.assertEqual(len(geometry["cards"]), 6)
            for card in geometry["cards"]:
                self.assertEqual(card["height"], 70, msg=str(geometry))
                self.assertEqual(card["radius"], 6)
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
                                const border = getComputedStyle(th.closest('table').querySelector('tbody td') || th);
                                const r = th.getBoundingClientRect();
                                return {table: table.className, border: css.borderBottomWidth,
                                    shadow: css.boxShadow, height: r.height, bodyTop: border.borderTopWidth,
                                    color: getComputedStyle(document.documentElement).getPropertyValue('--border-color').trim()};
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
                        const controls = [...row.querySelectorAll('select, button, .host-pane-status')]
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
                        if name in ("desktop", "terminal"):
                            self.assertTrue(box["controls"], boxes)
                            for control in box["controls"]:
                                self.assertEqual(control, {"height": 28, "top": 4, "bottom": 4}, boxes)
        finally:
            page.close()

    def test_full_height_workspaces_have_one_top_boundary(self):
        """Full-height workspaces and their first panes meet the shell frame without a second seam."""
        page = self.new_page()
        names = (
            "devices-console", "reports", "architecture", "automation",
            "cluster", "redmine-agent", "gerrit-dashboard",
            "desktop", "terminal",
        )
        try:
            self.goto_shell(page)
            for width, height in ((1440, 900), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                for name in names:
                    with self.subTest(width=width, page=name):
                        page.evaluate("(name) => switchPage(name, null)", name)
                        page.wait_for_function(
                            f"document.querySelector('#page-{name}').classList.contains('active')"
                        )
                        geometry = page.evaluate(
                            """(name) => {
                              const root = document.getElementById('page-' + name);
                              const header = root.querySelector('.page-header-row');
                              const inner = root.querySelector(
                                '.embedded-frame-shell, .list-table-wrap, .host-workspace-grid');
                              if (!header || !inner) throw Error('Missing shared page surface');
                              const frame = getComputedStyle(root, '::after');
                              const pane = inner.matches('.host-workspace-grid')
                                ? inner.querySelector('.host-workspace-pane') : null;
                              return {
                                outerTop: root.getBoundingClientRect().top + parseFloat(frame.top),
                                contentTop: inner.getBoundingClientRect().top,
                                paneTop: pane ? pane.getBoundingClientRect().top : null,
                                gridPaddingTop: inner.matches('.host-workspace-grid')
                                  ? parseFloat(getComputedStyle(inner).paddingTop) : null,
                                headerMarginBottom: parseFloat(getComputedStyle(header).marginBottom),
                                outerBorderStyle: frame.borderTopStyle,
                                outerBorderWidth: parseFloat(frame.borderTopWidth),
                                innerBorderWidth: parseFloat(getComputedStyle(inner).borderTopWidth),
                                pageEdge: parseFloat(getComputedStyle(root).paddingTop),
                              };
                            }""",
                            name,
                        )
                        self.assertEqual(
                            geometry["outerTop"], geometry["contentTop"], msg=str(geometry),
                        )
                        self.assertEqual(
                            geometry["headerMarginBottom"], 1, msg=str(geometry),
                        )
                        self.assertEqual(geometry["outerBorderStyle"], "solid")
                        self.assertEqual(geometry["outerBorderWidth"], 1)
                        self.assertEqual(geometry["innerBorderWidth"], 0)
                        self.assertEqual(geometry["pageEdge"], 8)
                        if name in ("desktop", "terminal"):
                            self.assertEqual(
                                geometry["gridPaddingTop"], 0,
                                msg=str(geometry),
                            )
                            if geometry["paneTop"] is not None:
                                self.assertEqual(
                                    geometry["outerTop"], geometry["paneTop"], msg=str(geometry),
                                )
        finally:
            page.close()

    def test_embedded_dashboard_stat_geometry_matches_across_modules(self):
        """Measure the actual KPI cards and their next content block."""
        fixtures = {
            "/api/redmine-agent/config/stats": {
                "stale_days": 3,
                "dashboard": {"project_profiles": [{"id": "ui-project", "name": "UI Project"}]},
            },
            "/api/redmine-agent/statistics/workload": {"configured": True, "open_count": 8},
            "/api/redmine-agent/statistics/department-overdue": {"configured": True, "summary": {"open_count": 9}},
            "/api/redmine-agent/statistics/project": {"summary": {"issue_count": 10}},
            "/api/gerrit-dashboard/config": {"default_owner": "ui@example.test"},
            "/api/gerrit-dashboard/statistics/personal": {"summary": {"total_count": 8}},
            "/api/gerrit-dashboard/statistics/department": {"summary": {"total_count": 10}},
            "/api/gerrit-dashboard/review-queue": {"count": 1},
        }
        views = (
            ("cluster", "dashboard", "#dashboard-stats", ".dash-row-top"),
            ("redmine-agent", "stats", "#statsContent .stats-grid", ".trend-grid"),
            ("redmine-agent", "department", "#departmentContent .stats-grid", ".trend-grid"),
            ("redmine-agent", "project", "#projectContent .stats-grid", ".dept-table-wrap"),
            ("gerrit-dashboard", "personal", "#personalContent .stats-grid", ".trend-grid"),
            ("gerrit-dashboard", "department", "#departmentContent .stats-grid", ".trend-grid"),
        )
        page = self.new_page()
        evidence = {}

        def reply(route):
            data = fixtures.get(urlsplit(route.request.url).path, {})
            route.fulfill(json={"success": True, "data": data})

        try:
            page.route("**/api/redmine-agent/**", reply)
            page.route("**/api/gerrit-dashboard/**", reply)
            for module, tab, selector, next_block in views:
                page.goto(f"{self.base_url}/{module}?tab={tab}", wait_until="domcontentloaded")
                grid = page.locator(selector)
                grid.wait_for(state="visible")
                for width, height in ((1440, 900), (960, 720), (390, 844)):
                    page.set_viewport_size({"width": width, "height": height})
                    geometry = grid.evaluate(
                        """(grid, nextSelector) => {
                          const header = document.querySelector('.workspace-header');
                          const stack = grid.closest('.ui-workspace-stack');
                          const next = stack?.querySelector(nextSelector);
                          if (!next) throw Error('Dashboard blocks must share the workspace stack');
                          const cards = [...grid.querySelectorAll('.dash-stat-card,.stat-card')];
                          return {
                            inset: stack.getBoundingClientRect().top - header.getBoundingClientRect().bottom,
                            sectionGap: next.getBoundingClientRect().top - grid.getBoundingClientRect().bottom,
                            cardGap: parseFloat(getComputedStyle(grid).columnGap),
                            cardHeights: cards.map(card => card.getBoundingClientRect().height),
                            cardRadii: cards.map(card => parseFloat(getComputedStyle(card).borderTopLeftRadius)),
                            icons: [...grid.querySelectorAll('.ui-kpi-icon')].map(icon => {
                              const rect = icon.getBoundingClientRect();
                              return {width: rect.width, height: rect.height};
                            }),
                          };
                        }""",
                        next_block,
                    )
                    evidence.setdefault(str(width), {})[f"{module}/{tab}"] = geometry
                    with self.subTest(viewport=width, module=module, tab=tab):
                        for metric in ("inset", "sectionGap", "cardGap"):
                            self.assertEqual(geometry[metric], 8, msg=str(geometry))
                        self.assertTrue(geometry["cardHeights"], geometry)
                        for card_height in geometry["cardHeights"]:
                            self.assertEqual(card_height, 95, msg=str(geometry))
                        for radius in geometry["cardRadii"]:
                            self.assertEqual(radius, 6, msg=str(geometry))
                        if module == "cluster":
                            self.assertEqual(len(geometry["icons"]), 5, geometry)
                        for icon in geometry["icons"]:
                            size = 42 if width > 1200 else 34
                            self.assertEqual(icon["width"], size, msg=str(geometry))
                            self.assertEqual(icon["height"], size, msg=str(geometry))
            target = os.getenv("GMS_UI_PREVIEW_DIR")
            if target:
                out = Path(target)
                out.mkdir(parents=True, exist_ok=True)
                (out / "computed-embedded-dashboard-geometry.json").write_text(
                    json.dumps(evidence, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
        finally:
            page.close()

    def test_dashboard_trends_show_twelve_complete_rows(self):
        """Redmine and Gerrit share a twelve-row viewport and compact settings action."""
        fixtures = {
            "/api/redmine-agent/config/stats": {"stale_days": 3},
            "/api/redmine-agent/statistics/workload": {"configured": True, "open_count": 8},
            "/api/redmine-agent/statistics/department-overdue": {"configured": True, "summary": {"open_count": 9}},
            "/api/gerrit-dashboard/config": {"default_owner": "ui@example.test"},
            "/api/gerrit-dashboard/statistics/personal": {"summary": {"total_count": 8}},
            "/api/gerrit-dashboard/statistics/department": {"summary": {"total_count": 10}},
            "/api/gerrit-dashboard/review-queue": {"count": 1},
        }
        views = (
            ("redmine-agent", "stats", "#statsContent"),
            ("redmine-agent", "department", "#departmentContent"),
            ("gerrit-dashboard", "personal", "#personalContent"),
            ("gerrit-dashboard", "department", "#departmentContent"),
        )
        page = self.new_page()
        evidence = {}

        def reply(route):
            route.fulfill(json={"success": True, "data": fixtures.get(urlsplit(route.request.url).path, {})})

        try:
            page.route("**/api/redmine-agent/**", reply)
            page.route("**/api/gerrit-dashboard/**", reply)
            for module, tab, root in views:
                page.goto(f"{self.base_url}/{module}?tab={tab}", wait_until="domcontentloaded")
                grid = page.locator(root + " .trend-grid")
                grid.wait_for(state="visible")
                grid.evaluate("""grid => {
                    const periods = [['date', 16], ['week', 16], ['month', 16], ['year', 12]];
                    grid.innerHTML = periods.map(([key, count]) => {
                        const rows = Array.from({length: count}, (_, i) => ({
                            [key]: String(2000 + i), count: i + 1
                        }));
                        return renderTrend(key, rows, key, 'ui_geometry_' + key);
                    }).join('');
                }""")
                for width, height in ((1792, 856), (1440, 900), (390, 844)):
                    page.set_viewport_size({"width": width, "height": height})
                    geometry = grid.evaluate("""grid => [...grid.querySelectorAll('.trend-panel')].map(panel => {
                        const body = panel.querySelector('.trend-body');
                        const button = panel.querySelector('.trend-start-btn');
                        body.scrollTop = 0;
                        const rect = body.getBoundingClientRect();
                        const rows = [...body.querySelectorAll('.bar-row')];
                        const rowRects = rows.map(row => row.getBoundingClientRect());
                        const complete = rowRects.filter(row => row.top >= rect.top - .5 && row.bottom <= rect.bottom + .5).length;
                        const partial = rowRects.filter(row => row.top < rect.bottom - .5 && row.bottom > rect.bottom + .5).length;
                        body.scrollTop = body.scrollHeight;
                        const last = rows.at(-1).getBoundingClientRect();
                        const lastVisible = last.top >= rect.top - .5 && last.bottom <= rect.bottom + .5;
                        const scroll = body.scrollTop;
                        body.scrollTop = 0;
                        return {complete, partial, total: rows.length, scroll, lastVisible,
                            viewport: rect.height, rowHeight: rowRects[0].height,
                            panelHeight: panel.getBoundingClientRect().height,
                            buttonWidth: button.getBoundingClientRect().width,
                            buttonHeight: button.getBoundingClientRect().height};
                    })""")
                    evidence[f"{module}/{tab}/{width}"] = geometry
                    with self.subTest(module=module, tab=tab, width=width):
                        self.assertEqual(len(geometry), 4)
                        for index, item in enumerate(geometry):
                            self.assertEqual(item["total"], 16 if index < 3 else 12)
                            self.assertEqual(item["complete"], 12, item)
                            self.assertEqual(item["partial"], 0, item)
                            self.assertEqual(item["viewport"], 264)
                            self.assertEqual(item["rowHeight"], 22)
                            self.assertEqual(item["scroll"] > 0, index < 3, item)
                            self.assertTrue(item["lastVisible"], item)
                            size = 40 if width <= 560 else 28
                            self.assertEqual(item["buttonWidth"], size)
                            self.assertEqual(item["buttonHeight"], size)
                            self.assertAlmostEqual(item["panelHeight"], geometry[0]["panelHeight"], delta=0.5)
                target = os.getenv("GMS_UI_PREVIEW_DIR")
                if target:
                    page.set_viewport_size({"width": 1792, "height": 856})
                    out = Path(target)
                    out.mkdir(parents=True, exist_ok=True)
                    grid.screenshot(path=str(out / f"dashboard-trends-{module}-{tab}.png"))
            target = os.getenv("GMS_UI_PREVIEW_DIR")
            if target:
                (Path(target) / "computed-dashboard-trend-geometry.json").write_text(
                    json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8",
                )
        finally:
            page.close()

    def test_common_pagination_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width in (1440, 390):
                page.set_viewport_size({"width": width, "height": 900})
                geometry = page.evaluate("""() => {
                    const host = document.createElement('div');
                    host.className = 'ui-pagination-footer';
                    host.style.cssText = 'position:fixed;left:0;top:0;z-index:-1';
                    host.innerHTML = '<div class="ui-pagination"><button>上一页</button>'
                      + '<button class="active" disabled>1</button></div>'
                      + '<select><option>20</option></select>';
                    document.body.appendChild(host);
                    try {
                        return Array.from(host.querySelectorAll('button,select')).map(el => ({
                            height: el.getBoundingClientRect().height,
                            radius: parseFloat(getComputedStyle(el).borderTopLeftRadius),
                        }));
                    } finally {
                        host.remove();
                    }
                }""")
                expected = 28 if width > 560 else 40
                for item in geometry:
                    self.assertEqual(item["height"], expected)
                    self.assertEqual(item["radius"], 6)
        finally:
            page.close()

    def test_shell_geometry_and_no_wrap_at_desktop_and_mobile_widths(self):
        page = self.new_page()
        evidence = {}
        errors = []
        try:
            self.goto_shell(page)
            for width, height in ((1440, 900), (1792, 1000), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                snapshot = {}
                for name in ("users", "devices", "security-audit", "api-docs"):
                    page.evaluate("(name) => switchPage(name, null)", name)
                    page.wait_for_timeout(180)
                    measured = page.evaluate(
                        """(name) => {
                          const root = document.getElementById('page-' + name);
                          const rect = (el) => el.getBoundingClientRect();
                          const visible = (el) => rect(el).width > 0 && rect(el).height > 0;
                          const elements = (selector) => Array.from(
                            root.querySelectorAll(selector)
                          ).filter(visible);
                          const controls = {
                            users: ['#users-list-search', '#users-list-status-filter',
                                    '#users-list-refresh'],
                            'api-docs': ['.api-search-box', '.api-search-toolbar .api-action'],
                          };
                          const singleLine = {
                            users: ['.users-view-tabs .btn-xs', '.users-table thead th'],
                            devices: ['.page-header-actions button',
                                      '.device-management-table thead th'],
                            'security-audit': ['.page-header-actions button'],
                            'api-docs': ['.api-search-toolbar .api-action',
                                         '.api-path', '.api-title'],
                          };
                          const samples = [];
                          for (const selector of (controls[name] || [])) {
                            for (const el of elements(selector).slice(0, 4)) {
                              samples.push({selector, h: rect(el).height});
                            }
                          }
                          const inline = [];
                          for (const selector of (singleLine[name] || [])) {
                            for (const el of elements(selector).slice(0, 8)) {
                              inline.push({selector,
                                           whiteSpace: getComputedStyle(el).whiteSpace,
                                           text: (el.textContent || '').trim().slice(0, 30)});
                            }
                          }
                          const cards = elements('.page-stat-row > .page-stat-card')
                            .map((el) => rect(el).height);
                          const tabHeights = name === 'users'
                            ? elements('.users-view-tabs .btn-xs').map((el) => rect(el).height)
                            : [];
                          return {name, samples, inline, cards, tabHeights};
                        }""",
                        name,
                    )
                    snapshot[name] = measured
                    control_height = 40 if width <= 560 else 32
                    for el in measured["samples"]:
                        if el["h"] != control_height:
                            errors.append(f"{width}px {name}: {el['selector']} height {el['h']} != {control_height}")
                    for el in measured["inline"]:
                        if el["whiteSpace"] != "nowrap":
                            errors.append(f"{width}px {name}: {el['selector']} wraps: {el}")
                    if width >= 1440:
                        for h in measured["cards"]:
                            if h != 95:
                                errors.append(f"{width}px {name}: KPI height {h} != 95")
                    if name == "users":
                        for h in measured["tabHeights"]:
                            if h != 26:
                                errors.append(f"{width}px users: segmented tab {h} != 26")
                    if width in (1440, 390):
                        target = os.getenv("GMS_UI_PREVIEW_DIR")
                        if target:
                            out = Path(target)
                            out.mkdir(parents=True, exist_ok=True)
                            page.screenshot(path=str(out / f"sizing-{name}-{width}.png"))
                if width >= 1440:
                    card_heights = [
                        v for item in snapshot.values() for v in item["cards"]
                    ]
                    if len(card_heights) < 10:
                        errors.append(f"{width}px: insufficient KPI cards")
                    elif max(card_heights) - min(card_heights) > 1:
                        errors.append(f"{width}px: KPI heights differ {card_heights}")
                evidence[str(width)] = snapshot
            target = os.getenv("GMS_UI_PREVIEW_DIR")
            if target:
                (Path(target) / "computed-ui-sizing.json").write_text(
                    json.dumps(evidence, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            self.assertEqual(errors, [], "\n".join(errors))
        finally:
            page.close()

    def test_data_table_empty_rows_and_action_heading(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            geometry = page.evaluate("""() => {
                const host = document.createElement('div');
                host.innerHTML = '<table class="ui-table"><thead><tr><th>名称</th>'
                  + '<th>操作</th></tr></thead><tbody>'
                  + '<tr id="empty-row"></tr><tr id="empty-cells"><td></td><td></td></tr>'
                  + '<tr id="data-row"><td>设备</td><td></td></tr>'
                  + '<tr id="state-row"><td colspan="2">暂无数据</td></tr>'
                  + '<tr id="control-row"><td></td><td><input></td></tr>'
                  + '<tr id="group-row" class="group-row"><td></td><td></td></tr>'
                  + '</tbody></table>'
                  + '<table class="md-table"><tbody><tr id="document-row">'
                  + '<td></td></tr></tbody></table>';
                document.body.appendChild(host);
                const notes = document.getElementById('page-notes');
                const table = document.createElement('table');
                table.className = 'list-table kb-source-table';
                table.innerHTML = '<thead><tr><th>名称</th><th>地址</th><th>操作</th></tr></thead>'
                  + '<tbody><tr><td>来源</td><td>URL</td><td><button>编辑</button></td></tr></tbody>';
                notes.appendChild(table);
                try {
                    const ids = ['empty-row', 'empty-cells', 'data-row', 'state-row',
                                 'control-row', 'group-row', 'document-row'];
                    return {
                        rows: Object.fromEntries(ids.map(id => [
                            id, getComputedStyle(host.querySelector('#' + id)).display
                        ])),
                        heading: getComputedStyle(table.tHead.rows[0].cells[2]).textAlign,
                        action: getComputedStyle(table.tBodies[0].rows[0].cells[2]).textAlign,
                    };
                } finally {
                    host.remove();
                    table.remove();
                }
            }""")
            for key in ("empty-row", "empty-cells"):
                self.assertEqual(geometry["rows"][key], "none", geometry)
            for key in ("data-row", "state-row", "control-row", "group-row", "document-row"):
                self.assertEqual(geometry["rows"][key], "table-row", geometry)
            self.assertEqual(geometry["heading"], "center", geometry)
            self.assertEqual(geometry["action"], "right", geometry)
        finally:
            page.close()

    def test_policy_evidence_does_not_create_blank_dom_rows(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""() => {
                const row = values => ({table_index: 0, headers: ['版本', '要求'], values});
                const render = values => renderGmsPolicyEvidence({
                    sections: [{title: '测试证据', table_rows: values.map(row), clauses: [{
                        requirement_id: 'VSR-1-001', context_text: '适用于支持 Vulkan 的芯片',
                        original_text: '必须声明能力',
                    }]}],
                });
                const host = document.createElement('div');
                document.body.append(host);
                try {
                    const counts = [];
                    for (const values of [
                        [[], [' ', null], ['16', '3 GB'], ['17', ''], [0, false]],
                        [[], [' ', null]],
                        [['16', '3 GB']],
                    ]) {
                        host.replaceChildren(render(values));
                        counts.push({tables: host.querySelectorAll('table').length,
                            condition: [...host.children[0].querySelectorAll(':scope > p')]
                                .some(node => node.textContent.includes('适用于支持 Vulkan 的芯片')),
                            rows: [...host.querySelectorAll('tbody tr')].map(tr =>
                                [...tr.cells].map(td => td.textContent))});
                    }
                    return counts;
                } finally { host.remove(); }
            }""")
            self.assertEqual(result, [
                {"condition": True, "tables": 1, "rows": [["16", "3 GB"], ["17", ""], ["0", "false"]]},
                {"condition": True, "tables": 0, "rows": []},
                {"condition": True, "tables": 1, "rows": [["16", "3 GB"]]},
            ])
        finally:
            page.close()

    def test_embedded_status_renderers_use_shared_badge_geometry(self):
        page = self.new_page()
        try:
            page.set_viewport_size({"width": 1440, "height": 900})
            cases = (
                ("cluster", "badge", ["online", "external_busy", "failed"]),
                ("gerrit-dashboard", "renderGerritStatus", ["MERGED", "NEW", "ABANDONED"]),
            )
            for module, renderer, values in cases:
                page.goto(f"{self.base_url}/{module}", wait_until="domcontentloaded")
                page.wait_for_function("(name) => typeof window[name] === 'function'", arg=renderer)
                geometry = page.evaluate(
                    """({renderer, values}) => {
                        const sample = document.createElement('div');
                        sample.style.cssText = 'position:fixed;top:0;left:0;z-index:9999';
                        sample.innerHTML = values.map(value => window[renderer](value)).join('');
                        document.body.append(sample);
                        const badges = [...sample.children].map(node => {
                            const css = getComputedStyle(node);
                            return {role:node.classList.contains('ui-status'),
                                    height:node.getBoundingClientRect().height,
                                    radius:parseFloat(css.borderTopLeftRadius),
                                    nowrap:css.whiteSpace, display:css.display,
                                    tone:css.getPropertyValue('--status-color').trim()};
                        });
                        sample.remove();
                        return badges;
                    }""", {"renderer": renderer, "values": values},
                )
                self.assertEqual(len(geometry), 3)
                for badge in geometry:
                    self.assertTrue(badge["role"], badge)
                    self.assertGreaterEqual(badge["height"], 24, badge)
                    self.assertEqual(badge["radius"], 6, badge)
                    self.assertEqual(badge["nowrap"], "nowrap", badge)
                    self.assertEqual(badge["display"], "inline-flex", badge)
                self.assertEqual(len({badge["tone"] for badge in geometry}), 3, geometry)
        finally:
            page.close()

    def test_utility_cards_use_shared_chrome_and_no_inline_button_styles(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""() => {
                const fixture = document.createElement('div');
                fixture.className = 'tools-grid-frame';
                fixture.innerHTML = toolsRenderCategorySection({
                    category:'fixture',catIndex:0,icon:'📁',count:1,
                    cardsHtml:ut_createToolCard({title:'Fixture',url:'https://example.invalid'},'fixture',0,'#9479e9')
                });
                document.body.append(fixture);
                const card = fixture.querySelector('.tool-card');
                const css = getComputedStyle(card);
                const value = {shared:card.classList.contains('ui-card'),
                    radius:css.borderTopLeftRadius,
                    border:css.borderTopWidth,
                    actions:[...fixture.querySelectorAll('button')].map(button => ({
                        action:button.dataset.toolsAction,inline:button.hasAttribute('style')
                    }))};
                fixture.remove();
                return value;
            }""")
            self.assertTrue(result["shared"], result)
            self.assertEqual(result["radius"], "6px", result)
            self.assertEqual(result["border"], "2px", result)
            self.assertTrue(result["actions"], result)
            self.assertFalse(any(item["inline"] for item in result["actions"]), result)
        finally:
            page.close()

    def test_report_row_actions_use_shared_classes(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('reports', null)")
            result = page.evaluate("""() => {
                displayTestReports([{timestamp:'shared-actions',report_name:'shared-actions',
                    test_type:'CTS',pass:1,fail:0,total:1}]);
                const group = document.querySelector('#reports-table-body .ui-table-actions');
                return {display:getComputedStyle(group).display,
                    wrap:getComputedStyle(group).flexWrap,
                    actions:[...group.querySelectorAll('button')].map(button => ({
                        action:button.dataset.action,inline:button.hasAttribute('style')
                    }))};
            }""")
            self.assertEqual(result["display"], "flex")
            self.assertEqual(result["wrap"], "wrap")
            self.assertEqual([item["action"] for item in result["actions"]],
                             ["analyze", "retry", "results", "logs", "download", "delete"])
            self.assertFalse(any(item["inline"] for item in result["actions"]))
        finally:
            page.close()

    def test_report_identity_columns_fit_and_narrow_view_scrolls_inside_table(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('reports', null)")
            page.wait_for_function(
                "document.getElementById('page-reports').classList.contains('active')"
            )
            for width, height in ((1920, 1080), (1792, 856), (1440, 900), (390, 844)):
                with self.subTest(width=width):
                    page.set_viewport_size({"width": width, "height": height})
                    geometry = page.evaluate("""async () => {
                        await document.fonts.ready;
                        displayTestReports([{
                            timestamp:'2026.12.01_17.26.59',
                            report_name:'2026.11.26_15.38.54.930_5361',
                            display_client_id:'hcq@172.16.14.233',
                            test_type:'GTS-INTERACTIVE',
                            suite_path:'/suite/android-gts-17_r12-build123/android-gts/tools',
                            worker_id:'ats-worker-controller',
                            pass:12345678,fail:23456789,total:35802467
                        }, {
                            timestamp:'long-suite', test_type:'VTS',
                            suite_path:'/suite/android-vts-' + 'long-version-'.repeat(5) + '/tools'
                        }]);
                        const root = document.querySelector('#page-reports');
                        const wrap = root.querySelector('.list-table-wrap');
                        const table = root.querySelector('.list-table');
                        const headers = [...table.tHead.rows[0].cells];
                        const cells = [...table.tBodies[0].rows[0].cells];
                        const bounds = node => node.getBoundingClientRect();
                        const actions = [...cells[9].querySelectorAll('button')];
                        const overflow = table.tBodies[0].rows[1].cells[2];
                        return {
                            widths: headers.map(n => bounds(n).width),
                            aligned: cells.every((n,i) =>
                                bounds(n).left === bounds(headers[i]).left &&
                                bounds(n).width === bounds(headers[i]).width),
                            fits: cells.slice(0,9).every(n => n.scrollWidth <= n.clientWidth + 1),
                            cellOverflow: cells.slice(0,9).map(n => ({text:n.textContent.trim(), width:n.clientWidth, scroll:n.scrollWidth})),
                            identityAndCounts: cells.slice(4,8).map(n => {
                                const range = document.createRange();
                                range.selectNodeContents(n);
                                const textRect = range.getBoundingClientRect();
                                const cellRect = bounds(n);
                                const css = getComputedStyle(n);
                                return {
                                    value: n.textContent.trim(),
                                    fontSize: css.fontSize,
                                    lineCount: range.getClientRects().length,
                                    fits: textRect.left >= cellRect.left + parseFloat(css.paddingLeft) - 1 &&
                                          textRect.right <= cellRect.right - parseFloat(css.paddingRight) + 1
                                };
                            }),
                            rowHeight: bounds(cells[0]).height,
                            headerHeight: bounds(headers[0]).height,
                            actionTops: actions.map(n => bounds(n).top),
                            actionCount: actions.length,
                            actionLeftGap: bounds(actions[0]).left - bounds(cells[9]).left,
                            actionRightGap: bounds(cells[9]).right - bounds(actions.at(-1)).right,
                            actionFits: actions.every(n => bounds(n).right <= bounds(cells[9]).right),
                            longSuiteTitle: overflow.title,
                            longSuiteEllipsis: getComputedStyle(overflow).textOverflow,
                            longSuiteOverflow: overflow.scrollWidth > overflow.clientWidth,
                            tableWidth: bounds(table).width,
                            wrapWidth: wrap.clientWidth,
                            wrapScrollWidth: wrap.scrollWidth,
                            rootWidth: root.clientWidth,
                            rootScrollWidth: root.scrollWidth
                        };
                    }""")
                    self.assertGreaterEqual(geometry["widths"][1], 129, geometry)
                    self.assertAlmostEqual(geometry["widths"][2], 216, delta=1, msg=str(geometry))
                    self.assertGreaterEqual(geometry["widths"][3], 175, geometry)
                    self.assertGreaterEqual(geometry["widths"][4], 219, geometry)
                    for column_width in geometry["widths"][5:8]:
                        self.assertGreaterEqual(column_width, 99 if width == 1920 else 83, geometry)
                    self.assertEqual(
                        [cell["value"] for cell in geometry["identityAndCounts"]],
                        ["2026.11.26_15.38.54.930_5361", "12345678", "23456789", "35802467"],
                    )
                    for count in geometry["identityAndCounts"]:
                        self.assertTrue(count["fits"], geometry)
                        self.assertEqual(count["lineCount"], 1, geometry)
                        self.assertEqual(count["fontSize"], "12px", geometry)
                    self.assertTrue(geometry["aligned"], geometry)
                    self.assertTrue(geometry["fits"], geometry)
                    self.assertEqual(geometry["rowHeight"], 36, msg=str(geometry))
                    self.assertEqual(geometry["headerHeight"], 36, msg=str(geometry))
                    self.assertEqual(geometry["actionCount"], 6, geometry)
                    self.assertAlmostEqual(geometry["widths"][9], 420, delta=1, msg=str(geometry))
                    for gap in (geometry["actionLeftGap"], geometry["actionRightGap"]):
                        self.assertGreaterEqual(gap, 9, geometry)
                        self.assertLessEqual(gap, 32, geometry)
                    self.assertTrue(geometry["actionFits"], geometry)
                    self.assertEqual(max(geometry["actionTops"]) - min(geometry["actionTops"]), 0, geometry)
                    self.assertTrue(geometry["longSuiteOverflow"], geometry)
                    self.assertEqual(geometry["longSuiteEllipsis"], "ellipsis", geometry)
                    self.assertIn("long-version-", geometry["longSuiteTitle"], geometry)
                    self.assertLessEqual(geometry["rootScrollWidth"], geometry["rootWidth"] + 1, geometry)
                    if width >= 1792:
                        self.assertLessEqual(geometry["wrapScrollWidth"], geometry["wrapWidth"] + 1, geometry)
                    else:
                        self.assertGreater(geometry["wrapScrollWidth"], geometry["wrapWidth"], geometry)
        finally:
            page.close()

    def test_visible_workspace_table_geometry_inventory(self):
        """Record actual tables, including same-origin embedded workspaces."""
        page = self.new_page()
        evidence = {}
        component_evidence = {}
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
            for width in (1440, 1920):
                page.set_viewport_size({"width": width, "height": 960})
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
                    for frame in page.frames:
                        if frame == page.main_frame:
                            continue
                        owner = frame.frame_element()
                        if owner.is_visible() and frame.url.startswith(self.base_url):
                            tables.extend(frame.evaluate(measure))
                            components.extend(frame.evaluate(measure_components))
                    evidence[key] = tables
                    component_evidence[key] = components
                    for table in tables:
                        if table["blankVisible"] or table["maxColumnDelta"] > 2 or not table["headerTheme"]:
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
                coverage = {key: sorted({role for item in items for role in item.get("componentRoles", [])})
                            for key, items in component_evidence.items()}
                (directory / "component-role-coverage.json").write_text(
                    json.dumps(coverage, ensure_ascii=False, indent=2), encoding="utf-8")
            page.close()
