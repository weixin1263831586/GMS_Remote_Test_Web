"""AOA replay targets the inventory transport id and stops on isolated locks."""

import json

from playwright.sync_api import expect

from tests.runtime_ui.harness import RuntimeUiHarness


def respond(route, payload):
    route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))


class RuntimeAoaReplayTargetTests(RuntimeUiHarness):
    PROFILES = [{"id": "p1", "name": "回放模板", "commands": ["click 180 525"],
                 "wait_adb_seconds": 5}]

    def open_replay(self, page, devices):
        page.route('**/api/devices/aoa/**',
                   lambda route: respond(route, {"success": True, "profiles": self.PROFILES}))
        self.goto_shell(page)
        page.evaluate("switchPage('devices')")
        page.evaluate("aoaViewToggle(true)")
        page.evaluate('devices => aoaSyncDeviceSources(devices)', devices)
        page.locator('#aoa-replay-worker').select_option('worker-1')
        return page.locator('#aoa-replay-device')

    def select_replay(self, page, option_value):
        page.locator('#aoa-replay-device').select_option(option_value)
        # aoaReplaySelected asks the shell confirm dialog; stub that entry, not a
        # different dialog API, or the evaluate would wait for a real click.
        page.evaluate("""() => {
            window.showConfirmDialog = async () => true;
            state.aoaPlaybackRequests = [];
            window.aoaApi = (url, options) => {
                state.aoaPlaybackRequests.push([url, options?.body || null]);
                return Promise.resolve({success: true, command_id: 'cmd-1', result: {success: true}});
            };
        }""")

    def test_transport_id_is_the_replay_target_and_serial_stays_visible(self):
        """An IP transport id is submitted; ro.serialno stays the option label."""
        page = self.new_page()
        try:
            select = self.open_replay(page, [{
                'device_id': '192.0.2.50:5555', 'serial_no': 'RK3588GMS2', 'worker_id': 'worker-1',
                'transport': 'local_usb', 'state': 'available', 'model': 'RK3588',
            }])
            expect(select).to_have_value('192.0.2.50:5555')
            expect(select.locator('option:checked')).to_have_text('RK3588GMS2')
            self.select_replay(page, '192.0.2.50:5555')
            page.evaluate("aoaReplaySelected('p1')")
            page.wait_for_function("state.aoaPlaybackRequests.length === 1")
            request = page.evaluate("state.aoaPlaybackRequests[0]")
            self.assertEqual(request[0], '/api/devices/aoa/recover')
            self.assertEqual(request[1]['worker_id'], 'worker-1')
            self.assertEqual(request[1]['device'], '192.0.2.50:5555')
        finally:
            page.close()

    def test_legacy_serial_only_device_keeps_working(self):
        """A fixture or projection with only serial fields still replays."""
        page = self.new_page()
        try:
            select = self.open_replay(page, [{
                'serial_no': 'LEGACY-1', 'worker_id': 'worker-1',
                'transport': 'local_usb', 'state': 'available',
            }])
            expect(select).to_have_value('LEGACY-1')
            self.select_replay(page, 'LEGACY-1')
            page.evaluate("aoaReplaySelected('p1')")
            page.wait_for_function("state.aoaPlaybackRequests.length === 1")
            request = page.evaluate("state.aoaPlaybackRequests[0]")
            self.assertEqual(request[1]['device'], 'LEGACY-1')
        finally:
            page.close()

    def test_isolated_lock_is_flagged_and_never_recovered(self):
        """A review_required target is announced and sends no /recover."""
        page = self.new_page()
        try:
            select = self.open_replay(page, [{
                'device_id': 'RK3588GMS2', 'serial_no': 'RK3588GMS2', 'worker_id': 'worker-1',
                'transport': 'local_usb', 'state': 'available',
                'claim_status': 'review_required', 'locked_by': 'qa-user',
            }])
            expect(select.locator('option:checked')).to_contain_text('占用待审核')
            self.select_replay(page, 'RK3588GMS2')
            page.evaluate("aoaReplaySelected('p1')")
            expect(page.locator('.toast').filter(has_text='审核释放')).to_have_count(1)
            expect(page.locator('#aoa-run-status')).to_have_text('目标设备占用待审核')
            self.assertEqual(page.evaluate("state.aoaPlaybackRequests"), [])
            # Probing stays available: aoa_probe is a read-only diagnostic.
            # Do not await the probe flow here; only its dispatch matters.
            page.evaluate("() => { aoaProbeStart(); }")
            page.wait_for_function(
                "state.aoaPlaybackRequests.some(r => r[0] === '/api/devices/aoa/probe')")
        finally:
            page.close()

    def test_claim_isolated_during_confirmation_is_refused_by_the_backend(self):
        """A claim isolated after the dialog opened is reported as an audit, not a failure."""
        page = self.new_page()
        try:
            self.open_replay(page, [{
                'device_id': 'RK3588GMS2', 'serial_no': 'RK3588GMS2', 'worker_id': 'worker-1',
                'transport': 'local_usb', 'state': 'available',
            }])
            page.evaluate("""() => {
                window.showConfirmDialog = async () => {
                    // The lock is isolated for review while the user decides,
                    // so the local list is stale when the request goes out.
                    aoaSyncDeviceSources([{device_id: 'RK3588GMS2', serial_no: 'RK3588GMS2',
                        worker_id: 'worker-1', transport: 'local_usb', state: 'available',
                        claim_status: 'review_required', locked_by: 'qa-user'}]);
                    return true;
                };
                // Reject at the transport layer so the real aoaApi error mapping
                // (details.reason -> claimReviewRequired) is exercised.
                state.aoaReleaseCalls = [];
                window.GmsApi.requestJson = (url, options) => {
                    state.aoaReleaseCalls.push([url, options?.body || null]);
                    return Promise.reject(Object.assign(
                        new Error('设备已隔离待审核，请先确认旧任务和远端操作已退出'),
                        {status: 409, details: {reason: 'device_claim_review_required'}}));
                };
            }""")
            page.evaluate("aoaReplaySelected('p1')")
            expect(page.locator('#aoa-run-status')).to_have_text('目标设备占用待审核')
            expect(page.locator('.toast').filter(has_text='审核释放')).to_have_count(1)
            # The structured reason routes to the audit path: the only replay
            # dispatch is the refused /recover, and no release endpoint is
            # called from AOA (the list refresh may issue unrelated reads).
            page.wait_for_timeout(300)
            urls = [call[0] for call in page.evaluate("state.aoaReleaseCalls")]
            self.assertIn('/api/devices/aoa/recover', urls)
            self.assertFalse([url for url in urls if 'release' in url], urls)
            self.assertNotIn('回放失败', page.locator('#aoa-run-status').text_content())
        finally:
            page.close()

    def test_ordinary_claim_and_usb_only_device_still_replay(self):
        """Active claims and USB-only devices keep the existing replay conditions."""
        page = self.new_page()
        try:
            select = self.open_replay(page, [
                {'device_id': 'RK3588GMS3', 'serial_no': 'RK3588GMS3', 'worker_id': 'worker-1',
                 'transport': 'local_usb', 'state': 'available', 'claim_status': 'active',
                 'locked_by': 'qa-user'},
                {'device_id': 'RK3588GMS4', 'serial_no': 'RK3588GMS4', 'worker_id': 'worker-1',
                 'transport': 'local_usb', 'state': 'usb_only'},
            ])
            for value in ('RK3588GMS3', 'RK3588GMS4'):
                with self.subTest(device=value):
                    page.evaluate('value => { state.aoaPlaybackRequests = []; }', value)
                    self.select_replay(page, value)
                    page.evaluate("aoaReplaySelected('p1')")
                    page.wait_for_function("state.aoaPlaybackRequests.length === 1")
                    request = page.evaluate("state.aoaPlaybackRequests[0]")
                    self.assertEqual(request[1]['device'], value)
            expect(select.locator('option[value="RK3588GMS3"]')).not_to_contain_text('占用待审核')
        finally:
            page.close()
