"""Modal behavior, focus and supported viewport layouts."""

import json
import re

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeModalsTests(RuntimeUiHarness):

    def test_elevation_displays_current_action_on_reopen(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            for action in ("擦除设备 Flash 全部数据并烧写固件", "烧写GSI"):
                page.evaluate("""action => {
                    state.authRequired = true;
                    state.currentUser = {username: 'operator', role: 'user'};
                    state.elevated = false;
                    window.elevationResult = requestElevatedAccess(action);
                }""", action)
                expect(page.locator("#elevate-modal")).to_be_visible()
                expect(page.locator("#elevate-action-label")).to_have_value(action)
                page.locator("#elevate-modal [data-click=cancelElevate]").last.click()
                self.assertFalse(page.evaluate("window.elevationResult"))
                expect(page.locator("#elevate-modal")).to_be_hidden()
        finally:
            page.close()

    def test_structured_confirmation_resets_legacy_state_and_wraps_long_values(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            for width, height in ((1920, 1080), (1280, 720), (480, 720)):
                page.set_viewport_size({"width": width, "height": height})
                page.evaluate("""() => {
                    window.confirmResult = showConfirmDialog('执行确认', {
                        confirmLabel: '启动流水线', danger: true,
                        sections: [{title: '执行配置', fields: [
                            {label: 'Worker', value: 'worker-a'},
                            {label: '设备', value: 'device-a'},
                            {label: '套件路径', value: '<img src=x>' + '/verylongpath'.repeat(30), fullWidth: true},
                        ]}],
                        risks: ['刷机阶段不可取消。'],
                    });
                }""")
                body = page.locator("#confirm-message")
                expect(body.locator(".ui-confirm-field")).to_have_count(3)
                self.assertNotIn('modal-info-text', body.get_attribute('class').split())
                expect(body.locator(".ui-confirm-risk")).to_contain_text("刷机阶段不可取消")
                expect(body.locator("img")).to_have_count(0)
                expect(page.locator("#confirm-ok-btn")).to_have_text("启动流水线")
                self.assertTrue(body.evaluate("""el => {
                    const value = el.querySelector('.ui-confirm-value');
                    const risk = el.querySelector('.ui-confirm-risk');
                    return getComputedStyle(value).color !== getComputedStyle(risk).color &&
                        getComputedStyle(value).userSelect !== 'none' &&
                        el.scrollWidth <= el.clientWidth + 1 &&
                        [...el.querySelectorAll('.ui-confirm-value')].every(v => v.scrollWidth <= v.clientWidth + 1);
                }"""))
                page.locator("#confirm-cancel-btn").click()
                self.assertFalse(page.evaluate("window.confirmResult"))
                page.evaluate("""() => { window.confirmResult = showConfirmDialog('确认删除', '历史文本'); }""")
                expect(body).to_have_text("历史文本")
                expect(body).to_have_class(re.compile(r"tech-danger-message"))
                expect(page.locator("#confirm-ok-btn")).to_have_text("确定")
                expect(page.locator("#confirm-modal .modal-content")).to_have_class(re.compile(r"modal-s"))
                page.locator("#confirm-ok-btn").click()
                self.assertTrue(page.evaluate("window.confirmResult"))
        finally:
            page.close()

    def test_vpn_proxy_bandwidth_and_control_capability_follow_snapshot(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            snapshot = {
                "installed": True,
                "services": {"proxy": "active", "firewall": "active"},
                "control_available": {"start": True, "stop": True},
                "clients": {"sources": {"connections": True},
                            "connected": [{"connections": 3}, {"connections": 5}],
                            "bandwidth": {"state": "ready", "interface": "ppp0", "sample_seconds": 5,
                                          "rx_bps": 80000000, "tx_bps": 12000000,
                                          "download_capacity_mbps": 100, "upload_capacity_mbps": 20,
                                          "utilization_percent": 80}},
            }
            page.route("**/api/tools/vpn-proxy/status", lambda route:
                       route.fulfill(json={"success": True, "data": snapshot}))
            page.evaluate("openVpnProxyPanel()")
            expect(page.locator("#vpn-proxy-rx")).to_have_text("80.00 Mbps")
            expect(page.locator("#vpn-proxy-tx")).to_have_text("12.00 Mbps")
            expect(page.locator("#vpn-proxy-load")).to_have_text("80.0%")
            expect(page.locator("#vpn-proxy-load")).to_have_attribute("data-service-state", "activating")
            expect(page.locator("#vpn-proxy-connections")).to_have_text("8")
            expect(page.locator("#vpn-proxy-stop")).to_be_enabled()
            snapshot["clients"]["bandwidth"]["utilization_percent"] = None
            page.evaluate("refreshVpnProxyPanel()")
            expect(page.locator("#vpn-proxy-load")).to_have_text("—")
            snapshot["clients"] = None
            snapshot.pop("control_available")
            page.evaluate("refreshVpnProxyPanel()")
            expect(page.locator("#vpn-proxy-rx")).to_have_text("—")
            expect(page.locator("#vpn-proxy-connections")).to_have_text("—")
            expect(page.locator("#vpn-proxy-stop")).to_be_disabled()
        finally:
            page.close()

    def test_vpn_proxy_policy_editor_and_history_preserve_edits(self):
        page = self.new_page()
        posted = []
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            snapshot = {
                "installed": True,
                "services": {"proxy": "active", "firewall": "active"},
                "control_available": {"start": True, "stop": True},
                "bandwidth_control": {"available": True, "client_available": True,
                                      "download_capacity_mbps": 100, "upload_capacity_mbps": 20,
                                      "firewall_active": True, "protection_state": "enforced",
                                      "policy": {"reserve_percent": 20, "client_down_mbps": 30,
                                                 "client_up_mbps": 10, "max_connections": 128,
                                                 "clients": {}}},
                "clients": {"time": 300, "proxy_resources": {"cpu_percent": 23.5, "memory_bytes": 1048576},
                            "proxy_health": {"state": "ready", "latency_ms": 123}, "bandwidth_history": [
                    {"time": 290, "rx_bps": 1000000, "tx_bps": 200000},
                    {"time": 295, "rx_bps": None, "tx_bps": None},
                    {"time": 300, "rx_bps": 2000000, "tx_bps": 400000}]},
                "config": {"allowed_clients": ["10.0.0.2/32", "10.1.0.0/24"]},
                "client_access": {"available": True, "allowlist_available": True},
                "client_rows": [{"client": "10.0.0.2", "kind": "ip", "can_toggle": True,
                                 "rule": "10.0.0.2/32", "networks": ["10.0.0.2/32"],
                                 "access": "allowed", "down_bps": 12000000, "up_bps": 1000000,
                                 "connections": 33, "requests": 141, "bytes": 731750,
                                 "errors": 4, "last_seen": 1797044631}],
            }
            page.route("**/api/tools/vpn-proxy/status", lambda route:
                       route.fulfill(json={"success": True, "data": snapshot}))
            def control(route):
                posted.append(route.request.post_data_json)
                route.fulfill(json={"success": True})
            page.route("**/api/tools/vpn-proxy/bandwidth-control", control)
            page.evaluate("openVpnProxyPanel()")
            expect(page.locator("#vpn-proxy-policy-state")).to_contain_text("内核策略已验证")
            expect(page.locator("#vpn-proxy-clients")).to_contain_text("12.00")
            expect(page.locator("#vpn-proxy-clients")).to_contain_text("100.0%")
            # Exercise the widest action group and real populated data, not an empty table.
            client_row = page.locator("#vpn-proxy-clients tr")
            expect(client_row.get_by_role("button")).to_have_count(3)
            table_wrap = page.locator('#vpn-proxy-modal section[aria-label="客户端列表"] .vpn-proxy-table-wrap')
            original_viewport = page.viewport_size
            for width, height in ((1920, 1080), (1280, 720)):
                page.set_viewport_size({"width": width, "height": height})
                self.assertTrue(table_wrap.evaluate(
                    "(el) => el.scrollWidth <= el.clientWidth + 1"
                ), f"VPN client list overflows at {width}x{height}")
                self.assertTrue(table_wrap.evaluate("""el => {
                    const bounds = el.getBoundingClientRect();
                    return [...el.querySelectorAll('tbody button')].every(button => {
                        const rect = button.getBoundingClientRect();
                        return rect.width > 0 && rect.left >= bounds.left - 1 &&
                            rect.right <= bounds.left + el.clientWidth + 1;
                    });
                }"""), "Client action buttons must fit without horizontal scrolling")
            if original_viewport:
                page.set_viewport_size(original_viewport)
            expect(page.locator("#vpn-proxy-cpu")).to_have_text("23.5%")
            expect(page.locator("#vpn-proxy-probe")).to_have_text("123 ms")
            expect(page.locator("#vpn-proxy-budget")).to_have_text("80.0 / 16.0 Mbps")
            self.assertEqual(page.locator("#vpn-proxy-trend-down").get_attribute("d").count("M"), 2)
            chart = page.locator("#vpn-proxy-bandwidth-trend")
            for width, height in ((1920, 1080), (1280, 720), (640, 720)):
                page.set_viewport_size({"width": width, "height": height})
                page.wait_for_function("""() => {
                    const chart = document.getElementById('vpn-proxy-bandwidth-trend');
                    return Math.abs(chart.viewBox.baseVal.width - chart.clientWidth) <= 1 &&
                        Math.abs(chart.viewBox.baseVal.height - chart.clientHeight) <= 1;
                }""")
                self.assertGreaterEqual(chart.locator("#vpn-proxy-trend-grid text").count(), 8)
                self.assertEqual(chart.locator("#vpn-proxy-trend-down").get_attribute("d").count("M"), 2)
            if original_viewport:
                page.set_viewport_size(original_viewport)
            expect(page.locator("#vpn-proxy-trend-readout")).to_contain_text("2.00 Mbps")
            # Two isolated points per series, without fabricated fill across missing data.
            expect(chart.locator("#vpn-proxy-trend-points circle")).to_have_count(4)
            expect(chart.locator("#vpn-proxy-trend-areas path")).to_have_count(0)
            chart.hover(position={"x": 100, "y": 30})
            expect(chart.locator("#vpn-proxy-trend-cursor")).to_have_attribute("visibility", "visible")
            page.locator("#vpn-proxy-policy-details summary").hover()
            expect(chart.locator("#vpn-proxy-trend-cursor")).to_have_attribute("visibility", "hidden")
            page.locator("#vpn-proxy-policy-details summary").click()
            field = page.locator("#vpn-proxy-policy-reserve")
            field.fill("25")
            page.evaluate("refreshVpnProxyPanel()")
            expect(field).to_have_value("25")
            page.locator("#vpn-proxy-policy-save").click()
            page.locator("#confirm-ok-btn").click()
            page.wait_for_function("!vpnProxyBusy")
            self.assertEqual(posted[-1]["reserve_percent"], 25)
            page.locator("#vpn-proxy-clients").get_by_role("button", name="限速").click()
            page.locator("#vpn-proxy-limit-down").fill("5")
            page.locator("#vpn-proxy-limit-up").fill("2")
            page.locator("#vpn-proxy-limit-save").click()
            page.locator("#confirm-ok-btn").click()
            page.wait_for_function("!vpnProxyBusy")
            self.assertEqual(posted[-1], {"action": "client-limit", "client": "10.0.0.2",
                                         "download_mbps": 5, "upload_mbps": 2})
            snapshot["bandwidth_control"]["available"] = False
            snapshot["bandwidth_control"]["client_available"] = False
            snapshot["bandwidth_control"]["protection_state"] = "unverified"
            page.evaluate("refreshVpnProxyPanel()")
            expect(page.locator("#vpn-proxy-policy-save")).to_be_disabled()
            expect(page.locator("#vpn-proxy-policy-state")).to_contain_text("内核策略未确认")
            expect(page.locator("#vpn-proxy-clients").get_by_role("button", name="限速")).to_be_disabled()
        finally:
            page.close()

    def test_vpn_proxy_unified_clients_and_exact_row_actions(self):
        page = self.new_page()
        posted = []
        snapshot = {
            "installed": True,
            "services": {"proxy": "active", "firewall": "active", "stats": "active"},
            "config": {"allowed_clients": ["172.16.14.66/32", "10.1.0.0/24", "172.16.14.129/32"]},
            "clients": {"sources": {"connections": True, "access_log": True},
                        "connected": [{"client": "172.16.14.66"}],
                        "recent": [{"client": "172.16.14.66"}, {"client": "127.0.0.1"}]},
            "client_access": {"available": True, "allowlist_available": True, "disabled": ["172.16.14.129"]},
            "client_rows": [
                {"client": "172.16.14.66", "kind": "ip", "networks": ["172.16.14.66/32"],
                 "rule": "172.16.14.66/32", "connections": 21, "requests": 141, "bytes": 2048,
                 "errors": 3, "access": "allowed", "can_toggle": True},
                {"client": "127.0.0.1", "kind": "ip", "networks": [], "access": "local", "can_toggle": False},
                {"client": "172.16.14.129", "kind": "ip", "networks": ["172.16.14.129/32"],
                 "rule": "172.16.14.129/32", "access": "disabled", "can_toggle": True},
                {"client": "10.1.0.0/24", "kind": "network", "networks": ["10.1.0.0/24"],
                 "rule": "10.1.0.0/24", "access": "network", "can_toggle": False},
            ],
        }
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.route("**/api/tools/vpn-proxy/status", lambda route:
                       route.fulfill(json={"success": True, "data": snapshot}))
            def control(route):
                posted.append(route.request.post_data_json)
                route.fulfill(json={"success": True})
            page.route("**/api/tools/vpn-proxy/client-control", control)
            page.evaluate("openVpnProxyPanel()")
            table = page.locator('#vpn-proxy-modal table[aria-label="客户端与授权网段"]')
            expect(table).to_have_count(1)
            rows = table.locator("tbody tr")
            expect(rows).to_have_count(4)
            row = rows.filter(has_text="172.16.14.66")
            expect(row).to_contain_text("141")
            expect(row.get_by_role("button", name="禁用", exact=True)).to_be_enabled()
            expect(row.get_by_role("button", name="移除", exact=True)).to_be_enabled()
            expect(rows.filter(has_text="127.0.0.1").get_by_role("button")).to_have_count(0)
            expect(rows.filter(has_text="172.16.14.129").get_by_role("button", name="启用")).to_be_enabled()
            subnet = rows.filter(has_text="10.1.0.0/24")
            expect(subnet.get_by_role("button")).to_have_count(1)
            page.evaluate("""async () => {
                window.__vpnRow = document.querySelector('#vpn-proxy-clients tr');
                await refreshVpnProxyPanel();
            }""")
            self.assertTrue(page.evaluate("window.__vpnRow === document.querySelector('#vpn-proxy-clients tr')"))
            row.get_by_role("button", name="移除", exact=True).click()
            page.locator("#confirm-ok-btn").click()
            page.wait_for_function("!vpnProxyBusy")
            self.assertEqual(posted, [{"client": "172.16.14.66/32", "action": "allow-remove"}])
        finally:
            page.close()

    def test_one_hundred_confirm_dialog_cycles_release_stack_and_callbacks(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            result = page.evaluate("""async () => {
                let cancelled = 0;
                for (let cycle = 0; cycle < 100; cycle++) {
                    const answer = showConfirmDialog('确认', '测试关闭', null, () => cancelled++);
                    await Promise.resolve();
                    if (document.querySelectorAll('#confirm-modal.show').length !== 1) {
                        throw new Error('Confirmation has no unique visible instance');
                    }
                    document.getElementById('confirm-cancel-btn').click();
                    if (await answer || ModalManager.isOpen('confirm-modal')) {
                        throw new Error('Confirmation remained active after cancelling');
                    }
                }
                return {
                    cancelled, active: document.querySelectorAll('.modal.show').length,
                    backgroundLocked: [...document.body.children].some(el => el.inert),
                };
            }""")
            self.assertEqual(result, {"cancelled": 100, "active": 0, "backgroundLocked": False})
        finally:
            page.close()

    def test_sidebar_left_drag_handle_is_compact_and_reorders(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            nav = page.locator("#sidebar-nav")
            source = nav.locator('.sidebar-item[data-page="test"]')
            target = nav.locator('.sidebar-item[data-page="desktop"]')
            handle = source.locator(".drag-handle")
            expect(handle).to_have_attribute("draggable", "true")
            metrics = source.evaluate("""item => {
                const handle = item.querySelector('.drag-handle');
                const icon = item.querySelector('.sidebar-icon');
                const text = item.querySelector('.sidebar-text');
                const h = handle.getBoundingClientRect();
                const i = icon.getBoundingClientRect();
                const t = text.getBoundingClientRect();
                const row = item.getBoundingClientRect();
                return {
                    width: h.width, height: h.height, left: h.left - row.left,
                    navInset: row.left - item.parentElement.getBoundingClientRect().left,
                    iconOffset: i.left - item.parentElement.getBoundingClientRect().left,
                    gap: i.left - h.right, labelGap: t.left - i.right,
                    rowHeight: row.height, iconHeight: i.height,
                    glyphWidth: getComputedStyle(handle, '::before').width,
                    glyphHeight: getComputedStyle(handle, '::before').height
                };
            }""")
            self.assertAlmostEqual(metrics["width"], 10, delta=0.5)
            self.assertAlmostEqual(metrics["navInset"], 2, delta=0.5)
            self.assertAlmostEqual(metrics["iconOffset"], 16, delta=0.5)
            self.assertAlmostEqual(metrics["height"], 24, delta=0.5)
            self.assertAlmostEqual(metrics["left"], 3, delta=0.5)
            self.assertAlmostEqual(metrics["gap"], 1, delta=0.5)
            self.assertAlmostEqual(metrics["labelGap"], 3, delta=0.5)
            self.assertGreaterEqual(metrics["rowHeight"], metrics["iconHeight"])
            self.assertEqual(metrics["glyphWidth"], "6px")
            self.assertEqual(metrics["glyphHeight"], "9px")
            sidebar = page.locator(".sidebar")
            expect(sidebar).to_have_css("width", "120px")
            # Verify actual text bounds, including the longest visible menu label.
            clipped = sidebar.evaluate("""sidebar => {
                const labels = [...sidebar.querySelectorAll('.sidebar-item .sidebar-text'),
                    sidebar.querySelector('.sidebar-brand')];
                return labels.filter(label => {
                    if (!label.getClientRects().length) return false;
                    const range = document.createRange();
                    range.selectNodeContents(label);
                    const text = range.getBoundingClientRect();
                    const container = label.closest('.sidebar-item, .sidebar-header');
                    const bounds = container.getBoundingClientRect();
                    return text.right > bounds.right + 0.5;
                }).map(label => label.textContent);
            }""")
            self.assertEqual(clipped, [])
            page.mouse.move(500, 100)
            expect(handle).to_have_css("opacity", "0")
            handle.hover()
            expect(handle).to_have_css("opacity", "1")
            expect(source).to_have_css("transform", "none")

            # Use actual HTML drag/drop events and the existing persistence path.
            before = nav.locator(".sidebar-item").evaluate_all(
                "items => items.map(item => item.dataset.page)"
            )
            handle.drag_to(target)
            page.wait_for_function(
                """before => {
                    const order = [...document.querySelectorAll('#sidebar-nav .sidebar-item')]
                        .map(item => item.dataset.page);
                    return JSON.stringify(order) !== JSON.stringify(before)
                        && JSON.stringify(order) === window.gmsReadPrivateStorage('gms_sidebar_order');
                }""", arg=before,
            )
            after = nav.locator(".sidebar-item").evaluate_all(
                "items => items.map(item => item.dataset.page)"
            )
            self.assertEqual(set(before), set(after))
            self.assertEqual(abs(after.index("test") - after.index("desktop")), 1)
            page.set_viewport_size({"width": 540, "height": 960})
            expect(sidebar).to_have_css("width", "54px")
            expect(handle).to_be_hidden()
        finally:
            page.close()

    def test_agent_enrollment_close_refreshes_redeemed_tokens(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                const original = window.apiCall;
                const fixture = window.__pairingRefresh = {
                    tokens: [], gets: 0, hold: false, release: null, revoked: false
                };
                window.requestElevatedAccess = async () => true;
                window.showConfirmDialog = async () => true;
                window.apiCall = async (path, ...args) => {
                    if (path === '/api/auth/agent-tokens') {
                        fixture.gets++;
                        const tokens = fixture.tokens.slice();
                        if (fixture.hold) {
                            fixture.hold = false;
                            await new Promise(resolve => { fixture.release = resolve; });
                        }
                        return {tokens};
                    }
                    if (path === '/api/auth/agent-scopes') return {scopes: ['devices.read']};
                    if (path === '/api/auth/agent-enrollment-codes') {
                        return {enrollment: {code: 'FIXTURE-CODE'}};
                    }
                    if (path === '/api/auth/agent-tokens/agt_fixture-first' && args[0] === 'DELETE') {
                        fixture.tokens = fixture.tokens.map(token => token.id === 'agt_fixture-first'
                            ? {...token, revoked_at: '2026-12-02T00:00:00Z'} : token);
                        fixture.revoked = true;
                        return {success: true};
                    }
                    return original(path, ...args);
                };
            }""")
            page.evaluate("switchPage('users', null)")
            page.locator("#agent-access-tab").click()
            total = page.locator("#agent-token-total-count")
            refresh = page.locator("#agent-access-refresh")
            modal = page.locator("#agent-access-create-modal")
            expect(total).to_have_text("0")
            expect(refresh).to_be_enabled()
            initial = page.evaluate("window.__pairingRefresh.gets")

            def generate(name):
                page.locator("#agent-access-create-toggle").click()
                page.locator("#agent-access-name").fill(name)
                page.locator("#agent-access-create-submit").click()
                expect(page.locator("#agent-access-code-result")).to_have_text("FIXTURE-CODE")

            def redeem(name):
                page.evaluate("""name => window.__pairingRefresh.tokens.push({
                    id: 'agt_' + name, name, scopes: ['devices.read'],
                    allowed_workers: '*', allowed_devices: '*',
                    owner_user_id: 'ui-admin', expires_at: '2099-01-01T00:00:00Z'
                })""", name)

            generate("fixture-first")
            self.assertEqual(page.evaluate("window.__pairingRefresh.gets"), initial)
            redeem("fixture-first")
            modal.locator('[data-click="agentAccessDismissCode"]').click()
            expect(modal).to_be_hidden()
            expect(total).to_have_text("1")
            expect(page.locator("#agent-token-active-count")).to_have_text("1")
            expect(page.locator("#agent-token-inactive-count")).to_have_text("0")
            expect(page.locator("#agent-access-tokens")).to_contain_text("fixture-first")
            expect(refresh).to_be_enabled()
            self.assertEqual(page.evaluate("window.__pairingRefresh.gets"), initial + 1)

            # Cancellation before generating a code does not request another list.
            page.locator("#agent-access-create-toggle").click()
            page.keyboard.press("Escape")
            expect(modal).to_be_hidden()
            self.assertEqual(page.evaluate("window.__pairingRefresh.gets"), initial + 1)

            # A stale request started before redemption must not swallow the close refresh.
            generate("fixture-second")
            page.evaluate("""() => {
                window.__pairingRefresh.hold = true;
                void agentAccessReload();
            }""")
            page.wait_for_function("window.__pairingRefresh.release !== null")
            redeem("fixture-second")
            modal.locator(".modal-close").click()
            expect(modal).to_be_hidden()
            page.evaluate("window.__pairingRefresh.release()")
            expect(total).to_have_text("2")
            expect(page.locator("#agent-token-active-count")).to_have_text("2")
            expect(page.locator("#agent-access-tokens")).to_contain_text("fixture-second")
            expect(refresh).to_be_enabled()
            self.assertEqual(page.evaluate("window.__pairingRefresh.gets"), initial + 3)

            page.evaluate("""() => {
                window.__pairingRefresh.release = null;
                window.__pairingRefresh.hold = true;
                void agentAccessReload();
            }""")
            page.wait_for_function("window.__pairingRefresh.release !== null")
            page.locator('[data-agent-token-id="agt_fixture-first"]').click()
            page.wait_for_function("window.__pairingRefresh.revoked")
            page.evaluate("window.__pairingRefresh.release()")
            expect(page.locator("#agent-token-active-count")).to_have_text("1")
            expect(page.locator("#agent-token-inactive-count")).to_have_text("1")
            expect(refresh).to_be_enabled()
            self.assertEqual(page.evaluate("window.__pairingRefresh.gets"), initial + 5)
        finally:
            page.close()

    def test_usbip_install_guide_renders_server_instructions_as_text(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            instruction = "在主机执行检查步骤\\n<img src=x onerror=alert(1)>"
            page.evaluate(
                "([title, guide]) => showInstallGuide(title, guide)",
                ["当前主机安装指导", instruction],
            )
            expect(page.locator("#install-guide-modal")).to_be_visible()
            expect(page.locator("#install-guide-title")).to_have_text("当前主机安装指导")
            expect(page.locator("#install-guide-dynamic")).to_be_visible()
            expect(page.locator("#install-guide-default-steps")).to_be_hidden()
            self.assertEqual(
                page.locator("#install-guide-content").text_content(), instruction
            )
            self.assertEqual(page.locator("#install-guide-content img").count(), 0)

            page.evaluate("closeInstallGuide(); showInstallGuide('usbipd 安装指南', '')")
            expect(page.locator("#install-guide-dynamic")).to_be_hidden()
            expect(page.locator("#install-guide-default-steps")).to_be_visible()
        finally:
            page.close()

    def test_notification_panel_only_closes_on_outside_mouse_click(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            page.wait_for_timeout(500)
            self.close_initial_modals(page)
            toggle = page.locator("#notification-toggle")
            panel = page.locator("#notification-panel")

            toggle.click()
            expect(panel).to_have_class(re.compile(r"\bshow\b"))

            # All mouse interactions inside the panel keep it open so its
            # notification items and action buttons remain usable.
            header = page.locator("#notification-panel .notification-panel-header")
            header.click()
            expect(panel).to_have_class(re.compile(r"\bshow\b"))
            header.click(button="right")
            expect(panel).to_have_class(re.compile(r"\bshow\b"))
            page.get_by_role("button", name="全部已读").click()
            expect(panel).to_have_class(re.compile(r"\bshow\b"))

            expect(page.locator("#notification-dismiss-layer")).to_be_visible()
            page.mouse.click(800, 160)
            expect(panel).not_to_have_class(re.compile(r"\bshow\b"))

            toggle.click()
            expect(panel).to_have_class(re.compile(r"\bshow\b"))
            page.mouse.click(800, 160, button="right")
            expect(panel).not_to_have_class(re.compile(r"\bshow\b"))

            # The parent-layer also covers embedded iframe surfaces, whose
            # document events cannot bubble into the shell document.
            page.evaluate("switchPage('architecture', null)")
            frame_box = page.locator("#architecture-iframe").bounding_box()
            self.assertIsNotNone(frame_box)
            toggle.click()
            expect(panel).to_have_class(re.compile(r"\bshow\b"))
            page.mouse.click(
                frame_box["x"] + frame_box["width"] * 0.75,
                frame_box["y"] + frame_box["height"] * 0.25,
            )
            expect(panel).not_to_have_class(re.compile(r"\bshow\b"))
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_adb_proxy_modal_offers_only_remaining_source_devices(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate(
                """
                () => {
                    adbProxyStatus = {
                        cluster_enabled: true,
                        hosts: [
                            {
                                worker_id: 'worker-source',
                                name: 'Device Host',
                                address: '172.16.14.233',
                                status: 'busy',
                                adb_proxy: true,
                                devices: [
                                    {serial: 'RK-A', state: 'available', transport: 'local_usb'},
                                    {serial: 'RK-B', state: 'available', transport: 'local_usb'}
                                ]
                            },
                            {
                                worker_id: 'worker-target',
                                name: 'Test Host',
                                address: '172.16.14.246',
                                status: 'online',
                                adb_proxy: true,
                                devices: [
                                    {serial: 'RK-A', state: 'available', transport: 'adb_proxy'}
                                ]
                            }
                        ],
                        assignments: [{
                            source_worker_id: 'worker-source',
                            source_name: 'Device Host',
                            target_worker_id: 'worker-target',
                            target_name: 'Test Host',
                            devices: ['RK-A'],
                            status: 'connected'
                        }]
                    };
                    adbProxyOperationRunning = false;
                    renderAdbProxyHosts();
                    renderAdbProxyAssignments();
                    return {
                        source: document.getElementById('adb-proxy-source-host').value,
                        sourceLabel: document.getElementById(
                            'adb-proxy-source-host'
                        ).selectedOptions[0]?.textContent,
                        target: document.getElementById('adb-proxy-target-host').value,
                        targetLabel: document.getElementById(
                            'adb-proxy-target-host'
                        ).selectedOptions[0]?.textContent,
                        devices: Array.from(
                            document.getElementById('adb-proxy-source-devices').options
                        ).map(option => option.value).filter(Boolean),
                        assignment: document.getElementById(
                            'adb-proxy-assignments'
                        ).textContent,
                        message: document.getElementById('adb-proxy-message').textContent,
                        submitDisabled: document.getElementById(
                            'adb-proxy-connect-submit'
                        ).disabled
                    };
                }
                """
            )

            self.assertEqual(result["source"], "worker-source")
            self.assertEqual(result["sourceLabel"], "worker-source")
            self.assertEqual(result["target"], "worker-target")
            self.assertEqual(result["targetLabel"], "worker-target")
            self.assertEqual(result["devices"], ["RK-B"])
            self.assertIn(
                "worker-source → worker-target｜设备：RK-A",
                result["assignment"],
            )
            self.assertNotIn("172.16.14.", result["assignment"])
            self.assertNotIn("connected", result["assignment"])
            self.assertIn("还有 1 台", result["message"])
            self.assertFalse(result["submitDisabled"])
        finally:
            page.close()

    def test_adb_proxy_modal_supports_compact_source_only_ubuntu_host(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate(
                """
                () => {
                    adbProxyStatus = {
                        cluster_enabled: false,
                        hosts: [
                            {
                                worker_id: 'ats-worker-controller',
                                name: 'Controller Local Worker',
                                address: '172.16.14.233',
                                status: 'online',
                                adb_proxy: true,
                                adb_proxy_source_only: false,
                                devices: []
                            },
                            {
                                worker_id: 'adb-source-246',
                                name: 'Ubuntu ADB来源',
                                address: '172.16.14.246',
                                status: 'online',
                                adb_proxy: true,
                                adb_proxy_source_only: true,
                                devices: [{
                                    serial: 'RK3576GMS1',
                                    state: 'available',
                                    transport: 'local_usb'
                                }]
                            }
                        ],
                        assignments: []
                    };
                    adbProxyOperationRunning = false;
                    renderAdbProxyHosts();
                    ModalManager.open('adb-proxy-modal');
                    return {
                        sources: Array.from(
                            document.getElementById('adb-proxy-source-host').options
                        ).map(option => option.value).filter(Boolean),
                        targets: Array.from(
                            document.getElementById('adb-proxy-target-host').options
                        ).map(option => option.value).filter(Boolean),
                        hasUbuntuForm: Boolean(
                            document.getElementById('adb-proxy-ubuntu-host')
                            && document.getElementById('adb-proxy-ubuntu-password')
                        )
                    };
                }
                """
            )

            self.assertEqual(result["sources"], ["adb-source-246"])
            self.assertEqual(result["targets"], ["ats-worker-controller"])
            self.assertTrue(result["hasUbuntuForm"])
            source_box = page.locator("#adb-proxy-source-host").bounding_box()
            target_box = page.locator("#adb-proxy-target-host").bounding_box()
            self.assertAlmostEqual(target_box["y"], source_box["y"], delta=1)
            self.assertGreaterEqual(target_box["x"], source_box["x"] + source_box["width"])
            modal = page.locator("#adb-proxy-modal .device-routing-modal-content")
            expect(modal).to_be_visible()
            self.assertAlmostEqual(modal.bounding_box()["height"], page.viewport_size["height"] * 0.8, delta=1)
        finally:
            page.close()

    def test_adb_proxy_modal_keeps_busy_targets_visible_but_disabled(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate(
                """
                () => {
                    adbProxyStatus = {
                        cluster_enabled: true,
                        local_worker_id: 'ats-worker-controller',
                        hosts: [
                            {
                                worker_id: 'ats-worker-244',
                                status: 'online',
                                adb_proxy: true,
                                devices: [{
                                    serial: 'ATS244001',
                                    state: 'available',
                                    transport: 'local_usb'
                                }]
                            },
                            {
                                worker_id: 'ats-worker-246',
                                status: 'busy',
                                adb_proxy: true,
                                devices: []
                            },
                            {
                                worker_id: 'ats-worker-controller',
                                status: 'busy',
                                adb_proxy: true,
                                devices: []
                            }
                        ],
                        assignments: []
                    };
                    adbProxyOperationRunning = false;
                    renderAdbProxyHosts();
                    return {
                        target: document.getElementById('adb-proxy-target-host').value,
                        options: Array.from(
                            document.getElementById('adb-proxy-target-host').options
                        ).map(option => ({
                            value: option.value,
                            label: option.textContent,
                            disabled: option.disabled
                        })),
                        message: document.getElementById('adb-proxy-message').textContent,
                        submitDisabled: document.getElementById(
                            'adb-proxy-connect-submit'
                        ).disabled
                    };
                }
                """
            )

            self.assertEqual(result["target"], "")
            self.assertEqual(
                result["options"],
                [
                    {
                        "value": "",
                        "label": "没有可用的ADB接入主机",
                        "disabled": True,
                    },
                    {
                        "value": "ats-worker-246",
                        "label": "ats-worker-246（测试中，不可用）",
                        "disabled": True,
                    },
                    {
                        "value": "ats-worker-controller",
                        "label": "ats-worker-controller（测试中，不可用）",
                        "disabled": True,
                    },
                ],
            )
            self.assertIn("ats-worker-246", result["message"])
            self.assertIn("正在执行测试", result["message"])
            self.assertTrue(result["submitDisabled"])
        finally:
            page.close()

    def test_sidebar_visibility_modal_closes_with_escape(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.locator(".sidebar-brand").click()
            modal = page.locator("#sidebar-visibility-modal")
            expect(modal).to_have_class(re.compile(r"show"))
            page.keyboard.press("Escape")
            expect(modal).not_to_have_class(re.compile(r"show"))
        finally:
            page.close()

    def test_report_copy_modal_has_stable_layout_and_actual_suite_names(self):
        page = self.new_page()

        def json_response(route, payload):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(payload),
            )

        source_suite = {
            "available": True,
            "suite_type": "GTS",
            "test_type": "gts",
            "suite_version": "14",
            "version": "android-gts-14",
            "suite_key": "GTS:14",
            "tools_path": (
                "/home/source/GMS-Suite/android-gts-14-R1-15492250/android-gts/tools"
            ),
        }
        target_suites = [
            {
                **source_suite,
                "tools_path": "/home/target/GMS-Suite/android-gts-14/android-gts/tools",
            },
            {
                **source_suite,
                "tools_path": (
                    "/home/target/GMS-Suite/"
                    "android-gts-14-R1-15492250/android-gts/tools"
                ),
            },
        ]

        def fulfill_cluster(route):
            url = route.request.url
            path = url.split("?", 1)[0]
            if path.endswith("/api/cluster/status"):
                payload = {
                    "success": True,
                    "enabled": True,
                    "local_worker_id": "ats-worker-controller",
                }
            elif path.endswith("/api/cluster/workers"):
                payload = {
                    "success": True,
                    "workers": [
                        {
                            "id": "ats-worker-controller",
                            "address": "192.0.2.10",
                            "status": "online",
                        },
                        {
                            "id": "worker-a",
                            "address": "192.0.2.11",
                            "status": "online",
                        },
                    ],
                }
            elif path.endswith("/api/cluster/suites/files"):
                payload = {
                    "success": True,
                    "data": {"items": [
                        {
                            "name": "2026.08.07_15.56.09.558_3101",
                            "type": "directory",
                        },
                        {
                            "name": "2026.07.30_10.39.50.173_6846",
                            "type": "directory",
                        },
                    ]},
                }
            elif path.endswith("/api/cluster/suites"):
                payload = {
                    "success": True,
                    "suites": target_suites if "worker_id=worker-a" in url else [source_suite],
                }
            else:
                payload = {"success": True}
            json_response(route, payload)

        page.route("**/api/cluster/**", fulfill_cluster)
        page.add_init_script("localStorage.setItem('gms_current_page','test-suites');")
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof openReportCopyModal === 'function'")
            page.evaluate("void openReportCopyModal()")

            modal = page.locator("#report-copy-modal .report-copy-modal-content")
            expect(modal).to_be_visible()
            expect(page.locator("#report-copy-target-suite option")).to_have_count(2)
            expect(page.locator("#report-copy-source-report option")).to_have_count(2)

            self.assertEqual(
                page.locator("#report-copy-source-report option").all_text_contents(),
                [
                    "2026.07.30_10.39.50.173_6846",
                    "2026.08.07_15.56.09.558_3101",
                ],
            )
            self.assertEqual(
                page.locator("#report-copy-target-suite option").all_text_contents(),
                ["android-gts-14", "android-gts-14-R1-15492250"],
            )
            expect(page.locator("#report-copy-target-suite")).to_have_value(
                "/home/target/GMS-Suite/"
                "android-gts-14-R1-15492250/android-gts/tools"
            )

            initial_box = modal.bounding_box()
            self.assertIsNotNone(initial_box)
            self.assertAlmostEqual(initial_box["width"], 1100, delta=0.5)
            self.assertAlmostEqual(initial_box["height"], 600, delta=0.5)
            page.evaluate(
                "setReportCopyStatus('正在准备报告拷贝。', 'info')"
            )
            status_box = modal.bounding_box()
            self.assertIsNotNone(status_box)
            self.assertAlmostEqual(status_box["width"], initial_box["width"], delta=0.5)
            self.assertAlmostEqual(status_box["height"], initial_box["height"], delta=0.5)

            select_metrics = page.locator("#report-copy-target-suite").evaluate(
                """select => {
                    const style = getComputedStyle(select);
                    return {
                        height: select.getBoundingClientRect().height,
                        fontSize: parseFloat(style.fontSize),
                        paddingTop: parseFloat(style.paddingTop),
                        paddingBottom: parseFloat(style.paddingBottom),
                        clientHeight: select.clientHeight,
                    };
                }"""
            )
            self.assertAlmostEqual(select_metrics["height"], 24, delta=0.5)
            self.assertLessEqual(
                select_metrics["fontSize"]
                + select_metrics["paddingTop"]
                + select_metrics["paddingBottom"],
                select_metrics["clientHeight"],
            )
        finally:
            page.close()

    def test_main_shell_static_and_dynamic_modals_close_with_escape(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof ModalManager === 'object'")
            modal_ids = page.locator(".modal[id]").evaluate_all(
                "(items) => items.map(item => item.id).filter(Boolean)"
            )
            self.assertGreater(len(modal_ids), 10)

            for modal_id in modal_ids:
                with self.subTest(modal=modal_id):
                    page.evaluate("id => ModalManager.open(id)", modal_id)
                    expect(page.locator(f"#{modal_id}")).to_have_class(re.compile(r"show"))
                    page.keyboard.press("Escape")
                    expect(page.locator(f"#{modal_id}")).not_to_have_class(re.compile(r"show"))

            page.evaluate("selectReportSource()")
            expect(page.locator("#report-source-modal")).to_be_visible()
            page.keyboard.press("Escape")
            expect(page.locator("#report-source-modal")).to_have_count(0)

            page.evaluate("showRedmineAuthDialog('https://redmine.local/issues/1', null, null, null, null, {})")
            expect(page.locator("#redmine-auth-modal")).to_be_visible()
            page.keyboard.press("Escape")
            expect(page.locator("#redmine-auth-modal")).to_have_count(0)

            modal_id = page.evaluate("createAnalysisModal('runtime-smoke', '运行时弹框测试', '加载中').modalId")
            expect(page.locator(f"#{modal_id}")).to_be_visible()
            page.keyboard.press("Escape")
            expect(page.locator(f"#{modal_id}")).to_have_count(0)

            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_main_shell_form_modals_focus_the_form_instead_of_close_button(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof ModalManager === 'object'")
            for modal_id, expected_focus in (
                ("wifi-modal", "wifi-ssid"),
            ):
                with self.subTest(modal=modal_id):
                    page.evaluate("id => ModalManager.open(id)", modal_id)
                    page.wait_for_function(
                        "id => document.activeElement?.id === id", arg=expected_focus
                    )
                    self.assertFalse(
                        page.locator(f"#{modal_id} .modal-close").evaluate(
                            "button => button === document.activeElement"
                        )
                    )
                    page.evaluate("id => ModalManager.close(id)", modal_id)
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_dialog_physical_button_roles_share_inset_focus_indicator(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width, height in ((1920, 1080), (1280, 720), (390, 844)):
                with self.subTest(width=width):
                    page.set_viewport_size({'width': width, 'height': height})
                    page.evaluate("ModalManager.open('wifi-modal')")
                    expect(page.locator('#wifi-ssid')).to_be_focused()
                    page.keyboard.press('Tab')
                    for selector in ('.modal-close', '.password-visibility-toggle',
                                     '.modal-buttons button[data-click="closeWifiModal"]', 'button[type="submit"]'):
                        button = page.locator('#wifi-modal ' + selector)
                        expect(button).to_be_visible()
                        before = button.bounding_box()
                        button.focus()
                        expect(button).to_be_focused()
                        focus = button.evaluate("""node => {
                            const css = getComputedStyle(node);
                            return {visible: node.matches(':focus-visible'), style: css.outlineStyle,
                                    width: parseFloat(css.outlineWidth), offset: parseFloat(css.outlineOffset)};
                        }""")
                        self.assertEqual(focus, {'visible': True, 'style': 'solid', 'width': 2, 'offset': -2})
                        after = button.bounding_box()
                        self.assertAlmostEqual(before['width'], after['width'], delta=.1)
                        self.assertAlmostEqual(before['height'], after['height'], delta=.1)
                    page.keyboard.press('Escape')
                    expect(page.locator('#wifi-modal')).to_be_hidden()
        finally:
            page.close()

    def test_wifi_trigger_focus_ring_stays_inside_public_button_perimeter(self):
        """Dialog focus restoration must not draw a second border over adjacent actions."""
        page = self.new_page()
        try:
            self.goto_shell(page)
            trigger = page.locator('#page-test button[data-click="connectWifi"]')
            previous = page.locator('#page-test button[data-click="factoryResetDevices"]')
            for width, height in ((1792, 856), (1280, 720)):
                with self.subTest(width=width):
                    page.set_viewport_size({'width': width, 'height': height})
                    previous.focus()
                    page.keyboard.press('Tab')
                    expect(trigger).to_be_focused()
                    before = trigger.evaluate("""button => {
                        const rect = button.getBoundingClientRect();
                        const css = getComputedStyle(button);
                        return {width: rect.width, height: rect.height,
                                outline: parseFloat(css.outlineWidth),
                                offset: parseFloat(css.outlineOffset),
                                visible: button.matches(':focus-visible')};
                    }""")
                    self.assertTrue(before['visible'], before)
                    self.assertGreaterEqual(before['outline'], 2, before)
                    self.assertLessEqual(before['offset'] + before['outline'], 0, before)
                    # Use the actual trigger and shared dialog lifecycle, without
                    # sending a Wi-Fi command to a device or requiring credentials.
                    trigger.evaluate("""button => button.addEventListener('click', event => {
                        event.preventDefault();
                        event.stopImmediatePropagation();
                        ModalManager.open('wifi-modal');
                    }, {capture: true, once: true})""")
                    page.keyboard.press('Enter')
                    expect(page.locator('#wifi-modal')).to_be_visible()
                    expect(page.locator('#wifi-ssid')).to_be_focused()
                    page.keyboard.press('Escape')
                    expect(page.locator('#wifi-modal')).to_be_hidden()
                    expect(trigger).to_be_focused()
                    after = trigger.evaluate("""button => {
                        const rect = button.getBoundingClientRect();
                        const css = getComputedStyle(button);
                        return {width: rect.width, height: rect.height,
                                outline: parseFloat(css.outlineWidth),
                                offset: parseFloat(css.outlineOffset),
                                visible: button.matches(':focus-visible')};
                    }""")
                    self.assertEqual(after, before)
        finally:
            page.close()

    def test_main_shell_modal_focus_skips_css_hidden_and_falls_back_to_content(self):
        """CSS 隐藏控件不参与初始焦点；纯说明弹框回退聚焦内容容器。

        - 首个表单控件 display:none 时聚焦下一个可见输入框（而不是 ×）；
        - 全部控件不可聚焦时聚焦 .modal-content（此前会落到关闭按钮）。
        """
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof ModalManager === 'object'")
            page.evaluate(
                """() => {
                  const host = document.createElement('div');
                  host.id = 'focus-probe-modal';
                  host.className = 'modal';
                  host.innerHTML = (
                    '<div class="modal-content">'
                    + '<div class="modal-header">'
                    + '<span class="modal-title">焦点探针</span>'
                    + '<button type="button" class="modal-close" aria-label="关闭">'
                    + '&times;</button></div>'
                    + '<div class="modal-body">'
                    + '<input id="focus-probe-hidden" type="text" style="display:none">'
                    + '<input id="focus-probe-visible" type="text">'
                    + '</div></div>'
                  );
                  document.body.appendChild(host);
                }"""
            )
            try:
                with self.subTest(case="skips_css_hidden_control"):
                    page.evaluate("ModalManager.open('focus-probe-modal')")
                    page.wait_for_function(
                        "() => document.activeElement?.id === 'focus-probe-visible'")
                with self.subTest(case="falls_back_to_content"):
                    page.evaluate(
                        "() => { document.getElementById('focus-probe-visible')"
                        ".style.display = 'none';"
                        " ModalManager.close('focus-probe-modal');"
                        " ModalManager.open('focus-probe-modal'); }")
                    page.wait_for_function(
                        "() => document.activeElement?.classList"
                        "?.contains('modal-content')")
            finally:
                page.evaluate("ModalManager.close('focus-probe-modal')")
                page.evaluate("document.getElementById('focus-probe-modal')?.remove()")
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_cluster_worker_config_modal_focuses_input_and_escapes(self):
        """Cluster 独立控制器：打开即聚焦首个输入框，Escape 关闭弹框。"""
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            page.goto(f"{self.base_url}/cluster", wait_until="domcontentloaded")
            page.wait_for_function("typeof ClusterModalController === 'object'")
            page.evaluate(
                "() => { document.getElementById('worker-config-modal')"
                ".hidden = false; }")
            page.wait_for_function(
                "() => document.activeElement?.id === 'config-max-jobs'")
            self.assertFalse(page.evaluate(
                "() => document.activeElement?.id === 'close-config-modal'"))
            page.keyboard.press("Escape")
            page.wait_for_function(
                "() => document.getElementById('worker-config-modal').hidden")
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_tailscale_dialog_reads_status_without_elevation_and_refreshes_on_reopen(self):
        page = self.new_page()
        requests = []

        def respond(route):
            requests.append(route.request.method)
            if len(requests) == 1:
                route.fulfill(status=503, json={
                    "success": False, "code": "DEPENDENCY_UNAVAILABLE",
                    "error": "请由 Tailnet 管理员批准 Controller 设备接入",
                })
            else:
                route.fulfill(json={
                    "success": True, "connected": True, "public_url": "https://100.64.0.42:5001",
                })

        page.route("**/api/tailscale/**", respond)
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            trigger = page.locator('[data-click="showTailscaleInfoModal"]')
            panel = page.locator("#tailscale-info-modal")
            address = page.locator("#tailscale-url-display")
            trigger.click()
            expect(address).to_have_value("暂无访问地址")
            expect(page.locator("#toast")).to_contain_text("批准 Controller 设备接入")
            expect(page.locator("#elevate-modal")).to_be_hidden()
            panel.locator(".modal-close").click()
            trigger.click()
            expect(address).to_have_value("https://100.64.0.42:5001")
            self.assertEqual(requests, ["GET", "GET"])
        finally:
            page.close()

    def test_tailscale_reference_geometry_and_typography(self):
        """Reference-sized platform rows retain an intact frame and natural height."""
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.set_viewport_size({"width": 1672, "height": 941})
            page.evaluate("() => ModalManager.open('tailscale-info-modal')")
            report = page.locator("#tailscale-info-modal").evaluate(
                """modal => {
                    const content = modal.querySelector('.modal-content');
                    const box = content.getBoundingClientRect();
                    const title = modal.querySelector('.modal-title');
                    const label = modal.querySelector('.tech-tailscale-row label');
                    const input = modal.querySelector('.tech-tailscale-row input');
                    const btn = modal.querySelector('.tech-tailscale-row button');
                    return {
                        width: box.width,
                        height: box.height,
                        border: getComputedStyle(content).borderTopWidth,
                        clip: getComputedStyle(content).clipPath,
                        fontTitle: getComputedStyle(title).fontSize,
                        fontLabel: getComputedStyle(label).fontSize,
                        fontInput: getComputedStyle(input).fontSize,
                        fontButton: getComputedStyle(btn).fontSize,
                        brands: modal.querySelectorAll('.tech-brand-icon').length,
                        backdropColor: getComputedStyle(modal).backgroundColor,
                        backdropBlur: getComputedStyle(modal).backdropFilter,
                    };
                }"""
            )
            self.assertAlmostEqual(report["width"], 760, delta=2)
            self.assertLess(report["height"], 800)
            self.assertEqual(report["border"], "0px")
            self.assertTrue(report["clip"].startswith("polygon("), report)
            for key, value in (
                ("fontTitle", "16px"),
                ("fontLabel", "12px"),
                ("fontInput", "12px"),
                ("fontButton", "12px"),
            ):
                self.assertEqual(report[key], value, report)
            self.assertEqual(report["brands"], 4)
            self.assertEqual(report["backdropColor"], "rgba(0, 0, 0, 0.55)")
            self.assertIn("blur(3px)", report["backdropBlur"])
        finally:
            page.close()

    def test_firmware_and_route_modals_keep_full_borders(self):
        """Firmware and route panels remain bounded and readable."""
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.set_viewport_size({"width": 1440, "height": 960})
            page.evaluate("() => ModalManager.open('firmware-modal')")
            firmware = page.locator("#firmware-modal .modal-content")
            metrics = firmware.evaluate(
                """el => {
                    const rect = el.getBoundingClientRect();
                    return {width: rect.width, height: rect.height,
                            border: getComputedStyle(el).borderTopWidth,
                            clip: getComputedStyle(el).clipPath};
                }"""
            )
            self.assertAlmostEqual(metrics["width"], 1100, delta=2)
            self.assertLess(metrics["height"], 920)
            self.assertEqual(metrics["border"], "0px")
            self.assertTrue(metrics["clip"].startswith("polygon("), metrics)
            page.evaluate("() => ModalManager.close('firmware-modal')")
        finally:
            page.close()

    def test_main_shell_modals_fit_supported_viewports_and_stack_in_order(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof ModalManager === 'object'")
            modal_ids = page.locator(".modal[id]").evaluate_all(
                "(items) => items.map(item => item.id).filter(Boolean)"
            )
            viewports = [
                {"width": 1440, "height": 960},
                {"width": 768, "height": 720},
                {"width": 390, "height": 844},
                {"width": 844, "height": 390},
            ]

            for viewport in viewports:
                page.set_viewport_size(viewport)
                for modal_id in modal_ids:
                    with self.subTest(viewport=viewport, modal=modal_id):
                        page.evaluate("id => ModalManager.open(id)", modal_id)
                        report = page.locator(f"#{modal_id}").evaluate(
                            """modal => {
                              const content = modal.querySelector('.modal-content');
                              if (!content) return {missingContent: true};
                              const rect = content.getBoundingClientRect();
                              const controls = Array.from(content.querySelectorAll(
                                'button, [role="button"]'
                              )).filter(node => {
                                const style = getComputedStyle(node);
                                return style.display !== 'none' && style.visibility !== 'hidden';
                              });
                              return {
                                missingContent: false,
                                rect: {
                                  left: rect.left,
                                  top: rect.top,
                                  right: rect.right,
                                  bottom: rect.bottom,
                                  width: rect.width,
                                  height: rect.height
                                },
                                viewport: {width: innerWidth, height: innerHeight},
                                overflowControls: controls.filter(node =>
                                  node.clientWidth > 0 && node.scrollWidth > node.clientWidth + 2
                                ).map(node => node.id || node.className || node.tagName).slice(0, 8)
                              };
                            }"""
                        )
                        self.assertFalse(report["missingContent"], report)
                        rect = report["rect"]
                        self.assertGreater(rect["width"], 0, report)
                        self.assertGreater(rect["height"], 0, report)
                        self.assertGreaterEqual(rect["left"], -1, report)
                        self.assertGreaterEqual(rect["top"], -1, report)
                        self.assertLessEqual(rect["right"], report["viewport"]["width"] + 1, report)
                        self.assertLessEqual(rect["bottom"], report["viewport"]["height"] + 1, report)
                        self.assertEqual(report["overflowControls"], [], report)
                        if viewport["width"] >= 768 and viewport["height"] >= 560:
                            self.assertAlmostEqual(
                                (rect["left"] + rect["right"]) / 2,
                                report["viewport"]["width"] / 2,
                                delta=2,
                                msg=report,
                            )
                            self.assertAlmostEqual(
                                (rect["top"] + rect["bottom"]) / 2,
                                report["viewport"]["height"] / 2,
                                delta=2,
                                msg=report,
                            )
                        page.evaluate("id => ModalManager.close(id)", modal_id)

            first_id, second_id = modal_ids[:2]
            page.evaluate(
                "ids => { ModalManager.open(ids[0]); ModalManager.open(ids[1]); }",
                [first_id, second_id],
            )
            stack = page.evaluate(
                """ids => ({
                  active: ModalManager._activeModals.slice(),
                  firstZ: Number(getComputedStyle(document.getElementById(ids[0])).zIndex),
                  secondZ: Number(getComputedStyle(document.getElementById(ids[1])).zIndex),
                  firstInert: document.getElementById(ids[0]).inert,
                  secondInert: document.getElementById(ids[1]).inert
                })""",
                [first_id, second_id],
            )
            self.assertEqual(stack["active"][-2:], [first_id, second_id])
            self.assertGreater(stack["secondZ"], stack["firstZ"])
            self.assertTrue(stack["firstInert"])
            self.assertFalse(stack["secondInert"])
            page.keyboard.press("Escape")
            expect(page.locator(f"#{second_id}")).not_to_have_class(re.compile(r"show"))
            expect(page.locator(f"#{first_id}")).to_have_class(re.compile(r"show"))
            self.assertFalse(page.locator(f"#{first_id}").evaluate("modal => modal.inert"))
            page.keyboard.press("Escape")
            expect(page.locator(".modal.show")).to_have_count(0)
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_gms_update_monitor_notification_bridge_reaches_main_shell(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate(
                """
                const frame = document.createElement('iframe');
                frame.id = 'gms-update-monitor-smoke-frame';
                frame.src = '/gms-update-center';
                frame.style.display = 'none';
                document.body.appendChild(frame);
                """
            )
            frame = self.frame_for(page, "#gms-update-monitor-smoke-frame")
            frame.wait_for_function("typeof notifyUser === 'function'")
            frame.evaluate("notifyUser('GMS更新监控通知测试', 'ok', 'success')")
            expect(page.locator(".notification-badge")).to_be_visible()
        finally:
            page.close()

    def test_standalone_pages_keep_overlays_centered_and_inside_viewport(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))

        def assert_overlay_fits(selector, centered=False):
            report = page.locator(selector).evaluate(
                """overlay => {
                  const rect = overlay.getBoundingClientRect();
                  return {
                    left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom,
                    width: rect.width, height: rect.height,
                    viewportWidth: innerWidth, viewportHeight: innerHeight,
                    className: overlay.className,
                    transform: getComputedStyle(overlay).transform
                  };
                }"""
            )
            self.assertGreater(report["width"], 0, report)
            self.assertGreater(report["height"], 0, report)
            self.assertGreaterEqual(report["left"], -1, report)
            self.assertGreaterEqual(report["top"], -1, report)
            self.assertLessEqual(report["right"], report["viewportWidth"] + 1, report)
            self.assertLessEqual(report["bottom"], report["viewportHeight"] + 1, report)
            if centered:
                self.assertAlmostEqual(
                    (report["left"] + report["right"]) / 2,
                    report["viewportWidth"] / 2,
                    delta=2,
                    msg=report,
                )
                self.assertAlmostEqual(
                    (report["top"] + report["bottom"]) / 2,
                    report["viewportHeight"] / 2,
                    delta=2,
                    msg=report,
                )

        try:
            page.set_viewport_size({"width": 390, "height": 720})

            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.wait_for_function("typeof showModal === 'function'")
            redmine_ids = page.locator(".modal[id]").evaluate_all(
                "(items) => items.map(item => item.id)"
            )
            for modal_id in redmine_ids:
                page.evaluate("id => showModal(id)", modal_id)
                assert_overlay_fits(f"#{modal_id} .modal-content")
                page.evaluate("id => hideModal(id)", modal_id)

            page.goto(f"{self.base_url}/gerrit-dashboard", wait_until="domcontentloaded")
            page.wait_for_function("typeof showModal === 'function'")
            gerrit_ids = page.locator(".modal[id]").evaluate_all(
                "(items) => items.map(item => item.id)"
            )
            for modal_id in gerrit_ids:
                page.evaluate("id => showModal(id)", modal_id)
                assert_overlay_fits(f"#{modal_id} .modal-content")
                page.evaluate("id => hideModal(id)", modal_id)

            page.goto(f"{self.base_url}/cluster", wait_until="domcontentloaded")
            page.wait_for_function("typeof syncClusterModalState === 'function'")
            page.evaluate(
                """() => {
                  document.getElementById('onboarding').hidden = false;
                  document.getElementById('worker-config-modal').hidden = false;
                  syncClusterModalState();
                }"""
            )
            assert_overlay_fits("#onboarding .onboarding-modal")
            assert_overlay_fits("#worker-config-modal .onboarding-modal")
            self.assertTrue(page.locator("#onboarding").evaluate("modal => modal.inert"))
            page.keyboard.press("Escape")
            expect(page.locator("#worker-config-modal")).to_be_hidden()
            expect(page.locator("#onboarding")).to_be_visible()
            page.keyboard.press("Escape")
            expect(page.locator("#onboarding")).to_be_hidden()

            page.goto(f"{self.base_url}/automation", wait_until="domcontentloaded")
            page.wait_for_function("typeof openPlanImport === 'function'")
            page.evaluate("openPlanImport()")
            expect(page.locator("#workflow-pane-plan-import")).to_be_visible()
            assert_overlay_fits("#workflow-pane-plan-import .modal-content")
            page.keyboard.press("Escape")
            expect(page.locator("#workflow-pane-plan-import")).to_be_hidden()
            page.evaluate("void promptBuildPassword()")
            expect(page.locator(".password-backdrop")).to_be_visible()
            assert_overlay_fits(".password-dialog")
            page.keyboard.press("Escape")
            expect(page.locator(".password-backdrop")).to_have_count(0)

            # Desktop dialogs from each standalone workspace use the same
            # viewport-centered contract as the main shell modal manager.
            page.set_viewport_size({"width": 1440, "height": 960})
            for path, modal_ids in [
                ("/redmine-agent", redmine_ids),
                ("/gerrit-dashboard", gerrit_ids),
            ]:
                page.goto(f"{self.base_url}{path}", wait_until="domcontentloaded")
                page.wait_for_function("typeof showModal === 'function'")
                for modal_id in modal_ids:
                    with self.subTest(path=path, modal=modal_id):
                        page.evaluate("id => showModal(id)", modal_id)
                        assert_overlay_fits(f"#{modal_id} .modal-content", centered=True)
                        page.evaluate("id => hideModal(id)", modal_id)

            page.goto(f"{self.base_url}/cluster", wait_until="domcontentloaded")
            page.wait_for_function("typeof syncClusterModalState === 'function'")
            for modal_id in ["onboarding", "worker-config-modal"]:
                with self.subTest(path="/cluster", modal=modal_id):
                    page.evaluate(
                        "id => { document.getElementById(id).hidden = false; syncClusterModalState(); }",
                        modal_id,
                    )
                    assert_overlay_fits(
                        f"#{modal_id} .onboarding-modal", centered=True
                    )
                    page.evaluate(
                        "id => { document.getElementById(id).hidden = true; syncClusterModalState(); }",
                        modal_id,
                    )

            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_standalone_pages_have_no_uncontained_mobile_overflow(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        paths = [
            "/automation",
            "/cluster",
            "/redmine-agent",
            "/gerrit-dashboard",
            "/gms-update-center",
            "/templates/architecture.html",
        ]
        viewports = [
            {"width": 390, "height": 720},
            {"width": 844, "height": 390},
        ]
        try:
            for viewport in viewports:
                page.set_viewport_size(viewport)
                for path in paths:
                    with self.subTest(viewport=viewport, path=path):
                        page.goto(f"{self.base_url}{path}", wait_until="domcontentloaded")
                        page.wait_for_timeout(100)
                        report = page.evaluate(
                            """() => {
                              const viewportWidth = innerWidth;
                              const isVisible = node => {
                                const style = getComputedStyle(node);
                                return style.display !== 'none'
                                  && style.visibility !== 'hidden'
                                  && !node.closest('[aria-hidden="true"]')
                                  && node.getClientRects().length > 0;
                              };
                              const hasHorizontalContainer = node => {
                                for (let parent = node.parentElement;
                                     parent && parent !== document.body;
                                     parent = parent.parentElement) {
                                  const overflow = getComputedStyle(parent).overflowX;
                                  if (overflow === 'auto' || overflow === 'scroll') return true;
                                }
                                return false;
                              };
                              const leaks = Array.from(document.querySelectorAll(
                                'button, input, select, textarea, a[href]'
                              )).filter(isVisible).filter(node => {
                                const rect = node.getBoundingClientRect();
                                return (rect.left < -1 || rect.right > viewportWidth + 1)
                                  && !hasHorizontalContainer(node);
                              }).map(node => ({
                                tag: node.tagName,
                                id: node.id,
                                className: String(node.className || ''),
                                text: String(node.textContent || node.value || '').trim().slice(0, 80),
                                rect: {
                                  left: node.getBoundingClientRect().left,
                                  right: node.getBoundingClientRect().right
                                }
                              })).slice(0, 12);
                              const clippedButtons = Array.from(document.querySelectorAll(
                                'button, [role="button"]'
                              )).filter(isVisible).filter(node =>
                                node.clientWidth > 0 && node.scrollWidth > node.clientWidth + 2
                              ).map(node => node.id || String(node.className || '') || node.textContent)
                                .slice(0, 12);
                              return {
                                viewportWidth,
                                documentWidth: document.documentElement.scrollWidth,
                                leaks,
                                clippedButtons
                              };
                            }"""
                        )
                        self.assertLessEqual(
                            report["documentWidth"], report["viewportWidth"] + 1, report
                        )
                        self.assertEqual(report["leaks"], [], report)
                        self.assertEqual(report["clippedButtons"], [], report)
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_shell_pages_keep_visible_controls_accessible_and_inside_viewport(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            for viewport in [
                {"width": 1440, "height": 960},
                {"width": 390, "height": 720},
            ]:
                page.set_viewport_size(viewport)
                for page_name in self.visible_sidebar_pages(page):
                    self.show_all_sidebar_pages(page)
                    page.evaluate("name => switchPage(name, null)", page_name)
                    report = page.locator(f"#page-{page_name}").evaluate(
                        """container => {
                          const bounds = container.getBoundingClientRect();
                          const isVisible = node => {
                            const style = getComputedStyle(node);
                            const rect = node.getBoundingClientRect();
                            return style.display !== 'none'
                              && style.visibility !== 'hidden'
                              && !node.closest('[aria-hidden="true"]')
                              && rect.width > 0 && rect.height > 0;
                          };
                          const hasHorizontalContainer = node => {
                            for (let parent = node.parentElement;
                                 parent && parent !== container;
                                 parent = parent.parentElement) {
                              const overflow = getComputedStyle(parent).overflowX;
                              if (overflow === 'auto' || overflow === 'scroll') return true;
                            }
                            return false;
                          };
                          const controls = Array.from(container.querySelectorAll(
                            'button, input, select, textarea, a[href]'
                          )).filter(isVisible);
                          return {
                            container: {
                              left: bounds.left, right: bounds.right,
                              width: bounds.width, viewportWidth: innerWidth
                            },
                            leaks: controls.filter(node => {
                              const rect = node.getBoundingClientRect();
                              return (rect.left < bounds.left - 1
                                || rect.right > Math.min(bounds.right, innerWidth) + 1)
                                && !hasHorizontalContainer(node);
                            }).map(node => ({
                              tag: node.tagName,
                              id: node.id,
                              text: String(node.textContent || node.value || '').trim().slice(0, 80),
                              rect: {
                                left: node.getBoundingClientRect().left,
                                right: node.getBoundingClientRect().right
                              }
                            })).slice(0, 12),
                            clippedButtons: controls.filter(node =>
                              (node.tagName === 'BUTTON' || node.getAttribute('role') === 'button')
                              && node.clientWidth > 0
                              && node.scrollWidth > node.clientWidth + 2
                            ).map(node => node.id || node.textContent).slice(0, 12),
                            undersizedPointerTargets: Array.from(container.querySelectorAll(
                              'button, [role="button"], select, input[type="button"], '
                                + 'input[type="submit"], input[type="reset"], input[type="file"]'
                            )).filter(isVisible).filter(node => {
                              const rect = node.getBoundingClientRect();
                              return rect.width < 24 || rect.height < 24;
                            }).map(node => {
                              const rect = node.getBoundingClientRect();
                              return {
                                tag: node.tagName,
                                id: node.id,
                                className: node.className,
                                text: String(node.textContent || node.value || '').trim().slice(0, 80),
                                width: rect.width,
                                height: rect.height
                              };
                            }).slice(0, 20)
                          };
                        }"""
                    )
                    self.assertGreater(report["container"]["width"], 0, report)
                    self.assertGreaterEqual(report["container"]["left"], -1, report)
                    self.assertLessEqual(
                        report["container"]["right"],
                        report["container"]["viewportWidth"] + 1,
                        report,
                    )
                    self.assertEqual(report["leaks"], [], report)
                    self.assertEqual(report["clippedButtons"], [], report)
                    self.assertEqual(report["undersizedPointerTargets"], [], report)
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()


    def test_shared_minimized_window_keeps_request_focus_and_scroll_until_close(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.evaluate("""() => {
                const modal = document.getElementById('test-results-modal');
                const list = document.getElementById('test-results-list');
                list.replaceChildren(Object.assign(document.createElement('div'), {
                    textContent: 'scroll fixture',
                    style: 'height:2400px',
                }));
                window.__minimizeCloseCount = 0;
                ModalManager.onClose(modal.id, () => window.__minimizeCloseCount++);
                ModalManager.open(modal.id);
            }""")
            modal = page.locator('#test-results-modal')
            expect(modal).to_be_visible()
            page.evaluate("""() => {
                const modal = document.getElementById('test-results-modal');
                window.__minimizeToken = ModalLifecycle.beginRequest(modal);
                document.getElementById('test-results-list').scrollTop = 100;
                modal.querySelector('.modal-window-minimize').focus();
            }""")
            modal.locator('.modal-window-minimize').click()
            expect(modal).to_be_hidden()
            chip = page.locator('[data-modal-for="test-results-modal"]')
            expect(chip).to_be_visible()
            self.assertTrue(page.evaluate("ModalLifecycle.isMinimized('test-results-modal')"))
            self.assertTrue(page.evaluate("""ModalLifecycle.isCurrentRequest(
                document.getElementById('test-results-modal'), window.__minimizeToken)"""))
            self.assertEqual(page.evaluate("window.__minimizeCloseCount"), 0)
            page.evaluate("ModalManager.restore('test-results-modal')")
            expect(modal).to_be_visible()
            expect(chip).to_be_hidden()
            self.assertEqual(page.locator('#test-results-list').evaluate('el => el.scrollTop'), 100)
            self.assertFalse(page.evaluate("ModalLifecycle.isMinimized('test-results-modal')"))
            modal.locator('.modal-window-minimize').click()
            page.evaluate("ModalManager.closeAll()")
            expect(chip).to_be_hidden()
            self.assertEqual(page.evaluate("ModalLifecycle.minimizedIds()"), [])
            self.assertFalse(page.evaluate("""ModalLifecycle.isCurrentRequest(
                document.getElementById('test-results-modal'), window.__minimizeToken)"""))
            self.assertEqual(page.evaluate("window.__minimizeCloseCount"), 1)
        finally:
            page.close()


    def test_every_minimized_shell_window_uses_real_header_and_dock_actions(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            expected_ids = [
                "test-results-modal", "device-config-modal", "ui-control-modal",
                "kb-upload-modal", "report-diagnosis-modal",
            ]
            self.assertCountEqual(
                page.locator(".modal-minimized-chip[data-modal-for]").evaluate_all(
                    "nodes => nodes.map(node => node.dataset.modalFor)"
                ), expected_ids,
            )
            for width in (1792, 1280, 768, 390):
                page.set_viewport_size({"width": width, "height": 856})
                for modal_id in expected_ids:
                    with self.subTest(width=width, modal=modal_id):
                        # Use the production markup and delegated actions; seed
                        # local view identities without dispatching device actions.
                        page.evaluate("""id => {
                            if (id === 'device-config-modal') {
                                dcfgDeviceSerial = 'fixture-device';
                                ModalManager.onClose(id, resetDeviceConfigExplorer);
                            }
                            if (id === 'ui-control-modal') {
                                uiControlSerial = 'fixture-device';
                                ModalManager.onClose(id, resetUiControl);
                            }
                            ModalManager.open(id);
                            window.__windowToken = ModalLifecycle.beginRequest(document.getElementById(id));
                        }""", modal_id)
                        modal = page.locator("#" + modal_id)
                        chip = page.locator('[data-modal-for="' + modal_id + '"]')
                        minimize = modal.locator(".modal-window-minimize")
                        expect(minimize).to_be_visible()
                        minimize.click()
                        expect(modal).to_be_hidden()
                        expect(chip).to_be_visible()
                        self.assertEqual(page.evaluate("ModalLifecycle.minimizedIds()"), [modal_id])
                        self.assertTrue(page.evaluate("""id => ModalLifecycle.isCurrentRequest(
                            document.getElementById(id), window.__windowToken)""", modal_id))
                        self.assertFalse(page.evaluate("document.body.classList.contains('modal-open')"))
                        expect(chip.locator("button").first).to_be_focused()
                        chip.locator("button").first.click()
                        expect(modal).to_be_visible()
                        expect(chip).to_be_hidden()
                        self.assertEqual(page.evaluate("ModalLifecycle.minimizedIds()"), [])
                        minimize.click()
                        chip.get_by_role("button", name="关闭", exact=True).click()
                        expect(chip).to_be_hidden()
                        expect(modal).to_be_hidden()
                        self.assertFalse(page.evaluate("""id => ModalLifecycle.isCurrentRequest(
                            document.getElementById(id), window.__windowToken)""", modal_id))
                        self.assertEqual(page.evaluate("ModalLifecycle.minimizedIds()"), [])
                        self.assertEqual(page.evaluate("""id => id === 'device-config-modal' ? dcfgDeviceSerial
                            : id === 'ui-control-modal' ? uiControlSerial : null""", modal_id), None)
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_embedded_minimized_window_restores_or_discards_on_real_document(self):
        page = self.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            page.goto(f"{self.base_url}/redmine-agent", wait_until="domcontentloaded")
            page.wait_for_function("typeof EmbeddedModalController === 'object'")
            # Redmine does not expose a production minimize button today.
            # Exercise its actual loaded controller with a static test-only window.
            page.evaluate("""() => {
                const origin = document.createElement('button');
                origin.id = 'fixture-window-origin';
                origin.textContent = 'fixture origin';
                document.body.append(origin);
                const modal = document.createElement('div');
                modal.id = 'fixture-window-modal';
                modal.className = 'modal';
                modal.innerHTML = '<div class="modal-content"><button id="fixture-minimize">−</button>'
                    + '<div id="fixture-scroll" style="height:80px;overflow:auto">'
                    + '<div style="height:400px"><input id="fixture-value" value="draft"></div></div></div>';
                document.body.append(modal);
                const chip = document.createElement('div');
                chip.className = 'modal-minimized-chip';
                chip.dataset.modalFor = modal.id;
                chip.style.display = 'none';
                chip.innerHTML = '<span class="modal-minimized-title"></span><button>恢复</button>';
                document.body.append(chip);
                chip.querySelector('button').addEventListener('click', () => EmbeddedModalController.restore(modal.id));
                modal.querySelector('#fixture-minimize').addEventListener('click',
                    () => EmbeddedModalController.minimize(modal.id, 'fixture'));
                origin.focus();
                EmbeddedModalController.open(modal.id);
                window.__fixtureToken = ModalLifecycle.beginRequest(modal);
            }""")
            modal = page.locator("#fixture-window-modal")
            chip = page.locator('[data-modal-for="fixture-window-modal"]')
            expect(modal).to_be_visible()
            page.locator("#fixture-value").fill("draft retained")
            page.locator("#fixture-scroll").evaluate("el => el.scrollTop = 70")
            page.locator("#fixture-minimize").click()
            expect(chip).to_be_visible()
            expect(chip.get_by_role("button", name="恢复")).to_be_focused()
            expect(modal).to_be_hidden()
            self.assertFalse(page.locator("#fixture-window-origin").evaluate("el => el.inert"))
            chip.get_by_role("button", name="恢复").click()
            expect(modal).to_be_visible()
            expect(page.locator("#fixture-value")).to_have_value("draft retained")
            self.assertEqual(page.locator("#fixture-scroll").evaluate("el => el.scrollTop"), 70)
            self.assertTrue(page.evaluate("""ModalLifecycle.isCurrentRequest(
                document.getElementById('fixture-window-modal'), window.__fixtureToken)"""))
            page.locator("#fixture-minimize").click()
            page.evaluate("EmbeddedModalController.open('fixture-window-modal')")
            expect(chip).to_be_hidden()
            self.assertFalse(page.evaluate("""ModalLifecycle.isCurrentRequest(
                document.getElementById('fixture-window-modal'), window.__fixtureToken)"""))
            self.assertEqual(page.locator("#fixture-scroll").evaluate("el => el.scrollTop"), 0)
            page.locator("#fixture-minimize").click()
            page.evaluate("EmbeddedModalController.remove('fixture-window-modal')")
            expect(modal).to_have_count(0)
            expect(chip).to_be_hidden()
            self.assertEqual(page.evaluate("ModalLifecycle.minimizedIds()"), [])
            self.assertFalse(page.evaluate("document.body.classList.contains('modal-open')"))
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()


    def test_background_minimized_close_preserves_active_window_focus(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.close_initial_modals(page)
            page.evaluate("""() => {
                ModalManager.open('test-results-modal');
                ModalManager.minimize('test-results-modal', 'fixture');
                ModalManager.open('wifi-modal');
            }""")
            active = page.locator("#wifi-modal")
            expect(active).to_be_visible()
            field = active.locator("input:not([type=hidden])").last
            field.focus()
            page.evaluate("ModalManager.close('test-results-modal')")
            expect(field).to_be_focused()
            expect(active).to_be_visible()
            self.assertEqual(page.evaluate("ModalLifecycle.minimizedIds()"), [])
            page.evaluate("ModalManager.closeAll()")
            self.assertFalse(page.evaluate("document.body.classList.contains('modal-open')"))
        finally:
            page.close()
