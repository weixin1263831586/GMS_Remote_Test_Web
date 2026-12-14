"""Shared rendered button and pagination geometry regression coverage."""

from pathlib import Path


CSS_ROOT = Path(__file__).resolve().parents[2] / "web/static/css"


class ButtonGeometryMixin:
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
