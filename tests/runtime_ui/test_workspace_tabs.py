"""The six embedded workspaces share one tab geometry at every viewport size."""

from tests.runtime_ui.harness import RuntimeUiHarness, expect


WORKSPACES = (
    ('devices-console', 'devices-console-frame'),
    ('architecture', 'architecture-iframe'),
    ('automation', 'automation-frame'),
    ('cluster', 'cluster-frame'),
    ('redmine-agent', 'redmine-agent-frame'),
    ('gerrit-dashboard', 'gerrit-dashboard-frame'),
)

GEOMETRY = """list => {
    list.scrollLeft = 0;
    const box = node => {
        const r = node.getBoundingClientRect();
        return {x: r.x, y: r.y, width: r.width, height: r.height};
    };
    return {
        list: box(list), header: box(list.parentElement),
        tabs: [...list.querySelectorAll('[role="tab"]')].map(tab => {
            const style = getComputedStyle(tab);
            const line = getComputedStyle(tab, '::after');
            return {...box(tab), font: style.font, color: style.color,
                background: style.backgroundColor,
                line: tab.classList.contains('active')
                    ? {height: line.height, bottom: line.bottom, color: line.backgroundColor} : null};
        }),
        overflow: document.documentElement.scrollWidth - innerWidth,
    };
}"""


