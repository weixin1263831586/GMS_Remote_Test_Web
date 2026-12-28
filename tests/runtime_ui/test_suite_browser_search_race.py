"""File search must keep the newest browser query and respect explicit clearing."""

from tests.runtime_ui.harness import RuntimeUiHarness


class SuiteBrowserSearchRaceTests(RuntimeUiHarness):
    def test_suite_table_header_stays_fixed_with_row_only_vertical_scroll(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('test-suites', null)")
            for width, height in ((1792, 856), (1440, 720), (390, 844)):
                with self.subTest(width=width, height=height):
                    page.set_viewport_size({"width": width, "height": height})
                    geometry = page.evaluate("""() => {
                        const table = document.querySelector('#page-test-suites .suite-file-table');
                        const head = table.querySelector('.suite-file-table-head');
                        const list = table.querySelector('#suite-file-list');
                        list.replaceChildren();
                        for (let i = 0; i < 90; i++) {
                            const row = document.createElement('div');
                            row.className = 'suite-file-row';
                            row.setAttribute('role', 'row');
                            for (const label of ['文件' + i, '说明', '目录', '-', '打开']) {
                                const cell = document.createElement('span');
                                cell.textContent = label;
                                row.append(cell);
                            }
                            list.append(row);
                        }
                        const box = node => node.getBoundingClientRect();
                        const headTop = box(head).top;
                        const headBottom = box(head).bottom;
                        list.scrollTop = 0;
                        const rowTop = box(list.firstElementChild).top;
                        list.scrollTop = 150;
                        const rowAfterScroll = box(list.firstElementChild).top;
                        const headerAfterScroll = box(head).top;
                        const listTop = box(list).top;
                        const horizontal = table.scrollWidth > table.clientWidth + 1;
                        if (horizontal) table.scrollLeft = 80;
                        const firstHeaderCell = box(head.firstElementChild);
                        const firstRowCell = box(list.firstElementChild.firstElementChild);
                        return {
                            outerOverflowY: getComputedStyle(table).overflowY,
                            listOverflowY: getComputedStyle(list).overflowY,
                            scrolling: list.scrollHeight > list.clientHeight,
                            scrolled: list.scrollTop > 0,
                            headerStayed: Math.abs(headerAfterScroll - headTop) <= 1,
                            firstRowMoved: rowAfterScroll < rowTop - 50,
                            listStartsBelowHeader: Math.abs(listTop - headBottom) <= 1,
                            headerRowAligned: Math.abs(firstHeaderCell.left - firstRowCell.left) <= 1,
                            horizontal,
                            scrollLeft: table.scrollLeft,
                        };
                    }""")
                    self.assertEqual(geometry["outerOverflowY"], "hidden", geometry)
                    self.assertEqual(geometry["listOverflowY"], "auto", geometry)
                    self.assertTrue(geometry["scrolling"], geometry)
                    self.assertTrue(geometry["scrolled"], geometry)
                    self.assertTrue(geometry["headerStayed"], geometry)
                    self.assertTrue(geometry["firstRowMoved"], geometry)
                    self.assertTrue(geometry["listStartsBelowHeader"], geometry)
                    self.assertTrue(geometry["headerRowAligned"], geometry)
                    if geometry["horizontal"]:
                        self.assertGreater(geometry["scrollLeft"], 0, geometry)
        finally:
            page.close()

    def test_new_query_and_clear_invalidate_older_requests(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof searchSuiteFiles === 'function'")
            result = page.evaluate(
                """async () => {
                  const originalSearch = window.searchSuiteFilesInSuite;
                  const originalLocate = window.locateSuiteSearchResult;
                  const originalSuites = _browserSuitesCache;
                  const pending = new Map();
                  window.searchSuiteFilesInSuite = (_suite, query) =>
                    new Promise(resolve => pending.set(query, resolve));
                  window.locateSuiteSearchResult = async item => {
                    window.__lastSuiteSearchTarget = item.path;
                  };
                  _browserSuitesCache = [{
                    tools_path: '/suite/tools', test_type: 'cts',
                    version: '17_r1', worker_id: 'ats-worker-controller'
                  }];
                  const input = document.getElementById('suite-file-search');
                  try {
                    input.value = 'old';
                    const old = searchSuiteFiles();
                    input.value = 'new';
                    const newest = searchSuiteFiles();
                    pending.get('new')([{
                      name: 'new-match', path: 'new-match',
                      suite_label: 'CTS 17_r1', suite_path: '/suite/tools',
                      type: 'file'
                    }]);
                    await newest;
                    pending.get('old')([{
                      name: 'old-match', path: 'old-match',
                      suite_label: 'CTS 17_r1', suite_path: '/suite/tools',
                      type: 'file'
                    }]);
                    await old;
                    const results = document.getElementById('suite-search-results');
                    const newestWins = results.textContent.includes('new-match')
                        && !results.textContent.includes('old-match')
                        && window.__lastSuiteSearchTarget === 'new-match';

                    input.value = 'pending';
                    const third = searchSuiteFiles();
                    clearSuiteFileSearch();
                    pending.get('pending')([{
                      name: 'stale-after-clear', path: 'stale-after-clear',
                      suite_label: 'CTS 17_r1', suite_path: '/suite/tools',
                      type: 'file'
                    }]);
                    await third;
                    return {
                      newestWins,
                      clearWins: results.textContent === ''
                        && results.style.display === 'none'
                        && !results.textContent.includes('stale-after-clear')
                    };
                  } finally {
                    window.searchSuiteFilesInSuite = originalSearch;
                    window.locateSuiteSearchResult = originalLocate;
                    _browserSuitesCache = originalSuites;
                    delete window.__lastSuiteSearchTarget;
                  }
                }"""
            )
            self.assertTrue(result["newestWins"], result)
            self.assertTrue(result["clearWins"], result)
        finally:
            page.close()

    def test_file_search_enter_replaces_redundant_submit_button(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('test-suites', null)")
            field = page.locator('#suite-file-search')
            field.wait_for(state='visible')
            self.assertEqual(page.locator('#page-test-suites [data-click="searchSuiteFiles"]').count(), 0)
            self.assertEqual(page.locator('#page-test-suites [data-click="clearSuiteFileSearch"]').count(), 1)
            page.evaluate("""() => {
                window.__suiteSearchCalls = 0;
                window.searchSuiteFiles = async () => { window.__suiteSearchCalls++; };
            }""")
            field.fill('CtsWifi')
            field.dispatch_event('keydown', {'key': 'Enter', 'isComposing': True})
            self.assertEqual(page.evaluate('window.__suiteSearchCalls'), 0)
            field.press('Enter')
            page.wait_for_function('window.__suiteSearchCalls === 1')
            clear = page.locator('#page-test-suites [data-click="clearSuiteFileSearch"]')
            clear.wait_for(state='visible')
            geometry = field.evaluate("""el => {
                const a = el.getBoundingClientRect();
                const b = el.nextElementSibling.getBoundingClientRect();
                return {contained: b.left >= a.left && b.right <= a.right
                    && b.top >= a.top && b.bottom <= a.bottom};
            }""")
            self.assertTrue(geometry["contained"], geometry)
            clear.click()
            self.assertEqual(field.input_value(), '')
            self.assertTrue(field.evaluate("el => document.activeElement === el"))
            clear.wait_for(state='hidden')
            field.fill('again')
            field.press('Escape')
            self.assertEqual(field.input_value(), '')
            clear.wait_for(state='hidden')
        finally:
            page.close()


    def test_file_navigation_toolbar_six_directory_scenarios(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('test-suites', null)")
            for width, height in ((1920, 1080), (1280, 720), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                fixed_positions = []
                for path in (None, "", "testcases", "testcases/" + "LongDirectory/" * 12 + "arm64",
                             "results/2026.12.02_11.54.50.022_1855",
                             "logs/2026.12.02_11.54.50.022_1855/inv_static_xts_8698"):
                    with self.subTest(width=width, path=path):
                        page.evaluate("""path => {
                            const nav = document.getElementById('suite-browser-breadcrumb');
                            const actions = document.getElementById('suite-browser-run-actions');
                            state.suiteBrowser.suiteRoot = '/suite/android-cts';
                            document.getElementById('suite-browser-title').textContent = path === null
                                ? '未选择测试套件' : 'android-cts-17_r3';
                            if (path === null) {
                                window.GmsFileNavigation.clear(nav);
                                actions.replaceChildren();
                            } else renderSuiteBreadcrumb(path);
                        }""", path)
                        geometry = page.locator(".ui-file-toolbar").evaluate("""bar => {
                            const rect = el => el.getBoundingClientRect();
                            const bounds = rect(bar);
                            const nav = bar.querySelector('.ui-breadcrumb');
                            const fixed = bar.querySelector('.ui-file-toolbar-fixed');
                            const search = bar.querySelector('#suite-file-search');
                            const visible = el => el && el.getClientRects().length > 0;
                            const current = nav.querySelector('[aria-current]');
                            return {height: bounds.height, searchX: rect(search).x, searchWidth: rect(search).width,
                                fixedRight: rect(fixed).right, contained: rect(fixed).right <= bounds.right + 1,
                                root: visible(nav.querySelector('.ui-breadcrumb-item button')),
                                current: visible(current), folded: visible(nav.querySelector('.ui-breadcrumb-more')),
                                actions: bar.querySelectorAll('#suite-browser-run-actions button').length};
                        }""")
                        self.assertTrue(geometry["contained"], geometry)
                        self.assertLessEqual(geometry["searchWidth"], 241, geometry)
                        if path is not None:
                            self.assertTrue(geometry["root"], geometry)
                            self.assertTrue(geometry["current"], geometry)
                        if path and "LongDirectory" in path:
                            self.assertTrue(geometry["folded"], geometry)
                            page.locator(".ui-breadcrumb-more").click()
                            page.locator(".ui-breadcrumb-menu").wait_for(state="visible")
                            page.keyboard.press("Escape")
                        self.assertEqual(geometry["actions"], 2 if path and path.startswith(("logs/", "results/")) else 0)
                        if width == 1920:
                            self.assertEqual(geometry["height"], 36, geometry)
                            fixed_positions.append((geometry["searchX"], geometry["fixedRight"]))
                if fixed_positions:
                    self.assertLessEqual(max(x for x, _ in fixed_positions) - min(x for x, _ in fixed_positions), 1)
                    self.assertLessEqual(max(y for _, y in fixed_positions) - min(y for _, y in fixed_positions), 1)
        finally:
            page.close()

    def test_file_type_badges_stay_in_their_column(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('test-suites', null)")
            page.locator('#suite-file-list').wait_for(state='visible')
            for width, height in ((1920, 1080), (1280, 720), (390, 844)):
                with self.subTest(width=width):
                    page.set_viewport_size({'width': width, 'height': height})
                    rows = page.evaluate("""() => {
                        const list = document.getElementById('suite-file-list');
                        const names = ['test-report.properties', 'art_libnativeloader_cts_test32',
                            '.gitignore', 'trailing.', 'a.' + 'longextension'.repeat(8),
                            'Sample.APK', 'archive.tar.gz', 'folder.name'];
                        list.replaceChildren(...names.map((name, i) => createSuiteFileRow({
                            name, path: name, type: i === 7 ? 'directory' : 'file',
                            is_apk: i === 5, size: 141
                        })));
                        const head = list.closest('.suite-file-table').querySelector('.suite-file-table-head');
                        const typeCol = [...head.children].find(el => el.textContent.trim() === '类型');
                        const sizeCol = [...head.children].find(el => el.textContent.trim() === '大小');
                        const bounds = typeCol.getBoundingClientRect();
                        return [...list.children].map(row => {
                            const badge = row.querySelector('.suite-file-type');
                            const size = row.querySelector('.suite-file-size');
                            const rect = badge.getBoundingClientRect();
                            const css = getComputedStyle(badge);
                            const sizeVisible = size.getClientRects().length > 0;
                            return {label: badge.textContent, title: badge.title,
                                contained: rect.left >= bounds.left - 1 && rect.right <= bounds.right + 1,
                                aligned: Math.abs(rect.left - bounds.left) <= 1,
                                sizeAligned: !sizeVisible || Math.abs(size.getBoundingClientRect().left
                                    - sizeCol.getBoundingClientRect().left) <= 1,
                                nonoverlap: !sizeVisible || rect.right <= size.getBoundingClientRect().left,
                                overflow: css.overflow, ellipsis: css.textOverflow,
                                clipped: badge.scrollWidth > badge.clientWidth + 1};
                        });
                    }""")
                    expected = ['PROPERTIES', '文件', '文件', '文件', 'LONGEXTENSION' * 8,
                                'APK', 'GZ', '目录']
                    self.assertEqual([row['label'] for row in rows], expected)
                    self.assertEqual([row['title'] for row in rows], expected)
                    for row in rows:
                        self.assertTrue(row['contained'] and row['aligned'], row)
                        self.assertTrue(row['sizeAligned'] and row['nonoverlap'], row)
                        self.assertEqual(row['overflow'], 'hidden', row)
                        self.assertEqual(row['ellipsis'], 'ellipsis', row)
                    self.assertTrue(rows[4]['clipped'], rows[4])
                    if width == 1920:
                        self.assertFalse(rows[0]['clipped'], rows[0])
        finally:
            page.close()

    def test_suite_file_actions_keep_full_labels_and_align_at_narrow_widths(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('test-suites', null)")
            page.locator('#suite-file-list').wait_for(state='visible')
            for width, height in ((1920, 1080), (1280, 720), (390, 844)):
                with self.subTest(width=width):
                    page.set_viewport_size({'width': width, 'height': height})
                    geometry = page.evaluate("""() => {
                        const list = document.getElementById('suite-file-list');
                        const original = state.suiteBrowser.currentPath;
                        state.suiteBrowser.currentPath = 'logs';
                        try {
                            list.replaceChildren(createSuiteFileRow({
                                type:'directory', name:'2026.12.01_10.00.00',
                                path:'logs/2026.12.01_10.00.00'
                            }));
                            const table = list.closest('.suite-file-table');
                            const group = list.querySelector('.ui-table-actions');
                            const bounds = group.getBoundingClientRect();
                            const head = table.querySelector('.suite-file-table-head > :last-child').getBoundingClientRect();
                            const row = list.querySelector('.suite-file-row').getBoundingClientRect();
                            table.scrollLeft = table.scrollWidth;
                            const viewport = table.getBoundingClientRect();
                            const last = group.lastElementChild.getBoundingClientRect();
                            return {
                                labels:[...group.children].map(button => button.textContent),
                                aligned:Math.abs(head.left - bounds.left) <= 1 && Math.abs(head.right - bounds.right) <= 1,
                                rowHeight:row.height,
                                pageOverflow:document.documentElement.scrollWidth - innerWidth,
                                canScrollToActions:last.right <= viewport.left + table.clientWidth + 1,
                                fits:[...group.children].every(button => {
                                    const rect = button.getBoundingClientRect();
                                    const currentGroup = group.getBoundingClientRect();
                                    const css = getComputedStyle(button);
                                    return rect.width >= parseFloat(css.getPropertyValue(
                                        button.dataset.busySize === 'plain' ? '--ui-action-width-plain' : '--ui-action-width-short')) - 1
                                        && rect.height >= parseFloat(css.getPropertyValue('--ui-control-height-dense')) - 1
                                        && rect.left >= currentGroup.left - 1 && rect.right <= currentGroup.right + 1
                                        && css.whiteSpace === 'nowrap'
                                        && button.scrollWidth <= button.clientWidth + 1;
                                }),
                            };
                        } finally { state.suiteBrowser.currentPath = original; }
                    }""")
                    self.assertEqual(geometry['labels'], ['下载', 'results', '报告分析', '分享链接'])
                    self.assertTrue(geometry['aligned'], geometry)
                    self.assertTrue(geometry['fits'], geometry)
                    self.assertTrue(geometry['canScrollToActions'], geometry)
                    self.assertAlmostEqual(geometry['rowHeight'], 36, delta=1)
                    self.assertLessEqual(geometry['pageOverflow'], 1, geometry)
        finally:
            page.close()

    def test_rapid_worker_switch_drops_stale_remote_refresh_and_list(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('test-suites', null)")
            page.wait_for_function("typeof switchSuiteWorker === 'function'")
            result = page.evaluate(
                """async () => {
                  const select = document.getElementById('suite-worker-select');
                  const originalApiCall = window.apiCall;
                  const originalOptions = select.innerHTML;
                  const originalValue = select.value;
                  const pending = new Map();
                  const abortedUrls = [];
                  const requestedUrls = [];

                  select.innerHTML = [
                    'ats-worker-controller',
                    'ats-worker-118',
                    'ats-worker-244',
                  ].map(id => `<option value="${id}">${id}</option>`).join('');
                  select.dataset.loaded = '1';

                  window.apiCall = (url, method = 'GET', _body = null, options = {}) => {
                    requestedUrls.push(`${method} ${url}`);
                    return new Promise((resolve, reject) => {
                      const entry = { resolve, reject, signal: options?.signal || null };
                      pending.set(`${method} ${url}`, entry);
                      options?.signal?.addEventListener('abort', () => {
                        abortedUrls.push(`${method} ${url}`);
                      }, { once: true });
                    });
                  };

                  try {
                    select.value = 'ats-worker-244';
                    const firstSwitch = switchSuiteWorker();
                    await Promise.resolve();

                    select.value = 'ats-worker-118';
                    const secondSwitch = switchSuiteWorker();
                    await Promise.resolve();

                    select.value = 'ats-worker-controller';
                    const thirdSwitch = switchSuiteWorker();
                    await Promise.resolve();

                    pending.get('GET /api/test/suites?force_refresh=1').resolve({
                      success: true,
                      suites: [{
                        tools_path: '/home/controller/android-cts-17/tools',
                        test_type: 'cts',
                        version: 'android-cts-17',
                        suite_key: 'cts-controller',
                      }],
                    });
                    await thirdSwitch;

                    // Resolve stale remote refresh calls AFTER controller already finished.
                    pending.get('POST /api/cluster/workers/ats-worker-244/refresh?inventory=suites')
                      .resolve({ success: true });
                    pending.get('POST /api/cluster/workers/ats-worker-118/refresh?inventory=suites')
                      .resolve({ success: true });
                    await Promise.all([firstSwitch, secondSwitch]);

                    const listText = document.getElementById('suite-browser-list').textContent;
                    const countText = document.getElementById('suite-browser-count').textContent;
                    return {
                      selectValue: select.value,
                      cacheWorkerId: _browserSuitesWorkerId,
                      listText,
                      countText,
                      abortedUrls,
                      staleClusterListRequested: requestedUrls.some(u => u.includes('/api/cluster/suites?worker_id=')),
                    };
                  } finally {
                    window.apiCall = originalApiCall;
                    select.innerHTML = originalOptions;
                    select.value = originalValue;
                  }
                }"""
            )
            self.assertEqual(result["selectValue"], "ats-worker-controller", result)
            self.assertEqual(result["cacheWorkerId"], "ats-worker-controller", result)
            self.assertIn("android-cts-17", result["listText"], result)
            self.assertEqual(result["countText"], "1", result)
            self.assertFalse(result["staleClusterListRequested"], result)
            self.assertIn(
                "POST /api/cluster/workers/ats-worker-244/refresh?inventory=suites",
                result["abortedUrls"],
                result,
            )
            self.assertIn(
                "POST /api/cluster/workers/ats-worker-118/refresh?inventory=suites",
                result["abortedUrls"],
                result,
            )
        finally:
            page.close()
