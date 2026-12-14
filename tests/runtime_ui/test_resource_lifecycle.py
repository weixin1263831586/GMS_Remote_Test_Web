"""Runtime leak checks for GmsResources across navigation, sub-tabs, modals, and auth switches."""

from __future__ import annotations

from tests.runtime_ui.harness import RuntimeUiHarness


class ResourceLifecycleTests(RuntimeUiHarness):
    def test_repeated_page_switches_keep_resource_counts_flat(self):
        page = self.new_page()
        page_errors = []
        page.on('pageerror', lambda err: page_errors.append(str(err)))
        try:
            self.goto_shell(page)
            page.evaluate("async () => { switchPage('websites'); await GmsPageLifecycle.ready; }")
            pages = page.evaluate("""() => Object.keys(PAGE_TITLES).filter(name =>
                !document.getElementById('page-' + name)?.querySelector('.embedded-frame-shell')
                && name !== 'desktop' && name !== 'terminal'
            )""")
            self.assertGreaterEqual(len(pages), 10)

            for name in pages:
                page.evaluate('async name => { switchPage(name); await GmsPageLifecycle.ready; }', name)
            page.evaluate("async () => { switchPage('websites'); await GmsPageLifecycle.ready; }")
            baseline = page.evaluate('() => GmsResources.counts()')

            snapshots = []
            for _ in range(3):
                for name in pages:
                    page.evaluate('async name => { switchPage(name); await GmsPageLifecycle.ready; }', name)
                    during = page.evaluate(
                        """name => {
                            const scope = GmsPageLifecycle.scopeFor(name);
                            const noop = () => {};
                            scope.timeout(noop, 60000);
                            scope.interval(noop, 60000);
                            scope.listen(window, 'resize', noop);
                            return GmsResources.counts();
                        }""",
                        name,
                    )
                    self.assertGreaterEqual(during['timers'], 1)
                    self.assertGreaterEqual(during['intervals'], 1)
                    self.assertGreaterEqual(during['listeners'], baseline['listeners'] + 1)
                page.evaluate("async () => { switchPage('websites'); await GmsPageLifecycle.ready; }")
                snapshots.append(page.evaluate('() => GmsResources.counts()'))
            after = snapshots[-1]
            self.assertEqual(
                {k: v for k, v in after.items() if k != 'timers'},
                {k: v for k, v in baseline.items() if k != 'timers'},
            )
            self.assertLessEqual(
                snapshots[2]['timers'],
                snapshots[1]['timers'],
                f'timer growth across snapshots={snapshots}, baseline={baseline}',
            )
            self.assertLessEqual(after['timers'], baseline['timers'] + 2, f'snapshots={snapshots}, baseline={baseline}')
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_repeated_subtab_switches_and_modals_keep_counts_flat(self):
        page = self.new_page()
        page_errors = []
        page.on('pageerror', lambda err: page_errors.append(str(err)))
        try:
            self.goto_shell(page)
            page.evaluate("async () => { switchPage('security-audit'); await GmsPageLifecycle.ready; }")
            audit_baseline = page.evaluate('() => GmsResources.counts()')
            for idx in range(15):
                view = ['logs', 'outbox', 'disk'][idx % 3]
                page.evaluate(
                    """async view => {
                        await switchSecurityAuditView(view);
                        const scope = GmsPageLifecycle.viewScopeFor('security-audit', view);
                        if (scope.disposed) throw new Error('expected live view scope: ' + view);
                        scope.timeout(() => {}, 60000);
                        scope.interval(() => {}, 60000);
                        scope.listen(document, 'keydown', () => {});
                    }""",
                    view,
                )
            page.evaluate("() => switchSecurityAuditView('logs')")
            audit_after = page.evaluate('() => GmsResources.counts()')
            self.assertEqual(
                {k: v for k, v in audit_after.items() if k != 'timers'},
                {k: v for k, v in audit_baseline.items() if k != 'timers'},
            )
            self.assertLessEqual(audit_after['timers'], audit_baseline['timers'] + 1)

            # AOA sub-tab toggling + Notes view switching must not leak timers/observers.
            page.evaluate("async () => { switchPage('notes'); await GmsPageLifecycle.ready; }")
            notes_baseline = page.evaluate('() => GmsResources.counts()')
            for _ in range(15):
                for view in ('personal', 'external', 'wiki'):
                    page.evaluate(
                        """view => {
                            GmsPageLifecycle.activateView('notes', view);
                            const scope = GmsPageLifecycle.viewScopeFor('notes', view);
                            scope.timeout(() => {}, 60000);
                            scope.interval(() => {}, 60000);
                            scope.listen(document, 'click', () => {});
                        }""",
                        view,
                    )
            page.evaluate("() => GmsPageLifecycle.activateView('notes', 'personal')")
            notes_after = page.evaluate('() => GmsResources.counts()')
            self.assertEqual(
                {k: v for k, v in notes_after.items() if k != 'timers'},
                {k: v for k, v in notes_baseline.items() if k != 'timers'},
            )
            self.assertLessEqual(notes_after['timers'], notes_baseline['timers'] + 1)

            # Confirm modal open/close cycles must release all keyboard trap listeners.
            modal_baseline = page.evaluate('() => GmsResources.counts()')
            modal_after = page.evaluate("""async () => {
                for (let round = 0; round < 30; round++) {
                    const p = showConfirmDialog('资源测试', '第 ' + round + ' 次');
                    await Promise.resolve();
                    document.getElementById('confirm-cancel-btn').click();
                    await p;
                }
                return GmsResources.counts();
            }""")
            self.assertEqual(modal_after, modal_baseline)
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_redmine_analysis_view_releases_observers_on_early_close(self):
        # 独立分析视图（analysis_view=1，也用作 agent 页 Redmine 分析 modal 的
        # iframe 文档）在参数无效时立即 closeView：注册到 document scope 的
        # MutationObserver 必须经 GmsResources 释放条目断开，计数不能虚增。
        # 除该 observer 外，此文档的常驻 observer 只有 dialog-frame 的两个。
        page = self.new_page()
        page_errors = []
        page.on('pageerror', lambda err: page_errors.append(str(err)))
        try:
            page.goto(
                f'{self.base_url}/redmine-agent?analysis_view=1&analysis_run_id=&analysis_issue_id=0',
                wait_until='domcontentloaded',
            )
            page.wait_for_function("() => Boolean(window.GmsResources) && document.readyState !== 'loading'")
            counts = page.evaluate('() => GmsResources.counts()')
            self.assertEqual(counts['observers'], 2, f'observers={counts}')
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()

    def test_redmine_analysis_view_aborts_its_loading_request_on_escape(self):
        page = self.new_page()
        request_path = '/api/redmine-agent/daily-brief/runs/fixture-run'
        page.route(f'**{request_path}', lambda route: None)
        try:
            with page.expect_request(f'**{request_path}'):
                page.goto(
                    f'{self.base_url}/redmine-agent?analysis_view=1&analysis_run_id=fixture-run&analysis_issue_id=42',
                    wait_until='domcontentloaded',
                )
            with page.expect_event('requestfailed', predicate=lambda request: request.url.endswith(request_path)):
                page.keyboard.press('Escape')
            self.assertEqual(page.locator('.daily-brief-analysis-overlay').count(), 0)
        finally:
            page.close()

    def test_standalone_workspace_subtabs_and_document_abort_release_all(self):
        page = self.new_page()
        page_errors = []
        page.on('pageerror', lambda err: page_errors.append(str(err)))
        try:
            page.goto(f'{self.base_url}/cluster', wait_until='domcontentloaded')
            page.wait_for_function("() => typeof selectClusterDashboardTab === 'function'")
            page.evaluate(
                "async () => { selectClusterDashboardTab('management', {persist: false}); await GmsEmbeddedWorkspace.ready; }"
            )
            baseline = page.evaluate('() => GmsResources.counts()')
            for round_idx in range(20):
                tab = 'management' if round_idx % 2 == 0 else 'dashboard'
                page.evaluate(
                    """tab => {
                        selectClusterDashboardTab(tab, {persist: false});
                        const vs = window.GmsEmbeddedWorkspace.viewScope(tab);
                        if (vs.disposed) throw new Error('expected live workspace view scope');
                        vs.timeout(() => {}, 60000);
                        vs.interval(() => {}, 60000);
                    }""",
                    tab,
                )
            page.evaluate("() => selectClusterDashboardTab('management', {persist: false})")
            after_tabs = page.evaluate('() => GmsResources.counts()')
            self.assertEqual(
                {k: v for k, v in after_tabs.items() if k != 'timers'},
                {k: v for k, v in baseline.items() if k != 'timers'},
            )
            self.assertLessEqual(after_tabs['timers'], baseline['timers'] + 1)

            # Account switch + document abort disposes every tracked resource cleanly to zero,
            # and a freshly authenticated document starts with bounded resource counts.
            created = page.request.post(
                f'{self.base_url}/api/auth/users',
                data={
                    'username': 'lifecycle-switch-user',
                    'password': 'LifecycleSwitch-2026!',
                    'role': 'user',
                },
            )
            self.assertTrue(created.ok, created.text())
            aborted_counts = page.evaluate("""() => {
                GmsDocumentAbort.abort();
                return {
                    disposed: GmsResources.document.disposed,
                    counts: GmsResources.counts(),
                };
            }""")
            self.assertTrue(aborted_counts['disposed'])
            self.assertEqual(
                aborted_counts['counts'],
                {
                    'timers': 0,
                    'intervals': 0,
                    'observers': 0,
                    'sockets': 0,
                    'frames': 0,
                    'listeners': 0,
                    'controllers': 0,
                    'scopes': 0,
                },
            )
            switched = page.request.post(
                f'{self.base_url}/api/auth/login',
                data={
                    'username': 'lifecycle-switch-user',
                    'password': 'LifecycleSwitch-2026!',
                },
            )
            self.assertTrue(switched.ok, switched.text())
            page.goto(f'{self.base_url}/cluster', wait_until='domcontentloaded')
            page.wait_for_function("() => typeof selectClusterDashboardTab === 'function'")
            reloaded = page.evaluate('() => GmsResources.counts()')
            self.assertEqual(
                {k: v for k, v in reloaded.items() if k != 'timers'},
                {k: v for k, v in baseline.items() if k != 'timers'},
            )
            self.assertLessEqual(reloaded['timers'], baseline['timers'] + 1)
            self.assert_no_page_errors(page_errors)
        finally:
            page.close()
