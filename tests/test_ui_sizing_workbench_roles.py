"""Workbench role adoption and design-token derivation contracts.

从 test_ui_sizing_contract.py 按职责拆出：迁移后的工作台公共角色
与共享焦点环、设计令牌单向派生契约。断言原样迁移，未放宽。
"""

import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CSS = ROOT / "web/static/css"


def test_compact_workbench_consumers_use_shared_roles():
    """Do not restore the removed independent geometry in migrated workspaces."""
    consumers = {
        "web/shell/pages/api-docs.html": ("api-category-toolbar ui-panel-frame ui-workspace-toolbar ui-workspace-toolbar--filter",),
        "web/shell/pages/report-analysis.html": ("report-failure-heading ui-workspace-toolbar ui-workspace-toolbar--filter ui-panel-frame",),
        "web/static/js/pages/report-failure-workbench.js": ("report-detail-heading ui-workspace-toolbar ui-workspace-divider", "report-failure-action ui-workspace-control"),
        "web/shell/pages/apk-analysis.html": ("apk-file-tabs workspace-tabs workspace-tabs--files", "apk-source-tree-heading ui-workspace-toolbar ui-workspace-divider"),
        "web/static/js/pages/apk-analysis.js": ("apk-file-tab workspace-tab",),
        "features/automation/ui/page.html": (
            "build-log-toolbar ui-workspace-toolbar ui-workspace-toolbar--filter",
            "ui-panel-heading ui-workspace-toolbar ui-workspace-toolbar--filter ui-workspace-divider",
            "ui-workspace-toolbar ui-workspace-divider",
        ),
        "features/cluster/ui/dash-charts.js": ("dash-trend-tabs ui-workspace-toolbar ui-workspace-toolbar--filter", "dash-gauges-host-tabs ui-workspace-toolbar ui-workspace-toolbar--filter"),
        "features/redmine/ui/page.html": ("daily-brief-toolbar ui-workspace-toolbar ui-workspace-toolbar--filter",),
    }
    for path, roles in consumers.items():
        content = (ROOT / path).read_text(encoding="utf-8")
        for role in roles:
            assert role in content, (path, role)
    layout = (CSS / "common-layout.css").read_text(encoding="utf-8")
    assert "#tools-scroll-container" not in layout
    scenes = (CSS / "architecture-scenes.css").read_text(encoding="utf-8")
    assert ".architecture-v2 main{padding:" not in scenes

def test_apk_workbench_has_no_private_navigation_geometry():
    markup = (ROOT / "web/shell/pages/apk-analysis.html").read_text(encoding="utf-8")
    script = (ROOT / "web/static/js/pages/apk-analysis.js").read_text(encoding="utf-8")
    for role in ("ui-workspace-grid--navigation", "ui-workspace-resizable--stack-900",
                 "components/workspace-resizer.html", "ui-sidebar-list", "ui-workspace-disclosure",
                 "ui-file-preview ui-workspace-scroll", "workspace-tabs--files"):
        assert role in markup
    assert "GmsWorkspaceTabs.bind" in script
    assert "initApkSourceResizer" not in script
    assert "apk_source_tree_width" not in script
    for filename in ("apk-workbench.css", "apk-analysis.css", "common-page.css", "other-workspaces.css"):
        source = (CSS / filename).read_text(encoding="utf-8")
        assert "--apk-source-tree-width" not in source
        assert ".apk-source-layout" not in source
        assert ".apk-source-resizer" not in source
    assert "GmsWorkspaceTabs.bind" in (ROOT / "features/gms/radar/ui/page.js").read_text(encoding="utf-8")


def test_embedded_primary_tabs_have_one_shared_keyboard_owner():
    for filename in ("features/automation/ui/page.js", "features/cluster/ui/page.js",
                     "features/devices/ui/page.js", "features/gerrit/ui/page.js",
                     "features/redmine/ui/core.js", "web/static/js/pages/architecture-view.js"):
        source = (ROOT / filename).read_text(encoding="utf-8")
        assert "GmsWorkspaceTabs.navigate" not in source, filename
        secondary_tabs = {
            "features/cluster/ui/page.js": "GmsWorkspaceTabs.bind(clusterJobDetailTabs)",
            "features/automation/ui/page.js": "GmsWorkspaceTabs.bind(qs('ats-run-tabs'))",
        }
        if filename in secondary_tabs:
            # Secondary detail sub-tabs own only their local segmented strip.
            assert source.count("GmsWorkspaceTabs.bind(") == 1, filename
            assert secondary_tabs[filename] in source, filename
        else:
            assert "GmsWorkspaceTabs.bind(" not in source, filename
        assert not re.search(r"Arrow(?:Left|Right|Up|Down)", source), filename
    for filename in ("features/redmine/ui/page.html", "features/gerrit/ui/page.html"):
        source = (ROOT / filename).read_text(encoding="utf-8")
        assert not re.search(r'data-keydown="\w+TabKeydown"', source), filename
    embedded = (ROOT / "web/static/js/embedded-workspace.js").read_text(encoding="utf-8")
    assert embedded.count("listen(document, 'keydown'") == 1
    assert "GmsWorkspaceTabs?.handlePrimaryKeydown" in embedded
    shared = (ROOT / "web/static/js/workspace-tabs.js").read_text(encoding="utf-8")
    assert "function handlePrimaryKeydown(" in shared
    assert "function activePrimaryTab(" in shared
    assert "function reconcileSelection(" in shared


