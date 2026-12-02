"""Regression checks for global-search errors, stale results and real filters."""

from features.gms.sources import TASK_SOURCES
from tests.runtime_ui.harness import RuntimeUiHarness, expect


MOCK_REFERENCE_SEARCH = r"""
(() => {
  const originalFetch = window.fetch.bind(window);
  window.__referenceQueries = [];
  window.fetch = (input, init) => {
    const url = new URL(typeof input === 'string' ? input : input.url, window.location.href);
    const mainline = /^\/api\/gms-update-center\/(?:exemptions|security-patches|critical-patches)(?:\/|$)/.test(url.pathname);
    const monitor = url.pathname.startsWith('/api/gms-update-center/') && !mainline;
    if (!mainline && !monitor) return originalFetch(input, init);
    window.__referenceQueries.push(url.pathname + url.search);
    const respond = (body, status = 200) => new Response(JSON.stringify(body), {
      status, headers: {'Content-Type': 'application/json'},
    });
    if (url.pathname.startsWith('/api/gms-update-center/scan') && window.__scanResponse) {
      return window.__scanResponse(url.pathname + url.search, init?.method || 'GET').then(result => respond(result.body, result.status));
    }
    if (url.pathname.endsWith('/scan/status')) return Promise.resolve(respond({success:true,data:{status:{running:false,busy_sources:[],active_runs:[],runs:[],task_sources:{}}}}));
    if (url.pathname.endsWith('/summary')) {
      return Promise.resolve(respond(mainline
        ? {success: true, total: 0, by_type: []}
        : {success: true, data: {sources: [], last_run: null}}));
    }
    const query = url.searchParams.get('q') || '';
    const label = query === 'slow' ? 'SLOW-RESULT'
      : query === 'fast' ? 'FAST-RESULT'
      : query === 'malicious' ? 'MALICIOUS-LINK' : '';
    const unavailable = query === 'unavailable';
    const isMatch = label && (mainline
      ? url.pathname.endsWith('/critical-patches')
      : url.pathname.endsWith('/artifacts'));
    const items = isMatch ? (mainline
      ? [{patch_id: 'A-12345678', patch_kind: 'Mandatory',
          description: label, bulletin_url: query === 'malicious' ? 'javascript:alert(1)' : 'https://example.test/official'}]
      : [{suite_type: 'CTS', android_version: '17',
          release_name: label, file_name: 'cts-demo.zip', download_url: query === 'malicious' ? 'javascript:alert(1)' : 'https://example.test/cts.zip'}]) : [];
    const body = mainline
      ? {success: !unavailable, available: !unavailable,
         coverage_complete: true, items, total: items.length}
      : {success: !unavailable, data: {items},
         meta: {total: items.length}};
    const delay = query === 'slow' ? 350 : 10;
    return new Promise(resolve => setTimeout(() => resolve(
      respond(body, unavailable ? 503 : 200)), delay));
  };
})();
"""


