"""Shell startup, page navigation and refresh lifecycle."""

import json
import os
import re
from pathlib import Path

from tests.runtime_ui.harness import REPO_ROOT, RuntimeUiHarness, expect


class RuntimeNavigationTests(RuntimeUiHarness):

    def test_shared_dialog_title_supports_native_text_selection(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("ModalManager.open('confirm-modal')")
            title = page.locator('#confirm-title')
            self.assert_native_text_selection(page, title)
            self.assert_native_text_selection(page, page.locator('#confirm-message'))
            expect(page.locator('#confirm-modal')).to_be_visible()
            page.locator('#confirm-modal .modal-close').click()
            expect(page.locator('#confirm-modal')).to_be_hidden()
        finally:
            page.close()

    def test_inactive_view_never_falls_back_to_document_scope(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""() => {
                switchPage('notes');
                const lifecycle = GmsPageLifecycle;
                lifecycle.activateView('notes', 'contract-a');
                const first = lifecycle.viewSignalFor('notes', 'contract-a');
                lifecycle.activateView('notes', 'contract-b');
                const second = lifecycle.viewSignalFor('notes', 'contract-b');
                const firstCancelled = first.aborted && !second.aborted;
                switchPage('users');
                return [firstCancelled, second.aborted,
                    lifecycle.viewSignalFor('notes', 'contract-b').aborted,
                    GmsDocumentAbort.signal.aborted];
            }""")
            self.assertEqual(result, [True, True, True, False])
        finally:
            page.close()

    def test_page_scope_and_explicit_signal_both_cancel_request(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""async () => {
                const original = window.GmsPageLifecycle;
                const results = [];
                try {
                    for (const source of ['page', 'caller']) {
                        const pageController = new AbortController();
                        const caller = new AbortController();
                        window.GmsPageLifecycle = {signalFor: () => pageController.signal};
                        const promise = GmsApi.requestJson('/api/probe', {
                            page: 'notes', signal: caller.signal,
                            transport: async (_url, {signal}) => {
                                (source === 'page' ? pageController : caller).abort();
                                return {ok: true, json: async () => ({success: true}), signal};
                            },
                        });
                        try {
                            await promise;
                            results.push(false);
                        } catch (error) {
                            results.push(error.name === 'AbortError');
                        }
                    }
                } finally {
                    window.GmsPageLifecycle = original;
                }
                return results;
            }""")
            self.assertEqual(result, [True, True])
        finally:
            page.close()


    def test_knowledge_tabs_and_external_source_refresh(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            calls = []
            deny = [False]
            submitted = []
            coverage_calls = []

            def sources(route):
                calls.append(route.request.method)
                if route.request.method == 'POST':
                    submitted.append(route.request.post_data_json)
                    route.fulfill(json={'success': True, 'data': {'id': 'new', 'sync': {'status': 'ready'}}})
                    return
                if deny[0]:
                    route.fulfill(status=403, json={
                        'detail': {'message': 'Elevation required', 'elevation_required': True},
                    })
                else:
                    route.fulfill(json={'success': True, 'data': {'sources': [{
                        'id': 'cdd16', 'name': 'Android 16 CDD',
                        'url': 'https://source.android.com/docs/compatibility/16/android-16-cdd',
                        'android_version': 16, 'indexed_count': 4441, 'enabled': True,
                        'revision': 'revision16', 'synced_at': '', 'error': '',
                    }]}})

            def coverage(route):
                coverage_calls.append(route.request.url)
                route.fulfill(json={'success': True, 'data': {}})

            page.route('**/api/knowledge/external/web-sources', sources)
            page.route('**/api/gms-update-center/requirements/coverage', coverage)
            page.evaluate("switchPage('notes', null)")
            page.wait_for_function('kbState.initialized')
            root = page.locator('#page-notes')
            personal = root.locator('[data-kb-view="personal"]')
            external = root.locator('[data-kb-view="external"]')
            panel = root.locator('[data-kb-external]')
            expect(root.locator('.page-header-actions .users-view-tabs')).to_have_count(1)
            expect(personal).to_have_attribute('aria-selected', 'true')
            expect(panel).to_be_hidden()
            group = root.locator('.page-header-actions .users-view-tabs')
            def assert_tabs_geometry():
                bounds = group.evaluate("""group => {
                    const g = group.getBoundingClientRect();
                    const tabs = [...group.querySelectorAll('[role=tab]')].map(el => el.getBoundingClientRect());
                    const style = getComputedStyle(group);
                    return {display: style.display, count: tabs.length, height: g.height,
                        expectedHeight: parseFloat(style.getPropertyValue('--ui-control-height-dense')),
                        aligned: tabs.every(tab => Math.abs(tab.top - tabs[0].top) <= 1),
                        ordered: tabs.slice(1).every((tab, i) => tabs[i].right <= tab.left + 1),
                        contained: tabs.every(tab => tab.top >= g.top - 1 && tab.bottom <= g.bottom + 1 &&
                                                    tab.left >= g.left - 1 && tab.right <= g.right + 1)};
                }""")
                self.assertEqual(bounds["display"], "flex", bounds)
                self.assertEqual(bounds["count"], 3)
                self.assertAlmostEqual(bounds["height"], bounds["expectedHeight"], delta=1)
                self.assertTrue(bounds["aligned"] and bounds["ordered"] and bounds["contained"], bounds)
            assert_tabs_geometry()
            page.evaluate("""() => {
                window.originalElevation = requestElevatedAccess;
                window.originalUser = state.currentUser;
                window.originalElevated = state.elevated;
                state.currentUser = {...state.currentUser, role: 'user'};
                state.elevated = false;
                window.requestElevatedAccess = async () => false;
            }""")
            external.click()
            expect(page.locator('#toast')).to_contain_text('已取消管理员验证')
            self.assertEqual(calls, [])
            self.assertEqual(coverage_calls, [])
            personal.click()
            page.evaluate("""() => {
                state.currentUser = originalUser;
                state.elevated = originalElevated;
                window.requestElevatedAccess = originalElevation;
            }""")
            external.click()
            assert_tabs_geometry()
            self.assertGreaterEqual(panel.locator('[data-kb-source-form]').bounding_box()['y'],
                                    group.bounding_box()['y'] + group.bounding_box()['height'] - 1)
            expect(external).to_have_class(re.compile(r'\bactive\b'))
            expect(external).to_have_attribute('aria-selected', 'true')
            expect(personal).to_have_attribute('aria-selected', 'false')
            expect(root.locator('.kb-layout')).to_be_hidden()
            expect(panel.locator('[data-kb-sources]')).to_contain_text('Android 16 CDD')
            expect(panel.locator('[data-kb-status]')).to_have_count(0)
            expect(panel.locator('form [data-kb-refresh]')).to_be_visible()
            expect(panel.locator('[data-kb-refresh]')).to_be_enabled()
            expect(panel.locator('form [name="kind"], form [name="license"], form [name="android_version"]')).to_have_count(0)
            expect(panel.locator('[data-kb-reset]')).to_be_hidden()
            expect(panel.locator('[data-kb-sources]')).to_contain_text('GMS Certification Requirements')
            table = panel.locator('.kb-source-table')
            expect(table.locator('colgroup col')).to_have_count(6)
            expect(table.locator('tbody tr').first.locator('td').nth(3)).to_have_text('4441')
            geometry = table.evaluate("""table => {
                const headers = [...table.tHead.rows[0].cells];
                return [...table.tBodies[0].rows].flatMap(row => [...row.cells].map((cell, index) => {
                    const head = headers[index];
                    const a = head.getBoundingClientRect();
                    const b = cell.getBoundingClientRect();
                    const style = getComputedStyle(cell);
                    return {
                        aligned: Math.abs(a.x - b.x) < 1 && Math.abs(a.width - b.width) < 1,
                        headerAligned: getComputedStyle(head).textAlign === (index < 2 ? 'left' : 'center'),
                        cellAligned: style.textAlign === (index < 2 ? 'left' : index === 5 ? 'right' : 'center'),
                        noWrap: style.whiteSpace === 'nowrap',
                        clipped: style.overflowX === 'hidden' && style.textOverflow === 'ellipsis',
                        compact: index !== 2 || b.width <= 80,
                        actionsFit: index !== 5 || cell.firstElementChild.scrollWidth <= cell.firstElementChild.clientWidth + 1,
                    };
                }));
            }""")
            for cell in geometry:
                self.assertTrue(all(cell.values()), cell)
            url_cell = table.locator('tbody tr').first.locator('td').nth(1)
            expect(url_cell).to_have_attribute('title', 'https://source.android.com/docs/compatibility/16/android-16-cdd')
            form = panel.locator('form')
            url = 'https://source.android.com/docs/compatibility/17/android-17-cdd'
            form.locator('[name="url"]').fill(url)
            form.locator('[data-kb-submit]').click()
            expect(form.locator('[name="url"]')).to_have_value('')
            expect(form.locator('[data-kb-submit]')).to_be_enabled()
            self.assertEqual(submitted[-1], {'url': url, 'name': ''})
            form.locator('[name="url"]').fill(url)
            form.locator('[name="name"]').fill('手写名称')
            form.locator('[data-kb-submit]').click()
            expect(form.locator('[name="url"]')).to_have_value('')
            expect(form.locator('[data-kb-submit]')).to_be_enabled()
            self.assertEqual(submitted[-1], {'url': url, 'name': '手写名称'})
            authorized_coverage_calls = len(coverage_calls)
            deny[0] = True
            page.evaluate('window.requestElevatedAccess = async () => false')
            panel.locator('[data-kb-refresh]').click()
            expect(page.locator('#toast')).to_contain_text('已取消管理员验证')
            expect(panel.locator('[data-kb-sources]')).to_contain_text('Android 16 CDD')
            expect(panel).not_to_contain_text('HTTP 403')
            expect(panel.locator('[data-kb-refresh]')).to_be_enabled()
            self.assertEqual(len(coverage_calls), authorized_coverage_calls)
            deny[0] = False
            panel.locator('[data-kb-refresh]').click()
            expect(panel.locator('[data-kb-refresh]')).to_be_enabled()
            self.assertGreaterEqual(len(calls), 3)
            personal.click()
            expect(personal).to_have_attribute('aria-selected', 'true')
            expect(personal).to_have_class(re.compile(r'\bactive\b'))
            expect(external).to_have_attribute('aria-selected', 'false')
            expect(panel).to_be_hidden()
            expect(root.locator('.kb-layout')).to_be_visible()
        finally:
            page.close()

    def test_vpn_proxy_builtin_card_opens_management_panel_once(self):
        page = self.new_page()
        try:
            # Existing localStorage data must not prevent newly added built-ins
            # from appearing, nor should refreshing duplicate them.
            page.add_init_script("""
                localStorage.setItem('gms_utility_tools_categories:user%3Aui-admin', JSON.stringify({
                    '常用工具': [{icon: '📦', title: '已有工具', tool_id: 'existing-tool'}],
                    '测试工具': []
                }));
                localStorage.removeItem('gms_utility_tools_hidden_builtins:user%3Aui-admin');
            """.replace("user%3Aui-admin", "user%3A" + page.request.get(self.base_url + "/api/auth/status").json()["user"]["id"]))
            self.goto_shell(page)
            page.evaluate("switchPage('tools', null)")
            card = page.locator(
                '#ut-grid .tool-card[data-tools-action="builtin-open"]'
                '[data-builtin-action="openVpnProxyPanel"]'
            )
            expect(card).to_have_count(1)
            expect(card.locator('.tool-title')).to_have_text('vpn-proxy')
            self.assertIn('VPN HTTP/HTTPS', card.get_attribute('title') or '')
            self.assertIn('已有工具', page.locator('#ut-grid').inner_text())

            page.route('**/api/tools/vpn-proxy/status', lambda route: route.fulfill(
                status=200, content_type='application/json',
                body=json.dumps({'success': True, 'data': {
                    'installed': True,
                    'services': {'proxy': 'active', 'firewall': 'active',
                                 'stats': 'active', 'installer': 'active'},
                    'config': {'proxy_url': 'http://proxy.test:7897',
                               'installer_enabled': True, 'allowed_clients': []},
                    'clients': {'connected': [], 'recent': [],
                                'sources': {'connections': True, 'access_log': True}},
                    'install': {'linux': 'echo linux', 'windows': 'echo windows'},
                    'stats_error': None,
                }})
            ))
            page.evaluate("() => { window.open = () => { throw Error('unexpected external tab'); }; }")
            card.click()
            expect(page.locator('#vpn-proxy-modal')).to_have_class(re.compile('show'))
            expect(page.locator('#vpn-proxy-status')).to_contain_text('运行中')
            expect(page.locator('#vpn-proxy-linux-command')).to_have_value('echo linux')
            page.locator('#vpn-proxy-close').click()
            expect(page.locator('#vpn-proxy-modal')).not_to_have_class(re.compile('show'))

            page.evaluate("ut_loadToolsList(); ut_loadToolsList();")
            expect(card).to_have_count(1)
            expect(card.locator('button[data-tools-action="hide-builtin"]')).to_have_count(1)
            # Hide persists; built-in reconciliation must respect user's choice.
            card.locator('button[data-tools-action="hide-builtin"]').click()
            page.evaluate("ut_loadToolsList()")
            expect(card).to_have_count(0)
        finally:
            page.close()

    def test_deleted_report_category_survives_refresh_and_manual_readd(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                window.gmsWritePrivateStorage('gms_utility_tools_categories', JSON.stringify({
                    '报告工具': [{icon: '📅', title: '周报总结',
                                  builtin_id: 'builtin-weekly-report'}],
                    '测试工具': []
                }));
                window.gmsRemovePrivateStorage('gms_utility_tools_hidden_categories');
                window.gmsRemovePrivateStorage('gms_utility_tools_hidden_builtins');
                ut_loadToolsList();
                switchPage('tools', null);
            }""")
            report = page.locator('#ut-grid .category-section[data-category="报告工具"]')
            expect(report).to_have_count(1)

            page.evaluate("() => { window.showConfirmDialog = async () => true; }")
            page.evaluate("ut_deleteCategory('报告工具')")
            expect(report).to_have_count(0)
            hidden = page.evaluate(
                "() => JSON.parse(window.gmsReadPrivateStorage('gms_utility_tools_hidden_categories'))"
            )
            self.assertIn('报告工具', hidden)

            page.evaluate("ut_loadToolsList(); ut_loadToolsList();")
            expect(report).to_have_count(0)
            page.reload()
            page.evaluate("switchPage('tools', null)")
            expect(page.locator('#ut-grid .category-section[data-category="测试工具"]')).to_be_visible()
            expect(report).to_have_count(0)
            self.assertNotIn('报告工具', page.evaluate(
                "() => Object.keys(JSON.parse(window.gmsReadPrivateStorage('gms_utility_tools_categories')))"
            ))

            # Recreating the name explicitly restores the built-in card.
            page.evaluate("""() => {
                ut_editingCategory = null;
                document.getElementById('ut-category-name').value = '报告工具';
                document.getElementById('ut-category-icon').value = '📅';
                ut_saveCategory();
            }""")
            expect(report).to_have_count(1)
            expect(report.locator('.tool-title')).to_contain_text('周报总结')
            page.reload()
            page.evaluate("switchPage('tools', null)")
            expect(report).to_have_count(1)
        finally:
            page.close()

    def test_vpn_proxy_identity_review_requires_explicit_action(self):
        page = self.new_page()
        fingerprint = "abcdef01" * 8
        state = "pending"
        reviews = []

        def identities(route):
            nonlocal state
            if route.request.method == "POST":
                body = route.request.post_data_json
                reviews.append(body)
                state = {"approve": "registered", "revoke": "blocked", "unblock": "pending",
                         "reject": "blocked"}[body["action"]]
                route.fulfill(json={"success": True, "data": {}})
                return
            row = {"client_id": fingerprint, "status": state, "source_ip": "192.0.2.10",
                   "last_seen": 1700000000, "current": state == "registered"}
            route.fulfill(json={"success": True, "data": {"items": [row]}})

        try:
            self.goto_shell(page)
            page.route("**/api/tools/vpn-proxy/status", lambda route: route.fulfill(
                json={"success": True, "data": {"installed": True, "services": {}}}))
            page.route("**/api/tools/vpn-proxy/identities", identities)
            page.evaluate("openVpnProxyPanel()")
            page.locator("#vpn-proxy-identities-details summary").click()
            page.locator("#vpn-proxy-identities-refresh").click()
            table = page.locator("#vpn-proxy-identities")
            expect(table).to_contain_text(fingerprint)
            page.evaluate("() => { window.showConfirmDialog = async () => false; }")
            table.get_by_role("button", name="批准").click()
            self.assertEqual(reviews, [])
            page.evaluate("() => { window.showConfirmDialog = async () => true; }")
            for label, action, result in (("批准", "approve", "已注册"), ("吊销", "revoke", "已屏蔽"),
                                          ("解除屏蔽", "unblock", "待审核"), ("拒绝", "reject", "已屏蔽")):
                table.get_by_role("button", name=label).click()
                expect(table).to_contain_text(result)
                self.assertEqual(reviews[-1], {"client_id": fingerprint, "action": action})
            self.assertEqual(len(reviews), 4)
            page.locator("#vpn-proxy-close").click()
            expect(table).not_to_contain_text(fingerprint)
        finally:
            page.close()

    def test_vpn_proxy_signed_deployment_copy_controls_follow_live_status(self):
        page = self.new_page()
        snapshot = {
            'installed': True,
            'services': {'proxy': 'active', 'installer': 'active'},
            'config': {'installer_enabled': True},
            'routing': {'available': True, 'mode': 'smart', 'revision': 'a' * 64},
            'install': {'linux': '', 'windows': ''},
        }
        fail = False

        def status(route):
            route.fulfill(status=503 if fail else 200, content_type='application/json',
                          body=json.dumps({'success': not fail, 'data': snapshot}))

        try:
            self.goto_shell(page)
            page.route('**/api/tools/vpn-proxy/status', status)
            page.evaluate('openVpnProxyPanel()')
            ids = ('signed-policy-url', 'linux-command', 'windows-command')
            expect(page.locator('#vpn-proxy-install-state')).to_have_text('签名策略未确认，请先发布策略')
            for field in ids:
                expect(page.locator('#vpn-proxy-' + field)).to_have_value('')
                expect(page.locator('#vpn-proxy-' + field + '-copy')).to_be_disabled()
            snapshot['routing'].update(policy_version='7', signed_policy_url='http://proxy.internal:8089/policy.json')
            snapshot['install'] = {'linux': 'python3 client/mihomo-client.py service-install', 'windows': 'python.exe client/mihomo-client.py service-install'}
            page.evaluate('refreshVpnProxyPanel()')
            expect(page.locator('#vpn-proxy-install-state')).to_have_text('安装命令已就绪')
            for field in ids:
                expect(page.locator('#vpn-proxy-' + field + '-copy')).to_be_enabled()
            fail = True
            page.evaluate('refreshVpnProxyPanel()')
            expect(page.locator('#vpn-proxy-install-state')).to_have_text('状态读取失败，安装命令未确认')
            for field in ids:
                expect(page.locator('#vpn-proxy-' + field)).to_have_value('')
                expect(page.locator('#vpn-proxy-' + field + '-copy')).to_be_disabled()
        finally:
            page.close()

    def test_vpn_proxy_client_access_controls_allow_reenable_after_disconnect(self):
        page = self.new_page()
        disabled = set()
        requests = []

        def status(route):
            connected = [] if disabled else [
                {'client': '172.16.14.66', 'connections': 2,
                 'network': '172.16.14.0/24'}
            ]
            route.fulfill(status=200, content_type='application/json',
                          body=json.dumps({'success': True, 'data': {
                              'installed': True,
                              'services': {'proxy': 'active', 'firewall': 'active',
                                           'stats': 'active', 'installer': 'active'},
                              'config': {'proxy_url': 'http://proxy.test:7897',
                                         'allowed_clients': ['172.16.14.0/24']},
                              'client_access': {'available': True,
                                                'disabled': sorted(disabled),
                                                'error': None},
                              'client_rows': [{'client': '172.16.14.66', 'kind': 'ip',
                                               'connections': 0 if disabled else 2,
                                               'networks': ['172.16.14.0/24'],
                                               'access': 'disabled' if disabled else 'allowed',
                                               'can_toggle': True}],
                              'clients': {'connected': connected, 'recent': [],
                                          'sources': {'connections': True,
                                                      'access_log': True}},
                              'install': {'linux': '', 'windows': ''},
                              'stats_error': None,
                          }}))

        def control(route):
            request = json.loads(route.request.post_data)
            requests.append(request)
            if request['action'] == 'disable':
                disabled.add(request['client'])
            elif request['action'] == 'enable':
                disabled.discard(request['client'])
            route.fulfill(status=200, content_type='application/json',
                          body=json.dumps({'success': True, 'data': request}))

        try:
            self.goto_shell(page)
            page.route('**/api/tools/vpn-proxy/status', status)
            page.route('**/api/tools/vpn-proxy/client-control', control)
            page.evaluate('() => { window.showConfirmDialog = async () => true; }')
            page.evaluate('openVpnProxyPanel()')
            row = page.locator('#vpn-proxy-clients tr').filter(
                has_text='172.16.14.66'
            )
            expect(row).to_have_count(1)
            row.get_by_role('button', name='禁用').click()
            expect(row.locator('.vpn-proxy-client-state')).to_have_text('已禁用')
            expect(row.get_by_role('button', name='启用')).to_be_enabled()
            self.assertEqual(requests[-1], {'client': '172.16.14.66',
                                            'action': 'disable'})
            # The disabled client has no TCP connections, yet remains listed.
            self.assertEqual(row.locator('td').nth(1).inner_text(), '0')
            row.get_by_role('button', name='启用').click()
            expect(row.locator('.vpn-proxy-client-state')).to_have_text('允许访问')
            self.assertEqual(requests[-1]['action'], 'enable')
        finally:
            page.close()

    def test_tools_pages_keep_long_lists_scrollable_after_repeated_navigation(self):
        page = self.new_page()
        try:
            page.add_init_script("""
                const tools = Array.from({length: 80}, (_, index) => ({
                    icon: '🔧', title: `Layout ${index}`, url: 'https://example.test/'
                }));
                for (const key of ['gms_tools_categories:user%3Aui-admin', 'gms_utility_tools_categories:user%3Aui-admin']) {
                    localStorage.setItem(key, JSON.stringify({'Layout test': tools}));
                }
            """.replace("user%3Aui-admin", "user%3A" + page.request.get(self.base_url + "/api/auth/status").json()["user"]["id"]))
            self.goto_shell(page)
            for kind in ("websites", "tools", "websites", "tools"):
                with self.subTest(page=kind):
                    page.evaluate("kind => switchPage(kind, null)", kind)
                    host = page.locator(f'[data-tools-page="{kind}"]')
                    expect(host.locator('.tool-card').nth(79)).to_be_attached()
                    geometry = host.evaluate("""host => {
                        const scroll = host.querySelector('.tools-scroll');
                        const footer = host.querySelector('.tools-footer');
                        const page = host.closest('.page-content');
                        scroll.scrollTop = scroll.scrollHeight;
                        return {
                            clientHeight: scroll.clientHeight,
                            scrollHeight: scroll.scrollHeight,
                            scrollTop: scroll.scrollTop,
                            footerBottom: footer.getBoundingClientRect().bottom,
                            pageBottom: page.getBoundingClientRect().bottom,
                        };
                    }""")
                    self.assertGreater(geometry['clientHeight'], 0)
                    self.assertGreater(geometry['scrollHeight'], geometry['clientHeight'])
                    self.assertGreater(geometry['scrollTop'], 0)
                    self.assertLessEqual(geometry['footerBottom'], geometry['pageBottom'])
                    self.assertEqual(host.locator('.tools-footer').count(), 1)
                    self.assertEqual(page.locator(f'#page-{kind} .tools-header-add').count(), 0)
                    host.locator('.tools-footer .tools-add-category').click()
                    modal = page.locator('#ut-category-modal' if kind == 'tools' else '#category-modal')
                    expect(modal).to_have_class(re.compile(r"show"))
                    page.keyboard.press('Escape')
                    expect(modal).not_to_have_class(re.compile(r"show"))
            self.assertEqual(page.locator('#tools-grid').count(), 1)
            self.assertEqual(page.locator('#ut-grid').count(), 1)
        finally:
            page.close()

    def test_tools_and_websites_allow_scrolling_to_fourth_group_with_bottom_action(self):
        """Every category stays reachable while the bottom add action remains visible."""
        page = self.new_page()
        try:
            page.set_viewport_size({"width": 1792, "height": 856})
            page.add_init_script("""
                const data = {
                    '测试工具': Array.from({length: 7}, (_, i) => ({
                        icon: '✅', title: `Test ${i}`, url: 'https://example.test/'
                    })),
                    'Gerrit工具': [{icon:'📦',title:'Gerrit',url:'https://example.test/'}],
                    '烧写工具': [{icon:'🔥',title:'Flash',url:'https://example.test/'}],
                    '报告工具': [{icon:'📊',title:'Report',url:'https://example.test/'}]
                };
                for (const key of ['gms_tools_categories:user%3Aui-admin', 'gms_utility_tools_categories:user%3Aui-admin'])
                    localStorage.setItem(key, JSON.stringify(data));
            """.replace("user%3Aui-admin", "user%3A" + page.request.get(self.base_url + "/api/auth/status").json()["user"]["id"]))
            self.goto_shell(page)
            for kind in ('tools', 'websites'):
                page.evaluate("kind => switchPage(kind, null)", kind)
                host = page.locator(f'[data-tools-page="{kind}"]')
                sections = host.locator('.category-section')
                # Both pages initialize lazily; wait for the category grid
                # to be populated instead of asserting during navigation.
                page.wait_for_function(
                    "kind => document.querySelector(`[data-tools-page=\"${kind}\"]`)"
                    "?.querySelectorAll('.category-section').length >= 4",
                    arg=kind,
                )
                self.assertGreaterEqual(sections.count(), 4)
                geometry = host.evaluate("""host => {
                    const element = host.querySelectorAll('.category-section')[3];
                    element.scrollIntoView({block: 'end'});
                    const scroll = host.querySelector('.tools-scroll').getBoundingClientRect();
                    const last = element.getBoundingClientRect();
                    const footer = host.querySelector('.tools-footer').getBoundingClientRect();
                    return {
                        visibleBottom: scroll.bottom,
                        fourthBottom: last.bottom,
                        visibleTop: scroll.top,
                        fourthTop: last.top,
                        footerTop: footer.top,
                        footerBottom: footer.bottom,
                        hostBottom: host.getBoundingClientRect().bottom
                    };
                }""")
                self.assertGreaterEqual(geometry['fourthTop'], geometry['visibleTop'] - 2)
                self.assertLessEqual(geometry['fourthBottom'], geometry['visibleBottom'] + 2)
                self.assertGreaterEqual(geometry['footerTop'], geometry['visibleBottom'])
                self.assertLessEqual(geometry['footerBottom'], geometry['hostBottom'] + 2)
        finally:
            page.close()

    def test_repeated_category_initialization_binds_each_node_once(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""() => {
                const section = document.createElement('section');
                section.className = 'category-section';
                const calls = [];
                const original = section.addEventListener.bind(section);
                section.addEventListener = (type, listener, options) => {
                    calls.push(type);
                    original(type, listener, options);
                };
                document.body.append(section);
                initDragAndDrop();
                initDragAndDrop();
                switchPage('websites', null);
                switchPage('test', null);
                switchPage('websites', null);
                initDragAndDrop();
                section.remove();
                return calls;
            }""")
            self.assertEqual(sorted(result), ['dragend', 'dragover', 'dragstart', 'drop'])
        finally:
            page.close()

    def test_hard_reload_layout_and_knowledge_requests_do_not_wait_for_client_config(self):
        page = self.new_page()
        pending_config = []
        knowledge_requests = []
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('notes')")
            page.route("**/api/config/client", lambda route: pending_config.append(route))
            def load_spaces(route):
                knowledge_requests.append(route.request.url)
                route.fulfill(json={"success": True, "data": {"spaces": []}})
            page.route("**/api/knowledge/spaces", load_spaces)
            cdp = page.context.new_cdp_session(page)
            with page.expect_event("domcontentloaded"):
                cdp.send("Page.reload", {"ignoreCache": True})
            expect(page.locator("#page-notes")).to_have_class(re.compile(r"active"))
            expect(page.locator("#page-notes")).to_have_attribute("data-layout-state", "ready")
            for _ in range(100):
                if pending_config and knowledge_requests:
                    break
                page.wait_for_timeout(100)
            self.assertTrue(pending_config, "Client configuration must still be blocked")
            self.assertTrue(knowledge_requests, "Knowledge initialization must start before configuration returns")
            page.wait_for_function("state.authReady === true")
            for route in pending_config:
                route.continue_()
        finally:
            page.close()

    def test_all_shell_layouts_use_the_same_activation_and_dispose_contract(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""() => {
                const pages = Object.keys(PAGE_TITLES).filter(name =>
                    !document.getElementById('page-' + name).querySelector('.embedded-frame-shell'));
                const signals = [];
                let disposed = 0;
                for (let cycle = 0; cycle < 100; cycle++) {
                    const name = pages[cycle % pages.length];
                    switchPage(name);
                    const root = document.getElementById('page-' + name);
                    if (root.dataset.layoutState !== 'ready') throw Error('layout not ready: ' + name);
                    const signal = GmsPageLifecycle.signalFor(name);
                    if (signal.aborted) throw Error('active scope aborted');
                    GmsPageLifecycle.onDispose(name, () => disposed++);
                    signals.push(signal);
                }
                GmsPageLifecycle.cancel();
                return {pages: pages.length, scopes: new Set(signals).size,
                        disposed, allCancelled: signals.every(signal => signal.aborted)};
            }""")
            self.assertEqual(result, {"pages": 15, "scopes": 100, "disposed": 100, "allCancelled": True})
        finally:
            page.close()

    def test_all_22_pages_hard_reload_layout_measurements(self):
        """Record real Chromium cold-cache layout timing, without inventing LAN results."""
        page = self.new_page()
        evidence = []
        try:
            self.goto_shell(page)
            pages = self.visible_sidebar_pages(page)
            self.assertEqual(len(set(pages)), 22)
            cdp = page.context.new_cdp_session(page)
            page.add_init_script("""(() => {
                const record = () => {
                    const root = document.querySelector('.page-content.active[data-layout-state="ready"]');
                    if (!root || window.__layoutMeasurement) return;
                    requestAnimationFrame(() => {
                        if (window.__layoutMeasurement || !root.classList.contains('active')) return;
                        const rect = (root.querySelector('.page-header-row') || root).getBoundingClientRect();
                        if (!rect.width || !rect.height) return;
                        window.__layoutMeasurement = {page: root.id.slice(5),
                            elapsedMs: performance.now(),
                            fixed: {x: rect.x, y: rect.y, width: rect.width, height: rect.height}};
                    });
                };
                const observer = new MutationObserver(record);
                observer.observe(document, {subtree: true, childList: true,
                    attributes: true, attributeFilter: ['class', 'data-layout-state']});
                document.addEventListener('DOMContentLoaded', record, {once: true});
            })();""")
            for name in pages:
                with self.subTest(page=name):
                    self.show_all_sidebar_pages(page)
                    page.evaluate("name => switchPage(name)", name)
                    with page.expect_event("domcontentloaded"):
                        cdp.send("Page.reload", {"ignoreCache": True})
                    page.wait_for_function(
                        "name => window.__layoutMeasurement?.page === name", arg=name
                    )
                    sample = page.evaluate("window.__layoutMeasurement")
                    sample["targetMs"] = 500
                    sample["withinTarget"] = sample["elapsedMs"] <= sample["targetMs"]
                    self.close_initial_modals(page)
                    page.wait_for_timeout(500)
                    sample["after"] = page.evaluate("""name => {
                        const root = document.getElementById('page-' + name);
                        const rect = (root.querySelector('.page-header-row') || root).getBoundingClientRect();
                        return {x: rect.x, y: rect.y, width: rect.width, height: rect.height};
                    }""", name)
                    sample["initState"] = page.locator("#page-" + name).get_attribute("data-init-state")
                    sample["fixedDeltaPx"] = max(
                        abs(sample["fixed"][key] - sample["after"][key])
                        for key in ("x", "y", "width", "height")
                    )
                    evidence.append(sample)
                    self.assertGreater(sample["fixed"]["width"], 0)
                    self.assertLessEqual(sample["fixedDeltaPx"], 1, sample)
            self.assertEqual(len(evidence), 22)
        finally:
            print("PAGE_LAYOUT_MEASUREMENTS=" + json.dumps(evidence, ensure_ascii=False))
            target = os.environ.get("GMS_UI_PREVIEW_DIR")
            if target:
                folder = Path(target)
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "page-load-lifecycle.json").write_text(
                    json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            page.close()

    def test_sidebar_pages_switch_without_runtime_errors(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            pages = page.locator(".sidebar-item[data-page]").evaluate_all(
                "(items) => items.map(item => item.dataset.page)"
            )
            for page_name in pages:
                self.show_all_sidebar_pages(page)
                page.evaluate('(name) => window.switchPage(name, null)', page_name)
                expect(page.locator(f"#page-{page_name}")).to_have_class(re.compile(r"active"))
            self.assertEqual(page_errors, [])
        finally:
            page.close()

    def test_shell_boot_does_not_touch_inactive_page_endpoints(self):
        """Lazy activation: 未激活页面的端点在启动期必须零请求。

        '文件拆开了'不等于'运行生命周期
        拆开了'。shell 启动落在非 websites 页面时，websites 的 load/save
        端点都不应被触碰；set-username 在已有本地缓存时也不再重复登记。
        """
        page = self.new_page()
        blocked_paths = []
        page.on(
            "request",
            lambda request: blocked_paths.append(request.url)
            if any(
                marker in request.url
                for marker in (
                    "/api/websites/",
                    "/api/reports/weekly-report/",
                    "/api/opengrok/",
                )
            )
            else None,
        )
        try:
            page.add_init_script(
                """
                localStorage.setItem('gms_username_127.0.0.1', 'smoke-user');
                localStorage.setItem('gms_current_page', 'test');
                """
            )
            self.goto_shell(page)
            page.wait_for_timeout(800)
            self.assertEqual(
                [p for p in blocked_paths if "/api/websites/" in p],
                [],
                "inactive websites page was contacted during shell boot",
            )
        finally:
            page.close()

    def test_websites_init_never_posts_to_server(self):
        """Initialization and defaults are local; only user mutations may sync."""
        page = self.new_page()
        save_requests = []
        page.on(
            "request",
            lambda request: save_requests.append(request.url)
            if request.method == "POST" and request.url.endswith("/api/websites/save")
            else None,
        )
        try:
            page.route('**/api/websites/load', lambda route: route.fulfill(json={'success': True, 'tools': {}}))
            page.add_init_script(
                """
                localStorage.removeItem('gms_tools_categories:user%3Aui-admin');
                localStorage.setItem('gms_tools_categories:user%3Aui-admin', JSON.stringify({
                    'My category': [{ icon: '🧪', title: 'My Tool', url: 'https://example.test' }]
                }));
                localStorage.setItem('gms_tools_list', JSON.stringify([
                    { icon: '🧪', title: 'Unscoped legacy secret', url: 'https://example.test' }
                ]));
                """.replace("user%3Aui-admin", "user%3A" + page.request.get(self.base_url + "/api/auth/status").json()["user"]["id"]))
            self.goto_shell(page)
            page.evaluate("(name) => window.switchPage(name, null)", "websites")
            expect(page.locator("#page-websites")).to_have_class(re.compile(r"active"))
            expect(page.locator('#tools-grid')).to_contain_text('My Tool')
            expect(page.locator('#tools-grid')).not_to_contain_text('Unscoped legacy secret')
            self.assertEqual(
                save_requests,
                [],
                "websites page init performed a server write request",
            )
        finally:
            page.close()

    def test_client_identity_initialization_waits_for_explicit_host_registration(self):
        page = self.new_page()
        mutations = []
        page.on("request", lambda request: mutations.append(request.url)
                if request.method == "POST" and request.url.rsplit("/", 1)[-1] in {"detect", "set-username"} else None)
        try:
            page.goto(self.base_url, wait_until="domcontentloaded")
            expect(page.locator("#username-detect-modal")).to_be_visible()
            self.assertEqual(mutations, [])
        finally:
            page.close()

    def test_sidebar_page_transitions_do_not_create_large_layout_shifts(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate(
                """() => {
                  window.__navigationLayoutShifts = [];
                  window.__navigationLayoutShiftObserver = new PerformanceObserver(list => {
                    list.getEntries().forEach(entry => {
                      if (!entry.hadRecentInput) {
                        window.__navigationLayoutShifts.push({
                          value: entry.value,
                          sources: entry.sources.map(source =>
                            source.node && (source.node.id || source.node.className || source.node.tagName)
                          ),
                        });
                      }
                    });
                  });
                  window.__navigationLayoutShiftObserver.observe({type: 'layout-shift'});
                }"""
            )
            for page_name in self.visible_sidebar_pages(page):
                with self.subTest(page=page_name):
                    self.show_all_sidebar_pages(page)
                    page.evaluate(
                        """name => {
                          window.__navigationLayoutShifts.length = 0;
                          switchPage(name, null);
                        }""",
                        page_name,
                    )
                    page.wait_for_timeout(450)
                    shifts = page.evaluate(
                        """() => ({
                          score: window.__navigationLayoutShifts.reduce(
                            (sum, entry) => sum + entry.value, 0
                          ),
                          entries: window.__navigationLayoutShifts,
                        })"""
                    )
                    self.assertLess(shifts["score"], 0.05, shifts)
        finally:
            page.close()

    def test_lazy_frames_use_stable_loading_surface_and_do_not_reload_on_revisit(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            frames = [
                ("gms-assistant", "#gms-assistant-frame"),
                ("automation", "#automation-frame"),
                ("cluster", "#cluster-frame"),
                ("redmine-agent", "#redmine-agent-frame"),
                ("gerrit-dashboard", "#gerrit-dashboard-frame"),
                ("architecture", "#architecture-iframe"),
            ]
            for page_name, selector in frames:
                with self.subTest(page=page_name):
                    loading = page.evaluate(
                        """([pageName, selector]) => {
                          switchPage(pageName, null);
                          const frame = document.querySelector(selector);
                          const shell = frame.closest('.embedded-frame-shell');
                          const rect = shell.getBoundingClientRect();
                          return {
                            state: shell.dataset.frameState,
                            progressState: shell.dataset.frameProgress,
                            frameVisibility: getComputedStyle(frame).visibility,
                            loaderDisplay: getComputedStyle(
                              shell.querySelector('.embedded-frame-loading')
                            ).display,
                            skeletonDisplay: getComputedStyle(
                              shell.querySelector('.embedded-frame-skeleton')
                            ).display,
                            skeletonCards: shell.querySelectorAll(
                              '.embedded-frame-skeleton-card'
                            ).length,
                            skeletonPanels: shell.querySelectorAll(
                              '.embedded-frame-skeleton-panel'
                            ).length,
                            progressVisibility: getComputedStyle(
                              shell.querySelector('.embedded-frame-loading-chip')
                            ).visibility,
                            rect: {width: rect.width, height: rect.height},
                          };
                        }""",
                        [page_name, selector],
                    )
                    self.assertEqual(loading["state"], "loading", loading)
                    self.assertEqual(loading["progressState"], "hidden", loading)
                    self.assertEqual(loading["frameVisibility"], "hidden", loading)
                    self.assertEqual(loading["loaderDisplay"], "block", loading)
                    self.assertEqual(loading["skeletonDisplay"], "grid", loading)
                    self.assertEqual(loading["skeletonCards"], 4, loading)
                    self.assertEqual(loading["skeletonPanels"], 2, loading)
                    self.assertEqual(loading["progressVisibility"], "hidden", loading)
                    self.assertGreater(loading["rect"]["height"], 100, loading)

                    page.wait_for_function(
                        "selector => document.querySelector(selector).closest("
                        "'.embedded-frame-shell').dataset.frameState === 'ready'",
                        arg=selector,
                    )
                    # Surface-ready may precede the document's initial load
                    # (for example while an async chart script is pending).
                    page.wait_for_function(
                        "selector => document.querySelector(selector).dataset.documentLoaded === 'true'",
                        arg=selector,
                    )
                    ready = page.evaluate(
                        """selector => {
                          const frame = document.querySelector(selector);
                          const shell = frame.closest('.embedded-frame-shell');
                          const rect = shell.getBoundingClientRect();
                          window.__lazyFrameReloads = 0;
                          frame.addEventListener('load', () => {
                            window.__lazyFrameReloads += 1;
                          });
                          return {
                            frameVisibility: getComputedStyle(frame).visibility,
                            loaderDisplay: getComputedStyle(
                              shell.querySelector('.embedded-frame-loading')
                            ).display,
                            rect: {width: rect.width, height: rect.height},
                          };
                        }""",
                        selector,
                    )
                    self.assertEqual(ready["frameVisibility"], "visible", ready)
                    self.assertEqual(ready["loaderDisplay"], "none", ready)
                    self.assertAlmostEqual(
                        loading["rect"]["width"], ready["rect"]["width"], delta=1
                    )
                    self.assertAlmostEqual(
                        loading["rect"]["height"], ready["rect"]["height"], delta=1
                    )

                    page.evaluate("switchPage('test', null)")
                    page.evaluate("name => switchPage(name, null)", page_name)
                    page.wait_for_timeout(150)
                    self.assertEqual(page.evaluate("window.__lazyFrameReloads"), 0)
                    self.assertEqual(
                        page.locator(selector).evaluate(
                            "frame => frame.closest('.embedded-frame-shell').dataset.frameState"
                        ),
                        "ready",
                    )
        finally:
            page.close()

    def test_lazy_frame_reload_keeps_previous_surface_visible(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('cluster', null)")
            page.wait_for_function(
                "document.querySelector('#cluster-frame').closest("
                "'.embedded-frame-shell').dataset.frameState === 'ready'"
            )

            reloading = page.evaluate(
                """() => {
                  const frame = document.querySelector('#cluster-frame');
                  const shell = frame.closest('.embedded-frame-shell');
                  const previousText = frame.contentDocument.body.innerText;
                  setLazyFrameSource(frame, frame.getAttribute('src'));
                  const loader = shell.querySelector('.embedded-frame-loading');
                  return {
                    state: shell.dataset.frameState,
                    hasContent: shell.dataset.frameHasContent,
                    frameVisibility: getComputedStyle(frame).visibility,
                    loaderDisplay: getComputedStyle(loader).display,
                    loaderBackground: getComputedStyle(loader).backgroundColor,
                    skeletonDisplay: getComputedStyle(
                      loader.querySelector('.embedded-frame-skeleton')
                    ).display,
                    previousContentRetained:
                      previousText.length > 0
                      && frame.contentDocument.body.innerText === previousText,
                  };
                }"""
            )
            self.assertEqual(reloading["state"], "loading", reloading)
            self.assertEqual(reloading["hasContent"], "true", reloading)
            self.assertEqual(reloading["frameVisibility"], "visible", reloading)
            self.assertEqual(reloading["loaderDisplay"], "block", reloading)
            self.assertEqual(reloading["loaderBackground"], "rgba(0, 0, 0, 0)", reloading)
            self.assertEqual(reloading["skeletonDisplay"], "none", reloading)
            self.assertTrue(reloading["previousContentRetained"], reloading)
            page.wait_for_function(
                "document.querySelector('#cluster-frame').closest("
                "'.embedded-frame-shell').dataset.frameState === 'ready'"
            )
        finally:
            page.close()

    def test_lazy_frame_progress_text_is_deferred_until_load_is_slow(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            initial = page.evaluate(
                """() => {
                  const shell = document.createElement('div');
                  shell.className = 'embedded-frame-shell';
                  shell.dataset.frameState = 'loading';
                  const status = document.querySelector('#cluster-frame').closest('.embedded-frame-shell')
                    .querySelector('.embedded-frame-loading').cloneNode(true);
                  status.dataset.loadingText = '页面仍在准备中…';
                  const frame = document.createElement('iframe');
                  // Keep the synthetic frame pending so the delay can be
                  // observed without depending on network timing.
                  frame.setAttribute = () => {};
                  shell.append(status, frame);
                  document.body.appendChild(shell);
                  setLazyFrameSource(frame, '/held-frame');
                  window.__deferredFrameFixture = {shell, frame};
                  return {
                    state: shell.dataset.frameState,
                    progress: shell.dataset.frameProgress,
                    chipVisibility: getComputedStyle(
                      status.querySelector('.embedded-frame-loading-chip')
                    ).visibility,
                  };
                }"""
            )
            self.assertEqual(initial, {
                "state": "loading",
                "progress": "hidden",
                "chipVisibility": "hidden",
            })

            page.wait_for_function(
                "window.__deferredFrameFixture.shell.dataset.frameProgress === 'visible'"
            )
            visible = page.evaluate(
                """() => {
                  const {shell, frame} = window.__deferredFrameFixture;
                  const chip = shell.querySelector('.embedded-frame-loading-chip');
                  const orbit = shell.querySelector('.embedded-frame-skeleton');
                  const label = orbit.querySelector('.loading-orbit-text');
                  const snapshot = () => ({
                    progress: shell.dataset.frameProgress,
                    chipDisplay: getComputedStyle(chip).display,
                    orbitDisplay: getComputedStyle(orbit).display,
                    labelVisibility: getComputedStyle(label).visibility,
                    text: label.textContent,
                  });
                  const cold = snapshot();
                  const parent = document.createElement('div');
                  parent.className = 'page-content';
                  parent.dataset.layoutState = 'painted';
                  document.body.appendChild(parent);
                  parent.appendChild(shell);
                  shell.dataset.frameHasContent = 'true';
                  const painted = snapshot();
                  parent.dataset.layoutState = 'loading';
                  const retained = snapshot();
                  parent.remove();
                  delete window.__deferredFrameFixture;
                  return {cold, painted, retained};
                }"""
            )
            expected_orbit = {
                "progress": "visible",
                "chipDisplay": "none",
                "orbitDisplay": "grid",
                "labelVisibility": "visible",
                "text": "页面仍在准备中…",
            }
            self.assertEqual(visible["cold"], expected_orbit)
            self.assertEqual(visible["painted"], expected_orbit)
            self.assertEqual(visible["retained"]["chipDisplay"], "none")
            self.assertEqual(visible["retained"]["orbitDisplay"], "none")
        finally:
            page.close()

    def test_update_monitor_tab_survives_refresh(self):
        page = self.new_page()
        try:
            page.goto(
                f"{self.base_url}/gms-update-center",
                wait_until="domcontentloaded",
            )
            page.wait_for_function("typeof setTab === 'function'")
            page.evaluate("setTab('artifacts')")
            expect(page.locator('[data-tab="artifacts"]')).to_have_class(
                re.compile(r"\bactive\b")
            )

            page.reload(wait_until="domcontentloaded")
            page.wait_for_function("typeof setTab === 'function'")

            expect(page.locator('[data-tab="artifacts"]')).to_have_class(
                re.compile(r"\bactive\b")
            )
            self.assertEqual(page.evaluate("tab"), "artifacts")
            self.assertEqual(
                page.evaluate("window.gmsReadPrivateStorage('gms_update_center_tab', true)"),
                "artifacts",
            )
            self.assertIn("tab=artifacts", page.url)
        finally:
            page.close()

    def test_async_refreshes_keep_rendered_content_until_atomic_replacement(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            page.wait_for_function(
                "typeof loadTestReports === 'function' "
                "&& typeof loadSecurityAudit === 'function' "
                "&& typeof loadSuiteBrowserDirectory === 'function'"
            )

            page.evaluate(
                """() => {
                  const tbody = document.querySelector('#reports-table-body');
                  tbody.innerHTML = '<tr><td colspan="10">old-report-surface</td></tr>';
                  reportsWorkersLoaded = true;
                  reportsHasLoaded = true;
                  reportsLoadedItems = [{timestamp: 'old-report-surface'}];
                  reportsLastQueryKey = reportsListUrl(false);
                  window.__originalRequestReportsData = requestReportsData;
                  requestReportsData = () => new Promise(resolve => {
                    window.__resolveStableReports = resolve;
                  });
                  window.__stableReportsPending = loadTestReports(false, false, true);
                }"""
            )
            expect(page.locator("#reports-table-body")).to_contain_text(
                "old-report-surface"
            )
            expect(page.locator("#reports-table-body")).to_have_attribute(
                "aria-busy", "true"
            )
            expect(page.locator("#reports-table-body")).not_to_contain_text(
                "正在加载报告"
            )
            # mock 的 resolve 句柄在 loadTestReports 真正发出请求时才赋值
            # （内部先 await GmsWorkspace.ready）；先等 mock 被调用，
            # 否则与页面异步初始化竞争。
            page.wait_for_function("typeof window.__resolveStableReports === 'function'")
            page.evaluate(
                """() => window.__resolveStableReports({
                  reports: [{
                    timestamp: 'new-report-surface', report_name: 'new-report-surface',
                    test_type: 'CTS', suite_path: '/tmp/android-cts-16_r1/tools',
                    pass: 1, fail: 0, total: 1, worker_id: 'ats-worker-controller'
                  }],
                  next_cursor: ''
                })"""
            )
            page.wait_for_function(
                "window.__stableReportsPending",
            )
            page.evaluate(
                """async () => {
                  await window.__stableReportsPending;
                  requestReportsData = window.__originalRequestReportsData;
                }"""
            )
            expect(page.locator("#reports-table-body")).to_contain_text(
                "new-report-surface"
            )
            expect(page.locator("#reports-table-body")).not_to_contain_text(
                "old-report-surface"
            )
            expect(page.locator("#reports-table-body")).to_have_attribute(
                "aria-busy", "false"
            )

            page.evaluate(
                """() => {
                  // loadSecurityAudit 对未提权会话短路为权限提示行；本段
                  // 验证刷新原子性，先补提权态（同 stale pagination 用例）。
                  state.elevated = true;
                  state.elevatedUntil = Date.now() + 60000;
                  const tbody = document.querySelector('#security-audit-table-body');
                  tbody.innerHTML = '<tr><td colspan="6">old-audit-surface</td></tr>';
                  securityAuditState.loaded = true;
                  securityAuditState.loading = false;
                  securityAuditState.recordsCache = [{id: 'old-audit-surface'}];
                  window.__originalApiCallForStableRefresh = apiCall;
                  apiCall = (...args) => String(args[0]).startsWith('/api/security-audit/logs')
                    ? new Promise(resolve => { window.__resolveStableAudit = resolve; })
                    : window.__originalApiCallForStableRefresh(...args);
                  window.__stableAuditPending = loadSecurityAudit(true);
                }"""
            )
            expect(page.locator("#security-audit-table-body")).to_contain_text(
                "old-audit-surface"
            )
            expect(page.locator("#security-audit-table-body")).to_have_attribute(
                "aria-busy", "true"
            )
            page.wait_for_function("typeof window.__resolveStableAudit === 'function'")
            page.evaluate(
                """() => window.__resolveStableAudit({data: {
                  records: [{
                    id: 'new-audit-surface', timestamp: '2026-08-12T12:00:00Z',
                    source: 'web', status_code: 200, username: 'new-audit-surface',
                    client_ip: '127.0.0.1', operation: 'page_view', duration_ms: 1
                  }],
                  has_more: false,
                  stats: {total: 1, web: 1, cli: 0, errors: 0}
                }})"""
            )
            page.evaluate(
                """async () => {
                  await window.__stableAuditPending;
                  apiCall = window.__originalApiCallForStableRefresh;
                }"""
            )
            expect(page.locator("#security-audit-table-body")).to_contain_text(
                "new-audit-surface"
            )
            expect(page.locator("#security-audit-table-body")).not_to_contain_text(
                "old-audit-surface"
            )

            page.evaluate(
                """() => {
                  const list = document.querySelector('#suite-file-list');
                  list.innerHTML = '<div class="suite-file-row">old-suite-surface</div>';
                  state.suiteBrowser.selectedSuitePath = '/tmp/android-cts-16_r1/tools';
                  state.suiteBrowser.currentPath = 'old';
                  state.suiteBrowser.suiteRoot = '/tmp/android-cts-16_r1';
                  testSuitesCache = [{
                    tools_path: '/tmp/android-cts-16_r1/tools',
                    test_type: 'cts', version: '16_r1'
                  }];
                  window.__originalApiCallForSuiteRefresh = apiCall;
                  apiCall = (...args) => String(args[0]).includes('/api/test/suites/files')
                    ? new Promise(resolve => { window.__resolveStableSuite = resolve; })
                    : window.__originalApiCallForSuiteRefresh(...args);
                  window.__stableSuitePending = loadSuiteBrowserDirectory('next');
                }"""
            )
            expect(page.locator("#suite-file-list")).to_contain_text(
                "old-suite-surface"
            )
            expect(page.locator("#suite-file-list")).to_have_attribute(
                "aria-busy", "true"
            )
            page.wait_for_function("typeof window.__resolveStableSuite === 'function'")
            page.evaluate(
                """() => window.__resolveStableSuite({data: {
                  path: 'next', suite_root: '/tmp/android-cts-16_r1',
                  items: [{name: 'new-suite-surface.txt', path: 'next/new-suite-surface.txt',
                    type: 'file', size: 12}]
                }})"""
            )
            page.evaluate(
                """async () => {
                  await window.__stableSuitePending;
                  apiCall = window.__originalApiCallForSuiteRefresh;
                }"""
            )
            expect(page.locator("#suite-file-list")).to_contain_text(
                "new-suite-surface.txt"
            )
            expect(page.locator("#suite-file-list")).not_to_contain_text(
                "old-suite-surface"
            )

            atomic_table = page.evaluate(
                """async () => {
                  const box = document.createElement('div');
                  box.dataset.loaded = 'true';
                  box.textContent = 'old-device-table-surface';
                  document.body.appendChild(box);
                  let blankSeen = false;
                  let mutations = 0;
                  const observer = new MutationObserver(() => {
                    mutations += 1;
                    if (!box.textContent.trim()) blankSeen = true;
                  });
                  observer.observe(box, {childList: true, subtree: false});
                  const rows = Array.from({length: 600}, (_, index) => index);
                  dcfgSetTable(
                    box,
                    '<colgroup><col></colgroup>',
                    '<th>value</th>',
                    rows,
                    value => `<tr><td>device-row-${value}</td></tr>`,
                    100
                  );
                  const immediate = box.textContent;
                  for (let index = 0; index < 8; index += 1) {
                    await new Promise(resolve => requestAnimationFrame(resolve));
                  }
                  await Promise.resolve();
                  observer.disconnect();
                  const result = {
                    immediate,
                    finalText: box.textContent,
                    blankSeen,
                    mutations,
                  };
                  box.remove();
                  return result;
                }"""
            )
            self.assertEqual(atomic_table["immediate"], "old-device-table-surface")
            self.assertIn("device-row-599", atomic_table["finalText"])
            self.assertFalse(atomic_table["blankSeen"], atomic_table)
            self.assertEqual(atomic_table["mutations"], 1, atomic_table)
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_stable_refreshes_do_not_reuse_stale_pagination_state(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            page.wait_for_function(
                "typeof loadTestReports === 'function' "
                "&& typeof loadSecurityAudit === 'function'"
            )

            reports_url = page.evaluate(
                """async () => {
                  const worker = document.querySelector('#reports-worker-filter');
                  reportsWorkersLoaded = true;
                  if (worker) worker.dataset.workersLoaded = 'true';
                  reportsHasLoaded = true;
                  reportsLoadedItems = [{timestamp: 'old-report'}];
                  reportsNextCursor = 'stale-cursor';
                  reportsLastQueryKey = reportsListUrl(false);
                  document.querySelector('#reports-table-body').innerHTML =
                    '<tr><td colspan="10">old-report</td></tr>';
                  const original = requestReportsData;
                  requestReportsData = url => {
                    window.__stablePaginationReportsUrl = url;
                    return Promise.resolve({reports: [], next_cursor: ''});
                  };
                  try {
                    await loadTestReports(true, true, true);
                    return window.__stablePaginationReportsUrl;
                  } finally {
                    requestReportsData = original;
                  }
                }"""
            )
            self.assertIn("user_only=true", reports_url)
            self.assertNotIn("cursor=", reports_url)

            audit_state = page.evaluate(
                """async () => {
                  // loadSecurityAudit 在未提权会话下短路为权限提示行；
                  // 本用例验证的是分页状态回滚语义，先补提权态。
                  state.elevated = true;
                  state.elevatedUntil = Date.now() + 60000;
                  const tbody = document.querySelector('#security-audit-table-body');
                  tbody.innerHTML = '<tr><td colspan="6">old-audit</td></tr>';
                  securityAuditState.loaded = true;
                  securityAuditState.loading = false;
                  securityAuditState.offset = 100;
                  securityAuditState.hasMore = true;
                  securityAuditState.currentFilterParams = getSecurityAuditFilterKey();
                  const original = apiCall;
                  apiCall = (...args) => String(args[0]).startsWith('/api/security-audit/logs')
                    ? Promise.reject(new Error('simulated audit failure'))
                    : original(...args);
                  const failed = await loadSecurityAudit(true);
                  const afterFailure = {
                    loaded: failed,
                    offset: securityAuditState.offset,
                    text: tbody.textContent,
                  };

                  document.querySelector('#audit-search-input').value = 'new-filter';
                  apiCall = (...args) => {
                    if (!String(args[0]).startsWith('/api/security-audit/logs')) {
                      return original(...args);
                    }
                    window.__stablePaginationAuditUrl = String(args[0]);
                    return Promise.resolve({data: {
                      records: [], has_more: false,
                      stats: {total: 0, web: 0, cli: 0, errors: 0},
                    }});
                  };
                  try {
                    await loadMoreSecurityAudit();
                    return {
                      afterFailure,
                      resetUrl: window.__stablePaginationAuditUrl,
                      finalOffset: securityAuditState.offset,
                    };
                  } finally {
                    apiCall = original;
                  }
                }"""
            )
            self.assertFalse(audit_state["afterFailure"]["loaded"])
            self.assertEqual(audit_state["afterFailure"]["offset"], 100)
            self.assertIn("old-audit", audit_state["afterFailure"]["text"])
            self.assertIn("offset=0", audit_state["resetUrl"])
            self.assertEqual(audit_state["finalOffset"], 0)
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_security_audit_scroll_automatically_appends_until_exhausted(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                state.elevated = true;
                state.elevatedUntil = Date.now() + 60000;
                securityAuditState.loaded = false;
                window.__auditScrollRequests = [];
                const previous = apiCall;
                apiCall = (url, ...args) => {
                    if (!String(url).startsWith('/api/security-audit/logs?')) {
                        return previous(url, ...args);
                    }
                    const params = new URL(url, location.href).searchParams;
                    const offset = Number(params.get('offset'));
                    window.__auditScrollRequests.push(offset);
                    return Promise.resolve({data: {
                        records: Array.from({length: offset === 200 ? 20 : 100}, (_, i) => ({
                            id: 'scroll-audit-' + (offset + i), source: 'web',
                            timestamp: '2026-12-14T00:00:00Z', operation: 'GET /test',
                            status_code: 200, duration_ms: 1,
                        })),
                        has_more: offset < 200,
                        stats: {total: 220, web: 220, cli: 0, errors: 0},
                    }});
                };
            }""")
            page.evaluate("switchPage('security-audit')")
            page.evaluate("switchSecurityAuditView('logs')")
            rows = page.locator('#security-audit-table-body tr[data-audit-id]')
            host = page.locator('#audit-main-view .audit-table-wrap')
            expect(rows).to_have_count(100)
            expect(page.locator('#audit-load-more-wrapper, #audit-load-more-btn')).to_have_count(0)
            for count in (200, 220):
                host.evaluate("""el => {
                    el.scrollTop = el.scrollHeight;
                    el.dispatchEvent(new Event('scroll'));
                    el.dispatchEvent(new Event('scroll'));
                }""")
                expect(rows).to_have_count(count)
            host.evaluate("""el => {
                el.scrollTop = el.scrollHeight;
                el.dispatchEvent(new Event('scroll'));
            }""")
            self.assertEqual(page.evaluate("window.__auditScrollRequests"), [0, 100, 200])
            self.assertFalse(page.evaluate("securityAuditState.hasMore"))
            self.assertEqual(rows.evaluate_all("rows => new Set(rows.map(row => row.dataset.auditId)).size"), 220)
        finally:
            page.close()

    def test_first_visit_defaults_to_test_page(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            page.goto(self.base_url, wait_until="load")
            page.wait_for_selector(".sidebar-item[data-page]")
            self.close_initial_modals(page)
            expect(page.locator("#page-test")).to_have_class(re.compile(r"active"))
            expect(page.locator('.sidebar-item[data-page="test"]')).to_have_class(re.compile(r"active"))
            self.assertEqual(page.evaluate("localStorage.getItem('gms_current_page')"), "test")
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_saved_users_page_restores_auto_refresh_on_load(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            page.route(
                "**/api/users/list",
                lambda route: route.fulfill(
                    status=200,
                    content_type="application/json",
                    body='{"users":[]}',
                ),
            )
            page.add_init_script(
                """
                localStorage.setItem('gms_current_page', 'users');
                """
            )
            page.goto(self.base_url, wait_until="load")
            page.wait_for_selector(".sidebar-item[data-page]")
            self.close_initial_modals(page)
            page.wait_for_function("typeof window.switchPage === 'function'")
            expect(page.locator("#page-users")).to_have_class(re.compile(r"active"))
            page.wait_for_function(
                "usersPolling && !usersPolling.signal.aborted"
            )
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_repeated_user_page_navigation_releases_prior_polling_scope(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.route("**/api/users/list", lambda route: route.fulfill(json={"users": []}))
            result = page.evaluate("""async () => {
                const retired = [];
                for (let cycle = 0; cycle < 50; cycle++) {
                    switchPage('users');
                    await GmsPageLifecycle.ready;
                    if (!usersPolling || usersPolling.signal.aborted) throw new Error('missing user polling');
                    retired.push(usersPolling.signal);
                    switchPage('websites');
                    await GmsPageLifecycle.ready;
                    if (!retired.at(-1).aborted) throw new Error('polling outlived its page');
                }
                return {scopes: new Set(retired).size, aborted: retired.every(signal => signal.aborted)};
            }""")
            self.assertEqual(result, {"scopes": 50, "aborted": True})
        finally:
            page.close()

    def test_sidebar_arrow_cancels_background_user_initialization_without_rejection(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            page.wait_for_function("state.authReady")
            page.evaluate("""() => {
                loadUsersList = (_retried, {signal} = {}) => new Promise((resolve, reject) => {
                    window.userLoadStarted = true;
                    signal.addEventListener('abort', () => {
                        window.userLoadCancelled = true;
                        reject(signal.reason);
                    }, {once: true});
                });
                switchPage('users');
            }""")
            page.wait_for_function("window.userLoadStarted")
            page.evaluate("document.activeElement?.blur()")
            page.keyboard.press("ArrowDown")
            page.wait_for_function("window.userLoadCancelled && currentPage !== 'users'")
            page.evaluate("() => new Promise(resolve => setTimeout(resolve, 0))")
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_saved_architecture_page_sets_title_before_load_and_lazy_loads_frame(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            page.context.add_cookies([
                {
                    "name": "gms_current_page",
                    "value": "architecture",
                    "url": self.base_url,
                }
            ])
            page.add_init_script(
                """
                localStorage.setItem('gms_current_page', 'architecture');
                """
            )
            page.goto(self.base_url, wait_until="domcontentloaded")
            self.close_initial_modals(page)
            self.assertEqual(page.title(), "系统架构 - GMS远程测试")
            page.wait_for_function("typeof window.switchPage === 'function'")
            expect(page.locator("#page-architecture")).to_have_class(re.compile(r"active"))
            expect(page.locator("#architecture-iframe")).to_have_attribute("src", re.compile(r"/templates/architecture\.html"))
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_saved_page_cookie_sets_initial_html_title(self):
        page = self.new_page()
        try:
            page.context.add_cookies([
                {
                    "name": "gms_current_page",
                    "value": "devices",
                    "url": self.base_url,
                }
            ])
            page.goto(self.base_url, wait_until="commit")

            self.assertEqual(page.title(), "设备管理 - GMS远程测试")
        finally:
            page.close()

    def test_architecture_template_uses_local_fonts_only(self):
        html = (REPO_ROOT / "web" / "templates" / "architecture.html").read_text(encoding="utf-8")

        self.assertNotIn("fonts.font.im", html)
        self.assertNotIn("fonts.googleapis.com", html)

    def test_all_22_sidebar_pages_support_continuous_vertical_keyboard_navigation(self):
        """Traverse both directions with real keyboard events, not switchPage calls."""
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.set_viewport_size({'width': 1440, 'height': 960})
            # Exercise navigation, not the separately tested elevation dialog.
            # The fixture session is already authenticated by RuntimeUiHarness.
            page.evaluate("""async () => {
                await GmsWorkspace.ready;
                state.elevated = true;
                state.elevatedUntil = Date.now() + 120000;
            }""")
            sidebar = page.locator('#sidebar-nav')
            pages = sidebar.locator('.sidebar-item:visible').evaluate_all(
                "nodes => nodes.map(node => node.dataset.page)")
            self.assertEqual(len(set(pages)), 22)
            sidebar.locator('[data-page="' + pages[0] + '"]').click()
            expect(sidebar.locator('[data-page="' + pages[0] + '"]')).to_have_class(re.compile(r'\bactive\b'))
            for key, sequence in (
                ('ArrowDown', pages[1:] + pages[:1]),
                ('ArrowUp', list(reversed(pages[1:])) + pages[:1]),
            ):
                for name in sequence:
                    with self.subTest(key=key, page=name):
                        page.keyboard.press(key)
                        expect(sidebar.locator('[data-page="' + name + '"]')).to_have_class(re.compile(r'\bactive\b'))
                        expect(page.locator('#page-' + name)).to_have_class(re.compile(r'\bactive\b'))
                        self.assertEqual(page.evaluate('currentPage'), name)
                        # Include the child-owned keyboard path after the
                        # initial focus transfer, not only rapid Shell keys.
                        frame_id = {
                            'cluster': 'cluster-frame', 'automation': 'automation-frame',
                            'devices-console': 'devices-console-frame', 'architecture': 'architecture-iframe',
                            'redmine-agent': 'redmine-agent-frame', 'gerrit-dashboard': 'gerrit-dashboard-frame',
                        }.get(name)
                        if frame_id:
                            frame = self.frame_for(page, '#' + frame_id)
                            frame.wait_for_function("document.documentElement.dataset.layoutState === 'ready'")
                            active_tab = page.frame_locator('#' + frame_id).locator(
                                '.workspace-header:not(.workspace-header--content) > .workspace-tabs [role="tab"][aria-selected="true"]')
                            expect(active_tab).to_be_focused()
        finally:
            page.close()

    def test_arrow_key_navigation_persists_page_for_reload(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof window.switchPage === 'function'")
            expect(page.locator("#page-test")).to_have_class(re.compile(r"active"))

            page.evaluate("document.activeElement && document.activeElement.blur()")
            page.keyboard.press("ArrowDown")
            expect(page.locator("#page-desktop")).to_have_class(re.compile(r"active"))
            self.assertEqual(page.title(), "主机桌面 - GMS远程测试")
            self.assertEqual(page.evaluate("localStorage.getItem('gms_current_page')"), "desktop")
            self.assertIn("gms_current_page=desktop", page.evaluate("document.cookie"))

            page.reload(wait_until="domcontentloaded")
            self.assertEqual(page.title(), "主机桌面 - GMS远程测试")
            page.wait_for_load_state("load")
            page.wait_for_function("typeof window.switchPage === 'function'")
            expect(page.locator("#page-desktop")).to_have_class(re.compile(r"active"))
            self.assertEqual(page.evaluate("localStorage.getItem('gms_current_page')"), "desktop")
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_devices_aoa_and_users_agent_tabs_persist_across_reload(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof window.switchPage === 'function'")

            page.evaluate("switchPage('devices')")
            page.evaluate("aoaViewToggle(true)")
            expect(page.locator("#aoa-panel")).to_be_visible()
            # 当前视图页签高亮：active 态与可见面板一一对应。
            self.assertEqual(
                page.evaluate(
                    "['devices-list-tab','aoa-tab']"
                    ".map(id => document.getElementById(id).classList.contains('active'))"),
                [False, True])
            page.reload(wait_until="domcontentloaded")
            page.wait_for_load_state("load")
            page.wait_for_function("typeof window.switchPage === 'function'")
            expect(page.locator("#aoa-panel")).to_be_visible()
            self.assertEqual(
                page.evaluate("localStorage.getItem('gms_current_page')"), "devices")

            page.evaluate("switchPage('users')")
            self.close_initial_modals(page)
            page.evaluate("agentAccessToggle(true)")
            expect(page.locator("#agent-access-panel")).to_be_visible()
            # 当前页签控件高亮：active 态与可见面板一一对应。
            self.assertEqual(
                page.evaluate(
                    "['users-list-tab','agent-access-tab','sdk-config-tab']"
                    ".map(id => document.getElementById(id).classList.contains('active'))"),
                [False, True, False])
            page.reload(wait_until="domcontentloaded")
            page.wait_for_load_state("load")
            page.wait_for_function("typeof window.switchPage === 'function'")
            expect(page.locator("#agent-access-panel")).to_be_visible()

            # SDK 配置页签：切换与 F5 恢复，与 Agent 接入同机制。
            page.evaluate("sdkConfigToggle(true)")
            expect(page.locator("#sdk-config-panel")).to_be_visible()
            expect(page.locator("#agent-access-panel")).not_to_be_visible()
            self.assertEqual(
                page.evaluate(
                    "['users-list-tab','agent-access-tab','sdk-config-tab']"
                    ".map(id => document.getElementById(id).classList.contains('active'))"),
                [False, False, True])
            page.reload(wait_until="domcontentloaded")
            page.wait_for_load_state("load")
            page.wait_for_function("typeof window.switchPage === 'function'")
            expect(page.locator("#sdk-config-panel")).to_be_visible()
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_sidebar_visibility_options_each_have_an_explanation(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.locator(".sidebar-brand").click()
            options = page.locator("#sidebar-visibility-list .sidebar-visibility-option")
            descriptions = page.locator("#sidebar-visibility-list .sidebar-description")
            self.assertGreater(options.count(), 0)
            self.assertEqual(descriptions.count(), options.count())
            for index in range(descriptions.count()):
                self.assertTrue(descriptions.nth(index).inner_text().strip())
                self.assertEqual(
                    descriptions.nth(index).evaluate(
                        "element => getComputedStyle(element).whiteSpace"
                    ),
                    "nowrap",
                )
            first_icon = options.first.locator(".sidebar-icon").bounding_box()
            first_title = options.first.locator(".sidebar-text").bounding_box()
            first_description = descriptions.first.bounding_box()
            self.assertAlmostEqual(first_icon["y"], first_title["y"], delta=4)
            self.assertAlmostEqual(first_title["y"], first_description["y"], delta=5)
        finally:
            page.close()

    def test_sidebar_settings_project_guide_is_accessible(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            page.locator(".sidebar-brand").click()
            tabs = page.locator('#sidebar-visibility-modal [data-sidebar-settings-tab="visibility"], #sidebar-visibility-modal [data-sidebar-settings-tab="guide"]')
            visibility_tab, guide_tab = tabs.nth(0), tabs.nth(1)
            backgrounds = "tabs => tabs.map(tab => getComputedStyle(tab).backgroundColor)"
            expect(visibility_tab).to_have_attribute("aria-selected", "true")
            selected, unselected = tabs.evaluate_all(backgrounds)
            self.assertNotEqual(selected, unselected)
            guide_tab.click()
            expect(guide_tab).to_have_attribute("aria-selected", "true")
            expect(visibility_tab).to_have_attribute("aria-selected", "false")
            self.assertEqual(tabs.evaluate_all(backgrounds), [unselected, selected])

            guide = page.locator("#sidebar-settings-panel-guide")
            expect(guide).to_be_visible()
            expect(guide).to_contain_text("5 步快速开始测试")
            expect(page.locator("#project-guide-url")).to_have_attribute(
                "href", f"{self.base_url}/"
            )
            expect(page.locator("#project-guide-url")).to_contain_text(
                f"{self.base_url}/"
            )
            guide_images = page.locator("#sidebar-settings-panel-guide .project-guide-image-button img")
            expect(guide_images).to_have_count(17)
            for image_index in range(guide_images.count()):
                guide_images.nth(image_index).scroll_into_view_if_needed()
                expect(guide_images.nth(image_index)).to_have_js_property("naturalWidth", 1912)
                expect(guide_images.nth(image_index)).to_have_js_property("naturalHeight", 1058)

            page.locator(".project-guide-image-button").first.click()
            image_modal = page.locator("#guide-image-modal")
            expect(image_modal).to_have_class(re.compile(r"\bshow\b"))
            expect(page.locator("#guide-image-title")).to_have_text("测试实例：类型、套件、模块与用例")
            page.locator("#guide-image-zoom-btn").click()
            expect(page.locator("#guide-image-preview")).to_have_class(re.compile(r"\bactual-size\b"))
            page.keyboard.press("Escape")
            expect(image_modal).not_to_have_class(re.compile(r"\bshow\b"))
            expect(guide).to_be_visible()

            guide.locator(".project-guide-image-button").nth(3).click()
            expect(page.locator("#guide-image-preview")).to_have_attribute("src", re.compile(r"/report-management\.png\?"))
            page.keyboard.press("Escape")

            visibility_tab.click()
            expect(visibility_tab).to_have_attribute("aria-selected", "true")
            expect(guide_tab).to_have_attribute("aria-selected", "false")
            self.assertEqual(tabs.evaluate_all(backgrounds), [selected, unselected])
            expect(page.locator("#sidebar-settings-panel-visibility")).to_be_visible()
            expect(guide).to_be_hidden()
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

def test_vpn_proxy_installer_single_line_markup_contract():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / 'web' / 'shell' / 'dialogs'
    html = (root / 'vpn-proxy.html').read_text(encoding='utf-8')
    # One single-line row per client platform. The shared row class is also used
    # by the routing section, so scope the count to the deployment section.
    deploy = html.split('aria-label="新客户端接入"', 1)[1].split('</section>', 1)[0]
    assert deploy.count('class="vpn-proxy-install-row"') == 2
    assert '<textarea id="vpn-proxy-linux-command"' not in html
    assert 'data-click="copyVpnProxyLinux"' in html
    assert 'data-click="copyVpnProxyWindows"' in html
