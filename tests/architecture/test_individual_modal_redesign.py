"""Contracts for the individually rebuilt Purple-Tech dialog DOM and layout."""
from __future__ import annotations

import re
from pathlib import Path

from tests.contract.snapshot_tools import read_shell_fragment


ROOT = Path(__file__).resolve().parents[2]
DIALOG_ROOT = ROOT / "web/shell/dialogs"
SOURCE_FILES = (
    "web/static/css/modal-tech-dialogs.css",
    "web/static/css/modal-tech-cases.css",
)


def test_every_shell_dialog_has_its_own_structural_variant() -> None:
    dialog_files = sorted(DIALOG_ROOT.glob("*.html"))
    assert len(dialog_files) == 37
    for path in dialog_files:
        source = read_shell_fragment("dialogs/" + path.name)
        variant = {"tailscale-info": "tailscale", "burn": "firmware"}.get(path.stem, path.stem)
        assert f"tech-dialog--{variant}" in source, path.name
        assert "tech-corner-mark--tl" in source, path.name
        assert "tech-corner-mark--br" in source, path.name
        if path.stem not in ("device-config",):
            assert "tech-title-group" in source, path.name
            assert "tech-title-glyph" in source, path.name
        assert "tech-dialog-header" in source, path.name


def test_standalone_dialogs_have_independent_variants() -> None:
    expected = {
        "features/redmine/ui/page.html": 9,
        "features/gerrit/ui/page.html": 7,
        "features/cluster/ui/page.html": 2,
        "features/devices/ui/page.html": 1,
    }
    for path, count in expected.items():
        source = (ROOT / path).read_text(encoding="utf-8")
        assert source.count("tech-dialog--") == count, path
        assert source.count("tech-corner-mark--tl") == count, path
        assert source.count("tech-corner-mark--br") == count, path


def test_tailscale_has_five_dedicated_icon_rows_with_original_callbacks() -> None:
    source = read_shell_fragment("dialogs/tailscale-info.html")
    assert source.count('class="modal-form-row tech-tailscale-row"') == 5
    assert source.count('class="tech-field-glyph"') == 5
    for hook in (
        'id="tailscale-url-display"',
        'data-click="copyTailscaleAccessUrl"',
        'data-click="copyTailscaleInstallCmd"',
        'data-click="_actOpenUrlBlank"',
        'data-click="closeTailscaleInfoModal"',
    ):
        assert hook in source
    styles = (ROOT / SOURCE_FILES[0]).read_text(encoding="utf-8")
    assert "modal-content modal-l tech-dialog tech-dialog--tailscale" in source
    assert "#tailscale-info-modal .modal-content.tech-dialog--tailscale {" not in styles
    assert "tech-frame" in styles
    assert "Desktop sizing: compact" not in styles
    assert source.count('class="tech-brand-icon"') == 4
    assert "tech-footer-trace" in source
    assert "data-modal-initial-focus" in source
    assert ".tech-tailscale-row" in (ROOT / SOURCE_FILES[1]).read_text(encoding="utf-8")
    assert 'class="tech-frame"' in source


def test_modal_styles_contain_no_background_gradients_or_visibility_owner() -> None:
    for path in SOURCE_FILES:
        styles = (ROOT / path).read_text(encoding="utf-8")
        assert not re.search(r"(?:linear|radial|conic)-gradient\s*\(", styles)
        assert ".modal.show" not in styles
        assert ".modal-backdrop[hidden]" not in styles
        assert "z-index: var(--modal-z-index" not in styles
    head = (ROOT / "web/shell/components/head.html").read_text(encoding="utf-8")
    for name in ("modal-tech.css", "modal-tech-dialogs.css", "modal-tech-cases.css"):
        assert head.count('href="/static/css/' + name + '"') == 1


def test_per_dialog_css_is_not_only_a_shared_template() -> None:
    styles = (ROOT / SOURCE_FILES[1]).read_text(encoding="utf-8")
    for name in (
        "username-detect", "firmware", "report-copy", "device-group",
        "device-config", "report-diagnosis", "redmine-reset",
        "cluster-onboarding", "serial-binding",
    ):
        assert ".tech-dialog--" + name in styles, name
    # A single-field owner editor uses the public layout instead of requiring
    # a redundant per-dialog rule merely to satisfy the legacy variant check.
    gerrit = (ROOT / "features/gerrit/ui/page.html").read_text(encoding="utf-8")
    owner = gerrit.split('id="addDepartmentOwnerModal"', 1)[1].split('id="trendStartModal"', 1)[0]
    for role in ("modal-body modal-grid", "field tech-field-card tech-field-stack",
                 "modal-actions tech-dialog-actions", 'id="addDepartmentOwnerValue"'):
        assert role in owner, role
    assert ".tech-dialog--gerrit-owner" not in styles
    controller = (ROOT / "web/static/js/modal.js").read_text(encoding="utf-8")
    assert "tech-dialog--dynamic-analysis" in controller


