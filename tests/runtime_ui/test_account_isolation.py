"""Three real platform accounts on a single origin, no API route mocks.

RuntimeUiHarness starts the real Controller in an isolated data directory
and runs Chromium on the lab Runner. No hardware operation is performed.
"""
import os
import secrets
from unittest.mock import patch

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class AccountIsolationTests(RuntimeUiHarness):
    @classmethod
    def setUpClass(cls):
        cls.metrics_token = secrets.token_urlsafe(32)
        with patch.dict(os.environ, {'GMS_METRICS_TOKEN': cls.metrics_token}):
            super().setUpClass()

    def test_fifty_socket_reconnects_release_previous_transports(self):
        page = self.new_page()
        try:
            def load_session_runtime(route):
                if route.request.url.split('?', 1)[0].endswith('/static/js/browser-session.js'):
                    route.continue_()
                else:
                    route.abort()

            page.route('**/*.js*', load_session_runtime)
            page.goto(f'{self.base_url}/cluster', wait_until='domcontentloaded')
            result = page.evaluate(r'''async metricsToken => {
                const transportCount = async () => {
                    const response = await fetch('/metrics', {headers: {Authorization: `Bearer ${metricsToken}`}});
                    if (!response.ok) throw new Error(`Metrics HTTP ${response.status}`);
                    return Number((await response.text()).match(/^gms_websocket_connections (\d+)$/m)?.[1]);
                };
                const socketEvent = (socket, name, matches = () => true) => new Promise((resolve, reject) => {
                    const timeout = AbortSignal.timeout(5000);
                    timeout.addEventListener('abort', () => reject(new Error(`WebSocket ${name} timeout`)), {once: true});
                    function onEvent(event) {
                        if (!matches(event)) return;
                        socket.removeEventListener(name, onEvent);
                        resolve(event);
                    }
                    socket.addEventListener(name, onEvent, {signal: timeout});
                });
                const url = '/api/system/websocket/' + encodeURIComponent(gmsExpectedDocumentActor().slice(5));
                const active = [];
                const codes = [];
                let socket;
                for (let round = 0; round < 50; round++) {
                    socket = await new Promise(resolve => gmsScheduleSocketReconnect(() => resolve(new WebSocket(url)), 0));
                    await socketEvent(socket, 'open');
                    const pong = socketEvent(socket, 'message', event => JSON.parse(event.data).type === 'pong');
                    socket.send(JSON.stringify({type: 'ping'}));
                    await pong;
                    active.push(await transportCount());
                    const closed = socketEvent(socket, 'close');
                    socket.close(1000);
                    codes.push((await closed).code);
                }
                let staleReconnect = false;
                gmsScheduleSocketReconnect(() => { staleReconnect = true; }, 10);
                GmsDocumentAbort.abort();
                await new Promise(resolve => setTimeout(resolve, 30));
                return {active, codes, staleReconnect, after: await transportCount()};
            }''', self.metrics_token)
            self.assertEqual(result['active'], [1] * 50)
            self.assertEqual(result['codes'], [1000] * 50)
            self.assertFalse(result['staleReconnect'])
            self.assertEqual(result['after'], 0)
        finally:
            page.close()

    def test_standalone_workspace_fetch_and_shell_upload_keep_original_actor(self):
        authenticated = self.new_page()
        context = self.browser.new_context(bypass_csp=True)
        context.set_default_timeout(8000)
        context.add_cookies(authenticated.context.cookies())
        authenticated.close()
        shell = context.new_page()
        workspace = context.new_page()
        try:
            # Load each authenticated document's transport without startup
            # scripts, which can observe account changes before the probe.
            def only_session_script(route):
                if route.request.url.split('?', 1)[0].endswith('/static/js/browser-session.js'):
                    route.continue_()
                else:
                    route.abort()

            for page in (shell, workspace):
                page.route("**/*.js*", only_session_script)
            endpoint = f"{self.base_url}/api/auth"
            created = shell.request.post(f"{endpoint}/users", data={
                "username": "transport-user", "password": "Transport-fixture-2026!", "role": "user",
            })
            self.assertTrue(created.ok, created.text())
            admin_id = shell.request.get(f"{endpoint}/status").json()["user"]["id"]

            shell.goto(self.base_url, wait_until="domcontentloaded")
            workspace.goto(f"{self.base_url}/cluster", wait_until="domcontentloaded")
            for page in (shell, workspace):
                self.assertEqual(page.evaluate("gmsExpectedDocumentActor()"), "user:" + admin_id)
            workspace.evaluate("gmsPrivateSessionStorage.setItem('workspace-selection', 'admin setting')")

            # Keep the old documents in place until the transport under test
            # sends its request. A background poll can otherwise reload first.
            pending = {}
            status_probe = f"{endpoint}/status?transport_probe=1"
            logout_probe = f"{endpoint}/logout?transport_probe=1"
            for page, url in ((shell, logout_probe), (workspace, status_probe)):
                def keep_probe(route, request, *, expected=url):
                    if request.url == expected:
                        pending[expected] = route
                    else:
                        route.abort("aborted")
                page.route("**/api/**", keep_probe)
                page.expose_function("probeCaptured", lambda expected=url: expected in pending)

            # A request-context login changes the shared cookie without invoking
            # the browser's storage event. Keep the old documents for the check.
            switched = shell.request.post(f"{endpoint}/login", data={
                "username": "transport-user", "password": "Transport-fixture-2026!",
            })
            self.assertTrue(switched.ok, switched.text())
            new_actor = "user:" + switched.json()["user"]["id"]

            workspace.evaluate("""() => { window.GmsApi.requestRaw('/api/auth/status?transport_probe=1').catch(() => {}); }""")
            workspace.wait_for_function("() => probeCaptured()")
            with workspace.expect_response(lambda response: response.url == status_probe) as fetched:
                pending[status_probe].continue_()
            self.assertEqual(fetched.value.status, 409)
            workspace.wait_for_function("actor => window.gmsExpectedDocumentActor?.() === actor", arg=new_actor)
            self.assertIsNone(workspace.evaluate("gmsPrivateSessionStorage.getItem('workspace-selection')"))

            self.assertEqual(shell.evaluate("gmsExpectedDocumentActor()"), "user:" + admin_id)
            shell.evaluate("""() => {
                gmsSendXhr(new XMLHttpRequest(), 'POST', '/api/auth/logout?transport_probe=1').catch(() => {});
            }""")
            shell.wait_for_function("() => probeCaptured()")
            with shell.expect_response(lambda response: response.url == logout_probe) as uploaded:
                pending[logout_probe].continue_()
            self.assertEqual(uploaded.value.status, 409)
            self.assertEqual(shell.request.get(f"{endpoint}/status").json()["user"]["username"], "transport-user")
        finally:
            context.close()

    def test_in_flight_xhr_is_aborted_when_the_document_identity_ends(self):
        """XHR 上传与 fetch 同属文档生命周期：在途请求随账号切换/页面销毁中止，
        取消与超时都以 rejected Promise 收口，绝不把迟到响应交给下一个身份。"""
        page = self.new_page()
        held = []
        probes = [f"{self.base_url}/api/auth/status?xhr_lifetime_probe={index}" for index in range(3)]
        try:
            def load_session_runtime(route):
                if route.request.url.split('?', 1)[0].endswith('/static/js/browser-session.js'):
                    route.continue_()
                else:
                    route.abort()

            def hold_probe(route):
                held.append(route)  # never continued: the request stays in flight

            page.route('**/*.js*', load_session_runtime)
            page.route('**/api/auth/status?xhr_lifetime_probe=*', hold_probe)
            page.goto(f'{self.base_url}/cluster', wait_until='domcontentloaded')
            result = page.evaluate(r"""async urls => {
                const outcome = promise => Promise.race([
                    promise.then(() => 'resolved', error => 'rejected:' + error.name),
                    new Promise(resolve => setTimeout(() => resolve('timeout'), 5000)),
                ]);
                const events = [];
                const documentHeld = new XMLHttpRequest();
                for (const name of ['abort', 'load', 'error']) {
                    documentHeld.addEventListener(name, () => events.push(name));
                }
                const documentOutcome = outcome(gmsSendXhr(documentHeld, 'GET', urls[0]));
                const controller = new AbortController();
                const callerOutcome = outcome(gmsSendXhr(
                    new XMLHttpRequest(), 'GET', urls[1], undefined, {signal: controller.signal}));
                const idleOutcome = outcome(gmsSendXhr(
                    new XMLHttpRequest(), 'GET', urls[2], undefined, {responseTimeoutMs: 200}));
                await new Promise(resolve => setTimeout(resolve, 400));
                controller.abort();
                GmsDocumentAbort.abort();
                return {
                    document: await documentOutcome, caller: await callerOutcome, idle: await idleOutcome,
                    events, documentStatus: documentHeld.status,
                };
            }""", probes)
            self.assertEqual(len(held), 3)
            self.assertEqual(result['document'], 'rejected:AbortError')
            self.assertEqual(result['caller'], 'rejected:AbortError')
            self.assertEqual(result['idle'], 'rejected:TimeoutError')
            self.assertEqual(result['events'], ['abort'])
            self.assertEqual(result['documentStatus'], 0)
        finally:
            page.close()

    def test_shared_json_transport_preserves_trace_and_cancellation(self):
        page = self.new_page()
        try:
            page.route("**/*.js*", lambda route: route.continue_()
                       if route.request.url.split("?", 1)[0].endswith("/static/js/browser-session.js")
                       else route.abort())
            page.route("**/api/auth/status?json_transport_probe=1", lambda route: route.fulfill(
                status=401, content_type="application/json",
                headers={"X-Request-ID": "request-probe", "X-Trace-ID": "trace-probe"},
                body='{"detail":{"message":"remote credential rejected","code":"REMOTE_AUTH"}}'))
            page.goto(f"{self.base_url}/cluster", wait_until="domcontentloaded")
            result = page.evaluate(r"""async () => {
                const url = '/api/auth/status?json_transport_probe=1';
                const errors = [];
                const transport = async (path, options) => {
                    const xhr = new XMLHttpRequest();
                    await gmsSendXhr(xhr, 'GET', path, undefined, {signal: options.signal});
                    return {
                        status: xhr.status, ok: xhr.status >= 200 && xhr.status < 300,
                        headers: {get: name => xhr.getResponseHeader(name)},
                        json: async () => JSON.parse(xhr.responseText),
                    };
                };
                for (const options of [{}, {transport}]) {
                    try {
                        await GmsApi.requestJson(url, {...options, preserveUnauthorizedMessage: true});
                    } catch (error) {
                        errors.push([error.status, error.message, error.code, error.requestId, error.traceId]);
                    }
                }
                let calls = 0;
                const controller = new AbortController();
                controller.abort();
                let cancel;
                try {
                    await GmsApi.requestJson(url, {signal: controller.signal, transport: async () => { calls++; }});
                } catch (error) { cancel = error.name; }
                return {errors, calls, cancel};
            }""")
            expected = [401, "remote credential rejected", "REMOTE_AUTH", "request-probe", "trace-probe"]
            self.assertEqual(result["errors"], [expected, expected])
            self.assertEqual(result["calls"], 0)
            self.assertEqual(result["cancel"], "AbortError")
        finally:
            page.close()

    def test_three_accounts_same_browser_private_shortcuts_and_revoked_socket(self):
        page = self.new_page()
        try:
            for endpoint in ("load", "save", "sync"):
                page.unroute(f"**/api/websites/{endpoint}")
            users = ("isolation-alice", "isolation-bob")
            for username in users:
                response = page.request.post(f"{self.base_url}/api/auth/users", data={
                    "username": username, "password": "Isolation-test-2026!", "role": "user",
                })
                self.assertTrue(response.ok, response.text())

            account_ids = {}

            def login(username):
                password = "UiSmokeAdmin-2026!" if username == "ui-admin" else "Isolation-test-2026!"
                response = page.request.post(f"{self.base_url}/api/auth/login", data={
                    "username": username, "password": password,
                })
                self.assertTrue(response.ok, response.text())
                account_id = response.json()["user"]["id"]
                self.assertRegex(account_id, r"^usr_[0-9a-f]{32}$")
                if username in account_ids:
                    self.assertEqual(account_ids[username], account_id)
                account_ids[username] = account_id

            private_docs = {}
            private_spaces = {}
            shared_doc = None

            for username in ("ui-admin", *users):
                login(username)
                space = page.request.post(f"{self.base_url}/api/knowledge/spaces", data={"name": username + " private"})
                self.assertTrue(space.ok, space.text())
                private_spaces[username] = space.json()["data"]["space_id"]
                doc = page.request.post(f"{self.base_url}/api/knowledge/docs", data={
                    "space_id": private_spaces[username], "title": username + " secret",
                    "content_md": "screen rotation " + username,
                })
                self.assertTrue(doc.ok, doc.text())
                private_docs[username] = doc.json()["data"]["doc_id"]
                if username == "ui-admin":
                    public = page.request.post(f"{self.base_url}/api/knowledge/docs", data={
                        "space_id": "public_knowledge", "title": "Shared screen rotation",
                        "content_md": "settings get system user_rotation",
                    })
                    self.assertTrue(public.ok, public.text())
                    shared_doc = public.json()["data"]["doc_id"]
                loaded = page.request.get(f"{self.base_url}/api/websites/load")
                self.assertTrue(loaded.ok, loaded.text())
                self.assertEqual(loaded.json()["tools"], {})
                tools = {"Private": [{"title": username, "url": "https://example.test"}]}
                saved = page.request.post(f"{self.base_url}/api/websites/save", data={"tools": tools})
                self.assertTrue(saved.ok, saved.text())

            self.assertEqual(len(set(account_ids.values())), 3)
            # A simple static document has no background Shell reload, so the
            # socket can prove server-side revocation independently of JS.
            page.goto(f"{self.base_url}/static/favicon.svg")
            page.evaluate("""accountId => {
                window.socketClosed = null;
                window.socketOpened = false;
                const socket = new WebSocket(location.origin.replace(/^http/, 'ws') +
                    '/api/system/websocket/' + encodeURIComponent(accountId));
                socket.onopen = () => { window.socketOpened = true; };
                socket.onclose = event => { window.socketClosed = event.code; };
            }""", account_ids["isolation-bob"])
            page.wait_for_function("window.socketOpened")
            login("isolation-alice")
            page.wait_for_function("window.socketClosed === 4401", timeout=10000)
            stale = page.request.get(f"{self.base_url}/api/websites/load", headers={
                "X-GMS-Expected-Actor": "user:" + account_ids["isolation-bob"],
            })
            self.assertEqual(stale.status, 409)

            # An actual admin verification keeps the ordinary login and its cookie.
            before = next(cookie["value"] for cookie in page.context.cookies() if cookie["name"] == "gms_session")
            grant = page.request.post(f"{self.base_url}/api/auth/elevate", data={
                "username": "ui-admin", "password": "UiSmokeAdmin-2026!",
            })
            self.assertTrue(grant.ok, grant.text())
            self.assertEqual(grant.json()["user"]["id"], account_ids["isolation-alice"])
            self.assertEqual(grant.json()["user"]["role"], "user")
            self.assertEqual(before, next(cookie["value"] for cookie in page.context.cookies()
                                          if cookie["name"] == "gms_session"))
            self.assertEqual(page.request.get(f"{self.base_url}/api/websites/load").json()["tools"]["Private"][0]["title"],
                             "isolation-alice")
            # Elevation is not a role change or access to another account's corpus.
            self.assertEqual(page.request.get(f"{self.base_url}/api/knowledge/docs/{private_docs['ui-admin']}").status, 404)
            self.assertEqual(page.request.put(f"{self.base_url}/api/knowledge/docs/{shared_doc}",
                                             data={"title": "not authorized"}).status, 403)
            switch_order = ("isolation-bob", "ui-admin", "isolation-alice")
            for switch in range(20):
                username = switch_order[switch % len(switch_order)]
                page.goto('about:blank')
                login(username)
                spaces = page.request.get(f"{self.base_url}/api/knowledge/spaces")
                self.assertTrue(spaces.ok, spaces.text())
                self.assertEqual({row["space_id"] for row in spaces.json()["data"]["spaces"]},
                                 {"public_knowledge", private_spaces[username]})
                for owner, doc_id in private_docs.items():
                    result = page.request.get(f"{self.base_url}/api/knowledge/docs/{doc_id}")
                    self.assertEqual(result.status, 200 if owner == username else 404)
                shared = page.request.get(f"{self.base_url}/api/knowledge/docs/{shared_doc}")
                self.assertTrue(shared.ok, shared.text())
                self.assertEqual(shared.json()["data"]["can_manage"], username == "ui-admin")
                if username != "ui-admin":
                    self.assertEqual(page.request.put(f"{self.base_url}/api/knowledge/docs/{shared_doc}",
                                                     data={"title": "not authorized"}).status, 403)
                loaded = page.request.get(f"{self.base_url}/api/websites/load")
                self.assertTrue(loaded.ok, loaded.text())
                self.assertEqual(loaded.json()["tools"]["Private"][0]["title"], username)
                page.goto(self.base_url, wait_until="domcontentloaded")
                page.wait_for_function("state.authReady && state.currentUser")
                page.evaluate("switchPage('websites', null)")
                expect(page.locator("#tools-grid")).to_contain_text(username)
                for other in ("isolation-alice", "isolation-bob", "ui-admin"):
                    if other != username:
                        expect(page.locator("#tools-grid")).not_to_contain_text(other)
                self.assertEqual(page.evaluate(
                    "window.gmsPrivateStorageKey('gms_tools_categories')"
                ), "gms_tools_categories:user%3A" + account_ids[username])
        finally:
            page.close()

    def test_background_admission_is_bounded_and_cancel_safe(self):
        page = self.new_page()
        try:
            page.route('**/*.js*', lambda route: route.continue_()
                       if route.request.url.split('?', 1)[0].endswith('/static/js/browser-session.js')
                       else route.abort())
            page.goto(f'{self.base_url}/cluster', wait_until='domcontentloaded')
            result = page.evaluate(r"""async () => {
                const service = GmsService;
                const releases = await Promise.all(Array.from({length: 3}, () => service.admitBackground()));
                const cancelled = new AbortController();
                let fourthAdmitted = false;
                const fourth = service.admitBackground().then(release => {
                    fourthAdmitted = true;
                    return release;
                });
                const fifth = service.admitBackground(cancelled.signal).then(
                    () => 'unexpected admission', error => error.name);
                await Promise.resolve();
                const queued = !fourthAdmitted;
                cancelled.abort();
                const cancelledResult = await fifth;
                releases[0]();
                const fourthRelease = await fourth;
                releases[0]();  // a duplicate release must not free another slot
                let sixthAdmitted = false;
                const sixth = service.admitBackground().then(release => {
                    sixthAdmitted = true;
                    return release;
                });
                await Promise.resolve();
                const duplicateSafe = !sixthAdmitted;
                releases[1]();
                (await sixth)();
                releases[2]();
                fourthRelease();
                return {queued, cancelledResult, duplicateSafe};
            }""")
            self.assertEqual(result, {
                'queued': True, 'cancelledResult': 'AbortError', 'duplicateSafe': True,
            })
        finally:
            page.close()

    def test_socket_suspicion_pauses_polls_without_rejecting_foreground_http(self):
        page = self.new_page()
        probes = []
        try:
            page.route('**/*.js*', lambda route: route.continue_()
                       if route.request.url.split('?', 1)[0].endswith('/static/js/browser-session.js')
                       else route.abort())
            page.goto(f'{self.base_url}/cluster', wait_until='domcontentloaded')
            page.route('**/api/auth/status', lambda route: probes.append(route))
            page.route('**/api/auth/status?foreground_probe=1', lambda route: route.fulfill(
                status=200, content_type='application/json', body='{"authenticated":true}'))
            page.expose_function('hasServiceProbe', lambda: bool(probes))
            result = page.evaluate(r"""async () => {
                GmsService.suspect();
                const background = GmsApi.requestRaw('/api/auth/status?background_probe=1', {background: true})
                    .then(() => 'unexpected request', error => error.code);
                const response = await GmsApi.requestRaw('/api/auth/status?foreground_probe=1');
                return {background: await background, foreground: response.status};
            }""")
            self.assertEqual(result, {'background': 'CONTROLLER_UNAVAILABLE', 'foreground': 200})
            page.wait_for_function('() => hasServiceProbe()')
            self.assertEqual(len(probes), 1)
            self.assertEqual(page.evaluate('GmsService.state()'), 'probing')
            probes[0].fulfill(status=200, content_type='application/json',
                              body='{"authenticated":true,"elevated":false}')
            page.wait_for_function("GmsService.state() === 'online'")
            self.assertTrue(page.evaluate('GmsService.available()'))
            self.assertTrue(page.evaluate("""() => {
                GmsService.transportFailed();
                return !GmsService.canRequest() && !GmsService.canRequest(true);
            }"""))
        finally:
            page.close()
