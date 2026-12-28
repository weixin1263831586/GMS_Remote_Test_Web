"""AOA runtime UI interactions: comments, device refresh, debug sessions, replay targets and HID modes."""
import json
import tempfile
from pathlib import Path

from tests.runtime_ui.harness import RuntimeUiHarness, expect
from tests.runtime_ui.test_aoa_workbench import json_response


def _respond(route, payload):
    route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))


class RuntimeAoaCommentTests(RuntimeUiHarness):
    def test_annotations_follow_commands_through_save_export_import_and_replay(self):
        page, writes, replays = self.new_page(), [], []
        profile = {"id": "notes", "name": "Annotated", "wait_adb_seconds": 60,
                   "commands": ["click 180 520", "sleep 800", "back", "sleep 2000"],
                   "metadata": {"command_comments": ["点击 Start", "等待 Start", "返回", "等待返回"]}}

        def reply(route):
            if route.request.method == 'GET':
                result = {"success": True, "profiles": [profile]}
            elif route.request.url.endswith('/recover'):
                replays.append(route.request.post_data_json)
                result = {"success": True, "commands_executed": 2, "adb_recovered": True}
            else:
                writes.append(route.request.post_data_json)
                profile.update(writes[-1])
                result = {"success": True, "profile": profile}
            route.fulfill(content_type='application/json', body=json.dumps(result))

        try:
            page.route('**/api/devices/aoa/**', reply)
            page.route('**/api/devices/management*', lambda route: route.fulfill(
                content_type='application/json', body=json.dumps({"success": True, "devices": [], "groups": []})))
            page.route('**/api/cluster/devices*', lambda route: route.fulfill(
                content_type='application/json', body=json.dumps({"success": True, "devices": []})))
            self.goto_shell(page)
            page.evaluate("""async () => {
                switchPage('devices'); await aoaViewToggle(true);
                window.showConfirmDialog = async () => true;
            }""")
            page.get_by_role('button', name='载入选中配置', exact=True).click()
            first = page.locator('#aoa-command-list > li').first
            before = first.bounding_box()
            first.locator('.aoa-command-comment').fill('点击 Start <img src=x onerror=alert(1)>')
            first.locator('.aoa-command-comment').press('Enter')
            expect(first.locator('.aoa-command-comment')).to_have_value('点击 Start <img src=x onerror=alert(1)>')
            assert first.bounding_box() == before
            code_box = first.locator('code').bounding_box()
            note_box = first.locator('.aoa-command-comment').bounding_box()
            assert abs(code_box['y'] + code_box['height'] / 2 - note_box['y'] - note_box['height'] / 2) < 1
            expect(first.locator('img')).to_have_count(0)
            assert writes == []
            first.get_by_role('button', name='删除', exact=True).click()
            expect(page.locator('#aoa-command-list > li').first.locator('.aoa-command-comment')).to_have_value('等待 Start')
            page.get_by_role('button', name='撤销', exact=True).click()
            expect(page.locator('#aoa-command-count')).to_have_text('1')
            page.locator('#aoa-command-input').fill('home')
            page.locator('[data-click="aoaCommandAdd"]').click()
            assert page.evaluate('aoaCurrentComments()') == ['等待 Start', '']
            page.locator('#aoa-command-list > li').last.locator('.aoa-command-comment').fill('返回桌面')
            # Saving the profile also commits an open comment editor.
            page.get_by_role('button', name='保存当前命令', exact=True).click()
            expect(page.locator('#aoa-run-status')).to_contain_text('已保存')
            assert writes[-1]['commands'] == ['sleep 800', 'home']
            assert writes[-1]['metadata']['command_comments'] == ['等待 Start', '返回桌面']
            with page.expect_download() as download:
                page.locator('[data-click="aoaCommandsExport"]').click()
            exported = json.loads(Path(download.value.path()).read_text())
            assert exported['metadata']['command_comments'] == ['等待 Start', '返回桌面']
            page.locator('[data-click="aoaCommandsClear"]').click()
            page.locator('#aoa-command-file').set_input_files({
                'name': 'annotated.json', 'mimeType': 'application/json', 'buffer': json.dumps(exported).encode()})
            page.wait_for_function("[...document.querySelectorAll('.aoa-command-comment')].map(node => node.value).join('|') === '等待 Start|返回桌面'")
            page.evaluate("aoaPanelState.profiles[0].metadata.command_comments = ['其他配置注释A', '其他配置注释B']")
            page.locator('#aoa-hid-touch-mode').select_option('direct')
            assert page.evaluate('aoaCurrentComments()') == ['等待 Start', '返回桌面']
            page.evaluate("aoaSyncDeviceSources([{serial_no:'TARGET',worker_id:'w',state:'usb_only',transport:'local_usb'}])")
            page.locator('[data-click="aoaReplaySelected"]').click()
            expect(page.locator('#aoa-run-status')).to_have_text('回放完成')
            assert replays[0]['commands'] == ['sleep 800', 'home']
            assert replays[0]['metadata']['command_comments'] == ['等待 Start', '返回桌面']
        finally:
            page.close()

    def test_new_column_order_widths_and_responsive_layout(self):
        page = self.new_page()
        try:
            page.route('**/api/devices/aoa/**', lambda route: route.fulfill(
                content_type='application/json', body=json.dumps({"success": True, "profiles": []})))
            self.goto_shell(page)
            page.evaluate("async () => {switchPage('devices'); await aoaViewToggle(true);}")
            for width, height in [(1920, 1080), (1366, 768), (1280, 720)]:
                page.set_viewport_size({'width': width, 'height': height})
                screen = page.locator('.aoa-screen-column').bounding_box()
                commands = page.locator('.aoa-command-column').bounding_box()
                config = page.locator('.aoa-config-column').bounding_box()
                assert screen['x'] < commands['x'] < config['x']
                assert screen['width'] < config['width'] < commands['width']
                assert page.locator('.aoa-config-column').evaluate('(node) => node.scrollHeight <= node.clientHeight + 1')
            page.set_viewport_size({'width': 1000, 'height': 800})
            assert page.locator('.aoa-config-column').bounding_box()['y'] > page.locator('.aoa-command-column').bounding_box()['y']
            page.set_viewport_size({'width': 640, 'height': 960})
            assert page.locator('.aoa-screen-column').bounding_box()['y'] < page.locator('.aoa-command-column').bounding_box()['y'] < page.locator('.aoa-config-column').bounding_box()['y']
        finally:
            page.close()