class RuntimeWorkspaceTabsTests(RuntimeUiHarness):
    def test_six_tab_bars_share_geometry_after_resize_and_navigation(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            reference_font = None
            reference_active = None
            for width, height in ((1440, 960), (1920, 1080), (900, 700), (390, 844)):
                page.set_viewport_size({'width': width, 'height': height})
                reference_height = 36
                if width >= 1440:
                    page.evaluate("switchPage('agent', null)")
                    toolbar = page.locator('#page-agent .agent-conversation-heading')
                    expect(toolbar).to_be_visible()
                    agent_box = toolbar.bounding_box()
                    self.assertEqual(agent_box['height'], reference_height)
                    check = page.locator('#agent-model-check').bounding_box()
                    self.assertEqual(check['height'], 28)
                    self.assertEqual(check['y'] - agent_box['y'], 4)
                frame_origin = None
                for name, frame_id in WORKSPACES:
                    with self.subTest(page=name, width=width):
                        page.evaluate('name => switchPage(name, null)', name)
                        tablist = page.frame_locator('#' + frame_id).locator('.workspace-tabs')
                        expect(tablist).to_be_visible()
                        self.frame_for(page, '#' + frame_id).wait_for_load_state('domcontentloaded')
                        expect(page.locator('#' + frame_id)).to_be_visible(timeout=15000)
                        origin = page.locator('#' + frame_id).bounding_box()
                        frame_origin = frame_origin or origin
                        for axis in ('x', 'y'):
                            self.assertEqual(origin[axis], frame_origin[axis])
                        child = self.frame_for(page, '#' + frame_id)
                        child.wait_for_function("""() =>
                            document.documentElement.classList.contains('ui-embedded-workspace')""")
                        edges = child.evaluate("""() => [...document.querySelectorAll('.ui-page-edge')]
                            .filter(el => el.getClientRects().length).map(el => {
                                const css = getComputedStyle(el);
                                return {left: css.paddingLeft, right: css.paddingRight,
                                    top: css.paddingTop, bottom: css.paddingBottom,
                                    marginLeft: css.marginLeft, marginRight: css.marginRight};
                            })""")
                        self.assertTrue(edges, name)
                        for edge in edges:
                            self.assertEqual(edge, {'left': '0px', 'right': '0px', 'top': '8px',
                                'bottom': '0px', 'marginLeft': '0px', 'marginRight': '0px'}, name)
                        geometry = tablist.evaluate(GEOMETRY)
                        self.assertEqual(geometry['header']['y'], 0)
                        self.assertEqual(geometry['list']['x'], 8)
                        self.assertEqual(geometry['list']['y'], 0)
                        self.assertEqual(geometry['list']['height'], reference_height)
                        if width >= 1440:
                            self.assertEqual(geometry['header']['height'], reference_height)
                            if name == 'redmine-agent':
                                tab_box = tablist.bounding_box()
                                self.assertEqual(tab_box['y'], agent_box['y'])
                                self.assertEqual(tab_box['y'] + tab_box['height'],
                                                       agent_box['y'] + agent_box['height'])
                                refresh = page.frame_locator('#' + frame_id).locator('#refreshBtn')
                                expect(refresh).to_be_visible()
                                button = refresh.bounding_box()
                                self.assertEqual(button['height'], 28)
                                self.assertEqual(button['y'] - tab_box['y'], 4)
                        self.assertLessEqual(geometry['overflow'], 1)
                        if width >= 1440:
                            last = geometry['tabs'][-1]
                            self.assertLessEqual(
                                last['x'] + last['width'],
                                geometry['list']['x'] + geometry['list']['width'] + 1,
                                'desktop actions must not clip the last tab',
                            )
                        for index, tab in enumerate(geometry['tabs']):
                            self.assertEqual(tab['width'], 110)
                            self.assertEqual(tab['height'], reference_height)
                            self.assertEqual(tab['x'], 8 + index * 110)
                            self.assertEqual(tab['y'], 0)
                            reference_font = reference_font or tab['font']
                            self.assertEqual(tab['font'], reference_font)
                            if tab['line']:
                                active = (tab['color'], tab['background'], tab['line'])
                                reference_active = reference_active or active
                                self.assertEqual(active, reference_active)
                        # Re-entry must retain the same row geometry without reloading.
                        page.evaluate("switchPage('test', null)")
                        page.evaluate('name => switchPage(name, null)', name)
                        self.assertEqual(tablist.evaluate(GEOMETRY), geometry)
                        if width == 390:
                            tabs = tablist.get_by_role('tab')
                            tabs.first.focus()
                            for _ in range(tabs.count() - 1):
                                page.keyboard.press('ArrowRight')
                            expect(tabs.last).to_have_attribute('aria-selected', 'true')
                            self.assertTrue(tabs.last.evaluate("""tab => {
                                const rect = tab.getBoundingClientRect();
                                const row = tab.parentElement.getBoundingClientRect();
                                return rect.left >= row.left - 1 && rect.right <= row.right + 1;
                            }"""), 'keyboard navigation must reveal the complete active tab')
        finally:
            page.close()

    def test_ats_menu_opens_outside_the_scrollable_tab_row(self):
        page = self.new_page()
        try:
            page.goto(f'{self.base_url}/automation', wait_until='domcontentloaded')
            for width in (1280, 390):
                page.set_viewport_size({'width': width, 'height': 844})
                page.locator('.ats-more-btn').click()
                item = page.get_by_role('button', name='轮询 Gerrit')
                expect(item).to_be_visible()
                self.assertTrue(item.evaluate("""node => {
                    const rect = node.getBoundingClientRect();
                    return node.contains(document.elementFromPoint(
                        rect.x + rect.width / 2, rect.y + rect.height / 2));
                }"""))
                self.assertEqual(page.locator('.workspace-tabs .workspace-actions').count(), 0)
                page.locator('.ats-more-btn').click()
        finally:
            page.close()


    def test_global_hard_refresh_resets_each_lazy_workspace_once(self):
        """A reset issued in architecture must also invalidate Redmine and all other lazy tabs."""
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.set_viewport_size({'width': 1440, 'height': 960})

            def open_tabs(name, frame_id):
                page.evaluate('name => switchPage(name, null)', name)
                bar = page.frame_locator('#' + frame_id).locator('.workspace-tabs')
                expect(bar).to_be_visible()
                expect(page.locator('#' + frame_id)).to_be_visible(timeout=15000)
                return bar.get_by_role('tab')

            # All fixed secondary tabs are selected using their real UI; serial
            # has dynamic port tabs and its first-tab state is checked below.
            for name, frame_id in WORKSPACES:
                tabs = open_tabs(name, frame_id)
                if name != 'devices-console':
                    tabs.nth(1).click()
                    expect(tabs.nth(1)).to_have_attribute('aria-selected', 'true')
            architecture = open_tabs('architecture', 'architecture-iframe')
            expect(architecture.nth(1)).to_have_attribute('aria-selected', 'true')
            page.reload(wait_until='domcontentloaded')
            for name, frame_id in WORKSPACES:
                tabs = open_tabs(name, frame_id)
                expect(tabs.nth(0 if name == 'devices-console' else 1)).to_have_attribute('aria-selected', 'true')

            open_tabs('architecture', 'architecture-iframe')
            page.evaluate("""() => {
                gmsPrivateSessionStorage.setItem('gms_apk_analysis_tab', 'source');
                gmsPrivateSessionStorage.setItem('gms_knowledge_view', 'external');
                gmsPrivateSessionStorage.setItem('gms_refresh_test_sentinel', 'preserve');
            }""")
            child = self.frame_for(page, '#architecture-iframe')
            child.evaluate("""() => window.dispatchEvent(new KeyboardEvent('keydown',
                {key:'R', ctrlKey:true, shiftKey:true, bubbles:true}))""")
            generation = page.evaluate('() => GmsPageRefresh.generation()')
            self.assertTrue(generation)
            session = page.context.new_cdp_session(page)
            try:
                with page.expect_navigation(wait_until='domcontentloaded'):
                    session.send('Page.reload', {'ignoreCache': True})
            finally:
                session.detach()
            self.assertEqual(page.evaluate("""() => [
                gmsPrivateSessionStorage.getItem('gms_apk_analysis_tab'),
                gmsPrivateSessionStorage.getItem('gms_knowledge_view'),
                gmsPrivateSessionStorage.getItem('gms_refresh_test_sentinel')
            ]"""), [None, None, 'preserve'])

            # Verify the user's exact architecture -> Redmine scenario first.
            ordered = sorted(WORKSPACES, key=lambda pair: {
                'architecture': 0, 'redmine-agent': 1
            }.get(pair[0], 2))
            for name, frame_id in ordered:
                with self.subTest(workspace=name):
                    tabs = open_tabs(name, frame_id)
                    expect(tabs.first).to_have_attribute('aria-selected', 'true')
                    self.assertEqual(page.evaluate("""name =>
                        gmsPrivateSessionStorage.getItem('gms_page_refresh_seen:' + name)
                    """, name), generation)
                    if name != 'devices-console':
                        tabs.nth(1).click()
                        expect(tabs.nth(1)).to_have_attribute('aria-selected', 'true')

            # A later ordinary F5 must not consume the old generation again.
            page.reload(wait_until='domcontentloaded')
            for name, frame_id in ordered:
                tabs = open_tabs(name, frame_id)
                expect(tabs.nth(0 if name == 'devices-console' else 1)).to_have_attribute('aria-selected', 'true')
            self.assertEqual(page.evaluate('() => GmsPageRefresh.generation()'), generation)
        finally:
            page.close()