def test_shared_dialog_chrome_has_one_base_rule_per_selector() -> None:
    """Keep historical palette overrides out of the common component layer."""
    styles = (ROOT / SOURCE_FILES[0]).read_text(encoding="utf-8")
    selectors = (
        ".tech-dialog .tech-frame-accent",
        ".tech-dialog .tech-rule-ticks",
        ".tech-dialog .tech-title-glyph",
        ".tech-dialog .tech-intro",
        ".tech-dialog .tech-section",
        ".tech-dialog .tech-field-card",
        ".tech-dialog .tech-field-card > label:not(:has(input))",
        ".tech-dialog .tech-field-glyph",
        ".tech-dialog .tech-footer-decoration",
        ".tech-dialog .tech-header-rule",
        ":is(.modal,.modal-backdrop,.auth-gate) .modal-content.tech-dialog",
        ":is(.modal,.modal-backdrop,.auth-gate) .tech-dialog .modal-close",
        ":is(.modal,.modal-backdrop,.auth-gate) .tech-dialog > :is(.modal-header,.modal-head,.section-head)",
    )
    for selector in selectors:
        pattern = r"(?m)^" + re.escape(selector) + r"\s*\{"
        assert len(re.findall(pattern, styles)) == 1, selector
    # Ordinary action tone and hover have one shared owner, not a second
    # technical-dialog-specific cascade. The shell and embedded roots load it.
    controls = (ROOT / "web/static/css/form-controls.css").read_text(encoding="utf-8")
    for declaration in ("background: var(--primary-strong);", "background: var(--ui-primary-hover-bg);",
                        "background: var(--ui-danger-bg);", "background: var(--ui-danger-hover-bg);"):
        assert controls.count(declaration) == 1, declaration
        assert declaration not in styles, declaration
    assert "button:is(.btn-primary,.primary,[type=submit])" not in styles
    assert "button.btn-danger { background:" not in styles


def test_report_diagnosis_hero_has_one_case_rule() -> None:
    styles = (ROOT / SOURCE_FILES[1]).read_text(encoding="utf-8")
    assert len(re.findall(r"(?m)^\.tech-dialog--report-diagnosis \.dx-hero\s*\{", styles)) == 1


def test_redmine_dynamic_dialogs_share_svg_markup() -> None:
    root = ROOT / "features/redmine/ui"
    shared = (ROOT / "web/static/js/dialog-frame.js").read_text(encoding="utf-8")
    assert 'window.DialogFrameMarkup = Object.freeze' in shared
    assert shared.count('class="tech-frame"') == 1
    assert shared.count('class="tech-header-rule"') == 1
    for filename, count in (("core.js", 1), ("daily-brief.js", 2),
                            ("daily-brief-session.js", 1), ("analysis-timeline.js", 1),
                            ("single-issue.js", 2)):
        source = (root / filename).read_text(encoding="utf-8")
        assert source.count("window.DialogFrameMarkup.perimeter") == count, filename
        assert source.count("window.DialogFrameMarkup.headerRule") == count, filename
        assert 'class="tech-frame"' not in source, filename
        assert 'class="tech-header-rule"' not in source, filename
    page = (root / "page.html").read_text(encoding="utf-8")
    assert page.index("/static/js/dialog-frame.js") < page.index("/redmine-agent/assets/core.js")


def test_shell_dynamic_dialogs_share_svg_markup() -> None:
    pages = ROOT / "web/static/js/pages"
    for filename, count in (("vpn-control.js", 1), ("security-audit.js", 2),
                            ("report-analysis.js", 2)):
        source = (pages / filename).read_text(encoding="utf-8")
        assert source.count("window.DialogFrameMarkup.perimeter") == count, filename
        assert source.count("window.DialogFrameMarkup.headerRule") == count, filename
        assert 'class="tech-frame"' not in source, filename
        assert 'class="tech-header-rule"' not in source, filename
    head = (ROOT / "web/shell/components/head.html").read_text(encoding="utf-8")
    for filename in ("vpn-control.js", "security-audit.js", "report-analysis.js"):
        assert head.index("/static/js/dialog-frame.js") < head.index("/static/js/pages/" + filename)


def test_dynamic_analysis_and_audit_details_use_public_modal_recipes() -> None:
    controller = (ROOT / "web/static/js/modal.js").read_text(encoding="utf-8")
    assert controller.count("window.DialogFrameMarkup.perimeter") == 1
    assert controller.count("window.DialogFrameMarkup.headerRule") == 1
    assert 'class="tech-frame"' not in controller
    assert 'class="tech-header-rule"' not in controller
    head = (ROOT / "web/shell/components/head.html").read_text(encoding="utf-8")
    assert head.index("/static/js/dialog-frame.js") < head.index("/static/js/modal.js")
    audit = (ROOT / "web/static/js/pages/security-audit.js").read_text(encoding="utf-8")
    for modal_id in ("security-audit-detail-body", "outbox-detail-body"):
        assert f'class="modal-body modal-grid" id="{modal_id}"' in audit
    assert 'class="audit-detail-block modal-result-card"' in audit
    assert not re.search(r'class="modal-body[^"]*"[^>]*style=', audit)
    timeline = (ROOT / "features/redmine/ui/analysis-timeline.js").read_text(encoding="utf-8")
    assert 'class="tech-danger-message"' in timeline
    assert 'style="color:var(--danger-color)"' not in timeline


def test_dynamic_reply_password_and_prompt_use_shared_frame() -> None:
    for path in ("web/static/js/pages/api-docs.js",
                 "features/automation/ui/build-config.js",
                 "web/static/js/dialog-prompts.js"):
        source = (ROOT / path).read_text(encoding="utf-8")
        assert "window.DialogFrameMarkup.perimeter" in source, path
        assert "window.DialogFrameMarkup.headerRule" in source, path
        assert 'class="tech-frame"' not in source, path
        assert 'class="tech-header-rule"' not in source, path
    cases = (ROOT / SOURCE_FILES[1]).read_text(encoding="utf-8")
    assert "!important" not in cases
    skin = (ROOT / "web/static/css/modal-tech.css").read_text(encoding="utf-8")
    assert ".modal-content:not(.tech-dialog) > .modal-header::after" in skin