class RuntimeAoaDeviceRefreshTests(RuntimeUiHarness):
    def prepare(self, page, inventory):
        reads, writes = [], []

        def management(route):
            reads.append(route.request.url)
            route.fulfill(content_type='application/json', body=json.dumps({
                'success': True, 'devices': inventory, 'groups': []}))

        def aoa(route):
            if route.request.method != 'GET':
                writes.append(route.request.post_data_json)
            route.fulfill(content_type='application/json', body='{"success":true,"profiles":[]}')

        page.route('**/api/devices/management*', management)
        page.route('**/api/devices/groups', lambda route: route.fulfill(
            content_type='application/json', body='{"success":true,"groups":[]}'))
        page.route('**/api/devices/aoa/**', aoa)
        self.goto_shell(page)
        page.evaluate("async () => {switchPage('devices'); await aoaViewToggle(true);}")
        page.locator('#aoa-replay-worker').select_option('ats-worker-controller')
        page.locator('#aoa-replay-device').select_option('RK3576GMS1')
        return reads, writes

    @staticmethod
    def device(serial, model='Box'):
        return {'serial_no': serial, 'worker_id': 'ats-worker-controller',
                'transport': 'local_usb', 'status': 'available', 'model': model}

    def test_poll_recovers_rebooted_target_without_switching_to_other_device(self):
        page = self.new_page()
        inventory = [self.device('OTHER'), self.device('RK3576GMS1')]
        try:
            page.clock.install()
            reads, writes = self.prepare(page, inventory)
            page.locator('#aoa-record-device').evaluate("node => {node.value = 'RK3576GMS1';}")
            assert page.evaluate('devicesPolling && !devicesPolling.signal.aborted')
            inventory[:] = [self.device('OTHER')]
            count = len(reads)
            page.clock.fast_forward(10010)
            expect(page.locator('#aoa-replay-device')).to_have_value('RK3576GMS1')
            expect(page.locator('#aoa-replay-device option:checked')).to_contain_text('暂未枚举')
            expect(page.locator('#aoa-record-device')).to_have_value('RK3576GMS1')
            assert len(reads) > count
            inventory[:] = [self.device('OTHER'), self.device('RK3576GMS1', 'SSI_17_on_ARM64'),
                            self.device('NEW-USB')]
            page.clock.fast_forward(10010)
            for selector in ('#aoa-record-device', '#aoa-replay-device'):
                picker = page.locator(selector)
                expect(picker).to_have_value('RK3576GMS1')
                expect(picker.locator('option')).to_have_text(['OTHER', 'RK3576GMS1', 'NEW-USB'])
                expect(picker.locator('option:checked')).to_have_attribute(
                    'title', 'RK3576GMS1 · SSI_17_on_ARM64')
                expect(picker.locator('selectedcontent .ui-device-option-label')).to_have_text('RK3576GMS1')
                expect(picker.locator('selectedcontent .ui-device-option-label')).to_have_attribute(
                    'title', 'RK3576GMS1 · SSI_17_on_ARM64')
                expect(picker.locator('option:checked .ui-device-option-label')).to_have_css(
                    'white-space', 'nowrap')
            page.locator('#aoa-replay-device').select_option('OTHER')
            expect(page.locator('#aoa-replay-device selectedcontent .ui-device-option-label')).to_have_text('OTHER')
            page.locator('#aoa-replay-device').select_option('RK3576GMS1')
            expect(page.locator('#aoa-replay-device option[value="NEW-USB"]')).to_have_count(1)
            # An identical inventory keeps the same native option nodes.
            page.evaluate("window.selectedTargetOption = aoaEl('aoa-replay-device').selectedOptions[0]")
            page.clock.fast_forward(10010)
            page.wait_for_function("selectedTargetOption === aoaEl('aoa-replay-device').selectedOptions[0]")
            assert writes == []
            page.evaluate("switchPage('reports')")
            page.wait_for_function('devicesPolling === null')
        finally:
            page.close()

    def test_arrow_away_while_aoa_opens_is_not_a_click_failure(self):
        page = self.new_page()
        errors = []
        page.on('console', lambda message: errors.append(message.text) if message.type == 'error' else None)
        held = []
        page.route('**/api/devices/management*', lambda route: held.append(route))
        page.route('**/api/devices/groups', lambda route: route.fulfill(
            content_type='application/json', body='{"success":true,"groups":[]}'))
        page.route('**/api/devices/aoa/**', lambda route: route.fulfill(
            content_type='application/json', body='{"success":true,"profiles":[]}'))
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('devices')")
            page.wait_for_function('currentPage === "devices"')
            for _ in range(40):
                if held:
                    break
                page.wait_for_timeout(50)
            self.assertTrue(held, 'devices inventory request did not start')
            page.locator('#aoa-tab').click()
            page.keyboard.press('ArrowDown')
            page.wait_for_function('currentPage !== "devices"')
            page.wait_for_timeout(300)
            self.assertFalse([text for text in errors if 'act-bridge' in text or 'aborted' in text])
            expect(page.locator('#toast')).not_to_contain_text('signal is aborted')
        finally:
            for route in held:
                try:
                    route.fulfill(content_type='application/json', body='{"success":true,"devices":[],"groups":[]}')
                except Exception:
                    pass
            page.close()

    def test_worker_event_refreshes_inventory_and_preserves_hid_binding(self):
        page = self.new_page()
        inventory = [self.device('OTHER'), self.device('RK3576GMS1')]
        try:
            page.clock.install()
            reads, writes = self.prepare(page, inventory)
            page.evaluate("""Object.assign(aoaDebugState, {
                id:'debug-session', worker:'ats-worker-controller', device:'RK3576GMS1'
            }); aoaDebugButtonState();""")
            inventory[:] = [self.device('OTHER')]
            count = len(reads)
            page.evaluate("handleServerEvent('worker.availability_changed', {worker_id:'ats-worker-controller',status:'offline'})")
            page.clock.fast_forward(300)
            expect(page.locator('#aoa-replay-device option:checked')).to_contain_text('暂未枚举')
            expect(page.locator('#aoa-replay-device')).to_have_value('RK3576GMS1')
            expect(page.locator('#aoa-replay-device')).to_be_disabled()
            assert len(reads) > count
            assert page.evaluate('aoaDebugState.device') == 'RK3576GMS1'
            assert writes == []
            page.evaluate('aoaDebugReset()')
        finally:
            page.close()


