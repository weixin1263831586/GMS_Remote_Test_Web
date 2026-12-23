"""Enforce the single shared color theme across all production UI assets."""
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
CSS = ROOT / "web/static/css"
THEME = CSS / "theme.css"

HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
FUNC_COLOR_RE = re.compile(
    r"\b(?:rgba?|hsla?|oklch|oklab|lab|lch|hwb)\s*\([^)]+\)",
    re.IGNORECASE,
)
SVG_FAVICON_ARTWORK = frozenset({
    "web/static/favicon.svg",
    "web/static/icons/automation-icon.svg",
    "web/static/icons/gerrit-icon.svg",
    "web/static/icons/redmine-icon.svg",
    "web/static/icons/site-default.svg",
})
PYTHON_OUTBOUND_EMAIL_FILES = frozenset({
    "features/gms/radar/notifications.py",
})
JS_COLOR_ASSIGN_RE = re.compile(
    r"(?:\.(?:color|backgroundColor|borderColor|fillStyle|strokeStyle)\s*=\s*|"
    r"style\s*=\s*[`'\"][^`'\"]*(?:color|background|border|fill|stroke)\s*:\s*)"
    r"(['\"]?)([a-zA-Z]+)\1",
    re.IGNORECASE,
)
SVG_ATTR_COLOR_RE = re.compile(r"""\b(?:fill|stroke|stop-color)\s*=\s*(['"])([^'"]+)\1""", re.IGNORECASE)
NAMED_COLORS = frozenset({
    "aliceblue", "antiquewhite", "aqua", "aquamarine", "azure", "beige", "bisque",
    "black", "blanchedalmond", "blue", "blueviolet", "brown", "burlywood",
    "cadetblue", "chartreuse", "chocolate", "coral", "cornflowerblue", "cornsilk",
    "crimson", "cyan", "darkblue", "darkcyan", "darkgoldenrod", "darkgray",
    "darkgreen", "darkgrey", "darkkhaki", "darkmagenta", "darkolivegreen",
    "darkorange", "darkorchid", "darkred", "darksalmon", "darkseagreen",
    "darkslateblue", "darkslategray", "darkslategrey", "darkturquoise",
    "darkviolet", "deeppink", "deepskyblue", "dimgray", "dimgrey", "dodgerblue",
    "firebrick", "floralwhite", "forestgreen", "fuchsia", "gainsboro",
    "ghostwhite", "gold", "goldenrod", "gray", "green", "greenyellow", "grey",
    "honeydew", "hotpink", "indianred", "indigo", "ivory", "khaki", "lavender",
    "lavenderblush", "lawngreen", "lemonchiffon", "lightblue", "lightcoral",
    "lightcyan", "lightgoldenrodyellow", "lightgray", "lightgreen", "lightgrey",
    "lightpink", "lightsalmon", "lightseagreen", "lightskyblue", "lightslategray",
    "lightslategrey", "lightsteelblue", "lightyellow", "lime", "limegreen",
    "linen", "magenta", "maroon", "mediumaquamarine", "mediumblue",
    "mediumorchid", "mediumpurple", "mediumseagreen", "mediumslateblue",
    "mediumspringgreen", "mediumturquoise", "mediumvioletred", "midnightblue",
    "mintcream", "mistyrose", "moccasin", "navajowhite", "navy", "oldlace",
    "olive", "olivedrab", "orange", "orangered", "orchid", "palegoldenrod",
    "palegreen", "paleturquoise", "palevioletred", "papayawhip", "peachpuff",
    "peru", "pink", "plum", "powderblue", "purple", "rebeccapurple", "red",
    "rosybrown", "royalblue", "saddlebrown", "salmon", "sandybrown", "seagreen",
    "seashell", "sienna", "silver", "skyblue", "slateblue", "slategray",
    "slategrey", "snow", "springgreen", "steelblue", "tan", "teal", "thistle",
    "tomato", "turquoise", "violet", "wheat", "white", "whitesmoke", "yellow",
    "yellowgreen",
})
COLOR_PROPERTIES = frozenset({
    "color", "background", "background-color", "border", "border-color",
    "border-top", "border-right", "border-bottom", "border-left",
    "border-top-color", "border-right-color", "border-bottom-color",
    "border-left-color", "outline", "outline-color", "fill", "stroke",
    "box-shadow", "text-shadow", "stop-color", "caret-color", "accent-color",
    "scrollbar-color", "filter",
})
MASK_PROPERTIES = frozenset({"mask", "-webkit-mask", "mask-image", "-webkit-mask-image"})
# Runtime geometry/slot variables injected dynamically via inline style attributes.
RUNTIME_INJECTED_VARS = frozenset({
    "--agent-image-ratio",
    "--bar-color",
    "--daily-brief-modal-top",
    "--dot",
    "--kb-indent",
    "--line-color",
    "--meter-width",
    "--modal-z-index",
    "--page-header-row-height",
    "--progress",
    "--ui-compound-height",
    "--ui-dialog-button-height",
    "--ui-dialog-button-min-height",
    "--ui-field-content-inset",
    "--ui-field-leading-inset",
    "--ui-select-add-min-width",
    "--ui-workspace-detail-columns",
    "--worker-popover-left",
    "--worker-popover-top",
})


