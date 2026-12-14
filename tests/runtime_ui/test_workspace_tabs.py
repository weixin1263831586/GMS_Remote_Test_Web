"""The six embedded workspaces share one tab geometry at every viewport size."""

import re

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


BUTTON_FOCUS_GEOMETRY = """selector => {
    const root = selector ? document.querySelector(selector) : document.body;
    const candidates = Array.from(root.querySelectorAll(
        'button, [role="button"], input:is([type=button],[type=submit],[type=reset],[type=image])'
    )).filter(node => node.tabIndex >= 0 && !node.disabled
        && node.getAttribute('aria-disabled') !== 'true'
        && !node.closest('[hidden], [inert], [aria-hidden="true"]')
        && !node.matches('.workspace-tabs > .workspace-tab')
        && node.getClientRects().length && getComputedStyle(node).visibility === 'visible');
    const probe = document.createElement('button');
    probe.type = 'button';
    probe.textContent = 'Focus probe';
    root.appendChild(probe);
    const measure = node => {
        const before = node.getBoundingClientRect();
        node.focus({preventScroll: true});
        const after = node.getBoundingClientRect();
        const css = getComputedStyle(node);
        return {label: node.id || node.getAttribute('aria-label') || node.textContent.trim().slice(0, 60),
            focused: document.activeElement === node && node.matches(':focus-visible'),
            outline: css.outlineStyle, width: parseFloat(css.outlineWidth),
            offset: parseFloat(css.outlineOffset),
            stable: Math.abs(before.width - after.width) < .1 && Math.abs(before.height - after.height) < .1};
    };
    try {
        const measured = candidates.map(measure);
        return {count: measured.length, probe: measure(probe), measured};
    } finally { probe.remove(); }
}"""


