"""The standalone Redmine settings window reports failures through the shared toast.

The window loads its own scripts (core.js, settings-page.js) and used to miss
web/static/js/toast.js, so every failed save died with
"window.showDashboardToast is not a function" instead of showing the error.
"""

import json

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RedmineSettingsToastTests(RuntimeUiHarness):
    def test_failed_save_reports_through_the_shared_toast(self):
        page = self.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        try:
            def reject_only_save(route):
                if route.request.method == "POST":
                    route.fulfill(status=400, content_type="application/json",
                                  body=json.dumps({"success": False, "error": "统计地址无效"}))
                else:
                    route.continue_()

            page.route("**/api/redmine-agent/config/stats", reject_only_save)
            page.goto(self.base_url + "/redmine-agent?settings=1", wait_until="domcontentloaded")
            form = page.locator("#redmine-stats-form")
            expect(form.locator('button[type="submit"]')).to_be_visible()
            page.wait_for_function(
                "() => !document.getElementById('redmine-stats-fields').disabled"
            )
            form.locator('button[type="submit"]').click()
            toast = page.locator(".ui-dashboard-local-toast")
            expect(toast).to_have_count(1)
            expect(toast).to_contain_text("保存设置失败")
            self.assertEqual(errors, [])
        finally:
            page.close()
