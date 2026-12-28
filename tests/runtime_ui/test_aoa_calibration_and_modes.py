"""AOA runtime UI calibration, coordinate mapping and semantic execution contracts."""
import json

from tests.aoa_fixtures import verified_mapping
from tests.aoa_semantic_fixtures import semantic_template
from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeAoaInputCoordinatesTests(RuntimeUiHarness):
    def prepare(self, page, inputs):
        def reply(route):
            if route.request.url.endswith('/record/input'):
                inputs.append(route.request.post_data_json)
            route.fulfill(content_type='application/json', body=json.dumps({
                'success': True, 'profiles': [], 'command': 'click 200 540'}))

        page.route('**/api/devices/aoa/**', reply)
        page.route('**/api/devices/management*', lambda route: route.fulfill(
            content_type='application/json', body=json.dumps({
                'success': True, 'devices': [
                    {'serial_no': 'REC', 'worker_id': 'worker-a',
                     'transport': 'local_usb', 'state': 'available',
                     'status': 'available'}]})))
        page.route('**/api/cluster/devices*', lambda route: route.fulfill(
            content_type='application/json', body='{"success":true,"devices":[]}'))
        self.goto_shell(page)
        page.evaluate("""async () => {
            switchPage('devices'); await aoaViewToggle(true);
            window.testLive = true;
            window.aoaLiveScreen = {start: async () => {}, stop: () => {}, isActive: () => window.testLive};
            aoaSyncDeviceSources([{serial_no:'REC',worker_id:'worker-a',transport:'local_usb',state:'available'}]);
            window.loadDevicesManagement = async () => {};
            aoaPanelState.liveTargetKey = 'worker-a:REC';
            const canvas = aoaEl('aoa-screen-canvas');
            canvas.width = 576; canvas.height = 1024; canvas.hidden = false;
            aoaEl('aoa-screen-image').hidden = true; aoaEl('aoa-screen-empty').hidden = true;
        }""")
        page.wait_for_function(
            "() => (aoaPanelState.devices || []).some(d => d.serial_no === 'REC')")
        page.evaluate("""() => {
            aoaPanelState.liveTargetKey = 'worker-a:REC';
            const canvas = aoaEl('aoa-screen-canvas');
            canvas.width = 576; canvas.height = 1024; canvas.hidden = false;
            aoaEl('aoa-screen-image').hidden = true; aoaEl('aoa-screen-empty').hidden = true;
        }""")

    def test_video_click_tracks_pixel_position_across_layout_sizes(self):
        page, inputs = self.new_page(), []
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        try:
            self.prepare(page, inputs)
            for width, height in ((1920, 1080), (1366, 768)):
                page.evaluate("switchPage('reports'); switchPage('devices'); aoaViewToggle(true)")
                page.set_viewport_size({'width': width, 'height': height})
                page.locator('#aoa-screen-canvas').click(position={
                    'x': page.locator('#aoa-screen-canvas').bounding_box()['width'] * 320 / 576,
                    'y': page.locator('#aoa-screen-canvas').bounding_box()['height'] * 864 / 1024})
                expect(page.locator('#aoa-run-status')).to_have_text('操作完成')
                action = inputs[-1]['input']
                assert action['action'] == 'tap'
                assert action['frame_size'] == [576, 1024]
                assert abs(action['x'] - 320) <= 1
                assert abs(action['y'] - 864) <= 1
                assert inputs[-1]['worker_id'] == 'worker-a'
                assert inputs[-1]['device'] == 'REC'
            assert len(inputs) == 2
            assert errors == []
        finally:
            page.close()

    def test_live_stream_waits_for_first_frame_and_clears_readiness_on_stop(self):
        page = self.new_page()
        try:
            page.route('**/api/devices/aoa/**', lambda route: route.fulfill(
                content_type='application/json', body='{"success":true,"profiles":[]}'))
            self.goto_shell(page)
            page.evaluate("""async () => {
                switchPage('devices'); await aoaViewToggle(true);
                window.VideoDecoder = class {};
                window.WebSocket = class {
                    constructor() { window.testVideoSocket = this; }
                    close() {}
                };
                await window.aoaLiveScreen.start('REC', 'worker-a');
                window.testVideoSocket.onopen();
            }""")
            assert page.evaluate('aoaLiveScreen.activeSurface() === null')
            assert page.evaluate('aoaPointFromPointer({clientX:300,clientY:400}) === null')
            page.evaluate("aoaEl('aoa-screen-canvas').dataset.aoaFrameReady = '1'")
            assert page.evaluate('aoaLiveScreen.activeSurface() === aoaEl("aoa-screen-canvas")')
            page.evaluate('aoaLiveScreen.stop()')
            assert page.evaluate('aoaLiveScreen.activeSurface() === null')
            assert page.evaluate('!aoaEl("aoa-screen-canvas").dataset.aoaFrameReady')
        finally:
            page.close()

    def test_bars_cancelled_gestures_and_frame_changes_send_no_input(self):
        page, inputs = self.new_page(), []
        try:
            self.prepare(page, inputs)
            canvas = page.locator('#aoa-screen-canvas')
            canvas.evaluate(
                "element => {element.style.width = 'min(100%, 320px)'; "
                "element.style.height = '180px';}"
            )
            expect(canvas).to_be_visible()
            canvas.scroll_into_view_if_needed()
            positions = canvas.evaluate("""element => {
                const box = element.getBoundingClientRect();
                const scale = Math.min(box.width / element.width, box.height / element.height);
                const leftBar = (box.width - element.width * scale) / 2;
                const topBar = (box.height - element.height * scale) / 2;
                const center = {x: box.width / 2, y: box.height / 2};
                if (leftBar > 2) {
                    return {bar: {x: leftBar / 2, y: center.y}, center};
                }
                if (topBar > 2) {
                    return {bar: {x: center.x, y: topBar / 2}, center};
                }
                throw new Error('Test fixture did not produce object-fit bars');
            }""")
            bar, center = positions["bar"], positions["center"]
            assert canvas.evaluate(
                """(element, position) => {
                    const box = element.getBoundingClientRect();
                    return aoaPointFromPointer({
                        clientX: box.left + position.x,
                        clientY: box.top + position.y
                    }) === null;
                }""",
                bar,
            )
            canvas.click(position=bar)
            assert inputs == []
            canvas.hover(position=center)
            page.mouse.down()
            pointer_id = page.evaluate('aoaPanelState.pointer?.id')
            assert pointer_id is not None, "PointerDown must reach the live canvas"
            canvas.dispatch_event('pointercancel', {'pointerId': pointer_id})
            assert page.evaluate('aoaPanelState.pointer === null')
            page.mouse.up()
            assert inputs == []
            canvas.hover(position=center)
            page.mouse.down()
            assert page.evaluate('aoaPanelState.pointer?.id') is not None
            page.evaluate("aoaEl('aoa-screen-canvas').width = 1024; aoaEl('aoa-screen-canvas').height = 576")
            page.mouse.up()
            assert inputs == []
        finally:
            page.close()

    def test_long_press_swipe_and_native_screenshot_include_frame_size(self):
        page, inputs = self.new_page(), []
        try:
            self.prepare(page, inputs)
            box = page.locator('#aoa-screen-canvas').bounding_box()
            x, y = box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
            page.mouse.click(x, y, delay=720)
            expect(page.locator('#aoa-run-status')).to_have_text('操作完成')
            assert inputs[-1]['input']['action'] == 'long_click'
            assert inputs[-1]['input']['frame_size'] == [576, 1024]
            page.mouse.move(x, y)
            page.mouse.down()
            page.mouse.move(x, y - 80, steps=5)
            page.mouse.up()
            expect(page.locator('#aoa-run-status')).to_have_text('操作完成')
            assert inputs[-1]['input']['action'] == 'swipe'
            assert inputs[-1]['input']['frame_size'] == [576, 1024]
            page.evaluate("""async () => {
                window.testLive = false; aoaEl('aoa-screen-canvas').hidden = true;
                const image = aoaEl('aoa-screen-image');
                image.src = 'data:image/svg+xml,' + encodeURIComponent(
                    '<svg xmlns="http://www.w3.org/2000/svg" width="1440" height="2560"></svg>');
                await image.decode(); image.hidden = false;
            }""")
            page.locator('#aoa-screen-image').click()
            expect(page.locator('#aoa-run-status')).to_have_text('操作完成')
            action = inputs[-1]['input']
            assert action['frame_size'] == [1440, 2560]
            assert abs(action['x'] - 720) <= 1 and abs(action['y'] - 1280) <= 1
            assert len(inputs) == 3
        finally:
            page.close()


