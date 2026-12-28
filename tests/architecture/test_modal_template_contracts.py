"""Source contracts for the entire shell dialog catalog."""
import re
from html.parser import HTMLParser
from pathlib import Path

from tests.contract.snapshot_tools import read_shell_fragment, read_shell_template


ROOT = Path(__file__).resolve().parents[2]
DIALOGS = ROOT / "web/shell/dialogs"


def test_all_shell_dialogs_share_frame_and_header_glyph():
    templates = sorted(DIALOGS.glob("*.html"))
    total = 0
    assert not (DIALOGS / 'config.html').exists()
    assert not (DIALOGS / 'gms-assistant-config.html').exists()
    for file in templates:
        markup = read_shell_fragment("dialogs/" + file.name)
        count = len(re.findall(r'class="[^"]*\bmodal-content\b[^"]*\btech-dialog\b', markup))
        assert count > 0, file.name
        total += count
        assert markup.count('class="tech-frame"') == count, file.name
        assert markup.count('class="tech-header-rule"') == count, file.name
        assert markup.count('class="tech-title-glyph"') == count, file.name
    assert total >= 38


def test_all_icon_symbols_exist():
    symbols = set(re.findall(r'<symbol\s+id="([^"]+)"', (ROOT / "web/static/icons/ui.svg").read_text(encoding="utf-8")))
    assert "wifi" in symbols
    for file in sorted(DIALOGS.glob("*.html")):
        used = set(re.findall(r'<use\s+href="/static/icons/ui\.svg#([^"]+)"', read_shell_fragment("dialogs/" + file.name)))
        assert used <= symbols, (file.name, used - symbols)


def test_dynamic_route_and_inspection_do_not_retain_duplicate_chrome():
    control = (DIALOGS / "ui-control.html").read_text(encoding="utf-8")
    route = (ROOT / "web/static/js/pages/vpn-control.js").read_text(encoding="utf-8")
    route = route[route.index("async function checkRouting("):]
    assert 'class="ui-control-workspace"' in control
    assert 'min-height: 400px' not in control
    assert '🎯' not in control
    assert '</span></div></span>' not in control
    assert route.count("window.DialogFrameMarkup.headerRule") == 1
    assert 'class="route-check-corner' not in route
    assert 'class="route-check-rule"' not in route
    assert 'class="route-check-ticks"' not in route
    assert 'ui.svg#wifi' in route


def test_radar_footer_is_outside_form_scroll_area_and_actions_are_right_aligned():
    markup = (DIALOGS / "update-radar-settings.html").read_text(encoding="utf-8")
    radar_css = (ROOT / "web/static/css/update-radar-settings.css").read_text(encoding="utf-8")
    cases_css = (ROOT / "web/static/css/modal-tech-cases.css").read_text(encoding="utf-8")
    common_css = (ROOT / "web/static/css/modal-tech-dialogs.css").read_text(encoding="utf-8")
    assert 'form="radar-settings-form"' in markup
    assert markup.index('</form>') < markup.index('class="modal-buttons tech-dialog-actions radar-settings-actions"')
    assert 'height:430px' not in radar_css
    assert 'position:sticky' not in radar_css
    assert 'justify-content: flex-start; margin-top: 0;' not in cases_css
    assert 'justify-content: flex-end;' in common_css


def test_other_long_dialogs_keep_footer_outside_scroll_content():
    for name in ("sidebar-visibility.html", "wifi.html", "file-browser.html"):
        source = (DIALOGS / name).read_text(encoding="utf-8")
        assert 'class="modal-buttons tech-dialog-actions"' in source or 'class="modal-buttons tech-dialog-actions sidebar-settings-footer"' in source
    sidebar = (DIALOGS / "sidebar-visibility.html").read_text(encoding="utf-8")
    assert sidebar.index('id="sidebar-settings-panel-guide"') < sidebar.index('class="modal-buttons tech-dialog-actions sidebar-settings-footer"')
    file_browser = (DIALOGS / "file-browser.html").read_text(encoding="utf-8")
    assert 'justify-content: space-between;' not in file_browser
    assert file_browser.index('class="file-browser-nav-actions"') < file_browser.index('class="modal-buttons tech-dialog-actions"')
    wifi = (DIALOGS / "wifi.html").read_text(encoding="utf-8")
    assert 'form="wifi-form"' in wifi
    assert wifi.index('</form>') < wifi.index('class="modal-buttons tech-dialog-actions"')


def test_dialog_size_tiers_have_single_shared_owner():
    css = (ROOT / "web/static/css/modal.css").read_text(encoding="utf-8")
    for tier, width in (("xs", 420), ("s", 500), ("m", 620), ("l", 760), ("xl", 1100), ("workspace", 1500)):
        rule = re.search(r"\.modal-content\.modal-" + tier + r"[^\{]*\{([^}]+)\}", css)
        assert rule and f"--modal-tier-width: {width}px" in rule.group(1), tier
    assert ".modal-content.modal-m.modal-pin" not in css
    assert ".modal-content.modal-xl.modal-pin" not in css
    for file in sorted(DIALOGS.glob("*.html")):
        markup = file.read_text(encoding="utf-8")
        for classes in re.findall(r'class="([^"]*\bmodal-content\b[^"]*)"', markup):
            tiers = set(classes.split()) & {"modal-xs", "modal-s", "modal-m", "modal-l", "modal-xl", "modal-workspace"}
            assert len(tiers) == 1, (file.name, classes)


