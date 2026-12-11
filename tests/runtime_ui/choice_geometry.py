"""Shared checkbox and radio geometry regression coverage."""

from pathlib import Path


class ChoiceGeometryMixin:
    def test_shared_native_choice_dimensions(self):
        page = self.new_page()
        css = Path(__file__).resolve().parents[2] / "web/static/css"
        try:
            page.set_content("""
                <div class="ui-workspace-toolbar ui-workspace-toolbar--filter">
                    <label class="ui-choice-row"><input type="checkbox">Checkbox</label>
                    <div class="ui-toolbar-fields">
                        <input type="radio" name="choice" aria-label="Radio">
                    </div>
                </div>
            """)
            for filename in ("theme.css", "ui-sizing.css"):
                page.add_style_tag(content=(css / filename).read_text(encoding="utf-8"))
            for width, target in ((1440, 24), (390, 40)):
                page.set_viewport_size({"width": width, "height": 800})
                for control in page.locator("input").all():
                    bounds = control.bounding_box()
                    self.assertEqual((bounds["width"], bounds["height"]), (16, 16))
                self.assertEqual(page.locator(".ui-choice-row").bounding_box()["height"], target)
            page.locator(".ui-choice-row").click()
            self.assertTrue(page.locator('input[type="checkbox"]').is_checked())
        finally:
            page.close()