class RuntimeAoaMappingSaveTests(RuntimeUiHarness):
    def test_calibration_save_failure_is_visible_and_retry_reports_record_id(self):
        page = self.new_page()
        mapping = verified_mapping().to_dict()
        failures = [True]

        def reply(route):
            if route.request.url.endswith('/record/input'):
                payload = {"success": True, "touch_calibration": {"measured": True,
                    "mapping": mapping, "context": mapping["context"], "scale_x": 2.2, "scale_y": 2}}
                status = 200
            elif route.request.url.endswith('/calibrations'):
                status = 503 if failures[0] else 200
                payload = {"detail": "storage unavailable"} if failures[0] else {"success": True, "calibration": {"id": "saved-record"}}
            else:
                status, payload = 200, {"success": True, "profiles": []}
            route.fulfill(status=status, content_type='application/json', body=json.dumps(payload))

        try:
            page.route('**/api/devices/aoa/**', reply)
            page.route('**/api/devices/management', lambda route: route.fulfill(json={
                'success': True, 'devices': [{'serial_no': 'REC', 'worker_id': 'w', 'state': 'available'}],
            }))
            self.goto_shell(page)
            page.evaluate("""async () => {
                switchPage('devices');
                window.aoaLiveScreen = {start: async () => {}, stop: () => {}, isActive: () => true};
                await aoaViewToggle(true);
                aoaSyncDeviceSources([{serial_no:'REC', worker_id:'w', state:'available'}]);
                await aoaExecuteRecorderInput({action:'calibrate'}, {refresh:false});
            }""")
            expect(page.locator('#aoa-calibration-status')).to_contain_text('保存失败')
            failures[0] = False
            page.evaluate("aoaExecuteRecorderInput({action:'calibrate'}, {refresh:false})")
            expect(page.locator('#aoa-calibration-status')).to_contain_text('已保存 saved-record')
            self.assertEqual(
                page.evaluate("""() => JSON.parse(
                    localStorage.getItem('gms-aoa-calibration:w:REC') || 'null'
                )?.record_id"""),
                'saved-record',
            )
        finally:
            page.close()


