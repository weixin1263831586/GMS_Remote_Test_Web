"""Bootloader lock/unlock settlement contracts: applied-pending-boot,
accepted-but-unverified commands and Worker fastboot selection eligibility."""

import json

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeDevicesBootloaderTests(RuntimeUiHarness):
    def _setup_bootloader_unlock_page(self, page):
        """Bootloader 结算回归公共骨架：单台可选设备 + 日志/提示/刷新探针。"""
        list_requests = []

        def handle_list(route):
            list_requests.append(route.request.url)
            route.fulfill(json=[{"device_id": "D1", "status": "online", "locked": False}])

        page.route("**/api/devices/list**", handle_list)
        self.goto_shell(page)
        page.evaluate(
            """
            state.devices = [{device_id: 'D1', status: 'online', locked: false}];
            state.selectedDevices = new Set(['D1']);
            requestElevatedAccess = async () => true;
            window._bl = {logs: [], toasts: [], refresh: []};
            window.addLogEntry = (message, type) => {
                window._bl.logs.push(`${type || 'info'}: ${message}`);
            };
            window.showToast = (message, tone) => {
                window._bl.toasts.push(`${tone || 'info'}: ${message}`);
            };
            window.startBurnDeviceProtocolRefresh = ids => {
                window._bl.refresh.push(Array.from(ids || []));
            };
            """
        )
        # 等待初始后台 prefetch 落定后清零探针，断言只覆盖本次操作。
        page.wait_for_timeout(300)
        page.evaluate("window._bl.refresh = [];")
        list_requests.clear()
        return list_requests

    def _wait_for_forced_list_refresh(self, page, list_requests):
        for _ in range(20):
            if any("force_refresh=1" in url for url in list_requests):
                return
            page.wait_for_timeout(50)
        self.fail("操作后没有触发强制设备列表刷新")

    def test_bootloader_unlock_502_applied_pending_boot_shows_applied_and_refreshes(self):
        page = self.new_page()
        try:
            list_requests = self._setup_bootloader_unlock_page(page)

            def handle_unlock(route):
                route.fulfill(
                    status=502,
                    content_type="application/json",
                    body=json.dumps({
                        "success": False,
                        "error": (
                            "Device unlock applied but the device did not reach Android: "
                            "D1: 设备操作命令已生效，但设备未在 60 秒内启动到 Android"
                        ),
                        "code": "UPSTREAM_FAILURE",
                        "details": {
                            "service": "fastboot",
                            "results": [{
                                "device": "D1",
                                "success": False,
                                "error": (
                                    "设备操作命令已生效，但设备未在 60 秒内启动到 "
                                    "Android（当前 adb 状态: unknown）"
                                ),
                                "applied_pending_boot": True,
                                "reconcile_required": True,
                            }],
                            "summary": {"total": 1, "success": 0, "failed": 1},
                        },
                        "next_actions": [
                            {"action": "确认设备当前所处模式（系统/recovery/bootloader）"}
                        ],
                    }),
                )

            page.route("**/api/devices/bootloader-unlock", handle_unlock)
            page.evaluate("lockSelectedDevices('unlock')")
            page.wait_for_function("window._bl.toasts.length > 0", timeout=5000)
            self._wait_for_forced_list_refresh(page, list_requests)
            evidence = page.evaluate("window._bl")
            self.assertTrue(any("已生效待开机 1 台" in t for t in evidence["toasts"]))
            self.assertTrue(any("请勿重复执行" in t for t in evidence["toasts"]))
            self.assertFalse(any("失败" in t for t in evidence["toasts"]))
            self.assertTrue(any("命令已生效" in entry for entry in evidence["logs"]))
            self.assertFalse(any("设备解锁失败" in entry for entry in evidence["logs"]))
            # 已生效设备必须进入 fastboot→正常启动的轮询刷新协议。
            self.assertEqual(evidence["refresh"], [["D1"]])
            self.assertTrue(any("force_refresh=1" in url for url in list_requests))
        finally:
            page.close()

    def test_bootloader_unlock_502_plain_failure_keeps_error_and_skips_refresh(self):
        page = self.new_page()
        try:
            list_requests = self._setup_bootloader_unlock_page(page)

            def handle_unlock(route):
                route.fulfill(
                    status=502,
                    content_type="application/json",
                    body=json.dumps({
                        "success": False,
                        "error": "Device unlock failed: D1: still locked",
                        "code": "UPSTREAM_FAILURE",
                        # 终态 502 信封可能带 command_id：不得当成"已受理待核对"。
                        "details": {
                            "service": "fastboot",
                            "command_id": "cmd-xyz",
                            "results": [
                                {"device": "D1", "success": False, "error": "still locked"}
                            ],
                            "summary": {"total": 1, "success": 0, "failed": 1},
                        },
                    }),
                )

            page.route("**/api/devices/bootloader-unlock", handle_unlock)
            page.evaluate("lockSelectedDevices('unlock')")
            page.wait_for_function("window._bl.toasts.length > 0", timeout=5000)
            evidence = page.evaluate("window._bl")
            # 普通失败保持原始错误语义（含 details.command_id 的信封）：
            # 未生效设备逐台列出，信封原文经外层错误日志保留。
            self.assertTrue(any(
                "1 台设备命令未生效：D1: still locked" in t
                for t in evidence["toasts"]
            ))
            self.assertFalse(any("已受理" in t for t in evidence["toasts"]))
            self.assertFalse(any("已生效待开机" in t for t in evidence["toasts"]))
            self.assertTrue(any(
                "error: 设备解锁失败: Device unlock failed: D1: still locked" in entry
                for entry in evidence["logs"]
            ))
            # 失败批次不进入已生效刷新协议。
            self.assertEqual(evidence["refresh"], [])
            self.assertFalse(any("force_refresh=1" in url for url in list_requests))
        finally:
            page.close()

    def test_bootloader_unlock_worker_accepted_failed_result_reports_applied(self):
        page = self.new_page()
        try:
            list_requests = self._setup_bootloader_unlock_page(page)
            # Worker 通道：设备带 cluster_worker_id 时 selectedClusterWorker
            # 返回该 Worker，走 accepted 异步命令。
            page.evaluate(
                """
                state.devices = [{
                    device_id: 'D1', status: 'online', locked: false,
                    cluster_worker_id: 'wk-1'
                }];
                renderDevices();
                """
            )
            cluster_posts = []

            def handle_cluster_post(route):
                cluster_posts.append(route.request.post_data_json)
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "success": True,
                        "accepted": True,
                        "command_id": "cmd-9",
                        "message": "accepted",
                    }),
                )

            def handle_command(route):
                route.fulfill(json={
                    "command": {
                        "id": "cmd-9",
                        "status": "failed",
                        "error": (
                            "Device unlock applied but the device did not reach Android: "
                            "D1: 设备操作命令已生效"
                        ),
                        "result": {
                            "results": [{
                                "device": "D1",
                                "success": False,
                                "error": "设备操作命令已生效，但设备未在 60 秒内启动到 Android",
                                "applied_pending_boot": True,
                                "reconcile_required": True,
                            }],
                            "summary": {"total": 1, "success": 0, "failed": 1},
                        },
                    }
                })

            page.route("**/api/cluster/devices/actions", handle_cluster_post)
            page.route("**/api/cluster/commands/cmd-9", handle_command)
            page.evaluate("lockSelectedDevices('unlock')")
            # 终态等待函数按 2s 间隔轮询命令状态。
            page.wait_for_function("window._bl.toasts.length > 0", timeout=10000)
            self._wait_for_forced_list_refresh(page, list_requests)
            self.assertEqual(
                cluster_posts,
                [{"worker_id": "wk-1", "devices": ["D1"], "action": "bootloader_unlock"}],
            )
            evidence = page.evaluate("window._bl")
            self.assertTrue(any("已生效待开机 1 台" in t for t in evidence["toasts"]))
            self.assertTrue(any("请勿重复执行" in t for t in evidence["toasts"]))
            self.assertTrue(any("命令已生效" in entry for entry in evidence["logs"]))
            self.assertEqual(evidence["refresh"], [["D1"]])
            self.assertTrue(any("force_refresh=1" in url for url in list_requests))
        finally:
            page.close()

    def test_bootloader_unlock_worker_poll_interrupted_marks_accepted_pending(self):
        page = self.new_page()
        try:
            # 刷新意图用 loadDevices spy 断言（见下方 evaluate），不依赖
            # HTTP 必达，故不接收列表请求记录。
            self._setup_bootloader_unlock_page(page)
            page.evaluate(
                """
                state.devices = [{
                    device_id: 'D1', status: 'online', locked: false,
                    cluster_worker_id: 'wk-1'
                }];
                renderDevices();
                """
            )

            def handle_cluster_post(route):
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "success": True,
                        "accepted": True,
                        "command_id": "cmd-7",
                        "message": "accepted",
                    }),
                )

            # 断网/通道中断属于"结果未知"：命令已受理，按待核对提示。
            page.route("**/api/cluster/devices/actions", handle_cluster_post)
            page.route(
                "**/api/cluster/commands/cmd-7",
                lambda route: route.abort("connectionreset"),
            )
            # 命令轮询被 abort 后 GmsService 进入断路：后续 loadDevices(true)
            # 的刷新意图会在 requestRaw 被正确拒绝且不发 HTTP。用 spy 证明
            # 刷新意图，不假定 HTTP 必达。
            page.evaluate(
                """
                window._bl.loadDevicesCalls = [];
                window.loadDevices = (force, opts) => {
                    window._bl.loadDevicesCalls.push({force: force === true});
                    return Promise.resolve([]);
                };
                """
            )
            page.evaluate("lockSelectedDevices('unlock')")
            page.wait_for_function("window._bl.toasts.length > 0", timeout=10000)
            page.wait_for_function("window._bl.loadDevicesCalls.length > 0", timeout=5000)
            evidence = page.evaluate("window._bl")
            self.assertTrue(any(
                "已受理（cmd-7）" in t and "请勿重复下发" in t
                for t in evidence["toasts"]
            ))
            self.assertFalse(any("失败" in t for t in evidence["toasts"]))
            self.assertTrue(any(
                "已受理待核对：cmd-7" in entry for entry in evidence["logs"]
            ))
            self.assertFalse(any("设备解锁失败" in entry for entry in evidence["logs"]))
            # 结果未知：不进入已生效刷新协议。只需证明本操作表达了强制
            # 刷新意图；周期自动刷新的 force=false 调用与本操作无关。
            self.assertEqual(evidence["refresh"], [])
            self.assertTrue(
                any(call["force"] for call in evidence["loadDevicesCalls"])
            )
        finally:
            page.close()

    def test_bootloader_unlock_mixed_applied_and_unconfirmed_lists_both_without_retry(self):
        page = self.new_page()
        try:
            list_requests = self._setup_bootloader_unlock_page(page)

            def handle_unlock(route):
                route.fulfill(
                    status=502,
                    content_type="application/json",
                    body=json.dumps({
                        "success": False,
                        "error": "Device unlock failed: D1: exit unconfirmed; D2: not booted",
                        "code": "UPSTREAM_FAILURE",
                        "details": {
                            "service": "fastboot",
                            "results": [
                                {
                                    "device": "D1", "success": False,
                                    "error": "远端命令退出未确认",
                                    "retain_lock": True,
                                },
                                {
                                    "device": "D2", "success": False,
                                    "error": (
                                        "设备操作命令已生效，但设备未在 60 秒内"
                                        "启动到 Android"
                                    ),
                                    "applied_pending_boot": True,
                                    "reconcile_required": True,
                                },
                            ],
                            "summary": {"total": 2, "success": 0, "failed": 2},
                        },
                    }),
                )

            page.route("**/api/devices/bootloader-unlock", handle_unlock)
            page.evaluate(
                """
                state.devices = [
                    {device_id: 'D1', status: 'online', locked: false},
                    {device_id: 'D2', status: 'online', locked: false}
                ];
                state.selectedDevices = new Set(['D1', 'D2']);
                renderDevices();
                """
            )
            page.evaluate("lockSelectedDevices('unlock')")
            page.wait_for_function("window._bl.toasts.length > 0", timeout=5000)
            self._wait_for_forced_list_refresh(page, list_requests)
            evidence = page.evaluate("window._bl")
            toasts = " | ".join(evidence["toasts"])
            logs = " | ".join(evidence["logs"])
            # 未确认与已生效两类分别展示，互不吞并。
            self.assertIn("远端命令退出未确认，请核对设备占用锁：D1", toasts)
            self.assertIn("已生效待开机 1 台", toasts)
            self.assertIn("[D2] 解锁命令已生效", logs)
            # 混合批次不得给出整批重试建议（与未确认设备保留锁冲突），
            # 也不得出现"请勿重复执行"的全批结论。
            self.assertNotIn("仅对确认未生效的设备单独重试", toasts)
            self.assertNotIn("未生效 1 台", toasts)
            self.assertNotIn("请勿重复执行", toasts)
            # 已生效设备仍进入 fastboot→正常启动的协议刷新；
            # 未确认退出的错误语义经外层错误日志保留。
            self.assertEqual(evidence["refresh"], [["D1", "D2"]])
            self.assertIn("设备解锁失败", logs)
        finally:
            page.close()

    def test_worker_fastboot_selectable_for_bootloader_actions_only(self):
        page = self.new_page()
        try:
            self._setup_bootloader_unlock_page(page)
            # Worker Fastboot（空闲）可勾选并进入 Bootloader 执行集；
            # ADB Proxy fastboot 不可勾选；本机 loader 资格不变。
            page.evaluate(
                """
                state.devices = [
                    {device_id: 'FB-W', status: 'fastboot', locked: false,
                     cluster_worker_id: 'wk-2', transport: 'local_usb'},
                    {device_id: 'FB-P', status: 'fastboot', locked: false,
                     transport: 'adb_proxy', adb_proxy_source_worker_id: 'ws-1',
                     cluster_worker_id: 'ats-worker-controller'},
                    {device_id: 'LD-L', status: 'loader', locked: false,
                     transport: 'local_usb'}
                ];
                state.selectedDevices = new Set();
                renderDevices();
                """
            )
            worker_fastboot = page.locator('.device-item[data-device-id="FB-W"]')
            proxy_fastboot = page.locator('.device-item[data-device-id="FB-P"]')
            local_loader = page.locator('.device-item[data-device-id="LD-L"]')
            expect(worker_fastboot.locator('input[type="checkbox"]')).to_be_enabled()
            expect(proxy_fastboot.locator('input[type="checkbox"]')).to_be_disabled()
            expect(local_loader.locator('input[type="checkbox"]')).to_be_enabled()

            page.evaluate("toggleDevice('FB-W')")
            self.assertEqual(
                page.evaluate("Array.from(state.selectedDevices)"), ["FB-W"]
            )
            # 勾选资格放宽不进入 CTS 全选：清空后 selectAll 只按 ADB 测试
            # 谓词挑设备，Worker Fastboot 与 Loader 均不可选，保持为空。
            page.evaluate("state.selectedDevices.clear()")
            page.evaluate("selectAllDevices()")
            self.assertEqual(
                page.evaluate("Array.from(state.selectedDevices)"), []
            )

            # Bootloader 执行集按专用谓词过滤并定向 Worker 通道。
            page.evaluate("state.selectedDevices = new Set(['FB-W'])")
            cluster_posts = []

            def handle_cluster_post(route):
                cluster_posts.append(route.request.post_data_json)
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "success": True,
                        "accepted": True,
                        "command_id": "cmd-wf",
                        "message": "accepted",
                    }),
                )

            def handle_command(route):
                route.fulfill(json={
                    "command": {
                        "id": "cmd-wf",
                        "status": "completed",
                        "result": {
                            "results": [
                                {"device": "FB-W", "success": True}
                            ],
                            "summary": {"total": 1, "success": 1, "failed": 0},
                        },
                    }
                })

            page.route("**/api/cluster/devices/actions", handle_cluster_post)
            page.route("**/api/cluster/commands/cmd-wf", handle_command)
            page.evaluate("lockSelectedDevices('unlock')")
            page.wait_for_function("window._bl.toasts.length > 0", timeout=10000)
            self.assertEqual(
                cluster_posts,
                [{"worker_id": "wk-2", "devices": ["FB-W"], "action": "bootloader_unlock"}],
            )
            evidence = page.evaluate("window._bl")
            self.assertTrue(any("成功 1 台" in t for t in evidence["toasts"]))
            # 解锁完成后设备进入 fastboot→正常启动的协议刷新。
            self.assertEqual(evidence["refresh"], [["FB-W"]])
        finally:
            page.close()