def _production_stylesheets():
    files = sorted([*CSS.rglob("*.css"), *(ROOT / "features").rglob("*.css")])
    return [
        p for p in files
        if "vendor" not in p.parts and p != THEME
    ]


def _production_html_files():
    files = sorted([*(ROOT / "web").rglob("*.html"), *(ROOT / "features").rglob("*.html")])
    return [p for p in files if "vendor" not in p.parts]


def _production_js_files():
    files = sorted([*(ROOT / "web/static/js").rglob("*.js"), *(ROOT / "features").rglob("*.js")])
    return [p for p in files if "vendor" not in p.parts]


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _strip_js_comments(js: str) -> str:
    # Strip line and block comments while leaving string literals intact.
    pattern = re.compile(r'("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`)|//[^\n]*|/\*.*?\*/', re.S)
    return pattern.sub(lambda m: m.group(1) or "", js)


def _find_css_color_violations(css: str, *, owned_tokens: set[str], rel: str) -> list[tuple]:
    violations: list[tuple] = []
    stripped = _strip_css_comments(css)
    declarations = re.findall(r"(?:^|[;{])\s*([\w-]+)\s*:\s*([^;{}]*)", stripped)
    for name, value in declarations:
        prop = name.lower()
        if name in owned_tokens:
            violations.append(("redefined-token", rel, name))
        if prop in MASK_PROPERTIES:
            continue
        cleaned_val = re.sub(r"""url\(\s*(?:"[^"]*"|'[^']*'|[^)]*)\s*\)""", "", value)
        if HEX_LITERAL_RE.search(cleaned_val) or FUNC_COLOR_RE.search(cleaned_val):
            violations.append(("literal-color", rel, name, value))
        if prop in COLOR_PROPERTIES or "color" in prop or "shadow" in prop or "background" in prop:
            # Strip only the custom-property reference token (`var(--foo,`), keeping fallback literals visible.
            bare = re.sub(r"var\(\s*--[\w-]+\s*,?", " ", cleaned_val)
            bad_named = [w for w in re.findall(r"\b([a-zA-Z]+)\b", bare) if w.lower() in NAMED_COLORS]
            if bad_named:
                violations.append(("named-color", rel, name, value, bad_named))
    return violations


def _find_html_color_violations(html: str, *, rel: str) -> list[tuple]:
    violations: list[tuple] = []
    for lineno, line in enumerate(html.splitlines(), 1):
        cleaned = re.sub(r"&#\d+;|&amp;|&#x[0-9a-fA-F]+;|href=\"#[^\"]+\"", "", line)
        if HEX_LITERAL_RE.search(cleaned) or FUNC_COLOR_RE.search(cleaned):
            violations.append(("html-literal", rel, lineno, line))
    for style in re.findall(r'style="([^"]+)"', html):
        violations.extend(_find_css_color_violations(style, owned_tokens=set(), rel=f"{rel}[style]"))
    for block in re.findall(r"<style[^>]*>(.*?)</style>", html, flags=re.S | re.I):
        violations.extend(_find_css_color_violations(block, owned_tokens=set(), rel=f"{rel}<style>"))
    return violations


