"""UI geometry entrypoint and no-wrap guarantees across page roots."""

import json
import os
import re
import subprocess
import unittest
from pathlib import Path

from foundation.browser_assets import version_browser_assets


ROOT = Path(__file__).resolve().parents[1]
CSS = ROOT / "web/static/css"
ENTRYPOINTS = (
    "web/shell/components/head.html",
    "web/templates/architecture.html",
    "features/automation/ui/page.html",
    "features/cluster/ui/page.html",
    "features/devices/ui/page.html",
    "features/gerrit/ui/page.html",
    "features/redmine/ui/page.html",
    "features/redmine/ui/settings.html",
    "features/gms/ui/page.html",
    "features/gms/radar/ui/page.html",
    "features/devices/deployment/api.py",
    "features/devices/debug/api.py",
    "features/system/gms_assistant_proxy.py",
)


# Geometry belongs to the shared table template, not to page-level rules.
_TABLE_SELECTOR = re.compile(
    r"(?:^|[\s>,+~:(])(?:th|td|tr|thead|tbody)(?:$|[\s.#:\[>,+~)])"
    r"|suite-file-(?:row|table-head)\b|\.dcfg-(?:th|td)\b",
    re.I,
)
_GEOMETRY = re.compile(
    r"(?:^|[;\s])(?:min-height|max-height|height|padding(?:-[\w-]+)?|"
    r"vertical-align|box-sizing)\s*:", re.I,
)
_TABLE_TOKEN = re.compile(r"--ui-table-(?!(?:header-bg|header-text)\s*:)[\w-]+\s*:")
_CELL_TAG = re.compile(
    r"""<(?:th|td|tr|thead|tbody)\b[^>]*?\bstyle\s*=\s*(["'])(.*?)\1""",
    re.I | re.S,
)
_CELL_DOM = re.compile(
    r"\b(?:td|th|tr|cell|row|thead|tbody)\w*\.style\."
    r"(?:padding\w*|(?:min|max)?Height|height|verticalAlign|boxSizing)\s*=",
    re.I,
)
# Explicit non-data-table exceptions; new exceptions require a named reason.
_SPECIAL_TABLE_RULES = {
    "features/redmine/ui/page.css": {
        ".analysis-doc .md-table th, .analysis-doc .md-table td",  # Markdown prose
    },
    # Shared fixed-header table role: tbody is the single vertical scroll owner
    # below the header, so its min-height is scroll geometry, not cell geometry.
    "web/static/css/ui-foundations.css": {"table.ui-table--scroll-rows > tbody"},
    "web/static/css/common.css": {
        ".input-table td", ".input-table td:first-child", ".input-table td:last-child",
    },
    "web/static/css/common-page.css": {".input-table td"},  # responsive form
    "web/static/css/other-workspaces.css": {
        "#page-test.page-ui-rework .input-table td",
        "#page-test.page-ui-rework .input-table td:last-child",
    },
    "web/shell/components/head.html": {".project-guide-map th, .project-guide-map td"},
}
_EXTERNAL_MAIL_STYLES = {
    "web/static/js/pages/api-docs.js": {"padding:4px 12px 4px 0;color:#666;", "padding:4px 0;"},
    "features/gms/radar/notifications.py": {
        "padding:10px 11px;text-align:{align};'\n"
        "        'background:#f3f5f9;color:#495465;border-bottom:1px solid #dce1e9;'\n"
        "        f'font-weight:600;",
    },
}


def _tracked_ui_sources():
    """Enumerate repository sources, including new files, not a fixed page list."""
    result = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True,
    )
    for name in result.stdout.decode("utf-8").split("\0"):
        path = Path(name)
        if not name or path.suffix not in {".css", ".html", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".vue", ".svelte", ".py"}:
            continue
        if "vendor" in path.parts or "node_modules" in path.parts:
            continue
        if "tests" in path.parts or path.name.startswith("test_"):
            continue
        yield path


def _table_geometry_violations(path, source):
    if path == "web/static/css/ui-sizing.css":
        return []
    errors = []
    if path.endswith(".css"):
        styles = [source]
    else:
        styles = re.findall(r"<style\b[^>]*>(.*?)</style\s*>", source, re.I | re.S)
    for css in styles:
        # Python HTML templates may escape braces for f-strings.
        if path.endswith(".py"):
            css = css.replace("{{", "{").replace("}}", "}")
        css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        if _TABLE_TOKEN.search(css):
            errors.append("local --ui-table-* definition")
        for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
            selector = " ".join(match[1].split())
            if not _TABLE_SELECTOR.search(selector) or not _GEOMETRY.search(match[2]):
                continue
            if selector in _SPECIAL_TABLE_RULES.get(path, set()):
                continue
            errors.append(f"local cell geometry: {selector}")
    if not path.endswith(".css"):
        for match in _CELL_TAG.finditer(source):
            if not _GEOMETRY.search(match[2]):
                continue
            if match[2] in _EXTERNAL_MAIL_STYLES.get(path, set()):
                continue
            line = source.count("\n", 0, match.start()) + 1
            errors.append(f"line {line}: inline table cell geometry")
        for match in _CELL_DOM.finditer(source):
            line = source.count("\n", 0, match.start()) + 1
            errors.append(f"line {line}: {match[0]}")
    return errors


