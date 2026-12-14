"""Disk audit refresh must visibly rescan and never queue duplicate reads."""

from tests.runtime_ui.harness import RuntimeUiHarness
from tests.runtime_ui.table_geometry import assert_table_content_centered


class DiskAuditRefreshTests(RuntimeUiHarness):
    def test_row_preview_selection_hover_and_keyboard_focus_use_shared_roles(self):
        """A default preview is not selected; keyboard and pointer use the same state."""
        page = self.new_page()
        try:
            page.set_viewport_size({"width": 1792, "height": 856})
            self.goto_shell(page)
            page.evaluate("switchPage('security-audit', null)")
            page.evaluate("""() => {
                document.getElementById('audit-main-view').style.display = 'none';
                document.getElementById('audit-outbox-panel').style.display = 'none';
                document.getElementById('audit-disk-panel').style.display = 'flex';
                diskArtifactAuditState.selectedId = '';
                diskArtifactAuditState.items = ['firmware', 'apk'].map(id => ({
                    id, name: id, location: 'data/' + id, group: '测试',
                    priority: '高', scope: 'Controller', cleanup: '条件清理',
                    bytes: 10, files: 1, directories: 1, present: true,
                    complete: true, status: 'scanned'
                }));
                diskArtifactAuditState.loaded = true;
                filterDiskArtifacts();
            }""")
            rows = page.locator('#audit-disk-table-body tr[data-artifact-id]')
            first, second = rows.nth(0), rows.nth(1)
            detail = page.locator('#audit-disk-detail')
            def color(row):
                return row.evaluate("row => getComputedStyle(row).backgroundColor")

            def token(name):
                return page.evaluate("""name => {
                    const node = document.createElement('div');
                    node.style.backgroundColor = 'var(' + name + ')';
                    document.body.append(node);
                    const value = getComputedStyle(node).backgroundColor;
                    node.remove();
                    return value;
                }""", name)

            hover, selected = token('--ui-row-hover-bg'), token('--ui-row-selected-bg')
            header = page.locator('.audit-disk-table thead th').first
            header_color = color(header)
            page.mouse.move(0, 0)
            normal = color(first)
            self.assertEqual(normal, color(second))
            self.assertNotIn(normal, (hover, selected))
            self.assertEqual(page.locator('#audit-disk-table-body tr[aria-selected="true"]').count(), 0)
            self.assertIn('firmware', detail.inner_text())
            first.hover()
            self.assertEqual(color(first), hover)
            page.mouse.move(0, 0)
            self.assertEqual(color(first), normal)
            second.click()
            self.assertEqual(second.get_attribute('aria-selected'), 'true')
            self.assertEqual(color(second), selected)
            self.assertIn('apk', detail.inner_text())
            page.mouse.move(0, 0)
            self.assertEqual(color(second), selected)
            second.click()
            page.mouse.move(0, 0)
            self.assertEqual(second.get_attribute('aria-selected'), 'false')
            self.assertEqual(color(second), normal)

            # Real keyboard navigation from the second row back to the first.
            page.keyboard.press('Shift+Tab')
            self.assertTrue(first.evaluate("row => row.matches(':focus-visible')"))
            self.assertEqual(first.evaluate("row => getComputedStyle(row).outlineStyle"), 'solid')
            self.assertEqual(color(first), normal)
            page.keyboard.press('Enter')
            self.assertEqual(first.get_attribute('aria-selected'), 'true')
            self.assertEqual(color(first), selected)
            page.keyboard.press('Escape')
            self.assertEqual(first.get_attribute('aria-selected'), 'false')
            self.assertEqual(color(first), normal)
            page.keyboard.press('Space')
            self.assertEqual(first.get_attribute('aria-selected'), 'true')
            # Rendering retains explicit selection only while it is visible.
            page.evaluate("filterDiskArtifacts()")
            self.assertEqual(first.get_attribute('aria-selected'), 'true')
            page.locator('#audit-disk-search').fill('apk')
            self.assertEqual(rows.count(), 1)
            self.assertEqual(rows.first.get_attribute('aria-selected'), 'false')
            page.locator('#audit-disk-search').fill('')
            self.assertEqual(rows.count(), 2)
            self.assertEqual(first.get_attribute('aria-selected'), 'false')
            self.assertEqual(color(header), header_color)
        finally:
            page.close()

    def test_default_disk_audit_details_fit_without_permanent_side_scrollbar(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('security-audit', null)")
            page.evaluate("""() => {
                document.getElementById('audit-main-view').style.display = 'none';
                document.getElementById('audit-outbox-panel').style.display = 'none';
                document.getElementById('audit-disk-panel').style.display = 'flex';
                diskArtifactAuditState.items = [{
                    id: 'firmware', name: '固件分片暂存',
                    scope: 'Controller', bytes: 184 * 1024 * 1024,
                    location: 'uploads/gms_firmware_uploads', group: '固件', priority: '高',
                    aged_bytes: 0, aged_files: 0, files: 1, directories: 1,
                    older_7d_bytes: 0, older_30d_bytes: 0, older_90d_bytes: 0,
                    cleanup: '条件清理', age_days: 1, present: true,
                    complete: true, status: 'scanned',
                    description: '成功烧写后清理，失败分片依赖后续上传或过期回收',
                    breakdown: [{type: '.img', files: 1, bytes: 184 * 1024 * 1024}],
                }];
                diskArtifactAuditState.loaded = true;
                filterDiskArtifacts();
            }""")
            for width, height in ((1912, 914), (1792, 856)):
                with self.subTest(viewport=(width, height)):
                    page.set_viewport_size({"width": width, "height": height})
                    layout = page.evaluate("""() => {
                        const side = document.querySelector('#audit-disk-panel .audit-side-panels');
                        const details = side.querySelectorAll('details');
                        const rect = side.getBoundingClientRect();
                        const row = document.querySelector('#audit-disk-table-body tr[data-artifact-id]');
                        const scanValue = side.querySelector('#audit-disk-scan-cost');
                        const scanLabel = scanValue.previousElementSibling;
                        const bounds = node => node.getBoundingClientRect();
                        const notes = side.querySelector('.audit-notes-list');
                        return {
                            gutter: getComputedStyle(side).scrollbarGutter,
                            overflow: getComputedStyle(side).overflowY,
                            hasScrollbar: side.scrollHeight > side.clientHeight + 1,
                            count: side.querySelectorAll(':scope > .audit-side-card').length,
                            notesVisible: details.length === 0 && bounds(notes).height > 0,
                            scanValueAligned: Math.abs(bounds(scanValue).left - bounds(scanLabel).left) <= 2
                                && bounds(scanValue).top >= bounds(scanLabel).bottom - 1,
                            metricsStacked: [...side.querySelectorAll('.audit-disk-fact-half')].every(node => {
                                const [label, value] = node.children;
                                return Math.abs(bounds(label).left - bounds(value).left) <= 2
                                    && bounds(value).top >= bounds(label).bottom - 1;
                            }),
                            fullWidthCategoryFacts: [...side.querySelectorAll('#audit-disk-detail > div:not(.audit-disk-breakdown-grid):not(.audit-disk-fact-half)')]
                                .every(node => bounds(node).width >= bounds(node.parentElement).width * 0.85),
                            grouped: Array.from(side.querySelectorAll('#audit-disk-detail .audit-disk-section-title'), node => node.textContent),
                            paired: [...side.querySelectorAll('.audit-disk-fact-half')].filter(node =>
                                bounds(node).width < bounds(node.parentElement).width * 0.6).length,
                            clippedCards: [...side.querySelectorAll(':scope > .audit-side-card')].filter(card =>
                                card.scrollHeight > card.clientHeight + 1).length,
                            cellWidths: Array.from(row.cells, cell => bounds(cell).width),
                            noEvidenceDisclosure: !side.querySelector('.audit-disk-extra'),
                            categoryEvidenceVisible: !!side.querySelector(
                                '#audit-disk-detail .audit-disk-breakdown-grid > div'
                            )?.getClientRects().length,
                            scanEvidenceVisible: !!side.querySelector(
                                '.audit-mail-facts #audit-disk-scan-cost'
                            )?.getClientRects().length,
                            lastBottom: side.lastElementChild.getBoundingClientRect().bottom,
                            bottom: rect.bottom,
                            evidencePreserved: side.textContent.includes('184.0 MiB')
                                && side.textContent.includes('.img')
                                && side.textContent.includes('Windows Source')
                                && side.textContent.includes('禁止仅凭文件年龄清理'),
                        };
                    }""")
                    assert_table_content_centered(self, page.locator('.audit-disk-table'), min_cells=12)
                    self.assertEqual(layout["gutter"], "auto", layout)
                    self.assertEqual(layout["overflow"], "auto", layout)
                    self.assertEqual(layout["count"], 3, layout)
                    self.assertTrue(layout["notesVisible"], layout)
                    self.assertTrue(layout["scanValueAligned"], layout)
                    self.assertTrue(layout["metricsStacked"], layout)
                    self.assertTrue(layout["fullWidthCategoryFacts"], layout)
                    self.assertEqual(layout["grouped"], ["占用统计", "文件类型占用（前 6 项）"], layout)
                    self.assertEqual(layout["paired"], 8, layout)
                    self.assertEqual(layout["clippedCards"], 0, layout)
                    self.assertTrue(all(width >= 60 for width in layout["cellWidths"]), layout)
                    self.assertTrue(layout["noEvidenceDisclosure"], layout)
                    self.assertTrue(layout["categoryEvidenceVisible"], layout)
                    self.assertTrue(layout["scanEvidenceVisible"], layout)
                    self.assertTrue(layout["evidencePreserved"], layout)
                    self.assertFalse(layout["hasScrollbar"], layout)
                    self.assertLessEqual(layout["lastBottom"], layout["bottom"] + 1, layout)
        finally:
            page.close()

    def test_disk_sidebar_cards_scroll_instead_of_clipping_content(self):
        """Disk details and scan scope retain complete text at constrained heights."""
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("() => switchPage('security-audit', null)")
            page.wait_for_function(
                "() => document.getElementById('page-security-audit').classList.contains('active')"
            )
            page.evaluate(
                """() => {
                    document.getElementById('audit-main-view').style.display = 'none';
                    document.getElementById('audit-outbox-panel').style.display = 'none';
                    document.getElementById('audit-disk-panel').style.display = 'flex';
                    const detail = document.getElementById('audit-disk-detail');
                    // Populate long details without making a network or device request.
                    for (let i = 0; i < 35; i++) {
                        const row = document.createElement('div');
                        const label = document.createElement('span');
                        const value = document.createElement('strong');
                        label.textContent = '追加分类属性 ' + i;
                        value.textContent = '较长的只读分类审计说明与完整路径 ' + i;
                        row.append(label, value);
                        detail.appendChild(row);
                    }
                }"""
            )
            for width, height in ((1912, 914), (1440, 720)):
                with self.subTest(viewport=(width, height)):
                    page.set_viewport_size({"width": width, "height": height})
                    geometry = page.evaluate(
                        """() => {
                            const root = document.getElementById('audit-disk-panel');
                            const side = root.querySelector('.audit-side-panels');
                            const cards = Array.from(side.querySelectorAll(':scope > .audit-side-card'));
                            const table = root.querySelector('.audit-disk-table-panel .audit-table-wrap');
                            const scrolled = side.scrollHeight > side.clientHeight + 1;
                            const styles = cards.map(card => ({
                                shrink: getComputedStyle(card).flexShrink,
                                client: card.clientHeight,
                                scroll: card.scrollHeight,
                            }));
                            side.scrollTop = side.scrollHeight;
                            const sideRect = side.getBoundingClientRect();
                            const notesRect = cards[cards.length - 1].getBoundingClientRect();
                            return {
                                sideOverflow: getComputedStyle(side).overflowY,
                                tableOverflow: getComputedStyle(table.querySelector('table.ui-table--scroll-rows > tbody') || table).overflowY,
                                scrollable: scrolled,
                                scrollTop: side.scrollTop,
                                notesBottom: notesRect.bottom,
                                sideBottom: sideRect.bottom,
                                cardSizes: styles,
                                cardCount: cards.length,
                            };
                        }"""
                    )
                    self.assertEqual(geometry["sideOverflow"], "auto", geometry)
                    self.assertEqual(geometry["tableOverflow"], "auto", geometry)
                    self.assertEqual(geometry["cardCount"], 3, geometry)
                    self.assertTrue(geometry["scrollable"], geometry)
                    self.assertGreater(geometry["scrollTop"], 0, geometry)
                    self.assertLessEqual(
                        geometry["notesBottom"], geometry["sideBottom"] + 2, geometry
                    )
                    for card in geometry["cardSizes"]:
                        self.assertEqual(card["shrink"], "0", geometry)
                        self.assertLessEqual(card["scroll"] - card["client"], 1, geometry)
        finally:
            page.close()

    def test_refresh_bypasses_cache_and_has_visible_loading_feedback(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof loadDiskArtifactAudit === 'function'")
            result = page.evaluate(
                """async () => {
                    const previous = window.apiCall;
                    const previousAuth = state.authRequired;
                    const calls = [];
                    state.authRequired = false;
                    window.apiCall = (url, ...rest) =>
                        url.startsWith('/api/security-audit/disk-artifacts?')
                            ? new Promise(resolve => calls.push({url, resolve}))
                            : previous(url, ...rest);
                    const payload = bytes => ({
                        data: {
                            generated_at: new Date().toISOString(),
                            readonly: true, cache_hit: false,
                            summary: {
                                measured_bytes: bytes, controller_data_bytes: bytes,
                                local_worker_bytes: 0, aged_bytes: 0,
                                attention_categories: 1, scanned_categories: 1,
                                incomplete_categories: 0, scan_seconds: 4.3,
                                visited_entries: 8,
                                disk: {free_bytes: 1024, used_bytes: 2048}
                            },
                            items: [{
                                id: 'apk', name: 'APK 原包与反编译',
                                location: 'data/apk_uploads', group: 'APK',
                                scope: 'Controller', cleanup: '任务配额',
                                priority: '高', age_days: 30, description: '测试样本',
                                bytes, files: 2, directories: 1,
                                aged_bytes: 0, aged_files: 0,
                                older_7d_bytes: 0, older_30d_bytes: 0,
                                older_90d_bytes: 0, present: true,
                                status: 'scanned', complete: true,
                                breakdown: [{type: '.java', bytes, files: 2}],
                            }]
                        }
                    });
                    try {
                        const button = document.getElementById('audit-disk-refresh-btn');
                        const initialWidth = button.getBoundingClientRect().width;
                        const initialSummary = document.getElementById('audit-disk-scanned-at').textContent;
                        const first = loadDiskArtifactAudit(true);
                        const firstBusy = button.disabled
                            && button.textContent.includes('扫描中')
                            && button.getAttribute('aria-busy') === 'true'
                            && button.getBoundingClientRect().width === initialWidth
                            && document.getElementById('audit-disk-scanned-at').textContent === initialSummary;
                        const rejected = await loadDiskArtifactAudit(true);
                        const noDuplicate = rejected === false && calls.length === 1;
                        calls[0].resolve(payload(2048));
                        await first;
                        const firstValue = document.getElementById('audit-disk-bytes')
                            .textContent;
                        const firstDone = !button.disabled
                            && button.textContent.includes('刷新')
                            && button.getBoundingClientRect().width === initialWidth;
                        const second = loadDiskArtifactAudit(true);
                        const secondBusy = button.disabled;
                        calls[1].resolve(payload(4096));
                        await second;
                        const secondValue = document.getElementById('audit-disk-bytes')
                            .textContent;
                        const rowExists = document.querySelectorAll(
                            '#audit-disk-table-body tr[data-artifact-id=apk]').length === 1;
                        const details = document.getElementById('audit-disk-detail')
                            .textContent;
                        return {
                            firstBusy, noDuplicate, firstDone, secondBusy,
                            firstValue, secondValue,
                            requests: calls.map(item => item.url),
                            rowExists, typeBreakdown: details.includes('.java'),
                            footer: document.getElementById('audit-disk-scan-cost')
                                .textContent,
                            complete: document.getElementById('audit-disk-covered')
                                .textContent,
                            refreshed: document.getElementById('audit-disk-scanned-at')
                                .textContent.includes('实盘扫描'),
                        };
                    } finally {
                        window.apiCall = previous;
                        state.authRequired = previousAuth;
                    }
                }"""
            )
            self.assertTrue(result["firstBusy"], result)
            self.assertTrue(result["noDuplicate"], result)
            self.assertTrue(result["firstDone"], result)
            self.assertTrue(result["secondBusy"], result)
            self.assertEqual(result["firstValue"], "2.0 KiB")
            self.assertEqual(result["secondValue"], "4.0 KiB")
            self.assertEqual(len(result["requests"]), 2)
            self.assertTrue(all("refresh=true" in url for url in result["requests"]))
            self.assertTrue(result["rowExists"], result)
            self.assertTrue(result["typeBreakdown"], result)
            self.assertEqual(result["footer"], "4.3 秒")
            self.assertEqual(result["complete"], "1 / 1 类")
            self.assertTrue(result["refreshed"], result)
        finally:
            page.close()

    def test_size_sort_and_attention_card_filter_follow_count_semantics(self):
        """Sorted bytes stay numeric; KPI shows only high-priority nonzero rows."""
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof toggleDiskAttentionFilter === 'function'")
            result = page.evaluate(
                """async () => {
                    const previous = window.apiCall;
                    const previousAuth = state.authRequired;
                    state.authRequired = false;
                    const specimen = (id, bytes, priority) => ({
                        id, name: id, location: 'data/' + id, group: '测试',
                        scope: 'Controller', cleanup: '按策略',
                        priority, bytes, files: bytes ? 1 : 0,
                        directories: 1, description: '', complete: true,
                        status: 'scanned', present: true,
                    });
                    const items = [
                        specimen('high9', 9, '高'),
                        specimen('high40', 40, '高'),
                        specimen('medium100', 100, '中'),
                        specimen('high20', 20, '高'),
                        specimen('high0', 0, '高'),
                        specimen('high15', 15, '高'),
                    ];
                    const payload = {
                        data: {
                            generated_at: new Date().toISOString(),
                            readonly: true, cache_hit: false,
                            items, summary: {
                                measured_bytes: 184, attention_categories: 4,
                                controller_data_bytes: 184, local_worker_bytes: 0,
                                aged_bytes: 0, scanned_categories: 6,
                                incomplete_categories: 0, scan_seconds: 1.2,
                                visited_entries: 11, disk: {free_bytes: 0, used_bytes: 184},
                            },
                        },
                    };
                    window.apiCall = (url, ...args) =>
                        url.startsWith('/api/security-audit/disk-artifacts?')
                            ? Promise.resolve(payload)
                            : previous(url, ...args);
                    const ids = () => Array.from(document.querySelectorAll(
                        '#audit-disk-table-body tr[data-artifact-id]'),
                        row => row.dataset.artifactId);
                    try {
                        await loadDiskArtifactAudit(true);
                        const original = ids();
                        const sortButton = document.getElementById('audit-disk-size-sort');
                        sortButton.click();
                        const descending = ids();
                        const descendingState = document.getElementById(
                            'audit-disk-size-heading').getAttribute('aria-sort');
                        sortButton.click();
                        const ascending = ids();
                        const ascendingState = document.getElementById(
                            'audit-disk-size-heading').getAttribute('aria-sort');
                        const attention = document.getElementById(
                            'audit-disk-attention-card');
                        attention.click();
                        const focusRows = ids();
                        const focusCount = document.getElementById('audit-disk-count')
                            .textContent;
                        const pressed = attention.getAttribute('aria-pressed');
                        attention.click();
                        const restored = ids();
                        const unpressed = attention.getAttribute('aria-pressed');
                        attention.click();
                        const priority = document.getElementById('audit-disk-priority');
                        priority.value = '中';
                        priority.dispatchEvent(new Event('change', {bubbles: true}));
                        return {
                            original, descending, ascending, descendingState,
                            ascendingState, focusRows, focusCount, pressed,
                            restored, unpressed, manualRows: ids(),
                            manualUnpressed: attention.getAttribute('aria-pressed'),
                            columnWidth: document.querySelector(
                                '.audit-disk-table thead th:first-child').style.width,
                        };
                    } finally {
                        window.apiCall = previous;
                        state.authRequired = previousAuth;
                    }
                }"""
            )
            self.assertEqual(result["columnWidth"], "220px")
            self.assertEqual(result["original"], [
                "high9", "high40", "medium100", "high20", "high0", "high15",
            ])
            self.assertEqual(result["descending"], [
                "medium100", "high40", "high20", "high15", "high9", "high0",
            ])
            self.assertEqual(result["ascending"], [
                "high0", "high9", "high15", "high20", "high40", "medium100",
            ])
            self.assertEqual(result["descendingState"], "descending")
            self.assertEqual(result["ascendingState"], "ascending")
            self.assertEqual(result["focusRows"], [
                "high9", "high15", "high20", "high40",
            ])
            self.assertEqual(result["focusCount"], "4 / 6 类")
            self.assertEqual(result["pressed"], "true")
            self.assertEqual(len(result["restored"]), 6)
            self.assertEqual(result["unpressed"], "false")
            self.assertEqual(result["manualRows"], ["medium100"])
            self.assertEqual(result["manualUnpressed"], "false")
        finally:
            page.close()
