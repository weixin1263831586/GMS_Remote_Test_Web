"""Layout gate for the tools/ directory.

tools/ 是外部工具与项目维护脚本的存放地（见 tools/README.md）：

* 一级目录只允许第三方/独立维护工具；
* 项目自维护的 .py/.sh 必须收进 tools/scripts/<category>/；
* tools/scripts 下的 .py/.sh 只能按白名单分类目录组织。

门禁目的：Agent/开发者新增维护脚本时不再往 tools/ 根目录扔散文件。
"""
from __future__ import annotations

import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "tools"
WEB = ROOT / "web"

_CSS = WEB / "static" / "css" / "common-layout.css"
_INLINE_GRID_ON_TOOLS_GRID = re.compile(
    r'tools-grid["\'][^>]*style="[^"]*grid-template-columns'
    r'|(?:style\.cssText\s*=\s*[`"\'][^`"\']*)grid-template-columns(?=[^`"\']*[;`"\'])',
    re.IGNORECASE,
)
_JS_OR_HTML_SUFFIXES = {".js", ".html"}

ALLOWED_TOP_LEVEL_DIRS = {
    "GMS-Host-Tools",
    "adbproxy-rs",
    "android-internals-wiki",
    "gms-worker-native",
    "jadx",
    "scripts",
    "tesseract",
    "upgrade_tool",
    "usbip",
}

ALLOWED_SCRIPT_CATEGORIES = {
    "_common.py",
    "agent",
    "docs",
    "maintenance",
    "testing",
    "utilities",
}

PROJECT_SCRIPT_SUFFIXES = {".py", ".sh"}


def test_tools_root_contains_no_project_scripts():
    """tools/ 根目录不得直接放置项目维护脚本（.py/.sh）。"""
    forbidden = [
        entry
        for entry in TOOLS.iterdir()
        if entry.is_file() and entry.suffix in PROJECT_SCRIPT_SUFFIXES
    ]
    assert forbidden == [], (
        "project-maintained scripts must live under tools/scripts/<category>/, "
        f"found at tools/ root: {sorted(p.name for p in forbidden)}"
    )


def test_tools_root_directories_are_allowlisted():
    """一级目录须在白名单内，新增第三方工具目录时同步更新本测试与 README。"""
    unexpected = [
        entry.name
        for entry in TOOLS.iterdir()
        if entry.is_dir() and entry.name not in ALLOWED_TOP_LEVEL_DIRS
    ]
    assert unexpected == [], (
        "unexpected top-level directory under tools/ "
        f"{sorted(unexpected)}; update tools/README.md and "
        "ALLOWED_TOP_LEVEL_DIRS deliberately"
    )


def test_tools_scripts_only_contains_known_categories():
    """tools/scripts/ 只允许白名单分类目录与共享 _common.py（忽略缓存目录）。"""
    unexpected = [
        entry.name
        for entry in (TOOLS / "scripts").iterdir()
        if entry.name not in ALLOWED_SCRIPT_CATEGORIES
        and not (entry.is_dir() and entry.name == "__pycache__")
    ]
    assert unexpected == [], (
        f"unexpected entries under tools/scripts/: {sorted(unexpected)}; "
        "add a categorized subdirectory, not loose files"
    )


def test_scripts_import_shared_repo_root_helper():
    """分类脚本定位 repo root 必须走 _common.find_repo_root，禁止 parents[N] 硬编码。"""
    offenders: list[str] = []
    for script in (TOOLS / "scripts").rglob("*.py"):
        text = script.read_text(encoding="utf-8")
        if "Path(__file__)" not in text:
            continue
        if "_common" in text:
            continue
        if ".parents[" in text or "parent.parent" in text:
            offenders.append(str(script.relative_to(ROOT)))
    assert offenders == [], (
        "resolve the repo root via tools/scripts/_common.find_repo_root "
        f"instead of hardcoded parents hops: {offenders}"
    )


def test_third_party_tool_dirs_have_provenance_manifest():
    """usbip 模式：每个第三方工具目录必须自带 <name>.provenance.json 溯源清单。

    清单集中记录 fork/upstream URL、锁定版本与更新方式；上游同名清单
    （如 usbipd.provenance.json 之于 usbip）按工件命名。
    """
    import json

    for directory, manifest_name in (
        ("usbip", "usbipd.provenance.json"),
        ("adbproxy-rs", "adbproxy-rs.provenance.json"),
        ("jadx", "jadx.provenance.json"),
    ):
        manifest = TOOLS / directory / manifest_name
        assert manifest.is_file(), f"缺少溯源清单: {manifest}"
        entry = json.loads(manifest.read_text(encoding="utf-8"))
        for field in ("source", "upstream", "update_procedure"):
            assert entry.get(field), (
                f"{manifest_name}: missing required field {field!r}"
            )
        assert entry["source"].startswith("https://"), (
            f"{manifest_name}: source must be a URL"
        )


def test_third_party_tool_dirs_track_artifacts_only():
    """usbip 模式：第三方工具目录提交到 git 的只允许白名单工件。

    源码/上游文档属于本地 clone 或上游仓库，被 .gitignore 排除；意外
    入库时本测试立即失败。
    """
    import fnmatch
    import subprocess

    allowed_patterns = {
        "tools/usbip/": ("usbipd", "usbipd.provenance.json"),
        "tools/adbproxy-rs/": (
            "adbproxy-rs.provenance.json",
            "dist/*",
        ),
        "tools/jadx/": (
            "jadx.provenance.json",
            "LICENSE",
            "NOTICE",
        ),
    }
    for prefix, patterns in allowed_patterns.items():
        tracked = subprocess.run(
            ["git", "ls-files", prefix],
            cwd=ROOT, capture_output=True, text=True, check=True,
        ).stdout.split()
        unexpected = sorted(
            path
            for path in tracked
            if not any(
                fnmatch.fnmatch(path, f"{prefix}{pattern}")
                for pattern in patterns
            )
        )
        assert unexpected == [], (
            f"usbip 模式下 {prefix} 只允许提交 {patterns}，"
            f"意外入库: {unexpected}"
        )