def _find_svg_color_violations(svg: str, *, rel: str) -> list[tuple]:
    violations: list[tuple] = []
    if HEX_LITERAL_RE.search(svg) or FUNC_COLOR_RE.search(svg):
        violations.append(("svg-literal", rel))
    for _, attr_val in SVG_ATTR_COLOR_RE.findall(svg):
        bare = re.sub(r"var\(\s*--[\w-]+\s*,?", " ", attr_val)
        bad_named = [w for w in re.findall(r"\b([a-zA-Z]+)\b", bare) if w.lower() in NAMED_COLORS]
        if bad_named:
            violations.append(("svg-named", rel, attr_val, bad_named))
    for block in re.findall(r"<style[^>]*>(.*?)</style>", svg, flags=re.S | re.I):
        violations.extend(_find_css_color_violations(block, owned_tokens=set(), rel=f"{rel}<style>"))
    return violations


def _find_js_color_violations(js: str, *, rel: str) -> list[tuple]:
    txt = _strip_js_comments(js)
    txt = re.sub(r"&#\d+;|&#x[0-9a-fA-F]+;", "", txt)
    if rel == "web/static/js/utils.js":
        txt = re.sub(r"function colorWithAlpha\(.*?\n\}\n", "", txt, flags=re.S)
    elif rel == "web/static/js/pages/api-docs.js":
        txt = re.sub(r"const summaryHtml = .*?const subject =", "const subject =", txt, flags=re.S)
    violations: list[tuple] = []
    if hexs := HEX_LITERAL_RE.findall(txt):
        violations.append(("js-hex", rel, hexs))
    if funcs := FUNC_COLOR_RE.findall(txt):
        violations.append(("js-func", rel, funcs))
    for _, word in JS_COLOR_ASSIGN_RE.findall(txt):
        if word.lower() in NAMED_COLORS:
            violations.append(("js-named", rel, word))
    return violations


def _resolve_css_chain(paths: list[Path]) -> list[Path]:
    seen: set[Path] = set()
    ordered: list[Path] = []
    queue = list(paths)
    while queue:
        path = queue.pop(0)
        if not path.exists() or path in seen:
            continue
        seen.add(path)
        ordered.append(path)
        txt = _strip_css_comments(path.read_text(encoding="utf-8", errors="replace"))
        for imp in re.findall(r'@import\s+url\(\s*["\']?([^"\')]+)', txt):
            if imp.startswith("/static/css/"):
                queue.append(ROOT / "web" / imp.split("?", 1)[0].lstrip("/"))
    return ordered


def _scan_variable_scope(doc_paths: list[Path]) -> tuple[dict[str, str], dict[str, set[str]]]:
    defined_map: dict[str, str] = {}
    used: dict[str, set[str]] = {}
    for path in doc_paths:
        txt = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix == ".css":
            txt = _strip_css_comments(txt)
        for match in re.finditer(r"(--[\w-]+)\s*:\s*([^;{}\"]+)", txt):
            defined_map.setdefault(match.group(1), match.group(2))
        for match in re.finditer(r"var\(\s*(--[\w-]+)\s*(?:,|\))", txt):
            # Fallback var(--x, fallback) only requires fallback resolution if --x is absent;
            # keep bare uses tracked strictly per document scope.
            if txt[match.end() - 1] == ")":
                used.setdefault(match.group(1), set()).add(path.relative_to(ROOT).as_posix())
    return defined_map, used


def test_all_production_stylesheets_use_shared_theme_without_literal_colors():
    theme = _strip_css_comments(THEME.read_text(encoding="utf-8"))
    owned = set(re.findall(r"(--[\w-]+)\s*:", theme))
    stylesheets = _production_stylesheets()
    assert len(stylesheets) >= 40

    for path in stylesheets:
        rel = path.relative_to(ROOT).as_posix()
        violations = _find_css_color_violations(
            path.read_text(encoding="utf-8"), owned_tokens=owned, rel=rel
        )
        assert not violations, violations