class ReferenceGlobalSearchRuntimeTests(RuntimeUiHarness):
    def test_mainline_search_does_not_overwrite_newer_query_or_claim_empty_on_failure(self):
        page = self.new_page()
        self.addCleanup(page.close)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.add_init_script(MOCK_REFERENCE_SEARCH)
        page.goto(self.base_url + "/gms-update-center?tab=exemptions", wait_until="domcontentloaded")
        page.locator("#q").fill("slow")
        page.locator("#q").press("Enter")
        page.locator("#q").fill("fast")
        page.locator("#q").press("Enter")
        expect(page.locator("#tables-area")).to_contain_text("FAST-RESULT")
        page.wait_for_timeout(450)
        expect(page.locator("#tables-area")).not_to_contain_text("SLOW-RESULT")
        page.locator("#q").fill("unavailable")
        page.locator("#q").press("Enter")
        expect(page.locator("#tables-area")).to_contain_text("查询不可用")
        expect(page.locator("#tables-area")).not_to_contain_text("无匹配「unavailable」")
        page.locator("#q").fill("")
        page.locator("#q").press("Enter")
        page.locator("#product_section").select_option("Android Go")
        page.locator("#exemption_id").fill("12345678")
        page.locator("#exemption_id").press("Enter")
        expect(page.locator("#pageinfo")).to_contain_text("0 / 0")
        query_urls = page.evaluate("window.__referenceQueries")
        self.assertTrue(any(
            u.startswith("/api/gms-update-center/exemptions?")
            and "product_section=Android+Go" in u
            and "exemption_id=12345678" in u
            for u in query_urls
        ), query_urls)
        self.assert_no_page_errors(errors)

    def test_untrusted_reference_urls_do_not_create_script_links(self):
        for path in ("/gms-update-center?tab=exemptions", "/gms-update-center?tab=artifacts"):
            with self.subTest(path=path):
                page = self.new_page()
                try:
                    page.add_init_script(MOCK_REFERENCE_SEARCH)
                    page.goto(self.base_url + path, wait_until="domcontentloaded")
                    page.locator("#q").fill("malicious")
                    page.locator("#q").press("Enter")
                    expect(page.locator("#tables-area")).to_contain_text("MALICIOUS-LINK")
                    self.assertEqual(page.locator('a[href^="javascript:"]').count(), 0)
                    self.assertEqual(page.locator('[data-url^="javascript:"]').count(), 0)
                finally:
                    page.close()

    def test_monitor_search_keeps_newest_results_and_surfaces_unavailable_sources(self):
        page = self.new_page()
        self.addCleanup(page.close)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.add_init_script(MOCK_REFERENCE_SEARCH)
        page.goto(self.base_url + "/gms-update-center", wait_until="domcontentloaded")
        page.locator("#q").fill("slow")
        page.locator("#q").press("Enter")
        page.locator("#q").fill("fast")
        page.locator("#q").press("Enter")
        expect(page.locator("#tables-area")).to_contain_text("FAST-RESULT")
        page.wait_for_timeout(450)
        expect(page.locator("#tables-area")).not_to_contain_text("SLOW-RESULT")
        page.locator("#q").fill("unavailable")
        page.locator("#q").press("Enter")
        expect(page.locator("#tables-area")).to_contain_text("查询不可用")
        expect(page.locator("#tables-area")).not_to_contain_text("无匹配「unavailable」")
        self.assert_no_page_errors(errors)


    def test_unified_center_has_eight_tabs_and_retires_old_routes(self):
        page = self.new_page()
        self.addCleanup(page.close)
        page.add_init_script(MOCK_REFERENCE_SEARCH)
        for old in ('/gms-update-monitor', '/gms-update-monitor/page.js', '/mainline-known-issues', '/mainline-known-issues/page.js',
                    '/api/gms-update-monitor/summary', '/api/mainline-known-issues', '/api/mainline-known-issues/critical-patches'):
            self.assertEqual(page.request.get(self.base_url + old).status, 404, old)
        for path, tab in (
            ("/gms-update-center?tab=packages", "packages"),
            ("/gms-update-center?tab=critical", "critical"),
            ("/gms-update-center?tab=changes", "changes"),
        ):
            page.goto(self.base_url + path, wait_until="domcontentloaded")
            expect(page.locator(".tabs button")).to_have_count(8)
            expect(page.locator('[data-tab="exemptions"]')).to_have_text("Mainline包豁免项")
            expect(page.locator('[data-tab="patch"]')).to_have_text("Mainline包安全补丁")
            expect(page.locator(f'[data-tab="{tab}"]')).to_have_class("active")
        page.locator("#q").fill("fast")
        page.locator("#q").press("Enter")
        expect(page.locator("#tables-area")).to_contain_text("FAST-RESULT")
        expect(page.locator("#tables-area .group-row")).to_have_count(2)
        queries = page.evaluate("window.__referenceQueries")
        self.assertEqual(len({url.split("?")[0] for url in queries if "q=fast" in url}), 8)
        page.locator('[data-tab="exemptions"]').click()
        expect(page.locator("#q")).to_have_value("")
        expect(page.locator("#issue_type")).to_be_visible()
        expect(page.locator("#type_filter")).to_be_hidden()
        page.locator('[data-tab="artifacts"]').click()
        expect(page.locator("#source_key")).to_be_visible()
        expect(page.locator("#issue_type")).to_be_hidden()
        expect(page.locator("#pageinfo")).to_contain_text("0 / 0")


    def test_scan_controls_restore_independent_source_ownership_after_reload(self):
        page = self.new_page()
        self.addCleanup(page.close)
        errors, posts = [], []
        active, completed = {}, {}
        state = {'fail': False}
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.add_init_script(MOCK_REFERENCE_SEARCH)
        def scan_response(_source, url, method):
            from urllib.parse import parse_qs, urlsplit
            if method == 'POST':
                keys = parse_qs(urlsplit(url).query)['source']
                posts.append(keys)
                run_id = len(posts)
                active[run_id] = {'run_id': run_id, 'running': True, 'state': 'running',
                                  'source': keys, 'mode': 'incremental', 'sources': []}
                return {'status': 200, 'body': {'success': True, 'data': {'status': active[run_id]}}}
            if state['fail']:
                return {'status': 503, 'body': {'success': False, 'error': 'temporary failure'}}
            runs = list(active.values())
            return {'status': 200, 'body': {'success': True, 'data': {'status': {
                'running': bool(runs), 'busy_sources': [key for run in runs for key in run['source']],
                'active_runs': runs, 'runs': runs + list(completed.values()), 'task_sources': TASK_SOURCES}}}}

        page.expose_binding('__scanResponse', scan_response)
        page.goto(self.base_url + '/gms-update-center?tab=requirements', wait_until='domcontentloaded')
        scan = page.locator('header [data-click="startSync"][data-a0="incremental"]')
        expect(scan).to_be_enabled()
        for category in ('requirements', 'packages', 'mainline', 'artifacts', 'critical'):
            page.locator(f'[data-tab="{category}"]').click()
            expect(scan).to_be_enabled()
            scan.click()
            expect(scan).to_be_disabled()
            expect(scan).to_have_text('扫描中')
            expect(page.locator('#summary')).to_contain_text('增量扫描 0/')
        self.assertEqual(len(posts), 5)
        self.assertEqual(len({key for keys in posts for key in keys}), 7)
        page.locator('[data-tab="exemptions"]').click()
        expect(scan).to_be_disabled()
        expect(scan).to_have_text('扫描中')
        page.reload(wait_until='domcontentloaded')
        expect(scan).to_be_disabled()
        expect(scan).to_have_text('扫描中')
        assert len(posts) == 5
        state['fail'] = True
        expect(page.locator('#summary')).to_contain_text('扫描状态确认中', timeout=7000)
        expect(scan).to_be_disabled()
        state['fail'] = False
        completed[3] = {**active.pop(3), 'running': False, 'state': 'completed'}
        expect(scan).to_be_enabled(timeout=12000)
        page.locator('[data-tab="packages"]').click()
        expect(scan).to_be_disabled()
        expect(scan).to_have_text('扫描中')
        assert len(posts) == 5
        self.assert_no_page_errors(errors)


    def test_tool_cards_restore_all_source_locks_after_reload(self):
        from urllib.parse import parse_qs, urlsplit

        page = self.new_page()
        self.addCleanup(page.close)
        active, completed, posts = {}, {}, []
        state = {'fail': False}

        def respond(route):
            url = urlsplit(route.request.url)
            if route.request.method == 'POST':
                keys = parse_qs(url.query)['source']
                posts.append(keys)
                run = {'run_id': len(posts), 'source': keys, 'running': True,
                       'state': 'running', 'mode': 'full', 'sources': []}
                active[run['run_id']] = run
                route.fulfill(json={'success': True, 'data': {'status': run}})
            elif state['fail']:
                route.fulfill(status=503, json={'success': False, 'error': 'temporary failure'})
            else:
                runs = list(active.values())
                route.fulfill(json={'success': True, 'data': {'status': {
                    'db_exists': True, 'running': bool(runs), 'active_runs': runs,
                    'busy_sources': [key for run in runs for key in run['source']],
                    'runs': runs + list(completed.values()), 'task_sources': TASK_SOURCES}}})

        page.route('**/api/gms-update-center/scan**', respond)
        self.goto_shell(page)
        page.evaluate("() => { switchPage('tools', null); window.showConfirmDialog = async () => true; }")
        def button(title):
            return page.locator('#ut-grid .tool-card').filter(has_text=title).locator('[data-tools-action="trigger-sync"]')

        requirements = button('GMS要求')
        packages = button('GMS包更新')
        mainline = button('Mainline包更新')
        suites = button('测试套件更新')
        critical = button('Critical_Patch')
        exemptions = button('Mainline包豁免项')
        for card in (requirements, packages, mainline, suites, critical):
            expect(card).to_be_enabled()
            card.click()
            expect(card).to_have_text('扫描中')
        expect(exemptions).to_be_disabled()
        expect(exemptions).to_have_text('扫描中')
        self.assertEqual(len(posts), 5)
        self.assertEqual(len({key for keys in posts for key in keys}), 7)
        page.reload(wait_until='domcontentloaded')
        page.wait_for_function("typeof switchPage === 'function' && typeof ut_loadToolsList === 'function'")
        page.evaluate("() => switchPage('tools', null)")
        for card in (requirements, packages, mainline, suites, critical, exemptions):
            expect(card).to_have_text('扫描中')
            expect(card).to_be_disabled()
        state['fail'] = True
        expect(requirements).to_be_disabled()
        completed[3] = {**active.pop(3), 'running': False, 'state': 'completed'}
        page.wait_for_timeout(3300)
        expect(mainline).to_have_text('扫描中')
        state['fail'] = False
        expect(mainline).to_be_enabled(timeout=7000)
        expect(exemptions).to_be_enabled()
        expect(requirements).to_be_disabled()
        expect(packages).to_be_disabled()
        self.assertEqual(len(posts), 5)

        # Cross-entry ownership must come from the same server state.
        page.goto(self.base_url + '/gms-update-center?tab=requirements', wait_until='domcontentloaded')
        scan = page.locator('header [data-click="startSync"][data-a0="incremental"]')
        expect(scan).to_have_text('扫描中')
        expect(scan).to_be_disabled()
        page.locator('[data-tab="mainline"]').click()
        expect(scan).to_be_enabled()
        scan.click()
        expect(scan).to_have_text('扫描中')
        expect(scan).to_be_disabled()
        self.assertEqual(posts[-1], ['mainline_preload'])
        self.goto_shell(page)
        page.evaluate("() => switchPage('tools', null)")
        for card in (requirements, packages, mainline, suites, critical, exemptions):
            expect(card).to_have_text('扫描中')
            expect(card).to_be_disabled()
        self.assertEqual(len(posts), 6)
