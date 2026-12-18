"""Shared rendered button and pagination geometry regression coverage."""

from collections import Counter
from pathlib import Path


CSS_ROOT = Path(__file__).resolve().parents[2] / "web/static/css"


# Shared by the existing shell, embedded-document and per-modal inventories.
# DOMRect measures border-box distance; computed gap alone misses margins.
BUTTON_GAP_INVENTORY = r"""root => {
    const action = 'button, input[type=button], input[type=submit], a[role=button], a.btn-xs, a.btn-xxs, a.btn-primary, a.ui-icon-button, summary.ui-more-trigger';
    const visible = el => {
        const r = el.getBoundingClientRect(), c = getComputedStyle(el);
        return r.width > 0 && r.height > 0 && c.visibility === 'visible';
    };
    const locate = el => {
        const parts = [];
        for (let node = el; node && node !== document.body; node = node.parentElement) {
            if (node.id) { parts.unshift('#' + CSS.escape(node.id)); break; }
            const siblings = node.parentElement ? [...node.parentElement.children].filter(x => x.tagName === node.tagName) : [node];
            parts.unshift(node.tagName.toLowerCase() + ':nth-of-type(' + (siblings.indexOf(node) + 1) + ')');
            if (node === root) break;
        }
        return parts.join(' > ');
    };
    const describe = el => {
        const r = el.getBoundingClientRect(), c = getComputedStyle(el);
        return {selector:locate(el), id:el.id, classes:String(el.className),
            label:(el.getAttribute('aria-label') || el.innerText || el.value || '').trim().slice(0,60),
            rect:{left:r.left,right:r.right,top:r.top,bottom:r.bottom,width:r.width,height:r.height},
            margin:{left:c.marginLeft,right:c.marginRight,top:c.marginTop,bottom:c.marginBottom},
            inlineStyle:el.getAttribute('style') || '', disabled:!!el.disabled};
    };
    const nodes = [...root.querySelectorAll(action)];
    const parents = new Set(nodes.map(el => el.parentElement));
    // A details/summary action is one flex item beside ordinary buttons.
    for (const node of nodes) if (node.matches('summary.ui-more-trigger') && node.parentElement.matches('details')) {
        parents.add(node.parentElement.parentElement);
    }
    const ordinary = '.ui-action-group,.ui-toolbar-actions,.ui-workspace-toolbar,.workspace-actions,.page-header-actions,.modal-window-header-actions,.tech-header-actions,.modal-buttons,.modal-footer,.modal-actions,.tech-dialog-footer,.modal-minimized-chip,.suite-download-row,.suite-browser-actions,.plan-step-actions,.adb-button-frame,.vnc-button-frame,.vpn-btn-frame,.test-btn-frame,.aoa-inline-actions,.aoa-screen-actions,.aoa-screen-toolbar,.file-browser-nav-actions';
    const groups = [], histogram = {};
    let pairs = 0, checked = 0, violations = 0, review = 0;
    for (const parent of parents) {
        if (!parent || !root.contains(parent)) continue;
        const css = getComputedStyle(parent);
        const children = [...parent.children].filter(visible);
        const controls = children.map(el => el.matches(action) ? el :
            el.matches('details') ? el.querySelector(':scope > summary.ui-more-trigger') : null);
        if (controls.filter(Boolean).length < 2) continue;
        const segmented = parent.matches('.ui-segmented,.workspace-tabs,.task-wizard-steps') ||
            !!parent.closest('.ui-segmented') && controls.every(el => !el || el.matches('button'));
        const table = parent.matches('.ui-table-actions,.aoa-command-actions') || !!parent.closest('td');
        const role = segmented ? 'segmented' : table ? 'table' : parent.matches(ordinary) ? 'ordinary' : 'unclassified';
        const expected = {segmented:0,table:4,ordinary:8}[role] ?? null;
        const records = [];
        for (let i = 1; i < controls.length; i++) {
            const a = controls[i-1], b = controls[i];
            if (!a || !b || !visible(a) || !visible(b)) continue;
            const ar = a.getBoundingClientRect(), br = b.getBoundingClientRect();
            const overlapY = Math.min(ar.bottom,br.bottom) - Math.max(ar.top,br.top);
            const overlapX = Math.min(ar.right,br.right) - Math.max(ar.left,br.left);
            const vertical = css.flexDirection.startsWith('column');
            const sameLine = vertical ? overlapX > 0.5 : overlapY > 0.5;
            const gap = sameLine ? (vertical ? Math.max(ar.top,br.top)-Math.min(ar.bottom,br.bottom)
                : Math.max(ar.left,br.left)-Math.min(ar.right,br.right)) : null;
            const computed = vertical ? css.rowGap : css.columnGap;
            const distributed = /space-between|space-around|space-evenly/.test(css.justifyContent);
            const status = gap === null ? 'wrapped' : expected === null || distributed ? 'review'
                : Math.abs(gap-expected) <= 0.5 ? 'pass' : 'mismatch';
            const record = {first:describe(a),second:describe(b),axis:vertical?'vertical':'horizontal',
                actual:gap,expected,computed,status,distributed};
            records.push(record);
            pairs++;
            if (status === 'pass' || status === 'mismatch') checked++;
            if (status === 'mismatch') violations++;
            if (status === 'review') review++;
            if (gap !== null) {
                const key = String(Math.round(gap * 100)/100);
                histogram[key] = (histogram[key] || 0) + 1;
            }
        }
        groups.push({selector:locate(parent), classes:String(parent.className), role, expected,
            display:css.display, flexDirection:css.flexDirection, flexWrap:css.flexWrap,
            justify:css.justifyContent, columnGap:css.columnGap,rowGap:css.rowGap,
            inlineStyle:parent.getAttribute('style') || '',
            visibleActions:controls.filter(Boolean).length, pairs:records});
    }
    return {route:location.pathname, viewport:{width:innerWidth,height:innerHeight},
        totalActions:nodes.length, visibleActions:nodes.filter(visible).length,
        hiddenActions:nodes.filter(el=>!visible(el)).length, groups,pairs,checked,violations,review,histogram};
}"""


