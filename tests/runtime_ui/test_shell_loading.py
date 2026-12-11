"""Slow runtime chunks must not prevent parsing the complete Shell."""

import re
from urllib.parse import urlsplit

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeShellLoadingTests(RuntimeUiHarness):
    def test_slow_aoa_recorder_loads_before_workbench_initialization(self):
        page = self.new_page()
        held, errors, mutations = [], [], []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.on('request', lambda request: mutations.append(request.url)
                if request.method == 'POST' and ('/api/devices/aoa/' in request.url
                    or '/api/cluster/devices/actions' in request.url) else None)
        page.route('**/static/js/shell/aoa-recorder.js?*', lambda route: held.append(route))
        page.route('**/api/devices/aoa/**', lambda route: route.fulfill(
            status=200, content_type='application/json', body='{"success":true,"profiles":[]}'))
        try:
            page.goto(self.base_url, wait_until='commit')
            page.wait_for_function("document.readyState === 'interactive' && typeof aoaDebugButtonState === 'function'")
            self.assertEqual(len(held), 1)
            self.assertEqual(page.evaluate('typeof aoaInitializeWorkbench'), 'undefined')
            self.assert_no_page_errors(errors)
            held.pop().continue_()
            page.wait_for_load_state('domcontentloaded')
            self.assertEqual(page.locator('#aoa-command-file').get_attribute('data-aoa-initialized'), '1')
            expect(page.locator('#aoa-calibration-status')).to_contain_text('触摸映射')
            page.evaluate("switchPage('devices')")
            for _ in range(2):
                page.evaluate('aoaViewToggle(true)')
                expect(page.locator('#aoa-panel')).to_be_visible()
                page.evaluate('aoaViewToggle(false)')
            self.assert_no_page_errors(errors)
            self.assertEqual(mutations, [])
        finally:
            for route in held:
                route.abort()
            page.close()

    def test_slow_shell_chunk_does_not_block_document_parsing(self):
        page = self.new_page()
        held, errors = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/static/js/shell/shell-runtime.js?*", lambda route: held.append(route))
        try:
            page.goto(self.base_url, wait_until="commit")
            # This modal follows the former synchronous runtime script block.
            # It must parse while that chunk is still awaiting its response.
            expect(page.locator("#report-diagnosis-modal")).to_be_attached()
            page.wait_for_function("document.readyState === 'interactive'")
            self.assertEqual(len(held), 1)
            expect(page.locator("#sidebar-nav")).to_be_visible()
            held.pop().continue_()
            page.wait_for_load_state("domcontentloaded")
            page.wait_for_function("window.GmsNavigationReady === true")
            expect(page.locator("#page-test")).to_have_class(re.compile(r"\bactive\b"))
            self.assert_no_page_errors(errors)
        finally:
            for route in held:
                route.abort()
            page.close()

    def test_critical_boot_preload_is_reused_by_the_script(self):
        authenticated = self.new_page()
        page = self.browser.new_page(viewport={"width": 1440, "height": 960}, bypass_csp=False)
        page.context.add_cookies(authenticated.context.cookies())
        authenticated.close()
        requests, errors, shell_scripts = [], [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("request", lambda request: requests.append(request.url)
                if urlsplit(request.url).path.endswith("/shell-early-boot.js") else None)
        page.on("request", lambda request: shell_scripts.append(urlsplit(request.url).path)
                if "/static/js/shell/shell-" in request.url else None)
        try:
            page.goto(self.base_url, wait_until="domcontentloaded")
            self.assertEqual(len(requests), 1)
            self.assertEqual(shell_scripts.count("/static/js/shell/shell-runtime.js"), 1)
            self.assertNotIn("/static/js/shell/shell-device-management.js", shell_scripts)
            self.assertEqual(page.evaluate("window.__targetPage"), "test")
            self.assertTrue(page.evaluate("window.GmsNavigationReady"))
            self.assert_no_page_errors(errors)
        finally:
            page.close()

    def test_log_tab_has_correct_first_paint_before_deferred_runtime(self):
        """F5 must not paint the default log tab while the saved tab is loading."""
        page = self.new_page()
        held = []
        try:
            self.goto_shell(page)
            module = page.locator('#page-test [data-log-tab="module"]')
            system = page.locator('#page-test [data-log-tab="system"]')
            module.click()
            expect(module).to_have_attribute('aria-selected', 'true')
            page.add_init_script("""(() => {
                window.__logTabFrames = [];
                function sample() {
                    const group = document.getElementById('test-log-workspace');
                    if (group && group.getClientRects().length) {
                        const active = [...group.querySelectorAll('[role="tab"][aria-selected="true"]')]
                            .map(tab => tab.dataset.logTab);
                        const panels = [...group.querySelectorAll('[role="tabpanel"]')]
                            .filter(panel => getComputedStyle(panel).display !== 'none')
                            .map(panel => panel.id);
                        window.__logTabFrames.push({active, panels});
                    }
                    requestAnimationFrame(sample);
                }
                requestAnimationFrame(sample);
            })()""")
            page.route('**/static/js/shell/logging.js?*', lambda route: held.append(route))
            page.reload(wait_until='commit')
            page.wait_for_function("document.readyState === 'interactive'")
            self.assertEqual(len(held), 1)
            self.assertEqual(page.evaluate('typeof switchLogTab'), 'undefined')
            expect(module).to_have_attribute('aria-selected', 'true')
            expect(system).to_have_attribute('aria-selected', 'false')
            expect(page.locator('#log-tab-module')).to_be_visible()
            expect(page.locator('#log-tab-system')).to_be_hidden()
            page.wait_for_function('window.__logTabFrames?.length >= 2')
            held.pop().continue_()
            page.wait_for_load_state('domcontentloaded')
            page.wait_for_function('window.GmsNavigationReady === true')
            expect(module).to_have_attribute('aria-selected', 'true')
            self.assertEqual(page.evaluate('state.currentLogTab'), 'module')
            self.assertTrue(page.evaluate("""() => window.__logTabFrames.every(frame =>
                !frame.active.includes('system') && !frame.panels.includes('log-tab-system'))"""))
        finally:
            for route in held:
                route.abort()
            page.close()

    def test_authenticated_header_tabs_are_visible_before_auth_status_resolves(self):
        """Static navigation does not disappear while authorization is pending."""
        for name, group_id, key, selected in (
            ('users', 'users-view-tabs', 'gms_users_view', 'agent'),
            ('security-audit', 'audit-view-tabs', 'gms_audit_view', 'logs'),
            ('devices', 'devices-view-tabs', 'gms_devices_view', 'list'),
            ('notes', 'knowledge-view-tabs', 'gms_knowledge_view', 'personal'),
        ):
            with self.subTest(page=name):
                page = self.new_page()
                held = []
                try:
                    self.goto_shell(page)
                    page.evaluate("""([key, selected]) =>
                        GmsPageRefresh.tabs.write(key, selected)""", [key, selected])
                    page.evaluate("name => location.hash = name", name)
                    page.route('**/api/auth/status*', lambda route, _request, *, held=held: held.append(route))
                    page.reload(wait_until='commit')
                    group = page.locator('#' + group_id)
                    expect(group).to_be_visible()
                    page.wait_for_function("document.readyState !== 'loading'")
                    expect(group).to_have_attribute('data-tab-state-selected', selected)
                    self.assertTrue(group.evaluate('(group) => group.inert'))
                    page.wait_for_function("typeof state !== 'undefined' && !state.authReady")
                    self.assertTrue(group.evaluate("""group =>
                        [...group.querySelectorAll('[role="tab"]')].every(tab =>
                            tab.getBoundingClientRect().width > 0 &&
                            tab.getBoundingClientRect().height > 0)"""))
                    # Protected view contents must not be opened by first-paint selection.
                    if name == 'users':
                        expect(page.locator('#agent-access-panel')).to_be_hidden()
                    page.wait_for_function("typeof fetchAuthStatus === 'function'")
                    page.unroute('**/api/auth/status*')
                    for route in held:
                        route.continue_()
                    held.clear()
                    page.wait_for_function("window.state?.authReady === true")
                    self.close_initial_modals(page)
                    page.wait_for_function("id => !document.getElementById(id).inert", arg=group_id)
                    expect(group).to_be_visible()
                finally:
                    for route in held:
                        route.abort()
                    page.close()

    def test_static_sidebar_and_frame_surface_exist_before_deferred_runtime(self):
        page = self.new_page()
        held = []
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                gmsWritePrivateStorage('gms_sidebar_visible_pages', JSON.stringify(
                    ['automation', 'test', 'notes', 'cluster']));
                location.hash = 'automation';
            }""")
            page.route('**/static/js/shell/shell-runtime.js?*', lambda route: held.append(route))
            page.reload(wait_until='commit')
            page.wait_for_function("document.readyState === 'interactive'")
            self.assertEqual(len(held), 1)
            visible = page.locator('#sidebar-nav .sidebar-item:visible').evaluate_all(
                'items => items.map(item => item.dataset.page)')
            self.assertEqual(set(visible), {'automation', 'test', 'notes', 'cluster'})
            surface = page.locator('#page-automation .embedded-frame-loading')
            expect(surface).to_be_visible()
            expect(surface.locator('.embedded-frame-skeleton-card')).to_have_count(4)
            expect(surface.locator('.embedded-frame-skeleton-panel')).to_have_count(2)
            self.assertIsNone(page.locator('#automation-frame').get_attribute('src'))
            page.evaluate("""() => {
                window.__firstPaintLoadingSurface =
                    document.querySelector('#page-automation .embedded-frame-skeleton');
            }""")
            held.pop().continue_()
            page.wait_for_load_state('domcontentloaded')
            self.assertTrue(page.evaluate("""() => window.__firstPaintLoadingSurface ===
                document.querySelector('#page-automation .embedded-frame-skeleton')"""))
        finally:
            for route in held:
                route.abort()
            page.close()

    def test_host_layout_selection_is_restored_before_deferred_runtime(self):
        page = self.new_page()
        held = []
        original = page.request.get(f'{self.base_url}/api/users/workspace-context').json()['data']['context']
        try:
            response = page.request.patch(f'{self.base_url}/api/users/workspace-context', data={
                'scope_mode': 'cluster', 'worker_id': original['worker_id'], 'device_ids': [],
            })
            self.assertTrue(response.ok, response.text())
            self.goto_shell(page)
            page.evaluate("""() => {
                GmsPageRefresh.tabs.writeState('gms_host_workspace', {layout:'quad', panes:[]});
                GmsPageRefresh.tabs.writeState('gms_terminal_workspace', {layout:'horizontal', panes:[]});
                gmsWritePrivateStorage('gms_workspace_paint_scope', 'cluster', true);
                location.hash = 'desktop';
            }""")
            page.route('**/static/js/shell/shell-runtime.js?*', lambda route: held.append(route))
            page.reload(wait_until='commit')
            page.wait_for_function("document.readyState === 'interactive'")
            self.assertEqual(len(held), 1)
            expect(page.locator('html')).to_have_attribute('data-initial-workspace-scope', 'cluster')
            expect(page.locator('html')).to_have_attribute('data-workspace-paint-scope', 'cluster')
            expect(page.locator('#host-layout-tabs')).to_be_visible()
            expect(page.locator('#page-desktop .host-workspace-mode-pending')).to_be_hidden()
            for group_id, value in (('host-layout-tabs', 'quad'), ('terminal-layout-tabs', 'horizontal')):
                group = page.locator('#' + group_id)
                expect(group).to_have_attribute('data-tab-state-selected', value)
                self.assertEqual(group.locator('[aria-pressed="true"]').get_attribute('data-a0'), value)
                self.assertTrue(group.evaluate('node => node.inert'))
            expect(page.locator('#host-workspace-grid')).to_be_visible()
            expect(page.locator('#host-workspace-grid iframe')).to_have_count(0)
            held.pop().continue_()
            page.wait_for_load_state('domcontentloaded')
        finally:
            for route in held:
                route.abort()
            try:
                restored = page.request.patch(f'{self.base_url}/api/users/workspace-context',
                    data={key: value for key, value in original.items() if key != 'updated_at'})
                self.assertTrue(restored.ok, restored.text())
            finally:
                page.close()