def _selector_branches(selector):
    """Keep nested :is(), :where() and attribute selectors intact."""
    depth = start = 0
    for index, char in enumerate(selector):
        if char in "([":
            depth += 1
        elif char in ")]":
            depth -= 1
        elif char == "," and not depth:
            yield selector[start:index].strip()
            start = index + 1
    yield selector[start:].strip()


def test_modal_selector_branches_preserve_descendants():
    field = ":where(.modal-content,.tech-dialog) :is(input,select)"
    assert list(_selector_branches(field + ", .modal-content")) == [field, ".modal-content"]


def test_no_feature_owned_modal_geometry_or_inline_dimensions():
    """Outer size belongs to modal.css; fields and internal panels are independent."""
    roots = (ROOT / "web", ROOT / "features")
    frame_classes = re.compile(
        r"(?:^|[\s.#])(?:modal-content|modal-embedded-frame|auth-panel|daily-brief-modal|"
        r"agent-access-modal-content|device-routing-modal-content|report-copy-modal-content)(?![\w-])"
    )
    geometry = re.compile(r"(?:^|;)\s*(?:min-|max-)?(?:width|height)\s*:")
    failures = []
    for root in roots:
        for file in root.rglob("*"):
            if file.suffix not in {".css", ".html", ".js", ".py"} or any(
                part in {"vendor", "tests", "__pycache__"} for part in file.relative_to(root).parts
            ):
                continue
            if file == ROOT / "web/static/css/modal.css":
                continue
            source = file.read_text(encoding="utf-8")
            if file.suffix in {".css", ".html"}:
                blocks = [source] if file.suffix == ".css" else re.findall(
                    r"<style\b[^>]*>(.*?)</style>", source, re.S | re.I
                )
                for block in blocks:
                    block = re.sub(r"/\*.*?\*/", "", block, flags=re.S)
                    for selector, body in re.findall(r"([^{}]+)\{([^{}]+)\}", block):
                        if not geometry.search(body):
                            continue
                        for branch in _selector_branches(selector):
                            # Only the final compound selector may own frame geometry.
                            tail = re.split(r"\s+|[>+~]", branch.strip())[-1]
                            if frame_classes.search(tail) and not re.search(r"::(?:before|after)\b", tail):
                                # A zero minimum width is a containment invariant, not a size tier.
                                sizes = re.findall(r"(?:^|;)\s*((?:min-|max-)?(?:width|height)\s*:[^;]+)", body)
                                if any(not re.fullmatch(r"min-(?:width|height)\s*:\s*0(?:px)?\s*", v) for v in sizes):
                                    failures.append(f"{file.relative_to(ROOT)}: {branch.strip()}")
            if file.suffix in {".html", ".js", ".py"}:
                for tag in re.findall(r"<(?:div|form|section|iframe)\b[^>]*>", source, re.I):
                    cls = re.search(r'class="([^"]*)"', tag)
                    style = re.search(r'style="([^"]*)"', tag)
                    if cls and style and frame_classes.search(cls.group(1)) and geometry.search(style.group(1)):
                        failures.append(f"{file.relative_to(ROOT)}: inline frame size {cls.group(1)}")
    assert not failures, "\n".join(failures)


def test_generated_modal_markup_declares_a_shared_tier():
    tiers = {"modal-xs", "modal-s", "modal-m", "modal-l", "modal-xl", "modal-workspace"}
    failures = []
    count = 0
    for root in (ROOT / "web", ROOT / "features"):
        for file in root.rglob("*"):
            if file.suffix not in {".html", ".js", ".py"} or any(
                part in {"vendor", "tests", "__pycache__"} for part in file.relative_to(root).parts
            ):
                continue
            source = file.read_text(encoding="utf-8")
            for match in re.finditer(r'<(?:div|form|section|iframe)\b[^>]*\bclass="([^"]*)"', source):
                classes = match.group(1).split()
                if "modal-content" not in classes and "modal-embedded-frame" not in classes:
                    continue
                if file.name == "single-issue.js" and "statisticsOnly" in match.group(1):
                    assert "statisticsOnly ? 'modal-xl' : 'modal-workspace modal-fill'" in match.group(1)
                    count += 1
                    continue
                count += 1
                if len(set(classes) & tiers) != 1:
                    failures.append(f"{file.relative_to(ROOT)}: {match.group(1)}")
    assert count >= 70, count
    assert not failures, "\n".join(failures)


def test_screenshot_dialog_layout_contracts():
    redmine = (ROOT / "features/redmine/ui/page.html").read_text(encoding="utf-8")
    gerrit = (ROOT / "features/gerrit/ui/page.html").read_text(encoding="utf-8")
    cluster = (ROOT / "features/cluster/ui/page.html").read_text(encoding="utf-8")
    radar = (DIALOGS / "update-radar-settings.html").read_text(encoding="utf-8")
    radar_js = (ROOT / "web/static/js/update-radar-settings.js").read_text(encoding="utf-8")
    confirm = (DIALOGS / "confirm.html").read_text(encoding="utf-8")
    assert "modal-m tech-dialog tech-dialog--redmine-trend-range" in redmine
    assert "modal-m tech-dialog tech-dialog--redmine-project" in redmine
    assert "modal-s tech-dialog tech-dialog--redmine-reset" in redmine
    assert 'class="tech-form-help tech-grid-full"' in redmine
    assert "tech-danger-message" in redmine and "tech-danger-message" in confirm
    assert 'id="resetConfirm"' in redmine and 'data-click="confirmReset"' in redmine
    assert "tech-form-grid--six" in gerrit
    assert gerrit.count("tech-grid-third") == 3
    assert 'class="onboarding-grid tech-field-card tech-field-stack"' not in cluster
    assert 'id="radar-all-tasks-label"' in radar
    assert "全部监听（6项）" not in radar
    assert "field('all-tasks-label').textContent" in radar_js


