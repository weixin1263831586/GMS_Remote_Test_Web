"""Split UI audit consistency & field-help spacing guards from test_ui_sizing_contract.py."""

from __future__ import annotations

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
CSS = ROOT / "web" / "static" / "css"


class UiSizingAuditGuardsTests(unittest.TestCase):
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

    def test_field_help_spacing_uses_shared_token(self):
        sizing = (CSS / "ui-sizing.css").read_text(encoding="utf-8")
        self.assertRegex(sizing, r"--ui-field-help-gap:\s*var\(--ui-spacing-xs\);")
        self.assertRegex(sizing, r"--ui-form-note-gap:\s*var\(--ui-spacing-sm\);")

        dialogs = (CSS / "modal-tech-dialogs.css").read_text(encoding="utf-8")
        self.assertRegex(
            dialogs,
            r"\.tech-dialog\s+\.tech-aligned-fields\s*>\s*\.tech-field-card\s*\{[^}]*\brow-gap:\s*var\(--ui-field-help-gap\);",
        )
        self.assertRegex(
            dialogs,
            r"\.tech-dialog\s+\.tech-aligned-fields\s*>\s*\.tech-field-card\.tech-structured-row\s*\{[^}]*\brow-gap:\s*var\(--ui-field-help-gap\);",
        )
        self.assertRegex(
            dialogs,
            r"\.tech-dialog\s+\.tech-notice\s*\{[^}]*\bmargin-top:\s*var\(--ui-form-note-gap\);",
        )

        auth_dialog = (CSS / "auth-dialog.css").read_text(encoding="utf-8")
        self.assertNotRegex(auth_dialog, r"#auth-gate\.setup-mode\s+\.auth-field\s*\{[^}]*\brow-gap:")

        cases = (CSS / "modal-tech-cases.css").read_text(encoding="utf-8")
        self.assertNotRegex(cases, r"\.device-routing-modal-content\.tech-dialog\s+\.modal-info-text\s*\{[^}]*\bmargin-top:")
        self.assertNotRegex(cases, r"\.tech-dialog--username-detect\s+\.modal-ssh-info\s*\{[^}]*\bmargin-top:")

        controls = (CSS / "form-controls.css").read_text(encoding="utf-8")
        self.assertRegex(controls, r"\.settings-field-row\s*\{[^}]*\brow-gap:\s*var\(--ui-field-help-gap\);")
        self.assertRegex(controls, r"\.settings-field-row\s*\{[^}]*\bgap:\s*var\(--ui-field-help-gap\);")

        for rel, pattern in (
            ("web/static/css/agent-access.css", r"\.agent-access-field\s*\{[^}]*\bgap:\s*var\(--ui-field-help-gap\);"),
            ("web/static/css/agent-access.css", r"#agent-sdk-edit-modal\s+\.sdk-edit-hint\s*\{[^}]*\bmargin:\s*var\(--ui-form-note-gap\)\s+0\s+0;"),
            ("web/static/css/update-radar-settings.css", r"#radar-settings-form\s+label\s*\{[^}]*\bgap:\s*var\(--ui-field-help-gap\);"),
            ("web/static/css/vpn-proxy-panel.css", r"\.vpn-proxy-panel-section\s*>\s*\.vpn-proxy-hint\s*\{[^}]*\bmargin-top:\s*var\(--ui-form-note-gap\);"),
            ("web/static/css/common-page.css", r"\.agent-question-field\s*\{[^}]*\bgap:\s*var\(--ui-field-help-gap\);"),
            ("web/static/css/modal.css", r"\.modal-info-text\s*\{[^}]*\bmargin-top:\s*var\(--ui-form-note-gap\);"),
            ("web/static/css/modal.css", r"\.modal-hint-text\s*\{[^}]*\bmargin-top:\s*var\(--ui-form-note-gap\);"),
            ("web/static/css/common-components.css", r"\.config-section\s*>\s*small\s*\{[^}]*\bmargin-top:\s*var\(--ui-form-note-gap\);"),
            ("web/static/css/common-components.css", r"\.modal-ssh-info\s*\{[^}]*\bmargin-top:\s*var\(--ui-form-note-gap\);"),
            ("web/static/css/modal-tech-cases.css", r"\.client-account-switch-help\s*\{[^}]*\bmargin-top:\s*var\(--ui-form-note-gap\);"),
            ("web/static/css/modal-tech-cases.css", r"\.firmware-aoa-hint\s*\{[^}]*\bmargin:\s*var\(--ui-form-note-gap\)\s+0;"),
            ("web/static/css/modal-tech-cases.css", r"\.device-routing-notes\s*\{[^}]*\bmargin-top:\s*var\(--ui-form-note-gap\);"),
            ("web/static/css/modal-tech-cases.css", r"\.tech-tailscale-help\s*\{[^}]*\bmargin:\s*var\(--ui-form-note-gap\)\s+0\s+0;"),
            ("features/automation/ui/page.css", r"(?m)^label\s*\{[^}]*\bgap:\s*var\(--ui-field-help-gap\);"),
            ("features/automation/ui/page.css", r"\.compact-stack\s*>\s*\.field-status:not\(:first-child\)\s*\{[^}]*\bmargin-top:\s*calc\(var\(--ui-field-help-gap\)\s*-\s*var\(--ui-spacing-sm\)\);"),
            ("features/gms/radar/ui/page.css", r"main\s+label\s*\{[^}]*\bgap:\s*var\(--ui-field-help-gap\)"),
            ("features/redmine/ui/page.css", r"\.setting-help\s*\{[^}]*\bmargin-top:\s*var\(--ui-field-help-gap\);"),
            ("features/redmine/ui/page.css", r"\.redmine-field-hint\s*\{[^}]*\bmargin-top:\s*var\(--ui-field-help-gap\);"),
            ("features/cluster/ui/page.css", r"\.hint\s*\{[^}]*\bmargin-top:\s*var\(--ui-form-note-gap\);"),
        ):
            with self.subTest(path=rel, pattern=pattern):
                self.assertRegex((ROOT / rel).read_text(encoding="utf-8"), pattern)

    def test_modal_controls_cannot_stretch_vertically(self):
        controls = (CSS / "form-controls.css").read_text(encoding="utf-8")
        self.assertRegex(
            controls,
            r":where\(\.modal-content,\.tech-dialog\)\s*:is\(input:[^{]+\{[^}]*"
            r"height:\s*var\(--ui-control-height-dialog-field\);[^}]*"
            r"min-height:\s*var\(--ui-control-height-dialog-field\);[^}]*"
            r"max-height:\s*var\(--ui-control-height-dialog-field\);",
        )

        # Scan all dialog templates for toolbar .combo-box/.entry-field inside modal dialogs,
        # which carry flex: 1 (and cursor: pointer on .combo-box) and stretch vertically in column forms.
        combo_hits = []
        for html_file in sorted((ROOT / "web" / "shell" / "dialogs").glob("*.html")):
            rel = html_file.relative_to(ROOT).as_posix()
            text = html_file.read_text(encoding="utf-8")
            for line_no, line in enumerate(text.splitlines(), start=1):
                if re.search(r"<(?:input|select)\b[^>]*\bclass=[\"'][^\"']*\b(?:combo-box|entry-field)\b", line):
                    combo_hits.append(f"{rel}:{line_no}: {line.strip()[:120]}")
        self.assertEqual(combo_hits, [], "Toolbar classes (.combo-box/.entry-field) found in dialogs:\n" + "\n".join(combo_hits))

        # Scan all CSS files for form-grid / edit-grid rules missing explicit align-items.
        grid_hits = []
        css_files = (
            list(CSS.glob("*.css"))
            + list((ROOT / "features").glob("*/ui/*.css"))
            + list((ROOT / "features").glob("*/*/ui/*.css"))
        )
        for css_file in sorted(css_files):
            rel = css_file.relative_to(ROOT).as_posix()
            text = re.sub(r"/\*.*?\*/", "", css_file.read_text(encoding="utf-8"), flags=re.S)
            for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", text):
                sel = " ".join(m[1].split())
                body = " ".join(m[2].split())
                if re.search(r"form-grid|edit-grid", sel) and "display: grid" in body.replace("display:grid", "display: grid"):
                    if "align-items:" not in body and "align-items :" not in body:
                        grid_hits.append(f"{rel}: {sel} -> {body[:120]}")
        self.assertEqual(grid_hits, [], "Form-grid rules missing align-items:\n" + "\n".join(grid_hits))

        # Scan non-owner CSS files for hardcoded pixel height overrides on modal single-line inputs/selects.
        height_hits = []
        for css_file in sorted(css_files):
            rel = css_file.relative_to(ROOT).as_posix()
            if rel in {
                "web/static/css/form-controls.css",
                "web/static/css/ui-sizing.css",
                "web/static/css/common-components.css",
            }:
                continue
            text = re.sub(r"/\*.*?\*/", "", css_file.read_text(encoding="utf-8"), flags=re.S)
            for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", text):
                sel = " ".join(m[1].split())
                body = " ".join(m[2].split())
                if not re.search(r"modal|tech-dialog", sel):
                    continue
                if not re.search(r"(?:^|[\s>,:(])(?:input|select)(?:$|[\s.#:\[>,)])", sel):
                    continue
                if re.search(r"textarea|multiple|\[size|checkbox|radio|file|inventory", sel):
                    continue
                if re.search(r"(?:^|[;\s])(?:min-)?height\s*:\s*\d+px", body):
                    height_hits.append(f"{rel}: {sel} -> {body[:120]}")
        self.assertEqual(height_hits, [], "Hardcoded pixel height on modal input/select:\n" + "\n".join(height_hits))

    def test_modal_dropdowns_not_clipped_by_tech_dialog_frame(self):
        # `.modal-content.tech-dialog:has(> .tech-frame)` applies `clip-path: polygon(...)`,
        # which clips even `overflow: visible` and `position: fixed` descendants.
        # Floating dropdowns/listboxes/popovers for dialogs must sit outside `.modal-content.tech-dialog`
        # (e.g. as a sibling inside `.modal` or portaled to `document.body`) with `position: fixed`.
        wifi_html = (ROOT / "web" / "shell" / "dialogs" / "wifi.html").read_text(encoding="utf-8")
        self.assertIn('id="wifi-ssid-listbox"', wifi_html)
        modal_close_idx = wifi_html.rfind("</div>")
        listbox_idx = wifi_html.find('id="wifi-ssid-listbox"')
        footer_idx = wifi_html.find("tech-dialog-actions")
        self.assertGreater(listbox_idx, footer_idx, "wifi-ssid-listbox must be placed after .tech-dialog")
        self.assertLess(listbox_idx, modal_close_idx, "wifi-ssid-listbox must remain inside #wifi-modal")

        dialogs_css = (CSS / "modal-tech-dialogs.css").read_text(encoding="utf-8")
        self.assertRegex(
            dialogs_css,
            r"(?m)^\.wifi-combobox-dropdown\s*\{[^}]*position:\s*fixed;",
        )

        # Global HTML scan: no custom dropdown/listbox/popover/more-menu inside .modal-content.tech-dialog.
        html_files = (
            list((ROOT / "web" / "shell" / "dialogs").glob("*.html"))
            + list((ROOT / "features").glob("*/ui/*.html"))
            + list((ROOT / "features").glob("*/*/ui/*.html"))
        )
        nested_dropdown_hits = []
        floating_re = re.compile(
            r'(?:role=["\'](?:listbox|menu)["\']'
            r'|class=["\'][^"\']*\b(?:ui-more-menu|ui-more-dropdown|combobox-dropdown|popover|autocomplete-list)\b)',
            re.I,
        )
        for html_file in sorted(html_files):
            rel = html_file.relative_to(ROOT).as_posix()
            text = html_file.read_text(encoding="utf-8")
            # Walk <div ... class="...tech-dialog..."> blocks via simple tag depth tracking.
            pos = 0
            while True:
                m = re.search(r'<div\b[^>]*\bclass=["\'][^"\']*\btech-dialog\b[^"\']*["\'][^>]*>', text[pos:], re.I)
                if not m:
                    break
                start = pos + m.start()
                depth = 0
                end = len(text)
                for tag in re.finditer(r'<(/?)div\b[^>]*>', text[start:], re.I):
                    if tag.group(1) == "/":
                        depth -= 1
                        if depth == 0:
                            end = start + tag.end()
                            break
                    else:
                        depth += 1
                block = text[start:end]
                for hit in floating_re.finditer(block):
                    line_no = text[: start + hit.start()].count("\n") + 1
                    snippet = block[max(0, hit.start() - 20) : hit.end() + 40].replace("\n", " ").strip()
                    nested_dropdown_hits.append(f"{rel}:{line_no}: {snippet}")
                pos = end
        self.assertEqual(
            nested_dropdown_hits,
            [],
            "Floating dropdown/menu nested inside clipped .tech-dialog:\n" + "\n".join(nested_dropdown_hits),
        )

        # Global CSS scan: no `position: absolute` dropdown/listbox/popover scoped under .tech-dialog/.modal-content.
        css_files = (
            list(CSS.glob("*.css"))
            + list((ROOT / "features").glob("*/ui/*.css"))
            + list((ROOT / "features").glob("*/*/ui/*.css"))
        )
        css_dropdown_hits = []
        for css_file in sorted(css_files):
            rel = css_file.relative_to(ROOT).as_posix()
            text = re.sub(r"/\*.*?\*/", "", css_file.read_text(encoding="utf-8"), flags=re.S)
            for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", text):
                sel = " ".join(m[1].split())
                body = " ".join(m[2].split())
                if (
                    re.search(r"tech-dialog|modal-content", sel)
                    and re.search(r"dropdown|listbox|popover|autocomplete|suggest|combobox-menu", sel, re.I)
                    and re.search(r"position\s*:\s*absolute", body, re.I)
                ):
                    css_dropdown_hits.append(f"{rel}: {sel} -> {body[:120]}")
        self.assertEqual(
            css_dropdown_hits,
            [],
            "Absolute-positioned dropdown scoped inside modal/tech-dialog:\n" + "\n".join(css_dropdown_hits),
        )


if __name__ == "__main__":
    unittest.main()
