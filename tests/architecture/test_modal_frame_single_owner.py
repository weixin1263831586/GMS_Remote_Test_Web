"""Guard against overlapping and misaligned Purple Tech modal outlines.

Reference style: one continuous SVG perimeter, with its corner accents on
the same path, and a title rail/highlight sharing the same SVG baseline.
"""
import re
from pathlib import Path

from tests.contract.snapshot_tools import read_shell_fragment


ROOT = Path(__file__).resolve().parents[2]
DIALOGS = ROOT / "web/shell/dialogs"
CSS = ROOT / "web/static/css/modal-tech-dialogs.css"
FRAME_JS = ROOT / "web/static/js/dialog-frame.js"


def test_every_shell_dialog_uses_one_svg_perimeter_and_one_header_rule():
    templates = sorted(DIALOGS.glob("*.html"))
    assert len(templates) >= 37
    assert not (DIALOGS / 'config.html').exists()
    assert not (DIALOGS / 'gms-assistant-config.html').exists()
    for file in templates:
        markup = read_shell_fragment("dialogs/" + file.name)
        shells = re.findall(r'<div[^>]+class="[^"]*\bmodal-content\b[^"]*\btech-dialog\b[^"]*"', markup)
        assert shells, file.name
        # Some templates (for example Agent enrollment) contain several dialogs.
        assert len(re.findall(r'class="tech-frame"', markup)) == len(shells), file.name
        assert len(re.findall(r'class="tech-header-rule"', markup)) == len(shells), file.name
        assert markup.count('class="modal-close"') >= len(shells), file.name


def test_no_second_rectangular_border_over_svg_cut_corners():
    css = CSS.read_text(encoding="utf-8")
    scoped = css.split("Single-line ownership for SVG-framed dialogs:", 1)[1]
    assert "clip-path: polygon(" in scoped
    assert "--tech-corner-cut: 16px;" in scoped
    assert ".modal-content.tech-dialog:has(> .tech-frame)" in scoped
    assert re.search(r"\.modal-content\.tech-dialog:has\(> \.tech-frame\)\s*\{[^}]*\bborder: 0;", scoped)
    assert ".modal-content.tech-dialog:not(:has(> .tech-frame))" in css
    assert re.search(r"\.modal-content\.tech-dialog:not\(:has\(> \.tech-frame\)\)\s*\{[^}]*\bborder: 1px solid var\(--ui-modal-border\);", css)
    assert "border: 0 !important" not in css


def test_header_svg_owns_its_rail_and_glowing_underline():
    css = CSS.read_text(encoding="utf-8")
    scoped = css.split("Single-line ownership for SVG-framed dialogs:", 1)[1]
    assert ":has(> .tech-header-rule)" in scoped
    assert "border-bottom: 0;" in scoped
    assert "content: none;" in scoped
    assert ":not(:has(> .tech-header-rule))::after" in css
    assert "border-bottom: 0 !important" not in css
    assert "content: none !important" not in css
    assert ".tech-rule-highlight" in scoped
    js = FRAME_JS.read_text(encoding="utf-8")
    assert "path(svg, 'tech-rule-highlight')" in js
    assert "Math.min(18, step / 2)" in js
    assert "actionLeft - 12" in js
    assert "M0 ${baseline}H" in js
    assert "M2 28V16L16 2H28" in js


def test_pointer_events_and_semantics_are_preserved():
    css = CSS.read_text(encoding="utf-8")
    assert ".tech-dialog .tech-frame {" in css
    assert "pointer-events: none" in css
    js = FRAME_JS.read_text(encoding="utf-8")
    assert "ResizeObserver" in js
    assert "MutationObserver" in js


def test_static_shell_dialogs_share_perimeter_and_header_fragments():
    components = ROOT / "web/shell/components"
    frame = (components / "modal-perimeter.html").read_text(encoding="utf-8").strip()
    rail = (components / "modal-header-rule.html").read_text(encoding="utf-8").strip()
    js = FRAME_JS.read_text(encoding="utf-8")
    # Static and runtime documents use the same default geometry.
    assert frame in js and rail in js
    for file in sorted(DIALOGS.glob("*.html")):
        source = file.read_text(encoding="utf-8")
        assert "{% include 'components/modal-perimeter.html' %}" in source, file.name
        assert 'class="tech-frame"' not in source, file.name
        if file.name == "test-results.html":
            assert "{% include 'components/modal-header-rule-compact.html' %}" in source, file.name
            assert 'class="tech-header-rule"' not in source, file.name
        else:
            assert "{% include 'components/modal-header-rule.html' %}" in source, file.name
            assert 'class="tech-header-rule"' not in source, file.name


