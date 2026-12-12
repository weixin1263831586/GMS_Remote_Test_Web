"""Rendered geometry regression: preserve one-line controls."""

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from tests.runtime_ui.choice_geometry import ChoiceGeometryMixin
from tests.runtime_ui.harness import RuntimeUiHarness
from tests.runtime_ui.table_geometry import TableGeometryMixin
from tests.runtime_ui.workspace_inventory import WorkspaceInventoryMixin


CSS_ROOT = Path(__file__).resolve().parents[2] / "web/static/css"


def add_typography(page, css=CSS_ROOT):
    """Inject the typography entrypoint and its chunks into a synthetic document.

    An injected ``<style>`` cannot resolve the entrypoint's ``@import`` lines, so
    the token block and each chunk the UI roots load are added separately. Text
    roles, including the option label the customizable select picker renders,
    live only in these files.
    """
    entrypoint = (css / "typography.css").read_text(encoding="utf-8")
    page.add_style_tag(content="\n".join(
        line for line in entrypoint.splitlines() if not line.startswith("@import")
    ))
    for chunk in sorted((css / "typography").glob("*.css")):
        page.add_style_tag(content=chunk.read_text(encoding="utf-8"))


class UiSizingRenderedTests(ChoiceGeometryMixin, WorkspaceInventoryMixin, TableGeometryMixin, RuntimeUiHarness):
    def test_editable_placeholder_hides_on_focus_and_returns_when_empty(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.evaluate("switchPage('test', null)")
            for selector in ("#test-module", "#test-case"):
                field = page.locator(selector)
                field.fill("")
                field.evaluate("el => el.blur()")
                hint = field.get_attribute("placeholder")
                self.assertTrue(hint)
                initial = field.evaluate("el => getComputedStyle(el, '::placeholder').opacity")
                self.assertGreater(float(initial), 0)
                field.focus()
                self.assertEqual(field.evaluate("el => getComputedStyle(el, '::placeholder').opacity"), "0")
                self.assertEqual(field.input_value(), "")
                field.fill("fixture")
                self.assertEqual(field.input_value(), "fixture")
                field.fill("")
                self.assertEqual(field.evaluate("el => getComputedStyle(el, '::placeholder').opacity"), "0")
                field.evaluate("el => el.blur()")
                self.assertEqual(field.evaluate("el => getComputedStyle(el, '::placeholder').opacity"), initial)
                self.assertEqual(field.get_attribute("placeholder"), hint)
        finally:
            page.close()

    def test_ordinary_actions_keep_full_labels_and_explicit_line_breaks(self):
        page = self.new_page()
        try:
            page.set_content("""
                <style>button { font: 12px/1.4 sans-serif; } .narrow { width: 112px; }</style>
                <div id="page">
                  <button class="btn-xs" data-busy-size="short">
                    取消
                  </button>
                  <button class="btn-xs" data-busy-size="plain">开始测试</button>
                  <button class="btn-xs" data-busy-size="icon">刷新设备</button>
                  <button class="btn-xs" data-busy-size="long">生成配对码</button>
                </div>
                <div class="modal-content"><div class="modal-buttons">
                  <button data-busy-size="short">取消</button>
                  <button class="btn-primary" data-busy-size="plain">开始测试</button>
                </div></div>
                <div class="narrow">
                  <button id="long-label" class="btn-xs" data-busy-size="long">查看所选 AOA 配置并补齐固件声明</button>
                  <button id="two-lines" class="btn-xs" data-busy-size="short">第一行<br>第二行</button>
                  <button id="hidden-action" class="btn-xs" hidden>隐藏</button>
                </div>
                <div class="ui-segmented" id="segmented-center">
                  <button class="btn-xs">单屏</button>
                  <button class="btn-xs"><svg class="ui-icon" width="12" height="12" viewBox="0 0 12 12"><rect x="1" y="1" width="10" height="10"/></svg> 双屏</button>
                </div>
                <nav class="ui-pagination" id="pager-center"><button>上一页</button><button disabled>下一页</button></nav>
                <button id="emoji-center" class="btn-xs"><span class="test-action-icon" aria-hidden="true">🔄</span> 刷新设备</button>
                <button id="svg-leading" class="btn-xs" data-busy-size="icon"><svg class="ui-icon" viewBox="0 0 12 12"><rect x="1" y="1" width="10" height="10"/></svg> 刷新设备</button>
                <button id="svg-trailing" class="btn-xs" data-busy-size="icon">刷新设备 <svg class="ui-icon" viewBox="0 0 12 12"><rect x="1" y="1" width="10" height="10"/></svg></button>
                <button id="icon-only" class="ui-icon-button ui-icon-button--dense" aria-label="刷新"><svg class="ui-icon" viewBox="0 0 12 12"><rect x="1" y="1" width="10" height="10"/></svg></button>
                <details class="ui-more-menu" open><div class="ui-more-dropdown"><button id="menu-left" class="btn-xs">菜单项目</button></div></details>
                <div id="narrow-actions" class="narrow ui-action-group">
                  <button class="btn-xs" data-busy-size="plain">恢复推荐</button>
                  <button class="btn-xs" data-busy-size="short">全选</button>
                  <button class="btn-xs" data-busy-size="short">清空</button>
                </div>
            """)
            for filename in ("theme.css", "form-controls.css", "modal.css", "common-components.css",
                             "ui-foundations.css", "modal-tech.css", "modal-tech-dialogs.css", "ui-sizing.css"):
                page.add_style_tag(content=(CSS_ROOT / filename).read_text(encoding="utf-8"))
            self.assertEqual(page.locator("#page button").evaluate_all(
                "nodes => nodes.map(node => [node.offsetWidth, node.offsetHeight])"),
                [[56, 24], [72, 24], [82, 24], [92, 24]])
            self.assertEqual(page.locator(".modal-buttons button").evaluate_all(
                "nodes => nodes.map(node => [node.offsetWidth, node.offsetHeight])"),
                [[56, 24], [72, 24]])
            for selector in ("#page button", ".modal-buttons button"):
                for result in page.locator(selector).evaluate_all("""nodes => nodes.map(node => {
                    const range = document.createRange();
                    range.selectNodeContents(node);
                    const label = range.getBoundingClientRect();
                    const button = node.getBoundingClientRect();
                    return {x:(label.left+label.right-button.left-button.right)/2,
                            y:(label.top+label.bottom-button.top-button.bottom)/2,
                            align:getComputedStyle(node).alignItems};
                })"""):
                    self.assertEqual(result["align"], "center", result)
                    self.assertAlmostEqual(result["x"], 0, delta=1, msg=str(result))
                    self.assertAlmostEqual(result["y"], 0, delta=2, msg=str(result))
            for selector in ("#segmented-center button", "#pager-center button", "#emoji-center",
                             "#svg-leading", "#svg-trailing", "#icon-only"):
                for result in page.locator(selector).evaluate_all("""nodes => nodes.map(node => {
                    const range = document.createRange();
                    range.selectNodeContents(node);
                    const label = range.getBoundingClientRect();
                    const button = node.getBoundingClientRect();
                    const style = getComputedStyle(node);
                    return {x:(label.left+label.right-button.left-button.right)/2,
                            y:(label.top+label.bottom-button.top-button.bottom)/2,
                            align:style.alignItems, justify:style.justifyContent,
                            clipped:node.scrollHeight > node.clientHeight + 1 ||
                                    node.scrollWidth > node.clientWidth + 1};
                })"""):
                    self.assertEqual(result["align"], "center", result)
                    self.assertEqual(result["justify"], "center", result)
                    self.assertAlmostEqual(result["x"], 0, delta=2, msg=str(result))
                    self.assertAlmostEqual(result["y"], 0, delta=2, msg=str(result))
                    self.assertFalse(result["clipped"], result)
            for selector in ("#svg-leading", "#svg-trailing"):
                button = page.locator(selector)
                self.assertEqual(button.locator("svg").evaluate(
                    "el => [getComputedStyle(el).marginInlineStart, getComputedStyle(el).marginInlineEnd]"),
                    ["0px", "0px"])
                self.assertEqual(button.evaluate("el => getComputedStyle(el).columnGap"), "3px")
            self.assertEqual(page.locator("#menu-left").evaluate(
                "el => getComputedStyle(el).justifyContent"), "flex-start")
            for selector in ("#long-label", "#two-lines"):
                measured = page.locator(selector).evaluate("""node => ({
                    width: node.offsetWidth, height: node.offsetHeight,
                    clipped: node.scrollWidth > node.clientWidth || node.scrollHeight > node.clientHeight
                })""")
                self.assertLessEqual(measured["width"], 112, measured)
                self.assertGreater(measured["height"], 24, measured)
                self.assertFalse(measured["clipped"], measured)
            self.assertFalse(page.locator("#hidden-action").is_visible())
            group = page.locator("#narrow-actions")
            self.assertTrue(group.evaluate("""group => {
                const bounds = group.getBoundingClientRect();
                return [...group.querySelectorAll("button")].every(button => {
                    const b = button.getBoundingClientRect();
                    return b.left >= bounds.left - 1 && b.right <= bounds.right + 1
                        && b.bottom <= bounds.bottom + 1
                        && button.scrollWidth <= button.clientWidth + 1
                        && button.scrollHeight <= button.clientHeight + 1;
                });
            }"""))
            action = page.locator("#page button").nth(1)
            action.evaluate("node => { node.textContent = '启动中'; node.disabled = true; }")
            self.assertEqual(action.evaluate("node => [node.offsetWidth, node.offsetHeight]"), [72, 24])
        finally:
            page.close()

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
                    expected_height = 24 if pair["role"] == "compact" else 36
                    self.assertEqual(field["height"], expected_height, pair)
                    self.assertEqual(select["height"], expected_height, pair)
                    self.assertEqual(field["center"], select["center"])
            field, button = result["compound"]
            self.assertEqual(field["height"], 24)
            self.assertEqual(button["height"], 24)
            self.assertEqual(field["center"], button["center"])
            for node in result["dialogCompound"]:
                self.assertEqual(node["height"], 24)
            self.assertEqual(result["dialogCompound"][0]["center"], result["dialogCompound"][1]["center"])
            self.assertEqual(result["multiline"]["top"], 6)
            self.assertEqual(result["multiline"]["bottom"], 6)
            self.assertEqual(result["multiple"]["start"], 8)
            self.assertGreater(result["multiple"]["height"], 36)
            self.assertEqual(result["singleSize"]["start"], 4 if result["singleSize"]["appearance"] == "base-select" else 0)
            for control in result["pager"]:
                self.assertEqual(control["height"], 24, result["pager"])
                self.assertEqual(control["top"], 0)
                self.assertEqual(control["bottom"], 0)
            self.assertEqual(result["pager"][0]["center"], result["pager"][1]["center"])
            for key in ("time", "number"):
                self.assertEqual(result[key]["height"], 36)
                self.assertEqual(result[key]["start"], 8)
            # Insert controls after the styles have loaded, as business renderers
            # do after an async response. Rebuild the row and check disabled,
            # selected and busy-label states without relying on equal heights.
            dynamic = page.evaluate("""() => {
                const records = [];
                const host = document.createElement('div');
                host.className = 'ui-standalone-controls';
                document.body.append(host);
                for (const compact of [false, true]) {
                    const role = compact ? ' ui-control ui-control--dense' : '';
                    for (const disabled of [false, true]) {
                        host.innerHTML = '<div class="form-row">' +
                          '<input class="entry-field' + role + '" value="Android">' +
                          '<select class="combo-box' + role + '"><option>A</option><option selected>B</option></select>' +
                          '<button class="primary' + role + '">刷新</button></div>';
                        const nodes = [...host.querySelectorAll('input,select,button')];
                        for (const node of nodes) node.disabled = disabled;
                        nodes[2].textContent = disabled ? '刷新中' : '刷新';
                        const rects = nodes.map(node => node.getBoundingClientRect());
                        records.push({compact, disabled,
                            heights: rects.map(rect => rect.height),
                            centers: rects.map(rect => (rect.top + rect.bottom) / 2)});
                    }
                }
                host.remove();
                return records;
            }""")
            self.assertEqual(len(dynamic), 4)
            for row in dynamic:
                expected_height = 24 if row["compact"] else 36
                self.assertEqual(row["heights"], [expected_height] * 3, row)
                self.assertEqual(len(set(row["centers"])), 1, row)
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
            add_typography(page, css)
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
                self.assertGreaterEqual(metrics["rowHeight"], 24, metrics)
                self.assertAlmostEqual(metrics["startDelta"], 0, delta=1, msg=str(metrics))
                self.assertEqual(metrics["triggerWidth"], metrics["pickerWidth"], msg=str(metrics))
                if selector in ("#reports-worker-filter", "#suite-worker-select"):
                    self.assertEqual(metrics["triggerWidth"], 200, msg=str(metrics))
                if selector == "#suite-worker-select":
                    # The real controller label must fit in one 24px row, including the selection mark.
                    self.assertEqual(metrics["rowHeight"], 24, msg=str(metrics))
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
                    [data-center-sample] { width:200px; height:24px; border:1px solid #555; flex:none; }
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
            add_typography(page, css)
            select = page.locator("#priorityFilter")
            self.assertEqual(select.bounding_box()["width"], 112)
            select.click()
            page.wait_for_function("document.getElementById('priorityFilter').matches(':open')")
            self.assertEqual(select.locator("option").first.bounding_box()["height"], 24)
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

    def test_all_shell_headers_share_the_frame_border_pixel(self):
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
                            const frameWidth = parseFloat(frame.borderTopWidth);
                            const controls = actions ? [...actions.querySelectorAll('button, select, label')]
                                .filter(node => !node.closest('select button')
                                    && rect(node).width > 0 && rect(node).height > 0) : [];
                            const bordered = controls.filter(node => node.matches('button, select')
                                && parseFloat(getComputedStyle(node).borderBottomWidth) > 0);
                            const segmented = actions ? [...actions.querySelectorAll('.ui-segmented')]
                                .filter(node => rect(node).width > 0 && rect(node).height > 0) : [];
                            const a = actions && rect(actions);
                            results.push({
                                id: root.id, headerHeight: b.height,
                                expectedHeight: parseFloat(getComputedStyle(root).getPropertyValue('--ui-compact-heading-height')),
                                frameGap: frameTop - b.bottom,
                                titleInside: title.top >= b.top - .5 && title.bottom <= b.bottom + .5,
                                titleSeparated: !a || a.width === 0 || (a.top >= title.bottom - .5 ||
                                    a.left >= title.right - .5),
                                actionInside: !a || (a.top >= b.top - .5 && a.bottom <= b.bottom + .5
                                    && a.right <= b.right + .5),
                                controlsInside: controls.every(node => rect(node).top >= b.top - .5
                                    && rect(node).bottom <= b.bottom + .5),
                                frameWidth,
                                borderOffsets: [...bordered, ...segmented].map(node =>
                                    rect(node).bottom - (parseFloat(getComputedStyle(node).borderBottomWidth)
                                        || frameWidth) - frameTop),
                                controlsPastFrame: controls.some(node => rect(node).bottom > frameTop + frameWidth),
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
                        self.assertEqual(sample["frameGap"], -1)
                        self.assertEqual(sample["frameWidth"], 1)
                        self.assertTrue(all(offset == 0 for offset in sample["borderOffsets"]), sample)
                        self.assertTrue(sample["titleInside"], sample)
                        self.assertTrue(sample["titleSeparated"], sample)
                        self.assertTrue(sample["actionInside"], sample)
                        self.assertTrue(sample["controlsInside"], sample)
                        self.assertFalse(sample["controlsPastFrame"], sample)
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
                                labelGap: rect(bell).left - rect(label).right,
                                expectedGap: parseFloat(getComputedStyle(header).columnGap),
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
                        self.assertAlmostEqual(sample["labelGap"], sample["expectedGap"], delta=.5, msg=str(sample))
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
                    self.assertEqual(geometry["rowHeights"], [24] * 9, geometry)
                    self.assertEqual(len(geometry["controls"]), 11, geometry)
                    for control in geometry["controls"]:
                        self.assertEqual(control["height"], 24, msg=str(control))
                        self.assertEqual(control["fontSize"], 12, control)
                    self.assertEqual(geometry["panelHeight"], 90, msg=str(geometry))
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
                            geometry["pagePaddingTop"] + geometry["headerHeight"] - 1,
                            msg=str(geometry),
                        )
                        expected_gap = -1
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

    def test_utility_cards_and_footer_share_single_page_inset(self):
        """Both category workspaces use only the Shell perimeter and align exactly."""
        page = self.new_page()
        evidence = {}
        try:
            self.goto_shell(page)
            for width, height in ((1920, 1080), (1792, 856), (1440, 900), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                for name in ("tools", "websites"):
                    with self.subTest(width=width, page=name):
                        page.evaluate("(name) => switchPage(name, null)", name)
                        page.wait_for_function(
                            f"document.getElementById('page-{name}').classList.contains('active')"
                        )
                        samples = page.evaluate(
                            """(name) => {
                              const root = document.getElementById('page-' + name);
                              const host = root.querySelector('.tools-container');
                              const grid = root.querySelector('.tools-grid-frame');
                              const scroll = host.querySelector('.tools-scroll');
                              const footer = host.querySelector('.tools-footer');
                              const button = footer.querySelector('.tools-add-category');
                              const header = root.querySelector('.page-header-row');
                              const rect = el => el.getBoundingClientRect();
                              const css = el => getComputedStyle(el);
                              const result = [];
                              for (const count of [2, 60]) {
                                grid.innerHTML = Array.from({length: count}, (_, index) =>
                                  toolsRenderCategorySection({
                                    category: 'fixture ' + index, catIndex: index, icon: '📁',
                                    count: 0, cardsHtml: '',
                                  })).join('');
                                const category = grid.firstElementChild;
                                scroll.scrollTop = 0;
                                const first = rect(category), second = rect(category.nextElementSibling);
                                const h = rect(host), b = rect(button), r = rect(root);
                                const scrollbarWidth = scroll.offsetWidth - scroll.clientWidth;
                                result.push({
                                  count,
                                  top: first.top - h.top,
                                  left: first.left - h.left,
                                  right: h.right - first.right - scrollbarWidth,
                                  footerLeftDelta: b.left - first.left,
                                  footerRightDelta: b.right - first.right,
                                  footerBottom: h.bottom - b.bottom,
                                  pageLeft: h.left - r.left,
                                  pageRight: r.right - h.right,
                                  pageBottom: r.bottom - h.bottom,
                                  headerGap: h.top - rect(header).bottom,
                                  categoryGap: second.top - first.bottom,
                                  cardPadding: css(category.querySelector('.tools-grid')).padding,
                                  cardBorderWidth: parseFloat(css(category).borderInlineStartWidth),
                                  hostPadding: css(host).padding,
                                  hostBorderWidth: parseFloat(css(host).borderTopWidth),
                                  gridPadding: css(grid).padding,
                                  frameDisplay: getComputedStyle(root, '::after').display,
                                  footerGap: rect(footer).top - rect(scroll).bottom,
                                  footerBorderWidth: parseFloat(css(footer).borderTopWidth),
                                  scrollbarWidth,
                                  scrollable: scroll.scrollHeight > scroll.clientHeight,
                                  overflowX: root.scrollWidth - root.clientWidth,
                                });
                              }
                              return result;
                            }""",
                            name,
                        )
                        evidence[f"{name}-{width}"] = samples
                        for geometry in samples:
                            for key in ("top", "left", "right", "footerLeftDelta",
                                        "footerRightDelta", "footerBottom", "hostBorderWidth",
                                        "footerBorderWidth", "overflowX"):
                                self.assertEqual(geometry[key], 0, geometry)
                            for key in ("pageLeft", "pageRight", "pageBottom",
                                        "categoryGap", "footerGap"):
                                self.assertEqual(geometry[key], 8, geometry)
                            self.assertEqual(geometry["headerGap"], -1, geometry)
                            self.assertEqual(geometry["cardPadding"], "6px")
                            self.assertEqual(geometry["cardBorderWidth"], 1)
                            self.assertEqual(geometry["hostPadding"], "0px")
                            self.assertEqual(geometry["gridPadding"], "0px")
                            self.assertEqual(geometry["frameDisplay"], "none")
                            self.assertEqual(geometry["scrollable"], geometry["count"] == 60)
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

    def test_utility_card_edges_share_exact_grid_gap(self):
        """Both utility pages use square cards, 8px gaps and one compact action row."""
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width, height in (
                (1920, 1080), (1792, 856), (1440, 900), (1280, 720),
                (1024, 768), (768, 900), (390, 844),
            ):
                page.set_viewport_size({"width": width, "height": height})
                for name in ("tools", "websites"):
                    with self.subTest(width=width, page=name):
                        page.evaluate("(name) => switchPage(name, null)", name)
                        root = page.locator(f"#page-{name}")
                        root.wait_for(state="visible")
                        geometry = root.evaluate("""root => {
                            const frame = root.querySelector('.tools-grid-frame');
                            const cardsHtml = Array.from({length: 30}, (_, index) => {
                                const tool = {title: 'Fixture ' + index, icon: '🔧'};
                                if (root.id === 'page-tools') {
                                    const variants = [
                                        {url: 'https://example.test', tool_id: 'fixture'},
                                        {builtin_id: 'fixture-scan', action: 'gms-update-sync'},
                                        {builtin_id: 'fixture-hide'},
                                        {builtin_id: 'gms-update-radar'},
                                        {tool_id: 'fixture-download'},
                                    ];
                                    return ut_createToolCard(
                                        {...tool, ...variants[index % variants.length]},
                                        'fixture', index, '#9270db');
                                }
                                return toolsRenderToolCard({
                                    tool, category: 'fixture', index, cardColor: '#9270db',
                                    actionsHtml: toolsRenderEditDeleteActions('fixture', index),
                                });
                            }).join('');
                            frame.innerHTML = toolsRenderCategorySection({
                                category: 'fixture', catIndex: 0, icon: '📁',
                                count: 30, cardsHtml,
                            });
                            const grid = frame.querySelector('.tools-grid');
                            const style = getComputedStyle(grid);
                            const cards = Array.from(grid.querySelectorAll('.tool-card'));
                            const boxes = cards.map(card => card.getBoundingClientRect());
                            const actions = cards.map((card, index) => {
                                const group = card.querySelector('.tool-actions');
                                const buttons = Array.from(group.querySelectorAll('button'));
                                const row = group.getBoundingClientRect();
                                const rects = buttons.map(button => button.getBoundingClientRect());
                                const title = card.querySelector('.tool-info').getBoundingClientRect();
                                const icon = card.querySelector('.tool-icon').getBoundingClientRect();
                                return {
                                    count: buttons.length,
                                    bottomInset: boxes[index].bottom - row.bottom,
                                    leftInset: rects[0].left - boxes[index].left,
                                    rightInset: boxes[index].right - rects.at(-1).right,
                                    topAligned: rects.every(rect => rect.top === row.top),
                                    height: row.height,
                                    fits: rects.every(rect => rect.left >= row.left && rect.right <= row.right),
                                    textFits: buttons.every(button => button.scrollWidth <= button.clientWidth),
                                    iconWidths: buttons.flatMap((button, i) =>
                                        button.matches('.act-edit, .act-danger') ? [rects[i].width] : []),
                                    primaryWidths: buttons.flatMap((button, i) =>
                                        button.matches('.act-primary') ? [rects[i].width] : []),
                                    gaps: rects.slice(1).map((rect, i) => rect.left - rects[i].right),
                                    contentFits: icon.bottom <= title.top && title.bottom <= row.top,
                                };
                            });
                            const available = grid.clientWidth -
                                parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
                            const horizontal = [], vertical = [];
                            for (let i = 1; i < boxes.length; i++) {
                                const prev = boxes[i - 1], next = boxes[i];
                                if (next.top === prev.top) horizontal.push(next.left - prev.right);
                            }
                            for (const next of boxes) {
                                const above = boxes.filter(box =>
                                    box.left === next.left && box.top < next.top).at(-1);
                                if (above) vertical.push(next.top - above.bottom);
                            }
                            return {
                                widths: boxes.map(box => box.width),
                                heights: boxes.map(box => box.height),
                                expectedWidth: Math.min(120, available),
                                horizontal, vertical, actions,
                                columns: boxes.filter(box => box.top === boxes[0].top).length,
                                expectedColumns: Math.max(1, Math.floor((available + 8) / 128)),
                                overflow: grid.scrollWidth - grid.clientWidth,
                            };
                        }""")
                        self.assertEqual(geometry["columns"], geometry["expectedColumns"], geometry)
                        self.assertTrue(geometry["vertical"], geometry)
                        if geometry["columns"] > 1:
                            self.assertTrue(geometry["horizontal"], geometry)
                        self.assertTrue(all(gap == 8 for gap in geometry["horizontal"]), geometry)
                        self.assertTrue(all(gap == 8 for gap in geometry["vertical"]), geometry)
                        for size in ("widths", "heights"):
                            self.assertTrue(all(
                                value == geometry["expectedWidth"] for value in geometry[size]
                            ), geometry)
                        self.assertEqual(
                            {action["count"] for action in geometry["actions"]},
                            {1, 2, 3} if name == "tools" else {2},
                        )
                        for action in geometry["actions"]:
                            self.assertEqual(action["height"], 24, action)
                            self.assertEqual(action["bottomInset"], 9, action)
                            self.assertEqual(action["leftInset"], action["rightInset"], action)
                            self.assertGreaterEqual(action["leftInset"], 9, action)
                            for key in ("topAligned", "fits", "textFits", "contentFits"):
                                self.assertTrue(action[key], action)
                            self.assertTrue(all(width == 24 for width in action["iconWidths"]), action)
                            self.assertTrue(all(width >= 24 for width in action["primaryWidths"]), action)
                            expected_gap = 6 if action["count"] == 2 and not action["primaryWidths"] else 4
                            self.assertTrue(all(gap == expected_gap for gap in action["gaps"]), action)
                        self.assertEqual(geometry["overflow"], 0, geometry)
        finally:
            page.close()

    def test_api_category_toolbar_uses_shared_filter_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('api-docs', null)")
            bar = page.locator("#page-api-docs .api-category-toolbar")
            bar.wait_for(state="visible")
            for width in (1920, 1792, 1440):
                page.set_viewport_size({"width": width, "height": 900})
                geometry = bar.evaluate("""bar => {
                    const rect = bar.getBoundingClientRect();
                    const controls = [...bar.querySelectorAll('button')].map(el => {
                        const r = el.getBoundingClientRect();
                        return {height: r.height, y: r.top, bottom: r.bottom};
                    });
                    return {height: rect.height, top: rect.top, bottom: rect.bottom, controls,
                        role: bar.classList.contains('ui-workspace-toolbar--filter')};
                }""")
                self.assertTrue(geometry["role"], geometry)
                # A real wrap is allowed; every individual control retains its role.
                for control in geometry["controls"]:
                    self.assertEqual(control["height"], 24, geometry)
                if len({control["y"] for control in geometry["controls"]}) == 1:
                    self.assertEqual(geometry["height"], 36, geometry)
                    self.assertEqual(geometry["controls"][0]["y"] - geometry["top"], 6, geometry)
                    self.assertEqual(geometry["bottom"] - geometry["controls"][0]["bottom"], 6, geometry)
        finally:
            page.close()

    def test_document_tabs_and_compact_heading_share_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width in (1920, 1792, 1440, 390):
                page.set_viewport_size({"width": width, "height": 900})
                result = page.evaluate("""() => {
                    // Use the actual shared renderer roles and production styles;
                    // no inline geometry overrides.
                    const host = document.createElement('div');
                    host.innerHTML = '<div class="workspace-tabs workspace-tabs--files">' +
                        '<button class="workspace-tab active">One.java</button>' +
                        '<button class="workspace-tab">LongDocumentName.java</button></div>' +
                        '<div class="ui-workspace-toolbar ui-workspace-divider">' +
                        '<button class="btn-xs ui-workspace-control">操作</button></div>';
                    document.body.append(host);
                    const tabs = host.firstElementChild, bar = host.lastElementChild;
                    const r = bar.getBoundingClientRect(), b = bar.firstElementChild.getBoundingClientRect();
                    const value = {tabs: tabs.getBoundingClientRect().height,
                        tabHeights: [...tabs.children].map(x => x.getBoundingClientRect().height),
                        toolbar: r.height, control: b.height, top: b.top-r.top, bottom: r.bottom-b.bottom};
                    host.remove();
                    return value;
                }""")
                self.assertEqual(result, {"tabs": 36, "tabHeights": [36, 36],
                    "toolbar": 36, "control": 24, "top": 6, "bottom": 6})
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
                                .filter(control => !control.closest('select') && control.getClientRects().length).map(control => {
                                    const rect = control.getBoundingClientRect(), parent = bar.getBoundingClientRect();
                                    return {height: rect.height, contained: rect.left >= parent.left - 1 &&
                                        rect.right <= parent.right + 1 && rect.top >= parent.top - 1 && rect.bottom <= parent.bottom + 1};
                                }));
                            const panel = details.closest('.ui-workspace-panel').getBoundingClientRect();
                            return {
                                toolbarHeights: bars.map(bar => bar.getBoundingClientRect().height),
                                footers: document.querySelectorAll('#page-notes .kb-layout .ui-workspace-footer').length,
                                editorToolbars: document.querySelectorAll('#kb-editor > .ui-workspace-toolbar').length,
                                headerActions: [...document.querySelectorAll('#kb-editor > .kb-editor-toolbar > :is([data-kb-build-semantic],[data-kb-understanding],[data-kb-policy-import])')].length,
                                headerBottom: document.querySelector('#kb-editor > .kb-editor-toolbar').getBoundingClientRect().bottom,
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
                        self.assertEqual(geometry["editorToolbars"], 1, geometry)
                        self.assertEqual(geometry["headerActions"], 3, geometry)
                        if not expanded:
                            self.assertAlmostEqual(geometry["previewTop"], geometry["headerBottom"], delta=.5, msg=str(geometry))
                        self.assertTrue(geometry["menuClosed"], geometry)
                        self.assertEqual(len(geometry["toolbarHeights"]), 2, geometry)
                        self.assertEqual(geometry["toolbarHeights"][0], 36)
                        self.assertEqual(geometry["toolbarHeights"][1], 36)
                        self.assertTrue(geometry["controls"], geometry)
                        for control in geometry["controls"]:
                            self.assertEqual(control["height"], 24)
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
                        self.assertEqual(item["input"], 24, msg=str(item))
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
            self.assertEqual(geometry["height"], 24)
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
                    self.assertEqual(search.bounding_box()["height"], 24)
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

    def test_redmine_daily_brief_uses_compact_toolbar_control_height(self):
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
                    self.assertEqual(control.bounding_box()["height"], 24)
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
                            geometry["headerMarginBottom"], -1, msg=str(geometry),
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
                    if module == "redmine-agent" and tab == "project":
                        summary = page.locator(".dashboard-summary-header")
                        self.assertIn("ui-workspace-toolbar--filter", summary.get_attribute("class"))
                        self.assertEqual(
                            page.locator("#projectProfileSelect").bounding_box()["height"],
                            40 if width <= 560 else 24,
                        )
                        if width == 1440:
                            self.assertEqual(summary.bounding_box()["height"], 36)
                    evidence.setdefault(str(width), {})[f"{module}/{tab}"] = geometry
                    with self.subTest(viewport=width, module=module, tab=tab):
                        for metric in ("inset", "sectionGap", "cardGap"):
                            self.assertEqual(geometry[metric], 8, msg=str(geometry))
                        self.assertTrue(geometry["cardHeights"], geometry)
                        for card_height in geometry["cardHeights"]:
                            self.assertEqual(card_height, 80, msg=str(geometry))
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
                        const button = panel.querySelector('button[data-click="setTrendStartDate"]');
                        const buttonStyle = getComputedStyle(button);
                        const icon = button.querySelector('svg.ui-icon');
                        const iconStyle = getComputedStyle(icon);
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
                            headingHeight: panel.querySelector('.trend-title-row').getBoundingClientRect().height,
                            sharedHeading: panel.querySelector('.trend-title-row').classList.contains('ui-panel-heading'),
                            sharedButton: ['ui-icon-button', 'ui-icon-button--dense', 'ui-icon-button--quiet'].every(role => button.classList.contains(role)),
                            buttonBorder: buttonStyle.borderTopColor,
                            buttonBorderWidth: buttonStyle.borderTopWidth,
                            buttonBackground: buttonStyle.backgroundColor,
                            buttonRadius: buttonStyle.borderTopLeftRadius,
                            buttonColor: buttonStyle.color,
                            iconColor: iconStyle.color,
                            iconWidth: icon.getBoundingClientRect().width,
                            iconHeight: icon.getBoundingClientRect().height,
                            iconHref: icon.querySelector('use').getAttribute('href'),
                            accessibleName: button.getAttribute('aria-label'),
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
                            size = 40 if width <= 560 else 24
                            self.assertTrue(item["sharedHeading"], item)
                            if width > 560:
                                self.assertEqual(item["headingHeight"], 36, item)
                            else:
                                self.assertGreaterEqual(item["headingHeight"], size, item)
                            self.assertTrue(item["sharedButton"], item)
                            self.assertEqual(item["buttonBorder"], "rgba(0, 0, 0, 0)", item)
                            self.assertEqual(item["buttonBorderWidth"], "1px", item)
                            self.assertEqual(item["buttonBackground"], "rgba(0, 0, 0, 0)", item)
                            self.assertEqual(item["buttonRadius"], "6px", item)
                            self.assertEqual(item["iconColor"], item["buttonColor"], item)
                            self.assertEqual(item["iconWidth"], 16, item)
                            self.assertEqual(item["iconHeight"], 16, item)
                            self.assertEqual(item["iconHref"], "/static/icons/ui.svg#settings", item)
                            self.assertTrue(item["accessibleName"], item)
                            self.assertEqual(item["buttonWidth"], size)
                            self.assertEqual(item["buttonHeight"], size)
                            self.assertAlmostEqual(item["panelHeight"], geometry[0]["panelHeight"], delta=0.5)
                page.set_viewport_size({"width": 1792, "height": 856})
                button = grid.locator('button[data-click="setTrendStartDate"]').first
                button.hover()
                self.assertNotEqual(button.evaluate("el => getComputedStyle(el).backgroundColor"), "rgba(0, 0, 0, 0)")
                self.assertEqual(button.evaluate("el => getComputedStyle(el).borderTopColor"), "rgba(0, 0, 0, 0)")
                page.keyboard.press("Tab")
                button.focus()
                self.assertTrue(button.evaluate("el => el.matches(':focus-visible')"))
                self.assertEqual(button.evaluate("el => getComputedStyle(el).outlineOffset"), "-2px")
                self.assertEqual(button.evaluate("el => getComputedStyle(el).outlineWidth"), "2px")
                button.evaluate("el => el.blur()")
                page.mouse.move(0, 0)
                target = os.getenv("GMS_UI_PREVIEW_DIR")
                if target:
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
                expected = 24 if width > 560 else 40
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
                    control_height = 40 if width <= 560 else 24
                    for el in measured["samples"]:
                        if el["h"] != control_height:
                            errors.append(f"{width}px {name}: {el['selector']} height {el['h']} != {control_height}")
                    for el in measured["inline"]:
                        if el["whiteSpace"] != "nowrap":
                            errors.append(f"{width}px {name}: {el['selector']} wraps: {el}")
                    if width >= 1440:
                        for h in measured["cards"]:
                            if h != 80:
                                errors.append(f"{width}px {name}: KPI height {h} != 80")
                    if name == "users":
                        for h in measured["tabHeights"]:
                            if h != 24:
                                errors.append(f"{width}px users: segmented tab {h} != 24")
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