def test_no_undefined_or_circular_css_variables():
    all_css = [THEME, *_production_stylesheets()]
    all_defs: dict[str, str] = {}
    for path in all_css:
        txt = _strip_css_comments(path.read_text(encoding="utf-8"))
        for match in re.finditer(r"(--[\w-]+)\s*:\s*([^;{}]+);", txt):
            all_defs.setdefault(match.group(1), match.group(2))

    # Global union check across all assets (ensures no orphaned vars anywhere).
    global_defs, global_used = _scan_variable_scope([*all_css, *_production_html_files()])
    global_missing = {
        var: sorted(files)
        for var, files in global_used.items()
        if var not in global_defs and var not in RUNTIME_INJECTED_VARS
    }
    assert not global_missing, f"Undefined CSS custom properties: {global_missing}"

    # Per-document scope check: an iframe document may only use tokens defined in its own loaded CSS/HTML.
    head = (ROOT / "web/shell/components/head.html").read_text(encoding="utf-8")
    shell_css = _resolve_css_chain([
        ROOT / "web" / h.split("?", 1)[0].lstrip("/")
        for h in re.findall(r'href="(/static/css/[^"?]+\.css)', head)
    ])
    shell_docs = [*shell_css, *sorted((ROOT / "web/shell").rglob("*.html"))]
    shell_defs, shell_used = _scan_variable_scope(shell_docs)
    shell_missing = {
        var: sorted(files)
        for var, files in shell_used.items()
        if var not in shell_defs and var not in RUNTIME_INJECTED_VARS
    }
    assert not shell_missing, f"Shell document uses undefined/out-of-scope CSS vars: {shell_missing}"

    for html in sorted([*(ROOT / "features").rglob("*.html"), *(ROOT / "web/templates").rglob("*.html")]):
        if "vendor" in html.parts:
            continue
        html_txt = html.read_text(encoding="utf-8", errors="replace")
        links = [
            ROOT / "web" / h.split("?", 1)[0].lstrip("/")
            for h in re.findall(r'href="(/static/css/[^"?]+\.css)', html_txt)
        ]
        for href in re.findall(r'href="([^"?]+\.css)', html_txt):
            if not href.startswith("/static/"):
                local_css = html.parent / href.split("/")[-1]
                if local_css.exists():
                    links.append(local_css)
        if re.search(r"\{\{[A-Z_]*CSS\}\}", html_txt) and (html.parent / "page.css").exists():
            links.append(html.parent / "page.css")
        doc_defs, doc_used = _scan_variable_scope([*_resolve_css_chain(links), html])
        doc_missing = {
            var: sorted(files)
            for var, files in doc_used.items()
            if var not in doc_defs and var not in RUNTIME_INJECTED_VARS
        }
        assert not doc_missing, f"{html.relative_to(ROOT).as_posix()} out-of-scope CSS vars: {doc_missing}"

    visiting: set[str] = set()
    visited: set[str] = set()

    def _visit(token: str):
        if token in visited or token not in all_defs:
            return
        assert token not in visiting, f"Circular CSS token reference involving {token}"
        visiting.add(token)
        for dep in re.findall(r"var\(\s*(--[\w-]+)", all_defs[token]):
            _visit(dep)
        visiting.remove(token)
        visited.add(token)

    for token in all_defs:
        _visit(token)


def test_html_templates_and_ui_svgs_do_not_hardcode_colors():
    for path in _production_html_files():
        rel = path.relative_to(ROOT).as_posix()
        violations = _find_html_color_violations(path.read_text(encoding="utf-8"), rel=rel)
        assert not violations, violations

    ui_svgs = sorted(
        p for p in [*(ROOT / "web/static").rglob("*.svg"), *(ROOT / "features").rglob("*.svg")]
        if "vendor" not in p.parts
        and "favicons" not in p.parts
        and p.relative_to(ROOT).as_posix() not in SVG_FAVICON_ARTWORK
    )
    assert ui_svgs, "Expected UI SVG assets"
    for path in ui_svgs:
        rel = path.relative_to(ROOT).as_posix()
        violations = _find_svg_color_violations(path.read_text(encoding="utf-8"), rel=rel)
        assert not violations, violations


