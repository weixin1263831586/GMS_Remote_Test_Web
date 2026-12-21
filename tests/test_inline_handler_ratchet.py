"""Inline 事件处理器棘轮（CSP 收紧前置门禁）。

生产严格 CSP（bootstrap/application.py ``_STRICT_CSP``）的
``script-src`` 已不含 ``'unsafe-inline'``（noVNC 代理页与套件 HTML
预览各用专用放宽策略）；本测试防止 inline handler 回流导致 CSP 重新放宽。

本测试是收敛棘轮：每个文件的 inline handler 数量不得超过当前基线，
且已清零的文件不得回退。基线只减不增，防止 CSP 重新放宽。

已归零（默认上限 0 防回退）：web/static/js、web/shell 与全部 features/**/ui
嵌入式页面——均已通过 act-bridge（web/static/js/shell/act-bridge.js）完成
事件委托迁移，基线全部清零，任何新增 inline handler 直接触发违规。
"""

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

# 只匹配 HTML 属性形态的 inline handler（onxxx="..." / onxxx='...'）。
# JS 里的 ``el.onclick = ...`` 属性赋值不受 CSP 限制，不在此门禁范围。
# 事件名覆盖 act-bridge（web/static/js/shell/act-bridge.js）支持的全集，
# 防止新事件名（如 keypress/toggle）绕过门禁却仍触发 CSP。
INLINE_HANDLER_RE = re.compile(
    r"\bon(?:click|change|input|submit|keydown|keyup|keypress|load|error|"
    r"mouseover|mouseout|focus|blur|dblclick|dragstart|dragend|dragover|"
    r"dragenter|drop|toggle|contextmenu|scroll)\s*=\s*[\"']"
)

# web/static/js 树：已全部归零，无基线条目——任何新增直接违规。
STATIC_JS_BASELINE: dict[str, int] = {}

# 嵌入式 UI 树：已全部归零，空基线防回退（全量扫描 features/**/ui/**/*.{html,js}）。
EMBEDDED_BASELINE: dict[str, int] = {}

# shell.html：已全部迁移归零（act-bridge 事件委托），无基线条目。
SHELL_BASELINE: dict[str, int] = {}

_ALL_BASELINES = {**STATIC_JS_BASELINE, **EMBEDDED_BASELINE, **SHELL_BASELINE}


def _scan(paths, baseline: dict[str, int]) -> list[str]:
    offenders = []
    for path, relative in paths:
        count = len(
            INLINE_HANDLER_RE.findall(
                path.read_text(encoding="utf-8", errors="ignore")
            )
        )
        limit = baseline.get(relative, 0)
        if count > limit:
            offenders.append(
                f"{relative}: {count} inline handlers (baseline {limit})"
            )
    return offenders


class InlineHandlerRatchetTests(unittest.TestCase):
    def test_static_js_inline_handlers_within_baseline(self):
        js_dir = ROOT / "web/static/js"
        paths = [
            (path, str(path.relative_to(ROOT)))
            for path in sorted(js_dir.rglob("*.js"))
            if "vendor" not in path.parts
        ]
        self.assertEqual(_scan(paths, STATIC_JS_BASELINE), [])

    def test_embedded_ui_inline_handlers_within_baseline(self):
        features_dir = ROOT / "features"
        paths = [
            (path, str(path.relative_to(ROOT)))
            for suffix in ("*.html", "*.js")
            for path in sorted(features_dir.rglob(suffix))
            if "tests" not in path.parts and "ui" in path.parts
        ]
        self.assertTrue(paths, "expected embedded UI assets under features/**/ui")
        self.assertEqual(_scan(paths, EMBEDDED_BASELINE), [])

    def test_shell_html_inline_handlers_within_baseline(self):
        paths = [(path, str(path.relative_to(ROOT))) for path in sorted((ROOT / "web/shell").rglob("*.html"))]
        self.assertEqual(_scan(paths, SHELL_BASELINE), [])

    def test_baseline_entries_still_exist(self):
        """基线里的文件必须存在，防止例外条目腐化。"""

        missing = [
            relative
            for relative in _ALL_BASELINES
            if not (ROOT / relative).is_file()
        ]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