def test_shared_device_routing_and_long_field_layouts():
    adb = (DIALOGS / "adb-proxy.html").read_text(encoding="utf-8")
    usb = (DIALOGS / "usbip-attach.html").read_text(encoding="utf-8")
    for markup in (adb, usb):
        assert "modal-l device-routing-modal-content" in markup
        assert 'multiple size="8"' in markup
        assert 'class="device-routing-fields"' in markup
        assert "device-routing-inventory" in markup
        assert "device-routing-current" in markup
        assert "device-routing-modal-buttons" in markup
    assert 'class="device-routing-fields adb-proxy-host-grid"' in adb
    assert 'data-click="submitAdbProxyConnect"' in adb
    assert 'data-click="submitUsbipAttach"' in usb
    local = (DIALOGS / "add-local-suite.html").read_text(encoding="utf-8")
    assert '<div class="input-with-btn"><input type="text" id="local-suite-path-input"' in local
    assert "modal-xl report-copy-modal-content" in (DIALOGS / "report-copy.html").read_text(encoding="utf-8")
    wifi = (DIALOGS / "wifi.html").read_text(encoding="utf-8")
    assert 'type="password" id="wifi-password"' in wifi
    assert 'aria-controls="wifi-password"' in wifi


def test_workspace_window_controls_share_geometry_and_restore_hooks():
    for filename, hook in (
        ("test-results.html", "minimizeTestResultsModal"),
        ("device-config.html", "minimizeDeviceConfigExplorer"),
        ("ui-control.html", "minimizeUiControl"),
        ("kb-upload.html", "kbMinimizeUpload"),
        ("report-diagnosis.html", "minimizeReportDiagnosisWorkbench"),
    ):
        source = (DIALOGS / filename).read_text(encoding="utf-8")
        assert "modal-window-header-actions" in source
        assert "modal-window-minimize-glyph" in source
        assert f'data-click="{hook}"' in source
    shell = read_shell_template()
    assert 'class="modal-minimized-dock"' in shell
    assert 'data-click="restoreUiControl"' in shell
    assert 'data-click="kbRestoreUpload"' in shell
    for modal_id in ("test-results-modal", "device-config-modal", "ui-control-modal",
                     "kb-upload-modal", "report-diagnosis-modal"):
        assert shell.count(f'data-modal-for="{modal_id}"') == 1
    for filename, modal_id in (
        ("shell-device-config-viewer.js", "device-config-modal"),
        ("shell-device-uiaction.js", "ui-control-modal"),
    ):
        controller = (ROOT / "web/static/js/shell" / filename).read_text(encoding="utf-8")
        for operation in ("minimize", "restore", "close", "onClose"):
            assert f"ModalManager.{operation}('{modal_id}'" in controller
        assert modal_id.replace("-modal", "-minimized") not in controller
        assert "uiControlMinimizing" not in controller
        assert "setUiControlDock" not in controller
    diagnosis = (DIALOGS / "report-diagnosis.html").read_text(encoding="utf-8")
    assert diagnosis.count('data-click="minimizeReportDiagnosisWorkbench"') == 1
    assert diagnosis.count('data-click="closeReportDiagnosisWorkbench"') == 1
    assert "report-diagnosis-actions" not in diagnosis


def test_async_dialogs_declare_stable_height_before_open():
    css = (ROOT / "web/static/css/modal.css").read_text(encoding="utf-8")
    assert "--modal-pin-height: 420px" in css
    assert "--modal-pin-height: 600px" in css
    for filename in ("adb-proxy.html", "usbip-attach.html", "report-copy.html",
                     "device-group.html", "extract-suite.html", "kb-upload.html"):
        source = (DIALOGS / filename).read_text(encoding="utf-8")
        assert re.search(r'class="[^"]*\bmodal-content\b[^"]*\bmodal-pin\b', source), filename
    source = (DIALOGS / "agent-enrollment.html").read_text(encoding="utf-8")
    for classes in re.findall(r'class="([^"]*\bmodal-content\b[^"]*)"', source):
        assert "modal-pin" in classes.split(), classes
    for filename in ("confirm.html", "mainline-sync.html", "wifi.html"):
        source = (DIALOGS / filename).read_text(encoding="utf-8")
        assert not re.search(r'class="[^"]*\bmodal-content\b[^"]*\bmodal-pin\b', source), filename


def test_feature_dialogs_reuse_shared_chrome_and_content_recipes():
    """Business layout can vary, but feature CSS must not redefine the shared frame."""
    devices = (ROOT / "features/devices/ui/page.css").read_text(encoding="utf-8")
    cluster = (ROOT / "features/cluster/ui/page.html").read_text(encoding="utf-8")
    redmine = (ROOT / "features/redmine/ui/page.css").read_text(encoding="utf-8")
    gerrit = (ROOT / "features/gerrit/ui/page.html").read_text(encoding="utf-8")
    agent = (ROOT / "web/static/css/agent-access.css").read_text(encoding="utf-8")
    shared = (ROOT / "web/static/css/modal-tech-dialogs.css").read_text(encoding="utf-8")
    cases = (ROOT / "web/static/css/modal-tech-cases.css").read_text(encoding="utf-8")
    for source in (devices, cluster):
        assert not re.search(r"\.modal-backdrop\s*\{", source)
    for source in (redmine, gerrit):
        assert not re.search(r"(?m)^\s*\.modal-body\s*\{", source)
        assert not re.search(r"(?m)^\s*\.modal-close\s*\{", source)
    assert ".agent-access-modal-content > .modal-header" not in agent
    assert ".agent-access-modal-content > .agent-access-form-actions" not in agent
    assert ".tech-dialog .tech-danger-message" in shared
    assert ".tech-dialog .tech-danger-message" not in cases
    assert ".modal-window-header-actions > button" in shared
    assert ".modal-window-header-actions > button" not in cases


