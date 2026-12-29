"""Shell page perimeter is owned by one canonical 8px geometry token."""

import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
CSS = ROOT / "web" / "static" / "css"


def test_canonical_page_edge_token_has_no_breakpoint_duplicates():
    sizing = (CSS / "ui-sizing.css").read_text(encoding="utf-8")
    common = (CSS / "common.css").read_text(encoding="utf-8")
    layout = (CSS / "common-layout.css").read_text(encoding="utf-8")
    page = (CSS / "common-page.css").read_text(encoding="utf-8")

    assert sizing.count("--ui-page-edge: 8px;") == 1
    assert ".ui-page-edge,\n.page-content.container" in sizing
    assert "padding: var(--ui-page-edge);" in sizing
    container = common.split(".container {", 1)[1].split("}", 1)[0]
    assert "padding:" not in container
    assert "--page-body-frame-inset: var(--ui-page-edge);" in common
    assert "--page-body-frame-top: calc(" in common
    assert common.count("--page-body-frame-border-width: 1px;") == 1
    assert "margin-bottom: calc(-1 * var(--page-body-frame-border-width, 1px));" in common
    assert "border: var(--page-body-frame-border-width) solid var(--border-color);" in common
    assert "align-self: flex-end;" in common.split(".page-header-actions {", 1)[1].split("}", 1)[0]
    assert "right: var(--page-body-frame-inset);" in common
    assert "bottom: var(--page-body-frame-inset);" in common
    assert "left: var(--page-body-frame-inset);" in common

    # Prevent responsive hardcoded page-level overrides from silently
    # reintroducing inconsistent outer spacing.
    for stylesheet in (common, layout, page):
        assert "--page-body-frame-inset: 8px" not in stylesheet
        assert "--page-body-frame-inset: 10px" not in stylesheet
        assert "--page-body-frame-inset: 15px" not in stylesheet
    assert ".container {\n        padding: 10px;" not in layout
    assert ".container {\n        padding: 8px;" not in page


def test_shell_pages_use_the_shared_page_content_template():
    pages = ROOT / "web" / "shell" / "pages"
    templates = sorted(pages.glob("*.html"))
    assert len(templates) >= 20
    for template in templates:
        markup = template.read_text(encoding="utf-8")
        assert "page-content" in markup, template.name
        assert "container" in markup, template.name


def test_embedded_dashboard_sections_and_panels_use_canonical_headings():
    """Guard against bare 0px flush-left headings and nested panel frames."""
    redmine_js = (ROOT / "features/redmine/ui/statistics.js").read_text(encoding="utf-8")
    assert 'class="stats-section ui-workspace-panel"' in redmine_js
    assert 'class="dept-summary-section ui-workspace-panel"' in redmine_js
    assert 'class="dept-user-block ui-workspace-panel"' in redmine_js
    assert 'class="dept-user-title ui-panel-heading"' in redmine_js
    assert 'class="dashboard-summary-header ui-panel-frame ui-workspace-toolbar ui-workspace-toolbar--filter"' in redmine_js

    gerrit_js = (ROOT / "features/gerrit/ui/render.js").read_text(encoding="utf-8")
    assert 'class="list-section ui-workspace-panel"' in gerrit_js
    assert 'class="ui-panel-heading"' in gerrit_js

    radar_html = (ROOT / "features/gms/radar/ui/page.html").read_text(encoding="utf-8")
    assert 'class="panel ui-workspace-panel"' in radar_html
    assert 'class="radar-section ui-panel-frame"' not in radar_html

    gms_html = (ROOT / "features/gms/ui/page.html").read_text(encoding="utf-8")
    assert 'class="gms-table-panel ui-workspace-panel"' in gms_html

    automation_html = (ROOT / "features/automation/ui/page.html").read_text(encoding="utf-8")
    assert 'class="build-job-list ui-sidebar-list"' in automation_html
    assert 'class="ui-workspace-toolbar ui-workspace-heading ui-workspace-divider ui-sidebar-heading"' in automation_html


def test_header_row_and_compact_focus_rings_are_not_occluded_or_clipped():
    """Shared-seam header controls must paint above ::after frame; compact controls keep inset focus."""
    common = (CSS / "common.css").read_text(encoding="utf-8")
    foundations = (CSS / "ui-foundations.css").read_text(encoding="utf-8")
    cluster_css = (ROOT / "features/cluster/ui/page.css").read_text(encoding="utf-8")

    def strip_comments(css: str) -> str:
        return re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    frame_block = strip_comments(
        common.split(".main-container > .page-content:not(#page-test)::after {", 1)[1].split("}", 1)[0]
    )
    header_block = strip_comments(
        common.split(".page-header-row {", 1)[1].split("}", 1)[0]
    )
    frame_z = int(re.search(r"z-index:\s*(\d+)", frame_block).group(1))
    header_z = int(re.search(r"z-index:\s*(\d+)", header_block).group(1))
    assert header_z > frame_z, (
        f".page-header-row z-index ({header_z}) must exceed ::after frame z-index ({frame_z})"
    )

    icon_select_focus = foundations.split(".ui-icon-select:focus-within {", 1)[1].split("}", 1)[0]
    assert "outline-offset: -1px;" in icon_select_focus

    assert ".cluster-main select:focus-visible{outline:2px" not in cluster_css
    assert ".cluster-main select:focus-visible{border-color:var(--primary-color);outline:1px solid var(--primary-color);outline-offset:-1px}" in cluster_css


