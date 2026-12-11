"""File search must keep the newest browser query and respect explicit clearing."""

from tests.runtime_ui.harness import RuntimeUiHarness


class SuiteBrowserSearchRaceTests(RuntimeUiHarness):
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