def test_route_probe_and_review_login_reuse_shared_modal_ui():
    layout = (ROOT / "web/static/css/common-layout.css").read_text(encoding="utf-8")
    cases = (ROOT / "web/static/css/modal-tech-cases.css").read_text(encoding="utf-8")
    review = (ROOT / "web/static/css/device-deployment-review.css").read_text(encoding="utf-8")
    support = (ROOT / "features/devices/support.py").read_text(encoding="utf-8")
    review_login_panel = (ROOT / "features/devices/ui/review-login-panel.html").read_text(encoding="utf-8")
    for suffix in (".modal-content", ".modal-header", ".modal-close", ".route-check-corner", ".route-check-actions"):
        assert "#route-check-dialog " + suffix not in layout
        assert "#route-check-dialog " + suffix not in cases
    assert "#review-login-modal .modal-content" not in review
    assert 'class="modal-content modal-xs tech-dialog tech-dialog--review-login"' in review_login_panel
    assert 'class="modal-body modal-stack"' in review_login_panel
    assert 'form="review-login-form"' in review_login_panel
    assert support.index("/static/js/modal-lifecycle.js") < support.index("/static/js/modal.js")


def test_migrated_dialogs_have_no_static_inline_ui():
    # Runtime visibility, stack priority and initial progress values are state,
    # not component presentation. All remaining styling uses shared classes.
    for path in sorted(DIALOGS.glob("*.html")):
        name = path.name
        source = path.read_text(encoding="utf-8")
        for style in re.findall(r'\bstyle="([^"]*)"', source):
            for declaration in style.split(";"):
                if declaration.strip():
                    prop, value = (part.strip() for part in declaration.split(":", 1))
                    assert (
                        (prop == "display" and value == "none")
                        or (prop == "z-index" and value.isdecimal())
                        or (name == "install-guide.html" and prop == "width" and value == "0%")
                    ), (name, declaration)
    controller = (ROOT / "web/static/js/modal.js").read_text(encoding="utf-8")
    assert "modal-analysis-error" in controller
    assert "style.cssText" not in controller


def test_dynamic_result_table_has_shared_presentation():
    source = (ROOT / "web/static/js/pages/test-suite-browser-reports.js").read_text(encoding="utf-8")
    assert "style.cssText" not in source
    assert "status.style.color" not in source
    assert "test-results-row" in source
    assert "ui-empty-state" in source
    # Dynamic column proportions are computed from the actual returned columns.
    assert re.findall(r'\bstyle="([^"]*)"', source) == [
        "width: ${weight / totalWeight * 100}%;"
    ]


def test_tailscale_layout_has_one_owner():
    for filename in ("modal-tech.css", "modal-tech-dialogs.css"):
        source = (ROOT / "web/static/css" / filename).read_text(encoding="utf-8")
        assert "#tailscale-info-modal" not in source, filename
    cases = (ROOT / "web/static/css/modal-tech-cases.css").read_text(encoding="utf-8")
    assert "grid-template-columns: 28px 112px minmax(0,1fr) var(--ui-action-width-icon)" in cases


def test_modal_form_and_minimized_dock_have_shared_css_owner():
    common = (ROOT / "web/static/css/common-components.css").read_text(encoding="utf-8")
    base = (ROOT / "web/static/css/modal.css").read_text(encoding="utf-8")
    shell = read_shell_template()
    for selector in (".modal-form-row", ".modal-minimized-dock", ".modal-info-text",
                     ".modal-hint-text", ".modal-fieldset"):
        assert selector + " {" in base, selector
        assert selector + " {" not in common, selector
    assert ".modal-minimized-chip > .btn-xxs {" not in base
    assert ".modal-minimized-chip > .btn-primary {" not in base
    assert "width: 100px" not in base.split(".modal-minimized-chip {", 1)[1].split(".modal-minimized-title {", 1)[0]
    dock = shell.split('class="modal-minimized-dock"', 1)[1].split('id="toast"', 1)[0]
    assert len(re.findall(r'<button\b[^>]*data-busy-size="short"[^>]*>关闭</button>', dock)) == 5
    assert len(re.findall(r'<button\b[^>]*data-busy-size="(?:icon|long)"', dock)) == 5
    assert shell.count('class="modal-minimized-chip"') == 5
    assert shell.count('class="modal-minimized-title"') == 5
    assert 'class="dcfg-minimized"' not in shell


def test_modal_footer_does_not_reset_shared_button_minimum_width():
    css = (ROOT / "web/static/css/modal.css").read_text(encoding="utf-8")
    for role in ("modal-buttons", "modal-footer", "modal-actions", "tech-dialog-footer", "agent-access-form-actions"):
        assert f".{role} > *" not in css
        assert f".{role} > :not(button)" in css
    for name in ("common.css", "auth-dialog.css"):
        assert not re.search(r"\.auth-submit\s*\{", (ROOT / "web/static/css" / name).read_text(encoding="utf-8"))
    agent = (ROOT / "web/static/css/agent-access.css").read_text(encoding="utf-8")
    assert not re.search(r"(?m)^\.agent-access-form-actions\s*\{", agent)


