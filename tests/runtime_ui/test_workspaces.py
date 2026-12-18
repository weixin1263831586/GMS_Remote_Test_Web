"""Host workspace selection, scope, desktop and connection lifecycle."""

import itertools
import json
import re

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeWorkspacesTests(RuntimeUiHarness):
    def test_workspace_boot_retries_read_after_temporary_dependency_failure(self):
        page = self.new_page()
        methods = []

        def workspace_context(route):
            # Boot may only read the context. Restoring a page, a suite or a
            # recovered job is local state until the user changes something, so
            # any PATCH during initialization is a regression.
            methods.append(route.request.method)
            if len(methods) == 1:
                route.fulfill(status=503, json={"success": False, "code": "DEPENDENCY_UNAVAILABLE"})
            else:
                route.continue_()

        try:
            page.route("**/api/users/workspace-context", workspace_context)
            self.goto_shell(page)
            self.assertTrue(page.evaluate("async () => { await GmsWorkspace.ready; return GmsWorkspace.initialized; }"))
            self.assertEqual(methods, ["GET", "GET"])
        finally:
            page.close()

    def test_knowledge_upload_opens_native_chooser_and_accepts_drop(self):
        page = self.new_page()
        uploads = []
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('notes', null)")
            page.locator('#page-notes [data-click="kbOpenUpload"]').click()
            zone = page.locator('#kb-upload-drop-zone')
            expect(zone).to_be_visible()
            # A native file chooser event proves the input's default action
            # was not cancelled by the delegated click on its former parent.
            for action in (
                lambda: zone.locator("svg").click(),
                lambda: zone.get_by_text("点击选择或拖拽文件到此处").click(),
                lambda: zone.click(position={"x": 10, "y": 10}),
                lambda: zone.press("Enter"),
                lambda: zone.press("Space"),
            ):
                with page.expect_file_chooser() as chooser:
                    action()
                self.assertEqual(chooser.value.element.get_attribute("id"), "kb-upload-input")
                self.assertTrue(chooser.value.is_multiple())

            held = []

            def capture_upload(route):
                uploads.append(route.request.post_data or "")
                if len(uploads) == 1:
                    held.append(route)
                    return
                route.fulfill(
                    status=400, content_type="application/json",
                    body=json.dumps({"error": f"UI upload fixture {len(uploads)}"}),
                )

            page.route("**/api/knowledge/upload", capture_upload)
            page.route("**/api/knowledge/upload/progress/*", lambda route: route.fulfill(
                status=200, content_type="application/json",
                body=json.dumps({"success": True, "data": {"phase": "parsing", "percent": 30}}),
            ))
            with page.expect_file_chooser() as chooser:
                zone.locator("svg").click()
            chooser.value.set_files({
                "name": "picker.txt", "mimeType": "text/plain", "buffer": b"picker",
            })
            status = page.locator("#kb-upload-status")
            label = status.locator(".kb-upload-label")
            percent = status.locator(".kb-upload-percent")
            # A phase without measured page progress shows the running elapsed
            # time; the server's aggregate percent is not a stage percentage.
            expect(label).to_have_text("准备解析 · 1/1: picker.txt")
            expect(percent).to_have_text(re.compile(r"^耗时 \d+:\d{2}$"))
            geometry = status.evaluate("""el => {
                const label = el.querySelector('.kb-upload-label');
                const value = el.querySelector('.kb-upload-percent');
                const style = getComputedStyle(el);
                return {
                    gap: value.getBoundingClientRect().left - label.getBoundingClientRect().right,
                    right: el.getBoundingClientRect().right - value.getBoundingClientRect().right,
                    inset: parseFloat(style.paddingRight) + parseFloat(style.borderRightWidth),
                    align: getComputedStyle(value).textAlign,
                };
            }""")
            self.assertGreaterEqual(geometry["gap"], 0)
            self.assertAlmostEqual(geometry["right"], geometry["inset"], delta=1)
            self.assertEqual(geometry["align"], "right")
            self.assertEqual(len(held), 1)
            self.assertEqual(len(held[0].request.headers["x-gms-upload-id"]), 32)
            modal = page.locator("#kb-upload-modal")
            chip = page.locator('[data-modal-for="kb-upload-modal"]')
            modal.locator(".modal-window-minimize").click()
            expect(modal).to_be_hidden()
            expect(chip).to_be_visible()
            expect(chip.get_by_role("button", name="关闭", exact=True)).to_be_disabled()
            expect(chip.locator(".modal-minimized-title")).to_contain_text("picker.txt")
            self.assertEqual(len(uploads), 1)
            held[0].fulfill(status=400, content_type="application/json",
                            body=json.dumps({"error": "UI upload fixture 1"}))
            expect(chip.locator(".modal-minimized-title")).to_have_text("UI upload fixture 1")
            expect(chip.get_by_role("button", name="关闭", exact=True)).to_be_enabled()
            chip.locator("button").first.click()
            expect(modal).to_be_visible()
            expect(status).to_have_text("UI upload fixture 1")
            expect(percent).to_have_count(0)
            self.assertEqual(len(uploads), 1)
            self.assertIn("picker.txt", uploads[0])

            # Drag/drop reaches the same multipart upload flow without a chooser.
            zone.evaluate("""el => {
                const data = new DataTransfer();
                data.items.add(new File(['drop'], 'dropped.txt', {type: 'text/plain'}));
                el.dispatchEvent(new DragEvent('dragover', {bubbles: true,
                    cancelable: true, dataTransfer: data}));
                el.dispatchEvent(new DragEvent('drop', {bubbles: true,
                    cancelable: true, dataTransfer: data}));
            }""")
            expect(status).to_have_text("UI upload fixture 2")
            self.assertEqual(len(uploads), 2)
            self.assertIn("dropped.txt", uploads[1])
        finally:
            page.close()

    def test_multi_host_switch_refreshes_only_selected_pane(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.wait_for_function("window.GmsWorkspace && typeof renderHostWorkspace === 'function'")
            result = page.evaluate(
                """async () => {
                  const originalDesktopMount = mountHostWorkspacePane;
                  const originalTerminalMount = mountTerminalWorkspacePane;
                  const desktopMounts = [];
                  const terminalMounts = [];
                  try {
                    desktopHosts = [
                      {id: 'default', worker_id: 'ats-worker-controller', name: 'Local', connection: 'local@127.0.0.1'},
                      {id: 'cluster:worker-a', worker_id: 'worker-a', name: 'Worker A', connection: 'a@192.0.2.10'},
                      {id: 'cluster:worker-b', worker_id: 'worker-b', name: 'Worker B', connection: 'b@192.0.2.11'},
                    ];
                    currentHost = desktopHosts[0];
                    currentPage = 'desktop';
                    hostWorkspace.layout = 'horizontal';
                    hostWorkspace.panes = [
                      {type: 'desktop', hostId: 'default'},
                      {type: 'desktop', hostId: 'cluster:worker-a'},
                    ];
                    hostWorkspace.instances.clear();
                    hostWorkspace.paneGenerations.clear();
                    hostWorkspace.renderedSignature = null;
                    document.getElementById('host-workspace-grid').replaceChildren();
                    mountHostWorkspacePane = async (index, pane) => {
                      const body = document.getElementById(`host-workspace-body-${index}`);
                      const frame = document.createElement('iframe');
                      frame.dataset.hostId = pane.hostId;
                      body.replaceChildren(frame);
                      hostWorkspace.instances.set(index, {
                        type: 'desktop', hostId: pane.hostId, frame, disposed: false,
                      });
                      desktopMounts.push({index, hostId: pane.hostId});
                    };
                    renderHostWorkspace();
                    await new Promise(resolve => setTimeout(resolve, 20));
                    const desktopFirst = hostWorkspace.instances.get(0);
                    const workerBefore = GmsWorkspace.get().worker_id;
                    changeHostWorkspacePaneHost(1, 'cluster:worker-b');
                    const desktopAfter = hostWorkspace.instances.get(0);
                    const desktopDuplicateDisabled = document.querySelector(
                      '[data-workspace-pane="0"] option[value="cluster:worker-b"]'
                    )?.disabled;
                    const desktopMountCountBeforeDuplicate = desktopMounts.length;
                    changeHostWorkspacePaneHost(1, 'default');

                    currentPage = 'terminal';
                    terminalWorkspace.layout = 'horizontal';
                    terminalWorkspace.panes = [
                      {hostId: 'default'},
                      {hostId: 'cluster:worker-a'},
                    ];
                    terminalWorkspace.instances.clear();
                    terminalWorkspace.paneGenerations.clear();
                    terminalWorkspace.renderedSignature = null;
                    document.getElementById('terminal-workspace-grid').replaceChildren();
                    mountTerminalWorkspacePane = async (index, pane) => {
                      const body = document.getElementById(`terminal-workspace-body-${index}`);
                      const surface = document.createElement('div');
                      surface.className = 'host-workspace-terminal';
                      surface.dataset.hostId = pane.hostId;
                      body.replaceChildren(surface);
                      terminalWorkspace.instances.set(index, {
                        type: 'terminal', hostId: pane.hostId, disposed: false,
                      });
                      terminalMounts.push({index, hostId: pane.hostId});
                    };
                    renderTerminalWorkspace();
                    const terminalFirst = terminalWorkspace.instances.get(0);
                    changeTerminalWorkspaceHost(1, 'cluster:worker-b');
                    const terminalAfter = terminalWorkspace.instances.get(0);
                    const terminalDuplicateDisabled = document.querySelector(
                      '[data-terminal-pane="0"] option[value="cluster:worker-b"]'
                    )?.disabled;
                    const terminalMountCountBeforeDuplicate = terminalMounts.length;
                    changeTerminalWorkspaceHost(1, 'default');

                    return {
                      desktopMounts,
                      terminalMounts,
                      desktopFirstPreserved: desktopFirst === desktopAfter,
                      terminalFirstPreserved: terminalFirst === terminalAfter,
                      desktopPaneHosts: hostWorkspace.panes.map(pane => pane.hostId),
                      terminalPaneHosts: terminalWorkspace.panes.map(pane => pane.hostId),
                      desktopDuplicateDisabled,
                      terminalDuplicateDisabled,
                      desktopDuplicateIgnored: desktopMounts.length === desktopMountCountBeforeDuplicate,
                      terminalDuplicateIgnored: terminalMounts.length === terminalMountCountBeforeDuplicate,
                      workerUnchanged: GmsWorkspace.get().worker_id === workerBefore,
                    };
                  } finally {
                    mountHostWorkspacePane = originalDesktopMount;
                    mountTerminalWorkspacePane = originalTerminalMount;
                  }
                }"""
            )
            self.assertEqual(
                result["desktopMounts"],
                [
                    {"index": 0, "hostId": "default"},
                    {"index": 1, "hostId": "cluster:worker-a"},
                    {"index": 1, "hostId": "cluster:worker-b"},
                ],
            )
            self.assertEqual(
                result["terminalMounts"],
                [
                    {"index": 0, "hostId": "default"},
                    {"index": 1, "hostId": "cluster:worker-b"},
                ],
            )
            self.assertTrue(result["desktopFirstPreserved"])
            self.assertTrue(result["terminalFirstPreserved"])
            self.assertEqual(result["desktopPaneHosts"], ["default", "cluster:worker-b"])
            self.assertEqual(result["terminalPaneHosts"], ["default", "cluster:worker-b"])
            self.assertTrue(result["desktopDuplicateDisabled"])
            self.assertTrue(result["terminalDuplicateDisabled"])
            self.assertTrue(result["desktopDuplicateIgnored"])
            self.assertTrue(result["terminalDuplicateIgnored"])
            self.assertTrue(result["workerUnchanged"])
        finally:
            page.close()

    def test_single_host_switch_applies_on_first_change(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.wait_for_function("window.GmsWorkspace && typeof renderHostWorkspace === 'function'")
            result = page.evaluate(
                """async () => {
                  const originalDesktopMount = mountHostWorkspacePane;
                  const originalTerminalMount = mountTerminalWorkspacePane;
                  try {
                    desktopHosts = [
                      {id: 'cluster:worker-a', worker_id: 'worker-a', name: 'Worker A', connection: 'a@192.0.2.10'},
                      {id: 'cluster:worker-b', worker_id: 'worker-b', name: 'Worker B', connection: 'b@192.0.2.11'},
                    ];
                    state.clusterStatus = {enabled: true};
                    GmsWorkspace.update(
                      {scope_mode: 'cluster', worker_id: 'worker-a'},
                      {source: 'test-setup', persist: false}
                    );

                    hostWorkspaceClusterEnabled = true;
                    hostWorkspaceScopeModeInitialized = true;
                    hostWorkspace.layout = 'single';
                    hostWorkspace.panes = [{type: 'desktop', hostId: 'cluster:worker-a'}];
                    hostWorkspace.clusterState = snapshotHostClusterState();
                    hostWorkspace.instances.clear();
                    hostWorkspace.paneGenerations.clear();
                    hostWorkspace.renderedSignature = null;
                    document.getElementById('host-workspace-grid').replaceChildren();
                    mountHostWorkspacePane = async (index, pane) => {
                      const body = document.getElementById(`host-workspace-body-${index}`);
                      const surface = document.createElement('div');
                      surface.dataset.hostId = pane.hostId;
                      body.replaceChildren(surface);
                      hostWorkspace.instances.set(index, {
                        type: 'desktop', hostId: pane.hostId, disposed: false,
                      });
                    };
                    currentPage = 'desktop';
                    renderHostWorkspace();
                    await new Promise(resolve => setTimeout(resolve, 20));
                    changeHostWorkspacePaneHost(0, 'cluster:worker-b');
                    await new Promise(resolve => setTimeout(resolve, 20));
                    const desktopPaneHost = hostWorkspace.panes[0].hostId;
                    const desktopSurfaceHost = document.querySelector(
                      '#host-workspace-body-0 [data-host-id]'
                    )?.dataset.hostId;

                    GmsWorkspace.update(
                      {worker_id: 'worker-a', origin_page: 'test'},
                      {source: 'test-reset', persist: false}
                    );
                    terminalWorkspace.layout = 'single';
                    terminalWorkspace.panes = [{hostId: 'cluster:worker-a'}];
                    terminalWorkspace.clusterState = snapshotTerminalClusterState();
                    terminalWorkspace.instances.clear();
                    terminalWorkspace.paneGenerations.clear();
                    terminalWorkspace.renderedSignature = null;
                    document.getElementById('terminal-workspace-grid').replaceChildren();
                    mountTerminalWorkspacePane = async (index, pane) => {
                      const body = document.getElementById(`terminal-workspace-body-${index}`);
                      const surface = document.createElement('div');
                      surface.dataset.hostId = pane.hostId;
                      body.replaceChildren(surface);
                      terminalWorkspace.instances.set(index, {
                        type: 'terminal', hostId: pane.hostId, disposed: false,
                      });
                    };
                    currentPage = 'terminal';
                    renderTerminalWorkspace();
                    changeTerminalWorkspaceHost(0, 'cluster:worker-b');
                    await new Promise(resolve => setTimeout(resolve, 20));

                    return {
                      desktopPaneHost,
                      desktopSurfaceHost,
                      terminalPaneHost: terminalWorkspace.panes[0].hostId,
                      terminalSurfaceHost: document.querySelector(
                        '#terminal-workspace-body-0 [data-host-id]'
                      )?.dataset.hostId,
                      contextWorker: GmsWorkspace.get().worker_id,
                    };
                  } finally {
                    mountHostWorkspacePane = originalDesktopMount;
                    mountTerminalWorkspacePane = originalTerminalMount;
                  }
                }"""
            )
            self.assertEqual(result["desktopPaneHost"], "cluster:worker-b")
            self.assertEqual(result["desktopSurfaceHost"], "cluster:worker-b")
            self.assertEqual(result["terminalPaneHost"], "cluster:worker-b")
            self.assertEqual(result["terminalSurfaceHost"], "cluster:worker-b")
            self.assertEqual(result["contextWorker"], "worker-b")
        finally:
            page.close()

    def test_anonymous_mode_opens_elevation_dialog_before_desktop_request(self):
        page = self.new_page()
        protected_requests = []
        page.on(
            "request",
            lambda request: protected_requests.append(request.url)
            if "/api/desktop/" in request.url
            else None,
        )
        try:
            self.goto_shell(page)
            page.evaluate(
                """
                () => {
                  state.currentUser = null;
                  state.authRequired = false;
                  state.authSetupRequired = false;
                  state.elevated = false;
                  state.elevatedUntil = null;
                  switchPage('desktop', null);
                }
                """
            )
            expect(page.locator("#elevate-modal")).to_have_class(re.compile(r"show"))
            expect(page.locator("#elevate-username")).to_be_editable()
            expect(page.locator("#elevate-password")).to_be_editable()
            self.assertEqual(protected_requests, [])
        finally:
            page.close()

    def test_desktop_prompts_before_protected_vnc_requests(self):
        page = self.new_page()
        protected_responses = []
        page.on(
            "response",
            lambda response: protected_responses.append(response.status)
            if "/api/desktop/" in response.url
            else None,
        )
        page.route(
            "**/api/desktop/vnc/status",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body='{"success":true,"running":true}',
            ),
        )
        page.route(
            "**/api/desktop/novnc/access",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body='{"success":true,"url":"about:blank"}',
            ),
        )
        try:
            auth = f'{self.base_url}/api/auth'
            ordinary = {'username': 'desktop-fixture', 'password': 'Fixture-Desktop-2026!'}
            created = page.request.post(f'{auth}/users', data={**ordinary, 'role': 'user'})
            self.assertTrue(created.ok, created.text())
            login = page.request.post(f'{auth}/login', data=ordinary)
            self.assertTrue(login.ok, login.text())
            self.goto_shell(page)
            page.evaluate("switchPage('desktop', null)")
            expect(page.locator("#elevate-modal")).to_have_class(re.compile(r"show"))
            self.assertEqual(protected_responses, [])
            page.locator("#elevate-password").fill("UiSmokeAdmin-2026!")
            page.locator("#elevate-modal .btn-primary").click()
            expect(page.locator("#host-workspace-grid iframe")).to_have_count(1)
            self.assertTrue(protected_responses)
            self.assertNotIn(403, protected_responses)
            status = page.request.get(f'{auth}/status').json()
            self.assertTrue(status['elevated'])
            self.assertEqual(status['user']['id'], login.json()['user']['id'])
        finally:
            page.close()

    def test_rapid_test_host_switch_keeps_latest_context_and_devices(self):
        page = self.new_page()

        def json_response(route, payload):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(payload),
            )

        page.route(
            "**/api/cluster/status",
            lambda route: json_response(route, {
                "success": True,
                "enabled": True,
                "local_worker_id": "ats-worker-controller",
            }),
        )
        page.route(
            "**/api/cluster/workers",
            lambda route: json_response(route, {
                "success": True,
                "workers": [
                    {"id": "ats-worker-controller", "name": "Local", "status": "online"},
                    {"id": "worker-a", "name": "Worker A", "status": "online"},
                    {"id": "worker-b", "name": "Worker B", "status": "online"},
                ],
            }),
        )
        page.route(
            "**/api/devices/list*",
            lambda route: json_response(route, []),
        )
        page.route(
            "**/api/test/suites*",
            lambda route: json_response(route, {"success": True, "suites": []}),
        )

        try:
            self.goto_shell(page)
            page.wait_for_function("window.GmsWorkspace && window.state")
            result = page.evaluate(
                """async () => {
                    const originalFetch = window.GmsApi.requestRaw;
                    const jsonResponse = value => new Response(JSON.stringify(value), {
                        status: 200,
                        headers: {'Content-Type': 'application/json'}
                    });
                    window.GmsApi.requestRaw = (input, options = {}) => {
                        const url = String(input);
                        if (url.includes('/api/cluster/devices?worker_id=')) {
                            const worker = new URL(url, location.origin).searchParams.get('worker_id');
                            const delay = worker === 'worker-a' ? 250 : 20;
                            const payload = {success: true, devices: [{
                                id: `${worker}:DEVICE-${worker.slice(-1).toUpperCase()}`,
                                serial: `DEVICE-${worker.slice(-1).toUpperCase()}`,
                                worker_id: worker,
                                state: 'available',
                                properties: {model: worker}
                            }]};
                            return new Promise(resolve => setTimeout(
                                () => resolve(jsonResponse(payload)), delay
                            ));
                        }
                        if (url.includes('/api/cluster/suites?worker_id=')) {
                            return Promise.resolve(jsonResponse({success: true, suites: []}));
                        }
                        if (url.endsWith('/api/users/workspace-context')
                                && String(options.method || '').toUpperCase() === 'PATCH') {
                            const body = JSON.parse(options.body || '{}');
                            const delay = body.worker_id === 'worker-a' ? 250 : 20;
                            return new Promise(resolve => setTimeout(
                                () => resolve(jsonResponse({
                                    success: true, data: {context: body}
                                })), delay
                            ));
                        }
                        return originalFetch(input, options);
                    };

                    state.clusterStatus = {enabled: true, local_worker_id: 'ats-worker-controller'};
                    const select = document.getElementById('cluster-worker');
                    select.innerHTML = '<option value="worker-a">A</option><option value="worker-b">B</option>';

                    // Start persisting A, then select B while A is in flight.
                    GmsWorkspace.update({scope_mode: 'cluster', worker_id: 'worker-a'});
                    await new Promise(resolve => setTimeout(resolve, 150));
                    GmsWorkspace.update({scope_mode: 'cluster', worker_id: 'worker-b'});
                    await new Promise(resolve => setTimeout(resolve, 550));

                    select.value = 'worker-a';
                    const first = switchTestWorker();
                    await new Promise(resolve => setTimeout(resolve, 25));
                    select.value = 'worker-b';
                    await switchTestWorker();
                    await first;
                    return {
                        contextWorker: GmsWorkspace.get().worker_id,
                        selectedWorker: select.value,
                        deviceIds: state.devices.map(device => device.device_id),
                        deviceWorkers: state.devices.map(device => device.cluster_worker_id),
                    };
                }"""
            )

            self.assertEqual(result["contextWorker"], "worker-b")
            self.assertEqual(result["selectedWorker"], "worker-b")
            self.assertEqual(result["deviceIds"], ["worker-b:DEVICE-B"])
            self.assertEqual(result["deviceWorkers"], ["worker-b"])
        finally:
            page.close()

    def test_single_mode_simplifies_host_workspaces_and_report_header_is_stable(self):
        page = self.new_page()
        novnc_access_requests = []

        def grant_novnc_access(route):
            novnc_access_requests.append(route.request.url)
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"success":true,"url":"about:blank"}',
            )

        page.route(
            "**/api/desktop/vnc/status",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body='{"success":true,"running":true}',
            ),
        )
        page.route(
            "**/api/desktop/novnc/access",
            grant_novnc_access,
        )
        try:
            elevated = page.request.post(
                f"{self.base_url}/api/auth/elevate",
                data={
                    "username": "ui-admin",
                    "password": "UiSmokeAdmin-2026!",
                },
            )
            self.assertTrue(elevated.ok, elevated.text())
            self.goto_shell(page)
            page.evaluate("state.elevated = true; applyClusterMode(false)")
            page.evaluate("() => { switchPage('desktop', null); return true; }")
            expect(page.locator("#host-workspace-grid .host-workspace-pane")).to_have_count(1)
            expect(page.locator("#host-workspace-grid iframe")).to_have_count(1)
            expect(page.locator("[data-workspace-layout]").first).to_be_hidden()
            expect(page.locator("#host-workspace-grid [data-multi-host-control]").first).to_be_hidden()

            page.evaluate("() => { switchPage('reports', null); return true; }")
            page.evaluate("() => { switchPage('desktop', null); return true; }")
            expect(page.locator("#host-workspace-grid iframe")).to_have_count(1)
            page.wait_for_timeout(500)
            self.assertEqual(len(novnc_access_requests), 1)

            page.evaluate("() => { switchPage('reports', null); return true; }")
            checkbox = page.locator("#filter-user-checkbox")
            before = checkbox.bounding_box()
            page.evaluate("applyClusterMode(true)")
            after_cluster = checkbox.bounding_box()
            page.evaluate("applyClusterMode(false)")
            after_single = checkbox.bounding_box()
            self.assertIsNotNone(before)
            self.assertAlmostEqual(before["x"], after_cluster["x"], delta=1)
            self.assertAlmostEqual(before["x"], after_single["x"], delta=1)
        finally:
            page.close()

    def test_local_desktop_mount_does_not_wait_for_cluster_host_directory(self):
        page = self.new_page()
        page.route(
            "**/api/desktop/vnc/status",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body='{"success":true,"running":true}',
            ),
        )
        page.route(
            "**/api/desktop/novnc/access",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body='{"success":true,"url":"about:blank"}',
            ),
        )
        page.add_init_script(
            """
            window.__desktopHostDirectoryRequested = false;
            window.__desktopHostDirectoryResolved = false;
            const nativeFetch = window.fetch;
            window.fetch = (input, options = {}) => {
              const request = nativeFetch(input, options);
              if (!String(input).includes('/api/cluster/hosts')) return request;
              window.__desktopHostDirectoryRequested = true;
              return new Promise((resolve, reject) => setTimeout(() => {
                request.then(response => {
                  window.__desktopHostDirectoryResolved = true;
                  resolve(response);
                }, reject);
              }, 2000));
            };
            """
        )
        try:
            elevated = page.request.post(
                f"{self.base_url}/api/auth/elevate",
                data={"username": "ui-admin", "password": "UiSmokeAdmin-2026!"},
            )
            self.assertTrue(elevated.ok, elevated.text())
            self.goto_shell(page)
            page.evaluate(
                """() => {
                  state.elevated = true;
                  state.elevatedUntil = Date.now() + 60000;
                  switchPage('desktop', null);
                }"""
            )
            page.wait_for_function("window.__desktopHostDirectoryRequested === true")
            expect(page.locator("#host-workspace-grid iframe")).to_have_count(1)
            self.assertFalse(page.evaluate("window.__desktopHostDirectoryResolved"))
            page.wait_for_function("window.__desktopHostDirectoryResolved === true")

            parallel_requests = page.evaluate(
                """async () => {
                  const originalApiCall = apiCall;
                  const originalAccess = requestNovncAccess;
                  const events = [];
                  try {
                    apiCall = async path => {
                      events.push('status-start');
                      await new Promise(resolve => setTimeout(resolve, 40));
                      events.push('status-end');
                      return {success: true, running: true};
                    };
                    requestNovncAccess = async () => {
                      events.push('access-start');
                      await new Promise(resolve => setTimeout(resolve, 40));
                      events.push('access-end');
                      return 'about:blank';
                    };
                    await resolveWorkspaceVncUrl({
                      id: 'default', worker_id: workspaceLocalWorkerId()
                    });
                    return events;
                  } finally {
                    apiCall = originalApiCall;
                    requestNovncAccess = originalAccess;
                  }
                }"""
            )
            self.assertEqual(parallel_requests[:2], ["status-start", "access-start"])

            page.evaluate(
                "window.__retainedDesktopFrame = document.querySelector('#host-workspace-grid iframe')"
            )
            page.evaluate("switchPage('reports', null)")
            page.evaluate("switchPage('desktop', null)")
            expect(page.locator("#host-workspace-grid iframe")).to_have_count(1)
            self.assertTrue(
                page.evaluate(
                    "document.querySelector('#host-workspace-grid iframe') === window.__retainedDesktopFrame"
                )
            )
        finally:
            page.close()

    def test_enabling_cluster_refreshes_stale_desktop_host_directory_without_navigation(self):
        page = self.new_page()
        host_requests = []

        def serve_cluster_hosts(route):
            host_requests.append(route.request.url)
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "success": True,
                    "hosts": [{
                        "worker_id": "ats-worker-controller",
                        "address": "127.0.0.1",
                        "ssh_user": "ui-smoke",
                        "status": "online",
                    }, {
                        "worker_id": "worker-a",
                        "address": "192.0.2.10",
                        "ssh_user": "worker-a",
                        "status": "online",
                    }],
                }),
            )

        page.route("**/api/cluster/hosts", serve_cluster_hosts)
        try:
            self.goto_shell(page)
            page.wait_for_function(
                "typeof toggleClusterMode === 'function' "
                "&& typeof refreshClusterHostDirectory === 'function'"
            )
            host_requests.clear()
            result = page.evaluate(
                """
                async () => {
                    const originals = {
                        loadClusterWorkers,
                        loadDevices,
                        loadTestSuites,
                        loadTestReports,
                        mountHostWorkspacePane,
                        showToast,
                    };
                    let workerRefreshForce = null;
                    try {
                        loadClusterWorkers = async force => {
                            workerRefreshForce = force;
                            return [];
                        };
                        loadDevices = async () => [];
                        loadTestSuites = async () => [];
                        loadTestReports = async () => [];
                        mountHostWorkspacePane = () => {};
                        showToast = () => {};

                        state.clusterStatus = {
                            enabled: true,
                            local_worker_id: 'ats-worker-controller',
                        };
                        window.GmsWorkspace.update({
                            scope_mode: 'single',
                            worker_id: 'ats-worker-controller',
                            device_ids: [],
                        }, {source: 'test-setup', persist: false});
                        desktopHosts = [{
                            id: 'default',
                            worker_id: 'ats-worker-controller',
                            name: 'Controller',
                            connection: 'ui-smoke@127.0.0.1',
                        }];
                        currentHost = desktopHosts[0];
                        clusterHostDirectory = {
                            hosts: [{
                                worker_id: 'ats-worker-controller',
                                address: '127.0.0.1',
                                ssh_user: 'ui-smoke',
                                status: 'online',
                            }],
                            loadedAt: Date.now(),
                            promise: null,
                        };
                        currentPage = 'desktop';
                        window.hostWorkspaceInitialized = true;
                        window.terminalWorkspaceInitialized = false;
                        hostWorkspaceScopeModeInitialized = true;
                        hostWorkspaceClusterEnabled = false;
                        hostWorkspace.layout = 'single';
                        hostWorkspace.panes = [{type: 'desktop', hostId: 'default'}];
                        hostWorkspace.maximized = null;
                        hostWorkspace.clusterState = {
                            layout: 'single',
                            panes: [{type: 'desktop', hostId: 'default'}],
                            maximized: null,
                        };
                        hostWorkspace.instances.clear();
                        hostWorkspace.renderedSignature = null;
                        document.getElementById('host-workspace-grid').replaceChildren();
                        renderHostWorkspace();

                        const paneBefore = document.querySelector('[data-workspace-pane="0"]');
                        const body = document.getElementById('host-workspace-body-0');
                        const retainedFrame = document.createElement('iframe');
                        body.replaceChildren(retainedFrame);
                        hostWorkspace.instances.set(0, {
                            type: 'desktop',
                            hostId: 'default',
                            frame: retainedFrame,
                            disposed: false,
                        });

                        await toggleClusterMode();

                        const select = document.querySelector(
                            '[data-workspace-pane="0"] select[aria-label="主机"]'
                        );
                        return {
                            workerRefreshForce,
                            scopeMode: window.GmsWorkspace.get().scope_mode,
                            optionValues: Array.from(select.options).map(option => option.value),
                            paneRetained: paneBefore === document.querySelector('[data-workspace-pane="0"]'),
                            frameRetained: retainedFrame === document.querySelector('#host-workspace-body-0 iframe'),
                        };
                    } finally {
                        loadClusterWorkers = originals.loadClusterWorkers;
                        loadDevices = originals.loadDevices;
                        loadTestSuites = originals.loadTestSuites;
                        loadTestReports = originals.loadTestReports;
                        mountHostWorkspacePane = originals.mountHostWorkspacePane;
                        showToast = originals.showToast;
                    }
                }
                """
            )

            self.assertTrue(result["workerRefreshForce"])
            self.assertEqual(result["scopeMode"], "cluster")
            self.assertIn("cluster:worker-a", result["optionValues"])
            self.assertTrue(result["paneRetained"])
            self.assertTrue(result["frameRetained"])
            self.assertEqual(len(host_requests), 1)
        finally:
            page.close()

    def test_cluster_worker_heartbeat_invalidates_missing_host_directory_entry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof handleServerEvent === 'function'")
            calls = page.evaluate(
                """
                () => {
                    const originalRefresh = window.refreshClusterHostDirectoryForWorker;
                    const originalPage = currentPage;
                    const originalContext = window.GmsWorkspace.get();
                    const refreshCalls = [];
                    try {
                        window.GmsWorkspace.update({
                            scope_mode: 'cluster',
                            worker_id: 'ats-worker-controller',
                        }, {source: 'test-setup', persist: false});
                        currentPage = 'reports';
                        window.refreshClusterHostDirectoryForWorker = async (...args) => {
                            refreshCalls.push(args);
                        };
                        handleServerEvent('worker.updated', {
                            worker_id: 'worker-late',
                            status: 'online',
                        });
                        return refreshCalls;
                    } finally {
                        window.refreshClusterHostDirectoryForWorker = originalRefresh;
                        currentPage = originalPage;
                        window.GmsWorkspace.update(originalContext, {
                            source: 'test-cleanup',
                            persist: false,
                        });
                    }
                }
                """
            )
            self.assertEqual(calls, [["worker-late", "online"]])
        finally:
            page.close()

    def test_host_workspace_stale_connection_cannot_overwrite_another_host_status(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate(
                """
                async () => {
                    const originalElevation = ensureTerminalElevation;
                    const originalResolver = resolveWorkspaceVncUrl;
                    const grid = document.getElementById('host-workspace-grid');
                    grid.innerHTML = `
                        <section class="host-workspace-pane" data-workspace-pane="0">
                            <div class="host-workspace-pane-header">
                                <span id="host-workspace-status-0">准备中</span>
                            </div>
                            <div class="host-workspace-pane-body" id="host-workspace-body-0"></div>
                        </section>`;
                    const body = document.getElementById('host-workspace-body-0');
                    desktopHosts = [
                        {id: 'cluster:a', worker_id: 'a', connection: 'a@192.0.2.10'},
                        {id: 'cluster:b', worker_id: 'b', connection: 'b@192.0.2.11'}
                    ];
                    hostWorkspace.renderGeneration = 41;
                    hostWorkspace.panes = [{type: 'desktop', hostId: 'cluster:a'}];
                    hostWorkspace.paneGenerations.set(0, 1);
                    let rejectOldAccess;
                    ensureTerminalElevation = async () => true;
                    resolveWorkspaceVncUrl = () => new Promise((resolve, reject) => {
                        rejectOldAccess = reject;
                    });
                    const oldMount = mountHostWorkspaceDesktop(
                        0, desktopHosts[0], body, 41, 'cluster:a', 1
                    );
                    while (!rejectOldAccess) {
                        await new Promise(resolve => setTimeout(resolve, 0));
                    }
                    hostWorkspace.panes[0] = {type: 'desktop', hostId: 'cluster:b'};
                    hostWorkspace.paneGenerations.set(0, 2);
                    body.textContent = 'Worker B desktop';
                    setHostWorkspaceStatus(0, 'Worker B 已连接', true);
                    rejectOldAccess(new Error('Worker A connection failed'));
                    await oldMount;
                    ensureTerminalElevation = originalElevation;
                    resolveWorkspaceVncUrl = originalResolver;
                    return {
                        status: document.getElementById('host-workspace-status-0').textContent,
                        body: body.textContent,
                    };
                }
                """
            )

            self.assertEqual(result["status"], "Worker B 已连接")
            self.assertEqual(result["body"], "Worker B desktop")
        finally:
            page.close()

    def test_host_workspace_initial_scope_never_paints_the_wrong_mode(self):
        for scope_mode, page_name in (
            ("single", "desktop"),
            ("cluster", "desktop"),
            ("single", "terminal"),
            ("cluster", "terminal"),
        ):
            with self.subTest(scope_mode=scope_mode, page_name=page_name):
                page = self.new_page()

                def json_response(route, payload):
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(payload),
                    )

                def response_handler(payload):
                    def handle(route):
                        json_response(route, payload)

                    return handle

                page.route(
                    "**/api/cluster/status",
                    lambda route: json_response(route, {
                        "success": True,
                        "enabled": True,
                        "local_worker_id": "ats-worker-controller",
                    }),
                )
                page.route(
                    "**/api/users/workspace-context",
                    response_handler({
                        "success": True,
                        "data": {"context": {
                            "scope_mode": scope_mode,
                            "worker_id": "worker-a" if scope_mode == "cluster" else "ats-worker-controller",
                            "device_ids": [],
                        }},
                    }),
                )
                page.route(
                    "**/api/cluster/hosts",
                    lambda route: json_response(route, {
                        "success": True,
                        "hosts": [{
                            "worker_id": "worker-a",
                            "name": "Worker A",
                            "status": "online",
                            "address": "192.0.2.10",
                            "ssh_user": "tester",
                        }],
                    }),
                )
                page.route(
                    "**/api/cluster/workers",
                    lambda route: json_response(route, {
                        "success": True,
                        "workers": [{"id": "worker-a", "name": "Worker A", "status": "online"}],
                    }),
                )
                page.route(
                    "**/api/desktop/novnc/access",
                    lambda route: json_response(route, {"success": True, "url": "about:blank"}),
                )
                page.route(
                    "**/api/desktop/vnc/status",
                    lambda route: json_response(route, {"success": True, "running": True}),
                )
                page.add_init_script(
                    """
                    localStorage.setItem('gms_current_page','__PAGE_NAME__');
                    window.__scopeClassHistory=[];
                    window.addEventListener('gms:auth-ready',()=>{
                      state.elevated=true;
                      state.elevatedUntil=Date.now()+60000;
                    });
                    document.addEventListener('DOMContentLoaded',()=>{
                      const record=()=>window.__scopeClassHistory.push(document.body.className);
                      record();
                      new MutationObserver(record).observe(document.body,{attributes:true,attributeFilter:['class']});
                    });
                    const nativeFetch=window.fetch;
                    window.fetch=(input,options={})=>{
                      const request=nativeFetch(input,options);
                      const url=String(input);
                      if(url.includes('/api/cluster/status')||url.includes('/api/users/workspace-context')){
                        return new Promise((resolve,reject)=>setTimeout(()=>request.then(resolve,reject),1000));
                      }
                      return request;
                    };
                    """
                    .replace("__PAGE_NAME__", page_name)
                )
                try:
                    elevated = page.request.post(
                        f"{self.base_url}/api/auth/elevate",
                        data={"username": "ui-admin", "password": "UiSmokeAdmin-2026!"},
                    )
                    self.assertTrue(elevated.ok, elevated.text())
                    page.goto(self.base_url, wait_until="domcontentloaded")
                    page_selector = f"#page-{page_name}"
                    grid_selector = (
                        "#host-workspace-grid"
                        if page_name == "desktop"
                        else "#terminal-workspace-grid"
                    )
                    expect(page.locator("body")).to_have_class(re.compile(r"workspace-scope-pending"))
                    initial_scope = page.locator("html").get_attribute("data-initial-workspace-scope")
                    if initial_scope == "cluster":
                        expect(page.locator(f"{page_selector} .host-workspace-layouts")).to_be_visible()
                        expect(page.locator(f"{page_selector} .host-workspace-mode-pending")).to_be_hidden()
                    else:
                        expect(page.locator(f"{page_selector} .host-workspace-mode-pending")).to_be_visible()
                        expect(page.locator(f"{page_selector} .host-workspace-layouts")).to_be_hidden()
                    expect(page.locator(f"{page_selector} .host-workspace-single-bar")).to_be_hidden()
                    self.assertTrue(page.locator(f"{page_selector} .host-workspace-layouts").evaluate("node => node.inert"))
                    pending_status_box = page.locator(
                        f"{page_selector} .host-workspace-mode-pending .host-workspace-pane-status"
                    ).bounding_box()
                    if initial_scope != "cluster":
                        self.assertIsNotNone(pending_status_box)
                    self.assertEqual(
                        page.locator(grid_selector).evaluate(
                            "grid=>getComputedStyle(grid).visibility"
                        ),
                        "visible",
                    )
                    self.assertTrue(page.locator(grid_selector).evaluate("grid => grid.inert"))
                    expect(page.locator(f"{grid_selector} iframe, {grid_selector} .host-workspace-terminal")).to_have_count(0)

                    expected_class = f"workspace-scope-{scope_mode}"
                    expect(page.locator("body")).to_have_class(re.compile(rf"\b{expected_class}\b"))
                    expect(page.locator(page_selector)).to_have_class(
                        re.compile(r"\bhost-workspace-ready\b")
                    )
                    expect(page.locator(f"{page_selector} .host-workspace-mode-pending")).to_be_hidden()
                    self.assertEqual(
                        page.locator(grid_selector).evaluate(
                            "grid=>getComputedStyle(grid).visibility"
                        ),
                        "visible",
                    )
                    page_box = page.locator(page_selector).bounding_box()
                    grid_box = page.locator(grid_selector).bounding_box()
                    frame_geometry = page.locator(page_selector).evaluate(
                        "page=>{const style=getComputedStyle(page);return {"
                        "inset:parseFloat(style.getPropertyValue('--page-body-frame-inset'))||0,"
                        "top:parseFloat(getComputedStyle(page,'::after').top)||0}}"
                    )
                    self.assertIsNotNone(page_box)
                    self.assertIsNotNone(grid_box)
                    self.assertAlmostEqual(
                        grid_box["x"], page_box["x"] + frame_geometry["inset"], delta=0.5
                    )
                    self.assertAlmostEqual(
                        grid_box["y"], page_box["y"] + frame_geometry["top"], delta=0.5
                    )
                    self.assertAlmostEqual(
                        grid_box["width"],
                        page_box["width"] - (2 * frame_geometry["inset"]),
                        delta=0.5,
                    )
                    self.assertAlmostEqual(
                        grid_box["y"] + grid_box["height"],
                        page_box["y"] + page_box["height"] - frame_geometry["inset"],
                        delta=0.5,
                    )
                    if scope_mode == "single" and page_name == "desktop":
                        status_selector = (
                            "#host-workspace-status-single"
                            if page_name == "desktop"
                            else "#terminal-workspace-status-single"
                        )
                        final_status_box = page.locator(status_selector).bounding_box()
                        title_box = page.locator(
                            f"{page_selector} .page-header-row > .section-title"
                        ).bounding_box()
                        refresh_box = page.locator(
                            f"{page_selector} .host-workspace-single-bar "
                            ".host-workspace-refresh-btn"
                        ).bounding_box()
                        self.assertIsNotNone(final_status_box)
                        self.assertIsNotNone(title_box)
                        self.assertIsNotNone(refresh_box)
                        # A deliberately different mocked server scope can
                        # legitimately change the control set at confirmation.
                        if pending_status_box is not None:
                            for key in ("x", "y", "width", "height"):
                                self.assertAlmostEqual(
                                    final_status_box[key], pending_status_box[key], delta=0.5
                                )
                            self.assertAlmostEqual(title_box["y"], pending_status_box["y"], delta=0.5)
                            self.assertAlmostEqual(refresh_box["y"], pending_status_box["y"], delta=0.5)
                        self.assertGreater(refresh_box["x"], final_status_box["x"])
                        refresh_button = page.locator(
                            f"{page_selector} .host-workspace-single-bar .host-workspace-refresh-btn"
                        )
                        self.assertEqual(refresh_button.evaluate("button => getComputedStyle(button).borderTopWidth"), "0px")
                    else:
                        header = page.locator(f"{page_selector} .host-workspace-pane-header").first
                        expect(header).to_be_visible()
                        self.assertAlmostEqual(header.bounding_box()["height"], 36, delta=0.5)
                        refresh_button = header.locator(".host-workspace-refresh-btn")
                        expect(refresh_button).to_be_visible()
                        self.assertAlmostEqual(refresh_button.bounding_box()["height"], 24, delta=0.5)
                        if scope_mode == "cluster":
                            for control in (header.locator("select"), header.locator("button").last):
                                expect(control).to_be_visible()
                                self.assertAlmostEqual(control.bounding_box()["height"], 24, delta=0.5)
                        else:
                            expect(header.locator("select")).to_be_hidden()
                            expect(header.locator(".host-terminal-status")).to_be_visible()
                    pane = page.locator(f"{page_selector} .host-workspace-pane").first
                    pane_box = pane.bounding_box()
                    pane_style = pane.evaluate(
                        "pane=>{const style=getComputedStyle(pane);return {"
                        "borderTop:style.borderTopWidth,borderRight:style.borderRightWidth,"
                        "borderBottom:style.borderBottomWidth,borderLeft:style.borderLeftWidth}}"
                    )
                    self.assertIsNotNone(pane_box)
                    if scope_mode == "single":
                        self.assertEqual(set(pane_style.values()), {"0px"})
                    else:
                        # The shared 8px page inset is owned by the grid's frame.
                        # Cluster panes keep the card border on three sides; the
                        # top edge is painted inside the first title-bar row
                        # (shared first-row origin), not as a separate pixel.
                        self.assertEqual(
                            [pane_style["borderRight"], pane_style["borderBottom"], pane_style["borderLeft"]],
                            ["1px", "1px", "1px"], pane_style)
                        self.assertEqual(pane_style["borderTop"], "0px")
                        first_row = pane.locator("> .ui-workspace-toolbar:first-child").first
                        self.assertEqual(first_row.evaluate(
                            "el => getComputedStyle(el).boxShadow.includes('inset')"), True)
                        self.assertAlmostEqual(pane_box["x"], grid_box["x"], delta=0.5)
                        self.assertAlmostEqual(pane_box["y"], grid_box["y"], delta=0.5)
                        self.assertLessEqual(
                            pane_box["x"] + pane_box["width"],
                            grid_box["x"] + grid_box["width"] + 0.5,
                        )
                        self.assertLessEqual(
                            pane_box["y"] + pane_box["height"],
                            grid_box["y"] + grid_box["height"] + 0.5,
                        )
                    history = page.evaluate("window.__scopeClassHistory")
                    wrong_class = (
                        "workspace-scope-cluster"
                        if scope_mode == "single"
                        else "workspace-scope-single"
                    )
                    self.assertFalse(any(wrong_class in value for value in history), history)
                    self.assertTrue(any("workspace-scope-pending" in value for value in history), history)
                    self.assertTrue(any(expected_class in value for value in history), history)
                finally:
                    page.close()

    def test_test_suite_cluster_controls_wait_for_scope_before_becoming_visible(self):
        def workspace_context_handler(selected_scope, json_response):
            def handler(route):
                json_response(route, {
                    "success": True,
                    "data": {"context": {
                        "scope_mode": selected_scope,
                        "worker_id": (
                            "worker-a"
                            if selected_scope == "cluster"
                            else "ats-worker-controller"
                        ),
                        "device_ids": [],
                    }},
                })

            return handler

        for scope_mode in ("single", "cluster"):
            with self.subTest(scope_mode=scope_mode):
                page = self.new_page()

                def json_response(route, payload):
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(payload),
                    )

                page.route(
                    "**/api/cluster/status",
                    lambda route: json_response(route, {
                        "success": True,
                        "enabled": True,
                        "local_worker_id": "ats-worker-controller",
                    }),
                )
                page.route(
                    "**/api/users/workspace-context",
                    workspace_context_handler(scope_mode, json_response),
                )
                page.add_init_script(
                    """
                    localStorage.setItem('gms_current_page','test-suites');
                    const nativeFetch=window.fetch;
                    window.fetch=(input,options={})=>{
                      const request=nativeFetch(input,options);
                      const url=String(input);
                      if(url.includes('/api/cluster/status')||url.includes('/api/users/workspace-context')){
                        return new Promise((resolve,reject)=>setTimeout(()=>request.then(resolve,reject),1000));
                      }
                      return request;
                    };
                    """
                )
                try:
                    elevated = page.request.post(
                        f"{self.base_url}/api/auth/elevate",
                        data={"username": "ui-admin", "password": "UiSmokeAdmin-2026!"},
                    )
                    self.assertTrue(elevated.ok, elevated.text())
                    page.goto(self.base_url, wait_until="domcontentloaded")

                    expect(page.locator("#page-test-suites")).to_have_class(
                        re.compile(r"\bactive\b")
                    )
                    expect(page.locator("body")).to_have_class(
                        re.compile(r"workspace-scope-pending")
                    )
                    expect(page.locator("#btn-copy-test-report")).to_be_visible()
                    expect(page.locator("#suite-worker-select")).to_be_hidden()

                    expect(page.locator("body")).to_have_class(
                        re.compile(rf"workspace-scope-{scope_mode}")
                    )
                    if scope_mode == "cluster":
                        expect(page.locator("#btn-copy-test-report")).to_be_visible()
                        expect(page.locator("#suite-worker-select")).to_be_visible()
                    else:
                        expect(page.locator("#btn-copy-test-report")).to_be_visible()
                        expect(page.locator("#suite-worker-select")).to_be_hidden()
                finally:
                    page.close()

    def test_scope_initialization_preserves_pending_adb_target(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate(
                """() => {
                  const localWorkerId = workspaceLocalWorkerId();
                  desktopHosts = [{
                    id: 'default',
                    worker_id: localWorkerId,
                    connection: 'ui-smoke@127.0.0.1',
                  }];
                  hostWorkspaceScopeModeInitialized = false;
                  hostWorkspaceClusterEnabled = false;
                  window.terminalWorkspaceInitialized = false;
                  terminalWorkspace.panes = [{
                    hostId: 'default',
                    mode: 'adb',
                    serialNo: 'PENDING-ADB-1',
                    workerId: localWorkerId,
                  }];
                  terminalWorkspace.clusterState = {
                    layout: 'single',
                    panes: [{hostId: 'default'}],
                    maximized: null,
                  };
                  applyHostWorkspaceScopeMode(true);
                  return terminalWorkspace.panes[0];
                }"""
            )
            self.assertEqual(
                result,
                {
                    "hostId": "default",
                    "mode": "adb",
                    "serialNo": "PENDING-ADB-1",
                    "workerId": page.evaluate("workspaceLocalWorkerId()"),
                },
            )
        finally:
            page.close()

    def test_hidden_host_workspaces_resume_automatically_on_page_entry(self):
        page = self.new_page()
        page.route(
            "**/api/desktop/vnc/status",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body='{"success":true,"running":true}',
            ),
        )
        page.route(
            "**/api/desktop/novnc/access",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body='{"success":true,"url":"about:blank"}',
            ),
        )
        try:
            elevated = page.request.post(
                f"{self.base_url}/api/auth/elevate",
                data={
                    "username": "ui-admin",
                    "password": "UiSmokeAdmin-2026!",
                },
            )
            self.assertTrue(elevated.ok, elevated.text())
            self.goto_shell(page)
            page.wait_for_function("state.authReady")
            page.evaluate(
                """async () => {
                  state.elevated = true;
                  state.elevatedUntil = Date.now() + 60000;
                  switchPage('reports', null);
                  await ensureDesktopInitialized();
                }"""
            )
            page.wait_for_timeout(450)
            expect(page.locator("#host-workspace-status-0")).to_have_text("准备中")
            expect(page.locator("#host-workspace-grid iframe")).to_have_count(0)

            page.evaluate("switchPage('desktop', null)")
            expect(page.locator("#host-workspace-grid iframe")).to_have_count(1)
            expect(page.locator("#host-workspace-status-0")).not_to_have_text("准备中")

            page.evaluate(
                """async () => {
                  switchPage('reports', null);
                  await ensureTerminalWorkspaceInitialized();
                }"""
            )
            page.wait_for_function("window.xtermLoaded === true")
            expect(page.locator("#terminal-workspace-grid .host-workspace-terminal")).to_have_count(0)

            page.evaluate("switchPage('terminal', null)")
            expect(page.locator("#terminal-workspace-grid .host-workspace-terminal")).to_have_count(1)
            expect(page.locator("#terminal-workspace-status-0")).not_to_have_text("准备中")
        finally:
            page.close()

    def test_page_header_action_controls_and_stat_cards_share_uniform_template(self):
        """页面右上角动作控件与顶部统计卡的全站统一几何验收。

        - 单机范围：各页右上角动作区控件（按钮/下拉/label，含 devices 页签组）
          使用 12px 字号及统一动作区高度；desktop/terminal 单机状态条
          （pane-status + 刷新按钮）同处一条 24px 中线。
        - 集群范围：test-suites 主机下拉使用 28px/12px。
        - users/devices/security-audit/api-docs 四页顶部统计卡共用 page-stat
          模板：卡片外壳高度一致（24px 数值 + 12px 标签）。
        """
        page = self.new_page()
        page.route(
            "**/api/desktop/vnc/status",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body='{"success":true,"running":true}',
            ),
        )
        page.route(
            "**/api/desktop/novnc/access",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body='{"success":true,"url":"about:blank"}',
            ),
        )
        page_errors = []
        page.on("pageerror", lambda error: page_errors.append(error))
        try:
            self.goto_shell(page)
            page.wait_for_function("window.GmsWorkspace && typeof renderHostWorkspace === 'function'")
            page.evaluate(
                """() => {
                  state.elevated = true;
                  state.elevatedUntil = Date.now() + 60000;
                  applyClusterMode(false);
                  return true;
                }"""
            )
            measured = page.evaluate(
                """async () => {
                  // 知识库分段页签由页头对齐用例覆盖。
                  const pages = ['users', 'devices', 'reports', 'test-suites',
                                 'apk-analysis'];
                  const visible = (el) => {
                    const box = el.getBoundingClientRect();
                    return box.width > 0 && box.height > 0;
                  };
                  const measure = (el) => {
                    const box = el.getBoundingClientRect();
                    const style = getComputedStyle(el);
                    return {
                      tag: el.tagName.toLowerCase(),
                      h: box.height,
                      fs: style.fontSize,
                      x: box.x,
                      w: box.width,
                      bottom: box.bottom,
                      center: box.y + box.height / 2,
                      text: (el.textContent || '').trim().slice(0, 6),
                    };
                  };
                  const collected = {};
                  for (const name of pages) {
                    switchPage(name, null);
                    await new Promise((resolve) => setTimeout(resolve, 120));
                    const collect = (sel) => {
                      const els = Array.from(
                        document.querySelectorAll(sel)
                      ).filter(visible);
                      // 只取顶层控件：label 内嵌 select/checkbox 随父容器
                      // 算一个单元，避免嵌套控件被双计破坏间距断言。
                      const set = new Set(els);
                      const topLevel = els.filter((el) => {
                        for (
                          let p = el.parentElement; p; p = p.parentElement
                        ) {
                          if (set.has(p)) return false;
                        }
                        return true;
                      });
                      // 动作区右对齐，DOM 顺序 = 视觉从左到右；按 x 排序
                      // 保证相邻间距断言成立（flex-wrap 换行时仅比对行内）。
                      return topLevel.map(measure).sort((a, b) => a.x - b.x);
                    };
                    const pageEdge = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--ui-page-edge'));
                    if (name === 'devices') {
                      // 设备管理标题栏只保留公共视图页签。
                      collected[name] = [
                        {group: 'tabs-capsule', expectH: 24, expectBottom: pageEdge + 24,
                         boxes: collect('#page-devices #devices-view-tabs > button')},
                      ];
                    } else if (name === 'users') {
                      // users 页签胶囊：26px 分段按钮 + 边框 = 28px 外壳，
                      // 内部分段按钮与胶囊外沿相差 1px。
                      collected[name] = [
                        {group: 'tabs-capsule', expectH: 24, expectBottom: pageEdge + 24,
                         boxes: collect('#page-users .users-view-tabs :is(button)')},
                      ];
                    } else {
                      collected[name] = [
                        {group: 'actions', expectH: 24, expectBottom: pageEdge + 24,
                         boxes: collect(
                           `#page-${name} .page-header-actions :is(button, select, label)`
                         )},
                      ];
                    }
                  }
                  return {controls: collected};
                }"""
            )
            for name, groups in measured["controls"].items():
                if name == "test-suites":
                    # 单机范围内主机下拉被隐藏，集群范围单独验收。
                    continue
                self.assertTrue(groups, f"{name} 页右上角动作区没有任何可见控件")
                for group in groups:
                    boxes = group["boxes"]
                    self.assertTrue(
                        boxes,
                        f"{name} 页右上角 {group['group']} 组没有任何可见控件",
                    )
                    for box in boxes:
                        self.assertEqual(
                            box["fs"], "12px",
                            msg=f"{name} 页右上角控件「{box['text']}」字号 {box['fs']}",
                        )
                        expected_h = (
                            24 if box["tag"] == "label" else group["expectH"]
                        )
                        self.assertAlmostEqual(
                            box["h"], expected_h, delta=1,
                            msg=f"{name} 页右上角 {group['group']} 组"
                                f"「{box['text']}」高度 {box['h']}，应为 {expected_h}px",
                        )
                        self.assertAlmostEqual(
                            box["bottom"], group["expectBottom"], delta=1,
                            msg=f"{name} 页右上角 {group['group']} 组"
                                f"「{box['text']}」底边 {box['bottom']}，应为页内 {group['expectBottom']}px",
                        )
                    centers = [box["center"] for box in boxes]
                    self.assertAlmostEqual(
                        max(centers), min(centers), delta=1.5,
                        msg=f"{name} 页右上角 {group['group']} 组竖直中线不一致: {boxes}",
                    )
                    # 同组控件之间不留空隙；只有右端共享主机字段与其前面的
                    # 筛选项之间保留公共 8px 间距（不受前面控件增减影响）。
                    for left, right in itertools.pairwise(boxes):
                        allowed_gap = 8 if (
                            name == "apk-analysis" or right["text"].startswith("主机")
                        ) else 0
                        self.assertAlmostEqual(
                            left["x"] + left["w"] + allowed_gap,
                            right["x"], delta=1,
                            msg=f"{name} 页右上角 {group['group']} 组内"
                                f"「{left['text']}」与「{right['text']}」之间存在空隙",
                        )
            # notes 页：右上角动作区已清空（外部知识库入口移除，功能按钮
            # 全部在页内 pane），改为验收知识库自身核心功能控件仍可见且
            # 可操作：新建文档、全库搜索、上传入库、保存。
            page.evaluate("switchPage('notes', null)")
            page.wait_for_function(
                "() => !!document.querySelector('#page-notes #kb-search-input')"
            )
            for selector, _label in (
                ('#page-notes [data-click="kbNewDoc"]', "新文档"),
                ('#page-notes #kb-search-input', "全库搜索输入框"),
                ('#page-notes [data-click="kbOpenUpload"]', "上传文件入库"),
            ):
                locator = page.locator(selector)
                expect(locator).to_have_count(1)
                expect(locator).to_be_visible()
            # 全库搜索是原生搜索框（输入即检索），不再提供单独的搜索按钮。
            expect(page.locator('#page-notes #kb-search-input')).to_have_attribute('type', 'search')
            expect(page.locator('#page-notes [data-click="kbSearch"]')).to_have_count(0)
            # Save is intentionally hidden until a manual document enters edit mode.
            expect(page.locator('#page-notes [data-click="kbSaveDoc"]')).to_have_count(1)
            # desktop/terminal 单机状态条：先按项目约定初始化工作区，再等
            # scope 应用、状态条可见（workspace-ready 类在挂载完成后加上）。
            for name, init_fn in (
                ("desktop", "ensureDesktopInitialized"),
                ("terminal", "ensureTerminalWorkspaceInitialized"),
            ):
                page.evaluate(
                    f"""async () => {{
                      switchPage('{name}', null);
                      await {init_fn}();
                    }}"""
                )
                bar = page.locator(
                    "#page-desktop .host-workspace-single-bar" if name == "desktop"
                    else "#page-terminal .host-workspace-pane-header"
                ).first
                expect(bar).to_be_visible()
                boxes = bar.locator(".host-workspace-pane-status, .host-workspace-refresh-btn").evaluate_all(
                    """els => els.map(el => {
                        const rect = el.getBoundingClientRect();
                        return {tag: el.tagName.toLowerCase(), h: rect.height, fs: getComputedStyle(el).fontSize,
                                center: rect.y + rect.height / 2, text: el.textContent.trim().slice(0, 6)};
                    })"""
                )
                self.assertTrue(boxes, f"{name} 页单机状态条没有任何可见控件")
                for box in boxes:
                    if box["tag"] == "button":
                        self.assertAlmostEqual(
                            box["h"], 24, delta=1.5,
                            msg=f"{name} 页状态条按钮「{box['text']}」高度 {box['h']}",
                        )
                        self.assertEqual(
                            box["fs"], "12px",
                            msg=f"{name} 页状态条按钮「{box['text']}」字号 {box['fs']}，应为统一的 12px",
                        )
                    else:
                        self.assertEqual(
                            box["fs"], "12px",
                            msg=f"{name} 页状态条文本「{box['text']}」字号 {box['fs']}，应为 12px",
                        )
                centers = [box["center"] for box in boxes]
                self.assertAlmostEqual(
                    max(centers), min(centers), delta=1.5,
                    msg=f"{name} 页状态条控件竖直中线不一致: {boxes}",
                )

            # 统计卡模板：四页 page-stat 卡片外壳/数值/标签几何一致。
            # 逐页 Python 侧等待+测量（页面内 async 循环 + 固定 sleep 对
            # 各页异步渲染时序敏感）。
            stats = {}
            for name in ("users", "devices", "security-audit", "api-docs"):
                page.evaluate(f"switchPage('{name}', null)")
                page.wait_for_function(
                    f"""() => {{
                      const row = document.querySelector(
                        '#page-{name} .page-stat-row'
                      );
                      return !!row && row.getBoundingClientRect().height > 0;
                    }}"""
                )
                stats[name] = page.evaluate(
                    """(name) => {
                      const row = document.querySelector(
                        `#page-${name} .page-stat-row`
                      );
                      if (!row) return null;
                      return Array.from(
                        row.querySelectorAll(':scope > .page-stat-card')
                      ).filter((card) => card.getBoundingClientRect().width > 0)
                        .map((card) => {
                          const value = card.querySelector('.page-stat-value');
                          const label = card.querySelector('.page-stat-label');
                          return {
                            h: card.getBoundingClientRect().height,
                            vfs: value ? getComputedStyle(value).fontSize : null,
                            lfs: label ? getComputedStyle(label).fontSize : null,
                            html: card.outerHTML,
                          };
                        });
                    }""",
                    name,
                )
            card_heights = {}
            for name, cards in stats.items():
                self.assertTrue(cards, f"{name} 页未找到可见的 page-stat 统计卡")
                for index, card in enumerate(cards):
                    self.assertEqual(
                        card["vfs"], "24px",
                        msg=f"{name} 页统计卡#{index} 数值字号: {card.get('html', '')[:200]}",
                    )
                    self.assertEqual(card["lfs"], "12px", msg=f"{name} 页统计卡标签字号")
                heights = {card["h"] for card in cards}
                self.assertEqual(
                    len(heights), 1,
                    msg=f"{name} 页统计卡外壳高度不一致: {sorted(heights)}",
                )
                card_heights[name] = cards[0]["h"]
            # 跨页比较用容差：不同页统计卡由各自数据渲染，正常差异只在
            # 亚像素级（本地无头环境实测 devices 95.375 vs 其他 95，CI
            # 全部 95）；真实布局回归是整 px 级别，delta=1 仍能拦截。
            self.assertLessEqual(
                max(card_heights.values()) - min(card_heights.values()), 1,
                msg=f"四页统计卡高度不统一: {card_heights}",
            )

            # test-suites 主机下拉显隐由真实 workspace-context 决定（专项测试
            # test_test_suite_cluster_controls_wait_for_scope_before_becoming_
            # visible 覆盖可见性）；这里只验收统一几何规则本身生效。放在
            # 统计卡之后，避免 applyClusterMode(true) 的异步 scope 回调干扰
            # 上面的逐页测量。
            page.evaluate(
                """async () => {
                  applyClusterMode(true);
                  switchPage('test-suites', null);
                  await new Promise((resolve) => setTimeout(resolve, 150));
                  return true;
                }"""
            )
            suite_select = page.evaluate(
                """() => {
                  const el = document.querySelector(
                    '#page-test-suites .page-header-actions select'
                  );
                  if (!el) return null;
                  const style = getComputedStyle(el);
                  return {h: style.minHeight, fs: style.fontSize};
                }"""
            )
            self.assertIsNotNone(suite_select)
            self.assertEqual(suite_select["fs"], "12px")
            self.assertEqual(suite_select["h"], "24px")
        finally:
            page.close()
            self.assert_no_page_errors(page_errors)


    def test_background_knowledge_upload_success_releases_dock_without_stealing_focus(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('notes', null)")
            page.locator('#page-notes [data-click="kbOpenUpload"]').click()
            modal = page.locator("#kb-upload-modal")
            chip = page.locator('[data-modal-for="kb-upload-modal"]')
            # Exercise the actual upload and close handlers while the transport
            # waits for a deterministic fixture result. No production file upload.
            page.evaluate("""() => {
                window.__kbProgress = null;
                window.__kbUploadResolve = null;
                kbUploadWithProgress = (url, form, progress) => {
                    window.__kbProgress = progress;
                    return new Promise(resolve => window.__kbUploadResolve = resolve);
                };
                kbRefreshAll = async () => {};
                window.__kbUploadDone = kbHandleFileSelect({
                    files: [new File(['fixture'], 'background.txt', {type:'text/plain'})]
                });
                window.__kbProgress({phase:'converting', percent:50, completed:1, total:2}, 2);
            }""")
            modal.locator(".modal-window-minimize").click()
            expect(chip).to_be_visible()
            expect(chip.get_by_role("button", name="关闭", exact=True)).to_be_disabled()
            page.evaluate("""() => {
                const field = document.createElement('input');
                field.id = 'background-focus-fixture';
                document.body.append(field);
                field.focus();
                window.__kbProgress({phase:'saving', percent:90}, 3);
            }""")
            expect(chip.locator(".modal-minimized-title")).to_contain_text("保存及索引")
            page.evaluate("""async () => {
                window.__kbUploadResolve({doc_id:'fixture-doc', import_status:'created'});
                await window.__kbUploadDone;
            }""")
            expect(chip).to_be_hidden()
            expect(modal).to_be_hidden()
            expect(page.locator("#background-focus-fixture")).to_be_focused()
            self.assertFalse(page.evaluate("kbState.uploadBusy"))
            self.assertEqual(page.evaluate("ModalLifecycle.minimizedIds()"), [])
        finally:
            page.close()