class RuntimeAoaDebugSessionTests(RuntimeUiHarness):
    def open_workbench(self, page):
        page.route('**/api/devices/management', lambda route: route.fulfill(json={
            'success': True, 'devices': [{'serial_no': 'TARGET', 'worker_id': 'worker-1', 'state': 'usb_only'}],
        }))
        self.goto_shell(page)
        page.evaluate("switchPage('devices')")
        page.evaluate("aoaViewToggle(true)")
        page.evaluate("""aoaSyncDeviceSources([{serial_no:'TARGET',worker_id:'worker-1',transport:'local_usb',state:'usb_only'}]);
            aoaPanelState.commands=['click 180 525','back']; aoaRenderCommands();""")
        page.locator('#aoa-replay-worker').select_option('worker-1')
        page.locator('#aoa-debug-keep').check()

    def test_single_step_reuses_session_and_receipt_then_explicitly_ends(self):
        page = self.new_page()
        requests, errors = [], []
        state = {"sequence": 0, "status": "running"}
        page.on("pageerror", lambda error: errors.append(str(error)))

        def action(route):
            body = route.request.post_data_json
            if body.get("action") == "screenshot":
                json_response(route, {"success": True, "image": ""})
                return
            requests.append(body)
            state["sequence"] += 1
            json_response(route, {"success": True, "accepted": True,
                "command_id": "debug-receipt", "debug_sequence": state["sequence"]})

        def events(route):
            json_response(route, {"events": [{"sequence": state["sequence"], "event_type": "progress",
                "payload": {"phase": "completed", "debug_sequence": state["sequence"], "index": state["sequence"]}}]})

        def control(route):
            assert route.request.post_data_json["action"] == "cancel"
            state["status"] = "cancelled"
            json_response(route, {"success": True, "accepted": True, "command_id": "debug-receipt"})

        try:
            page.route("**/api/devices/aoa/**", lambda route: json_response(route, {"success": True, "profiles": []}))
            page.route("**/api/devices/aoa/playback/*/control", control)
            page.route("**/api/cluster/devices/actions", action)
            page.route("**/api/cluster/commands/debug-receipt", lambda route: json_response(route, {
                "command": {"status": state["status"], "result": {"cleanup_errors": []}}}))
            page.route("**/api/cluster/commands/debug-receipt/events?*", events)
            self.open_workbench(page)
            assert not requests
            page.locator('.aoa-command-execute').nth(0).click()
            expect(page.locator('.aoa-command-state').nth(0)).to_have_text('已执行')
            expect(page.locator('#aoa-run-status')).to_contain_text('HID 保持连接')
            expect(page.locator('#aoa-replay-device')).to_be_disabled()
            expect(page.locator('#aoa-hid-touch-mode')).to_be_disabled()
            expect(page.locator('.aoa-command-edit').nth(1)).to_be_enabled()
            for inventory in (
                [{'serial_no': 'OTHER', 'worker_id': 'worker-1', 'transport': 'local_usb'}],
                [{'serial_no': 'OTHER', 'worker_id': 'worker-2', 'transport': 'local_usb'}],
                [],
                [{'serial_no': 'OTHER', 'worker_id': 'worker-1', 'transport': 'local_usb'},
                 {'serial_no': 'TARGET', 'worker_id': 'worker-1', 'transport': 'local_usb'}],
            ):
                page.evaluate('devices => aoaSyncDeviceSources(devices)', inventory)
                expect(page.locator('#aoa-replay-worker')).to_have_value('worker-1')
                expect(page.locator('#aoa-replay-device')).to_have_value('TARGET')
                expect(page.locator('#aoa-replay-device')).to_be_disabled()
                assert len(requests) == 1
                if not any(item['serial_no'] == 'TARGET' for item in inventory):
                    expect(page.locator('#aoa-replay-device option:checked')).to_contain_text('暂未枚举')
            expect(page.locator('#aoa-replay-device option:checked')).not_to_contain_text('暂未枚举')
            page.evaluate("""for (const [id,value] of [['aoa-replay-worker','worker-2'],['aoa-replay-device','OTHER']]) {
                const select=document.getElementById(id); select.add(new Option(value,value)); select.value=value;
            }""")
            page.locator('.aoa-command-execute').nth(1).click()
            expect(page.locator('.aoa-command-state').nth(1)).to_have_text('已执行')
            assert len(requests) == 2
            assert requests[0]['aoa_commands'] == ['click 180 525', 'back']
            assert requests[0]['aoa_debug_command'] == 'click 180 525'
            assert requests[1]['aoa_debug_command'] == 'back'
            assert requests[0]['aoa_debug_session_id'] == requests[1]['aoa_debug_session_id']
            assert requests[0]['aoa_debug_request_id'] != requests[1]['aoa_debug_request_id']
            assert all(item['worker_id'] == 'worker-1' and item['devices'] == ['TARGET'] for item in requests)
            expect(page.locator('#aoa-replay-worker')).to_have_value('worker-1')
            expect(page.locator('#aoa-replay-device')).to_have_value('TARGET')
            page.locator('#aoa-debug-end').click()
            expect(page.locator('#aoa-run-status')).to_contain_text('HID 连接已释放')
            expect(page.locator('#aoa-debug-end')).to_be_disabled()
            expect(page.locator('#aoa-replay-device')).to_be_enabled()
            for _ in range(2):
                page.evaluate("aoaViewToggle(false)")
                page.evaluate("aoaViewToggle(true)")
            assert len(requests) == 2
            assert not errors
        finally:
            page.close()

    def test_inventory_refresh_retains_missing_target_and_explicit_worker_change_still_works(self):
        page = self.new_page()
        try:
            page.route('**/api/devices/aoa/**', lambda route: json_response(route, {'success': True, 'profiles': []}))
            self.open_workbench(page)
            devices = [{'serial_no': 'OTHER', 'worker_id': 'worker-1', 'transport': 'local_usb'},
                       {'serial_no': 'REMOTE', 'worker_id': 'worker-2', 'transport': 'local_usb'}]
            for inventory in (devices, [], devices):
                page.evaluate('devices => aoaSyncDeviceSources(devices)', inventory)
                expect(page.locator('#aoa-replay-worker')).to_have_value('worker-1')
                expect(page.locator('#aoa-replay-device')).to_have_value('TARGET')
                expect(page.locator('#aoa-replay-device option:checked')).to_have_text('TARGET（暂未枚举）')
            expect(page.locator('#aoa-replay-device')).to_be_enabled()
            page.locator('#aoa-replay-worker').select_option('worker-2')
            expect(page.locator('#aoa-replay-device')).to_have_value('REMOTE')
            page.locator('#aoa-replay-worker').select_option('worker-1')
            expect(page.locator('#aoa-replay-device')).to_have_value('OTHER')
        finally:
            page.close()

    def test_network_serials_keep_their_host_for_each_worker(self):
        page = self.new_page()
        try:
            self.open_workbench(page)
            page.evaluate("""aoaSyncDeviceSources([
                {worker_id: 'worker-2', serial_no: 'worker-2:192.0.2.11:5555'},
                {worker_id: 'worker-2', serial_no: '192.0.2.12:5555'}
            ])""")
            page.locator('#aoa-replay-worker').select_option('worker-2')
            self.assertEqual(page.locator('#aoa-replay-device option').evaluate_all(
                'options => options.map(option => option.value)'
            ), ['192.0.2.11:5555', '192.0.2.12:5555'])
        finally:
            page.close()

    def test_rejected_connection_unlocks_options_and_never_retries_input(self):
        for network_failure in (False, True):
            page = self.new_page()
            requests = []

            def action(route, _request, *, requests=requests, network_failure=network_failure):
                body = route.request.post_data_json
                if body.get("action") == "screenshot":
                    route.fulfill(status=200, content_type='application/json',
                                  body='{"success":true,"image":""}')
                    return
                requests.append(body)
                if network_failure:
                    route.abort('failed')
                else:
                    route.fulfill(status=409, content_type='application/json',
                        body='{"success":false,"error":"本机 Worker 才支持保持连接"}')

            try:
                page.route("**/api/devices/aoa/**", lambda route: json_response(route, {"success": True, "profiles": []}))
                page.route("**/api/cluster/devices/actions", action)
                self.open_workbench(page)
                page.locator('.aoa-command-execute').nth(0).click()
                expect(page.locator('.aoa-command-state').nth(0)).to_have_text('执行失败')
                if network_failure:
                    expect(page.locator('#aoa-replay-device')).to_be_disabled()
                else:
                    expect(page.locator('#aoa-replay-device')).to_be_enabled()
                page.locator('.aoa-command-execute').nth(1).click()
                expect(page.locator('.aoa-command-state').nth(1)).to_have_text('执行失败')
                assert len(requests) == (1 if network_failure else 2)
            finally:
                page.close()

    def test_ending_an_inflight_step_retains_the_cleanup_message(self):
        page = self.new_page()
        state = {"status": "running"}

        def control(route):
            state['status'] = 'cancelled'
            json_response(route, {'success': True, 'command_id': 'debug-receipt'})

        try:
            page.route("**/api/devices/aoa/**", lambda route: json_response(route, {"success": True, "profiles": []}))
            page.route("**/api/devices/aoa/playback/*/control", control)
            page.route("**/api/cluster/devices/actions", lambda route: json_response(route, {
                'success': True, 'accepted': True, 'command_id': 'debug-receipt', 'debug_sequence': 1}))
            page.route("**/api/cluster/commands/debug-receipt", lambda route: json_response(route, {
                'command': {'status': state['status'], 'result': {'cleanup_errors': []}}}))
            page.route("**/api/cluster/commands/debug-receipt/events?*", lambda route: json_response(route, {'events': []}))
            self.open_workbench(page)
            page.locator('.aoa-command-execute').nth(0).click()
            expect(page.locator('#aoa-debug-end')).to_be_enabled()
            page.locator('#aoa-debug-end').click()
            expect(page.locator('#aoa-run-status')).to_contain_text('HID 连接已释放')
            expect(page.locator('.aoa-command-state').nth(0)).to_have_text('已停止')
            expect(page.locator('#aoa-run-status')).to_contain_text('HID 连接已释放')
        finally:
            page.close()