def test_footer_decoration_geometry_has_one_owner():
    layout = (ROOT / "web/static/css/modal.css").read_text(encoding="utf-8")
    visual = (ROOT / "web/static/css/modal-tech-dialogs.css").read_text(encoding="utf-8")
    for body in re.findall(r"\.tech-dialog \.tech-footer-decoration\s*\{([^}]+)\}", visual):
        assert not re.search(r"(?:^|;)\s*(?:flex|order|(?:min-|max-)?width|height|margin-inline-end|align-self)\s*:", body)
    assert re.search(r"\.tech-dialog \.tech-footer-decoration\s*\{[^}]*flex: 1 1 0;", layout)
    assert re.search(r"\.tech-dialog \.tech-footer-decoration\s*\{[^}]*order: 1;", layout)


def test_literal_modal_footer_markup_has_no_inline_geometry_or_chrome():
    # Include JS and Python-generated markup as well as static templates.
    # Visibility is lifecycle-owned and is intentionally not a geometry rule.
    roles = re.compile(r"\b(?:modal-buttons|modal-footer|modal-actions|tech-dialog-footer|tech-dialog-actions|agent-access-form-actions)\b")
    style = re.compile(r"""\bstyle\s*=\s*(["'])(.*?)\1""", re.I | re.S)
    classes = re.compile(r"""\bclass\s*=\s*(["'])(.*?)\1""", re.I | re.S)
    geometry = re.compile(r"(?:^|;)\s*(?:(?:min-|max-)?(?:width|height)|padding(?:-[\w-]+)?|margin(?:-[\w-]+)?|gap|justify-content|align-items|flex(?:-[\w-]+)?|background(?:-[\w-]+)?|border(?:-[\w-]+)?|color|box-shadow)\s*:", re.I)
    failures = []
    for root in ("web/shell", "web/templates", "web/static/js", "features", "bootstrap", "foundation"):
        for path in (ROOT / root).rglob("*"):
            if path.suffix not in {".html", ".js", ".py"} or not path.is_file():
                continue
            if {"tests", "test", "vendor", "node_modules", "__pycache__"} & set(path.parts):
                continue
            source = path.read_text(encoding="utf-8")
            for tag in re.finditer(r"<(?:div|footer|section)\b[^<>]*>", source, re.I):
                attrs = tag.group()
                role = classes.search(attrs)
                inline = style.search(attrs)
                if role and roles.search(role[2]) and inline and geometry.search(inline[2]):
                    failures.append((str(path.relative_to(ROOT)), source.count("\n", 0, tag.start()) + 1, inline[2]))
    assert not failures, failures


def test_shared_modal_footer_reserves_corner_clearance_and_body_has_no_double_gap():
    css = (ROOT / "web/static/css/modal.css").read_text(encoding="utf-8")
    auth = (ROOT / "web/static/css/auth-dialog.css").read_text(encoding="utf-8")
    shell = read_shell_template()
    skin = (ROOT / "web/static/css/modal-tech-dialogs.css").read_text(encoding="utf-8")
    assert "padding: var(--ui-spacing-lg) var(--ui-spacing-lg) var(--ui-spacing-md);" in css
    assert "padding: var(--ui-spacing-md) max(var(--ui-spacing-lg), calc(var(--tech-corner-cut, 0px) + var(--ui-spacing-xs)));" in css
    assert 'class="modal-body modal-stack tech-aligned-fields auth-body"' in shell
    assert "margin: 0 0 12px;" not in auth
    assert ".tech-dialog .tech-field-card:last-child," in skin
    assert ".tech-dialog .modal-stack.tech-aligned-fields > .tech-field-card { margin-bottom: 0; }" in skin


def test_auth_and_route_fields_share_aligned_card_template():
    shell = read_shell_template()
    auth = (ROOT / "web/static/css/auth-dialog.css").read_text(encoding="utf-8")
    shared = (ROOT / "web/static/css/modal-tech-dialogs.css").read_text(encoding="utf-8")
    route = (ROOT / "web/static/js/pages/vpn-control.js").read_text(encoding="utf-8")
    cases = (ROOT / "web/static/css/modal-tech-cases.css").read_text(encoding="utf-8")
    assert shell.count("auth-field tech-field-card tech-structured-row") == 2
    assert "auth-bootstrap-field tech-field-card tech-structured-row" in shell
    assert "--auth-label-width" not in auth
    assert "--auth-field-indent" not in auth
    assert ".tech-aligned-fields > .tech-field-card > .tech-form-help { grid-column: 3; }" in shared
    route = route[route.index("async function checkRouting("):]
    assert route.count('class="tech-field-card tech-structured-row"') == 2
    assert "route-probe-row" not in cases
    assert "route-check-field-icon" not in route
    assert route.index('id="close-dialog-btn"') < route.index('id="ping-test-btn"')

def test_ordinary_field_cards_do_not_reintroduce_feature_geometry():
    cases = (ROOT / "web/static/css/modal-tech-cases.css").read_text(encoding="utf-8")
    common = (ROOT / "web/static/css/modal-tech-dialogs.css").read_text(encoding="utf-8")
    for selector in (
        "#username-detect-modal .tech-form-section--username-detect",
        ".tech-dialog--redmine-auth .modal-form-row",
        ".tech-dialog--ut-tool .tech-field-card:has(#ut-tool-filepath)",
        ".tech-dialog--add-local-suite .input-with-btn",
        ".tech-dialog--add-local-suite .tech-field-card .input-with-btn",
    ):
        assert selector not in cases
    assert ".input-with-btn:has(> input:first-child + button:last-child)" in common
    source = (ROOT / "web/static/js/pages/report-analysis.js").read_text(encoding="utf-8")
    start = source.index('modal-content modal-xs tech-dialog tech-dialog--redmine-auth')
    end = source.index("ModalManager.registerDynamic(modal);", start)
    auth = source[start:end]
    assert auth.count("modal-form-row tech-field-card tech-structured-row") == 2
    assert 'class="tech-aligned-fields" data-submit="submitRedmineAuth"' in auth
    assert '<label for="redmine-username">' in auth
    assert '<label for="redmine-password">' in auth
    assert auth.index("report-redmine-credential-note") < auth.index('class="modal-buttons tech-dialog-actions"')
    assert 'class="tech-form-section tech-form-section--ut-category tech-aligned-fields"' in (
        DIALOGS / "ut-category.html").read_text(encoding="utf-8")

