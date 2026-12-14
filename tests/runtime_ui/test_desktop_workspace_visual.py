"""Rendered desktop-pane skin regression without contacting VNC or a remote host."""

from features.system.host.desktop import novnc_asset_override
from tests.runtime_ui.harness import RuntimeUiHarness


class DesktopWorkspaceVisualTests(RuntimeUiHarness):
    def test_embedded_novnc_leave_guard_is_scoped_and_dispose_is_idempotent(self):
        page = self.new_page()
        try:
            # Exercise the actual injected asset bridge with upstream UI's
            # beforeunload contract, without starting a remote VNC server.
            asset = novnc_asset_override("app/ui.js", b"""
const UI = {
    connected: true, rfb: {}, inhibitReconnect: false, reconnectCallback: null,
    handleBeforeUnload(event) { event.preventDefault(); },
    updateBeforeUnload() {
        window.removeEventListener('beforeunload', UI.handleBeforeUnload);
        if (UI.connected) window.addEventListener('beforeunload', UI.handleBeforeUnload);
    },
    disconnect() { window.disconnections++; UI.connected = false; }
};
window.disconnections = 0;
window.hasLeaveGuard = () => {
    const event = new Event('beforeunload', {cancelable: true});
    window.dispatchEvent(event);
    return event.defaultPrevented;
};
window.installLeaveGuard = () => UI.updateBeforeUnload();
window.reconnectInhibited = () => UI.inhibitReconnect;
""").decode("utf-8")
            url = self.base_url + "/novnc-lifecycle-fixture"
            html = "<!doctype html><script>" + asset + "\nwindow.installLeaveGuard();</script>"
            page.route(url, lambda route: route.fulfill(content_type="text/html", body=html))
            page.goto(url)
            self.assertTrue(page.evaluate("hasLeaveGuard()"))
            self.assertTrue(page.evaluate("typeof window.__gmsDisposeNovnc === 'undefined'"))
            page.evaluate("""url => {
                const frame = document.createElement('iframe');
                frame.src = url;
                document.body.append(frame);
            }""", url)
            frame = page.frame_locator("iframe")
            frame.locator("body").wait_for(state="attached")
            page.wait_for_function("typeof document.querySelector('iframe').contentWindow.__gmsDisposeNovnc === 'function'")
            result = page.evaluate("""() => {
                const child = document.querySelector('iframe').contentWindow;
                child.installLeaveGuard();
                const before = child.hasLeaveGuard();
                child.__gmsDisposeNovnc();
                child.__gmsDisposeNovnc();
                return {before, after: child.hasLeaveGuard(), disconnections: child.disconnections,
                        reconnectInhibited: child.reconnectInhibited(), parentGuard: hasLeaveGuard()};
            }""")
            self.assertEqual(result, {"before": False, "after": False, "disconnections": 1,
                                      "reconnectInhibited": True, "parentGuard": True})
        finally:
            page.close()

    def test_layout_switch_reuses_connected_and_pending_desktops(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            fixture = self.base_url + "/novnc-connected-fixture"
            page.route(fixture, lambda route: route.fulfill(content_type="text/html", body="""
                <!doctype html><script>
                parent.postMessage({type:'gms-novnc-state',state:'connected'}, location.origin);
                </script>
            """))
            page.evaluate("""fixture => {
                currentPage = 'reports';
                disposeAllHostWorkspaceInstances();
                document.getElementById('host-workspace-grid').replaceChildren();
                desktopHosts = ['a', 'b', 'c', 'd'].map(id => ({
                    id, worker_id: id, name: id
                }));
                currentHost = desktopHosts[0];
                hostWorkspaceClusterEnabled = true;
                hostWorkspace.layout = 'single';
                hostWorkspace.maximized = null;
                hostWorkspace.panes = [{type: 'desktop', hostId: 'a'}];
                hostWorkspace.renderedSignature = null;
                window.desktopGrants = [];
                window.desktopDisposals = [];
                window.pendingDesktopGrants = {};
                ensureTerminalElevation = async () => true;
                resolveWorkspaceVncUrl = host => {
                    desktopGrants.push(host.id);
                    if (host.id === 'b') return new Promise(resolve => {
                        pendingDesktopGrants.b = resolve;
                    });
                    return Promise.resolve(fixture);
                };
                currentPage = 'desktop';
                renderHostWorkspace();
            }""", fixture)
            page.wait_for_function("hostWorkspace.instances.get(0)?.frame?.contentWindow && "
                                   "document.getElementById('host-workspace-status-0').classList.contains('is-connected')")
            page.evaluate("""() => {
                window.originalDesktop = hostWorkspace.instances.get(0).frame;
                window.originalDesktopWindow = originalDesktop.contentWindow;
                originalDesktopWindow.__gmsDisposeNovnc = () => desktopDisposals.push('a');
                originalDesktopWindow.sessionMarker = 'a';
                setHostWorkspaceLayout('horizontal');
            }""")
            page.wait_for_function("typeof pendingDesktopGrants.b === 'function'")
            page.evaluate("""fixture => {
                setHostWorkspaceLayout('vertical');
                maximizeHostWorkspacePane(0);
                maximizeHostWorkspacePane(0);
                setHostWorkspaceLayout('quad');
                pendingDesktopGrants.b(fixture);
            }""", fixture)
            page.wait_for_function("hostWorkspace.instances.size === 4 && "
                                   "document.querySelectorAll('#host-workspace-grid .is-connected').length === 4")
            self.assertTrue(page.evaluate("""() =>
                hostWorkspace.instances.get(0).frame === originalDesktop
                && originalDesktop.contentWindow === originalDesktopWindow
                && originalDesktopWindow.sessionMarker === 'a'
            """))
            self.assertEqual(page.evaluate("desktopGrants.slice().sort()"), ['a', 'b', 'c', 'd'])
            page.evaluate("""() => {
                for (const index of [1, 2, 3]) {
                    const instance = hostWorkspace.instances.get(index);
                    instance.frame.contentWindow.__gmsDisposeNovnc = () => desktopDisposals.push(instance.hostId);
                }
                setHostWorkspaceLayout('single');
            }""")
            self.assertEqual(page.evaluate("desktopDisposals.slice().sort()"), ['b', 'c', 'd'])
            self.assertEqual(page.evaluate("hostWorkspace.instances.size"), 1)
            self.assertTrue(page.evaluate("hostWorkspace.instances.get(0).frame === originalDesktop"))
            page.evaluate("closeHostWorkspacePane(0)")
            self.assertEqual(page.evaluate("hostWorkspace.instances.size"), 0)
            self.assertEqual(page.evaluate("desktopDisposals.slice().sort()"), ['a', 'b', 'c', 'd'])
            self.assertEqual(page.evaluate("hostWorkspace.panes[0].type"), 'empty')
        finally:
            page.close()

    def test_desktop_transport_failure_reissues_grant_without_shell_reload(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            fixture = self.base_url + "/novnc-recovery-fixture"
            available = [False]
            auth_probes = []

            def auth_status(route):
                auth_probes.append(available[0])
                if not available[0]:
                    route.abort("connectionrefused")
                else:
                    route.fulfill(json={"authenticated": True, "elevated": True})

            page.route("**/api/auth/status", auth_status)
            page.route(fixture + "*", lambda route: route.fulfill(content_type="text/html", body="""
                <!doctype html><script>
                window.report = state => parent.postMessage({type:'gms-novnc-state',state}, location.origin);
                </script>
            """))
            page.evaluate("""fixture => {
                currentPage = 'reports';
                disposeAllHostWorkspaceInstances();
                document.getElementById('host-workspace-grid').replaceChildren();
                desktopHosts = [{id:'a', worker_id:'a', name:'a'}];
                currentHost = desktopHosts[0];
                hostWorkspaceClusterEnabled = true;
                hostWorkspace.layout = 'single';
                hostWorkspace.maximized = null;
                hostWorkspace.panes = [{type:'desktop', hostId:'a'}];
                window.grants = 0;
                ensureTerminalElevation = async () => true;
                resolveWorkspaceVncUrl = async () => fixture + '?grant=' + (++grants);
                currentPage = 'desktop';
                renderHostWorkspace();
            }""", fixture)
            page.wait_for_function("typeof hostWorkspace.instances.get(0)?.frame.contentWindow.report === 'function'")
            self.assertFalse(page.evaluate("document.getElementById('host-workspace-status-0').classList.contains('is-connected')"))
            page.evaluate("hostWorkspace.instances.get(0).frame.contentWindow.report('connected')")
            page.wait_for_function("document.getElementById('host-workspace-status-0').classList.contains('is-connected')")
            page.evaluate("""() => {
                window.oldFrame = hostWorkspace.instances.get(0).frame;
                oldFrame.contentWindow.report('disconnected');
            }""")
            page.wait_for_function("!GmsService.available()")
            self.assertTrue(auth_probes)
            self.assertEqual(page.evaluate("grants"), 1)
            self.assertFalse(page.evaluate("document.getElementById('host-workspace-status-0').classList.contains('is-connected')"))
            available[0] = True
            page.wait_for_function("grants === 2 && hostWorkspace.instances.get(0)?.frame !== oldFrame && typeof hostWorkspace.instances.get(0)?.frame.contentWindow.report === 'function'")
            page.evaluate("hostWorkspace.instances.get(0).frame.contentWindow.report('connected')")
            page.wait_for_function("document.getElementById('host-workspace-status-0').classList.contains('is-connected')")
            self.assertEqual(page.evaluate("grants"), 2)
            page.evaluate("""() => {
                hostWorkspace.instances.get(0).frame.contentWindow.report('disconnected');
            }""")
            page.wait_for_function("hostWorkspace.recoveries?.has(0)")
            page.evaluate("closeHostWorkspacePane(0)")
            page.evaluate("GmsHostWorkspace.syncRecovery(true)")
            self.assertFalse(page.evaluate("hostWorkspace.recoveries?.has(0)"))
            self.assertEqual(page.evaluate("grants"), 2)
        finally:
            page.close()

    def test_controller_outage_gates_reads_pollers_and_reconnects_without_replay(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            available = [False]
            auth_probes = []
            requests = []

            def auth_status(route):
                auth_probes.append(available[0])
                if available[0]:
                    route.fulfill(json={"authenticated": True, "elevated": True})
                else:
                    route.abort("connectionrefused")

            def business(route):
                requests.append(route.request.method)
                if available[0]:
                    route.fulfill(status=503, json={"detail": "Worker unavailable"})
                else:
                    route.abort("connectionrefused")

            page.route("**/api/auth/status", auth_status)
            page.route("**/api/service-availability-fixture", business)
            page.evaluate("""async () => {
                try { await GmsApi.requestRaw('/api/service-availability-fixture'); } catch (_) {}
            }""")
            page.wait_for_function("!GmsService.available()")
            page.evaluate("""async () => {
                window.fixtureTicks = 0;
                window.fixtureReconnects = 0;
                window.fixturePollers = Array.from({length:4}, () =>
                    gmsStartPolling(() => { fixtureTicks++; }, {interval: 20, immediate: true}));
                window.fixtureSocketRetry = gmsScheduleSocketReconnect(() => fixtureReconnects++, 0);
                for (const method of ['GET', 'GET', 'POST']) {
                    try { await GmsApi.requestRaw('/api/service-availability-fixture', {method}); }
                    catch (error) { if (error.name !== 'GmsServiceUnavailable') throw error; }
                }
                fixturePollers.forEach(poller => poller.wake());
                document.dispatchEvent(new Event('visibilitychange'));
            }""")
            page.wait_for_function("GmsService.state() === 'unavailable'")
            self.assertEqual(requests, ["GET"])
            self.assertEqual(page.evaluate("[fixtureTicks, fixtureReconnects]"), [0, 0])
            available[0] = True
            page.wait_for_function("GmsService.available() && fixtureTicks >= 4 && fixtureReconnects === 1")
            page.evaluate("fixturePollers.forEach(poller => poller.stop())")
            self.assertEqual(requests, ["GET"])
            self.assertTrue(auth_probes)
            before = len(auth_probes)
            page.evaluate("""async () => {
                await Promise.all(Array.from({length:4}, () => GmsService.authStatus()));
            }""")
            self.assertEqual(len(auth_probes) - before, 1)
            self.assertEqual(page.evaluate("""async () =>
                (await GmsApi.requestRaw('/api/service-availability-fixture')).status
            """), 503)
            self.assertTrue(page.evaluate("GmsService.available()"))
            self.assertEqual(requests, ["GET", "GET"])
        finally:
            page.close()

    def test_suspect_gates_concurrent_background_reads_and_reuses_probe(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.wait_for_function("GmsService.available() && state.websocket?.readyState === WebSocket.OPEN")
            probes = []
            reads = []
            page.route("**/api/auth/status", lambda route: (
                probes.append(route.request.url),
                route.fulfill(json={"authenticated": True, "elevated": True})
            ))
            page.route("**/api/suspect-fixture", lambda route: (
                reads.append(route.request.url),
                route.abort("connectionrefused")
            ))
            page.evaluate("""() => {
                window.suspectTransitions = [];
                GmsService.subscribe(phase => suspectTransitions.push(phase), GmsDocumentAbort.signal);
                GmsService.suspect();
                GmsService.suspect();
                window.gatedReads = Promise.allSettled(Array.from({length:4}, () =>
                    GmsApi.requestRaw('/api/suspect-fixture', {background:true})));
            }""")
            result = page.evaluate("async () => (await gatedReads).map(item => item.reason?.name)")
            self.assertEqual(result, ["GmsServiceUnavailable"] * 4)
            page.wait_for_function("GmsService.available()")
            self.assertEqual(page.evaluate("suspectTransitions"), ["suspect", "probing", "online"])
            self.assertEqual(len(probes), 1)
            self.assertEqual(reads, [])
            # A failed request to one URL is shared by all four callers.
            reasons = page.evaluate("""async () =>
                (await Promise.allSettled(Array.from({length:4}, () =>
                    GmsApi.requestRaw('/api/suspect-fixture', {background:true}))))
                    .map(item => item.reason?.name)
            """)
            self.assertEqual(len(reads), 1)
            self.assertEqual(reasons, ['TypeError'] * 4)
            page.wait_for_function("GmsService.available()")
            successes = []
            page.route("**/api/shared-read", lambda route: (
                successes.append(route.request.url),
                route.fulfill(json={"value": 42})
            ))
            values = page.evaluate("""async () => await Promise.all(Array.from({length:4}, async () =>
                (await GmsApi.requestRaw('/api/shared-read', {background:true})).json()
            ))""")
            self.assertEqual(values, [{"value": 42}] * 4)
            self.assertEqual(len(successes), 1)
        finally:
            page.close()

    def test_real_controller_restart_preserves_document_and_pauses_business_requests(self):
        page = self.new_page()
        cls = type(self)
        stopped = False
        try:
            self.goto_shell(page)
            page.wait_for_function("GmsService.available() && state.websocket?.readyState === WebSocket.OPEN")
            page.evaluate("""() => {
                window.restartMarker = 'same-document';
                window.restartTransitions = [];
                GmsService.subscribe(phase => restartTransitions.push(phase), GmsDocumentAbort.signal);
            }""")
            requests = []
            page.on("request", lambda req: requests.append(req.url.split("?", 1)[0])
                    if "/api/" in req.url else None)
            # Stop only the isolated harness process, never a deployment or
            # a user's running Controller. Keep data directory and cookie.
            stopped = True
            cls.stop_server(abrupt=True)
            page.wait_for_function("!GmsService.available()", timeout=15000)
            requests.clear()
            page.wait_for_timeout(2500)
            self.assertTrue(any(url.endswith("/api/auth/status") for url in requests), requests)
            self.assertFalse([url for url in requests if url.endswith(
                ("/api/test/status", "/api/users/current"))], requests)
            cls.start_server()
            stopped = False
            page.wait_for_function("GmsService.available() && state.websocket?.readyState === WebSocket.OPEN",
                                   timeout=30000)
            self.assertEqual(page.evaluate("window.restartMarker"), "same-document")
            self.assertIn("unavailable", page.evaluate("restartTransitions"))
            self.assertEqual(page.evaluate("restartTransitions.filter(p => p === 'online').length"), 1)
        finally:
            if stopped:
                cls.start_server()
            page.close()

    def test_internal_toolbar_and_lazy_panes_in_all_four_layouts(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.wait_for_function(
                "typeof renderHostWorkspace === 'function' "
                "&& typeof hostWorkspaceEmptyView === 'function'"
            )
            result = page.evaluate(
                """() => {
                    const previousPage = currentPage;
                    currentPage = 'reports'; // never mount noVNC, only inspect shell DOM
                    const previousSurface = document.querySelector('.page-content.active');
                    const desktopSurface = document.getElementById('page-desktop');
                    previousSurface?.classList.remove('active');
                    desktopSurface.classList.add('active');
                    desktopHosts = [
                        {id:'default', worker_id:'ats-worker-controller', name:'ats-worker-controller',
                         connection:'hcq@127.0.0.1'},
                        {id:'cluster:a', worker_id:'a', name:'ats-worker-118',
                         connection:'hcq@192.0.2.10'},
                        {id:'cluster:b', worker_id:'b', name:'ats-worker-244',
                         connection:'hcq@192.0.2.11'},
                    ];
                    currentHost = desktopHosts[0];
                    hostWorkspaceClusterEnabled = true;
                    hostWorkspace.instances.clear();
                    hostWorkspace.layout = 'quad';
                    hostWorkspace.maximized = null;
                    hostWorkspace.panes = [
                        {type:'desktop', hostId:'default'},
                        {type:'desktop', hostId:'cluster:a'},
                        {type:'desktop', hostId:'cluster:b'},
                        {type:'empty', hostId:''},
                    ];
                    hostWorkspace.renderedSignature = null;
                    document.body.classList.remove('workspace-scope-single', 'workspace-scope-pending');
                    document.body.classList.add('workspace-scope-cluster');
                    renderHostWorkspace();
                    const grid = document.getElementById('host-workspace-grid');
                    const panelHeaders = [...grid.querySelectorAll('.host-workspace-pane-header')];
                    const quad = {
                        count: panelHeaders.length,
                        toolbarRows: panelHeaders.every(header => header.querySelector(
                            '.host-desktop-pane-actions .host-workspace-refresh-btn')),
                        selectCount: grid.querySelectorAll('select[aria-label="主机"]').length,
                        pendingButtons: grid.querySelectorAll(
                            '.host-desktop-placeholder-on_demand [data-click="refreshHostWorkspacePane"]'
                        ).length,
                        emptyButtons: grid.querySelectorAll(
                            '.host-desktop-placeholder-closed [data-click="reopenHostWorkspacePane"]'
                        ).length,
                        connectingPlaceholders: grid.querySelectorAll(
                            '.host-desktop-placeholder-connecting'
                        ).length,
                        metaCount: grid.querySelectorAll('.host-desktop-meta').length,
                        numberedLabels: grid.querySelectorAll('.host-desktop-pane-number').length,
                        emojiIcons: [...grid.querySelectorAll('.host-desktop-screen-label')]
                            .map(node => node.textContent.trim()),
                        typeLabels: [...grid.querySelectorAll('.host-desktop-type-label')]
                            .map(node => node.textContent.trim()),
                        headerHeight: panelHeaders[0].getBoundingClientRect().height,
                            labelGeometry: (() => {
                                const label = grid.querySelector('.host-pane-label');
                                const icon = getComputedStyle(label.querySelector('.host-pane-label-icon'));
                                const css = getComputedStyle(label);
                                return {width: icon.width, height: icon.height, glyph: icon.fontSize,
                                    label: css.fontSize, weight: css.fontWeight, gap: css.columnGap};
                            })(),
                        outerInset: getComputedStyle(grid).padding,
                    };
                    setHostWorkspaceStatus(0, '桌面已连接', true);
                    const badge = grid.querySelector('#host-workspace-status-0');
                    const status = {text: badge.textContent, connected: badge.classList.contains('is-connected')};
                    hostWorkspace.layout = 'horizontal';
                    hostWorkspace.renderedSignature = null;
                    renderHostWorkspace();
                    const horizontal = {
                        count: grid.querySelectorAll('.host-workspace-pane').length,
                        metaCount: grid.querySelectorAll('.host-desktop-meta').length,
                        outerInset: getComputedStyle(grid).padding,
                    };
                    hostWorkspace.layout = 'vertical';
                    hostWorkspace.renderedSignature = null;
                    renderHostWorkspace();
                    const vertical = {
                        count: grid.querySelectorAll('.host-workspace-pane').length,
                        metaCount: grid.querySelectorAll('.host-desktop-meta').length,
                        outerInset: getComputedStyle(grid).padding,
                    };
                    document.body.classList.remove('workspace-scope-cluster');
                    document.body.classList.add('workspace-scope-single');
                    hostWorkspaceClusterEnabled = false;
                    hostWorkspace.layout = 'single';
                    hostWorkspace.panes = [{type: 'desktop', hostId: 'default'}];
                    hostWorkspace.renderedSignature = null;
                    renderHostWorkspace();
                    const single = {
                        count: grid.querySelectorAll('.host-workspace-pane').length,
                        header: getComputedStyle(grid.querySelector(
                            '.host-workspace-pane-header')).display,
                        hostName: grid.querySelector('.host-desktop-single-name').textContent,
                        hostNameDisplay: getComputedStyle(grid.querySelector(
                            '.host-desktop-single-name')).display,
                        selectDisplay: getComputedStyle(grid.querySelector(
                            'select[aria-label="主机"]')).display,
                        bodyHasFrame: !!grid.querySelector('iframe'),
                        metaCount: grid.querySelectorAll('.host-desktop-meta').length,
                        emojiIcon: grid.querySelector('.host-desktop-screen-label').textContent.trim(),
                        typeLabel: grid.querySelector('.host-desktop-type-label').textContent.trim(),
                    };
                    const html = hostWorkspaceEmptyView(0, 'error', '<unsafe>');
                    desktopSurface.classList.remove('active');
                    previousSurface?.classList.add('active');
                    currentPage = previousPage;
                    return {quad, status, horizontal, vertical, single,
                        escapedError: html.includes('&lt;unsafe&gt;') &&
                            !html.includes('<unsafe>')};
                }"""
            )
            self.assertEqual(result["quad"]["count"], 4)
            self.assertTrue(result["quad"]["toolbarRows"])
            self.assertEqual(result["quad"]["selectCount"], 4)
            self.assertEqual(result["quad"]["pendingButtons"], 0)
            # Multiple distinct hosts connect automatically in the visible
            # desktop page rather than requiring extra per-pane clicks.
            self.assertEqual(result["quad"]["connectingPlaceholders"], 3)
            self.assertEqual(result["quad"]["emptyButtons"], 1)
            self.assertEqual(result["quad"]["metaCount"], 0)
            self.assertEqual(result["quad"]["numberedLabels"], 0)
            self.assertEqual(result["quad"]["emojiIcons"], ["🖥️"] * 4)
            self.assertEqual(result["quad"]["typeLabels"], ["桌面"] * 4)
            self.assertEqual(result["quad"]["headerHeight"], 36)
            self.assertEqual(result["quad"]["labelGeometry"], {
                "width": "22px", "height": "22px", "glyph": "17px",
                "label": "12px", "weight": "500", "gap": "6px",
            })
            self.assertEqual(result["quad"]["outerInset"], "0px")
            self.assertEqual(result["status"], {"text": "桌面已连接", "connected": True})
            self.assertEqual(result["horizontal"]["count"], 2)
            self.assertEqual(result["horizontal"]["metaCount"], 0)
            self.assertEqual(result["horizontal"]["outerInset"], "0px")
            self.assertEqual(result["vertical"]["count"], 2)
            self.assertEqual(result["vertical"]["metaCount"], 0)
            self.assertEqual(result["vertical"]["outerInset"], "0px")
            self.assertEqual(result["single"]["count"], 1)
            self.assertEqual(result["single"]["header"], "flex")
            self.assertEqual(result["single"]["hostName"], "ats-worker-controller")
            self.assertEqual(result["single"]["hostNameDisplay"], "block")
            self.assertEqual(result["single"]["selectDisplay"], "none")
            self.assertFalse(result["single"]["bodyHasFrame"])
            self.assertEqual(result["single"]["metaCount"], 0)
            self.assertEqual(result["single"]["emojiIcon"], "🖥️")
            self.assertEqual(result["single"]["typeLabel"], "桌面")
            self.assertTrue(result["escapedError"])
        finally:
            page.close()
