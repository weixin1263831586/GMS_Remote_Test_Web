"""Host Terminal compact-pane regression using the real browser CSS.

Only renders DOM with stubbed terminal mounts: no SSH, ADB, WebSocket, or
production host session is opened by these geometry checks.
"""

import json

from tests.runtime_ui.harness import RuntimeUiHarness


class TerminalWorkspaceVisualTests(RuntimeUiHarness):
    def test_real_xterm_and_websocket_stay_alive_across_layout_changes(self):
        page = self.new_page()
        try:
            sockets, connects = {}, []

            def terminal_socket(ws):
                def on_message(raw):
                    if not isinstance(raw, str):
                        return
                    message = json.loads(raw)
                    if message.get("type") == "terminal_connect":
                        worker = message["worker_id"]
                        connects.append(worker)
                        sockets[worker] = ws
                        ws.send(json.dumps({"type": "terminal_connected"}))
                        ws.send(json.dumps({"type": "terminal_data", "data": "tester@host:~$ "}))
                ws.on_message(on_message)

            # Real browser WebSocket and xterm with a deterministic protocol peer.
            # No production SSH process or device is contacted.
            page.route_web_socket("**/api/system/websocket/terminal_workspace_*", terminal_socket)
            self.goto_shell(page)
            page.evaluate("""() => {
                currentPage = 'reports';
                disposeTerminalWorkspace();
                document.getElementById('terminal-workspace-grid').replaceChildren();
                desktopHosts = ['a', 'b', 'c', 'd'].map(id => ({
                    id, worker_id: id, name: id, connection: 'tester@host'
                }));
                currentHost = desktopHosts[0];
                hostWorkspaceClusterEnabled = true;
                terminalWorkspace.layout = 'single';
                terminalWorkspace.maximized = null;
                terminalWorkspace.panes = [{hostId: 'a'}];
                ensureTerminalElevation = async () => true;
                document.querySelectorAll('.page-content').forEach(node =>
                    node.classList.toggle('active', node.id === 'page-terminal'));
                currentPage = 'terminal';
                renderTerminalWorkspace();
            }""")
            page.wait_for_function("terminalWorkspace.instances.get(0)?.shellReady === true")
            page.evaluate("""() => {
                const instance = terminalWorkspace.instances.get(0);
                window.firstTerminal = instance.terminal;
                window.firstSocket = instance.socket;
                setTerminalWorkspaceLayout('horizontal');
                refreshTerminalWorkspacePane(1);
            }""")
            page.wait_for_function("terminalWorkspace.instances.get(1)?.shellReady === true")
            page.evaluate("""() => {
                window.secondSocket = terminalWorkspace.instances.get(1).socket;
                setTerminalWorkspaceLayout('vertical');
                maximizeTerminalWorkspacePane(1);
                maximizeTerminalWorkspacePane(1);
                setTerminalWorkspaceLayout('quad');
            }""")
            sockets["a"].send(json.dumps({"type": "terminal_data", "data": "\r\nLAYOUT_KEEPALIVE\r\n"}))
            page.wait_for_function("""() => {
                const buffer = firstTerminal.buffer.active;
                return Array.from({length: buffer.length}, (_, i) => buffer.getLine(i)?.translateToString())
                    .some(line => line?.includes('LAYOUT_KEEPALIVE'));
            }""")
            self.assertTrue(page.evaluate("""() =>
                terminalWorkspace.instances.get(0).terminal === firstTerminal
                && terminalWorkspace.instances.get(0).socket === firstSocket
                && terminalWorkspace.instances.get(1).socket === secondSocket
                && firstSocket.readyState === WebSocket.OPEN
                && secondSocket.readyState === WebSocket.OPEN
            """))
            self.assertEqual(connects, ["a", "b"])
            page.evaluate("setTerminalWorkspaceLayout('single')")
            page.wait_for_function("secondSocket.readyState === WebSocket.CLOSED")
            self.assertTrue(page.evaluate("firstSocket.readyState === WebSocket.OPEN"))
            self.assertEqual(connects, ["a", "b"])
            page.route("**/api/auth/status", lambda route: route.fulfill(
                json={"authenticated": True, "elevated": True}))
            sockets["a"].close(code=1012, reason="service restart")
            page.wait_for_function("terminalWorkspace.instances.get(0)?.socket !== firstSocket && terminalWorkspace.instances.get(0)?.shellReady === true")
            self.assertEqual(connects, ["a", "b", "a"])
            self.assertTrue(page.evaluate("terminalWorkspace.instances.get(0).socket.readyState === WebSocket.OPEN"))
            page.evaluate("""() => {
                window.recoveredSocket = terminalWorkspace.instances.get(0).socket;
                closeTerminalWorkspacePane(0);
                setTerminalWorkspaceLayout('horizontal');
                setTerminalWorkspaceLayout('single');
            }""")
            page.wait_for_function("recoveredSocket.readyState === WebSocket.CLOSED")
            self.assertTrue(page.evaluate("""() =>
                !terminalWorkspace.instances.has(0) && !terminalWorkspace.mountingPanes.has(0)
                && !terminalWorkspace.recoveries?.has(0)
                && document.getElementById('terminal-workspace-status-0').textContent === '未打开'
            """))
            self.assertEqual(connects, ["a", "b", "a"])
            page.evaluate("refreshTerminalWorkspacePane(0)")
            page.wait_for_function("terminalWorkspace.instances.get(0)?.shellReady === true")
            self.assertEqual(connects, ["a", "b", "a", "a"])
            self.assertEqual(page.locator("#terminal-workspace-status-0").inner_text(), "终端已连接")
        finally:
            page.close()

    def test_layout_changes_keep_terminal_instances_and_pending_mounts(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""() => {
                const previousPage = currentPage;
                currentPage = 'reports';
                disposeTerminalWorkspace();
                document.getElementById('terminal-workspace-grid').replaceChildren();
                desktopHosts = ['a', 'b', 'c', 'd'].map(id => ({id, worker_id: id, name: id}));
                currentHost = desktopHosts[0];
                hostWorkspaceClusterEnabled = true;
                terminalWorkspace.layout = 'single';
                terminalWorkspace.maximized = null;
                terminalWorkspace.panes = [{hostId: 'a'}];
                const mounted = [], released = [];
                mountTerminalWorkspacePane = (index, pane) => {
                    mounted.push([index, pane.hostId]);
                    const body = document.getElementById('terminal-workspace-body-' + index);
                    const element = document.createElement('div');
                    element.textContent = 'running shell ' + pane.hostId;
                    body.replaceChildren(element);
                    terminalWorkspace.instances.set(index, {
                        hostId: pane.hostId, terminal: {element, dispose() {}},
                        scope: {dispose() { released.push(pane.hostId); }},
                        socket: {readyState: 1}, disposed: false
                    });
                    terminalWorkspaceStatus(index, 'connected', true);
                };
                currentPage = 'terminal';
                renderTerminalWorkspace();
                const original = terminalWorkspace.instances.get(0);
                const originalElement = original.terminal.element;
                const originalSocket = original.socket;
                setTerminalWorkspaceLayout('horizontal');
                refreshTerminalWorkspacePane(1);
                const second = terminalWorkspace.instances.get(1);
                setTerminalWorkspaceLayout('vertical');
                maximizeTerminalWorkspacePane(1);
                maximizeTerminalWorkspacePane(1);
                setTerminalWorkspaceLayout('quad');
                const preserved = terminalWorkspace.instances.get(0) === original
                    && original.terminal.element === originalElement && originalElement.isConnected
                    && original.socket === originalSocket && terminalWorkspace.instances.get(1) === second;
                const beforeShrink = released.slice();
                setTerminalWorkspaceLayout('single');
                const afterShrink = released.slice();
                const retained = terminalWorkspace.instances.get(0) === original;
                terminalWorkspace.panes[0] = {hostId: 'a', mode: 'adb', workerId: 'a', serialNo: 'SN-1'};
                renderTerminalWorkspace();
                const adb = terminalWorkspace.instances.get(0);
                setTerminalWorkspaceLayout('horizontal');
                maximizeTerminalWorkspacePane(0);
                const adbRetained = terminalWorkspace.instances.get(0) === adb;
                terminalWorkspace.mountingPanes.set(1, {generation: terminalWorkspace.generation});
                const pending = terminalWorkspace.mountingPanes.get(1);
                setTerminalWorkspaceLayout('vertical');
                const pendingRetained = terminalWorkspace.mountingPanes.get(1) === pending;
                setTerminalWorkspaceLayout('single');
                const pendingCancelled = !terminalWorkspace.mountingPanes.has(1);
                currentPage = previousPage;
                return {preserved, beforeShrink, afterShrink, retained, adbRetained,
                        pendingRetained, pendingCancelled, mounted};
            }""")
            self.assertTrue(result["preserved"])
            self.assertEqual(result["beforeShrink"], [])
            self.assertEqual(result["afterShrink"], ["b"])
            self.assertTrue(result["retained"])
            self.assertTrue(result["adbRetained"])
            self.assertTrue(result["pendingRetained"])
            self.assertTrue(result["pendingCancelled"])
            self.assertEqual(result["mounted"], [[0, "a"], [1, "b"], [0, "a"]])
        finally:
            page.close()

    def test_terminal_panes_match_desktop_toolbar_and_frame_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.wait_for_function(
                "typeof renderTerminalWorkspace === 'function' "
                "&& typeof hostTerminalEmptyView === 'function'"
            )
            result = page.evaluate(
                """() => {
                    const previousPage = currentPage;
                    const previousMount = mountTerminalWorkspacePane;
                    const previousHosts = desktopHosts;
                    const previousCluster = hostWorkspaceClusterEnabled;
                    const grid = document.getElementById('terminal-workspace-grid');
                    // Do not create xterm, WebSockets, or any real terminal session.
                    mountTerminalWorkspacePane = () => {};
                    currentPage = 'reports';
                    desktopHosts = [
                        {id:'default', name:'ats-worker-controller', offline:false},
                        {id:'worker-a', name:'ats-worker-118', offline:false},
                        {id:'worker-b', name:'ats-worker-244', offline:false},
                    ];
                    hostWorkspaceClusterEnabled = true;
                    terminalWorkspace.instances.clear();
                    terminalWorkspace.mountingPanes.clear();
                    terminalWorkspace.maximized = null;
                    terminalWorkspace.layout = 'quad';
                    terminalWorkspace.panes = [
                        {hostId:'default'}, {hostId:'worker-a'},
                        {hostId:'worker-b'}, {hostId:''},
                    ];
                    terminalWorkspace.renderedSignature = null;
                    document.body.classList.remove('workspace-scope-single', 'workspace-scope-pending');
                    document.body.classList.add('workspace-scope-cluster');
                    const previousActive = [...document.querySelectorAll('.page-content')]
                        .map(node => node.classList.contains('active'));
                    document.querySelectorAll('.page-content').forEach(node =>
                        node.classList.toggle('active', node.id === 'page-terminal'));
                    try {
                        renderTerminalWorkspace();
                        const panes = [...grid.querySelectorAll('.host-workspace-pane')];
                        const header = panes[0].querySelector('.host-workspace-pane-header');
                        const quad = {
                            paneCount: panes.length,
                            labelCount: grid.querySelectorAll('[data-terminal-pane-mode-label]').length,
                            labelText: [...grid.querySelectorAll('[data-terminal-pane-mode-label]')]
                                .map(x => x.textContent.trim()),
                            selectors: grid.querySelectorAll('select[aria-label="主机"]').length,
                            refreshButtons: grid.querySelectorAll(
                                '.host-terminal-pane-actions [data-click="refreshTerminalWorkspacePane"]').length,
                            focusButtons: grid.querySelectorAll(
                                '.host-terminal-pane-actions [data-click="maximizeTerminalWorkspacePane"]').length,
                            closeButtons: grid.querySelectorAll(
                                '.host-terminal-pane-actions [data-click="closeTerminalWorkspacePane"]').length,
                            topPadding: getComputedStyle(grid).paddingTop,
                            leftPadding: getComputedStyle(grid).paddingLeft,
                            rightPadding: getComputedStyle(grid).paddingRight,
                            headerHeight: header.getBoundingClientRect().height,
                            labelGeometry: (() => {
                                const label = grid.querySelector('.host-pane-label');
                                const icon = getComputedStyle(label.querySelector('.host-pane-label-icon'));
                                const css = getComputedStyle(label);
                                return {width: icon.width, height: icon.height, glyph: icon.fontSize,
                                    label: css.fontSize, weight: css.fontWeight, gap: css.columnGap};
                            })(),
                            helpRows: grid.querySelectorAll('.host-desktop-meta').length,
                            lazyButtons: grid.querySelectorAll(
                                '.host-terminal-connect-button[data-click="refreshTerminalWorkspacePane"]').length,
                        };
                        terminalWorkspaceStatus(0, 'hcq@ats-041055-64g', true);
                        const stateNode = grid.querySelector('#terminal-workspace-status-0');
                        const status = {
                            label: stateNode.textContent, connected: stateNode.classList.contains('is-connected'),
                            tooltip: stateNode.title,
                        };
                        terminalWorkspace.layout = 'horizontal';
                        terminalWorkspace.renderedSignature = null;
                        renderTerminalWorkspace();
                        const horizontal = {
                            count: grid.querySelectorAll('.host-workspace-pane').length,
                            top: getComputedStyle(grid).paddingTop,
                            left: getComputedStyle(grid).paddingLeft,
                        };
                        terminalWorkspace.layout = 'vertical';
                        terminalWorkspace.renderedSignature = null;
                        renderTerminalWorkspace();
                        const vertical = grid.querySelectorAll('.host-workspace-pane').length;
                        document.body.classList.remove('workspace-scope-cluster');
                        document.body.classList.add('workspace-scope-single');
                        hostWorkspaceClusterEnabled = false;
                        terminalWorkspace.layout = 'single';
                        terminalWorkspace.panes = [{hostId:'default',mode:'adb',
                            serialNo:'FAKE-DEVICE',workerId:'worker-a'}];
                        terminalWorkspace.renderedSignature = null;
                        renderTerminalWorkspace();
                        const first = grid.querySelector('.host-workspace-pane');
                        const single = {
                            count: grid.querySelectorAll('.host-workspace-pane').length,
                            headerDisplay: getComputedStyle(first.querySelector(
                                '.host-workspace-pane-header')).display,
                            titleBarDisplay: getComputedStyle(document.querySelector(
                                '#page-terminal .host-workspace-single-bar')).display,
                            label: first.querySelector('[data-terminal-pane-mode-label]').textContent.trim(),
                            hostName: first.querySelector('.host-terminal-single-name').textContent.trim(),
                            hostNameDisplay: getComputedStyle(first.querySelector(
                                '.host-terminal-single-name')).display,
                            selectDisplay: getComputedStyle(first.querySelector(
                                '.host-terminal-select')).display,
                            returnVisible: getComputedStyle(first.querySelector(
                                '[data-terminal-pane-host-mode]')).display,
                            bodyHasTerminal: !!first.querySelector('.host-workspace-terminal'),
                        };
                        terminalWorkspaceStatus(0, '连接失败');
                        const error = first.querySelector('#terminal-workspace-status-0')
                            .classList.contains('is-error');
                        return {quad, horizontal, vertical, status, single, error};
                    } finally {
                        document.querySelectorAll('.page-content').forEach((node, idx) =>
                            node.classList.toggle('active', previousActive[idx]));
                        currentPage = previousPage;
                        mountTerminalWorkspacePane = previousMount;
                        desktopHosts = previousHosts;
                        hostWorkspaceClusterEnabled = previousCluster;
                    }
                }"""
            )
            self.assertEqual(result["quad"]["paneCount"], 4)
            self.assertEqual(result["quad"]["labelCount"], 4)
            self.assertEqual(result["quad"]["labelText"], ["🐧 终端"] * 4)
            self.assertEqual(result["quad"]["selectors"], 4)
            self.assertEqual(result["quad"]["refreshButtons"], 4)
            self.assertEqual(result["quad"]["focusButtons"], 4)
            self.assertEqual(result["quad"]["closeButtons"], 4)
            self.assertEqual(result["quad"]["topPadding"], "0px")
            self.assertEqual(result["quad"]["leftPadding"], "0px")
            self.assertEqual(result["quad"]["rightPadding"], "0px")
            self.assertEqual(result["quad"]["headerHeight"], 36)
            self.assertEqual(result["quad"]["labelGeometry"], {
                "width": "22px", "height": "22px", "glyph": "17px",
                "label": "12px", "weight": "500", "gap": "6px",
            })
            self.assertEqual(result["quad"]["helpRows"], 0)
            self.assertEqual(result["quad"]["lazyButtons"], 2)
            self.assertEqual(
                result["status"], {"label": "终端已连接",
                                   "connected": True, "tooltip": "hcq@ats-041055-64g"}
            )
            self.assertEqual(result["horizontal"], {"count": 2, "top": "0px", "left": "0px"})
            self.assertEqual(result["vertical"], 2)
            self.assertEqual(result["single"]["count"], 1)
            self.assertEqual(result["single"]["headerDisplay"], "flex")
            self.assertEqual(result["single"]["titleBarDisplay"], "none")
            self.assertEqual(result["single"]["label"], "🐧 终端")
            self.assertEqual(result["single"]["hostName"], "ats-worker-controller")
            self.assertEqual(result["single"]["hostNameDisplay"], "block")
            self.assertEqual(result["single"]["selectDisplay"], "none")
            self.assertIn(result["single"]["returnVisible"], ("flex", "inline-flex"))
            self.assertFalse(result["single"]["bodyHasTerminal"])
            self.assertTrue(result["error"])
        finally:
            page.close()
