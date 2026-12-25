"""Shared presentation preserves identity, device targeting and responsive geometry."""

import json
import os
from pathlib import Path

from tests.runtime_ui.harness import RuntimeUiHarness, expect
from tests.runtime_ui.table_geometry import assert_table_content_centered


class RuntimeUiFoundationsTests(RuntimeUiHarness):
    def capture(self, page, name):
        directory = os.getenv('GMS_UI_PREVIEW_DIR')
        if directory:
            target = Path(directory)
            target.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(target / f'{name}.png'))

    def test_aoa_profile_and_file_browser_times_use_local_timezone(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            cdp = page.context.new_cdp_session(page)
            for zone, expected in (
                ('Asia/Shanghai', '2026-12-02 07:59:58'),
                ('UTC', '2026-12-01 23:59:58'),
                ('America/Los_Angeles', '2026-12-01 15:59:58'),
                ('Asia/Tokyo', '2026-12-02 08:59:58'),
                ('Asia/Kolkata', '2026-12-02 05:29:58'),
            ):
                with self.subTest(zone=zone):
                    cdp.send('Emulation.setTimezoneOverride', {'timezoneId': zone})
                    result = page.evaluate("""() => {
                        const picker = document.getElementById('aoa-replay-profile');
                        picker.replaceChildren(new Option('时间测试', 'time-test'));
                        aoaPanelState.profiles = [{
                            id: 'time-test', name: '时间测试', commands: [],
                            updated_at: '2026-12-01T23:59:58Z',
                        }];
                        aoaProfileSelectionChanged();
                        const data = {generated_at: '2026-12-01T23:59:58Z'};
                        return {
                            profile: document.getElementById('aoa-profile-summary').textContent,
                            file: formatFileBrowserDate(1796169598),
                            report: buildWeeklyReportMarkdown(data),
                            source: data.generated_at,
                        };
                    }""")
                    self.assertIn('更新 ' + expected[:16], result['profile'])
                    self.assertEqual(result['file'], expected[:16])
                    self.assertIn('**生成时间**：' + expected, result['report'])
                    self.assertEqual(result['source'], '2026-12-01T23:59:58Z')
        finally:
            page.close()

    def test_data_table_headers_fill_right_edge_without_unused_scrollbar_gutter(self):
        """A table may scroll when needed but must not reserve an empty gutter."""
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width in (1912, 1792, 1440):
                page.set_viewport_size({"width": width, "height": 856})
                for name, selector in (
                    ("devices", "#devices-main-view .devices-table-wrap"),
                    ("users", "#users-main-view .users-table-wrap"),
                ):
                    page.evaluate("(pageName) => switchPage(pageName, null)", name)
                    host = page.locator(selector)
                    expect(host).to_be_visible()
                    layout = host.evaluate("""host => {
                        const table = host.querySelector('table');
                        const last = table.tHead.rows[0].lastElementChild;
                        const box = host.getBoundingClientRect();
                        const style = getComputedStyle(host);
                        const borderRight = parseFloat(style.borderRightWidth) || 0;
                        return {
                            gutter: style.scrollbarGutter,
                            overflowY: host.scrollHeight > host.clientHeight + 1,
                            overflowX: host.scrollWidth > host.clientWidth + 1,
                            headerGap: box.right - borderRight - last.getBoundingClientRect().right,
                            reserved: host.offsetWidth - host.clientWidth
                                - (parseFloat(style.borderLeftWidth) || 0) - borderRight,
                        };
                    }""")
                    with self.subTest(page=name, width=width):
                        self.assertEqual(layout["gutter"], "auto", layout)
                        if not layout["overflowY"] and not layout["overflowX"]:
                            self.assertAlmostEqual(layout["reserved"], 0, delta=1, msg=layout)
                            self.assertAlmostEqual(layout["headerGap"], 0, delta=1.5, msg=layout)
                        if width == 1912:
                            # Removing the permanent gutter must not disable
                            # native scrolling when the table genuinely overflows.
                            overflow = host.evaluate("""host => {
                                const old = {height: host.style.height, minHeight: host.style.minHeight,
                                             flex: host.style.flex, top: host.scrollTop};
                                host.style.minHeight = '0px';
                                host.style.height = '48px';
                                host.style.flex = '0 0 48px';
                                host.scrollTop = host.scrollHeight;
                                const result = {
                                    canScroll: host.scrollHeight > host.clientHeight + 1,
                                    moved: host.scrollTop > 0,
                                    gutter: getComputedStyle(host).scrollbarGutter,
                                };
                                Object.assign(host.style, {
                                    height: old.height, minHeight: old.minHeight, flex: old.flex
                                });
                                host.scrollTop = old.top;
                                return result;
                            }""")
                            self.assertTrue(overflow["canScroll"], overflow)
                            self.assertTrue(overflow["moved"], overflow)
                            self.assertEqual(overflow["gutter"], "auto", overflow)
        finally:
            page.close()

    def test_native_table_scrollbar_track_starts_below_header_without_changing_cells(self):
        """Check native table geometry and the actual painted scrollbar lane."""
        from io import BytesIO

        from PIL import Image

        page = self.new_page()
        try:
            self.goto_shell(page)
            page.set_viewport_size({"width": 1440, "height": 900})
            for name, selector in (
                ("api-docs", ".api-docs-table"),
                ("security-audit", ".audit-log-table"),
                ("devices", ".device-management-table"),
                ("users", ".users-table"),
            ):
                with self.subTest(workspace=name):
                    page.evaluate("(name) => switchPage(name, null)", name)
                    table = page.locator(f"#page-{name} {selector}")
                    expect(table).to_be_visible()
                    table.evaluate("""table => {
                        const host = table.parentElement.cloneNode(false);
                        host.id = 'native-table-track-fixture';
                        host.style.cssText = 'position:fixed;left:140px;top:150px;'
                            + 'width:1100px;height:260px;min-height:0;max-height:260px;'
                            + 'overflow:auto;z-index:99999;border:0;padding:0;';
                        const sample = table.cloneNode(false);
                        sample.removeAttribute('id');
                        sample.style.width = '100%';
                        const colgroup = table.querySelector(':scope > colgroup');
                        if (colgroup) sample.append(colgroup.cloneNode(true));
                        sample.append(table.tHead.cloneNode(true));
                        sample.querySelectorAll('[id]').forEach(node => node.removeAttribute('id'));
                        const body = sample.createTBody();
                        for (let i = 0; i < 50; i++) {
                            const row = body.insertRow();
                            for (let c = 0; c < sample.tHead.rows[0].cells.length; c++)
                                row.insertCell().textContent = 'Record ' + i + ' / ' + c;
                        }
                        const group = body.insertRow().insertCell();
                        group.colSpan = sample.tHead.rows[0].cells.length;
                        group.textContent = 'Full width record';
                        host.append(sample);
                        table.parentElement.parentElement.append(host);
                    }""")
                    host = page.locator("#native-table-track-fixture")
                    try:
                        result = host.evaluate("""host => {
                            const table = host.querySelector('table');
                            const head = table.tHead;
                            const row = table.tBodies[0].rows[0];
                            const box = element => element.getBoundingClientRect();
                            const h = box(head);
                            return {
                                display: getComputedStyle(table).display,
                                cellDisplay: getComputedStyle(row.cells[0]).display,
                                gutter: getComputedStyle(host).scrollbarGutter,
                                headerHeight: h.height,
                                headerTop: h.top - box(host).top,
                                columnError: Math.max(...Array.from(head.rows[0].cells,
                                    (cell, i) => Math.abs(box(cell).width - box(row.cells[i]).width))),
                                spanWidth: box(table.tBodies[0].rows[50].cells[0]).width,
                                tableWidth: box(table).width,
                                scrollbarWidth: host.offsetWidth - host.clientWidth,
                                overflow: host.scrollHeight > host.clientHeight + 1,
                                headerColor: getComputedStyle(head.rows[0].cells[0]).backgroundColor,
                            };
                        }""")
                        self.assertEqual(result["display"], "table", result)
                        self.assertEqual(result["cellDisplay"], "table-cell", result)
                        self.assertEqual(result["gutter"], "auto", result)
                        self.assertTrue(result["overflow"], result)
                        self.assertAlmostEqual(result["headerHeight"], 36, delta=1, msg=result)
                        self.assertLessEqual(result["columnError"], 1, result)
                        self.assertAlmostEqual(result["spanWidth"], result["tableWidth"], delta=2, msg=result)
                        # Overlay-scrollbar/headless environments need not reserve a
                        # lane. For classic scrollbars, inspect the rendered pixels
                        # instead of treating a CSS declaration as visual proof.
                        if result["scrollbarWidth"] >= 4:
                            page.mouse.move(0, 0)
                            image = Image.open(BytesIO(host.screenshot(scale="css"))).convert("RGB")
                            rgb = tuple(int(part.strip()) for part in
                                        result["headerColor"][4:-1].split(","))
                            x = image.width - result["scrollbarWidth"] // 2
                            for y in (8, 16, 24):
                                self.assertEqual(image.getpixel((x, y)), rgb,
                                                 (name, result, x, y))
                        scroll = host.evaluate("""host => {
                            const head = host.querySelector('thead');
                            const top = head.getBoundingClientRect().top;
                            host.scrollTop = 180;
                            return {moved: host.scrollTop,
                                headDelta: head.getBoundingClientRect().top - top};
                        }""")
                        self.assertGreater(scroll["moved"], 0, scroll)
                        self.assertAlmostEqual(scroll["headDelta"], 0, delta=1, msg=scroll)
                    finally:
                        host.evaluate("host => host.remove()")
        finally:
            page.close()

    def test_shell_data_tables_share_header_and_row_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width in (1912, 1440, 960):
                page.set_viewport_size({'width': width, 'height': 914})
                samples = page.evaluate("""() => {
                    const selectors = [
                        ['users', '.users-table'], ['users', '.agent-token-table'],
                        ['users', '.sdk-source-table'], ['devices', '.device-management-table'],
                        ['reports', '.list-table'], ['api-docs', '.api-docs-table'],
                        ['security-audit', '.audit-log-table'],
                        ['security-audit', '.audit-mail-table'],
                        ['security-audit', '.audit-disk-table'], ['notes', '.kb-source-table'],
                    ];
                    const roots = [...document.querySelectorAll('.main-container > .page-content')];
                    const previous = roots.map(node => node.classList.contains('active'));
                    const results = [];
                    try {
                        for (const [name, selector] of selectors) {
                            const root = document.getElementById('page-' + name);
                            roots.forEach(node => node.classList.toggle('active', node === root));
                            const original = root.querySelector(selector);
                            const host = original?.parentElement || root;
                            const test = original ? original.cloneNode(false) : document.createElement('table');
                            test.removeAttribute('id');
                            if (!original) test.className = 'list-table kb-source-table';
                            test.style.width = '100%';
                            const head = original?.tHead?.cloneNode(true) || test.createTHead();
                            if (!head.rows.length) {
                                const row = head.insertRow();
                                for (const label of ['名称', '网址', '版本', '索引', '状态', '操作']) {
                                    const th = document.createElement('th');
                                    th.textContent = label;
                                    row.append(th);
                                }
                            }
                            if (head.parentNode !== test) test.append(head);
                            const body = test.createTBody();
                            const row = body.insertRow();
                            for (let i = 0; i < head.rows[0].cells.length; i++) {
                                const cell = row.insertCell();
                                if (i === head.rows[0].cells.length - 1) {
                                    const button = document.createElement('button');
                                    button.className = 'btn-xs';
                                    button.textContent = '编辑';
                                    cell.append(button);
                                } else cell.textContent = '数据';
                            }
                            const restore = [];
                            try {
                                for (let node = host; node && node !== document.body; node = node.parentElement) {
                                    if (getComputedStyle(node).display === 'none') {
                                        restore.push([node, node.getAttribute('style')]);
                                        node.style.setProperty('display', 'block', 'important');
                                    }
                                }
                                host.append(test);
                                let groupHeight = null;
                                if (selector === '.device-management-table') {
                                    const group = body.insertRow(0);
                                    group.className = 'device-group-row';
                                    const cell = group.insertCell();
                                    cell.colSpan = row.cells.length;
                                    cell.innerHTML = '<div class="device-group-header">Worker</div>';
                                    groupHeight = group.getBoundingClientRect().height;
                                }
                                const centerOffset = cell => {
                                    const bounds = cell.getBoundingClientRect();
                                    const button = cell.querySelector('button');
                                    const range = document.createRange();
                                    range.selectNodeContents(cell);
                                    const content = button ? button.getBoundingClientRect() : range.getBoundingClientRect();
                                    return content.height ? (content.top + content.bottom - bounds.top - bounds.bottom) / 2 : 0;
                                };
                                results.push({
                                    centerOffsets: [...head.rows[0].cells, ...row.cells].map(centerOffset),
                                    headerTheme: [...head.rows[0].cells].every(cell => {
                                        const style = getComputedStyle(cell);
                                        return style.backgroundColor === 'rgb(43, 38, 55)' && style.color === 'rgb(255, 255, 255)' && style.backgroundImage === 'none';
                                    }),
                                    groupHeight,
                                    name: selector,
                                    header: head.rows[0].getBoundingClientRect().height,
                                    row: row.getBoundingClientRect().height,
                                    middle: [...row.cells].every(cell => getComputedStyle(cell).verticalAlign === 'middle'),
                                    padding: [...head.rows[0].cells, ...row.cells].every(cell => {
                                        const style = getComputedStyle(cell);
                                        return style.paddingTop === '2px' && style.paddingBottom === '2px';
                                    }),
                                });
                            } finally {
                                test.remove();
                                for (const [node, style] of restore.reverse()) {
                                    if (style === null) node.removeAttribute('style');
                                    else node.setAttribute('style', style);
                                }
                            }
                        }
                        const suites = document.getElementById('page-test-suites');
                        roots.forEach(node => node.classList.toggle('active', node === suites));
                        const host = document.createElement('div');
                        host.className = 'suite-file-table';
                        host.innerHTML = '<div class="suite-file-table-head">文件名称</div><div class="suite-file-row">文件</div>';
                        suites.append(host);
                        try {
                            results.push({
                                headerTheme: getComputedStyle(host.firstElementChild).backgroundColor === 'rgb(43, 38, 55)' && getComputedStyle(host.firstElementChild).color === 'rgb(255, 255, 255)',
                                name: 'suite-file-table',
                                actionHeading: getComputedStyle(
                                    suites.querySelector('.suite-file-table-head [role="columnheader"]:last-child')
                                ).textAlign,
                                header: host.firstElementChild.getBoundingClientRect().height,
                                row: host.lastElementChild.getBoundingClientRect().height,
                                middle: getComputedStyle(host.lastElementChild).alignItems === 'center',
                                padding: [...host.children].every(cell => {
                                    const style = getComputedStyle(cell);
                                    return style.paddingTop === '2px' && style.paddingBottom === '2px';
                                }),
                            });
                        } finally { host.remove(); }
                    } finally {
                        roots.forEach((node, index) => node.classList.toggle('active', previous[index]));
                    }
                    return results;
                }""")
                self.assertEqual(len(samples), 11, samples)
                for item in samples:
                    with self.subTest(width=width, table=item['name']):
                        self.assertAlmostEqual(item['header'], 36, delta=1, msg=str(item))
                        self.assertAlmostEqual(item['row'], 36, delta=1, msg=str(item))
                        self.assertTrue(item['middle'], item)
                        self.assertTrue(item['padding'], item)
                        self.assertTrue(item['headerTheme'], item)
                        for offset in item.get('centerOffsets', []):
                            self.assertLessEqual(abs(offset), 3, item)
                        if item['name'] == 'suite-file-table':
                            self.assertEqual(item['actionHeading'], 'center', item)
                        if item.get('groupHeight') is not None:
                            self.assertAlmostEqual(item['groupHeight'], 36, delta=1, msg=str(item))
        finally:
            page.close()

    def test_cluster_native_scrollbar_activates_shared_base_and_insets_vertical_track(self):
        """Standalone Cluster must not rely on Shell's global scrollbar styles."""
        from io import BytesIO

        from PIL import Image

        page = self.new_page()
        try:
            self.goto_shell(page)
            page.goto(self.base_url + "/cluster", wait_until="domcontentloaded")
            for body_id in ("devices", "jobs", "library", "suites"):
                with self.subTest(table=body_id):
                    page.evaluate("""bodyId => {
                        const original = document.getElementById(bodyId).closest('table');
                        const host = original.parentElement.cloneNode(false);
                        host.id = 'cluster-scrollbar-fixture';
                        host.style.cssText = 'position:fixed;left:20px;top:20px;width:640px;'
                            + 'height:240px;overflow:auto;z-index:99999;border:0;'
                            + 'padding:0;max-height:none;';
                        const table = original.cloneNode(false);
                        table.removeAttribute('id');
                        table.style.minWidth = '900px';
                        table.append(original.tHead.cloneNode(true));
                        const body = table.createTBody();
                        for (let i = 0; i < 60; i++) {
                            const row = body.insertRow();
                            for (let c = 0; c < table.tHead.rows[0].cells.length; c++)
                                row.insertCell().textContent = 'Record ' + i + ' / ' + c;
                        }
                        host.append(table);
                        document.body.append(host);
                    }""", body_id)
                    host = page.locator("#cluster-scrollbar-fixture")
                    try:
                        result = host.evaluate("""host => {
                            const table = host.querySelector('table');
                            return {
                                baseWidth: getComputedStyle(host, '::-webkit-scrollbar').width,
                                baseHeight: getComputedStyle(host, '::-webkit-scrollbar').height,
                                width: host.offsetWidth - host.clientWidth,
                                height: host.offsetHeight - host.clientHeight,
                                tableDisplay: getComputedStyle(table).display,
                                cellDisplay: getComputedStyle(table.tBodies[0].rows[0].cells[0]).display,
                                headerColor: getComputedStyle(table.tHead.rows[0].cells[0]).backgroundColor,
                                verticalOverflow: host.scrollHeight > host.clientHeight,
                                horizontalOverflow: host.scrollWidth > host.clientWidth,
                            };
                        }""")
                        self.assertEqual(result["baseWidth"], "8px", result)
                        self.assertEqual(result["baseHeight"], "8px", result)
                        self.assertEqual(result["tableDisplay"], "table", result)
                        self.assertEqual(result["cellDisplay"], "table-cell", result)
                        self.assertTrue(result["verticalOverflow"], result)
                        self.assertTrue(result["horizontalOverflow"], result)
                        if result["width"] >= 4:
                            page.mouse.move(0, 0)
                            image = Image.open(BytesIO(host.screenshot(scale="css"))).convert("RGB")
                            rgb = tuple(int(part.strip()) for part in
                                        result["headerColor"][4:-1].split(","))
                            x = image.width - result["width"] // 2
                            for y in (8, 16, 24):
                                self.assertEqual(image.getpixel((x, y)), rgb,
                                                 (body_id, result, x, y))
                        moved = host.evaluate("""host => {
                            host.scrollTop = 100;
                            host.scrollLeft = 100;
                            return [host.scrollTop, host.scrollLeft];
                        }""")
                        self.assertTrue(all(value > 0 for value in moved), moved)
                    finally:
                        host.evaluate("host => host.remove()")
        finally:
            page.close()

    def test_independent_workspaces_use_shared_table_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for route in ('/gerrit-dashboard', '/redmine-agent', '/cluster',
                          '/automation', '/gms-update-center'):
                page.goto(self.base_url + route, wait_until='domcontentloaded')
                for width, height in ((1792, 856), (1280, 720), (800, 720)):
                    with self.subTest(route=route, width=width):
                        page.set_viewport_size({'width': width, 'height': height})
                        page.evaluate("""route => {
                            const table = document.createElement('table');
                            table.id = 'standalone-table-alignment';
                            table.className = route === '/redmine-agent' || route === '/gerrit-dashboard'
                                ? 'dept-table' : 'ui-table';
                            table.innerHTML = '<thead><tr><th>名称</th><th>状态</th><th>选择</th><th>操作</th></tr></thead>'
                                + '<tbody><tr><td>数据</td><td><span class="ui-status">正常</span></td>'
                                + '<td><input type="checkbox"></td><td><button class="btn-xs">编辑</button></td></tr></tbody>';
                            table.style.cssText = 'position:fixed;top:100px;left:0;width:600px';
                            document.body.append(table);
                        }""", route)
                        table = page.locator('#standalone-table-alignment')
                        try:
                            samples = assert_table_content_centered(self, table, min_cells=8)
                            self.assertTrue(all(abs(cell["rowHeight"] - 36) <= 1 for cell in samples), samples)
                            result = table.evaluate("""table => ({
                                headerAlignment: [...table.tHead.rows[0].cells].map(cell => getComputedStyle(cell).textAlign),
                                headerTheme: [...table.tHead.rows[0].cells].every(cell => {
                                    const style = getComputedStyle(cell);
                                    return style.backgroundColor === 'rgb(43, 38, 55)' && style.color === 'rgb(255, 255, 255)' && style.backgroundImage === 'none';
                                })
                            })""")
                            self.assertTrue(result['headerTheme'], result)
                            if route in ('/redmine-agent', '/gerrit-dashboard'):
                                self.assertEqual(result['headerAlignment'], ['left'] * 4, result)
                        finally:
                            table.evaluate('table => table.remove()')
        finally:
            page.close()

    def test_user_management_table_actions_use_shared_sizes_at_all_widths(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                const original = window.apiCall;
                const source = {source_id:'action-fixture', provider:'ssh_git',
                    ssh_username:'fixture', ssh_host:'fixture.invalid', android_version:'Android17'};
                window.apiCall = async (path, ...args) => {
                    if (path === '/api/auth/agent-tokens') return {tokens:[{
                        id:'agt_action_fixture', name:'action-fixture', scopes:['devices.read'],
                        allowed_workers:'*', allowed_devices:'*', owner_user_id:'ui-admin',
                        expires_at:'2099-01-01T00:00:00Z'
                    }]};
                    if (path === '/api/sdk/sources') return {data:{sources:[source]}};
                    if (path.startsWith('/api/sdk/manage/sources?')) return {data:{sources:[{
                        ...source, verify_state:'pending'
                    }]}};
                    return original(path, ...args);
                };
            }""")
            page.evaluate("switchPage('users', null)")
            for tab, selector, count in (
                ('#agent-access-tab', '#agent-access-tokens .ui-table-actions button', 1),
                ('#sdk-config-tab', '#agent-sdk-sources-tbody .ui-table-actions button', 2),
            ):
                page.set_viewport_size({'width': 1920, 'height': 1080})
                page.locator(tab).click()
                buttons = page.locator(selector)
                expect(buttons).to_have_count(count)
                for width, height in ((1920,1080), (1280,720), (390,844)):
                    with self.subTest(tab=tab, width=width):
                        page.set_viewport_size({'width':width, 'height':height})
                        samples = buttons.evaluate_all("""nodes => nodes.map(button => {
                            const group = button.parentElement;
                            const cell = button.closest('td');
                            const style = getComputedStyle(button);
                            const measure = () => {
                                const rect = button.getBoundingClientRect();
                                const bounds = cell.getBoundingClientRect();
                                const range = document.createRange();
                                range.selectNodeContents(button);
                                return {width:rect.width,height:rect.height,
                                    fits:rect.left >= bounds.left - 1 && rect.right <= bounds.right + 1
                                        && button.scrollWidth <= button.clientWidth + 1,
                                    singleLine:range.getClientRects().length === 1};
                            };
                            const label = button.textContent;
                            const before = measure();
                            setActionButtonBusy(button, true, label + '中');
                            const during = measure();
                            const busy = button.disabled;
                            setActionButtonBusy(button, false);
                            const after = measure();
                            return {before,during,after,busy,
                                restored:button.textContent === label && !button.disabled,
                                expectedWidth:parseFloat(style.getPropertyValue('--ui-action-width-short')),
                                expectedHeight:parseFloat(style.getPropertyValue('--ui-control-height-dense')),
                                gap:parseFloat(getComputedStyle(group).columnGap),
                                expectedGap:parseFloat(style.getPropertyValue('--ui-spacing-xs')),
                                nowrap:style.whiteSpace === 'nowrap',
                                danger:button.classList.contains('btn-danger')};
                        })""")
                        for item in samples:
                            self.assertTrue(item['busy'] and item['restored'] and item['nowrap'], item)
                            self.assertAlmostEqual(item['gap'], item['expectedGap'], delta=1)
                            for state in ('before', 'during', 'after'):
                                self.assertAlmostEqual(item[state]['width'], item['expectedWidth'], delta=1)
                                self.assertAlmostEqual(item[state]['height'], item['expectedHeight'], delta=1)
                                self.assertTrue(item[state]['fits'] and item[state]['singleLine'], item)
                        self.assertEqual([item['danger'] for item in samples],
                                         [True] if count == 1 else [False, True])
        finally:
            page.close()

    def test_shared_action_busy_state_preserves_compact_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""async () => {
                const host = document.createElement('div');
                host.style.cssText = 'position:fixed;top:10px;left:10px;display:flex;gap:6px';
                document.body.append(host);
                const make = (size, html) => {
                    const button = document.createElement('button');
                    button.className = 'btn-xs';
                    button.dataset.busySize = size;
                    button.innerHTML = html;
                    host.append(button);
                    return button;
                };
                const plain = make('short', '查询');
                const icon = make('icon', GmsUi.icon('refresh') + ' 刷新');
                const long = make('long', GmsUi.icon('refresh') + ' 全量同步');
                const records = [];
                try {
                    for (const [button, label, max] of [[plain, '查询中', 70],
                            [icon, '刷新中', 86], [long, '同步中', 96]]) {
                        const markup = button.innerHTML;
                        const before = button.getBoundingClientRect();
                        const iconNode = button.querySelector('.ui-icon');
                        setActionButtonBusy(button, true, label);
                        const during = button.getBoundingClientRect();
                        const busy = button.disabled && button.getAttribute('aria-busy') === 'true';
                        const matches = button.textContent.trim() === (iconNode ? '🔄 ' : '') + label;
                        const preserved = button.querySelector('.ui-icon') === iconNode && (!iconNode || iconNode.textContent === '🔄');
                        const fits = button.scrollWidth <= button.clientWidth + 1;
                        setActionButtonBusy(button, false);
                        const after = button.getBoundingClientRect();
                        records.push({
                            busy, matches, preserved, fits, compact: before.width <= max,
                            same: before.width === during.width && during.width === after.width
                                && before.height === during.height && during.height === after.height,
                            restored: button.innerHTML === markup && !button.disabled
                                && button.getAttribute('aria-busy') === null,
                        });
                    }
                    let finishFirst, finishSecond;
                    const first = withActionButtonBusy(icon, '刷新中', () => new Promise(resolve => { finishFirst = resolve; }));
                    const second = withActionButtonBusy(icon, '刷新中', () => new Promise(resolve => { finishSecond = resolve; }));
                    finishFirst();
                    await first;
                    const overlapping = icon.disabled && icon.getAttribute('aria-busy') === 'true';
                    finishSecond();
                    await second;
                    const settled = !icon.disabled && icon.textContent.trim() === '🔄 刷新';
                    try {
                        await withActionButtonBusy(plain, '查询中', async () => { throw new Error('failed'); });
                    } catch (_) {}
                    return {records, overlapping, settled, failureRestored: !plain.disabled && plain.textContent === '查询'};
                } finally {
                    host.remove();
                }
            }""")
            for record in result['records']:
                self.assertTrue(all(record.values()), record)
            self.assertTrue(result['overlapping'], result)
            self.assertTrue(result['settled'], result)
            self.assertTrue(result['failureRestored'], result)
        finally:
            page.close()

    def test_refresh_emoji_in_static_and_dynamic_workspaces(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""() => {
                const selectors = [
                    '#refresh-devices-btn',
                    '#page-desktop .host-workspace-refresh-btn',
                    '#page-terminal .host-workspace-refresh-btn',
                    '[data-click="refreshCurrentDirectory"]',
                ];
                const staticIcons = selectors.map(selector => {
                    const button = document.querySelector(selector);
                    const icon = button?.querySelector('.ui-icon--emoji, .test-action-icon');
                    return icon?.textContent === '🔄' && icon.getAttribute('aria-hidden') === 'true'
                        && !button.querySelector('svg use[href$="#refresh"]');
                });
                const root = document.createElement('div');
                root.className = 'host-workspace-surface';
                root.innerHTML = hostWorkspaceEmptyView(0) + hostTerminalEmptyView(0)
                    + hostTerminalEmptyView(0, 'adb');
                document.body.append(root);
                try {
                    const busy = [...root.querySelectorAll('.host-pane-placeholder-busy .ui-icon--emoji')];
                    return {staticIcons, busy: busy.map(icon => ({
                        glyph: icon.textContent,
                        animation: getComputedStyle(icon).animationName,
                        font: getComputedStyle(icon).fontFamily,
                    }))};
                } finally { root.remove(); }
            }""")
            self.assertEqual(result['staticIcons'], [True] * 4)
            self.assertEqual(len(result['busy']), 3)
            for icon in result['busy']:
                self.assertEqual(icon['glyph'], '🔄')
                self.assertEqual(icon['animation'], 'host-pane-rotate')
                self.assertIn('Emoji', icon['font'])
        finally:
            page.close()

    def test_original_navigation_icons_match_page_titles(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            differences = page.evaluate("""() => [...document.querySelectorAll('.sidebar-item')].flatMap(item => {
                const title = document.querySelector(`#page-${item.dataset.page} .page-header-row .section-title`);
                if (!title) return [];
                const nav = item.querySelector('.sidebar-icon');
                const navImage = nav.querySelector('img');
                const titleImage = title.querySelector('img.section-title-icon, img.page-title-icon');
                if (navImage) return navImage.getAttribute('src') === titleImage?.getAttribute('src') ? [] : [item.dataset.page];
                const navUse = nav.querySelector('svg use');
                if (navUse) {
                    const titleUse = title.querySelector('.page-title-icon svg use, .section-title-icon svg use');
                    return titleUse?.getAttribute('href') === navUse.getAttribute('href') ? [] : [item.dataset.page];
                }
                return nav.textContent.trim() === title.querySelector('.page-title-icon')?.textContent.trim()
                    && !nav.querySelector('svg') ? [] : [item.dataset.page];
            })""")
            self.assertEqual(differences, [])
        finally:
            page.close()

    def test_file_picker_buttons_display_colored_folders(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            self.assertEqual(
                page.locator('#page-test button[data-click="browseRemoteFile"][data-a0="retry"] .test-action-icon').inner_text(),
                '📁',
            )
            self.assertEqual(page.locator('#gsi-modal button[data-click="browseLocalFileForGsiScript"]').inner_text(), '服务器')
            self.assertEqual(page.locator('#gsi-modal button[data-click="browseLocalFileForGsiSystem"]').inner_text(), '服务器')
            page.evaluate('selectReportSource()')
            self.assertEqual(
                page.locator('#report-source-modal button[data-click="selectReportFolder"] .report-choice-folder-icon').inner_text(),
                '📁',
            )
            page.evaluate('closeReportSourceModal()')
        finally:
            page.close()

    def test_test_page_actions_preserve_colorful_semantic_icons(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            data = page.evaluate(r"""() => {
                const root = document.querySelector('#page-test');
                const actions = [...root.querySelectorAll(
                    '.adb-button-frame button, .vnc-button-frame button, .vpn-btn-frame button'
                )];
                return actions.map(button => {
                    const use = button.querySelector('svg.ui-icon > use');
                    const svg = use?.closest('svg');
                    const emoji = button.querySelector('.test-action-icon');
                    const icon = emoji || svg;
                    return {
                        label: button.textContent.replace(emoji?.textContent || '', '').trim(),
                        disabled: button.disabled,
                        symbol: use?.getAttribute('href')?.split('#')[1] || null,
                        emoji: emoji?.textContent.trim() || null,
                        decorative: !!icon && icon.getAttribute('aria-hidden') === 'true',
                        color: icon ? getComputedStyle(icon).color : null,
                        labelColor: getComputedStyle(button).color,
                        width: icon?.getBoundingClientRect().width || 0,
                    };
                });
            }""")
            self.assertGreaterEqual(len(data), 20)
            plain_labels = {'复制部署命令'}
            self.assertTrue(all(item['decorative'] and item['width'] > 5 for item in data
                                if item['label'] not in plain_labels), data)
            for item in data:
                if item['label'] in plain_labels:
                    self.assertEqual(item['width'], 0, item)
                    self.assertIsNone(item['emoji'], item)
            icons = {item['label']: item for item in data}
            for label, glyph in {
                '刷新设备': '🔄', '全选设备': '✅', '恢复出厂': '🧹',
                'Remount': '⚡',
                '连接WiFi': '🛜', '锁定设备': '🔒', '解锁设备': '🔓',
                '烧写固件': '🔥', '烧写 GSI': '🔥', '启动 VNC': '🚀',
                '亮屏解锁': '📲', '设备投屏': '📺', 'ADB 接入': '🔌', 'USB/IP': '📱',
            }.items():
                self.assertEqual(icons[label]['emoji'], glyph, (label, data))
            self.assertIsNone(icons['Remount']['symbol'])
            self.assertEqual(icons['重启设备']['symbol'], 'power')
            self.assertGreater(icons['重启设备']['width'], 5)
            self.assertNotEqual(icons['重启设备']['color'],
                                icons['重启设备']['labelColor'])
            # The device toolbar uses color Emoji plus the red power symbol,
            # so no SVG color requirement remains for the other action rows.
            self.assertEqual(icons['Remount']['emoji'], '⚡')
        finally:
            page.close()

    def test_test_device_action_toolbar_is_one_row_without_label_clipping(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width, height in ((1920, 1080), (1792, 856), (1600, 900), (1440, 900), (1200, 800), (390, 844)):
                with self.subTest(width=width):
                    page.set_viewport_size({'width': width, 'height': height})
                    metrics = page.evaluate("""async () => {
                        await document.fonts.ready;
                        const root = document.querySelector('#page-test');
                        const canvas = root.querySelector('.device-canvas').getBoundingClientRect();
                        const bars = [...root.querySelectorAll('.adb-button-frame, .vnc-button-frame')];
                        return bars.map(bar => {
                            const buttons = [...bar.querySelectorAll('button')];
                            const rects = buttons.map(button => button.getBoundingClientRect());
                            const gap = parseFloat(getComputedStyle(bar).columnGap);
                            return {
                                actionCount: buttons.length,
                                toolbarWidth: bar.clientWidth,
                                contentWidth: bar.scrollWidth,
                                gap,
                                widths: rects.map(rect => rect.width),
                                heights: rects.map(rect => rect.height),
                                iconGaps: buttons.filter(button => button.querySelector('.test-action-icon, .reboot-icon, svg.ui-icon')).map(button => ({
                                    gap: parseFloat(getComputedStyle(button).columnGap),
                                    margin: parseFloat(getComputedStyle(button.querySelector('.test-action-icon, .reboot-icon, svg.ui-icon')).marginRight),
                                })),
                                leftInset: rects[0].left - canvas.left,
                                rightInset: canvas.right - rects.at(-1).right,
                                wrapping: rects.some(rect => Math.abs(rect.top - rects[0].top) > 1),
                                truncated: buttons.filter(button => button.scrollWidth > button.clientWidth + 1)
                                    .map(button => [button.dataset.click, button.clientWidth, button.scrollWidth]),
                            };
                        });
                    }""")
                    adb, vnc = metrics
                    self.assertEqual(adb['actionCount'], 11, metrics)
                    self.assertEqual(vnc['actionCount'], 6, metrics)
                    self.assertEqual(len(adb['iconGaps']), 11, metrics)
                    self.assertEqual(len(vnc['iconGaps']), 6, metrics)
                    self.assertAlmostEqual(adb['gap'], vnc['gap'], delta=.1)
                    expected = max(82 if width <= 768 else 76, (adb['toolbarWidth'] - 10 * adb['gap']) / 11)
                    for bar in metrics:
                        self.assertFalse(bar['wrapping'], (width, metrics))
                        self.assertFalse(bar['truncated'], (width, metrics))
                        for icon in bar['iconGaps']:
                            self.assertAlmostEqual(icon['gap'], 2, delta=.1)
                            self.assertAlmostEqual(icon['margin'], 0, delta=.1)
                        self.assertAlmostEqual(bar['leftInset'], 0, delta=1)
                        for actual in bar['widths']:
                            self.assertAlmostEqual(actual, expected, delta=.2)
                    if adb['toolbarWidth'] >= 11 * (82 if width <= 768 else 76) + 10 * adb['gap']:
                        self.assertAlmostEqual(adb['rightInset'], 0, delta=1)
                        self.assertLessEqual(adb['contentWidth'], adb['toolbarWidth'] + 1)
                    else:
                        self.assertGreater(adb['contentWidth'], adb['toolbarWidth'])
                    if width in (1920, 1792):
                        self.capture(page, f'test-adb-toolbar-single-row-{width}')
        finally:
            page.close()

    def test_test_console_compact_layout_gives_more_space_to_logs(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width, height in ((1792, 856), (1440, 900)):
                with self.subTest(width=width):
                    page.set_viewport_size({'width': width, 'height': height})
                    metrics = page.evaluate("""() => {
                        const root = document.querySelector('#page-test');
                        const rect = selector => root.querySelector(selector).getBoundingClientRect();
                        const progress = root.querySelector('.upload-frame .progress-container');
                        const adbButtons = [...root.querySelectorAll('.adb-button-frame button')];
                        return {
                            headers: ['.adb-frame > .page-title-row',
                                      '.control-frame > .section-title',
                                      '.log-frame-header'].map(x => rect(x).height),
                            canvasHeight: rect('.device-canvas').height,
                            logTop: rect('.log-frame').top,
                            middleTop: rect('.middle-row').top,
                            panelGap: rect('.control-frame').left - rect('.adb-frame').right,
                            topGap: rect('.middle-row').top - rect('.input-container').bottom,
                            bottomGap: rect('.log-frame').top - rect('.middle-row').bottom,
                            logHeight: rect('.log-text').height,
                            // The log header and content share a single border.
                            logHeaderBorderBottom: getComputedStyle(
                                root.querySelector('.log-frame-header')
                            ).borderBottomWidth,
                            logContentBorderTop: getComputedStyle(
                                root.querySelector('#log-tab-system .log-text')
                            ).borderTopWidth,
                            logHeaderBottom: rect('.log-frame-header').bottom,
                            logContentTop: rect('#log-tab-system .log-text').top,
                            deviceButtons: adbButtons.length,
                            progressDisplay: getComputedStyle(progress).display,
                        };
                    }""")
                    self.assertEqual(metrics['headers'], [24, 24, 24], metrics)
                    for gap in ('panelGap', 'topGap', 'bottomGap'):
                        self.assertAlmostEqual(metrics[gap], 6, delta=.5, msg=str(metrics))
                    self.assertAlmostEqual(metrics['canvasHeight'], 90, delta=.5, msg=str(metrics))
                    self.assertEqual(metrics['deviceButtons'], 11, metrics)
                    self.assertEqual(metrics['progressDisplay'], 'none', metrics)
                    self.assertLess(metrics['logTop'] - metrics['middleTop'], 275, metrics)
                    self.assertGreater(metrics['logHeight'], 150, metrics)
                    self.assertEqual(metrics['logHeaderBorderBottom'], '0px', metrics)
                    self.assertEqual(metrics['logContentBorderTop'], '1px', metrics)
                    self.assertGreaterEqual(metrics['logContentTop'], metrics['logHeaderBottom'])
                    self.assertLessEqual(metrics['logContentTop'] - metrics['logHeaderBottom'], 4, metrics)
                    if width == 1792:
                        self.capture(page, 'test-console-compact-logs')
            progress = page.locator('#drop-zone .progress-container')
            info = page.locator('#progress-info')
            for width, height in ((1920, 1080), (1792, 856), (1280, 720)):
                page.set_viewport_size({'width': width, 'height': height})
                geometry = """() => [
                    document.querySelector('#drop-zone'),
                    document.querySelector('#upload-test-host-btn'),
                    ...document.querySelectorAll('#page-test .test-btn-frame button'),
                    document.querySelector('#page-test .log-frame')
                ].map(node => {
                    const {x, y, width, height} = node.getBoundingClientRect();
                    return [x, y, width, height];
                })"""
                baseline = page.evaluate(geometry)
                self.assertEqual(baseline[0][3], 24, baseline)
                self.assertEqual(baseline[1][3], 24, baseline)
                self.assertEqual(baseline[0][1], baseline[1][1], baseline)
                self.assertFalse(progress.is_visible())
                for percent, tone, label in (
                    (0, 'active', '准备上传'),
                    (1, 'active', '上传中... 1.0% (51.4 MB/5.02 GB) 9.2 MB/s'),
                    (13, 'active', '上传中... 13.0% (673.42 MB/5.02 GB) 63.72 MB/s'),
                    (50, 'active', '上传中 50.0%'),
                    (68, 'active', '上传中... 68.0% (3.39 GB/5.02 GB) 56.8 MB/s'),
                    (65, 'warning', '上传中断于 65.0%'),
                    (99, 'active', '固件下载 99.0%'),
                    (100, 'success', '上传完成 (5.02 GB)'),
                    (0, 'danger', '上传失败：' + 'long-firmware-filename-' * 20),
                ):
                    with self.subTest(width=width, percent=percent, tone=tone):
                        page.evaluate("args => setFileProgress(...args)", [percent, label, tone])
                        self.assertTrue(progress.is_visible())
                        self.assertEqual(page.evaluate(geometry), baseline)
                        self.assertTrue(progress.evaluate("""e => {
                            const track = e.querySelector('.progress-bar');
                            const fill = e.querySelector('.progress-fill');
                            const label = e.querySelector('.progress-info');
                            const zone = e.closest('.drop-zone');
                            const bar = track.getBoundingClientRect();
                            const text = label.getBoundingClientRect();
                            const style = getComputedStyle(label);
                            const canvas = document.createElement('canvas');
                            canvas.width = canvas.height = 1;
                            const ctx = canvas.getContext('2d');
                            const luminance = color => {
                                ctx.clearRect(0, 0, 1, 1);
                                ctx.fillStyle = color;
                                ctx.fillRect(0, 0, 1, 1);
                                return [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3)
                                    .map(value => value / 255)
                                    .map(value => value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4)
                                    .reduce((sum, value, i) => sum + value * [.2126, .7152, .0722][i], 0);
                            };
                            const ratio = (a, b) => (Math.max(a, b) + .05) / (Math.min(a, b) + .05);
                            const fg = luminance(style.color);
                            const bg = luminance(getComputedStyle(track).backgroundColor);
                            const active = luminance(getComputedStyle(fill).backgroundColor);
                            return zone.contains(track) && !track.contains(label)
                                && text.left >= bar.left && text.right <= bar.right
                                && style.whiteSpace === 'nowrap' && style.textOverflow === 'ellipsis'
                                && label.title === label.textContent && Number(style.zIndex) > 0
                                && getComputedStyle(zone.querySelector('.drop-zone-text')).visibility === 'hidden'
                                && ratio(fg, bg) >= 4.5 && ratio(fg, active) >= 4.5
                                && ratio(active, bg) >= 3
                                && (zone.getAttribute('aria-disabled') === 'true') === (fill.dataset.tone === 'active');
                        }"""))
                page.evaluate("clearFileProgress()")
                self.assertFalse(progress.is_visible())
                self.assertEqual(page.evaluate(geometry), baseline)
            page.evaluate("updateProgressBar(65, '', '固件下载')")
            self.assertTrue(page.locator('#upload-progress').is_visible())
            self.assertRegex(info.get_attribute('title') or '', r'^固件下载 65\.0% · \d{2}:\d{2}$')
            page.evaluate("updateProgressBar(100, '', '固件下载')")
            self.assertRegex(info.get_attribute('title') or '', r'^固件下载 100\.0% · 耗时 \d{2}:\d{2}$')
            self.assertTrue(page.evaluate("""() => {
                const old = setFileProgress(100, '上传完成', 'success');
                setFileProgress(25, '固件下载 25%');
                return !clearFileProgress(old) && isFileProgressBusy();
            }"""))
            page.evaluate("clearFileProgress()")
        finally:
            page.close()

    def test_analysis_embedded_upload_tracks_use_dense_control_height(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width, height in ((1920, 1080), (1280, 720), (1024, 768)):
                page.set_viewport_size({'width': width, 'height': height})
                for name, track_id in (('apk-analysis', 'apk-upload-progress'),
                                       ('report-analysis', 'report-upload-progress')):
                    with self.subTest(width=width, page=name):
                        page.evaluate("(name) => switchPage(name, null)", name)
                        track = page.locator('#' + track_id)
                        track.wait_for(state='attached')
                        metrics = track.evaluate("""track => {
                            const zone = track.closest('.analysis-upload-surface');
                            const fill = track.querySelector('.progress-fill');
                            const before = zone.getBoundingClientRect();
                            const priorOpacity = track.style.opacity;
                            const priorWidth = fill.style.width;
                            const priorHidden = track.getAttribute('aria-hidden');
                            track.style.opacity = '1';
                            track.setAttribute('aria-hidden', 'false');
                            fill.style.width = '50%';
                            const active = zone.getBoundingClientRect();
                            const bar = track.getBoundingClientRect();
                            const result = {
                                height: bar.height,
                                fillHeight: fill.getBoundingClientRect().height,
                                stable: before.height === active.height && before.width === active.width,
                                contained: bar.top >= active.top && bar.bottom <= active.bottom
                            };
                            track.style.opacity = priorOpacity;
                            fill.style.width = priorWidth;
                            track.setAttribute('aria-hidden', priorHidden);
                            return result;
                        }""")
                        self.assertEqual(metrics['height'], 24, metrics)
                        self.assertEqual(metrics['fillHeight'], 24, metrics)
                        self.assertTrue(metrics['stable'], metrics)
                        self.assertTrue(metrics['contained'], metrics)
        finally:
            page.close()

    def test_device_list_shows_three_rows_then_scrolls_more_devices(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width, height in ((1792, 856), (1440, 900), (390, 844)):
                with self.subTest(width=width):
                    page.set_viewport_size({'width': width, 'height': height})
                    result = page.evaluate("""async () => {
                        await document.fonts.ready;
                        const canvas = document.getElementById('device-canvas');
                        const list = document.getElementById('device-list-left');
                        canvas.classList.remove('device-canvas-empty');
                        const statuses = ['online', 'fastboot', 'loader', 'offline',
                            'unauthorized', 'unresponsive', 'usb_only', 'online', 'online'];
                        const populate = count => {
                            list.replaceChildren(...Array.from({length: count}, (_, index) =>
                                buildDeviceItemEl({
                                    deviceId: 'TEST-' + index,
                                    displaySerial: 'TEST-' + index,
                                    status: statuses[index % statuses.length],
                                    selectable: index % 9 !== 8,
                                    isLocked: index % 9 === 8,
                                    lockedBy: 'other-user',
                                    transport: index % 9 === 6 ? 'adb_proxy' : 'local_usb',
                                    adbProxySourceWorkerId: 'worker-test'
                                })));
                            list.scrollTop = 0;
                        };
                        populate(12);
                        const columns = getComputedStyle(list).gridTemplateColumns.split(' ').length;
                        const fixed = canvas.getBoundingClientRect().height;
                        populate(5);
                        const fiveHeight = canvas.getBoundingClientRect().height;
                        populate(columns * 3);
                        const threeRowsScroll = list.scrollHeight - list.clientHeight;
                        const threeRowsHeight = canvas.getBoundingClientRect().height;
                        populate(columns * 4);
                        const cards = [...list.querySelectorAll('.device-item')];
                        const positions = cards.map(el => el.getBoundingClientRect());
                        const bottom = list.getBoundingClientRect().bottom;
                        const before = {
                            columns, fixed, fiveHeight, threeRowsHeight, threeRowsScroll,
                            heights: positions.map(r => r.height),
                            contentFits: cards.every(card => [...card.children].every(child =>
                                child.getBoundingClientRect().top >= card.getBoundingClientRect().top + 1
                                && child.getBoundingClientRect().bottom <= card.getBoundingClientRect().bottom - 1)),
                            scrollHeight: list.scrollHeight,
                            clientHeight: list.clientHeight,
                            overflow: getComputedStyle(list).overflowY,
                            thirdBottom: positions[columns * 3 - 1].bottom,
                            fourthTop: positions[columns * 3].top,
                            viewportBottom: bottom,
                        };
                        list.scrollTop = list.scrollHeight;
                        return {
                            ...before,
                            scrollTop: list.scrollTop,
                            lastBottom: cards.at(-1).getBoundingClientRect().bottom,
                            visibleBottom: list.getBoundingClientRect().bottom,
                        };
                    }""")
                    if width == 1792:
                        self.assertEqual(result['columns'], 3, result)
                    # The viewport is three dense (24px) rows plus the canvas
                    # insets and the two 1px borders.
                    for key in ('fixed', 'fiveHeight', 'threeRowsHeight'):
                        self.assertAlmostEqual(result[key], 90, delta=.5, msg=str(result))
                    self.assertLessEqual(result['threeRowsScroll'], 2, result)
                    self.assertTrue(all(abs(h - 24) < .5 for h in result['heights']), result)
                    self.assertTrue(result['contentFits'], result)
                    self.assertLessEqual(result['thirdBottom'], result['viewportBottom'] + .5, result)
                    self.assertGreaterEqual(result['fourthTop'], result['viewportBottom'] + 3, result)
                    self.assertGreater(result['scrollHeight'], result['clientHeight'], result)
                    self.assertEqual(result['overflow'], 'auto', result)
                    self.assertGreater(result['scrollTop'], 0, result)
                    self.assertLessEqual(result['lastBottom'], result['visibleBottom'] + 1, result)
                    if width == 1792:
                        self.capture(page, 'test-three-device-rows-scroll')
        finally:
            page.close()

    def test_suite_refresh_and_test_toggle_have_requested_icons_and_bounds(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            suite = page.locator('#refresh-suites-btn')
            self.assertEqual(suite.inner_text().strip(), '刷新套件')
            self.assertEqual(suite.locator('svg, .test-action-icon').count(), 0)
            states = (
                (False, False, False, '开始测试', 'btn-primary', False),
                (False, True, False, '启动中', 'btn-primary', True),
                (True, False, False, '停止测试', 'btn-danger', False),
                (True, False, True, '停止中', 'btn-danger', True),
            )
            for testing, starting, stopping, label, css_class, disabled in states:
                with self.subTest(label=label):
                    result = page.evaluate("""({testing, starting, stopping}) => {
                        state.testStarting = starting;
                        state.testStopping = stopping;
                        updateTestToggleButton(testing);
                        const btn = document.getElementById('test-toggle-btn');
                        return {
                            label: btn.textContent.trim(),
                            icons: btn.querySelectorAll('svg, .test-action-icon').length,
                            disabled: btn.disabled,
                            className: btn.className,
                            width: btn.getBoundingClientRect().width,
                            height: btn.getBoundingClientRect().height,
                        };
                    }""", {'testing': testing, 'starting': starting, 'stopping': stopping})
                    self.assertEqual(result['label'], label, result)
                    self.assertEqual(result['icons'], 0, result)
                    self.assertEqual(result['disabled'], disabled, result)
                    self.assertIn(css_class, result['className'])
                    self.assertAlmostEqual(result['width'], 92, delta=1, msg=str(result))
                    self.assertAlmostEqual(result['height'], 24, delta=1, msg=str(result))
            page.evaluate("""() => {
                state.testStarting = false;
                state.testStopping = false;
                updateTestToggleButton(false);
            }""")
        finally:
            page.close()

    def test_device_connection_dialogs_use_color_plug_title_icons(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for modal_id, title in (('adb-proxy-modal', 'ADB设备接入'),
                                    ('usbip-attach-modal', 'USB/IP设备接入')):
                with self.subTest(modal_id=modal_id):
                    data = page.locator(f'#{modal_id} .tech-title-group').evaluate("""node => ({
                        icon: node.querySelector('.tech-title-glyph')?.textContent.trim(),
                        svgCount: node.querySelectorAll('.tech-title-glyph svg').length,
                        title: node.querySelector('.modal-title')?.textContent.trim(),
                    })""")
                    self.assertEqual(data, {'icon': '🔌', 'svgCount': 0, 'title': title})
        finally:
            page.close()

    def test_aoa_controls_stay_reachable_across_workspace_sizes(self):
        page = self.new_page()
        try:
            page.route('**/api/devices/aoa/**', lambda route: route.fulfill(
                status=200, content_type='application/json', body='{"success":true,"profiles":[]}'))
            page.route('**/api/devices/management*', lambda route: route.fulfill(
                status=200, content_type='application/json', body='{"success":true,"devices":[]}'))
            self.goto_shell(page)
            page.evaluate("""async () => {
                switchPage('devices', null); await aoaViewToggle(true); stopDevicesAutoRefresh();
                aoaPanelState.commands = Array.from({length: 30}, (_, i) => `sleep ${i * 100}`);
                aoaPanelState.commands[0] = 'click 180 320';
                aoaRenderCommands();
                const tools = document.getElementById('aoa-compatibility-tools');
                tools.hidden = false; tools.open = true;
                for (const select of document.querySelectorAll('#aoa-panel select')) {
                    select.add(new Option('很长的设备或配置名称'.repeat(12), 'geometry-fixture', true, true));
                }
            }""")
            for width, height in ((1920, 1080), (1440, 900), (1200, 800), (900, 800), (390, 844)):
                with self.subTest(width=width, height=height):
                    page.set_viewport_size({'width': width, 'height': height})
                    geometry = page.evaluate("""() => {
                        const panel = document.querySelector('#aoa-panel');
                        panel.scrollTop = 0;
                        // Each AOA column owns a shared 36px workspace title bar.
                        const headerNode = panel.querySelector('.aoa-config-column > .aoa-column-heading');
                        const header = headerNode.getBoundingClientRect();
                        const badge = panel.querySelector('#aoa-run-status').getBoundingClientRect();
                        const columns = [...panel.querySelectorAll('.aoa-column')].map(n => n.getBoundingClientRect().width);
                        const grid = panel.querySelector('.aoa-workbench-grid');
                        grid.style.gridTemplateColumns = 'minmax(280px, .95fr) minmax(330px, 1.05fr) minmax(330px, 1.08fr)';
                        const previous = [...panel.querySelectorAll('.aoa-column')].map(n => n.getBoundingClientRect().width);
                        grid.style.removeProperty('grid-template-columns');
                        return {
                            columns, previous, top: badge.top - header.top, bottom: header.bottom - badge.bottom,
                            overflow: document.documentElement.scrollWidth - innerWidth,
                            headerHeight: header.height,
                            headerMinHeight: getComputedStyle(headerNode).minHeight,
                            headerPaddingTop: getComputedStyle(headerNode).paddingTop,
                            headerPaddingBottom: getComputedStyle(headerNode).paddingBottom,
                            headingIsColumnTop: headerNode.parentElement.firstElementChild === headerNode,
                            statusHeight: badge.height,
                            headerGap: getComputedStyle(headerNode).gap,
                            headerBottomMargin: getComputedStyle(headerNode).marginBottom,
                            statusTopPadding: getComputedStyle(panel.querySelector('#aoa-run-status')).paddingTop,
                            statusBottomPadding: getComputedStyle(panel.querySelector('#aoa-run-status')).paddingBottom,
                        };
                    }""")
                    self.assertGreaterEqual(geometry['top'], 0)
                    self.assertGreaterEqual(geometry['bottom'], 0)
                    self.assertLessEqual(geometry['overflow'], 1)
                    # Column spacing comes from the column gap; the title bar
                    # itself carries no extra bottom margin.
                    self.assertEqual(geometry['headerBottomMargin'], '0px')
                    self.assertEqual(geometry['headerMinHeight'], '36px')
                    self.assertEqual(geometry['statusTopPadding'], '2px')
                    self.assertEqual(geometry['statusBottomPadding'], '2px')
                    # Status chips share the 24px status role everywhere.
                    self.assertAlmostEqual(geometry['statusHeight'], 24, delta=0.5)
                    # The column title bar is the first row of its column.
                    self.assertTrue(geometry['headingIsColumnTop'])
                    # The title bar is a shared workspace toolbar: one 8px gap
                    # at every width, matching the toolbar role.
                    self.assertEqual(geometry['headerGap'], '8px')
                    # A single row above the touch breakpoint; on a phone the
                    # toolbar wraps its action group onto a second row.
                    self.assertLessEqual(geometry['headerHeight'], 72 if width <= 560 else 36)
                    if width >= 1181:
                        self.assertLess(geometry['columns'][0], geometry['previous'][0])
                        self.assertGreater(geometry['columns'][1], geometry['previous'][1])
                        self.assertAlmostEqual(geometry['columns'][2], geometry['previous'][2], delta=1)
                    for mode in ('idle', 'edit', 'calibrate', 'playback'):
                        page.evaluate("""mode => {
                            aoaPanelState.commandEdit = null;
                            aoaCommandCalibrateCancel();
                            aoaPanelState.playbackActive = mode === 'playback';
                            aoaPanelState.playbackCommandId = mode === 'playback' ? 'geometry-fixture' : '';
                            aoaPanelState.playbackStates = ['reconnecting'];
                            aoaRenderCommands(); aoaPlaybackButtonState();
                            if (mode === 'edit') aoaCommandEditStart(0);
                            if (mode === 'calibrate') aoaCommandCalibrateStart(0);
                        }""", mode)
                        failures = page.evaluate("""() => {
                        const panel = document.querySelector('#aoa-panel');
                        const failures = [];
                        for (const node of panel.querySelectorAll('button, input, select, textarea, summary')) {
                            // A customizable <select> carries a synthetic trigger
                            // button; the select itself is the control under test.
                            if (node.closest('select')) continue;
                            if (!node.checkVisibility({visibilityProperty: true})) continue;
                            node.scrollIntoView({block: 'center', inline: 'nearest', behavior: 'instant'});
                            const r = node.getBoundingClientRect();
                            const column = node.closest('.aoa-column')?.getBoundingClientRect();
                            const name = node.id || node.dataset.click || node.tagName;
                            if (column && (r.left < column.left - 1 || r.right > column.right + 1))
                                failures.push(`${name}: outside column`);
                            const dx = Math.min(4, r.width / 4), dy = Math.min(4, r.height / 4);
                            const corners = [[r.left + dx, r.top + dy], [r.right - dx, r.top + dy],
                                [r.left + dx, r.bottom - dy], [r.right - dx, r.bottom - dy]];
                            if (corners.some(([x, y]) => {
                                const hit = document.elementFromPoint(x, y);
                                return !hit || (hit !== node && !node.contains(hit));
                            })) failures.push(`${name}: clipped or covered`);
                        }
                        return failures;
                        }""")
                        self.assertEqual(failures, [], mode)
        finally:
            page.close()

    def test_inventory_separates_connection_mode_and_claim_and_keeps_action_target(self):
        page = self.new_page()
        try:
            devices = [
                {'device_id': '192.0.2.50:5555', 'serial_no': 'HW-001', 'model': 'RK3588 测试板',
                 'source_type': 'local', 'source_host': 'tester@lab', 'worker_id': 'lab-worker',
                 'status': 'online', 'protocol': 'adb', 'android_version': '14', 'soc_model': 'RK3588', 'battery_level': 0},
                {'device_id': 'FB-002', 'serial_no': 'FB-002', 'model': '烧写设备',
                 'source_type': 'usbip', 'source_host': '<img src=x onerror=alert(1)>', 'status': 'fastboot',
                 'protocol': 'fastboot', 'locked_by': 'qa-user'},
                {'device_id': 'USB-003', 'serial_no': 'USB-003', 'model': '待恢复设备',
                 'source_type': 'adb_proxy', 'status': 'usb_only', 'protocol': 'usb_only'},
            ]
            page.route('**/api/devices/management*', lambda route: route.fulfill(
                status=200, content_type='application/json', body=json.dumps({'success': True, 'devices': devices})))
            self.goto_shell(page)
            page.evaluate("""devices => {
                switchPage('devices', null); stopDevicesAutoRefresh();
                devicesManagementClusterMode = false; state.deviceGroups = [];
                allDevices = devices;
                displayDevicesManagement(allDevices);
            }""", devices)
            rows = page.locator('#devices-table-body tr[data-device-id]')
            expect(rows).to_have_count(3)
            expect(rows.first.locator('td')).to_have_count(12)
            expect(rows.first.locator('[data-device-field="connection"]')).to_contain_text('网络 ADB')
            expect(rows.first.locator('[data-device-field="runtime"]')).to_have_text('ADB 在线')
            expect(rows.first.locator('[data-device-field="occupancy"]')).to_have_text('未占用')
            expect(rows.first.locator('[data-device-field="battery"]')).to_have_text('0%')
            self.assertEqual(rows.first.locator('[data-click="openDeviceShell"]').get_attribute('data-serial'), '192.0.2.50:5555')
            expect(rows.nth(1).locator('[data-device-field="runtime"]')).to_contain_text('Fastboot')
            expect(rows.nth(1).locator('[data-device-field="occupancy"]')).to_contain_text('已占用')
            expect(rows.nth(1).locator('[data-click="openDeviceShell"]')).to_be_disabled()
            expect(rows.nth(1).locator('img')).to_have_count(0)
            expect(rows.nth(2).locator('[data-device-field="runtime"]')).to_contain_text('ADB 未连接')
            self.capture(page, 'devices')
            page.set_viewport_size({'width': 900, 'height': 800})
            geometry = page.evaluate("""() => ({
                body: document.documentElement.scrollWidth, viewport: innerWidth,
                table: document.querySelector('.devices-table-wrap').scrollWidth,
                panel: document.querySelector('.devices-table-wrap').clientWidth,
            })""")
            self.assertLessEqual(geometry['body'], geometry['viewport'])
            self.assertGreater(geometry['table'], geometry['panel'])
        finally:
            page.close()

    def test_agent_timeline_and_aoa_sections_keep_real_controls(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                switchPage('agent', null);
                const now = new Date().toISOString();
                renderAgentMessages({messages: [
                    {role: 'user', content: '在空闲设备上运行 CtsWifiTestCases，完成后分析报告。', created_at: now},
                    {role: 'assistant', content: '已检查设备与套件，正在执行测试。', created_at: now},
                ]});
                renderAgentSteps({status: 'monitoring', steps: [
                    {title: '检查设备资源', status: 'done', detail: 'lab-worker · RK3588 · 设备已就绪', created_at: now},
                    {title: '解析测试套件', status: 'done', detail: 'Android 14 CTS / CtsWifiTestCases', created_at: now},
                    {title: '执行测试', status: 'running', detail: '<img src=x onerror=alert(1)> 作为文本展示', created_at: now},
                    {title: '报告分析', status: 'pending', detail: '等待测试结束', created_at: now},
                ]});
            }""")
            expect(page.locator('.agent-step')).to_have_count(4)
            expect(page.locator('.agent-step[data-status="running"] .ui-status')).to_have_text('进行中')
            expect(page.locator('#agent-steps img')).to_have_count(0)
            expect(page.locator('.agent-avatar svg')).to_have_count(2)
            self.capture(page, 'agent')
            page.route('**/api/devices/aoa/**', lambda route: route.fulfill(
                status=200, content_type='application/json', body='{"success":true,"profiles":[]}'))
            page.evaluate("""async () => {
                switchPage('devices', null); await aoaViewToggle(true);
                aoaPanelState.commands = ['tap 180 420', 'sleep 500', 'key HOME'];
                aoaRenderCommands();
            }""")
            expect(page.locator('.aoa-config-column > .aoa-column-heading')).to_contain_text('录制')
            expect(page.locator('.aoa-save-block')).to_contain_text('保存配置')
            expect(page.locator('.aoa-target-section')).to_contain_text('回放')
            expect(page.locator('#aoa-record-start')).to_have_count(1)
            expect(page.locator('#aoa-record-stop')).to_have_count(1)
            self.capture(page, 'aoa')
        finally:
            page.close()

    def test_shared_theme_color_helper_and_computed_contrast_across_pages(self):
        page = self.new_page()
        page_errors = []
        page.on('pageerror', lambda err: page_errors.append(str(err)))
        try:
            self.goto_shell(page)
            theme_probe = page.evaluate("""() => {
                const helper = window.GmsThemeColor;
                const resolved = {
                    primary: helper.resolve('--primary-color'),
                    rowHover: helper.resolve('--ui-row-hover-bg'),
                    primaryHover: helper.resolve('--ui-primary-hover-bg'),
                    termSel: helper.resolve('--ui-term-selection-bg'),
                };
                const alphas = [
                    '#8b74e8', '#abc', '#8b74e880',
                    'rgb(139 116 232 / 0.5)', 'rgb(54.5% 45.5% 91%)',
                    'oklch(65% 0.15 290)',
                ].map(sample => helper.withAlpha(sample, 0.4));

                const errors = {};
                try { helper.resolve('--definitely-missing-token'); } catch (e) { errors.missing = e.message; }
                try {
                    document.documentElement.style.setProperty('--bad-iacvt', '12px');
                    helper.resolve('--bad-iacvt');
                } catch (e) { errors.iacvt = e.message; }
                finally { document.documentElement.style.removeProperty('--bad-iacvt'); }
                try { helper.withAlpha('not-a-color', 0.5); } catch (e) { errors.badColor = e.message; }

                // Verify cache invalidates automatically when root palette changes.
                const before = helper.resolve('--ui-row-hover-bg');
                document.documentElement.style.setProperty('--primary-color', '#39c994');
                const after = helper.resolve('--ui-row-hover-bg');
                document.documentElement.style.removeProperty('--primary-color');
                helper.invalidate();
                return {resolved, alphas, errors, invalidated: before !== after};
            }""")
            self.assertTrue(all(theme_probe['resolved'].values()), theme_probe)
            for value in theme_probe['alphas']:
                self.assertRegex(value, r'^rgba\(\d+,\s*\d+,\s*\d+,\s*0\.4\)$')
            self.assertIn('Missing CSS theme token', theme_probe['errors'].get('missing', ''))
            self.assertIn('Invalid CSS theme', theme_probe['errors'].get('iacvt', ''))
            self.assertIn('Unsupported CSS color', theme_probe['errors'].get('badColor', ''))
            self.assertTrue(theme_probe['invalidated'])

            # Audit all 22 shell pages across desktop, 720p and narrow viewports.
            page_ids = page.evaluate("""() => Array.from(
                document.querySelectorAll('[data-page]')
            ).map(el => el.dataset.page).filter(Boolean)""")
            unique_pages = list(dict.fromkeys(page_ids))
            self.assertEqual(len(unique_pages), 22, unique_pages)
            for width, height in ((1920, 1080), (1280, 720), (390, 844)):
                page.set_viewport_size({'width': width, 'height': height})
                self.assertEqual(
                    page.evaluate("getComputedStyle(document.body).backgroundColor"),
                    'rgb(0, 0, 0)',
                )
            page.set_viewport_size({'width': 1280, 'height': 720})
            for page_id in unique_pages:
                with self.subTest(shell_page=page_id):
                    page.evaluate("name => switchPage(name, null)", page_id)
                    state_info = page.evaluate("""name => {
                        const el = document.getElementById(`page-${name}`);
                        return {
                            active: Boolean(el && el.classList.contains('active')),
                            visible: Boolean(el && getComputedStyle(el).display !== 'none'),
                        };
                    }""", page_id)
                    self.assertTrue(state_info['active'] and state_info['visible'], (page_id, state_info))
            # Verify live rendered cluster capabilities card contrast >= 4.5:1 (.cap fix).
            page.goto(f'{self.base_url}/cluster', wait_until='domcontentloaded')
            page.wait_for_function('Boolean(window.GmsThemeColor)')
            contrast = page.evaluate("""() => {
                const cap = document.createElement('span');
                cap.className = 'cap';
                cap.textContent = 'capability';
                document.body.appendChild(cap);
                const st = getComputedStyle(cap);
                const fg = st.color, bg = st.backgroundColor;
                cap.remove();
                const parse = c => c.match(/\\d+/g).slice(0, 3).map(Number);
                const lum = ([r, g, b]) => [r, g, b].map(v => {
                    const s = v / 255;
                    return s <= 0.04045 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
                }).reduce((acc, v, i) => acc + v * [0.2126, 0.7152, 0.0722][i], 0);
                const l1 = lum(parse(fg)), l2 = lum(parse(bg));
                return {fg, bg, ratio: (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05)};
            }""")
            self.assertGreaterEqual(contrast['ratio'], 4.5, contrast)
            self.assertEqual(page_errors, [])
        finally:
            page.close()
