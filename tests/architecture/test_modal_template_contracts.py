"""Source contracts for the entire shell dialog catalog."""
import re
from pathlib import Path

from tests.contract.snapshot_tools import read_shell_fragment, read_shell_template


ROOT = Path(__file__).resolve().parents[2]
DIALOGS = ROOT / "web/shell/dialogs"


def test_all_shell_dialogs_share_frame_and_header_glyph():
    templates = sorted(DIALOGS.glob("*.html"))
    assert len(templates) >= 38
    assert not (DIALOGS / 'config.html').exists()
    assert not (DIALOGS / 'gms-assistant-config.html').exists()
    for file in templates:
        markup = read_shell_fragment("dialogs/" + file.name)
        count = len(re.findall(r'class="[^"]*\bmodal-content\b[^"]*\btech-dialog\b', markup))
        assert count > 0, file.name
        assert markup.count('class="tech-frame"') == count, file.name
        assert markup.count('class="tech-header-rule"') == count, file.name
        assert markup.count('class="tech-title-glyph"') == count, file.name


def test_all_icon_symbols_exist():
    symbols = set(re.findall(r'<symbol\s+id="([^"]+)"', (ROOT / "web/static/icons/ui.svg").read_text(encoding="utf-8")))
    assert "wifi" in symbols
    for file in sorted(DIALOGS.glob("*.html")):
        used = set(re.findall(r'<use\s+href="/static/icons/ui\.svg#([^"]+)"', file.read_text(encoding="utf-8")))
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
                        for branch in selector.strip().split(","):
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
    for suffix in (".modal-content", ".modal-header", ".modal-close", ".route-check-corner", ".route-check-actions"):
        assert "#route-check-dialog " + suffix not in layout
        assert "#route-check-dialog " + suffix not in cases
    assert "#review-login-modal .modal-content" not in review
    assert 'class="modal-content modal-xs tech-dialog"' in support
    assert 'class="modal-body modal-stack"' in support
    assert 'form="review-login-form"' in support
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
    assert "modal-empty-state" in source
    # Dynamic column proportions are computed from the actual returned columns.
    assert re.findall(r'\bstyle="([^"]*)"', source) == [
        "width: ${weight / totalWeight * 100}%;"
    ]


def test_tailscale_layout_has_one_owner():
    for filename in ("modal-tech.css", "modal-tech-dialogs.css"):
        source = (ROOT / "web/static/css" / filename).read_text(encoding="utf-8")
        assert "#tailscale-info-modal" not in source, filename
    cases = (ROOT / "web/static/css/modal-tech-cases.css").read_text(encoding="utf-8")
    assert "grid-template-columns: 28px 112px minmax(0,1fr) 68px" in cases


def test_modal_form_and_minimized_dock_have_shared_css_owner():
    common = (ROOT / "web/static/css/common-components.css").read_text(encoding="utf-8")
    base = (ROOT / "web/static/css/modal.css").read_text(encoding="utf-8")
    shell = read_shell_template()
    for selector in (".modal-form-row", ".modal-minimized-dock", ".modal-info-text",
                     ".modal-hint-text", ".modal-fieldset"):
        assert selector + " {" in base, selector
        assert selector + " {" not in common, selector
    assert re.search(
        r"\.modal-minimized-chip > \.btn-xxs\s*\{\s*width: var\(--ui-action-width-short\);"
        r"\s*min-width: var\(--ui-action-width-short\);", base
    )
    assert shell.count('class="modal-minimized-chip"') == 5
    assert shell.count('class="modal-minimized-title"') == 5
    assert 'class="dcfg-minimized"' not in shell