def test_standalone_ordinary_fields_reuse_shared_card_layout():
    for relative, ids in (
        ("features/devices/ui/page.html", ("binding-label", "binding-note", "binding-baudrate", "binding-newline")),
        ("features/cluster/ui/page.html", ("new-worker-id", "new-worker-host", "controller-url", "suite-root", "worker-token", "worker-password")),
        ("features/automation/ui/page.html", ("test-plan-name", "test-plan-labels", "test-plan-kind", "test-plan-timezone", "test-plan-interval", "test-plan-time")),
    ):
        markup = (ROOT / relative).read_text(encoding="utf-8")
        for field_id in ids:
            assert re.search(r'class="tech-field-card tech-field-stack"[^>]*>.*?<label for="' + re.escape(field_id) + r'">', markup, re.S), field_id
    cases = (ROOT / "web/static/css/modal-tech-cases.css").read_text(encoding="utf-8")
    assert ".tech-dialog--cluster-onboarding .onboarding-grid" not in cases
    assert ".tech-dialog--serial-binding :is(.modal-body > label" not in cases
    ats = (ROOT / "features/automation/ui/page.html").read_text(encoding="utf-8")
    section = ats.split('id="workflow-pane-plan-import"', 1)[1].split('id="workflow-pane-plan-history"', 1)[0]
    assert 'class="modal-buttons tech-dialog-actions"' in section
    assert 'class="history-filter-actions"' not in section
    assert section.index('data-click="closeAtsDialog" data-busy-size="short"') < section.index('data-click="importTestPlan"')


def test_data_modal_workareas_use_shared_compact_layout():
    layout = (ROOT / "web/static/css/modal.css").read_text(encoding="utf-8")
    assert re.search(r"\.modal-body\.modal-workarea--compact\s*\{[^}]*padding-block-start:\s*0;[^}]*gap:\s*0;", layout)
    for name in ("test-results.html", "file-browser.html", "device-config.html"):
        assert "modal-body modal-workarea modal-workarea--compact" in (DIALOGS / name).read_text(encoding="utf-8")
    for name in ("weekly-report.html", "elevate.html", "wifi.html"):
        assert "modal-workarea--compact" not in (DIALOGS / name).read_text(encoding="utf-8")
    cases = (ROOT / "web/static/css/modal-tech-cases.css").read_text(encoding="utf-8")
    assert ".tech-dialog--test-results .test-results-toolbar" not in cases
    common = (ROOT / "web/static/css/common-components.css").read_text(encoding="utf-8")
    assert "#device-config-modal .dcfg-body {" not in common

def test_complex_dialog_fields_and_action_order_share_public_roles():
    cases = (ROOT / "web/static/css/modal-tech-cases.css").read_text(encoding="utf-8")
    redmine_css = (ROOT / "features/redmine/ui/page.css").read_text(encoding="utf-8")
    timeline = (ROOT / "features/redmine/ui/analysis-timeline.js").read_text(encoding="utf-8")
    single = (ROOT / "features/redmine/ui/single-issue.js").read_text(encoding="utf-8")
    brief = (ROOT / "features/redmine/ui/daily-brief.js").read_text(encoding="utf-8")
    gsi = read_shell_fragment("dialogs/burn.html").split('id="gsi-modal"', 1)[1]
    share = (DIALOGS / "firmware-share.html").read_text(encoding="utf-8")
    group = (DIALOGS / "device-group.html").read_text(encoding="utf-8")
    for selector in (
        ".tech-dialog--gsi .tech-field-card",
        ".tech-dialog--gerrit-route .form-group",
        ".tech-dialog--analysis-hint textarea",
        ".tech-dialog--device-group .tech-field-card:has(.group-picklist)",
        ".tech-dialog--firmware-share .tech-field-card:has(#firmware-share-expire-days)",
    ):
        assert selector not in cases
    assert not re.search(r"\[data-analysis-timeline-close\][^{]*\{[^}]*\border\s*:", redmine_css)
    assert "footer.insertBefore(toggle, close)" in timeline
    hint = single.split("tech-dialog--analysis-hint", 1)[1].split("registerDynamic(modal", 1)[0]
    assert "tech-field-card tech-field-stack" in hint
    assert 'class="tech-form-help">最多 4000 个字符。' in hint
    history = brief.split("tech-dialog--brief-history", 1)[1].split("showDailyBriefAnalysisModal(modal)", 1)[0]
    assert history.index(">关闭</button>") < history.index("data-daily-brief-reanalyze")
    assert 'firmware-preflight-grid tech-form-grid' in gsi
    assert 'firmware-target-list ui-readonly-list' in gsi
    assert 'firmware-recovery-card' in gsi
    assert 'id="gsi-aoa-profile"' in gsi
    assert 'modal-xl tech-dialog' in gsi
    assert share.count('class="modal-form-row tech-field-card tech-field-stack"') == 2
    assert share.index('data-click="loadFirmwareShares"') < share.index('data-click="createFirmwareShare"')
    assert 'class="modal-form-row tech-field-card tech-field-stack"' in group