def test_js_and_topology_generators_use_shared_theme_tokens():
    for path in _production_js_files():
        rel = path.relative_to(ROOT).as_posix()
        violations = _find_js_color_violations(path.read_text(encoding="utf-8"), rel=rel)
        assert not violations, violations

    for base in ("features", "foundation", "bootstrap", "web"):
        for path in sorted((ROOT / base).rglob("*.py")):
            if "tests" in path.parts or path.name.startswith("test_"):
                continue
            rel = path.relative_to(ROOT).as_posix()
            if rel in PYTHON_OUTBOUND_EMAIL_FILES:
                continue
            txt = path.read_text(encoding="utf-8", errors="replace")
            if "<svg" not in txt and "<style" not in txt:
                continue
            assert not HEX_LITERAL_RE.search(txt), (rel, HEX_LITERAL_RE.findall(txt))
            assert not FUNC_COLOR_RE.search(txt), (rel, FUNC_COLOR_RE.findall(txt))


def test_color_gate_rejects_named_modern_and_out_of_scope_patterns():
    assert _find_html_color_violations('<div style="color: red"></div>', rel="probe.html")
    assert _find_js_color_violations("ctx.fillStyle = 'red';", rel="probe.js")
    assert _find_js_color_violations("element.style.backgroundColor = 'white';", rel="probe.js")
    assert _find_svg_color_violations('<svg><path fill="blue"/></svg>', rel="probe.svg")
    assert _find_css_color_violations("a { color: var(--text-primary, red); }", owned_tokens=set(), rel="probe.css")
    assert _find_css_color_violations("a { color: oklch(65% 0.15 290); }", owned_tokens=set(), rel="probe.css")
    assert _find_css_color_violations(":root { --primary-color: #fff; }", owned_tokens={"--primary-color"}, rel="probe.css")

    defs, used = _scan_variable_scope([ROOT / "web/static/css/theme.css"])
    assert "--primary-color" in defs
    assert "--only-in-other-page" not in defs and "--only-in-other-page" not in used


def test_theme_keeps_background_and_workspaces_separate():
    theme = THEME.read_text(encoding="utf-8")
    assert "--page-background: #000000;" in theme
    assert "--dark-bg: #15151b;" in theme
    assert "--darker-bg: #101015;" in theme
    assert "--card-bg: #1b1b23;" in theme
    assert "--light-bg: #202027;" in theme
    assert "--lighter-bg: #2a2a34;" in theme
    assert "--ui-table-header-bg: #2b2637;" in theme
    assert "--ui-disabled-opacity: .55;" in theme
    assert "--ui-status-bg-percent: 9%;" in theme
    assert "--ui-status-border-percent: 25%;" in theme
    assert "--primary-gradient-hover:" not in theme
    assert "--skill-accent:" not in theme