class RuntimeAoaReplayTargetTests(RuntimeUiHarness):
    PROFILES = [{"id": "p1", "name": "回放模板", "commands": ["click 180 525"],
                 "wait_adb_seconds": 5}]

    def open_replay(self, page, devices):
        page.route('**/api/devices/aoa/**',
                   lambda route: _respond(route, {"success": True, "profiles": self.PROFILES}))
        self.goto_shell(page)
        page.evaluate("switchPage('devices')")
        page.evaluate("aoaViewToggle(true)")
        page.evaluate('devices => aoaSyncDeviceSources(devices)', devices)
        page.locator('#aoa-replay-worker').select_option('worker-1')
        return page.locator('#aoa-replay-device')

    def select_replay(self, page, option_value):
        page.locator('#aoa-replay-device').select_option(option_value)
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
                    aoaSyncDeviceSources([{device_id: 'RK3588GMS2', serial_no: 'RK3588GMS2',
                        worker_id: 'worker-1', transport: 'local_usb', state: 'available',
                        claim_status: 'review_required', locked_by: 'qa-user'}]);
                    return true;
                };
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


class RuntimeAoaHidModesTests(RuntimeUiHarness):
    def test_legacy_and_direct_modes_preserve_commands_and_roundtrip_metadata(self):
        page = self.new_page()
        submitted = []
        profiles = [
            {"id": "old", "name": "旧模板", "commands": ["click 180 525"], "wait_adb_seconds": 60},
            {"id": "direct", "name": "直接触摸", "commands": ["click 180 580"], "wait_adb_seconds": 60,
             "metadata": {"hid_touch_mode": "direct", "hid_settle_seconds": 4}},
        ]

        def execute(route):
            body = route.request.post_data_json
            submitted.append(body)
            if body.get('aoa_debug_session_id'):
                _respond(route, {"accepted": True, "command_id": "cmd-hid-debug",
                                 "debug_sequence": 1, "operation_timeout_seconds": 5})
                return
            _respond(route, {"success": True, "commands_executed": 1, "native_mode_restored": True})

        debug_state = {"ended": False}

        def debug_status(route):
            status = "completed" if debug_state["ended"] else "running"
            _respond(route, {"command": {"status": status, "result": {}}})

        try:
            page.route("**/api/devices/aoa/**", lambda route: _respond(route, {"success": True, "profiles": profiles}))
            page.route("**/api/devices/aoa/playback/*/control", lambda route: (
                debug_state.update(ended=True),
                _respond(route, {"success": True, "command_id": "cmd-hid-debug"})))
            page.route("**/api/cluster/devices/actions", execute)
            page.route("**/api/cluster/commands/cmd-hid-debug/events?*", lambda route: _respond(route, {"events": [
                {"sequence": 1, "event_type": "progress",
                 "payload": {"debug_sequence": 1, "phase": "completed"}}]}))
            page.route("**/api/cluster/commands/cmd-hid-debug", debug_status)
            page.route('**/api/devices/management', lambda route: route.fulfill(json={
                'success': True, 'devices': [{'serial_no': 'TARGET', 'worker_id': 'worker-1', 'state': 'usb_only'}],
            }))
            self.goto_shell(page)
            page.evaluate("switchPage('devices')")
            page.evaluate("aoaViewToggle(true)")
            page.evaluate("""aoaSyncDeviceSources([{serial_no:'TARGET', worker_id:'worker-1',
                transport:'local_usb', state:'usb_only'}])""")
            page.locator('#aoa-replay-worker').select_option('worker-1')
            for profile, mode, wait in (("old", "pointer", 2), ("direct", "direct", 4)):
                page.locator('#aoa-replay-profile').select_option(profile)
                page.get_by_role('button', name='载入选中配置', exact=True).click()
                expect(page.locator('#aoa-hid-touch-mode')).to_have_value(mode)
                expect(page.locator('#aoa-hid-settle')).to_have_value(str(wait))
                page.locator('.aoa-command-execute').click()
                expect(page.locator('.aoa-command-state')).to_have_text('已执行')
                assert submitted[-1]['aoa_hid_touch_mode'] == mode
                assert submitted[-1]['aoa_hid_settle_seconds'] == wait
                debug_state["ended"] = False
                page.locator('#aoa-debug-end').click()
                expect(page.locator('#aoa-replay-profile')).to_be_enabled()
            assert submitted[0]['aoa_commands'] == ['click 180 525']
            assert submitted[1]['aoa_commands'] == ['click 180 580']
            with tempfile.TemporaryDirectory() as directory:
                with page.expect_download() as download:
                    page.get_by_role('button', name='导出', exact=True).click()
                path = Path(directory) / 'export.json'
                download.value.save_as(path)
                exported = json.loads(path.read_text())
                assert exported['metadata']['hid_touch_mode'] == 'direct'
                assert exported['metadata']['hid_settle_seconds'] == 4
                page.locator('#aoa-hid-touch-mode').select_option('pointer')
                assert len(submitted) == 2
                page.locator('#aoa-command-file').set_input_files(path)
                expect(page.locator('#aoa-hid-touch-mode')).to_have_value('direct')
                expect(page.locator('#aoa-hid-settle')).to_have_value('4')
        finally:
            page.close()