def test_firmware_paired_fields_use_shared_card_and_readonly_geometry():
    firmware = read_shell_fragment("dialogs/burn.html").split('id="gsi-modal"', 1)[0]
    share = (DIALOGS / "firmware-share.html").read_text(encoding="utf-8")
    common = (ROOT / "web/static/css/common-components.css").read_text(encoding="utf-8")
    cases = (ROOT / "web/static/css/modal-tech-cases.css").read_text(encoding="utf-8")
    assert 'firmware-preflight-grid tech-form-grid' in firmware
    assert 'firmware-target-list ui-readonly-list' in firmware
    assert 'firmware-share-form-grid tech-form-grid' in share
    assert 'id="firmware-share-expire-days" class="ui-control ui-control--dense"' in share
    assert re.search(r"\.ui-readonly-list\s*\{[^}]*min-height: var\(--ui-control-height-dense\);", common)
    assert not re.search(r"\.firmware-target-list\s*\{[^}]*(?:min-height|padding|border-radius)\s*:", cases)
    assert not re.search(r"\.firmware-target-list\s*\{", common)


def test_report_reply_uses_dynamic_lifecycle_and_reader_spacing_is_shared():
    source = (ROOT / "web/static/js/pages/api-docs.js").read_text(encoding="utf-8")
    reply = source.split("function openRedmineReplyModal(", 1)[1].split("\nfunction ", 1)[0]
    assert "ModalLifecycle.nextId('redmine-reply-modal')" in reply
    assert "ModalManager.registerDynamic(modal)" in reply
    assert "document.body.appendChild(modal)" not in reply
    assert "ModalManager.open(modalId)" not in reply
    css = (ROOT / "features/redmine/ui/page.css").read_text(encoding="utf-8")
    assert not re.search(r"\.daily-brief-modal-body\s*\{[^}]*\bpadding\s*:", css)
    assert not re.search(r"\.daily-brief-modal \.modal-header\s*\{[^}]*\bpadding\s*:", css)


def test_burn_dialogs_have_one_source_and_identical_shared_regions():
    template = (DIALOGS / "burn.html").read_text(encoding="utf-8")
    assert not (DIALOGS / "firmware.html").exists()
    assert not (DIALOGS / "gsi.html").exists()
    for marker in ('class="firmware-preflight-grid tech-form-grid"',
                   'class="tech-section firmware-target-card"',
                   'class="tech-section firmware-artifact-card"',
                   'class="modal-fieldset tech-section firmware-recovery-card"',
                   'class="modal-buttons tech-dialog-actions"'):
        assert template.count(marker) == 1, marker
    rendered = read_shell_template()
    for kind in ("firmware", "gsi"):
        for suffix in ("modal", "target-devices", "aoa-enabled", "aoa-options",
                       "aoa-profile", "aoa-boot-wait", "aoa-hint"):
            assert rendered.count(f'id="{kind}-{suffix}"') == 1
    cases = (ROOT / "web/static/css/modal-tech-cases.css").read_text(encoding="utf-8")
    assert "#firmware-modal" not in cases and "#gsi-modal" not in cases


def test_window_minimization_state_has_one_shared_owner():
    shared = (ROOT / "web/static/js/modal-lifecycle.js").read_text(encoding="utf-8")
    assert "const minimizedWindows = new Map()" in shared
    for path in ("web/static/js/modal.js", "web/static/js/embedded-ui/modal-controller.js"):
        source = (ROOT / path).read_text(encoding="utf-8")
        assert "ModalLifecycle.minimizeWindow(" in source
        assert "ModalLifecycle.finishMinimizedRestore(" in source
        assert "_minimizedModals" not in source
        assert "atsCreateMinimized" not in source
        assert "atsCreateScrollTop" not in source
    ats_page = (ROOT / "features/automation/ui/page.js").read_text(encoding="utf-8")
    assert "EmbeddedModalController.minimize(" in ats_page
    assert "EmbeddedModalController.restore(" in ats_page
    assert "ModalLifecycle.minimizeWindow(" not in ats_page
    assert "ModalLifecycle.finishMinimizedRestore(" not in ats_page
    assert "ModalLifecycle.discardMinimized(" not in ats_page
    assert not re.search(r"\batsCreateMinimized\b", ats_page)
    assert not re.search(r"\batsCreateScrollTop\b", ats_page)


def test_minimize_window_open_and_restore_are_distinct():
    for path in ("web/static/js/modal.js", "web/static/js/embedded-ui/modal-controller.js"):
        source = (ROOT / path).read_text(encoding="utf-8")
        assert "ModalLifecycle.prepareWindowOpen(modalId, restore)" in source
        assert "this.open(modalId, {restore: true})" in source
    embedded = (ROOT / "web/static/js/embedded-ui/modal-controller.js").read_text(encoding="utf-8")
    assert "remove: function (modalId) {\n            var minimized = ModalLifecycle.clearMinimized(modalId)" in embedded


def test_production_minimized_window_registry_matches_existing_consumers():
    shell = read_shell_template()
    ats = (ROOT / "features/automation/ui/page.html").read_text(encoding="utf-8")
    registered = re.findall(r'data-modal-for="([^"]+)"', shell + ats)
    assert sorted(registered) == sorted([
        "test-results-modal", "device-config-modal", "ui-control-modal",
        "kb-upload-modal", "report-diagnosis-modal", "workflow-pane-create",
    ])
    for root in (ROOT / "web/static/js", ROOT / "features"):
        for path in root.rglob("*.js"):
            if "vendor" in path.parts:
                continue
            source = path.read_text(encoding="utf-8")
            assert not re.search(r"\b(?:_minimizedModals|atsCreateMinimized|atsCreateScrollTop)\b", source), path
            if "const minimizedWindows = new Map()" in source:
                assert path == ROOT / "web/static/js/modal-lifecycle.js", path