def _luminance(hex_value: str) -> float:
    rgb = [int(hex_value[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    rgb = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in rgb]
    return sum(v * w for v, w in zip(rgb, (0.2126, 0.7152, 0.0722)))


def _contrast(fg_hex: str, bg_hex: str) -> float:
    hi, lo = sorted((_luminance(fg_hex), _luminance(bg_hex)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _mix(hex_a: str, pct_a: float, hex_b: str) -> str:
    p = pct_a / 100.0
    rgb_a = [int(hex_a[i:i + 2], 16) for i in (0, 2, 4)]
    rgb_b = [int(hex_b[i:i + 2], 16) for i in (0, 2, 4)]
    return "".join(f"{round(a * p + b * (1 - p)):02x}" for a, b in zip(rgb_a, rgb_b))


def _resolve_theme_hex_palette(theme: str) -> dict[str, str]:
    defs = dict(re.findall(r"(--[\w-]+):\s*([^;]+);", theme))
    resolved: dict[str, str] = {}

    def _resolve(token: str) -> str | None:
        if token in resolved:
            return resolved[token]
        raw = defs.get(token, "").strip()
        if re.fullmatch(r"#[0-9a-fA-F]{6}", raw):
            resolved[token] = raw[1:].lower()
            return resolved[token]
        if raw.startswith("var("):
            ref = re.match(r"var\((--[\w-]+)\)", raw)
            if ref:
                val = _resolve(ref.group(1))
                if val:
                    resolved[token] = val
                return val
        mix = re.fullmatch(
            r"color-mix\(\s*in srgb\s*,\s*var\((--[\w-]+)\)\s*(\d+(?:\.\d+)?)%\s*,\s*var\((--[\w-]+)\)\s*\)",
            raw,
        )
        if mix:
            a, pct, b = _resolve(mix.group(1)), float(mix.group(2)), _resolve(mix.group(3))
            if a and b:
                resolved[token] = _mix(a, pct, b)
                return resolved[token]
        return None

    for key in defs:
        _resolve(key)
    return resolved


def test_primary_text_and_action_contrast():
    theme = THEME.read_text(encoding="utf-8")
    palette = _resolve_theme_hex_palette(theme)

    # Normal text and semantic status colors on table/card/modal/hover surfaces (>= 4.5:1).
    for bg in (
        "--card-bg",
        "--light-bg",
        "--lighter-bg",
        "--ui-row-hover-bg",
        "--ui-row-selected-bg",
    ):
        for fg in (
            "--text-primary",
            "--text-secondary",
            "--primary-light",
            "--success-color",
            "--danger-color",
            "--warning-color",
            "--info-color",
        ):
            assert _contrast(palette[fg], palette[bg]) >= 4.5, (fg, bg)

    # Interactive selection surfaces with primary/secondary/accent labels (>= 4.5:1).
    for bg in ("--ui-nav-selected-bg", "--ui-filter-selected-bg", "--ui-option-selected-bg"):
        for fg in ("--text-primary", "--text-secondary", "--primary-light"):
            assert _contrast(palette[fg], palette[bg]) >= 4.5, (fg, bg)

    # Muted helper text on darker/card/modal backgrounds (>= 4.5:1).
    for bg in ("--darker-bg", "--dark-bg", "--card-bg", "--light-bg"):
        assert _contrast(palette["--text-muted"], palette[bg]) >= 4.5, ("--text-muted", bg)

    # Text-bearing progress must remain legible across both sides of a moving fill.
    for bg in ("--darker-bg", "--dark-bg", "--card-bg", "--light-bg", "--lighter-bg"):
        assert _contrast(palette["--ui-progress-label"], palette[bg]) >= 4.5, bg
    for fill in ("--ui-progress-fill-bg", "--warning-color", "--success-color", "--danger-color"):
        assert _contrast(palette[fill], palette["--ui-progress-track-bg"]) >= 3.0, fill

    track = palette["--ui-progress-overlay-track"]
    label = palette["--ui-progress-label"]
    assert _contrast(label, track) >= 4.5
    for token in ("--ui-progress-overlay-fill", "--ui-progress-overlay-success",
                  "--ui-progress-overlay-warning", "--ui-progress-overlay-danger"):
        assert _contrast(label, palette[token]) >= 4.5, token
        assert _contrast(palette[token], track) >= 3.0, token

    # Accent actions and danger actions (>= 4.5:1).
    for bg in ("--primary-strong", "--ui-primary-hover-bg"):
        assert _contrast(palette["--text-on-accent"], palette[bg]) >= 4.5, ("--text-on-accent", bg)
    grad_match = re.search(r"--primary-gradient:\s*linear-gradient\([^)]+\);", theme)
    assert grad_match, "Missing --primary-gradient"
    grad_stops = HEX_LITERAL_RE.findall(grad_match.group(0))
    assert len(grad_stops) >= 2
    for stop in grad_stops:
        assert _contrast(palette["--text-on-accent"], stop[1:]) >= 4.5, ("--text-on-accent", stop)

    for bg in ("--ui-danger-bg", "--ui-danger-hover-bg"):
        assert _contrast(palette["--danger-color"], palette[bg]) >= 4.5, ("--danger-color", bg)

    # High-contrast field boundaries and focus indicators stay >= 3.0:1.
    # The default decorative outline is intentionally subdued; normal mode
    # requires visible field identification independent of the outline.
    # Verify the preference path in real-browser tests; never lower thresholds.
    assert palette["--border-color"] == "353540"
    assert palette["--border-light"] == "4a4a58"
    assert palette["--ui-field-border-visible"] == "6b6b73"
    for bg in ("--darker-bg", "--dark-bg", "--card-bg", "--light-bg"):
        assert _contrast(palette["--ui-field-border-visible"], palette[bg]) >= 3.0, (
            "--ui-field-border-visible",
            bg,
        )
    for bg in ("--darker-bg", "--dark-bg", "--card-bg"):
        assert _contrast(palette["--primary-color"], palette[bg]) >= 3.0, ("--primary-color", bg)