def _css_leaf_rules(css):
    """Yield rules with their conditional context; never treat keyframes as selectors."""
    css = re.sub(r"/\*.*?\*/", lambda m: "\n" * m[0].count("\n"), css, flags=re.S)
    tokens = re.finditer(r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|[{};]""", css)
    stack = []
    cursor = 0
    for token in tokens:
        value = token[0]
        if value == "{":
            heading = " ".join(css[cursor:token.start()].split())
            if stack:
                stack[-1]["nested"] = True
            stack.append({"heading": heading, "start": token.end(),
                          "line": css.count("\n", 0, cursor) + 1, "nested": False})
            cursor = token.end()
        elif value == "}":
            if not stack:
                continue
            rule = stack.pop()
            scope = tuple(parent["heading"] for parent in stack)
            if (not rule["nested"] and rule["heading"] and not rule["heading"].startswith("@")
                    and not any(re.search(r"@(?:-webkit-)?keyframes\b", part) for part in scope)):
                body = " ".join(css[rule["start"]:token.start()].split())
                if body:
                    yield scope, rule["heading"], body, rule["line"]
            cursor = token.end()
        elif value == ";" and not stack:
            cursor = token.end()


_RETIRED_HEIGHT = re.compile(r"(?<![\w-])(28|32)px\b")
_HEIGHT_DECLARATION = re.compile(
    r"(?:^|(?<=[;{\s]))(?:height|min-height|max-height|block-size|line-height"
    r"|--[a-z0-9-]*height[a-z0-9-]*)\s*:\s*([^;}]+)",
    re.I,
)
# A control role is a form control or action surface, not a decorative box.
_CONTROL_ROLE = re.compile(
    r"\b(?:button|input|select|textarea|option|a|label|summary)\b"
    r"|js-style"
    r"|\.ui-(?:control|field|entry|toolbar|tab|pager|search|filter|button|select|input)"
    r"|--ui-[a-z0-9-]*(?:control|field|button|input|select|toolbar|tab|pager|search|filter)[a-z0-9-]*"
    r"|\.btn\b|\.field\b|\.entry\b|\.pager\b|\.tab(?:s|-item|-button)?\b|\.toolbar\b",
    re.I,
)
_DECORATION_ROLE = re.compile(
    r"glyph|icon|badge|marker|dot\b|avatar|thumb|step|bullet|spinner|progress"
    r"|scrollbar|caret|swatch|logo|emoji|chip\b",
    re.I,
)


def _is_control_role(selector: str) -> bool:
    """Classify a selector by role: decorations keep their own box."""
    if _DECORATION_ROLE.search(selector):
        return False
    return bool(_CONTROL_ROLE.search(selector))


def _retired_height_declarations(path: str, source: str, *, retired_only=True):
    """Yield height candidates; the default preserves the retired-size gate."""
    candidates = []
    if path.endswith(".css"):
        css = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
        for _scope, selector, body, _line in _css_leaf_rules(css):
            candidates.append((selector, body))
        for match in re.finditer(r"(:root|:where\(:root\))\s*\{([^{}]*)\}", css):
            for declaration in _HEIGHT_DECLARATION.finditer(match[2]):
                name = declaration[0].split(":", 1)[0].strip()
                candidates.append((f"{match[1]} {name}", declaration[0]))
    else:
        for match in re.finditer(r"<style\b[^>]*>(.*?)</style\s*>", source, re.I | re.S):
            for _scope, selector, body, _line in _css_leaf_rules(match[1]):
                candidates.append((selector, body))
        # Inline style attributes and JS style strings bypass the shared sheet.
        for match in re.finditer(
            r"""<(?P<tag>[a-zA-Z][\w-]*)\b[^<>]*?style\s*=\s*(?P<quote>['"])(?P<body>.*?)(?P=quote)""",
            source, re.I | re.S,
        ):
            candidates.append((f"<{match['tag']}> inline-style", match["body"]))
        for match in re.finditer(
            r"""(?P<target>[\w$.\]['"()\[\]-]*?)\.style\.(?:height|minHeight|maxHeight|lineHeight)\s*=\s*"""
            r"""(?P<quote>['"])(?P<body>[^'"\n]*)(?P=quote)""",
            source,
        ):
            candidates.append((f"{match['target']} js-style", match["body"]))
        for match in re.finditer(
            r"""(?P<target>[\w$.\]['"()\[\]-]*?)\.style\.setProperty\(\s*"""
            r"""(?P<prop>['"])(?:height|min-height|max-height|line-height|--[a-z0-9-]*height[a-z0-9-]*)(?P=prop)\s*,\s*"""
            r"""(?P<quote>['"])(?P<body>[^'"\n]*)(?P=quote)""",
            source,
        ):
            candidates.append((f"{match['target']} js-style", match["body"]))

    for selector, body in candidates:
        for declaration in _HEIGHT_DECLARATION.finditer(body):
            if not retired_only or _RETIRED_HEIGHT.search(declaration[1]):
                yield selector, declaration[0].strip()
    # A value written directly (inline style, JS style) has no declaration name.
    for selector, body in candidates:
        if "style" not in selector or ":" in body:
            continue
        if body.strip() and (not retired_only or _RETIRED_HEIGHT.fullmatch(body.strip())):
            if "js-style" in selector or retired_only:
                yield selector, body.strip()


def _height_inventory(path: str, source: str):
    """Audit candidates, not violations: containers and replay controls can differ."""
    seen = set()
    for selector, declaration in _retired_height_declarations(path, source, retired_only=False):
        key = (selector, declaration)
        if key not in seen:
            seen.add(key)
            yield {"path": path, "selector": selector, "declaration": declaration,
                   "control_candidate": _is_control_role(selector)}
    if not path.endswith(".css"):
        # Include computed DOM assignments as well as literal pixel strings.
        pattern = r"\.style\.(?:height|minHeight|maxHeight|blockSize|minBlockSize|maxBlockSize)\s*=(?!=)|\.style\.setProperty\(\s*['\"](?:height|min-height|max-height|block-size|min-block-size|max-block-size)['\"]"
        for match in re.finditer(pattern, source):
            line = source.count("\n", 0, match.start()) + 1
            expression = source[match.start():].split("\n", 1)[0].strip()
            yield {"path": path, "selector": "dynamic DOM style",
                   "declaration": expression, "line": line, "control_candidate": None}


# Literal adjacent search field/button markup, including HTML emitted in JS/Python.
# Complex queries without an existing input/Enter trigger are not redundant.
_SEARCH_PAIR = re.compile(
    r"<input\b(?P<field>[^<>]*?)>\s*(?:<!--.*?-->\s*)?"
    r"<button\b(?P<button>[^<>]*?)>(?P<label>.*?)</button\s*>",
    re.I | re.S,
)
_SEARCH_INTENT = re.compile(r"\btype\s*=\s*['\"]search['\"]|搜索|筛选|检索|search|query", re.I)
_SEARCH_TRIGGER = re.compile(
    r"\b(?:data-input|oninput)\s*=\s*['\"]"
    r"|\bdata-key\s*=\s*['\"][^'\"]*(?:Enter|13)[^'\"]*['\"]"
    r"|\bdata-keydown\s*=\s*['\"][^'\"]*SearchKeydown['\"]"
    r"|\bonkeydown\s*=\s*['\"][^'\"]*(?:Enter|keyCode\s*===?\s*13)",
    re.I,
)


def _redundant_search_buttons(source):
    """Reject literal duplicate submit controls, not independent clear/refresh actions."""
    for match in _SEARCH_PAIR.finditer(source):
        field = match["field"]
        label = re.sub(r"<[^>]*>", "", match["label"]).strip()
        if label not in {"搜索", "查询", "检索", "Search"}:
            continue
        if not _SEARCH_INTENT.search(field) or not _SEARCH_TRIGGER.search(field):
            continue
        if re.search(r"\brole\s*=\s*['\"]tab['\"]", match["button"], re.I):
            continue
        yield source.count("\n", 0, match.start()) + 1


class UiSizingContractTests(unittest.TestCase):
    def test_entrypoint_loaded_exactly_once_everywhere(self):
        for path in ENTRYPOINTS:
            with self.subTest(path=path):
                source = (ROOT / path).read_text(encoding="utf-8")
                expected = max(1, source.lower().count("<!doctype html>"))
                self.assertEqual(source.count("/static/css/ui-sizing.css"), expected)
                self.assertEqual(source.count("/static/css/typography.css"), expected)

    def test_geometry_cache_version_is_consistent_between_ui_roots(self):
        # All local document roots derive the same content version at render time.
        import re

        versions = {}
        for path in ENTRYPOINTS:
            source = (ROOT / path).read_text(encoding="utf-8")
            expected = max(1, source.lower().count("<!doctype html>"))
            matches = re.findall(r'/static/css/ui-sizing\.css\?v=([a-zA-Z0-9_-]+)', version_browser_assets(source))
            with self.subTest(path=path):
                self.assertEqual(len(matches), expected)
                self.assertEqual(len(set(matches)), 1)
            versions[path] = matches[0]
        self.assertEqual(len(set(versions.values())), 1, versions)

    def test_shared_runtime_cache_generation(self):
        """Shared browser helpers must not serve stale behavior in iframes.

        Shared helpers derive their digest from actual content, never source tags.
        """
        roots = ENTRYPOINTS
        names = {
            "shell/ui-primitives.js", "utils.js", "password-controls.js",
            "shell/act-bridge.js", "dialog-frame.js", "dialog-prompts.js",
            "update-radar-settings.js", "workspace-tabs.js",
            "embedded-workspace.js", "embedded-ui/modal-controller.js", "modal-lifecycle.js",
            "terminal-runtime.js",
        }
        versions: dict[str, set[str]] = {}
        for path in roots:
            source = (ROOT / path).read_text(encoding="utf-8")
            for name, version in re.findall(
                r'/static/js/([a-zA-Z0-9_/.\-]+\.js)(?:\?v=([a-zA-Z0-9_.\-]+))?(?=["\'])',
                version_browser_assets(source),
            ):
                if name in names:
                    self.assertTrue(version, (path, name))
                    versions.setdefault(name, set()).add(version)
        self.assertEqual(set(versions), names)
        self.assertEqual({name: tags for name, tags in versions.items() if len(tags) != 1}, {})

    def test_embedded_upload_progress_uses_one_dense_geometry_owner(self):
        shared = (CSS / "common-components.css").read_text(encoding="utf-8")
        rule = re.search(r"(?m)^\.ui-upload-progress\s*\{([^}]*)\}", shared)
        self.assertIsNotNone(rule)
        for prop in ("height", "min-height", "max-height"):
            self.assertIn(f"{prop}: var(--ui-control-height-dense);", rule[1])
        self.assertIn("padding-block: 0;", rule[1])
        workbench = (CSS / "analysis-workbench-tokens.css").read_text(encoding="utf-8")
        track = re.search(r"(?m)^\.analysis-upload-progress\s*\{([^}]*)\}", workbench)
        self.assertIsNotNone(track)
        self.assertNotRegex(track[1], r"\b(?:min-|max-)?height\s*:|\bpadding(?:-[\w-]+)?\s*:")
        self.assertNotIn(".analysis-upload-progress-fill", workbench)
        for filename in ("test.html", "apk-analysis.html", "report-analysis.html"):
            with self.subTest(filename=filename):
                source = (ROOT / "web/shell/pages" / filename).read_text(encoding="utf-8")
                self.assertIn("ui-upload-progress", source)

    def test_normal_form_borders_have_one_shared_owner(self):
        controls = (CSS / "form-controls.css").read_text(encoding="utf-8")
        self.assertNotIn("border-bottom-color: var(--ui-field-border-visible);", controls)
        self.assertNotIn("border: 1px solid var(--ui-field-border-visible);", controls)
        self.assertIn("@media (prefers-contrast: more)", controls)
        self.assertEqual(controls.count("border-color: var(--ui-field-border-visible);"), 1)
        field_rule = re.search(r"\.entry-field, \.combo-box, \.drop-zone\s*\{([^}]*)\}", controls)
        self.assertIsNotNone(field_rule)
        self.assertIn("border: 1px solid var(--border-color);", field_rule[1])
        self.assertNotRegex(field_rule[1], r"border-(?:top|right|bottom|left|inline|block)-color\s*:")
        for path in ("common-components.css", "modal.css", "modal-tech.css", "modal-tech-dialogs.css"):
            source = (CSS / path).read_text(encoding="utf-8")
            self.assertNotIn("border: 1px solid var(--ui-field-border-visible);", source, path)
        self.assertIn(":is(.modal-content,.tech-dialog)", controls)
        self.assertIn(".entry-field, .combo-box, .drop-zone", controls)

    def test_ordinary_action_geometry_is_shared_by_pages_and_dialogs(self):
        controls = (CSS / "form-controls.css").read_text(encoding="utf-8")
        self.assertIn("One ordinary desktop action geometry", controls)
        self.assertIn("min-width: var(--ui-action-reserved-width, var(--ui-action-width-short));", controls)
        self.assertIn("min-height: var(--ui-filter-control-height, var(--ui-control-height-dense));", controls)
        self.assertIn("white-space: normal;", controls)
        self.assertIn("overflow-wrap: anywhere;", controls)
        modal = (CSS / "modal.css").read_text(encoding="utf-8")
        dialogs = (CSS / "modal-tech-dialogs.css").read_text(encoding="utf-8")
        self.assertNotIn(".modal-buttons button:not([data-busy-size])", modal)
        self.assertNotIn("--ui-dialog-button-height", dialogs)
        self.assertNotIn("--ui-dialog-button-min-height", dialogs)
        self.assertNotIn(
            ".tech-dialog :where(input:not([type=checkbox],[type=radio],[type=file],[type=hidden]),select,textarea)",
            dialogs,
        )
        self.assertNotIn("var(--ui-action-reserved-width, 68px)", dialogs)

    def test_consolidated_controls_do_not_restore_old_owners(self):
        common = (CSS / "common-components.css").read_text(encoding="utf-8")
        controls = (CSS / "form-controls.css").read_text(encoding="utf-8")
        self.assertNotRegex(common, r"(?m)^\.btn-xxs, \.btn-xs, \.btn-small\s*\{")
        self.assertIn(".btn-xxs, .btn-xs, .btn-small, .btn-lg, .btn-primary, .btn-danger,", controls)
        old_page = (CSS / "common-page.css").read_text(encoding="utf-8")
        apk = (CSS / "apk-workbench.css").read_text(encoding="utf-8")
        for name in ("apk-file-tabs", "apk-file-tab", "apk-file-tab-label",
                     "apk-file-tab-close"):
            self.assertNotRegex(old_page, rf"(?m)^\.{name}\s*\{{")
            self.assertNotIn(f"#page-apk-analysis .{name} {{", apk)
        tabs = (CSS / "workspace-tabs.css").read_text(encoding="utf-8")
        for role in (".workspace-tabs--files", ".workspace-file-tab-label", ".workspace-file-tab-close"):
            self.assertIn(role, tabs)
        layout = (CSS / "common-layout.css").read_text(encoding="utf-8")
        cases = (CSS / "modal-tech-cases.css").read_text(encoding="utf-8")
        selector = "#route-check-dialog .route-check-actions .btn-xxs {"
        self.assertNotIn(selector, layout)
        self.assertNotIn(selector, cases)
        dialogs = (CSS / "modal-tech-dialogs.css").read_text(encoding="utf-8")
        self.assertEqual(dialogs.count(
            ".tech-dialog :is(input:not([type=checkbox]):not([type=radio]):"
            "not([type=file]):not([type=hidden]),select,textarea) {"
        ), 1)
        sizing = (CSS / "ui-sizing.css").read_text(encoding="utf-8")
        foundation = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        for role, width in (("short", 56), ("plain", 72), ("icon", 82), ("long", 92)):
            self.assertIn(f"--ui-action-width-{role}: {width}px;", sizing)
            self.assertIn(f"--ui-action-reserved-width: var(--ui-action-width-{role});", foundation)
        for role in ("command-button", "command-editor"):
            self.assertIn(f"--ui-aoa-{role}-height", sizing)
        self.assertNotIn("--ui-aoa-config-control-height", sizing)
        self.assertIn(".ui-control.ui-control--dense", sizing)
        self.assertIn(".ui-control:where(:not(button.ui-control--dense))", sizing)
        self.assertNotRegex(sizing, r"\.ui-control\s*\{[^}]*min-height\s*:")

    def test_shared_field_insets_are_not_overridden_by_shell_base_roles(self):
        common = (CSS / "common-components.css").read_text(encoding="utf-8")
        for selector in (".entry-field", ".combo-box", ".input-with-btn .entry-field"):
            rule = re.search(r"(?m)^" + re.escape(selector) + r"\s*\{([^}]*)\}", common)
            self.assertIsNotNone(rule, selector)
            self.assertNotRegex(rule[1], r"\bpadding(?:-[\w-]+)?\s*:")
        self.assertIn("--ui-field-content-inset: var(--ui-field-inset-compact)", common)
        controls = (CSS / "form-controls.css").read_text(encoding="utf-8")
        self.assertIn("var(--ui-native-select-inset)", controls)
        self.assertNotIn("--ui-dashboard-field-padding", controls)
        self.assertNotIn("--ui-dashboard-button-padding", controls)


    def test_select_picker_and_terminal_content_have_shared_owners(self):
        controls = (CSS / "form-controls.css").read_text(encoding="utf-8")
        foundations = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        common = (CSS / "common.css").read_text(encoding="utf-8")
        page = (CSS / "common-page.css").read_text(encoding="utf-8")
        components = (CSS / "common-components.css").read_text(encoding="utf-8")
        self.assertIn("appearance: base-select", controls)
        picker_trigger = controls.split("appearance: base-select;", 1)[1].split("}", 1)[0]
        self.assertIn("align-items: center;", picker_trigger)
        redmine = (ROOT / "features/redmine/ui/page.css").read_text(encoding="utf-8")
        self.assertIn("header .filter-bar select { width:var(--ui-short-filter-select-width);", redmine)
        self.assertIn("::picker(select)", controls)
        self.assertIn("inline-size: anchor-size(width)", controls)
        self.assertIn("calc(var(--ui-select-leading-inset) - var(--ui-native-select-inset))", controls)
        self.assertIn("padding-inline-start: var(--ui-select-leading-inset);", controls)
        self.assertNotIn("padding-inline: var(--ui-field-content-inset, var(--ui-field-inset));", controls.split("::picker(select) {", 1)[1])
        self.assertIn("padding: var(--ui-content-inset)", foundations)
        host_rule = common.split(".page-header-actions .header-host-select {", 1)[1].split("}", 1)[0]
        self.assertIn("width: var(--ui-header-host-select-width);", host_rule)
        self.assertNotRegex(host_rule, r"width:\s*\d+px")
        for source, selector in ((common, ".page-header-actions .header-host-select"),
                                 (common, ".log-text"), (page, "#apk-task-history")):
            rule = source.split(selector + " {", 1)[1].split("}", 1)[0]
            self.assertNotRegex(rule, r"\bpadding(?:-[\w-]+)?\s*:")
        self.assertNotIn(".combo-box option {", components)
        ats = (ROOT / "features/automation/ui/page.css").read_text(encoding="utf-8")
        self.assertNotRegex(ats, r"\.log-view\s*\{[^}]*padding\s*:")
        serial_css = (ROOT / "features/devices/ui/page.css").read_text(encoding="utf-8")
        self.assertNotRegex(serial_css, r"\.terminal\s*\{[^}]*padding\s*:")
        self.assertNotRegex(serial_css, r"\.history-output\s*\{[^}]*padding\s*:")
        for path in ("features/devices/ui/page.js", "web/static/js/shell/shell-terminal-workspace.js"):
            source = (ROOT / path).read_text(encoding="utf-8")
            self.assertIn("ui-terminal-content", source)
            self.assertIn("GmsTerminalRuntime.create(", source)
        runtime = (ROOT / "web/static/js/terminal-runtime.js").read_text(encoding="utf-8")
        self.assertIn("ui-terminal-mount", runtime)
        self.assertIn(".open(mount)", runtime)
        self.assertIn("terminal.loadAddon(fitAddon)", runtime)
        mount_rule = foundations.split(".ui-terminal-mount {", 1)[1].split("}", 1)[0]
        for declaration in ("width: 100%", "height: 100%", "padding: 0", "border: 0"):
            self.assertIn(declaration, mount_rule)
        self.assertNotIn(".terminal .xterm", serial_css)

    def test_compound_and_device_action_insets_have_shared_owners(self):
        common = (CSS / "common-components.css").read_text(encoding="utf-8")
        self.assertIn("--ui-compound-height: var(--ui-control-height-dense)", common)
        self.assertNotIn(".tech-dialog .input-with-btn { --ui-compound-height:", common)
        self.assertEqual(len(re.findall(r"(?m)^\s*height: var\(--ui-compound-height\);", common)), 1)
        cases = (CSS / "modal-tech-cases.css").read_text(encoding="utf-8")
        self.assertIn(".tech-dialog--firmware .input-with-btn > button { flex: none; }", cases)
        device = (CSS / "device-inventory.css").read_text(encoding="utf-8")
        self.assertNotRegex(device, r"#devices-main-view \.device-row-actions \.btn-xxs\s*\{[^}]*padding")
        self.assertNotIn("#devices-main-view .device-row-actions .btn-xxs > .ui-icon", device)
        foundations = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        self.assertNotIn(".device-row-actions .btn-xxs", foundations)
        self.assertNotIn(".firmware-share-actions .btn-xxs", common)
        action_rule = foundations.split(".ui-table-actions > button {", 1)[1].split("}", 1)[0]
        for declaration in ("flex: 0 0 auto", "var(--ui-action-width-short)", "white-space: nowrap"):
            self.assertIn(declaration, action_rule)

    def test_suite_status_and_radar_controls_do_not_restore_local_insets(self):
        other = (CSS / "other-workspaces.css").read_text(encoding="utf-8")
        rule = re.search(r"#page-test-suites \.suite-type-badge\s*\{([^}]*)\}", other)
        self.assertIsNotNone(rule)
        self.assertNotRegex(rule[1], r"\b(?:padding|border-radius|height|border)\s*:")
        self.assertNotRegex(other, r"\.suite-header-type\s*\{[^}]*padding")
        suite_script = (ROOT / "web/static/js/pages/test-suite-browser.js").read_text(encoding="utf-8")
        file_script = (ROOT / "web/static/js/pages/test-suite-browser-files.js").read_text(encoding="utf-8")
        self.assertIn("suite-type-badge ui-status", suite_script)
        self.assertIn("suite-file-type ui-status", file_script)
        self.assertIn("suite-file-actions ui-table-actions", file_script)
        self.assertNotIn("ui-table-actions--end", file_script)
        self.assertNotIn(".suite-file-actions .btn-xs", other)
        radar = (CSS / "update-radar-settings.css").read_text(encoding="utf-8")
        for _, selector, body, line in _css_leaf_rules(radar):
            if "#radar-settings-form input:not([type=checkbox])" in selector:
                self.assertNotRegex(body, r"\bpadding(?:-[\w-]+)?\s*:", (line, selector))
        cases = (CSS / "modal-tech-cases.css").read_text(encoding="utf-8")
        self.assertNotRegex(cases, r"\.tech-dialog--firmware \.btn-small\s*\{[^}]*min-height")

    def test_legacy_modal_and_host_fields_use_shared_content_geometry(self):
        modal = (CSS / "modal.css").read_text(encoding="utf-8")
        for _, selector, body, line in _css_leaf_rules(modal):
            if ".modal-form-row textarea" in selector:
                self.assertNotRegex(body, r"\bpadding(?:-[\w-]+)?\s*:", (line, selector))
        host = (CSS / "host-workspace.css").read_text(encoding="utf-8")
        self.assertIn("padding-inline-start: var(--ui-field-leading-inset, var(--ui-field-inset));", host)
        terminal = (CSS / "host-terminal-workspace.css").read_text(encoding="utf-8")
        self.assertIn("margin-inline-end: 0;", terminal)

    def test_no_literal_insets_on_migrated_standard_control_roles(self):
        # The gate checks actual declarations, not the presence of a token elsewhere.
        selectors = {
            "api-docs-workbench.css": (".api-method-buttons button",),
            "device-inventory.css": (".device-row-actions .btn-xxs",),
            "update-radar-settings.css": ("#radar-settings-form input:not([type=checkbox])",),
            "vpn-proxy-panel.css": (".vpn-proxy-install-row input",),
            "host-workspace.css": (".host-pane-select", ".host-pane-connect-button"),
            "host-terminal-workspace.css": (".host-terminal-return-button",),
        }
        for name, roles in selectors.items():
            for _, selector, body, line in _css_leaf_rules((CSS / name).read_text(encoding="utf-8")):
                if not any(role in selector for role in roles):
                    continue
                for declaration in re.finditer(r"(?:^|;)\s*(padding(?:-[\w-]+)?|gap)\s*:\s*([^;]+)", body):
                    self.assertNotRegex(declaration[2], r"(?<![\w-])(?:[1-9]\d*|0\.\d+)px", (name, line, selector, declaration[0]))

    def test_migrated_business_controls_do_not_own_height(self):
        roles = (
            ("features/redmine/ui/page.css", ".redmine-advanced-sync-body input"),
            ("web/static/css/vpn-proxy-panel.css", ".vpn-proxy-install-row input"),
            ("web/static/css/device-deployment-review.css", "main.ui-standalone-controls > button"),
            ("web/static/css/host-workspace.css", ".host-pane-select"),
            ("web/static/css/update-radar-settings.css", "#radar-settings-form input:not([type=checkbox])"),
            ("web/static/css/common.css", ".group-pick-item input"),
            ("web/shell/components/head.html", ".host-workspace-title-state > .btn-xs"),
            ("web/shell/components/head.html", ".host-workspace-single-bar .host-workspace-refresh-btn.btn-xs"),
            ("web/static/css/agent-access.css", ".agent-access-scope-option input"),
            ("web/static/css/aoa-workbench.css", "#aoa-panel input[type=\"checkbox\"]"),
            ("web/static/css/aoa-workbench.css", "#aoa-panel :is(input[type=\"text\"], input[type=\"number\"], select)"),
            ("web/static/css/other-workspaces.css", ".vpn-btn-frame .btn-xxs"),
            ("web/static/css/other-workspaces.css", ":is(.adb-button-frame, .vnc-button-frame) .btn-xxs"),
        )
        for name, role in roles:
            source = (ROOT / name).read_text(encoding="utf-8")
            styles = [source] if name.endswith(".css") else re.findall(
                r"<style\b[^>]*>(.*?)</style\s*>", source, re.I | re.S,
            )
            for style in styles:
                for _, selector, body, line in _css_leaf_rules(style):
                    if role in selector:
                        self.assertNotRegex(
                            body, r"(?:^|;)\s*(?:(?:min-|max-)?height|(?:min-|max-)?block-size)\s*:",
                            (name, line, selector),
                        )

    def test_standalone_single_select_does_not_outrank_pagination_role(self):
        controls = (CSS / "form-controls.css").read_text(encoding="utf-8")
        self.assertIn('select:where(:not([multiple]):is(:not([size]),[size="1"]))) { height:', controls)
        foundation = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        self.assertRegex(foundation, r"\.ui-pagination-footer select\s*\{[^}]*height: var\(--ui-control-height-dense\)")

    def test_card_and_control_radius_share_one_value(self):
        source = (CSS / "ui-sizing.css").read_text(encoding="utf-8")
        self.assertIn("--ui-radius-control: 6px;", source)
        self.assertIn("--ui-radius-card: var(--ui-radius-control);", source)

    def test_dashboard_compound_and_trend_roles_have_one_owner(self):
        shared = (CSS / "form-controls.css").read_text(encoding="utf-8")
        foundation = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        self.assertIn(".ui-dashboard .select-with-add", shared)
        self.assertIn(".ui-dashboard .select-add-btn", shared)
        self.assertIn(".ui-dashboard .trend-panel {", foundation)
        self.assertNotIn("trend-start-btn", shared)
        self.assertNotIn("trend-start-btn", foundation)
        self.assertIn("button.ui-icon-button--quiet {", foundation)
        for path in ("features/gerrit/ui/render.js", "features/redmine/ui/statistics.js"):
            source = (ROOT / path).read_text(encoding="utf-8")
            self.assertNotIn("trend-start-btn", source)
            self.assertIn('class="ui-icon-button ui-icon-button--dense ui-icon-button--quiet"', source)
            self.assertIn('/static/icons/ui.svg#settings', source)
        for path in ("features/redmine/ui/page.css", "features/gerrit/ui/page.html"):
            source = (ROOT / path).read_text(encoding="utf-8")
            self.assertNotRegex(source, r"(?m)^\s*\.select-(?:with-add|add-btn)\s*\{")
            self.assertNotRegex(source, r"(?m)^\s*\.(?:trend-grid|trend-panel|trend-body|dept-table-wrap)\s*\{")

    def test_redundant_module_height_aliases_are_not_reintroduced(self):
        """Directly consume shared height roles instead of aliasing identical values."""
        legacy = (
            "--analysis-control-height",
            "--analysis-summary-row-height",
            "--analysis-tab-height",
            "--tech-control-height",
            "--workspace-tab-height",
        )
        styles = (
            "analysis-workbench-tokens.css",
            "apk-workbench.css",
            "report-workbench.css",
            "modal-tech-dialogs.css",
            "modal-tech-cases.css",
            "workspace-tabs.css",
        )
        for name in styles:
            with self.subTest(name=name):
                source = (CSS / name).read_text(encoding="utf-8")
                for alias in legacy:
                    self.assertNotIn(alias, source)
        page = (CSS / "common-page.css").read_text(encoding="utf-8")
        self.assertNotIn("#kb-doc-tags { height: 26px; }", page)
        self.assertIn("#suite-download-url { width: 100%; }", page)
        for name in ("agent.html", "notes.html", "test-suites.html"):
            markup = (ROOT / "web/shell/pages" / name).read_text(encoding="utf-8")
            self.assertIn("ui-workspace-toolbar", markup)
            self.assertIn("ui-workspace-control", markup)
        layout = (CSS / "common-layout.css").read_text(encoding="utf-8")
        action = re.search(r"\.btn-act\s*\{([^}]*)\}", layout)
        self.assertIsNotNone(action)
        for prop in ("height", "min-height"):
            self.assertRegex(action[1], rf"(?:^|;)\s*{prop}:\s*var\(--ui-control-height-dense\)\s*;")

    def test_stacked_workspace_uses_one_panel_template(self):
        layout = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        self.assertRegex(layout, r"\.ui-workspace-stack:not\(\[hidden\]\)\s*\{[^}]*gap:\s*var\(--ui-spacing-sm\)")
        self.assertRegex(layout, r"\.ui-panel-frame,[^{}]*\.ui-workspace-panel,[^{}]*\{[^}]*border-radius:\s*var\(--ui-radius-card\)")
        for name in ("notes.html", "test-suites.html"):
            markup = (ROOT / "web/shell/pages" / name).read_text(encoding="utf-8")
            for role in ("ui-workspace-stack", "ui-workspace-toolbar-panel", "ui-workspace-content",
                         "ui-workspace-panel", "ui-workspace-toolbar", "ui-workspace-control"):
                self.assertIn(role, markup, (name, role))
        for name in ("common-page.css", "other-workspaces.css"):
            source = (CSS / name).read_text(encoding="utf-8")
            self.assertNotRegex(source, r"\.suite-download-section\s*\{")
            self.assertNotIn(".kb-external-layout", source)

    def test_native_choice_role_has_one_geometry_owner(self):
        sizing = (CSS / "ui-sizing.css").read_text(encoding="utf-8")
        self.assertIn("--ui-choice-size: 16px;", sizing)
        self.assertIn("--ui-choice-target-height: var(--ui-control-height-dense);", sizing)
        self.assertIn("--ui-choice-target-height: var(--ui-touch-target-height);", sizing)
        self.assertIn("input:not([type=checkbox],[type=radio])", sizing)
        for name, selector in (
            ("modal-tech-dialogs.css", ".tech-dialog input:is([type=checkbox],[type=radio])"),
            ("device-inventory.css", '#devices-main-view input[type="checkbox"]'),
            ("update-radar-settings.css", "#radar-settings-form input[type=checkbox]"),
        ):
            self.assertNotIn(selector, (CSS / name).read_text(encoding="utf-8"))
        markup = (ROOT / "features/automation/ui/page.html").read_text(encoding="utf-8")
        self.assertEqual(markup.count('class="auto-follow ui-choice-row"'), 4)
        self.assertIn('class="history-report-filter ui-choice-row"', markup)

    def test_filter_toolbar_has_one_desktop_geometry(self):
        source = (CSS / "ui-sizing.css").read_text(encoding="utf-8")
        rule = source.split(".ui-workspace-toolbar.ui-workspace-toolbar--filter {", 1)[1].split("}", 1)[0]
        self.assertIn("--ui-filter-control-height: var(--ui-control-height-dense);", rule)
        self.assertNotIn("--ui-filter-control-height: var(--ui-control-height);", source)
        self.assertIn("calc((var(--ui-workspace-toolbar-height) - var(--ui-control-height-dense)) / 2 - 1px)", source)
        self.assertIn(".ui-workspace-toolbar.ui-workspace-toolbar--filter.ui-panel-frame", source)
        self.assertIn(".ui-workspace-toolbar-panel > .ui-workspace-toolbar.ui-workspace-toolbar--filter", source)
        self.assertNotIn("ui-workspace-toolbar--compact", source)
        for path in (ROOT / "web/shell/pages").glob("*.html"):
            self.assertNotIn("ui-workspace-toolbar--compact", path.read_text(encoding="utf-8"), path)
        self.assertNotIn("#page-test-suites", source)
        self.assertNotIn(".suite-download-row", source)

    def test_filter_toolbar_has_no_superseded_page_rules(self):
        removed = {
            "common-page.css": ("#users-main-view", "#agent-access-panel", "#sdk-config-panel",
                                "#audit-main-view", "#audit-outbox-panel", "#audit-disk-panel",
                                "#btn-download-suite", "#btn-extract-suite", "#api-search-input"),
            "agent-access.css": ("#agent-access-search", "#agent-access-status-filter", ".agent-access-table-wrap"),
            "api-docs-workbench.css": (".api-search-box", "#api-search-input"),
            "other-workspaces.css": (".users-list-toolbar", ".users-list-filters", ".users-list-actions",
                                     "#users-list-search", "#users-list-status-filter", ".audit-dashboard",
                                     ".audit-filter-bar", ".suite-download-field", "#btn-extract-suite"),
            "audit-disk.css": (".audit-disk-filters",),
            "typography/shell-layout.css": ("#api-search-input",),
        }
        for name, selectors in removed.items():
            for _, selector, _, line in _css_leaf_rules((CSS / name).read_text(encoding="utf-8")):
                for obsolete in selectors:
                    self.assertNotRegex(selector, rf"{re.escape(obsolete)}(?![\w-])", (name, line, selector))
        for name, count in (("users.html", 3), ("security-audit.html", 3), ("devices.html", 1),
                            ("api-docs.html", 3), ("notes.html", 1), ("test-suites.html", 1)):
            source = (ROOT / "web/shell/pages" / name).read_text(encoding="utf-8")
            self.assertEqual(source.count("ui-workspace-toolbar--filter"), count, name)
        api = (ROOT / "web/shell/pages/api-docs.html").read_text(encoding="utf-8")
        self.assertIn('class="api-method-buttons ui-workspace-toolbar ui-workspace-toolbar--filter"', api)
        self.assertEqual(api.count("ui-filter-button"), 18)
        self.assertNotIn("filter-btn", api)
        for toolbar in ("api-search-toolbar", "api-category-toolbar"):
            self.assertIn(f'class="{toolbar} ui-panel-frame ui-workspace-toolbar ui-workspace-toolbar--filter"', api)
        users = (ROOT / "web/shell/pages/users.html").read_text(encoding="utf-8")
        self.assertEqual(users.count("ui-toolbar-search--bounded"), 2)
        self.assertEqual(users.count("ui-toolbar-select--compact"), 2)
        disk = (ROOT / "web/shell/pages/security-audit.html").read_text(encoding="utf-8")
        self.assertEqual(disk.count("ui-toolbar-select--regular"), 6)
        self.assertEqual(disk.count("ui-toolbar-search--grow"), 3)
        self.assertEqual(disk.count("ui-workspace-stack"), 3)
        for panel_id in ("audit-main-view", "audit-outbox-panel", "audit-disk-panel"):
            self.assertRegex(disk, rf'id="{panel_id}" class="[^"]*ui-workspace-stack[^"]*"')
        self.assertNotIn('id="audit-retention-panel"', disk)

    def test_ats_lists_reuse_separate_shell_filter_and_data_table_frames(self):
        markup = (ROOT / "features/automation/ui/page.html").read_text(encoding="utf-8")
        self.assertEqual(markup.count(
            'class="ui-panel-frame ui-workspace-toolbar ui-workspace-toolbar--filter ats-list-toolbar"'
        ), 3)
        self.assertEqual(markup.count(
            'class="list-table-wrap task-table-scroll ui-workspace-scroll ui-panel-frame"'
        ), 3)
        self.assertEqual(markup.count(
            'class="panel stage-panel ui-workspace-panel ui-panel-unframed"'
        ), 3)
        for name in ("devices", "users"):
            source = (ROOT / "web/shell/pages" / f"{name}.html").read_text(encoding="utf-8")
            self.assertIn("ui-workspace-toolbar--filter", source)
            self.assertIn("ui-workspace-panel--scroll", source)

    def test_shared_data_table_scrollbars_reserve_no_unused_header_width(self):
        source = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        rule = source.split("/* Table headers must paint to the inner right edge", 1)[1]
        rule = rule.split("}", 1)[0]
        for name in (".ui-workspace-scroll", ".ui-workspace-panel--scroll",
                     ".users-table-wrap", ".devices-table-wrap", ".list-table-wrap",
                     ".agent-access-table-wrap", ".audit-table-wrap"):
            self.assertIn(name, rule)
        self.assertIn(":has(> table)", rule)
        self.assertIn("scrollbar-gutter: auto;", rule)
        # Ordinary scroll owners are automatic; stable alignment is explicit.
        # Read the standalone role rule; combined selectors such as
        # `.ui-sidebar-list.ui-workspace-scroll` add padding but no gutter policy.
        workspace = re.search(r"(?m)^\.ui-workspace-scroll \{\n([^}]*)\}", source)
        self.assertIsNotNone(workspace)
        self.assertIn("scrollbar-gutter: auto;", workspace.group(1))
        sizing = (CSS / "ui-sizing.css").read_text(encoding="utf-8")
        self.assertRegex(sizing, r"\.ui-scroll--stable\s*\{\s*scrollbar-gutter:\s*stable;")
        self.assertNotIn("scrollbar-gutter: auto;", (CSS / "device-inventory.css").read_text(encoding="utf-8"))

    def test_device_inventory_inherits_stack_spacing(self):
        markup = (ROOT / "web/shell/pages/devices.html").read_text(encoding="utf-8")
        self.assertRegex(markup, r'id="devices-main-view" class="ui-workspace-stack">\s*<div class="page-stat-row">')
        self.assertNotIn('devices-scope-hint', markup)
        self.assertIn('devices-table-wrap list-table-wrap ui-workspace-content ui-workspace-panel--scroll', markup)
        source = (CSS / "device-inventory.css").read_text(encoding="utf-8")
        for _, selector, body, line in _css_leaf_rules(source):
            if selector.strip() in ("#devices-main-view", "#devices-main-view:not([hidden])",
                                     "#devices-main-view > * + *", "#devices-main-view > *",
                                     "#devices-main-view .devices-table-wrap"):
                self.assertNotRegex(body, r"(?:^|;)\s*(?:margin(?:-[\w-]+)?|gap|display|flex(?:-[\w-]+)?|background)\s*:", (line, selector))

    def test_shared_workspace_spacing_has_no_page_overrides(self):
        api = (ROOT / "web/shell/pages/api-docs.html").read_text(encoding="utf-8")
        self.assertIn('class="api-dashboard ui-workspace-stack"', api)
        css = (CSS / "api-docs-workbench.css").read_text(encoding="utf-8")
        self.assertNotRegex(css, r"\.api-dashboard\s*\{")
        self.assertNotIn(".api-category-toolbar .filter-btn", css)
        self.assertNotIn(".api-method-buttons button", css)
        shared = (CSS / "common-components.css").read_text(encoding="utf-8")
        self.assertIn('.btn-xs.ui-filter-button[aria-pressed="true"]', shared)
        host = (CSS / "common.css").read_text(encoding="utf-8")
        self.assertRegex(host, r"\.host-workspace-grid\s*\{[^}]*gap:\s*var\(--ui-spacing-sm\)")
        overrides = (CSS / "other-workspaces.css").read_text(encoding="utf-8")
        self.assertNotRegex(overrides, r"\.host-workspace-grid\s*\{")
        cluster = (ROOT / "features/cluster/ui/page.css").read_text(encoding="utf-8")
        for _, selector, body, line in _css_leaf_rules(cluster):
            if "#tab-dashboard" in selector or "#tab-management" in selector:
                if set(part.strip() for part in selector.split(",")) <= {"#tab-dashboard", "#tab-management"}:
                    self.assertNotRegex(body, r"(?:^|;)\s*padding(?:-[\w-]+)?\s*:", (line, selector))
        self.assertNotIn("border-radius:9px;background:#1c1c24", cluster)
        cluster_markup = (ROOT / "features/cluster/ui/page.html").read_text(encoding="utf-8")
        self.assertNotIn("main{max-width:100%;gap:10px}", cluster_markup)
        suite = (CSS / "common-page.css").read_text(encoding="utf-8")
        self.assertNotRegex(suite, r"\.suite-browser-filter\s*\{[^}]*width:\s*calc\(100% - 20px\)")

    def test_header_segmented_tabs_all_use_public_role(self):
        for filename in ("users.html", "security-audit.html", "notes.html"):
            markup = (ROOT / "web/shell/pages" / filename).read_text(encoding="utf-8")
            self.assertRegex(markup, r'<div class="users-view-tabs ui-segmented"[^>]*role="tablist"', filename)
        devices = (ROOT / "web/shell/pages/devices.html").read_text(encoding="utf-8")
        self.assertRegex(devices, r'<div class="ui-segmented" id="devices-view-tabs" role="tablist"')
        self.assertRegex(devices, r"\{%\s*include\s+'components/page-header-actions\.html'\s*%\}\s*<div class=\"ui-segmented\" id=\"devices-view-tabs\"")
        for filename in ("common.css", "typography/shell-layout.css"):
            self.assertNotIn("#devices-view-tabs", (CSS / filename).read_text(encoding="utf-8"))

    def test_test_log_switcher_uses_public_segmented_role(self):
        markup = (ROOT / "web/shell/pages/test.html").read_text(encoding="utf-8")
        self.assertIn('<div class="ui-segmented" role="tablist" aria-label="日志类型">', markup)
        self.assertNotIn("log-tab-btn", markup)
        for filename in ("common.css", "other-workspaces.css", "typography/shell-layout.css",
                         "typography/shell-workspaces.css"):
            self.assertNotIn(".log-tab-btn", (CSS / filename).read_text(encoding="utf-8"))


    def test_compact_list_geometry_is_shared_by_suite_and_agent(self):
        shared = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        for role in ("ui-compact-list", "ui-compact-list-item", "ui-compact-list-copy"):
            self.assertIn("." + role + " {", shared)
        self.assertIn("min-height: var(--ui-compact-list-item-height);", shared)
        for selector in (".ui-compact-list-item", ".ui-sidebar-body .ui-sidebar-entry"):
            rule = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", shared)
            self.assertIsNotNone(rule, selector)
            self.assertIn("padding-inline: var(--ui-compact-list-item-inline-inset);", rule[1])
        compact = re.search(r"\.ui-compact-list-item\s*\{([^}]*)\}", shared)
        self.assertIn("padding-block: var(--ui-compact-list-inset);", compact[1])
        for html, js in (("test-suites.html", "test-suite-browser.js"),
                         ("agent.html", "conversational-agent.js")):
            self.assertIn("ui-compact-list", (ROOT / "web/shell/pages" / html).read_text(encoding="utf-8"))
            source = (ROOT / "web/static/js/pages" / js).read_text(encoding="utf-8")
            for role in ("ui-compact-list-item", "ui-compact-list-copy"):
                self.assertIn(role, source)
        for filename, selectors in (("other-workspaces.css", ("suite-suite-item", "suite-browser-list", "suite-suite-path")),
                                    ("common-layout.css", ("suite-suite-item",)),
                                    ("workspace-panels.css", ("agent-session-item", "agent-session-main", "agent-session-list"))):
            for _, selector, body, _ in _css_leaf_rules((CSS / filename).read_text(encoding="utf-8")):
                if any(name in selector for name in selectors):
                    self.assertNotRegex(body, r"(?:^|;)\s*(?:min-height|height|padding(?:-[\w-]+)?|margin(?:-[\w-]+)?|gap)\s*:", selector)


    def test_reports_and_suite_header_host_fields_use_shared_role(self):
        common = (CSS / "common.css").read_text(encoding="utf-8")
        self.assertIn(".page-header-actions > .ui-header-host-field {", common)
        self.assertNotIn("#page-test-suites .page-header-actions label[data-multi-host-control]", common)
        reports = (ROOT / "web/shell/pages/reports.html").read_text(encoding="utf-8")
        suites = (ROOT / "web/shell/pages/test-suites.html").read_text(encoding="utf-8")
        self.assertLess(reports.index('id="filter-user-checkbox"'), reports.index('id="reports-worker-filter"'))
        for page in (reports, suites):
            self.assertIn('class="ui-header-host-field', page)
            self.assertIn('class="header-host-select entry-field"', page)


    def test_sidebar_list_roles_cover_suite_agent_and_knowledge(self):
        shared = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        for role in ("ui-sidebar-list", "ui-sidebar-heading", "ui-sidebar-search",
                     "ui-sidebar-controls", "ui-sidebar-body", "ui-sidebar-entry", "ui-sidebar-row",
                     "ui-sidebar-empty", "ui-sidebar-footer"):
            self.assertIn("." + role, shared)
        for page in ("test-suites.html", "agent.html", "notes.html"):
            source = (ROOT / "web/shell/pages" / page).read_text(encoding="utf-8")
            for role in ("ui-sidebar-list", "ui-sidebar-heading", "ui-sidebar-title",
                         "ui-sidebar-search", "ui-sidebar-body"):
                self.assertIn(role, source, page)
        notes = (ROOT / "web/shell/pages/notes.html").read_text(encoding="utf-8")
        self.assertLess(notes.index('id="kb-search-input"'), notes.index('id="kb-space-list"'))
        self.assertLess(notes.index('id="kb-space-list"'), notes.index('id="kb-tree"'))
        self.assertNotIn('data-click="kbSearch"', notes)
        self.assertIn('data-input="kbScheduleSearch"', notes)
        knowledge = (ROOT / "web/static/js/shell/shell-personal-knowledge.js").read_text(encoding="utf-8")
        for role in ("ui-sidebar-row", "ui-sidebar-entry", "ui-sidebar-label"):
            self.assertIn(role, knowledge)
        workspace = (CSS / "workspace-panels.css").read_text(encoding="utf-8")
        other = (CSS / "other-workspaces.css").read_text(encoding="utf-8")
        self.assertNotIn(".agent-session-item.active {", workspace)
        self.assertNotIn(".suite-suite-item.active {", other)
        self.assertNotIn(".kb-nav-button.is-selected {", other)
        self.assertNotIn("#kb-space-list {", (CSS / "common-page.css").read_text(encoding="utf-8"))

    def test_enter_search_has_no_redundant_submit_buttons(self):
        suites = (ROOT / "web/shell/pages/test-suites.html").read_text(encoding="utf-8")
        redmine = (ROOT / "features/redmine/ui/page.html").read_text(encoding="utf-8")
        self.assertIn('data-keydown="handleSuiteFileSearchKeydown"', suites)
        self.assertNotIn('data-click="searchSuiteFiles"', suites)
        self.assertIn('class="ui-search-clear" data-click="clearSuiteFileSearch"', suites)
        self.assertNotIn('class="suite-search-bar ', suites)
        self.assertIn('ui-search-field--clearable', suites)
        self.assertIn('data-keydown="submitCaseSearch" data-key="Enter"', redmine)
        self.assertNotIn('data-click="loadCases">搜索', redmine)
        self.assertNotIn(".suite-search-submit", (CSS / "other-workspaces.css").read_text(encoding="utf-8"))

    def test_tracked_sources_have_no_redundant_ordinary_search_buttons(self):
        failures = []
        for path in _tracked_ui_sources():
            if path.suffix == ".css":
                continue
            source = (ROOT / path).read_text(encoding="utf-8")
            failures.extend(f"{path}:{line}: redundant search submit button"
                            for line in _redundant_search_buttons(source))
        self.assertFalse(failures, "\n" + "\n".join(failures))

    def test_search_button_scanner_distinguishes_search_and_other_operations(self):
        rejected = (
            '<input type="search" data-input="filterList"><button>搜索</button>',
            '<input placeholder="搜索文件" data-keydown="searchFiles" data-key="Enter">\n<button>查询</button>',
            '<input id="file-search" data-keydown="handleSuiteFileSearchKeydown"><button><svg></svg> 搜索</button>',
            '<input placeholder="检索" data-input="runSearch"><!-- shared --><button>检索</button>',
        )
        accepted = (
            '<input placeholder="搜索" data-keydown="search" data-key="Enter"><button>清除</button>',
            '<input type="search" data-input="filter"><button>刷新</button>',
            '<input placeholder="Gerrit query"><button>查询</button>',
            '<input placeholder="搜索" data-input="filter"><button role="tab">查询</button>',
            '<input placeholder="搜索" data-input="filter">',
        )
        for source in rejected:
            self.assertTrue(list(_redundant_search_buttons(source)), source)
        for source in accepted:
            self.assertFalse(list(_redundant_search_buttons(source)), source)

    def test_workspace_sidebar_roles(self):
        foundation = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        rule = re.search(r"\.ui-workspace-grid--navigation\s*\{([^}]*)\}", foundation)
        self.assertIsNotNone(rule)
        self.assertIn("grid-template-columns: var(--ui-workspace-navigation-width)", rule[1])
        for path in ("web/shell/pages/agent.html", "web/shell/pages/notes.html",
                     "web/shell/pages/test-suites.html", "web/shell/pages/apk-analysis.html", "features/redmine/ui/page.html"):
            markup = (ROOT / path).read_text(encoding="utf-8")
            self.assertIn("ui-workspace-grid--navigation", markup, path)
        for filename in ("workspace-panels.css", "common.css", "common-layout.css"):
            css = (CSS / filename).read_text(encoding="utf-8")
            self.assertNotIn("grid-template-columns: var(--ui-workspace-navigation-width)", css)
        for name, selector in (("api-docs.html", "api-body-grid"), ("security-audit.html", "audit-content-grid")):
            markup = (ROOT / "web/shell/pages" / name).read_text(encoding="utf-8")
            self.assertRegex(markup, rf'class="{selector} ui-workspace-grid ui-workspace-grid--aside"')
        for name, selector in (("api-docs-workbench.css", ".api-body-grid"), ("other-workspaces.css", ".audit-content-grid")):
            css = (CSS / name).read_text(encoding="utf-8")
            self.assertNotRegex(css, re.escape(selector) + r"\s*\{[^}]*grid-template-columns")

    def test_navigation_resizer_uses_shared_template(self):
        for name in ("notes.html", "agent.html", "test-suites.html", "apk-analysis.html"):
            markup = (ROOT / "web/shell/pages" / name).read_text(encoding="utf-8")
            self.assertIn("ui-workspace-resizable", markup)
            self.assertIn("components/workspace-resizer.html", markup)
            self.assertNotIn("kb-navigation-resizer", markup)
        component = (ROOT / "web/shell/components/workspace-resizer.html").read_text(encoding="utf-8")
        self.assertIn('role="separator"', component)
        source = (ROOT / "web/static/js/workspace-resizer.js").read_text(encoding="utf-8")
        self.assertIn("setPointerCapture", source)
        self.assertNotIn("localStorage", source)
        self.assertNotIn("sessionStorage", source)

    def test_console_uses_shared_auxiliary_column(self):
        markup = (ROOT / "features/devices/ui/page.js").read_text(encoding="utf-8")
        self.assertIn('class="console-layout ui-workspace-grid ui-workspace-grid--aside ui-workspace-grid--aside-persistent"', markup)
        source = (ROOT / "features/devices/ui/page.css").read_text(encoding="utf-8")
        self.assertNotRegex(source, r"\.console-layout\s*\{[^}]*grid-template-columns")

    def test_auxiliary_cards_use_shared_stack_and_heading(self):
        foundation = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        for role in (".ui-aside-stack", ".ui-aside-card", ".ui-aside-body"):
            self.assertIn(role, foundation)
        for path in ("web/shell/pages/api-docs.html", "web/shell/pages/security-audit.html",
                     "features/devices/ui/page.js"):
            markup = (ROOT / path).read_text(encoding="utf-8")
            for role in ("ui-aside-stack", "ui-panel-frame ui-aside-card",
                         "ui-panel-heading ui-panel-heading--table"):
                self.assertIn(role, markup, path)
        serial = (ROOT / "features/devices/ui/page.css").read_text(encoding="utf-8")
        self.assertNotIn(".console-sidebar>section", serial)
        self.assertNotIn(".console-sidebar h3", serial)
        self.assertNotRegex(serial, r"\.console-sidebar\s*\{")
        for filename, selector in (("api-docs-workbench.css", ".api-side-panels"),
                                   ("other-workspaces.css", ".audit-side-panels")):
            self.assertNotIn(selector, (CSS / filename).read_text(encoding="utf-8"))

    def test_global_size_roles(self):
        data = (CSS / "ui-sizing.css").read_text(encoding="utf-8")
        for key, px in {
            "page-edge": 8,
            "compact-heading-height": 24,
            "modal-header-height": 50,
            "field-inset": 8,
            "field-inset-compact": 4,
            "select-leading-inset": 4,
            "header-host-select-width": 200,
            "short-filter-select-width": 112,
            "content-inset": 8,
            "native-select-inset": 4,
            "field-multiline-padding-block": 6,
            "button-inset": 10,
            "button-inset-compact": 6,
            "control-icon-gap-compact": 3,
            "control-icon-gap": 6,
            "control-icon-size": 16,
            "status-height": 24,
            "status-padding-block": 2,
            "status-padding-inline": 6,
            "workspace-toolbar-height": 36,
            "workspace-navigation-width": 250,
            "compact-list-item-height": 44,
            "compact-list-item-inline-inset": 6,
            "compact-list-content-gap": 6,
            "compact-list-line-gap": 2,
            "workspace-aside-min": 305,
            "workspace-aside-max": 350,

            "table-row-height": 36,
            "table-cell-padding-block": 2,
            "table-cell-padding-inline": 10,
            "top-card-height": 80,
            "stat-height-compact": 70,
        }.items():
            with self.subTest(key=key):
                self.assertRegex(data, rf"--ui-{key}:\s*{px}px\s*;")
        for name, owner in (
            ("control-height", "control-height-dense"),
            ("control-height-dense", "compact-heading-height"),
            ("control-height-icon", "compact-heading-height"),
            ("table-header-height", "workspace-toolbar-height"),
            ("tab-height", "workspace-toolbar-height"),
            ("control-height-dialog", "control-height"),
            ("control-height-dialog-field", "control-height"),
            ("modal-actions-min-height", "workspace-toolbar-height"),
        ):
            self.assertIn(f"--ui-{name}: var(--ui-{owner});", data)
        self.assertNotIn("--ui-segmented-inner-height", data)
        foundation = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        segmented = foundation.split(".ui-segmented .btn-xs {", 1)[1].split("}", 1)[0]
        for prop in ("height", "min-height", "max-height"):
            self.assertRegex(segmented, rf"(?:^|;)\s*{prop}:\s*var\(--ui-control-height-dense\)\s*;")
        self.assertNotRegex(data, r"--ui-[\w-]*height:\s*(?:28|32)px\s*;")
        self.assertNotIn("--ui-modal-header-height-dense", data)
        self.assertNotIn("--ui-modal-header-height-roomy", data)
        self.assertNotIn("--ui-card-heading-height", data)
        self.assertNotIn("--ui-tab-height-narrow", data)
        self.assertNotIn("--ui-control-height-small", data)
        self.assertNotIn("--ui-control-height-large", data)
        self.assertNotRegex(data, r"(?<![\w-])font(?:-size|-family|-weight)?\s*:")

    def test_remaining_interactive_geometry_uses_shared_roles(self):
        for path, selector, role in (
            (CSS / "auth-dialog.css", "#auth-gate #auth-ssh-warning-link", "control-height"),
            (CSS / "common-components.css", ".adb-proxy-assignments", "control-height"),
            (ROOT / "features/redmine/ui/daily-brief-session.css", ".issue-session-tool summary", "workspace-toolbar-height"),
        ):
            rule = path.read_text(encoding="utf-8").split(selector + " {", 1)[1].split("}", 1)[0]
            self.assertRegex(rule, rf"min-height:\s*var\(--ui-{role}\)\s*;")
        layout = (CSS / "common-layout.css").read_text(encoding="utf-8")
        rule = layout.split(".tool-actions button {", 1)[1].split("}", 1)[0]
        self.assertIn("min-width: var(--ui-control-height-dense);", rule)

    def test_heading_roles_and_dialog_filter_renderers(self):
        common = (CSS / "common.css").read_text(encoding="utf-8")
        modal = (CSS / "modal-tech-dialogs.css").read_text(encoding="utf-8")
        self.assertIn("min-height: var(--page-header-row-height, var(--ui-compact-heading-height));", common)
        self.assertIn("min-height: var(--ui-modal-header-height);", modal)
        self.assertNotIn(".modal-header:has(.modal-window-header-actions)", modal)
        self.assertNotIn("min-height: 58px;", modal)
        for name, selector in (("device-config", "dcfg-toolbar"), ("test-results", "test-results-toolbar")):
            markup = (ROOT / "web/shell/dialogs" / f"{name}.html").read_text(encoding="utf-8")
            self.assertRegex(markup, rf'class="[^"]*{selector}[^"]*ui-workspace-toolbar ui-workspace-toolbar--filter')

    def test_top_card_height_has_one_owner_and_no_legacy_aliases(self):
        sources = {path: path.read_text(encoding="utf-8")
                   for path in CSS.rglob("*.css")}
        definitions = [(path, value) for path, source in sources.items()
                       for value in re.findall(r"--ui-top-card-height\s*:\s*([^;]+);", source)]
        self.assertEqual(definitions, [(CSS / "ui-sizing.css", "80px")])
        for path, source in sources.items():
            self.assertNotRegex(source, r"--ui-stat-height(?![\w-])|--analysis-compact-upload-height", str(path))
        foundation = sources[CSS / "ui-foundations.css"]
        analysis = sources[CSS / "analysis-workbench-tokens.css"]
        self.assertIn("height: var(--ui-top-card-height)", foundation)
        self.assertEqual(analysis.count("min-height: var(--ui-top-card-height)"), 2)
        self.assertIn("min-height: var(--ui-stat-height-compact)", foundation)

    def test_perimeter_has_one_shared_template_and_no_business_selectors(self):
        source = (CSS / "ui-sizing.css").read_text(encoding="utf-8")
        self.assertEqual(source.count("--ui-page-edge: 8px;"), 1)
        self.assertRegex(
            source,
            r"\.ui-page-edge,\s*\.page-content\.container\s*\{[^}]*"
            r"padding:\s*var\(--ui-page-edge\);",
        )
        self.assertNotRegex(
            source, r"#page-|workspace-scope-|data-ui-type-root|\[data-page=",
        )
        shell = (CSS / "common.css").read_text(encoding="utf-8")
        container = shell.split(".container {", 1)[1].split("}", 1)[0]
        self.assertNotIn("padding:", container)
        for name in ("host-desktop-workspace.css", "host-terminal-workspace.css"):
            self.assertNotIn(
                "padding: 5px 8px 8px",
                (CSS / name).read_text(encoding="utf-8"),
            )

    def test_embedded_navigation_perimeter_has_one_owner(self):
        sizing = (CSS / "ui-sizing.css").read_text(encoding="utf-8")
        rule = re.search(r"\.ui-embedded-workspace \.ui-page-edge\s*\{([^}]*)\}", sizing)
        self.assertIsNotNone(rule)
        self.assertIn("padding-inline: 0;", rule[1])
        self.assertIn("padding-block-end: 0;", rule[1])
        self.assertNotIn("ui-page-edge--embedded-navigation", sizing)
        runtime = (ROOT / "web/static/js/embedded-workspace.js").read_text(encoding="utf-8")
        self.assertIn("window.frameElement?.closest('.embedded-frame-shell')", runtime)
        redmine = (ROOT / "features/redmine/ui/page.html").read_text(encoding="utf-8")
        self.assertNotIn("ui-page-edge--embedded-navigation", redmine)
        cluster = (ROOT / "features/cluster/ui/page.css").read_text(encoding="utf-8")
        self.assertNotRegex(cluster, r"\.dash-tab-pane\s*\{[^}]*\bmargin\s*:")

    def test_page_roots_opt_in_to_same_shared_perimeter(self):
        roots = {
            "web/shell/pages/desktop.html": 0,
            "web/shell/pages/terminal.html": 0,
            "web/templates/architecture.html": 1,
            "features/automation/ui/page.html": 1,
            "features/cluster/ui/page.html": 2,
            "features/devices/ui/page.html": 2,
            "features/gerrit/ui/page.html": 3,
            "features/redmine/ui/page.html": 7,
            "features/gms/ui/page.html": 2,
            "features/gms/radar/ui/page.html": 1,
            "features/devices/deployment/api.py": 1,
            "features/devices/debug/api.py": 1,
            "features/system/gms_assistant_proxy.py": 1,
        }
        # Desktop and terminal are Shell page-content.container roots, so
        # their shared padding comes from the template, not ui-page-edge
        # applied again (which would double the outer inset).
        for path, expected in roots.items():
            with self.subTest(path=path):
                source = (ROOT / path).read_text(encoding="utf-8")
                self.assertEqual(len(re.findall(r"(?<![\w-])ui-page-edge(?![\w-])", source)), expected)
        # Primary tabs start flush with the header; the action edge retains the perimeter token.
        tabs = (CSS / "workspace-tabs.css").read_text(encoding="utf-8")
        header = tabs.split(".workspace-header {", 1)[1].split("}", 1)[0]
        self.assertIn("padding-block: 0;", header)
        self.assertIn("padding-inline: 0 var(--ui-page-edge);", header)
        self.assertNotIn("padding: 0 var(--ui-page-edge);", header)
        self.assertIn("--workspace-tab-width: 110px;", tabs)
        self.assertNotIn("--workspace-header-inset:", tabs)

    def test_card_headings_share_workspace_height_and_actual_renderers(self):
        foundation = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        heading = foundation.split(".ui-panel-heading {", 1)[1].split("}", 1)[0]
        self.assertIn("min-height: var(--ui-workspace-toolbar-height);", heading)
        self.assertIn("padding: 0 var(--ui-spacing-sm);", heading)
        for path, marker in (
            ("features/cluster/ui/page.html", 'dash-panel-title ui-panel-heading'),
            ("features/cluster/ui/dash-charts.js", 'dash-panel-title ui-panel-heading'),
            ("features/cluster/ui/dash-render.js", 'dash-panel-title ui-panel-heading'),
            ("features/redmine/ui/statistics.js", 'trend-title-row ui-panel-heading'),
            ("features/gerrit/ui/render.js", 'trend-title-row ui-panel-heading'),
        ):
            source = (ROOT / path).read_text(encoding="utf-8")
            self.assertIn(marker, source, path)
        for path in (CSS / "ui-foundations.css", ROOT / "features/cluster/ui/page.css"):
            self.assertNotIn("--ui-card-heading-height", path.read_text(encoding="utf-8"), path)
        cluster = (ROOT / "features/cluster/ui/page.css").read_text(encoding="utf-8")
        self.assertNotIn(".dash-panel-title .ui-icon", cluster)
        rule = cluster.split("#dashboard .dash-panel-title{", 1)[1].split("}", 1)[0]
        self.assertNotRegex(rule, r"(?:^|;)\s*(?:height|min-height|padding|border-bottom)\s*:")

    def test_distribution_charts_use_shared_component_geometry(self):
        foundation = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        for role in ("ui-panel-heading", "ui-distribution-chart", "ui-distribution-ring",
                     "ui-distribution-center", "ui-distribution-legend"):
            self.assertIn(f".{role}", foundation)
            for page in ("api-docs.html", "security-audit.html"):
                self.assertIn(role, (ROOT / "web/shell/pages" / page).read_text(encoding="utf-8"))
        for filename, selector in (("api-docs-workbench.css", "api-method-donut"),
                                   ("other-workspaces.css", "audit-source-donut")):
            source = (CSS / filename).read_text(encoding="utf-8")
            for rule in re.finditer(r"([^{}]+)\{([^{}]*)\}", source):
                if selector in rule[1]:
                    self.assertNotRegex(rule[2], r"(?:^|[;\s])(?:width|height|flex(?:-basis)?)\s*:")

    def test_ats_and_analysis_use_shared_panel_roles(self):
        markup = (ROOT / "features/automation/ui/page.html").read_text(encoding="utf-8")
        for classes in re.findall(r'class="([^"]+)"', markup):
            roles = set(classes.split())
            if "panel-header" in roles:
                self.assertIn("ui-panel-heading", roles)
            if "history-pager" in roles:
                self.assertTrue({"ui-pagination", "ui-pagination-footer"} <= roles)
        for name in ("analysis-workbench-tokens.css", "apk-workbench.css", "report-workbench.css"):
            self.assertNotIn("--analysis-pane-heading-height", (CSS / name).read_text(encoding="utf-8"))
        report_markup = (ROOT / "web/shell/pages/report-analysis.html").read_text(encoding="utf-8")
        self.assertIn("report-overview-line ui-workspace-toolbar ui-workspace-toolbar--filter", report_markup)
        self.assertIn("report-overview ui-workspace-toolbar-panel ui-workspace-panel", report_markup)
        self.assertIn("report-failure-detail ui-workspace-panel", report_markup)
        self.assertNotIn("report-summary-grid", report_markup)
        legacy_layout = (CSS / "common-layout.css").read_text(encoding="utf-8")
        self.assertNotIn("#report-summary > div", legacy_layout)
        self.assertNotIn(".report-summary-grid", legacy_layout)
        self.assertNotIn(".report-section-head", legacy_layout)
        self.assertNotIn("report-result-card", report_markup)
        self.assertIn("analysis-status-actions ui-action-group", report_markup)
        self.assertIn("analysis-status-actions ui-action-group", (ROOT / "web/shell/pages/apk-analysis.html").read_text(encoding="utf-8"))
        analysis_css = (CSS / "analysis-workbench-tokens.css").read_text(encoding="utf-8")
        for role in ("--ui-control-height", "--ui-control-icon-size", "--ui-spacing-xs",
                     "--ui-spacing-sm", "--ui-spacing-md", "--ui-spacing-lg",
                     "--ui-type-line-heading", "--ui-type-line-body",
                     "--ui-progress-overlay-track", "--ui-progress-fill-bg"):
            self.assertIn(f"var({role})", analysis_css)
        self.assertIn("calc(var(--ui-control-height) + var(--ui-spacing-sm))", analysis_css)
        self.assertNotRegex(analysis_css, r"(?m)^\s*margin-left:\s*46px")
        for page in ("apk-analysis", "report-analysis"):
            source = (ROOT / "web/shell/pages" / f"{page}.html").read_text(encoding="utf-8")
            self.assertIn("analysis-upload-surface ui-panel-frame", source)
            self.assertIn("analysis-status-card ui-panel-frame", source)
        self.assertNotIn("report-overview-actions", report_markup)
        self.assertIn("ui-detail-strip", report_markup)
        self.assertIn("ui-workspace-grid--navigation ui-workspace-resizable", report_markup)
        self.assertIn("components/workspace-resizer.html", report_markup)
        report_script = (ROOT / "web/static/js/pages/report-analysis.js").read_text(encoding="utf-8")
        self.assertIn("ui-detail-pair--compact", report_script)
        report_css = (CSS / "report-workbench.css").read_text(encoding="utf-8")
        self.assertNotIn("minmax(205px, 1fr)", report_css)
        self.assertNotIn("minmax(190px, 1fr)", report_css)
        self.assertNotIn("height: 30px", report_css)
        self.assertNotIn("margin: 0 13px 10px", report_css)
        self.assertNotIn(".report-result-card", report_css)
        self.assertNotIn(".report-stack-number {", report_css)
        report_failure_script = (ROOT / "web/static/js/pages/report-failure-workbench.js").read_text(encoding="utf-8")
        for marker in ("report-stack ui-workspace-scroll", "report-stack-line ui-source-line",
                       "report-stack-number ui-source-line-number", "report-stack-text ui-source-line-text"):
            self.assertIn(marker, report_failure_script)
        apk_markup = (ROOT / "web/shell/pages/apk-analysis.html").read_text(encoding="utf-8")
        self.assertIn("ui-workspace-toolbar ui-workspace-divider", apk_markup)
        self.assertNotIn("--apk-source-tree-width", (CSS / "apk-workbench.css").read_text(encoding="utf-8"))

    def test_apk_manifest_metadata_uses_shared_compact_toolbar(self):
        script = (ROOT / "web/static/js/pages/apk-analysis.js").read_text(encoding="utf-8")
        self.assertIn('ui-panel-frame ui-workspace-toolbar', script)
        self.assertIn('ui-detail-strip ui-detail-strip--fill', script)
        self.assertIn('ui-detail-pair ui-detail-pair--compact', script)
        self.assertNotIn('ui-card ui-detail-grid', script)
        foundation = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        self.assertIn(".ui-detail-strip--fill > .ui-detail-pair--compact", foundation)
        self.assertNotIn("apk-manifest-info", (CSS / "apk-workbench.css").read_text(encoding="utf-8"))

    def test_shared_kpi_and_pagination_roles(self):
        foundation = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        self.assertIn(".ui-kpi-card--icon", foundation)
        self.assertIn(".ui-dashboard .stat-card", foundation)
        self.assertIn(".ui-kpi-row--dynamic > .page-stat-card", foundation)
        self.assertIn(".ui-pagination button", foundation)
        self.assertIn(".ui-table-actions", foundation)
        for name in ("redmine", "gerrit"):
            page = (ROOT / "features" / name / "ui/page.html").read_text(encoding="utf-8")
            self.assertIn("ui-dashboard", page)
            self.assertIn("/static/css/ui-foundations.css", page)
            self.assertIn("/static/css/form-controls.css", page)
        for name in ("devices.html", "api-docs.html"):
            markup = (ROOT / "web/shell/pages" / name).read_text(encoding="utf-8")
            self.assertIn("ui-pagination-footer", markup)
        for path in ("features/cluster/ui/page.html", "features/cluster/ui/dash-render.js"):
            source = (ROOT / path).read_text(encoding="utf-8")
            self.assertIn("ui-kpi-card--icon", source)
            self.assertIn("ui-kpi-icon", source)

    def test_dynamic_dashboard_roles_have_one_geometry_owner(self):
        for feature, renderer in (("redmine", "statistics.js"), ("gerrit", "render.js")):
            source = (ROOT / "features" / feature / "ui" / renderer).read_text(encoding="utf-8")
            self.assertIn('stats-grid ui-kpi-grid', source)
            self.assertNotIn('class="stats-grid"', source)
        cluster = (ROOT / "features/cluster/ui/management.js").read_text(encoding="utf-8")
        self.assertIn("worker-actions ui-table-actions ui-table-actions--end", cluster)
        self.assertIn('assessment ${l.cls} ui-status', cluster)
        page = (ROOT / "features/cluster/ui/page.html").read_text(encoding="utf-8")
        css = (ROOT / "features/cluster/ui/page.css").read_text(encoding="utf-8")
        self.assertNotRegex(page, r"\.assessment\s*\{")
        self.assertNotIn("#tab-management .worker-actions{gap:", css)
        self.assertNotIn(".cards{grid-template-columns:repeat(4", page)

    def test_common_form_kpi_and_log_component_geometry(self):
        controls = (CSS / "common-components.css").read_text(encoding="utf-8")
        for selector, prop, token in (
            (".form-row", "min-height", "control-height"),
            (".entry-field", "height", "control-height"),
            (".combo-box", "height", "control-height"),
            (".input-with-btn .entry-field", "height", "compound-height"),
        ):
            with self.subTest(selector=selector):
                rule = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", controls)
                self.assertIsNotNone(rule)
                self.assertIn(f"{prop}: var(--ui-{token});", rule[1])
        foundation = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        for role in (".ui-kpi-card--compact", ".ui-kpi-grid", ".ui-empty-state", ".ui-log-toolbar"):
            self.assertIn(role, foundation)
        redmine = (ROOT / "features/redmine/ui/page.css").read_text(encoding="utf-8")
        self.assertNotRegex(redmine, r"\.daily-brief-metric\s*\{")
        renderer = (ROOT / "features/redmine/ui/daily-brief.js").read_text(encoding="utf-8")
        self.assertEqual(renderer.count('daily-brief-metric ui-kpi-card--compact'), 6)
        self.assertIn('daily-brief-status ui-status', renderer)
        workspace = (CSS / "other-workspaces.css").read_text(encoding="utf-8")
        self.assertNotRegex(workspace, r"\.page-ui-rework\s+\.page-stat-row\s*\{[^}]*gap:")
        self.assertNotRegex(workspace, r"\.page-ui-rework\s+\.suite-empty\s*\{")

    def test_status_empty_and_log_roles_are_shared_by_renderers(self):
        for path, roles in {
            "features/cluster/ui/state.js": ("status ui-status", "is-danger", "is-success"),
            "features/cluster/ui/management.js": ("ui-empty-state", "table-placeholder", "status ui-status"),
            "features/devices/ui/page.js": ("status-pill ui-status", "ui-log-toolbar", "ui-log-actions", "ui-log-content"),
            "web/static/js/pages/sdk-config.js": ("agent-access-status-badge ui-status",),
            "web/static/js/pages/agent-access.js": ("agent-token-status ui-status",),
            "features/gerrit/ui/render.js": ("renderGerritStatus", "ui-status", "ui-empty-state"),
            "features/automation/ui/runs.js": ("badge ui-status", "automationStatusTone"),
            "web/static/js/pages/report-analysis.js": ("dx-status-pill ui-status", "dx-exempt-badge ui-status"),
            "web/static/js/pages/test-reports.js": ("ui-table-actions ui-table-actions--wrap", "btn-tone-info"),
        }.items():
            with self.subTest(path=path):
                source = (ROOT / path).read_text(encoding="utf-8")
                for role in roles:
                    self.assertIn(role, source)
        for name, legacy in {
            "common.css": ("--radius-control:", "--radius-surface:", "td.table-placeholder {"),
            "common-components.css": ("var(--radius-surface)",),
            "analysis-workbench-tokens.css": ("--analysis-pane-radius:", "--analysis-pane-gap:"),
            "report-workbench.css": ("var(--analysis-pane-radius)", "var(--analysis-pane-gap)"),
            "other-workspaces.css": ("--workbench-radius:",),
        }.items():
            source = (CSS / name).read_text(encoding="utf-8")
            for token in legacy:
                self.assertNotIn(token, source, (name, token))
        reports = (ROOT / "web/static/js/pages/test-reports.js").read_text(encoding="utf-8")
        self.assertNotRegex(reports, r'<button[^>]*data-action="(?:analyze|retry|results|logs|download|delete)"[^>]*style=')
        foundation = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        for role in (".ui-empty-state--inline", ".ui-log-content", ".ui-table-actions--wrap"):
            self.assertIn(role, foundation)

    def test_component_reference_inventory_and_migrated_renderers(self):
        """Report candidates conservatively; dynamic selectors require review."""
        paths = list(_tracked_ui_sources())
        source_tokens = set()
        dynamic_prefixes = set()
        role_sources = {}
        styles = []
        inline_buttons = []
        inline_geometry = []
        for path in paths:
            source = (ROOT / path).read_text(encoding="utf-8")
            name = path.as_posix()
            if path.suffix == ".css":
                styles.append((name, source))
            else:
                tokens = set(re.findall(r"[\w-]+", source))
                source_tokens.update(tokens)
                dynamic_prefixes.update(re.findall(r"""([\w-]+-)(?:\$\{|\{[A-Za-z_]|['"]\s*\+)""", source))
                for role in tokens & {"ui-card", "ui-status", "ui-empty-state", "ui-log-toolbar",
                                      "ui-log-actions", "ui-log-content", "ui-file-preview",
                                      "ui-action-group", "ui-table-actions", "ui-panel-heading",
                                      "ui-workspace-toolbar", "ui-control", "ui-kpi-card--compact"}:
                    role_sources.setdefault(role, set()).add(name)
                for match in re.finditer(r"""<button\b[^>]*\bstyle\s*=\s*(["'])(.*?)\1""", source, re.I | re.S):
                    if re.search(r"(?:padding|border-radius|height|background|margin|font-size)\s*:", match[2]):
                        inline_buttons.append({"file": name, "line": source.count("\n", 0, match.start()) + 1})
                for match in re.finditer(
                    r"""<(?:button|input|select|textarea|div|span|pre|table)\b[^>]*\bstyle\s*=\s*(["'])(.*?)\1""",
                    source, re.I | re.S,
                ):
                    if re.search(
                        r"(?:^|;)\s*(?:font(?:-size|-family|-weight)?|(?:min-|max-)?(?:width|height)|padding(?:-[\w-]+)?|border-radius)\s*:",
                        match[2],
                    ):
                        inline_geometry.append({
                            "file": name, "line": source.count("\n", 0, match.start()) + 1,
                            "style": match[2][:240], "kind": "inline",
                        })
                for match in re.finditer(
                    r"\.style\.(?:fontSize|fontFamily|fontWeight|minWidth|maxWidth|minHeight|maxHeight|height|width|padding|borderRadius)\s*=",
                    source,
                ):
                    inline_geometry.append({
                        "file": name, "line": source.count("\n", 0, match.start()) + 1,
                        "style": match[0], "kind": "dynamic",
                    })
                for css in re.findall(r"<style\b[^>]*>(.*?)</style\s*>", source, re.I | re.S):
                    styles.append((name, css))
        unreferenced = []
        dynamic = []
        repeated = []
        property_candidates = []
        property_owners = {}
        for name, css in styles:
            seen = set()
            for scope, selector, body, line in _css_leaf_rules(css):
                key = (scope, selector, body)
                item = {"file": name, "selector": selector, "scope": list(scope), "line": line}
                if key in seen:
                    repeated.append(item)
                seen.add(key)
                # Same-selector property declarations may be shadowed even when the
                # full rule bodies differ. Different roots and cascade order need review.
                for prop, value in re.findall(
                    r"(?:^|;)\s*([-\w]+)\s*:\s*([^;]+)", body,
                ):
                    if not re.fullmatch(
                        r"font(?:-size|-weight|-family)?|(?:min-|max-)?(?:width|height)|padding(?:-[\w-]+)?|border(?:-radius)?|background(?:-color)?|gap|line-height",
                        prop,
                    ):
                        continue
                    owner_key = (scope, selector, prop)
                    current = {**item, "property": prop, "value": value.strip()}
                    previous = property_owners.get(owner_key)
                    if previous is not None:
                        property_candidates.append({
                            "previous": previous, "current": current,
                            "same_value": previous["value"] == current["value"],
                        })
                    property_owners[owner_key] = current
                if re.fullmatch(r"[.#][A-Za-z_][\w-]*", selector) and selector[1:] not in source_tokens:
                    if any(selector[1:].startswith(prefix) for prefix in dynamic_prefixes):
                        dynamic.append(item)
                    else:
                        unreferenced.append(item)
        evidence = {"source_count": len(paths), "style_blocks": len(styles),
                    "unreferenced_candidates": unreferenced,
                    "dynamic_reference_candidates": dynamic,
                    "repeated_rule_candidates": repeated, "inline_button_candidates": inline_buttons,
                    "repeated_property_candidates": property_candidates,
                    "inline_geometry_candidates": inline_geometry,
                    "public_component_sources": {role: sorted(files) for role, files in sorted(role_sources.items())}}
        output = os.getenv("GMS_UI_PREVIEW_DIR")
        if output:
            directory = Path(output)
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "css-reference-inventory.json").write_text(
                json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        self.assertTrue(styles)
        foundation = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        for role in (".ui-card", ".ui-file-preview", ".ui-empty-state--compact"):
            self.assertIn(role, foundation)
        for path, roles in {
            "features/redmine/ui/knowledge.js": ("case-card ui-compact-list-item", "case-status ui-status", "ref-badge ui-status"),
            "features/redmine/ui/core.js": ("claim-badge ui-status",),
            "features/gms/ui/page.js": ("gerritStatusTone", "gerrit-badge ui-status"),
            "web/static/js/shell/tools-render.js": ("tool-card ui-card", "ui-action-group"),
            "web/static/js/shell/shell-personal-knowledge.js": ("kb-nav-label", "kb-nav-button"),
            "web/shell/pages/apk-analysis.html": ("ui-file-preview",),
            "web/static/js/pages/sdk-config.js": ("ui-empty-state--compact",),
        }.items():
            source = (ROOT / path).read_text(encoding="utf-8")
            for role in roles:
                self.assertIn(role, source, path)
        for path in ("web/static/js/shell/tools-render.js", "web/static/js/shell/server-sync.js",
                     "web/static/js/shell/utility-tools.js", "web/static/js/shell/shell-device-management.js"):
            source = (ROOT / path).read_text(encoding="utf-8")
            self.assertNotRegex(source, r'<button[^>]*\bstyle="[^"]*(?:padding|border-radius|actionButtonStyle)', path)
        renderer = (ROOT / "web/static/js/shell/tools-render.js").read_text(encoding="utf-8")
        for obsolete in ("addButtonBackground", "sectionStyle", "actionsStyle"):
            self.assertNotIn(obsolete, renderer)

    def test_icon_button_reference_inventory(self):
        """Inventory static and JS-rendered icon actions; do not count text actions."""
        records = []
        for path in _tracked_ui_sources():
            if path.suffix == ".css" or path.parts[0] not in ("web", "features"):
                continue
            source = (ROOT / path).read_text(encoding="utf-8")
            for match in re.finditer(r"<button\b([^>]*)>([\s\S]*?)</button>", source, re.I):
                attrs, body = match.groups()
                label = re.sub(r"<svg\b[\s\S]*?</svg>", "", body, flags=re.I)
                label = re.sub(r"<[^>]+>", "", label).strip()
                if not ((not label and "<svg" in body.lower())
                        or label in ("×", "&times;", "＋", "−", "✏️", "🔄", "⚙️", "✕", "✖")):
                    continue
                cls = re.search(r'class=["\']([^"\']*)', attrs)
                classes = cls.group(1).split() if cls else []
                if "ui-icon-button" in classes:
                    role = "common"
                elif any(c in classes for c in (
                    "modal-close", "password-visibility-toggle", "select-add-btn",
                    "modal-window-minimize",
                )):
                    role = "specialized"
                else:
                    role = "review"
                records.append({
                    "file": path.as_posix(),
                    "line": source.count("\n", 0, match.start()) + 1,
                    "role": role, "classes": classes,
                    "attributes": attrs.strip()[:240],
                })
        output = os.getenv("GMS_UI_PREVIEW_DIR")
        if output:
            directory = Path(output)
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "icon-button-reference-inventory.json").write_text(
                json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        for name, marker in (
            ("features/gms/radar/ui/page.html", 'id="modify" class="ui-icon-button'),
            ("web/shell/pages/notes.html", "ui-icon-button--dense ui-workspace-control"),
            ("web/shell/pages/report-analysis.html", 'class="btn-xs ui-workspace-control"'),
        ):
            self.assertIn(marker, (ROOT / name).read_text(encoding="utf-8"), name)
        # 报告分析动作已迁移为共享 btn-xs + ui-workspace-control 文本按钮
        # (icon-only 形态不再进入 icon inventory)，仍要求两个动作挂共享
        # 控件角色并绑定同一组 handler。
        report_markup = (ROOT / "web/shell/pages/report-analysis.html").read_text(encoding="utf-8")
        for action in ("sendReportAnalysisEmail", "resetReportAnalysis"):
            self.assertRegex(
                report_markup,
                rf'<button class="btn-xs ui-workspace-control"[^>]*data-click="{action}"',
                action,
            )
        self.assertTrue(any(record["role"] == "common" for record in records))

    def test_css_reference_scanner_distinguishes_responsive_and_animation_contexts(self):
        css = (".panel { display: flex; } "
               "@media(max-width:800px){.panel{display:grid;}} "
               "@media(max-width:400px){.panel{display:grid;}} "
               ".panel { display: flex; } "
               "@keyframes pulse { from {opacity:0;} to {opacity:1;} }")
        rules = list(_css_leaf_rules(css))
        self.assertEqual(len(rules), 4)
        self.assertEqual(rules[0][:3], rules[3][:3])
        self.assertNotEqual(rules[1][0], rules[2][0])
        self.assertEqual(rules[1][1:3], rules[2][1:3])

    def test_removed_legacy_ui_selectors_do_not_return(self):
        cases = {
            "common.css": ("desktop-container", "vnc-placeholder", "device-scrollable-frame"),
            "common-layout.css": ("log-progress-container", "report-failure-card-head", "dx-meta-grid", "btn-secondary", "terminal-opened"),
            "architecture-layers.css": ("arch-layer", "arch-system-stage", "arch-legend"),
            "ui-sizing.css": ("ui-stat-card", "ui-card-heading", "ui-nowrap"),
            "data-table-page.css": ("tabs-row",),
        }
        for name, roles in cases.items():
            source = (CSS / name).read_text(encoding="utf-8")
            for role in roles:
                self.assertNotRegex(source, rf"\.{re.escape(role)}(?![\w-])", (name, role))

    def test_converged_workspace_roles_have_one_owner(self):
        foundation = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        controls = (CSS / "form-controls.css").read_text(encoding="utf-8")
        self.assertIn(".ui-segmented", foundation)
        self.assertIn(".ui-standalone-controls", controls)
        self.assertIn(".ui-data-table-controls", controls)
        gms = (ROOT / "features/gms/ui/page.html").read_text(encoding="utf-8")
        self.assertIn('class="ui-data-table-controls"', gms)
        self.assertIn("/static/css/form-controls.css", gms)
        gms_style = (CSS / "data-table-page.css").read_text(encoding="utf-8")
        self.assertNotRegex(gms_style, r"(?m)^button\s*\{")
        self.assertNotRegex(gms_style, r"(?m)^\.pager button\s*\{")
        self.assertIn("ui-workspace-toolbar--filter", gms)
        self.assertNotRegex(gms_style, r"(?m)^input, select\s*\{")
        for page in ("users.html", "security-audit.html", "desktop.html", "terminal.html", "devices.html"):
            self.assertIn("ui-segmented", (ROOT / "web/shell/pages" / page).read_text(encoding="utf-8"))
        apk = (ROOT / "web/shell/pages/apk-analysis.html").read_text(encoding="utf-8")
        self.assertIn("workspace-header--content", apk)
        self.assertEqual(len(re.findall(r'class="workspace-tab(?: active)?"', apk)), 3)
        self.assertNotIn('filter-btn workspace-tab', apk)
        agent = (ROOT / "web/static/js/pages/conversational-agent.js").read_text(encoding="utf-8")
        self.assertIn("agent-step-card ui-card", agent)
        self.assertNotIn("#aoa-panel", (CSS / "workspace-panels.css").read_text(encoding="utf-8"))
        self.assertNotRegex((CSS / "common-page.css").read_text(encoding="utf-8"), r"\.filter-btn\[data-apk-tab\]\s*\{")
        for path in ("features/automation/ui/page.html", "features/cluster/ui/page.html",
                     "features/devices/ui/page.html", "features/gms/radar/ui/page.html"):
            self.assertIn("ui-standalone-controls", (ROOT / path).read_text(encoding="utf-8"), path)

    def test_shared_templates_consume_tokens(self):
        mapping = {
            "common.css": ("--ui-control-height-dense",),
            "common-components.css": ("--ui-control-height-dense", "--ui-control-height"),
            "ui-foundations.css": ("--ui-top-card-height", "--ui-control-height-dense"),
            "form-controls.css": ("--ui-control-height", "--ui-control-height-dense"),
            "analysis-workbench-tokens.css": ("--ui-radius-card", "--ui-top-card-height"),
            "modal.css": ("--ui-modal-actions-min-height",),
            "data-table-page.css": ("--ui-workspace-toolbar-height",),
            "ui-sizing.css": ("--ui-table-header-height", "--ui-table-row-height", "--ui-table-cell-padding-block", "--ui-table-cell-padding-inline"),
        }
        for name, roles in mapping.items():
            source = (CSS / name).read_text(encoding="utf-8")
            with self.subTest(name=name):
                for role in roles:
                    self.assertIn(f"var({role})", source)


    def test_embedded_and_complex_surfaces_use_shared_geometry_roles(self):
        role_map = {
            "web/static/css/workspace-tabs.css": ("--ui-tab-height",),
            "web/static/css/analysis-workbench-tokens.css": (
                "--ui-radius-card",
            ),
            "web/static/css/common-layout.css": ("--ui-control-height-dense",),
            "web/static/css/common.css": ("--ui-control-height-icon",),
            "web/static/css/modal-tech-dialogs.css": (
                "--ui-modal-header-height", "--ui-modal-close-size",
            ),
            "web/static/css/common-components.css": ("--ui-control-height-dense",),
        }
        for path, roles in role_map.items():
            with self.subTest(path=path):
                content = (ROOT / path).read_text(encoding="utf-8")
                for role in roles:
                    self.assertIn(f"var({role})", content)
        for name in ("features/cluster/ui/page.html", "features/gms/radar/ui/page.html"):
            content = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn('class="ui-standalone-controls ui-form--touch"', content)
            self.assertNotIn("--ui-touch-target-height", content)
        redmine = (ROOT / "features/redmine/ui/page.html").read_text(encoding="utf-8")
        self.assertIn("ui-dashboard", redmine)
        self.assertIn("/static/css/ui-sizing.css", redmine)


    def test_aoa_micro_controls_keep_audited_height_roles(self):
        """AOA recorder rows must not become 32px buttons or cause 720p overflow."""
        token_source = (CSS / "ui-sizing.css").read_text(encoding="utf-8")
        aoa_source = (CSS / "aoa-workbench.css").read_text(encoding="utf-8")
        workspace_source = (CSS / "workspace-panels.css").read_text(encoding="utf-8")
        roles = {
            "aoa-command-button-height": 20,
            "aoa-command-editor-height": 22,
        }
        for name, px in roles.items():
            with self.subTest(role=name):
                self.assertRegex(token_source, rf"--ui-{name}:\s*{px}px\s*;")
        for role in roles:
            self.assertIn(f"var(--ui-{role})", aoa_source + workspace_source)
        self.assertIn("--ui-control-height", (CSS / "other-workspaces.css").read_text(encoding="utf-8"))
        redmine = (ROOT / "features/redmine/ui/page.css").read_text(encoding="utf-8")
        toolbar = re.search(r"\.daily-brief-toolbar \.ka-btn\s*\{([^}]*)\}", redmine)
        self.assertIsNotNone(toolbar)
        self.assertNotRegex(toolbar[1], r"(?:^|[;\s])(?:min-height|height|max-height)\s*:")
        self.assertNotIn("--ui-control-height-dialog-field", toolbar[1])

    def test_shell_list_header_divider_has_one_owner(self):
        common = (CSS / "common.css").read_text(encoding="utf-8")
        role = ":is(.list-table, .users-table, .agent-access-table) > thead > tr > :is(th, td)"
        rule = common.split(role, 1)[1].split("}", 1)[0]
        self.assertIn("border-bottom: 0;", rule)
        self.assertIn("box-shadow: inset 0 -1px var(--border-color);", rule)
        for filename in ("other-workspaces.css", "common-page.css", "agent-access.css", "audit-disk.css"):
            for _, selector, body, line in _css_leaf_rules((CSS / filename).read_text(encoding="utf-8")):
                if re.search(r"(?:list-table|users-table|agent-access-table|audit-(?:log|mail|disk)-table).*\bth\b", selector) and not re.search(r"\btd\b", selector):
                    self.assertNotRegex(body, r"border-bottom\s*:\s*1px", (filename, line, selector))

    def test_data_table_geometry_has_one_shared_template(self):
        source = (CSS / "ui-sizing.css").read_text(encoding="utf-8")
        for selector, role in (
            ("> thead > tr > :is(th, td)", "table-header-height"),
            ("> tbody > tr:not(:where(.group-row:not(.device-group-row))) > :is(td, th)", "table-row-height"),
            (".suite-file-table-head", "table-header-height"),
            (".suite-file-row", "table-row-height"),
        ):
            with self.subTest(selector=selector):
                rule = source.split(selector, 1)[1].split("{", 1)[1].split("}", 1)[0]
                self.assertIn("var(--ui-" + role + ")", rule)
        theme = (CSS / "theme.css").read_text(encoding="utf-8")
        self.assertIn("--ui-table-header-bg: #2b2637;", theme)
        self.assertIn("--ui-table-header-text: var(--text-on-accent);", theme)
        header_rule = source.split("> thead > tr > :is(th, td)", 1)[1].split("{", 1)[1].split("}", 1)[0]
        self.assertIn("background: var(--ui-table-header-bg);", header_rule)
        self.assertIn("color: var(--ui-table-header-text);", header_rule)
        self.assertNotIn("--ui-table-header-height-dense", source)
        self.assertNotIn("--ui-table-row-height-dense", source)
        for name in (
            "ui-foundations.css", "other-workspaces.css", "device-inventory.css",
            "agent-access.css", "audit-disk.css", "api-docs-workbench.css",
            "data-table-page.css",
        ):
            with self.subTest(name=name):
                local = (CSS / name).read_text(encoding="utf-8")
                self.assertNotIn("var(--ui-table-header-height", local)
                self.assertNotIn("var(--ui-table-row-height", local)


    def test_no_local_geometry_in_remaining_data_table_renderers(self):
        paths = (
            "web/static/js/pages/test-reports.js",
            "web/static/js/pages/security-audit.js",
            "web/static/js/shell/shell-device-management.js",
            "web/static/js/pages/firmware-burn-share.js",
            "web/shell/dialogs/firmware-share.html",
            "web/static/js/shell/shell-device-groups.js",
            "web/static/js/pages/test-control.js",
            "web/static/js/pages/test-suite-browser-reports.js",
        )
        for path in paths:
            with self.subTest(path=path):
                source = (ROOT / path).read_text(encoding="utf-8")
                self.assertNotRegex(
                    source, r"""<(?:th|td|tr)\b[^>]*style=["'][^"']*(?:height|padding|vertical-align)\s*:"""
                )
        test_control = (ROOT / "web/static/js/pages/test-control.js").read_text(encoding="utf-8")
        self.assertNotRegex(test_control, r"\bcell\.style\.(?:padding\w*|height|verticalAlign)\s*=")
        suite = (ROOT / paths[-1]).read_text(encoding="utf-8")
        self.assertNotIn("style: 'padding:", suite)
        notes = (CSS / "other-workspaces.css").read_text(encoding="utf-8")
        rule = notes.split(".kb-source-table :is(th, td) {", 1)[1].split("}", 1)[0]
        self.assertNotIn("vertical-align", rule)
        proxy = (CSS / "vpn-proxy-panel.css").read_text(encoding="utf-8")
        rule = proxy.split(".tech-dialog--vpn-proxy .vpn-proxy-table-wrap :is(th, td) {", 1)[1].split("}", 1)[0]
        self.assertNotIn("padding:", rule)
        # compact cell inset 由共享表格规则持有（vpn-proxy-panel.css 只保留引用注释）
        sizing = (CSS / "ui-sizing.css").read_text(encoding="utf-8")
        self.assertIn(
            ".vpn-proxy-table-wrap > table > :is(thead, tbody) > tr > :is(th, td) {\n"
            "    --ui-table-cell-padding-inline: var(--ui-spacing-xs);\n}",
            sizing,
        )
        architecture = (CSS / "architecture-scenes.css").read_text(encoding="utf-8")
        self.assertNotIn("height:34px;padding:7px 9px", architecture)
        scene = (ROOT / "web/static/js/pages/architecture-scenes.js").read_text(encoding="utf-8")
        self.assertIn('class="ui-detail-table"', scene)

    def test_detail_tables_are_explicit_and_data_tables_have_no_cell_overrides(self):
        redmine = (ROOT / "features/redmine/ui/page.css").read_text(encoding="utf-8")
        self.assertNotRegex(redmine, r"\.dept-table\s+td\.col-person\s*\{[^}]*padding")
        for selector in (".info-table th {", ".info-table td {"):
            rule = redmine.split(selector, 1)[1].split("}", 1)[0]
            self.assertNotIn("padding:", rule)
        issues = (ROOT / "features/redmine/ui/issues.js").read_text(encoding="utf-8")
        self.assertIn('class="info-table ui-detail-table"', issues)
        components = (CSS / "common-components.css").read_text(encoding="utf-8")
        self.assertNotIn(".dcfg-tab table:not(:has(> thead))", components)
        sizing = (CSS / "ui-sizing.css").read_text(encoding="utf-8")
        self.assertNotIn(".dcfg-tab", sizing)
        self.assertIn("table.ui-detail-table > tbody > tr > :is(th, td)", sizing)

    def test_aoa_command_grid_has_one_layout_owner(self):
        source = (CSS / "aoa-workbench.css").read_text(encoding="utf-8")
        self.assertRegex(source, r"grid-template-columns:\s*3ch minmax\(0, 1\.5fr\) minmax\(0, 1fr\) 60\.5px 156px;")
        self.assertIn("grid-column: 5; grid-row: 1;", source)
        self.assertIn("grid-column: 4 / 6;", source)
        for path in CSS.rglob("*.css"):
            if path.name == "aoa-workbench.css":
                continue
            css = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.S)
            for selector, declarations in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
                if re.search(r"\.aoa-(?:command-list-header|command-row|command-actions|command-state|actions-label|command-list)\b", selector):
                    self.assertNotRegex(
                        declarations,
                        r"(?:^|[;\s])(?:grid-template-(?:columns|rows)|grid-column|grid-row|row-gap|white-space|overflow-wrap|padding(?:-top|-bottom)?)\s*:",
                        f"{path}: {selector}",
                    )

    def test_existing_single_line_layouts_not_replaced_by_wrapping(self):
        cases = {
            "common.css": ("white-space: nowrap;", ".page-header-actions"),
            "device-inventory.css": ("white-space: nowrap;", ".device-management-table"),
            "other-workspaces.css": ("white-space:nowrap", ".users-table"),
            "api-docs-workbench.css": ("white-space:nowrap", ".api-path"),
        }
        for name, patterns in cases.items():
            source = (CSS / name).read_text(encoding="utf-8")
            with self.subTest(name=name):
                for p in patterns:
                    self.assertIn(p, source)
        self.assertIn("overflow:auto!important", (CSS / "api-docs-workbench.css").read_text(encoding="utf-8"))
        self.assertIn("white-space: nowrap", (CSS / "ui-sizing.css").read_text(encoding="utf-8"))


    def test_retired_small_control_token_is_not_reintroduced(self):
        offenders = []
        for path in _tracked_ui_sources():
            source = (ROOT / path).read_text(encoding="utf-8")
            if "--ui-control-height-small" in source:
                offenders.append(path.as_posix())
        self.assertEqual(offenders, [])

    def test_retired_28_32px_control_heights_do_not_return(self):
        """Ordinary controls use the 24/36px roles; only decorations may differ.

        Icon glyphs, step markers and decorative containers keep their own box
        (``docs/ui-sizing.md`` lists them outside the shared control roles), so
        the scan flags ``height`` / ``min-height`` / ``--*height`` values of
        28px and 32px only when the owning selector is a control role. Inline
        ``style=`` attributes and JavaScript style strings are scanned through
        the same rule because they bypass the shared stylesheet.
        """
        failures = []
        for path in _tracked_ui_sources():
            source = (ROOT / path).read_text(encoding="utf-8")
            for selector, declaration in _retired_height_declarations(path.as_posix(), source):
                if not _is_control_role(selector):
                    continue
                failures.append(f"{path}: {selector.strip()} -> {declaration}")
        self.assertEqual(failures, [], "\n" + "\n".join(failures))

    def test_tracked_ui_height_inventory(self):
        """Enumerate every tracked first-party UI source; review candidates by role."""
        paths = list(_tracked_ui_sources())
        self.assertTrue(paths)
        rows = []
        for path in paths:
            source = (ROOT / path).read_text(encoding="utf-8")
            rows.extend(_height_inventory(path.as_posix(), source))
        self.assertTrue(rows)
        destination = os.environ.get("GMS_UI_HEIGHT_INVENTORY")
        if destination:
            Path(destination).write_text(
                json.dumps({"source_count": len(paths), "candidates": rows},
                           ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

    def test_height_inventory_includes_nonretired_and_dynamic_sizes(self):
        samples = (
            ("page.css", ".ui-toolbar button { height: 24px; }", "24px"),
            ("page.html", '<input style="min-height: var(--ui-control-height)">', "var(--ui-control-height)"),
            ("page.js", "el.style.height = nextHeight + 'px';", "nextHeight"),
            ("page.js", "el.style.setProperty('min-height', value);", "value"),
        )
        for path, source, expected in samples:
            with self.subTest(path=path, source=source):
                self.assertTrue(any(expected in row["declaration"]
                                    for row in _height_inventory(path, source)))

    def test_retired_height_scanner_detects_control_roles(self):
        samples = (
            ("page.css", ".ui-toolbar button { height: 28px; }", True),
            ("page.css", ".entry-field select { min-height: 32px; }", True),
            ("page.css", ":root { --ui-control-height-compact: 28px; }", True),
            ("page.html", '<input class="ui-field" style="height: 28px">', True),
            ("page.js", "el.style.height = '32px';", True),
            ("page.css", ".tech-title-glyph { width: 28px; height: 28px; }", False),
            ("page.css", ".ui-icon { width: 32px; height: 32px; }", False),
            ("page.css", ".dx-step-label > span { height: 32px; }", False),
        )
        for name, source, expected in samples:
            hits = [declaration for selector, declaration in _retired_height_declarations(name, source)
                    if _is_control_role(selector)]
            self.assertEqual(bool(hits), expected, (name, source, hits))

    def test_tracked_sources_have_no_local_data_table_geometry(self):
        paths = list(_tracked_ui_sources())
        self.assertTrue(paths, "No tracked sources were discovered")
        failures = []
        for path in paths:
            source = (ROOT / path).read_text(encoding="utf-8")
            for violation in _table_geometry_violations(path.as_posix(), source):
                failures.append(f"{path}: {violation}")
        self.assertFalse(failures, "\n" + "\n".join(failures))

    def test_non_native_table_rows_have_one_cross_axis_alignment_owner(self):
        row_roles = (".suite-file-table-head", ".suite-file-row",
                     ".aoa-command-list-header", ".aoa-command-row")
        sizing = (CSS / "ui-sizing.css").read_text(encoding="utf-8")
        shared = [rule for _, selector, rule, _ in _css_leaf_rules(sizing)
                  if all(role in selector.split(", ") for role in row_roles)
                  and re.search(r"align-items:\s*center\b", rule)]
        self.assertEqual(len(shared), 1, shared)
        overrides = []
        for path in _tracked_ui_sources():
            if path.as_posix() == "web/static/css/ui-sizing.css":
                continue
            source = (ROOT / path).read_text(encoding="utf-8")
            styles = [source] if path.suffix == ".css" else re.findall(
                r"<style\b[^>]*>(.*?)</style\s*>", source, re.I | re.S)
            for style in styles:
                for _, selector, rule, line in _css_leaf_rules(style):
                    # Match the row itself, not an intentional nested control.
                    if any(part.strip().endswith(role)
                           for part in selector.split(",") for role in row_roles):
                        if re.search(r"(?<![\w-])align-(?:items|content|self)\s*:", rule):
                            overrides.append(f"{path}:{line}: {selector}")
        self.assertEqual(overrides, [], "\n".join(overrides))

    def test_table_geometry_scanner_detects_repeated_tokens_and_inline_rules(self):
        samples = (
            ("feature.css", ".ordinary td { height: 36px; }"),
            ("feature.css", "@media(max-width:600px){ .ordinary th { padding: var(--ui-table-cell-padding-block); }}"),
            ("feature.css", ".ordinary :is(th, td) { box-sizing: border-box; }"),
            ("feature.css", ":root { --ui-table-row-height:36px; }"),
            ("feature.html", '<style>.ordinary td { vertical-align: middle; }</style>'),
            ("feature.js", '<td style="padding:2px 10px">value</td>'),
            ("feature.js", "cell.style.padding = '2px 10px';"),
            ("feature.py", '<style>.ordinary td {{ height:36px; }}</style>'),
        )
        for path, source in samples:
            with self.subTest(path=path, source=source):
                self.assertTrue(_table_geometry_violations(path, source))
        self.assertFalse(_table_geometry_violations("feature.css", ".ordinary td { width: 120px; white-space: nowrap; }"))
        self.assertFalse(_table_geometry_violations("web/static/css/common.css", ".input-table td { padding: 0 5px; }"))


    def test_public_action_group_spacing_has_distinct_roles(self):
        sizing = (CSS / "ui-sizing.css").read_text(encoding="utf-8")
        for name, value in (("xs", 4), ("sm", 8), ("md", 12), ("lg", 16)):
            self.assertRegex(sizing, rf"--ui-spacing-{name}:\s*{value}px;")
        self.assertRegex(sizing, r"--ui-button-group-gap:\s*var\(--ui-spacing-xs\);")
        foundations = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        for role, gap in (("ui-action-group", r"var\(--ui-button-group-gap\)"),
                          ("ui-table-actions", r"var\(--ui-button-group-gap\)"), ("ui-segmented", "0")):
            self.assertRegex(foundations, rf"\.{role}\s*\{{[^}}]*\bgap:\s*{gap};")
        self.assertNotRegex((CSS / "common-page.css").read_text(encoding="utf-8"),
                            r"\.suite-browser-actions\s*\{[^}]*\bgap:")
        self.assertNotIn("--device-action-gap", (CSS / "other-workspaces.css").read_text(encoding="utf-8"))

    def test_table_alignment_converges_to_left_baseline(self):
        foundations = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
        common = (CSS / "common.css").read_text(encoding="utf-8")
        other_ws = (CSS / "other-workspaces.css").read_text(encoding="utf-8")
        users_html = (ROOT / "web/shell/pages/users.html").read_text(encoding="utf-8")
        self.assertRegex(
            foundations,
            r":is\([\s\S]*?table\.ui-table[\s\S]*?table\.users-table[\s\S]*?table:has\(> thead\)[\s\S]*?\)\s+:is\(th,\s*td\)\s*\{\s*text-align:\s*left;\s*\}",
        )
        self.assertRegex(
            foundations,
            r":is\(th,\s*td,\s*span\)\.ui-col-num\s*\{[^}]*\btext-align:\s*right;[^}]*\bfont-variant-numeric:\s*tabular-nums;",
        )
        self.assertRegex(
            foundations,
            r":is\(th,\s*td\)\.ui-col-actions\s*\{[^}]*\bwidth:\s*1%;[^}]*\bwhite-space:\s*nowrap;",
        )
        self.assertRegex(foundations, r"\.ui-table-actions\s*\{[^}]*\bjustify-content:\s*flex-start;")
        self.assertIn(".ui-table-actions--quiet > button.btn-primary", foundations)
        self.assertRegex(common, r"\.list-table\s+:is\(th,\s*td\)\s*\{[^}]*\btext-align:\s*left;")
        self.assertRegex(users_html, r'<table\s+class="[^"]*\busers-table\b[^"]*\bui-table\b')
        self.assertNotRegex(
            other_ws,
            r"--suite-table-cols:[^;]*minmax\(var\(--suite-action-width\),\s*[0-9.]+fr\)",
            "--suite-table-cols must keep action track fixed instead of elastic fr",
        )

        # All data-table action cells must use left-aligned .ui-table-actions without --end.
        js_roots = [ROOT / "web/static/js", *(ROOT / "features").glob("*/ui")]
        for root in js_roots:
            for js_file in sorted(root.rglob("*.js")):
                rel = js_file.relative_to(ROOT).as_posix()
                for line_no, line in enumerate(js_file.read_text(encoding="utf-8").splitlines(), start=1):
                    if "ui-table-actions--end" in line and "worker-actions" not in line:
                        self.fail(f"Unexpected table ui-table-actions--end in {rel}:{line_no}")

        # No CSS rule on table th/td may override alignment to center/right outside structural exceptions.
        allowed_selectors = ("inventory-select-cell", "critical-matrix-", "modal-empty-cell", "table-placeholder", "ui-col-num")
        css_files = [*sorted(CSS.glob("*.css")), *sorted((ROOT / "features").glob("*/ui/*.css"))]
        for css_file in css_files:
            rel = css_file.relative_to(ROOT).as_posix()
            for _, selector, body, line in _css_leaf_rules(css_file.read_text(encoding="utf-8")):
                if any(token in selector for token in allowed_selectors):
                    continue
                if not re.search(r"(?:^|[\s,(>~+])(?:th|td)(?:$|[\s,):.\[#])|suite-file-table-head", selector):
                    continue
                self.assertNotRegex(
                    body,
                    r"\btext-align\s*:\s*(?:center|right)\b",
                    f"Non-left table alignment override in {rel}:{line} ({selector})",
                )

    def test_global_ui_audit_consistency_guards(self):
        controls = (CSS / "form-controls.css").read_text(encoding="utf-8")
        compact_inset_rule = re.search(
            r"([^{}]+)\{[^}]*--ui-field-leading-inset:\s*var\(--ui-field-inset-compact\);[^}]*\}",
            controls,
        )
        self.assertIsNotNone(compact_inset_rule, "Compact field leading inset rule missing")
        for input_type in ("[type=date]", "[type=time]", "[type=datetime-local]"):
            self.assertIn(input_type, compact_inset_rule[1])

        multi_select = (CSS / "multi-select-filter.css").read_text(encoding="utf-8")
        self.assertRegex(
            multi_select,
            r"button\.ui-multi-select-trigger\s*\{[^}]*padding-inline-start:\s*var\(--ui-select-leading-inset\);",
        )

        workbench = (CSS / "gms-update-workbench.css").read_text(encoding="utf-8")
        self.assertNotRegex(
            workbench,
            r"\.mainline-toolbar\s+:is\(\.filters,\.tabs\)\s+button[^{]*\{[^}]*padding-inline:\s*var\(--ui-spacing-sm\)",
        )
        self.assertRegex(
            workbench,
            r"\.mainline-toolbar\s+:is\(\.filters,\.tabs\)\s+button[^{]*\{[^}]*padding-inline:\s*var\(--ui-button-inset-compact\)",
        )

        # Every multi-button action-column width calc() referencing N * --ui-action-width-* must use
        # --ui-button-group-gap for inter-button gaps, never hardcoding --ui-spacing-xs or --ui-spacing-sm.
        for css_file in sorted(CSS.glob("*.css")):
            rel = css_file.relative_to(ROOT).as_posix()
            for line_no, line in enumerate(css_file.read_text(encoding="utf-8").splitlines(), start=1):
                if re.search(r"\d+\s*\*\s*var\(--ui-action-width-", line) and "calc(" in line:
                    self.assertNotRegex(
                        line,
                        r"var\(--ui-spacing-(?:xs|sm)\)",
                        f"Action-column width calc() must use --ui-button-group-gap in {rel}:{line_no}",
                    )


if __name__ == "__main__":
    unittest.main()