def summarize_button_gaps(states):
    """Aggregate measurements, distinguishing unexercised states from passing pairs."""
    totals = Counter()
    distances = Counter()
    findings = []
    coverage = []
    for state, sample in states:
        totals.update({key: sample[key] for key in (
            "totalActions", "visibleActions", "hiddenActions", "pairs", "checked", "violations", "review",
        )})
        distances.update(sample["histogram"])
        coverage.append({"state": state, "route": sample["route"], "viewport": sample["viewport"],
                         "pairs": sample["pairs"], "checked": sample["checked"],
                         "coverage": "sampled" if sample["pairs"] else "no-adjacent-actions"})
        for group in sample["groups"]:
            for pair in group["pairs"]:
                totals["status_" + pair["status"]] += 1
                if pair["status"] in {"mismatch", "review"}:
                    findings.append({"state": state, "route": sample["route"],
                                     "viewport": sample["viewport"], "parent": group["selector"],
                                     "classes": group["classes"], "role": group["role"], **pair})
    return {"totals": dict(totals), "distances": dict(distances),
            "coverage": coverage, "findings": findings}


class ButtonGeometryMixin:
    def test_button_gap_inventory_distinguishes_margin_and_wrapping(self):
        page = self.new_page()
        try:
            page.set_content("""
                <style>
                  .ui-action-group {display:flex;gap:8px}
                  .ui-table-actions {display:flex;gap:4px}
                  .ui-segmented {display:flex;gap:0}
                  button {width:48px;height:24px;margin:0}
                  #wrap {width:50px;flex-wrap:wrap}
                  #bad button+button {margin-left:3px}
                </style>
                <div id="normal" class="ui-action-group"><button>A</button><button>B</button></div>
                <div id="table" class="ui-table-actions"><button>A</button><button>B</button></div>
                <div id="segments" class="ui-segmented"><button>A</button><button>B</button></div>
                <div id="bad" class="ui-action-group"><button>A</button><button>B</button></div>
                <div id="wrap" class="ui-action-group"><button>A</button><button>B</button></div>
                <div id="unknown"><button>A</button><button>B</button></div>
                <div class="ui-action-group" hidden style="display:none"><button>A</button><button>B</button></div>
            """)
            sample = page.locator("body").evaluate(BUTTON_GAP_INVENTORY)
            by_id = {group["selector"]: group["pairs"][0] for group in sample["groups"]}
            for key, gap in (("#normal", 8), ("#table", 4), ("#segments", 0)):
                self.assertEqual(by_id[key]["actual"], gap)
                self.assertEqual(by_id[key]["status"], "pass")
            self.assertEqual(by_id["#bad"]["actual"], 11)
            self.assertEqual(by_id["#bad"]["computed"], "8px")
            self.assertEqual(by_id["#bad"]["status"], "mismatch")
            self.assertEqual(by_id["#wrap"]["status"], "wrapped")
            self.assertEqual(by_id["#unknown"]["status"], "review")
            self.assertEqual(sample["hiddenActions"], 2)
            self.assertEqual(sample["violations"], 1)
            summary = summarize_button_gaps([("fixture", sample)])
            self.assertEqual(summary["totals"]["status_mismatch"], 1)
            self.assertEqual(summary["totals"]["status_wrapped"], 1)
            self.assertEqual(summary["distances"]["11"], 1)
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
                <button id="shared-emoji" class="btn-xs" data-busy-size="icon"><span class="ui-icon ui-icon--emoji" aria-hidden="true">🔄</span> 刷新设备</button>
                <button id="emoji-only" class="ui-icon-button ui-icon-button--dense" aria-label="刷新"><span class="ui-icon ui-icon--emoji" aria-hidden="true">🔄</span></button>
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
                             "#svg-leading", "#svg-trailing", "#icon-only", "#shared-emoji", "#emoji-only"):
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