class RuntimeWorkspaceTabsTests(RuntimeUiHarness):
    def test_scrollbar_visual_contract_across_local_documents(self):
        """Use the styles loaded by each real document, not injected test CSS."""
        page = self.new_page()
        probe = r"""() => {
            const host = document.createElement('div');
            host.className = 'ui-workspace-scroll';
            Object.assign(host.style, {
                position: 'fixed', left: '12px', top: '100px',
                width: '120px', height: '120px', padding: '0',
                border: '0', boxSizing: 'border-box', overflow: 'auto', zIndex: '2147483647'
            });
            const child = document.createElement('div');
            Object.assign(child.style, {width: '20px', height: '20px'});
            host.append(child);
            document.body.append(host);
            const lane = () => ({
                x: host.offsetWidth - host.clientWidth,
                y: host.offsetHeight - host.clientHeight
            });
            const color = token => {
                child.style.backgroundColor = 'var(' + token + ')';
                return getComputedStyle(child).backgroundColor;
            };
            try {
                const short = lane();
                const gutter = getComputedStyle(host).scrollbarGutter;
                host.classList.add('ui-scroll--stable');
                const stable = getComputedStyle(host).scrollbarGutter;
                const stableLane = lane();
                host.classList.remove('ui-scroll--stable');
                Object.assign(child.style, {width: '300px', height: '300px'});
                const long = lane();
                const bar = getComputedStyle(host, '::-webkit-scrollbar');
                const thumb = getComputedStyle(host, '::-webkit-scrollbar-thumb');
                const track = getComputedStyle(host, '::-webkit-scrollbar-track');
                host.scrollTop = 60;
                host.scrollLeft = 60;
                const normal = {
                    short, long, gutter, stable, stableLane,
                    width: bar.width, height: bar.height,
                    thumb: thumb.backgroundColor, radius: thumb.borderTopLeftRadius,
                    track: track.backgroundColor,
                    expectedThumb: color('--border-color'),
                    expectedTrack: color('--darker-bg'),
                    scrollTop: host.scrollTop, scrollLeft: host.scrollLeft
                };
                host.classList.add('sidebar-nav');
                const sidebar = {
                    width: getComputedStyle(host, '::-webkit-scrollbar').width,
                    radius: getComputedStyle(host, '::-webkit-scrollbar-thumb').borderTopLeftRadius
                };
                host.classList.remove('sidebar-nav');
                host.classList.add('workspace-tabs');
                host.scrollLeft = 40;
                return {...normal, sidebar, hiddenTab: {
                    display: getComputedStyle(host, '::-webkit-scrollbar').display,
                    scrollable: getComputedStyle(host).overflowX === 'auto'
                }};
            } finally { host.remove(); }
        }"""
        standalone = ("/gms-update-center", "/gms-update-radar", "/redmine-agent?settings=1")
        try:
            for width, height in ((1792, 856), (1280, 720), (800, 720)):
                page.set_viewport_size({"width": width, "height": height})
                self.goto_shell(page)
                self._assert_scrollbar_probe(page.evaluate(probe), "shell")
                for name, frame_id in WORKSPACES:
                    with self.subTest(width=width, workspace=name):
                        page.evaluate("name => switchPage(name, null)", name)
                        child = self.frame_for(page, '#' + frame_id)
                        child.wait_for_function("""() => {
                            const link = document.querySelector('link[href*="/static/css/ui-sizing.css"]');
                            return document.body && link && link.sheet;
                        }""")
                        self._assert_scrollbar_probe(child.evaluate(probe), name)
                for route in standalone:
                    with self.subTest(width=width, workspace=route):
                        page.goto(self.base_url + route, wait_until="domcontentloaded")
                        page.wait_for_function("""() => {
                            const link = document.querySelector('link[href*="/static/css/ui-sizing.css"]');
                            return document.body && link && link.sheet;
                        }""")
                        self._assert_scrollbar_probe(page.evaluate(probe), route)
        finally:
            page.close()

    def _assert_scrollbar_probe(self, actual, workspace):
        evidence = {"workspace": workspace, **actual}
        self.assertEqual(actual["width"], "8px", evidence)
        self.assertEqual(actual["height"], "8px", evidence)
        self.assertEqual(actual["radius"], "4px", evidence)
        self.assertEqual(actual["thumb"], actual["expectedThumb"], evidence)
        self.assertEqual(actual["track"], actual["expectedTrack"], evidence)
        self.assertEqual(actual["gutter"], "auto", evidence)
        self.assertEqual(actual["stable"], "stable", evidence)
        self.assertEqual(actual["short"], {"x": 0, "y": 0}, evidence)
        self.assertIn(actual["stableLane"]["x"], (0, 8), evidence)
        self.assertEqual(actual["sidebar"], {"width": "4px", "radius": "2px"}, evidence)
        self.assertEqual(actual["hiddenTab"], {"display": "none", "scrollable": True}, evidence)
        # Chromium may use overlay scrollbars, but a classic scrollbar must
        # occupy exactly the shared 8px lane rather than a UA-dependent width.
        self.assertIn(actual["long"]["x"], (0, 8), evidence)
        self.assertIn(actual["long"]["y"], (0, 8), evidence)
        self.assertGreater(actual["scrollTop"], 0, evidence)
        self.assertGreater(actual["scrollLeft"], 0, evidence)

    def test_embedded_workspace_headers_are_outside_document_scroll(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width, height in ((1792, 856), (1024, 720), (800, 720)):
                page.set_viewport_size({"width": width, "height": height})
                for name, frame_id in WORKSPACES:
                    with self.subTest(page=name, width=width):
                        page.evaluate("name => switchPage(name, null)", name)
                        child = self.frame_for(page, '#' + frame_id)
                        child.wait_for_function("document.documentElement.classList.contains('ui-workspace-viewport')")
                        result = child.evaluate("""() => {
                            const header = document.querySelector('.workspace-header, body > header');
                            const root = document.documentElement;
                            const body = document.body;
                            const before = header.getBoundingClientRect();
                            const scrollOwners = [...body.querySelectorAll('main, section, div')]
                                .filter(el => el.getClientRects().length && !el.closest('[hidden], .modal, .modal-backdrop')
                                    && !el.contains(header) && !header.contains(el)
                                    && ['auto', 'scroll'].includes(getComputedStyle(el).overflowY)
                                    && el.scrollHeight > el.clientHeight + 1);
                            for (const host of scrollOwners) host.scrollTop = host.scrollHeight;
                            const after = header.getBoundingClientRect();
                            return {
                                rootOverflow: getComputedStyle(root).overflowY,
                                bodyOverflow: getComputedStyle(body).overflowY,
                                rootScroll: root.scrollHeight - root.clientHeight,
                                bodyScroll: body.scrollHeight - body.clientHeight,
                                headerTop: after.top,
                                headerDelta: after.top - before.top,
                                headerWidth: after.width,
                                viewportWidth: root.clientWidth,
                                windowScroll: window.scrollY,
                            };
                        }""")
                        self.assertEqual(result["rootOverflow"], "hidden", result)
                        self.assertEqual(result["bodyOverflow"], "hidden", result)
                        self.assertLessEqual(result["rootScroll"], 1, result)
                        self.assertLessEqual(result["bodyScroll"], 1, result)
                        self.assertAlmostEqual(result["headerTop"], 0, delta=1, msg=str(result))
                        self.assertAlmostEqual(result["headerDelta"], 0, delta=1, msg=str(result))
                        self.assertAlmostEqual(result["headerWidth"], result["viewportWidth"], delta=1, msg=str(result))
                        self.assertEqual(result["windowScroll"], 0, result)
        finally:
            page.close()

    def test_shared_physical_button_focus_geometry_across_shell_and_embedded_pages(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.show_all_sidebar_pages(page)
            page.evaluate("""async () => {
                await GmsWorkspace.ready;
                state.elevated = true;
                state.elevatedUntil = Date.now() + 120000;
            }""")
            embedded = dict(WORKSPACES)
            names = self.visible_sidebar_pages(page)
            self.assertEqual(len(set(names)), 22)
            for width, height in ((1920, 1080), (1280, 720)):
                page.set_viewport_size({'width': width, 'height': height})
                for name in names:
                    with self.subTest(width=width, workspace=name):
                        page.locator('#sidebar-nav [data-page="' + name + '"]').click()
                        root = page.locator('#page-' + name)
                        expect(root).to_be_visible()
                        if name in embedded:
                            document = self.frame_for(page, '#' + embedded[name])
                            document.wait_for_function("document.documentElement.dataset.layoutState === 'ready'")
                            selector = None
                        else:
                            document = page
                            selector = '#page-' + name
                        # Establish keyboard modality without executing any action.
                        page.keyboard.press('Tab')
                        samples = document.evaluate(BUTTON_FOCUS_GEOMETRY, selector)
                        for item in [samples['probe'], *samples['measured']]:
                            self.assertTrue(item['focused'], item)
                            self.assertEqual(item['outline'], 'solid', item)
                            self.assertEqual(item['width'], 2, item)
                            self.assertEqual(item['offset'], -2, item)
                            self.assertTrue(item['stable'], item)
        finally:
            page.close()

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
                    # The toolbar is 36px and its action buttons are the dense
                    # 24px control role, so they sit with 6px on each side.
                    check = page.locator('#agent-model-check').bounding_box()
                    self.assertEqual(check['height'], 24)
                    self.assertEqual(check['y'] - agent_box['y'], 6)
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
                        self.assertEqual(geometry['header']['x'], 0)
                        self.assertEqual(geometry['list']['x'], geometry['header']['x'])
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
                                self.assertEqual(button['height'], 24)
                                self.assertEqual(button['y'] - tab_box['y'], 6)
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
                            self.assertEqual(tab['x'], geometry['header']['x'] + index * 110)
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

    def test_sidebar_cluster_entry_keeps_all_four_arrows_without_manual_tab_focus(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.set_viewport_size({'width': 1440, 'height': 960})
            sidebar = page.locator('#sidebar-nav')
            cluster = sidebar.locator('[data-page="cluster"]')
            cluster.click()
            frame = self.frame_for(page, '#cluster-frame')
            frame.wait_for_function("document.documentElement.dataset.layoutState === 'ready'")
            tabs = page.frame_locator('#cluster-frame').locator('.dash-tabs [role="tab"]')
            expect(tabs.first).to_be_visible()
            def selected():
                return tabs.evaluate_all("nodes => nodes.findIndex(node => node.getAttribute('aria-selected') === 'true')")
            def check_horizontal():
                initial = selected()
                page.keyboard.press('ArrowRight')
                expect(tabs.nth(1 - initial)).to_have_attribute('aria-selected', 'true')
                page.keyboard.press('ArrowLeft')
                expect(tabs.nth(initial)).to_have_attribute('aria-selected', 'true')
            check_horizontal()
            neighbors = sidebar.evaluate("""nav => {
                const pages = [...nav.querySelectorAll('.sidebar-item')]
                    .filter(item => item.getClientRects().length).map(item => item.dataset.page);
                const i = pages.indexOf('cluster');
                return [pages[(i - 1 + pages.length) % pages.length], pages[(i + 1) % pages.length]];
            }""")
            # Return from both neighbors using the real keyboard, never .focus() on tabs.
            page.keyboard.press('ArrowDown')
            expect(sidebar.locator('[data-page="' + neighbors[1] + '"]')).to_have_class(
                re.compile(r'\bactive\b'))
            page.keyboard.press('ArrowUp')
            expect(cluster).to_have_class(re.compile(r'\bactive\b'))
            check_horizontal()
            page.keyboard.press('ArrowUp')
            expect(sidebar.locator('[data-page="' + neighbors[0] + '"]')).to_have_class(
                re.compile(r'\bactive\b'))
            page.keyboard.press('ArrowDown')
            expect(cluster).to_have_class(re.compile(r'\bactive\b'))
            check_horizontal()
            # A focused search field owns its own arrow keys. Returning via the
            # sidebar must not restore that stale control focus.
            tabs.nth(1).click()
            search = page.frame_locator('#cluster-frame').locator('#cluster-search')
            search.fill('worker')
            page.keyboard.press('ArrowLeft')
            expect(search).to_be_focused()
            expect(tabs.nth(1)).to_have_attribute('aria-selected', 'true')
            sidebar.locator('[data-page="' + neighbors[0] + '"]').click()
            cluster.click()
            check_horizontal()
            # A neutral child document is also a valid keyboard surface.
            frame.evaluate("document.activeElement.blur()")
            page.keyboard.press('ArrowDown')
            expect(sidebar.locator('[data-page="' + neighbors[1] + '"]')).to_have_class(
                re.compile(r'\bactive\b'))
        finally:
            page.close()

    def test_all_embedded_workspaces_keep_sidebar_arrows_after_tab_navigation(self):
        """Exercise the real sidebar and both keyboard axes in each workspace."""
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.set_viewport_size({'width': 1440, 'height': 960})
            sidebar = page.locator('#sidebar-nav')
            for name, frame_id in WORKSPACES:
                with self.subTest(workspace=name):
                    item = sidebar.locator('[data-page="' + name + '"]')
                    item.click()
                    frame = self.frame_for(page, '#' + frame_id)
                    frame.wait_for_function("document.documentElement.dataset.layoutState === 'ready'")
                    self.assertFalse(frame.evaluate('GmsWorkspaceTabs.hasModal()'), name)
                    tabs = page.frame_locator('#' + frame_id).locator(
                        '.workspace-header .workspace-tabs[role="tablist"] > [role="tab"]:visible:not([disabled]):not([aria-disabled="true"])')
                    expect(tabs.first).to_be_visible()
                    count = tabs.count()
                    initial = tabs.evaluate_all("nodes => nodes.findIndex(node => node.getAttribute('aria-selected') === 'true')")
                    self.assertGreaterEqual(initial, 0, name)
                    if count > 1:
                        page.keyboard.press('ArrowRight')
                        expect(tabs.nth((initial + 1) % count)).to_have_attribute('aria-selected', 'true')
                        page.keyboard.press('ArrowLeft')
                        expect(tabs.nth(initial)).to_have_attribute('aria-selected', 'true')
                        # Home/End and wrap-around use the identical public path.
                        expect(tabs.nth(initial)).to_be_focused()
                        page.keyboard.press('Home')
                        expect(tabs.first).to_have_attribute('aria-selected', 'true')
                        page.keyboard.press('ArrowLeft')
                        expect(tabs.last).to_have_attribute('aria-selected', 'true')
                        page.keyboard.press('Home')
                        expect(tabs.first).to_have_attribute('aria-selected', 'true')
                        page.keyboard.press('End')
                        expect(tabs.last).to_have_attribute('aria-selected', 'true')
                        page.keyboard.press('ArrowRight')
                        expect(tabs.first).to_have_attribute('aria-selected', 'true')
                    neighbors = sidebar.evaluate("""(nav, name) => {
                        const pages = [...nav.querySelectorAll('.sidebar-item')]
                            .filter(item => item.getClientRects().length).map(item => item.dataset.page);
                        const i = pages.indexOf(name);
                        return [pages[(i - 1 + pages.length) % pages.length], pages[(i + 1) % pages.length]];
                    }""", name)
                    page.keyboard.press('ArrowDown')
                    expect(sidebar.locator('[data-page="' + neighbors[1] + '"]')).to_have_class(re.compile(r'\bactive\b'))
                    page.keyboard.press('ArrowUp')
                    expect(item).to_have_class(re.compile(r'\bactive\b'))
                    page.keyboard.press('ArrowUp')
                    expect(sidebar.locator('[data-page="' + neighbors[0] + '"]')).to_have_class(re.compile(r'\bactive\b'))
                    page.keyboard.press('ArrowDown')
                    expect(item).to_have_class(re.compile(r'\bactive\b'))
                    # Verify the child still handles navigation after revisiting,
                    # and that modifier keys are not consumed as sidebar commands.
                    frame.wait_for_function("document.documentElement.dataset.layoutState === 'ready'")
                    page.keyboard.press('Shift+ArrowDown')
                    expect(item).to_have_class(re.compile(r'\bactive\b'))
        finally:
            page.close()

    def test_ats_closed_trace_drawer_does_not_block_sidebar_navigation(self):
        """A translated, closed drawer still has a box; only its open state blocks navigation."""
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.set_viewport_size({'width': 1440, 'height': 960})
            sidebar = page.locator('#sidebar-nav')
            ats = sidebar.locator('[data-page="automation"]')
            ats.click()
            frame = self.frame_for(page, '#automation-frame')
            frame.wait_for_function("document.documentElement.dataset.layoutState === 'ready'")
            drawer = page.frame_locator('#automation-frame').locator('#ats-trace-drawer')
            expect(drawer).to_have_attribute('aria-hidden', 'true')
            self.assertTrue(drawer.evaluate('node => node.getClientRects().length > 0'))
            self.assertFalse(frame.evaluate('GmsWorkspaceTabs.hasModal()'))
            tabs = page.frame_locator('#automation-frame').locator('.workflow-tabs [role="tab"]')
            selected = tabs.evaluate_all("nodes => nodes.findIndex(node => node.getAttribute('aria-selected') === 'true')")
            expect(tabs.nth(selected)).to_be_focused()
            frame.evaluate('openTrace()')
            expect(drawer).to_have_attribute('aria-hidden', 'false')
            self.assertTrue(frame.evaluate('GmsWorkspaceTabs.hasModal()'))
            page.keyboard.press('ArrowDown')
            expect(ats).to_have_class(re.compile(r'\bactive\b'))
            page.keyboard.press('Escape')
            expect(drawer).to_have_attribute('aria-hidden', 'true')
            self.assertFalse(frame.evaluate('GmsWorkspaceTabs.hasModal()'))
            expect(tabs.nth(selected)).to_be_focused()
            page.keyboard.press('ArrowRight')
            expect(tabs.nth(1 - selected)).to_have_attribute('aria-selected', 'true')
            page.keyboard.press('ArrowDown')
            expect(ats).not_to_have_class(re.compile(r'\bactive\b'))
            page.keyboard.press('ArrowUp')
            expect(ats).to_have_class(re.compile(r'\bactive\b'))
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
                frame = self.frame_for(page, '#' + frame_id)
                frame.wait_for_load_state('domcontentloaded')
                expect(page.locator('#' + frame_id)).to_be_visible(timeout=15000)
                return bar.get_by_role('tab')

            # The shell-native tabs share the same global refresh generation.
            page.evaluate("switchPage('test', null)")
            log_tab = page.locator('#page-test [data-log-tab="module"]')
            log_tab.click()
            expect(log_tab).to_have_attribute('aria-selected', 'true')
            page.evaluate("""() => {
                GmsPageRefresh.tabs.writeState('gms_host_workspace', {
                    layout: 'quad', panes: [{type: 'desktop', hostId: 'default'}]});
                GmsPageRefresh.tabs.writeState('gms_terminal_workspace', {
                    layout: 'horizontal', panes: [{hostId: 'default'}]});
            }""")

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
            self.close_initial_modals(page)
            page.evaluate("switchPage('test', null)")
            expect(log_tab).to_have_attribute('aria-selected', 'true')
            self.assertEqual(page.evaluate("""() => [
                GmsPageRefresh.tabs.readState('gms_host_workspace', {reset: {layout: 'single'}}).layout,
                GmsPageRefresh.tabs.readState('gms_terminal_workspace', {reset: {layout: 'single'}}).layout,
            ]"""), ['quad', 'horizontal'])
            for name, frame_id in WORKSPACES:
                tabs = open_tabs(name, frame_id)
                expect(tabs.nth(0 if name == 'devices-console' else 1)).to_have_attribute('aria-selected', 'true')

            open_tabs('architecture', 'architecture-iframe')
            page.evaluate("""() => {
                GmsPageRefresh.tabs.write('gms_apk_analysis_tab', 'source');
                GmsPageRefresh.tabs.write('gms_knowledge_view', 'external');
                GmsPageRefresh.tabs.write('test-unregistered-tab', 'second');
                GmsPageRefresh.tabs.write('test-lazy-tab', 'second');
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
            self.close_initial_modals(page)
            self.assertEqual(page.evaluate("""() => [
                GmsPageRefresh.tabs.read('gms_apk_analysis_tab', 'manifest'),
                GmsPageRefresh.tabs.read('gms_knowledge_view', 'personal'),
                GmsPageRefresh.tabs.read('test-unregistered-tab', 'first'),
                gmsPrivateSessionStorage.getItem('gms_refresh_test_sentinel')
            ]"""), ['manifest', 'personal', 'first', 'preserve'])

            page.evaluate("switchPage('test', null)")
            expect(page.locator('#page-test [data-log-tab="system"]')).to_have_attribute('aria-selected', 'true')
            self.assertEqual(page.evaluate("""() => [
                GmsPageRefresh.tabs.readState('gms_host_workspace', {reset: {layout: 'single'}}),
                GmsPageRefresh.tabs.readState('gms_terminal_workspace', {reset: {layout: 'single'}}),
            ]"""), [
                {'layout': 'single', 'panes': [{'type': 'desktop', 'hostId': 'default'}]},
                {'layout': 'single', 'panes': [{'hostId': 'default'}]},
            ])
            log_tab.click()
            page.evaluate("""() => {
                GmsPageRefresh.tabs.writeState('gms_host_workspace', {layout: 'vertical'});
                GmsPageRefresh.tabs.writeState('gms_terminal_workspace', {layout: 'quad'});
            }""")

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
            self.close_initial_modals(page)
            page.evaluate("switchPage('test', null)")
            expect(log_tab).to_have_attribute('aria-selected', 'true')
            self.assertEqual(page.evaluate("""() => [
                GmsPageRefresh.tabs.readState('gms_host_workspace', {reset: {layout: 'single'}}).layout,
                GmsPageRefresh.tabs.readState('gms_terminal_workspace', {reset: {layout: 'single'}}).layout,
            ]"""), ['vertical', 'quad'])
            for name, frame_id in ordered:
                tabs = open_tabs(name, frame_id)
                expect(tabs.nth(0 if name == 'devices-console' else 1)).to_have_attribute('aria-selected', 'true')
            self.assertEqual(page.evaluate("GmsPageRefresh.tabs.read('test-lazy-tab', 'first')"), 'first')
            self.assertEqual(page.evaluate('() => GmsPageRefresh.generation()'), generation)
        finally:
            page.close()

    def test_host_layout_refresh_restores_rendered_selection_and_panes(self):
        """Exercise the production restore/render path without opening remote sessions."""
        page = self.new_page()
        try:
            self.goto_shell(page)

            def render_layouts():
                page.wait_for_function(
                    "typeof loadHostWorkspaceState === 'function' "
                    "&& typeof initializeTerminalWorkspaceState === 'function'"
                )
                return page.evaluate("""async () => {
                    await GmsWorkspace.ready;
                    await initializeClusterMode();
                    // Stay off the host pages: render their DOM without a VNC/SSH connection.
                    currentPage = 'reports';
                    hostWorkspaceClusterEnabled = true;
                    desktopHosts = [
                        {id:'default', worker_id:'ats-worker-controller', name:'Local', offline:false},
                        {id:'cluster:a', worker_id:'a', name:'A', offline:false},
                        {id:'cluster:b', worker_id:'b', name:'B', offline:false},
                        {id:'cluster:c', worker_id:'c', name:'C', offline:false},
                    ];
                    currentHost = desktopHosts[0];
                    mountTerminalWorkspacePane = () => {};
                    loadHostWorkspaceState();
                    initializeTerminalWorkspaceState();
                    renderHostWorkspace();
                    renderTerminalWorkspace();
                    return [
                        document.querySelector('[data-workspace-layout].active')?.dataset.workspaceLayout,
                        document.querySelector('[data-terminal-layout].active')?.dataset.terminalLayout,
                        document.querySelectorAll('#host-workspace-grid .host-workspace-pane').length,
                        document.querySelectorAll('#terminal-workspace-grid .host-workspace-pane').length,
                    ];
                }""")

            def choose_layouts():
                page.evaluate("""() => {
                    setHostWorkspaceLayout('quad');
                    setTerminalWorkspaceLayout('horizontal');
                }""")

            render_layouts()
            choose_layouts()
            page.reload(wait_until='domcontentloaded')
            self.close_initial_modals(page)
            self.assertEqual(render_layouts(), ['quad', 'horizontal', 4, 2])
            page.evaluate("""() => window.dispatchEvent(new KeyboardEvent('keydown',
                {key:'R', ctrlKey:true, shiftKey:true, bubbles:true}))""")
            session = page.context.new_cdp_session(page)
            try:
                with page.expect_navigation(wait_until='domcontentloaded'):
                    session.send('Page.reload', {'ignoreCache': True})
            finally:
                session.detach()
            self.close_initial_modals(page)
            self.assertEqual(render_layouts(), ['single', 'single', 1, 1])
            choose_layouts()
            page.reload(wait_until='domcontentloaded')
            self.close_initial_modals(page)
            self.assertEqual(render_layouts(), ['quad', 'horizontal', 4, 2])
        finally:
            page.close()

    def test_fixed_embedded_tabs_restore_before_business_scripts_on_f5(self):
        """Verify the visible selection, not just the settled storage value."""
        assets = {
            'architecture': '**/static/js/pages/architecture-view.js?*',
            'automation': '**/automation/page.js?*',
            'cluster': '**/cluster/page.js?*',
            'redmine-agent': '**/redmine-agent/assets/page.js?*',
            'gerrit-dashboard': '**/gerrit-dashboard/page.js?*',
        }
        for name, frame_id in WORKSPACES:
            if name not in assets:
                continue
            with self.subTest(workspace=name):
                page = self.new_page()
                held = []
                try:
                    page.add_init_script("localStorage.setItem('gms_username_127.0.0.1', 'ui-smoke');")
                    self.goto_shell(page)
                    page.evaluate('name => switchPage(name, null)', name)
                    frame_node = page.locator('#' + frame_id)
                    tabs = page.frame_locator('#' + frame_id).locator('.workspace-tabs').get_by_role('tab')
                    tabs.nth(1).click()
                    expect(tabs.nth(1)).to_have_attribute('aria-selected', 'true')
                    page.add_init_script("""(() => {
                        if (window.parent === window) return;
                        window.__visibleTabFrames = [];
                        function sample() {
                            const root = document.documentElement;
                            const frame = window.frameElement;
                            if (['painted','ready'].includes(root?.dataset.layoutState)
                                && frame?.getBoundingClientRect().width
                                && parent.getComputedStyle(frame).visibility === 'visible') {
                                const tabs = [...document.querySelectorAll('.workspace-tabs [role="tab"]')];
                                const selected = tabs.findIndex(tab => tab.getAttribute('aria-selected') === 'true');
                                if (tabs.length) window.__visibleTabFrames.push(selected);
                            }
                            requestAnimationFrame(sample);
                        }
                        requestAnimationFrame(sample);
                    })()""")
                    page.route(assets[name], lambda route, _request, *, held=held: held.append(route))
                    page.reload(wait_until='domcontentloaded')
                    expect(tabs.nth(1)).to_have_attribute('aria-selected', 'true')
                    expect(tabs.first).to_have_attribute('aria-selected', 'false')
                    self.assertEqual(len(held), 1)
                    if name != 'architecture':
                        expect(frame_node).to_be_visible()
                    held.pop().continue_()
                    frame = self.frame_for(page, '#' + frame_id)
                    frame.wait_for_load_state('domcontentloaded')
                    expect(frame_node).to_be_visible()
                    expect(tabs.nth(1)).to_have_attribute('aria-selected', 'true')
                    frame.wait_for_function('window.__visibleTabFrames.length >= 2')
                    self.assertTrue(frame.evaluate('window.__visibleTabFrames.every(index => index === 1)'))
                    expect(tabs.nth(1)).to_be_focused()
                    page.keyboard.press('ArrowLeft')
                    expect(tabs.first).to_have_attribute('aria-selected', 'true')
                    page.keyboard.press('ArrowRight')
                    expect(tabs.nth(1)).to_have_attribute('aria-selected', 'true')
                finally:
                    for route in held:
                        route.abort()
                    page.close()

    def test_serial_console_f5_keeps_saved_tab_while_port_scan_is_pending(self):
        page = self.new_page()
        held = []
        ports = [
            {'port_key': key, 'devname': '/dev/ttyUSB' + str(index), 'online': False,
             'binding': {'label': key, 'baudrate': 1500000, 'newline': 'cr'}}
            for index, key in enumerate(('fixture-a', 'fixture-b'))
        ]
        try:
            page.add_init_script("localStorage.setItem('gms_username_127.0.0.1', 'ui-smoke');")
            self.goto_shell(page)
            page.evaluate("""() => {
                GmsPageRefresh.tabs.writeState('gms_serial_console_workspace_v1', {
                    portKeys: ['fixture-a', 'fixture-b'], activeView:'console', activeKey:'fixture-a'
                }, {session:true});
                location.hash = 'devices-console';
            }""")
            page.route('**/api/devices/console/ports*', lambda route: held.append(route))
            page.route_web_socket('**/api/devices/console/ws/**', lambda socket: None)
            page.reload(wait_until='domcontentloaded')
            frame_node = page.locator('#devices-console-frame')
            frame = page.frame_locator('#devices-console-frame')
            expect(frame_node).to_be_visible()
            expect(frame.locator('#ports-tab')).to_have_attribute('aria-selected', 'false')
            selected = frame.locator('.console-tab[data-port-key="fixture-a"]')
            expect(selected).to_have_attribute('aria-selected', 'true')
            expect(frame.locator('.console-tab[data-port-key="fixture-b"]')).to_have_attribute('aria-selected', 'false')
            expect(frame.locator('#console-toolbar')).to_be_visible()
            expect(frame.locator('#ports-section')).to_be_hidden()
            expect(frame.locator('#console-restore-status')).to_be_visible()
            child = self.frame_for(page, '#devices-console-frame')
            child.evaluate("""() => {
                window.__pendingConsoleTab = document.querySelector('.console-tab[data-port-key="fixture-a"]');
                window.__serialSelectionFrames = [];
                function sample() {
                    window.__serialSelectionFrames.push(document.querySelector(
                        '#console-view-tabs [aria-selected="true"]')?.dataset.portKey || 'ports');
                    requestAnimationFrame(sample);
                }
                requestAnimationFrame(sample);
            }""")
            page.wait_for_function("document.querySelector('#devices-console-frame').contentDocument.readyState === 'complete'")
            self.assertTrue(held)
            for route in held:
                route.fulfill(json={'success': True, 'data': {'ports': ports}})
            held.clear()
            expect(frame.locator('#console-restore-status')).to_have_count(0)
            expect(selected).to_have_attribute('aria-selected', 'true')
            self.assertTrue(child.evaluate("""() => window.__pendingConsoleTab ===
                document.querySelector('.console-tab[data-port-key="fixture-a"]')"""))
            child.wait_for_function('window.__serialSelectionFrames.length >= 2')
            self.assertTrue(child.evaluate("window.__serialSelectionFrames.every(key => key === 'fixture-a')"))
            # No click, manual focus or navigation away after F5: the pending
            # public focus request must be fulfilled once the saved tabs unlock.
            expect(selected).to_be_focused()
            page.keyboard.press('ArrowRight')
            second = frame.locator('.console-tab[data-port-key="fixture-b"]')
            expect(second).to_have_attribute('aria-selected', 'true')
            expect(second).to_be_focused()
            page.keyboard.press('ArrowLeft')
            expect(selected).to_have_attribute('aria-selected', 'true')
            page.keyboard.press('ArrowLeft')
            expect(frame.locator('#ports-tab')).to_have_attribute('aria-selected', 'true')
            page.keyboard.press('ArrowRight')
            expect(selected).to_have_attribute('aria-selected', 'true')

            # Keep actual periodic scans running; a response must not
            # invalidate the selection, tab nodes or keyboard routing.
            page.unroute('**/api/devices/console/ports*')
            page.route('**/api/devices/console/ports*', lambda route:
                route.fulfill(json={'success': True, 'data': {'ports': ports}}))
            for _ in range(3):
                with page.expect_response('**/api/devices/console/ports*', timeout=15000):
                    page.keyboard.press('ArrowRight')
                    expect(second).to_have_attribute('aria-selected', 'true')
                page.keyboard.press('ArrowLeft')
                expect(selected).to_have_attribute('aria-selected', 'true')
                self.assertTrue(child.evaluate("""() => window.__pendingConsoleTab ===
                    document.querySelector('.console-tab[data-port-key="fixture-a"]')"""))

            # Simulate loss of the focused tab, without switching page.
            child.evaluate("document.activeElement.blur()")
            page.keyboard.press('ArrowRight')
            expect(second).to_have_attribute('aria-selected', 'true')
            expect(second).to_be_focused()
            # A neutral Shell surface must forward the actual key to the
            # current workspace rather than requiring another sidebar click.
            page.evaluate("""() => {
                document.body.tabIndex = -1;
                document.body.focus({preventScroll:true});
            }""")
            page.keyboard.press('ArrowLeft')
            expect(selected).to_have_attribute('aria-selected', 'true')
            # Preserve the native key behavior of a real form control.
            log_tail = frame.locator('.console-session[data-port-key="fixture-a"] .log-tail')
            log_tail.scroll_into_view_if_needed()
            log_tail.focus()
            expect(log_tail).to_be_focused()
            page.keyboard.press('ArrowRight')
            expect(selected).to_have_attribute('aria-selected', 'true')
            # Chromium may move focus to an option in the native select picker.
            self.assertTrue(log_tail.evaluate("node => node.contains(document.activeElement)"))
            page.keyboard.press('Escape')
            expect(log_tail).to_be_focused()
        finally:
            for route in held:
                route.abort()
            page.close()