def test_vpn_proxy_card_uses_existing_builtin_link_contract():
    js = (WEB / "static" / "js" / "shell" / "utility-tools.js").read_text(
        encoding="utf-8"
    )
    assert "'常用工具': [" in js
    assert "title: 'vpn-proxy'" in js
    assert "icon: '🌐'" in js
    assert "action: 'openVpnProxyPanel'" in js
    assert "url: 'https://github.com/weixin1263831586/vpn-proxy'" not in js
    assert "builtin_id: 'builtin-vpn-proxy'" in js
    # The card invokes the GMS management modal, not a GitHub URL opener.
    assert "'openWeeklyReport', 'shareFirmware', 'openVpnProxyPanel'" in js
    assert "data-builtin-action=" in js


def test_tools_grid_columns_have_single_source_of_truth():
    css = _CSS.read_text(encoding="utf-8")
    rules = [
        rule for rule in re.findall(r"\.tools-grid\s*\{([^}]*)\}", css)
        if re.search(r"\b(?:grid-template-columns|gap)\s*:", rule)
    ]
    assert len(rules) == 1, "工具网格只允许一个布局定义，不按视口覆盖列宽"
    assert re.search(
        r"grid-template-columns:\s*repeat\(auto-fill, min\(100%, 120px\)\);",
        rules[0],
    )
    assert re.search(r"gap:\s*var\(--ui-spacing-sm\);", rules[0])
    card = re.search(r"\.tool-card\s*\{([^}]*)\}", css)
    assert card and not re.search(r"\b(?:max-)?width\s*:", card.group(1)), (
        "卡片宽度由网格列统一决定，禁止卡片缩窄后产生额外间距"
    )


def test_no_inline_grid_styles_on_tools_grid_elements():
    offenders: list[str] = []
    for base in (WEB / "static" / "js", WEB / "shell"):
        for path in base.rglob("*"):
            if path.suffix.lower() not in _JS_OR_HTML_SUFFIXES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if _INLINE_GRID_ON_TOOLS_GRID.search(text):
                offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, (
        "tools-grid 禁止内联 grid 样式（列数只由 .tools-grid 类控制）: "
        + ", ".join(offenders)
    )


def test_shared_tools_and_websites_cards_use_square_dimensions():
    renderer = (WEB / "static" / "js" / "shell" / "tools-render.js").read_text(
        encoding="utf-8"
    )
    # Both pages use the same persistent bottom action, outside the grid scroll.
    page_body = (WEB / "shell" / "components" / "tools-page-body.html").read_text(
        encoding="utf-8"
    )
    for page in ("tools.html", "websites.html"):
        source = (WEB / "shell" / "pages" / page).read_text(encoding="utf-8")
        assert "tools-header-add" not in source
        assert "tools-page-body.html" in source
    # The footer keeps its role class; shared scroll roles may extend the list.
    assert re.search(r'class="tools-footer\b', page_body)
    assert 'data-tools-add' in page_body
    css = _CSS.read_text(encoding="utf-8")
    card = re.search(r"\.tool-card\s*\{([^}]*)\}", css)
    assert card and re.search(r"aspect-ratio:\s*1 / 1;", card.group(1))
    assert re.search(r"min-height:\s*0;", card.group(1))
    actions = re.search(r"\.tool-card > \.tool-actions\s*\{([^}]*)\}", css)
    assert actions and re.search(r"flex-wrap:\s*nowrap;", actions.group(1))
    assert re.search(r"justify-content:\s*center;", actions.group(1))
    assert "grid-template-columns" not in actions.group(1)
    assert "tool-actions ui-action-group" in renderer
    assert re.search(
        r"\.tool-actions :is\(\.act-edit, \.act-danger\)\s*\{[^}]*"
        r"width:\s*var\(--ui-control-height-dense\);", css,
    )
    assert re.search(r"\.tool-icon\s*\{[^}]*width:\s*40px;[^}]*height:\s*40px;", css)
    assert "tool-card ui-card" in renderer
    assert "aspect-ratio:" not in renderer
    assert "min-height: 118px;" not in renderer


def test_proxy_windows_icon_matches_tailscale_brand_svg():
    tailscale = (WEB / "shell" / "dialogs" / "tailscale-info.html").read_text(
        encoding="utf-8"
    )
    proxy = (WEB / "shell" / "dialogs" / "vpn-proxy.html").read_text(
        encoding="utf-8"
    )
    windows_path = "M3 6.5 14.1 5v10H3zM16 4.7 29 3v12H16z"
    assert windows_path in tailscale
    assert windows_path in proxy
    assert "🪟" not in proxy


def test_deleted_builtin_categories_are_not_recreated_automatically():
    js = (WEB / "static" / "js" / "shell" / "utility-tools.js").read_text(
        encoding="utf-8"
    )
    assert "gms_utility_tools_hidden_categories" in js
    assert "if (hiddenCategories.has(category)) return;" in js
    assert "ut_setCategoryHidden(cat, true)" in js
    assert "ut_setCategoryHidden(name, false)" in js
    assert "if (wasHidden) ut_ensureBuiltInTools()" in js