def test_every_shell_dialog_declares_dialog_aria_semantics():
    for file in sorted(DIALOGS.glob("*.html")):
        source = file.read_text(encoding="utf-8")
        roots = re.findall(r'<div[^>]+class="[^"]*(?<![\w-])modal(?![\w-])[^"]*"[^>]*>', source)
        assert roots, file.name
        for tag in roots:
            assert 'role="dialog"' in tag, f"{file.name}: missing role=dialog on {tag}"
            assert 'aria-modal="true"' in tag, f"{file.name}: missing aria-modal=true on {tag}"
        assert "tech-corner-mark" not in source, f"{file.name}: legacy tech-corner-mark should be removed"


def test_feature_static_dialogs_use_shared_perimeter_placeholder():
    feature_pages = (
        "features/redmine/ui/page.html",
        "features/gerrit/ui/page.html",
        "features/automation/ui/page.html",
        "features/cluster/ui/page.html",
        "features/devices/ui/page.html",
        "features/gms/ui/page.html",
    )
    for rel in feature_pages:
        source = (ROOT / rel).read_text(encoding="utf-8")
        dialogs = re.findall(r'class="[^"]*\bmodal-content\b[^"]*\btech-dialog\b[^"]*"', source)
        assert dialogs, rel
        assert source.count("{{MODAL_PERIMETER}}") == len(dialogs), rel
        assert 'class="tech-frame"' not in source, rel
        assert "tech-corner-mark" not in source, rel
        if rel == "features/automation/ui/page.html":
            # workflow-pane-create has a 2-button header (minimize + close) using the compact rail component.
            assert source.count("{{MODAL_HEADER_RULE}}") == len(dialogs) - 1, rel
            assert source.count("{{MODAL_HEADER_RULE_COMPACT}}") == 1, rel
            assert 'class="tech-header-rule"' not in source, rel
        else:
            assert source.count("{{MODAL_HEADER_RULE}}") == len(dialogs), rel
            assert 'class="tech-header-rule"' not in source, rel


def test_feature_static_dialogs_declare_dialog_aria_semantics():
    div_modal_pages = (
        "features/redmine/ui/page.html",
        "features/gerrit/ui/page.html",
        "features/automation/ui/page.html",
        "features/cluster/ui/page.html",
        "features/devices/ui/page.html",
    )
    for rel in div_modal_pages:
        source = (ROOT / rel).read_text(encoding="utf-8")
        roots = re.findall(
            r'<div[^>]+class="[^"]*(?<![\w-])(?:modal|modal-backdrop)(?![\w-])[^"]*"[^>]*>',
            source,
        )
        assert roots, rel
        for tag in roots:
            assert 'role="dialog"' in tag, f"{rel}: missing role=dialog on {tag}"
            assert 'aria-modal="true"' in tag, f"{rel}: missing aria-modal=true on {tag}"
    gms_html = (ROOT / "features/gms/ui/page.html").read_text(encoding="utf-8")
    gms_dialogs = re.findall(r"<dialog\b[^>]*>", gms_html)
    assert gms_dialogs, "features/gms/ui/page.html must declare a native <dialog> element"
    for tag in gms_dialogs:
        assert "aria-labelledby=" in tag, f"features/gms/ui/page.html: missing aria-labelledby on {tag}"


def test_review_login_panel_uses_shared_modal_frame_and_semantics():
    support_py = (ROOT / "features/devices/support.py").read_text(encoding="utf-8")
    assert "review-login-panel.html" in support_py
    assert 'id="review-login-modal"' not in support_py, "review-login-modal HTML must live in a template, not Python"
    source = (ROOT / "features/devices/ui/review-login-panel.html").read_text(encoding="utf-8")
    assert "{{MODAL_PERIMETER}}" in source
    assert "{{MODAL_HEADER_RULE}}" in source
    assert 'id="review-login-modal" class="modal" role="dialog" aria-modal="true"' in source
    assert 'class="modal-close"' in source
    assert "tech-corner-mark" not in source
    assert "ui.svg#close" not in source


def test_modal_close_buttons_use_unified_text_glyph():
    targets = [
        *sorted(DIALOGS.glob("*.html")),
        ROOT / "features/redmine/ui/page.html",
        ROOT / "features/gerrit/ui/page.html",
        ROOT / "features/automation/ui/page.html",
        ROOT / "features/cluster/ui/page.html",
        ROOT / "features/devices/ui/page.html",
        ROOT / "features/gms/ui/page.html",
    ]
    for path in targets:
        source = path.read_text(encoding="utf-8")
        assert 'ui.svg#close' not in source, str(path.relative_to(ROOT))