class RuntimeAoaSemanticTests(RuntimeUiHarness):
    def test_imported_template_and_single_step_preserve_state_conditions(self):
        page, requests = self.new_page(), []

        def reply(route):
            request = route.request
            if request.method != "GET":
                requests.append((request.url, request.post_data_json))
            if request.url.endswith('/recover'):
                payload = {"success": True, "commands_executed": 1, "verified_steps": 1, "native_mode_restored": True}
            else:
                payload = {"success": True, "profiles": [], "certificates": []}
            route.fulfill(content_type='application/json', body=json.dumps(payload))

        try:
            page.route('**/api/devices/aoa/**', reply)
            self.goto_shell(page)
            page.evaluate("""async () => {
                switchPage('devices');
                window.aoaLiveScreen = {start: async () => {}, stop: () => {}, isActive: () => true};
                await aoaViewToggle(true);
                aoaSyncDeviceSources([{serial_no:'TARGET', worker_id:'w', state:'available'}]);
                aoaPanelState.commands = ['click 1 1']; aoaRenderCommands();
            }""")
            expect(page.locator('#aoa-compatibility-tools')).to_be_hidden()
            expect(page.locator('#aoa-semantic-template')).to_have_count(0)
            page.locator('#aoa-command-file').set_input_files({
                'name': 'semantic-profile.json', 'mimeType': 'application/json',
                'buffer': json.dumps({'commands': ['click 1 1'], 'metadata': {
                    'hid_touch_mode': 'direct', 'hid_session_mode': 'per_command',
                    'semantic_template': semantic_template(),
                    'class_certificate_ids': ['owned-cert'], 'target_display_id': 0,
                }}).encode(),
            })
            expect(page.locator('#aoa-hid-touch-mode')).to_have_value('direct')
            expect(page.locator('#aoa-hid-session-mode')).to_have_value('per_command')
            assert requests == []
            page.locator('#aoa-debug-keep').check()
            page.locator('.aoa-command-execute').click()
            expect(page.locator('#aoa-run-status')).to_contain_text('第 1 条执行完成')
            recover = [body for url, body in requests if url.endswith('/recover')]
            assert len(recover) == 1
            assert recover[0]['metadata']['semantic_template']['steps'] == semantic_template()['steps']
            expect(page.locator('.aoa-command-execute')).to_have_text('执行')
            page.evaluate("switchPage('reports'); switchPage('devices')")
            assert page.evaluate("aoaHidMetadata().semantic_template") == semantic_template()
            assert len(requests) == 1
        finally:
            page.close()

    def test_semantic_progress_preserves_command_button_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""async () => {
                switchPage('devices');
                window.aoaLiveScreen = {start: async () => {}, stop: () => {}, isActive: () => true};
                await aoaViewToggle(true);
                aoaPanelState.commands = ['click 180 481'];
                aoaPanelState.playbackActive = true;
                aoaPanelState.playbackStates = ['pending'];
                aoaRenderCommands();
            }""")
            button = page.locator('.aoa-command-execute')
            before = button.bounding_box()
            for phase, label in [('checking', '检查页面'), ('verifying', '验证结果'), ('skipped', '已跳过')]:
                page.evaluate("phase => aoaApplyPlaybackEvent({phase, index:1, total:1, command:'click 180 481'})", phase)
                expect(page.locator('.aoa-command-state')).to_have_text(label)
                assert button.bounding_box() == before
                expect(button).to_have_text('执行')
        finally:
            page.close()
