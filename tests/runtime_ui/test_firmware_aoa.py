"""The burn dialog carries recovery options through every upload path."""
import json
import re

from playwright.sync_api import expect

from tests.runtime_ui.harness import RuntimeUiHarness


class RuntimeFirmwareAoaTests(RuntimeUiHarness):
    def prepare(self, page):
        page.route("**/api/cluster/firmware/preflight", lambda route: route.fulfill(
            content_type="application/json", body=json.dumps({"success": True, "ready": True})))
        page.route("**/api/devices/aoa/profiles*", lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps({"success": True,
                "profiles": [{"id": "wizard", "name": "RK3576 向导", "commands": ["home"], "wait_adb_seconds": 60}]})))
        self.goto_shell(page)
        page.wait_for_function("typeof burnFirmware === 'function'")
        page.evaluate("""() => {
            window.selectedBurnableDeviceIds = () => ['D1'];
            window.validateLocalUsbDeviceSelection = () => true;
            window.requestElevatedAccess = async () => true;
            window.refreshDevicesAfterBurn = async () => {};
        }""")
        page.evaluate("burnFirmware()")
        expect(page.locator("#firmware-aoa-profile option")).to_have_count(2)

    def test_erase_checkbox_uses_shared_choice_typography_and_updates_notice(self):
        page = self.new_page()
        try:
            self.prepare(page)
            erase = page.locator("#firmware-erase-flash")
            notice = page.locator("#firmware-erase-notice")
            expect(erase).not_to_be_checked()
            expect(notice).to_contain_text("固件烧写可能清除数据")
            expect(notice).to_have_class(re.compile(r"tech-notice--warning"))
            expect(page.locator("#gsi-modal .ui-confirm-risk")).to_have_class(re.compile(r"tech-danger-message"))
            styles = page.evaluate("""() => {
                const read = id => {
                    const label = document.getElementById(id).closest('label');
                    const css = getComputedStyle(label);
                    return [css.fontSize, css.fontWeight, label.classList.contains('ui-choice-row')];
                };
                return [read('firmware-erase-flash'), read('firmware-aoa-enabled')];
            }""")
            assert styles[0] == styles[1] and styles[0][2], styles
            erase.check()
            expect(notice).to_contain_text("将擦除 Flash 全部存储数据")
            expect(notice).to_have_class(re.compile(r"tech-danger-message"))
            erase.uncheck()
            expect(notice).to_have_class(re.compile(r"tech-notice--warning"))
            expect(notice).not_to_contain_text("将擦除 Flash")
            erase.check()
            page.evaluate("closeFirmwareModal(); burnFirmware()")
            expect(erase).not_to_be_checked()
            expect(notice).to_contain_text("固件烧写可能清除数据")
        finally:
            page.close()

    def test_reopening_dialog_does_not_duplicate_profiles_or_reset_disabled_state(self):
        page = self.new_page()
        try:
            self.prepare(page)
            expect(page.locator("#firmware-aoa-profile")).to_be_disabled()
            expect(page.locator("#firmware-aoa-boot-wait")).to_be_disabled()
            page.locator("#firmware-aoa-enabled").check()
            expect(page.locator("#firmware-aoa-profile")).to_be_enabled()
            page.locator("#firmware-aoa-profile").select_option("wizard")
            page.evaluate("closeFirmwareModal(); burnFirmware()")
            expect(page.locator("#firmware-aoa-profile option")).to_have_count(2)
            expect(page.locator("#firmware-aoa-profile")).to_have_value("wizard")
            page.locator("#firmware-aoa-enabled").uncheck()
            expect(page.locator("#firmware-aoa-profile")).to_be_disabled()
        finally:
            page.close()

    def test_recovery_configuration_reaches_server_path_chunk_finalize_and_worker_stage(self):
        for mode in ("server", "chunks", "worker"):
            with self.subTest(mode=mode):
                page = self.new_page()
                requests = []
                try:
                    self.prepare(page)

                    def handle_burn(route, _request, requests=requests, mode=mode):
                        requests.append(route.request.post_data or "")
                        payload = {"success": True}
                        if mode == "worker":
                            payload["command_id"] = "firmware-command"
                        route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

                    page.route("**/api/burn/firmware?*", handle_burn)
                    page.route("**/api/cluster/firmware/stage", handle_burn)
                    page.route("**/api/cluster/commands/firmware-command", lambda route: route.fulfill(
                        status=200, content_type="application/json", body=json.dumps({"success": True,
                            "command": {"status": "completed", "result": {"device": "D1"}}})))
                    page.evaluate("""mode => {
                        window.selectedClusterWorker = () => mode === 'worker' ? 'worker-1' : '';
                        window.streamCommandEvents = async () => {};
                        window.uploadChunksWithElevationRecovery = async () => ({success: true, staged: true});
                    }""", mode)
                    if mode != "server":
                        page.evaluate("browseLocalFileForFirmware()")
                        page.locator("#firmware-file-input").set_input_files({
                            "name": "update.img", "mimeType": "application/octet-stream", "buffer": b"firmware"})
                    else:
                        page.locator("#firmware-path").fill("/tmp/update.img")
                    page.locator("#firmware-aoa-enabled").check()
                    page.locator("#firmware-aoa-profile").select_option("wizard")
                    page.locator("#firmware-aoa-boot-wait").fill("45")
                    with page.expect_response(lambda response: "/api/burn/firmware?" in response.url
                                              or response.url.endswith("/api/cluster/firmware/stage")):
                        page.locator('[data-click="submitFirmwareBurn"]').click()
                    assert len(requests) == 1, requests
                    assert 'name="aoa_profile_id"\r\n\r\nwizard' in requests[0]
                    assert 'name="aoa_boot_wait_seconds"\r\n\r\n45' in requests[0]
                finally:
                    page.close()

    def test_missing_declaration_stops_every_upload_path_and_keeps_dialog_open(self):
        for mode in ("server", "chunks", "worker"):
            with self.subTest(mode=mode):
                page = self.new_page()
                requests = []
                try:
                    self.prepare(page)
                    def reject(route, _request, requests=requests):
                        requests.append(route.request.post_data_json)
                        route.fulfill(status=422, content_type="application/json", body=json.dumps({
                            "success": False, "code": "INVALID_SEMANTICS", "error": "所选 AOA 配置缺少目标固件兼容声明"}))
                    page.route("**/api/cluster/firmware/preflight", reject)
                    page.evaluate("""mode => {
                        window.selectedClusterWorker = () => mode === 'worker' ? 'worker-1' : '';
                        window.uploadStarted = false;
                        window.uploadChunksWithElevationRecovery = async () => { window.uploadStarted = true; throw new Error('unexpected upload'); };
                    }""", mode)
                    page.on('request', lambda request, requests=requests: requests.append(request.url)
                            if '/api/burn/firmware' in request.url or request.url.endswith('/firmware/stage') else None)
                    if mode == "server":
                        page.locator("#firmware-path").fill("/tmp/update.img")
                    else:
                        page.evaluate("browseLocalFileForFirmware()")
                        page.locator("#firmware-file-input").set_input_files({
                            "name": "update.img", "mimeType": "application/octet-stream", "buffer": b"firmware"})
                    page.locator("#firmware-aoa-enabled").check()
                    page.locator("#firmware-aoa-profile").select_option("wizard")
                    page.locator('[data-click="submitFirmwareBurn"]').click()
                    expect(page.locator("#firmware-aoa-hint")).to_contain_text("尚未上传或烧写")
                    expect(page.locator("#firmware-modal")).to_be_visible()
                    expect(page.locator('[data-click="submitFirmwareBurn"]')).to_be_enabled()
                    assert len(requests) == 1, requests
                    assert requests[0]["devices"] == ["D1"]
                    assert page.evaluate("window.uploadStarted") is False
                finally:
                    page.close()

    def test_declaration_editor_preserves_existing_measured_source_mapping(self):
        from tests.aoa_fixtures import firmware_declaration, verified_mapping

        page, writes = self.new_page(), []
        mapping = verified_mapping().to_dict()
        profile = {"id": "wizard", "name": "Measured wizard", "commands": ["click 180 320"],
                   "metadata": {"hid_touch_mode": "direct", "calibration": {"mapping": mapping}}}
        declaration = firmware_declaration({**mapping["context"], "fingerprint": "post-flash-build"})
        try:
            self.prepare(page)
            page.route('**/api/devices/aoa/profiles', lambda route: route.fulfill(
                content_type='application/json', body=json.dumps({"success": True, "profiles": [profile]})))
            page.route('**/api/devices/management*', lambda route: route.fulfill(
                content_type='application/json', body=json.dumps({"success": True, "devices": [], "groups": []})))
            page.route('**/api/cluster/devices*', lambda route: route.fulfill(
                content_type='application/json', body=json.dumps({"success": True, "devices": []})))
            def save(route):
                writes.append(route.request.post_data_json)
                route.fulfill(content_type='application/json', body=json.dumps({"success": True, "profile": {**profile, **writes[-1]}}))
            page.route('**/api/devices/aoa/profiles/wizard', save)
            page.locator('#firmware-aoa-enabled').check()
            page.locator('#firmware-aoa-profile').select_option('wizard')
            page.locator('[data-click="openFirmwareAoaProfile"]').click()
            expect(page.locator('#aoa-firmware-declaration')).to_be_visible()
            draft = json.loads(page.locator('#aoa-firmware-declaration').input_value())
            # 无既有声明且设备清单为空：生成空模板草稿（触摸模式随当前 Profile）。
            assert draft['sha256'] == '' and draft['validated_at']
            assert draft['context']['model'] == ''
            assert draft['context']['hid_touch_mode'] == 'direct'
            page.locator('#aoa-firmware-declaration').fill(json.dumps(declaration))
            page.locator('[data-click="aoaFirmwareDeclarationApply"]').click()
            page.locator('[data-click="aoaSaveRecording"]').click()
            expect(page.locator('#aoa-run-status')).to_contain_text('已保存')
            assert len(writes) == 1
            assert writes[0]['metadata']['firmware_compatibility'] == declaration
            assert writes[0]['metadata']['calibration']['mapping'] == mapping
        finally:
            page.close()

    def test_closing_dialog_during_preflight_cancels_submission_without_upload(self):
        page, pending, burns = self.new_page(), [], []
        try:
            self.prepare(page)
            page.route('**/api/cluster/firmware/preflight', lambda route: pending.append(route))
            page.on('request', lambda request: burns.append(request.url) if '/api/burn/firmware' in request.url else None)
            page.locator('#firmware-path').fill('/tmp/update.img')
            page.locator('#firmware-aoa-enabled').check()
            page.locator('#firmware-aoa-profile').select_option('wizard')
            page.evaluate('void submitFirmwareBurn(); void submitFirmwareBurn()')
            expect(page.locator('#firmware-aoa-hint')).to_contain_text('正在检查')
            assert len(pending) == 1
            page.evaluate('closeFirmwareModal()')
            pending[0].fulfill(content_type='application/json', body=json.dumps({'success': True, 'ready': True}))
            page.wait_for_function('firmwareBurnSubmitting === false')
            assert burns == []
        finally:
            page.close()


    def test_gsi_dialog_shares_firmware_geometry_and_uses_only_gsi_profiles(self):
        page = self.new_page()
        try:
            self.prepare(page)
            page.route("**/api/devices/aoa/profiles?stage=gsi_launcher", lambda route: route.fulfill(
                json={"success": True, "profiles": [{"id": "gsi-only", "name": "GSI Launcher",
                      "commands": ["home"], "wait_adb_seconds": 60}]}))
            firmware_width = page.locator("#firmware-modal .modal-content").bounding_box()["width"]
            page.evaluate("ModalManager.close('firmware-modal')")
            page.evaluate("""() => {
                window.selectedWorkspaceDeviceIds = () => ['D1'];
                window.selectedTestDeviceIds = () => ['D1'];
                window.selectedClusterWorker = () => 'worker-246';
                window.validateLocalUsbDeviceSelection = () => true;
            }""")
            page.evaluate("burnGsiImage()")
            expect(page.locator("#gsi-target-devices")).to_contain_text("D1")
            expect(page.locator("#gsi-aoa-profile option")).to_have_count(2)
            expect(page.locator("#gsi-aoa-profile")).to_be_disabled()
            page.locator("#gsi-aoa-enabled").check()
            expect(page.locator("#gsi-aoa-profile")).to_be_enabled()
            page.locator("#gsi-aoa-profile").select_option("gsi-only")
            self.assertAlmostEqual(page.locator("#gsi-modal .modal-content").bounding_box()["width"], firmware_width, delta=1)
            expect(page.locator("#gsi-modal .firmware-recovery-card")).to_be_visible()
        finally:
            page.close()

    def test_local_host_gsi_aoa_falls_back_to_local_worker_stage_from_source(self):
        page = self.new_page()
        preflights = []
        stages = []
        try:
            self.prepare(page)
            page.route("**/api/devices/aoa/profiles?stage=gsi_launcher", lambda route: route.fulfill(
                json={"success": True, "profiles": [{"id": "gsi-local", "name": "Local GSI",
                      "commands": ["home"], "wait_adb_seconds": 60}]}))
            page.route("**/api/cluster/firmware/preflight", lambda route: (
                preflights.append(route.request.post_data_json),
                route.fulfill(json={"success": True, "ready": True}),
            ))
            page.route("**/api/cluster/gsi/stage-from-source", lambda route: (
                stages.append(route.request.post_data or ""),
                route.fulfill(json={"success": True, "command_id": "gsi-local-cmd"}),
            ))
            page.route("**/api/cluster/commands/gsi-local-cmd", lambda route: route.fulfill(
                json={"success": True, "command": {"status": "completed", "result": {"device": "D1"}}}))
            page.evaluate("ModalManager.close('firmware-modal')")
            page.evaluate("""() => {
                window.selectedWorkspaceDeviceIds = () => ['D1'];
                window.selectedTestDeviceIds = () => ['D1'];
                window.selectedClusterWorker = () => '';
                window.workspaceWorkerId = () => 'ats-worker-controller';
                window.workspaceLocalWorkerId = () => 'ats-worker-controller';
                window.isLocalWorkspaceWorker = id => id === 'ats-worker-controller';
                window.validateLocalUsbDeviceSelection = () => true;
                window.streamCommandEvents = async () => {};
            }""")
            page.evaluate("burnGsiImage()")
            page.locator("#gsi-system").fill("/opt/gsi/system.img")
            page.locator("#gsi-vendor").fill("/opt/gsi/vendor_boot-debug.img")
            page.locator("#gsi-aoa-enabled").check()
            page.locator("#gsi-aoa-profile").select_option("gsi-local")
            page.locator("#gsi-aoa-boot-wait").fill("45")
            with page.expect_response(lambda response: response.url.endswith("/api/cluster/gsi/stage-from-source")):
                page.locator('#gsi-modal [data-click="submitGsiBurn"]').click()
            assert len(preflights) == 1, preflights
            assert preflights[0]["worker_id"] == "ats-worker-controller"
            assert preflights[0]["recovery_scene"] == "gsi_launcher"
            assert len(stages) == 1, stages
            assert 'name="worker_id"\r\n\r\nats-worker-controller' in stages[0]
            assert 'name="source_worker_id"\r\n\r\nats-worker-controller' in stages[0]
            assert 'name="system_path"\r\n\r\n/opt/gsi/system.img' in stages[0]
            assert 'name="vendor_path"\r\n\r\n/opt/gsi/vendor_boot-debug.img' in stages[0]
            assert 'name="aoa_profile_id"\r\n\r\ngsi-local' in stages[0]
            assert 'name="aoa_boot_wait_seconds"\r\n\r\n45' in stages[0]
        finally:
            page.close()


    def test_shared_burn_dialog_geometry_at_desktop_and_narrow_viewports(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width, height in ((1792, 856), (1280, 720), (768, 720), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                measurements = []
                for kind in ("firmware", "gsi"):
                    page.evaluate("id => { ModalManager.closeAll(); ModalManager.open(id); }", kind + "-modal")
                    modal = page.locator(f"#{kind}-modal")
                    metrics = modal.evaluate("""root => {
                        const rect = node => node.getBoundingClientRect();
                        const style = node => getComputedStyle(node);
                        const target = root.querySelector('.firmware-target-card');
                        const artifact = root.querySelector('.firmware-artifact-card');
                        const hint = root.querySelector('.firmware-aoa-hint');
                        const notice = root.querySelector('.ui-confirm-risk');
                        const body = root.querySelector('.modal-body');
                        const rows = [...artifact.querySelectorAll('.firmware-artifact-row')].map(row => {
                            const label = rect(row.querySelector('label'));
                            const input = rect(row.querySelector('input'));
                            const button = rect(row.querySelector('button:last-child'));
                            return {labelY: label.y, labelH: label.height, inputY: input.y,
                                inputH: input.height, buttonY: button.y, buttonH: button.height,
                                buttonW: button.width, buttonRight: button.right};
                        });
                        return {width: rect(root.querySelector('.modal-content')).width,
                            targetHeight: rect(target).height, targetBottom: rect(target).bottom,
                            profileHeight: rect(root.querySelector('select[id$="-aoa-profile"]')).height,
                            waitHeight: rect(root.querySelector('input[id$="-aoa-boot-wait"]')).height,
                            artifactTop: rect(artifact).top, overflow: body.scrollWidth - body.clientWidth,
                            hintStyle: [style(hint).backgroundColor, style(hint).fontSize, style(hint).marginBottom],
                            noticeStyle: [style(notice).backgroundColor, style(notice).color], rows};
                    }""")
                    self.assertLessEqual(metrics["overflow"], 1, metrics)
                    self.assertGreaterEqual(metrics["artifactTop"], metrics["targetBottom"] - 1, metrics)
                    for row in metrics["rows"]:
                        self.assertAlmostEqual(row["inputH"], 24, delta=1, msg=str(row))
                        self.assertAlmostEqual(row["inputH"], metrics["profileHeight"], delta=1)
                        self.assertAlmostEqual(row["inputH"], metrics["waitHeight"], delta=1)
                        self.assertAlmostEqual(row["inputY"], row["buttonY"], delta=1, msg=str(row))
                        if width >= 768:
                            self.assertAlmostEqual(row["labelY"] + row["labelH"] / 2,
                                                   row["inputY"] + row["inputH"] / 2, delta=2)
                        self.assertAlmostEqual(row["buttonRight"], metrics["rows"][0]["buttonRight"], delta=1)
                    measurements.append(metrics)
                a, b = measurements
                self.assertAlmostEqual(a["width"], b["width"], delta=1)
                self.assertAlmostEqual(a["targetHeight"], b["targetHeight"], delta=1)
                self.assertEqual(a["hintStyle"], b["hintStyle"])
                self.assertTrue(all(a["noticeStyle"]) and all(b["noticeStyle"]))
                self.assertAlmostEqual(a["rows"][0]["buttonW"], b["rows"][0]["buttonW"], delta=1)
        finally:
            page.close()