def test_shared_button_focus_ring_has_one_visual_owner():
    """Reject local button focus outlines; retain non-button and tab behavior."""
    selector = ':where(button, [role="button"], input:is([type=button],[type=submit],[type=reset],[type=image]))'
    theme = (CSS / "theme.css").read_text(encoding="utf-8")
    match = re.search(re.escape(selector) + r":focus-visible\s*\{([^}]*)\}", theme)
    assert match, "Missing shared button focus ring"
    assert "outline: 2px solid var(--primary-light);" in match[1]
    assert "outline-offset: -2px;" in match[1]
    assert theme.count(selector + ":focus-visible") == 1
    guard = ":not(" + selector + ")"
    sources = list(CSS.rglob("*.css")) + list((ROOT / "features").glob("**/ui/*.css"))
    sources += list((ROOT / "features").glob("**/ui/*.html"))
    sources += list((ROOT / "web").glob("**/*.html"))
    physical_button = re.compile(
        r'(?<![\w-])button(?![\w-])|\[role\s*=\s*["\']?button|'
        r'\[type\s*=\s*["\']?(?:button|submit|reset|image)\b|'
        r'\.(?:btn-[\w-]+|[\w-]*-button|modal-close|password-visibility-toggle|'
        r'notification-item|ui-ctrl-el|report-failure-select|audit-integrity-check|'
        r'audit-disk-stat-action|table-detail-link|tech-upload-zone)\b'
    )
    for path in sources:
        if path == CSS / "theme.css":
            continue
        content = path.read_text(encoding="utf-8")
        if path.suffix == ".html":
            content = "\n".join(re.findall(r"<style\b[^>]*>(.*?)</style>", content, re.S | re.I))
        content = re.sub(r"/\*.*?\*/", "", content, flags=re.S)
        for selectors, declarations in re.findall(r"([^{}]+)\{([^{}]*)\}", content):
            if ":focus" not in selectors or not re.search(r"\boutline(?:-offset|-width|-style|-color)?\s*:", declarations):
                continue
            # Check each top-level selector independently; a guarded field
            # selector must not excuse an unguarded button in the same rule.
            depth = 0
            start = 0
            parts = []
            for index, char in enumerate(selectors):
                if char in "([":
                    depth += 1
                elif char in ")]":
                    depth -= 1
                elif char == "," and depth == 0:
                    parts.append(selectors[start:index])
                    start = index + 1
            parts.append(selectors[start:])
            for part in parts:
                if guard in part:
                    continue
                assert not physical_button.search(part), (str(path), part.strip())
    # A workspace tab uses the existing selected underline instead of a second frame.
    tabs = (CSS / "workspace-tabs.css").read_text(encoding="utf-8")
    assert re.search(r"\.workspace-tabs > \.workspace-tab:focus-visible\s*\{[^}]*outline:\s*none", tabs)


def test_design_tokens_have_no_circular_reference():
    """Token 只能沿基础值 → 语义 → 组件单向派生。

    ``var()`` 循环会让两端都退化成 inherit/initial，浏览器里表现为尺寸或颜色
    随机丢失而不是报错，因此用静态依赖图在提交前拦住。
    """
    import collections

    declaration = re.compile(r"(--[a-zA-Z0-9_-]+)\s*:\s*([^;{}]+);")
    reference = re.compile(r"var\(\s*(--[a-zA-Z0-9_-]+)")
    graph: dict[str, set[str]] = collections.defaultdict(set)
    declared_in: dict[str, str] = {}
    for path in sorted(CSS.rglob("*.css")):
        text = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.S)
        for name, value in declaration.findall(text):
            declared_in.setdefault(name, str(path.relative_to(ROOT)))
            graph[name].update(reference.findall(value))

    GREY, BLACK = 1, 2
    state: dict[str, int] = collections.defaultdict(int)
    cycles: list[str] = []

    def walk(node: str, stack: list[str]) -> None:
        state[node] = GREY
        stack.append(node)
        for target in sorted(graph.get(node, ())):
            if state[target] == GREY:
                cycles.append(" -> ".join([*stack[stack.index(target):], target]))
            elif state[target] != BLACK:
                walk(target, stack)
        stack.pop()
        state[node] = BLACK

    for name in sorted(graph):
        if state[name] != BLACK:
            walk(name, [])
    assert not cycles, f"circular design tokens: {cycles[:5]}"
