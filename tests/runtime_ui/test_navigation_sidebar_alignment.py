"""Measure actual Shell and iframe navigation border boxes in the same viewport."""

from tests.runtime_ui.harness import RuntimeUiHarness


class NavigationSidebarAlignmentTests(RuntimeUiHarness):
    def test_five_navigation_workspaces_share_width_and_screen_position(self):
        page = self.new_page()
        try:
            page.route("**/api/redmine-agent/**", lambda route: route.fulfill(
                status=200, content_type="application/json", body='{"success":true,"data":{}}',
            ))
            self.goto_shell(page)
            for width in (1792, 1440, 1280):
                page.set_viewport_size({"width": width, "height": 900})
                boxes = {}
                for name in ("agent", "notes", "test-suites"):
                    page.evaluate("(name) => switchPage(name, null)", name)
                    if name == "notes":
                        page.locator('#page-notes [data-kb-view="personal"]').click()
                    panel = page.locator(f"#page-{name} .ui-sidebar-list").first
                    panel.wait_for(state="visible")
                    boxes[name] = panel.bounding_box()
                page.evaluate("switchPage('redmine-agent', null)")
                frame = page.frame_locator("#redmine-agent-frame")
                for tab in ("cases", "runs"):
                    frame.locator(f'[data-tab="{tab}"]').click()
                    panel = frame.locator(f"#tab-{tab} .ui-sidebar-list")
                    panel.wait_for(state="visible")
                    boxes[tab] = panel.bounding_box()
                for name, box in boxes.items():
                    with self.subTest(viewport=width, workspace=name):
                        self.assertAlmostEqual(box["width"], 250, delta=1, msg=str(boxes))
                        self.assertAlmostEqual(box["x"], boxes["agent"]["x"], delta=1, msg=str(boxes))
                        self.assertAlmostEqual(box["x"] + box["width"],
                                               boxes["agent"]["x"] + boxes["agent"]["width"],
                                               delta=1, msg=str(boxes))
        finally:
            page.close()
