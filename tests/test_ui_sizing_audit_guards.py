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


if __name__ == "__main__":
    unittest.main()