def test_fresh_minimized_window_scroll_reset_runs_after_visibility():
    for path in ("web/static/js/modal.js", "web/static/js/embedded-ui/modal-controller.js"):
        source = (ROOT / path).read_text(encoding="utf-8")
        assert source.index("modal.classList.add('show')") < source.index(
            "ModalLifecycle.prepareWindowOpen(modalId, restore)"
        ), path


class _DialogStructure(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.errors = []
        self.ids = set()
        self.actions = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if values.get("id"):
            self.ids.add(values["id"])
        if values.get("data-click"):
            self.actions.append(values["data-click"])
        if tag in {"div", "section", "form"}:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag not in {"div", "section", "form"}:
            return
        if not self.stack or self.stack[-1] != tag:
            self.errors.append((tag, self.stack[-1] if self.stack else None))
        else:
            self.stack.pop()


def test_ssh_dialog_keeps_actions_and_has_no_redundant_section_title():
    markup = (DIALOGS / "username-detect.html").read_text(encoding="utf-8")
    parsed = _DialogStructure()
    parsed.feed(markup)
    assert not parsed.errors and not parsed.stack
    assert {
        "username-detect-ip",
        "username-detect-username",
        "username-detect-password",
        "username-detect-form",
    } <= parsed.ids
    assert "submitUsernameDetect" in parsed.actions
    assert "closeUsernameDetectModal" in parsed.actions
    assert 'aria-label="SSH 连接信息"' in markup
    assert ">SSH 连接信息</h3>" not in markup


def test_diagnosis_keeps_data_binding_ids_and_new_two_panel_structure():
    markup = (DIALOGS / "report-diagnosis.html").read_text(encoding="utf-8")
    parsed = _DialogStructure()
    parsed.feed(markup)
    assert not parsed.errors and not parsed.stack
    assert {"report-diagnostic-summary", "report-diagnostic-result"} <= parsed.ids
    assert {
        "rerunReportDiagnosis",
        "copyReportDiagnosis",
        "minimizeReportDiagnosisWorkbench",
        "closeReportDiagnosisWorkbench",
    } <= set(parsed.actions)
    assert 'aria-label="诊断摘要"' in markup
    assert 'aria-label="诊断分析结果"' in markup


def test_svg_framed_and_dynamic_dialogs_both_keep_borders():
    css = (ROOT / "web/static/css/modal-tech-dialogs.css").read_text(encoding="utf-8")
    assert ".modal-content.tech-dialog:not(:has(> .tech-frame))" in css
    assert ".modal-content.tech-dialog:has(> .tech-frame)" in css
    assert "border: 1px solid var(--ui-modal-border);" in css
    assert "prefers-reduced-motion" in css


def test_route_dialogs_reuse_wifi_icon():
    wifi = (ROOT / "web/shell/dialogs/wifi.html").read_text(encoding="utf-8")
    vpn = (ROOT / "web/static/js/pages/vpn-control.js").read_text(encoding="utf-8")
    gerrit = (ROOT / "features/gerrit/ui/page.html").read_text(encoding="utf-8")
    icon = "/static/icons/ui.svg#wifi"
    assert icon in wifi
    route = vpn[vpn.index("async function checkRouting("):]
    assert icon in route
    assert 'class="tech-title-glyph"' in route
    assert '<h2 id="routeCheckModalTitle" class="modal-title">检查路由连通性</h2>' in gerrit
    assert "<h3>📡 检查路由连通性</h3>" not in gerrit
    assert icon in gerrit[gerrit.index('<div id="routeCheckModal"'):]


def test_no_duplicate_vpn_route_header_wifi_path():
    vpn = (ROOT / "web/static/js/pages/vpn-control.js").read_text(encoding="utf-8")
    route = vpn[vpn.index("async function checkRouting("):]
    header = route.split(
        '<div class="modal-body modal-stack route-check-form tech-aligned-fields">', 1
    )[0]
    assert '<use href="/static/icons/ui.svg#wifi"></use>' in header
    assert "M4.6 10.2a10 10 0 0 1 14.8 0" not in header


def test_shared_dialog_assets_use_one_cache_version_per_resource():
    from foundation.web.browser_assets import version_browser_assets

    entrypoints = (
        "web/shell/components/head.html",
        "features/redmine/ui/page.html",
        "features/redmine/ui/settings.html",
        "features/gerrit/ui/page.html",
        "features/cluster/ui/page.html",
        "features/devices/ui/page.html",
        "features/automation/ui/page.html",
        "features/gms/radar/ui/page.html",
    )
    assets = (
        "modal-tech-dialogs.css",
        "modal-tech-cases.css",
        "dialog-frame.js",
        "modal-lifecycle.js",
    )
    versions = {asset: {} for asset in assets}
    for relative in entrypoints:
        source = version_browser_assets((ROOT / relative).read_text(encoding="utf-8"))
        for asset in assets:
            matches = re.findall(
                rf"{re.escape(asset)}\?v=([A-Za-z0-9_.-]+)",
                source,
            )
            assert len(matches) == 1, (relative, asset, matches)
            versions[asset][relative] = matches[0]
    for asset, entry_versions in versions.items():
        assert len(set(entry_versions.values())) == 1, (asset, entry_versions)
