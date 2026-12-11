"""The assistant boot page survives a missing companion script.

Regression for the user-visible console crash: ``embedded-workspace.js`` failed
with "Cannot read properties of undefined (reading 'addEventListener')" and
``gms-assistant-boot.js`` followed with "Cannot read properties of undefined
(reading 'markReady')" when a companion asset was missing, and the layout never
became interactive. Both scripts now tolerate an absent dependency.
"""


from tests.runtime_ui.harness import RuntimeUiHarness, expect


class AssistantBootDegradedScriptTests(RuntimeUiHarness):
    def test_boot_page_survives_a_missing_embedded_workspace_script(self):
        page = self.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        try:
            # Removing the companion script must not break the boot document.
            self.goto_shell(page)
            page.evaluate("switchPage('gms-assistant')")
            frame_document = self.frame_for(page, "#gms-assistant-frame")
            frame_document.evaluate(
                "document.querySelector('script[src*=\\'embedded-workspace\\']')?.remove()"
            )
            page.reload()
            frame_document = self.frame_for(page, "#gms-assistant-frame")
            expect(frame_document.locator("html")).to_have_attribute(
                "data-initial-data-state", "loading"
            )
            # The boot page reports the upstream state instead of dying at load.
            expect(frame_document.locator("#assistant-boot")).to_be_attached()
            fatal = [message for message in errors if "addEventListener" in message or "markReady" in message]
            self.assertEqual(fatal, [])
        finally:
            page.close()
