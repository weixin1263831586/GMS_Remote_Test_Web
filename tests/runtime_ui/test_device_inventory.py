"""Inventory filters and pagination keep selections local and device targets intact."""

import json
import os
from pathlib import Path

from tests.runtime_ui.harness import RuntimeUiHarness, expect
from tests.runtime_ui.table_geometry import assert_table_content_centered


class RuntimeDeviceInventoryTests(RuntimeUiHarness):
    def open_inventory(self, page, devices=None):
        if devices is None:
            devices = [{
                'device_id': '192.0.2.50:5555' if index == 0 else f'USB-{index:03}',
                'serial_no': f'HW-{index:03}', 'model': f'RK3588 开发板 {index + 1}',
                'worker_id': 'ats-worker-controller', 'host_display_name': 'ats-worker-controller',
                'source_type': 'usbip' if index % 3 == 0 else 'local', 'source_host': 'hcq@172.16.14.233',
                'android_version': '14' if index % 2 == 0 else '15', 'soc_model': 'RK3588',
                'status': 'online' if index < 28 else 'fastboot',
                'protocol': 'adb' if index < 28 else 'fastboot', 'battery_level': index * 3,
            } for index in range(34)]
            devices[1]['locked_by'] = 'qa-user'
            devices[0]['name'] = '测试设备 A'
        groups = [{'id': 'qa', 'name': '实验室 / RK3588', 'color': '#8b74e8',
                   'device_ids': [device['device_id'] for device in devices[:3]]}]
        writes = []

        def group_api(route):
            if route.request.method != 'GET':
                writes.append(route.request.post_data_json)
            route.fulfill(status=200, content_type='application/json',
                          body=json.dumps({'success': True, 'data': {'groups': groups}}))

        page.route('**/api/device-groups', group_api)
        page.route('**/api/devices/management*', lambda route: route.fulfill(
            status=200, content_type='application/json', body=json.dumps({'success': True, 'devices': devices})))
        self.goto_shell(page)
        page.evaluate("""async ({devices, groups}) => {
            switchPage('devices', null); await loadDevicesManagement(); stopDevicesAutoRefresh();
            devicesManagementClusterMode = false;
            state.deviceGroups = groups; state.groupFilter = ''; state.collapsedGroups.clear();
            allDevices = devices; displayDevicesManagement(allDevices);
        }""", {'devices': devices, 'groups': groups})
        return devices, writes

    def test_filters_and_pagination_show_real_matching_inventory(self):
        page = self.new_page()
        try:
            _, writes = self.open_inventory(page)
            rows = page.locator('#devices-table-body tr[data-device-id]')
            filters = page.get_by_role('search', name='筛选设备库存')
            expect(filters.locator('label')).to_have_count(0)
            for name in ('系统', '连接', '状态', '占用'):
                expect(filters.get_by_role('combobox', name=name, exact=True)
                       .locator('option:checked')).to_have_text(f'全部{name}')
            expect(rows).to_have_count(20)
            expect(page.locator('#inventory-total')).to_have_text('共 34 台，已筛选 34 台')
            page.get_by_label('每页设备数').select_option('50')
            expect(rows).to_have_count(34)
            expect(page.locator('.inventory-footer')).to_be_visible()
            expect(page.locator('#inventory-pages')).to_be_hidden()
            expect(page.locator('#inventory-pages button')).to_have_count(0)
            page.get_by_label('每页设备数').select_option('20')
            expect(rows).to_have_count(20)
            page.get_by_role('navigation', name='设备列表分页').get_by_role('button', name='2', exact=True).click()
            expect(rows).to_have_count(14)
            filters.get_by_role('combobox', name='连接', exact=True).select_option('usbip')
            expect(rows).to_have_count(12)
            expect(page.locator('.inventory-footer')).to_be_hidden()
            expect(rows.first.locator('[data-device-field="group"]')).to_have_text('实验室 / RK3588')
            filters.get_by_role('combobox', name='系统', exact=True).select_option('Android 15')
            expect(rows).to_have_count(6)
            filters.get_by_role('combobox', name='状态', exact=True).select_option('fastboot')
            expect(rows).to_have_count(1)
            expect(rows.first.locator('.device-serial')).to_have_text('HW-033')
            page.get_by_role('button', name='重置筛选').click()
            expect(rows).to_have_count(20)
            filters.get_by_role('combobox', name='占用', exact=True).select_option('occupied')
            expect(rows).to_have_count(1)
            expect(rows.first.locator('.device-serial')).to_have_text('HW-001')
            page.get_by_role('button', name='重置筛选').click()
            page.locator('#inventory-search').fill('HW-000')
            expect(rows).to_have_count(1)
            self.assertEqual(rows.first.locator('[data-click="openDeviceShell"]').get_attribute('data-serial'),
                             '192.0.2.50:5555')
            page.locator('#inventory-search').fill('没有匹配的设备')
            expect(rows).to_have_count(0)
            expect(page.locator('#devices-table-body')).to_contain_text('暂无符合条件的设备')
            expect(page.locator('#inventory-select-page')).to_be_disabled()
            expect(page.locator('.inventory-footer')).to_be_hidden()
            self.assertEqual(writes, [])
        finally:
            page.close()

    def test_auto_group_selector_tracks_persisted_condition_and_failed_changes(self):
        page = self.new_page()
        try:
            devices, _ = self.open_inventory(page)
            groups = [{
                'id': 'auto_android_version_14', 'name': 'Android 14',
                'auto_dimension': 'android_version', 'auto_value': '14',
                'device_ids': [devices[0]['device_id']],
            }]
            writes = []

            def read_groups(route):
                route.fulfill(json={'success': True, 'data': {'groups': groups}})

            def auto_group(route):
                by = route.request.post_data_json['by']
                writes.append(by)
                if by == 'model':
                    route.fulfill(status=503, json={'success': False, 'error': '保存设备分组失败'})
                elif by == 'android_version':
                    route.fulfill(json={'success': True, 'data': {'groups': []}})
                else:
                    groups[:] = [{
                        'id': 'auto_soc_RK3588', 'name': 'RK3588',
                        'auto_dimension': 'soc', 'auto_value': 'RK3588',
                        'device_ids': [device['device_id'] for device in devices],
                    }]
                    route.fulfill(json={'success': True, 'data': {'groups': groups}})

            page.route('**/api/device-groups', read_groups)
            page.route('**/api/device-groups/auto', auto_group)
            selector = page.get_by_role('combobox', name='自动分组')
            page.evaluate('mgmtLoadGroups()')
            expect(selector).to_have_value('android_version')
            expect(selector.locator('option:checked')).to_have_text('按Android版本')
            self.assertEqual(writes, [])
            for condition in ('soc', 'model', 'android_version'):
                selector.select_option(condition)
                expect(selector).to_be_enabled()
                expect(selector).to_have_value('soc')
            expect(selector.locator('option:checked')).to_have_text('按SOC系列')
            page.evaluate('mgmtLoadGroups()')
            expect(selector).to_have_value('soc')
            page.reload(wait_until='domcontentloaded')
            page.evaluate("switchPage('devices', null)")
            expect(selector).to_have_value('soc')
            self.assertEqual(writes, ['soc', 'model', 'android_version'])
            groups.clear()
            page.evaluate('mgmtLoadGroups()')
            expect(selector).to_have_value('')
        finally:
            page.close()

    def test_group_controls_share_inventory_toolbar_and_reset(self):
        page = self.new_page()
        try:
            _, writes = self.open_inventory(page)
            page.evaluate("mgmtUpdateFilterDropdown()")
            header = page.locator('#page-devices > .page-header-row')
            toolbar = page.locator('#device-group-toolbar')
            expect(header.locator('button')).to_have_count(2)
            expect(header.locator('select')).to_have_count(0)
            expect(toolbar.get_by_role('button', name='新建分组', exact=True)).to_have_count(1)
            expect(toolbar.get_by_role('combobox', name='自动分组')).to_be_visible()
            group = toolbar.get_by_role('combobox', name='分组', exact=True)
            expect(group.locator('option:checked')).to_have_text('全部分组')
            group.select_option('qa')
            expect(page.locator('#devices-table-body tr[data-device-id]')).to_have_count(3)
            toolbar.get_by_role('button', name='重置筛选').click()
            expect(group).to_have_value('')
            expect(page.locator('#devices-table-body tr[data-device-id]')).to_have_count(20)
            create = toolbar.get_by_role('button', name='新建分组', exact=True)
            expect(create).to_be_enabled()
            create.click()
            expect(page.locator('#device-group-modal')).to_be_visible()
            expect(page.locator('#device-group-picklist input:checked')).to_have_count(0)
            self.assertEqual(writes, [])
        finally:
            page.close()

    def test_pagination_footer_only_reserves_space_when_needed(self):
        page = self.new_page()
        try:
            devices, _ = self.open_inventory(page)
            page.set_viewport_size({'width': 1912, 'height': 914})
            footer = page.locator('.inventory-footer')
            table = page.locator('.devices-table-wrap')
            rows = page.locator('#devices-table-body tr[data-device-id]')
            expect(footer).to_be_visible()
            height_with_footer = table.bounding_box()['height']
            for count in (14, 20, 0, 21, 14, 34):
                page.evaluate("""devices => {
                    allDevices = devices;
                    displayDevicesManagement(allDevices);
                }""", devices[:count])
                expect(rows).to_have_count(min(count, 20))
                if count <= 20:
                    expect(footer).to_be_hidden()
                    self.assertEqual(footer.evaluate('el => el.getBoundingClientRect().height'), 0)
                    self.assertGreater(table.bounding_box()['height'], height_with_footer)
                else:
                    expect(footer).to_be_visible()
                    expect(page.locator('#inventory-pages')).to_be_visible()
            self.assertEqual(page.get_by_label('每页设备数').input_value(), '20')
        finally:
            page.close()

    def test_selection_across_pages_prefills_group_without_implicit_writes(self):
        page = self.new_page()
        try:
            devices, writes = self.open_inventory(page)
            page.evaluate("state.selectedDevices = new Set(['test-page-selection'])")
            page.locator('#inventory-select-page').check()
            expect(page.locator('#inventory-selected-count')).to_have_text('20')
            page.get_by_role('navigation', name='设备列表分页').get_by_role('button', name='2', exact=True).click()
            expect(page.locator('#inventory-select-page')).not_to_be_checked()
            page.locator('#inventory-select-page').check()
            expect(page.locator('#inventory-selected-count')).to_have_text('34')
            page.locator('#inventory-search').fill('HW-000')
            expect(page.locator('#inventory-selected-count')).to_have_text('0')
            page.locator('.inventory-device-select').check()
            expect(page.locator('#inventory-selected-count')).to_have_text('1')
            page.locator('#inventory-create-group').click()
            expect(page.locator('#device-group-modal')).to_be_visible()
            picked = page.locator('#device-group-picklist input:checked')
            expect(picked).to_have_count(1)
            self.assertEqual(picked.input_value(), devices[0]['device_id'])
            self.assertEqual(page.evaluate('[...state.selectedDevices]'), ['test-page-selection'])
            self.assertEqual(writes, [])
            page.locator('#device-group-name').fill('所选设备')
            page.locator('[data-click="submitDeviceGroup"]').click()
            expect(page.locator('#device-group-modal')).not_to_be_visible()
            self.assertEqual(writes, [{'action': 'create', 'name': '所选设备',
                                       'device_ids': ['192.0.2.50:5555']}])
        finally:
            page.close()

    def test_inventory_filter_selects_and_three_toolbar_groups(self):
        page = self.new_page()
        try:
            self.open_inventory(page)
            fields = page.locator('.inventory-filters')
            for width in (1440, 1792, 1920, 1280, 900, 390):
                with self.subTest(width=width):
                    page.set_viewport_size({'width': width, 'height': 900})
                    geometry = fields.evaluate("""node => {
                        const toolbar = node.closest('.inventory-toolbar');
                        const rect = el => {
                            const r = el.getBoundingClientRect();
                            return {left:r.left, right:r.right, top:r.top,
                                    width:r.width, height:r.height};
                        };
                        return {selects:[...node.querySelectorAll(':scope > select')].map(rect),
                                search:rect(toolbar.querySelector('.inventory-search')),
                                input:rect(toolbar.querySelector('#inventory-search')),
                                groups:[...toolbar.children].map(rect),
                                order:[...toolbar.children].map(el => el.getAttribute('aria-label')),
                                gap:getComputedStyle(node).columnGap};
                    }""")
                    self.assertEqual(len(geometry['selects']), 5)
                    self.assertEqual(geometry['gap'], '8px')
                    for control in geometry['selects']:
                        self.assertAlmostEqual(control['width'], 120, delta=0.1)
                        if width >= 900:
                            self.assertAlmostEqual(control['height'], 24, delta=0.1)
                        self.assertGreaterEqual(control['left'], 0)
                        self.assertLessEqual(control['right'], width)
                    for left, right in zip(geometry['selects'], geometry['selects'][1:]):
                        if abs(left['top'] - right['top']) < 0.1:
                            self.assertAlmostEqual(right['left'] - left['right'], 8, delta=0.1)
                    self.assertAlmostEqual(geometry['input']['width'],
                                           geometry['search']['width'], delta=0.1)
                    self.assertLessEqual(geometry['search']['right'], width)
                    self.assertEqual(geometry['order'], [
                        '筛选设备库存', '设备分组管理', '搜索及设备操作'])
                    if width >= 1792:
                        self.assertAlmostEqual(geometry['search']['width'], 300, delta=0.1)
                        for left, right in zip(geometry['groups'], geometry['groups'][1:]):
                            self.assertAlmostEqual(left['top'], right['top'], delta=0.1)
                            self.assertGreaterEqual(right['left'] - left['right'], 7.9)
            page.set_viewport_size({'width': 1920, 'height': 900})
            toolbar = page.locator('.inventory-toolbar')
            actions = toolbar.locator('.inventory-selection-bar')
            self.assertEqual(actions.locator(':scope > *').evaluate_all(
                "nodes => nodes.map(n => n.id || n.classList.contains('inventory-search') && 'search' || n.dataset.click || n.className)"),
                ['search', 'resetDeviceInventoryFilters', 'inventory-selection-count',
                 'inventory-clear-selection', 'loadDevicesManagement'])
            clear = toolbar.get_by_role('button', name='清除选择')
            expect(clear).to_be_disabled()
            page.locator('.inventory-device-select').first.check()
            expect(clear).to_be_enabled()
            clear.click()
            expect(page.locator('#inventory-selected-count')).to_have_text('0')
            expect(clear).to_be_disabled()
        finally:
            page.close()

    def test_selection_count_does_not_shift_toolbar_controls(self):
        page = self.new_page()
        try:
            self.open_inventory(page)
            toolbar = page.locator('#device-group-toolbar')
            selected_count = page.locator('#inventory-selected-count')

            def geometry():
                return toolbar.evaluate("""toolbar => [...toolbar.querySelectorAll(
                    'select, button, input, .inventory-search, .inventory-selection-count'
                )].map(el => {
                    const r = el.getBoundingClientRect();
                    return {x:r.x, y:r.y, width:r.width, height:r.height};
                })""")

            for width in (1920, 1792, 1440, 1280, 900, 390):
                with self.subTest(width=width):
                    page.set_viewport_size({'width': width, 'height': 900})
                    page.evaluate('clearInventorySelection()')
                    expect(selected_count).to_have_text('0')
                    initial = geometry()
                    for count in (1, 9, 10, 11, 20):
                        # Drive the real selection handler using visible row keys.
                        page.evaluate("""count => {
                            const boxes = [...document.querySelectorAll('.inventory-device-select')];
                            boxes.slice(0, count).forEach(box =>
                                selectInventoryDevice(box.dataset.deviceKey, true));
                        }""", count)
                        expect(selected_count).to_have_text(str(count))
                        actual = geometry()
                        self.assertEqual(len(initial), len(actual))
                        for before, after in zip(initial, actual):
                            for dimension in ('x', 'y', 'width', 'height'):
                                self.assertAlmostEqual(before[dimension], after[dimension], delta=.1)
                    page.evaluate('clearInventorySelection()')
                    expect(selected_count).to_have_text('0')
                    for before, after in zip(initial, geometry()):
                        for dimension in ('x', 'y', 'width', 'height'):
                            self.assertAlmostEqual(before[dimension], after[dimension], delta=.1)
        finally:
            page.close()

    def test_inventory_column_budget_preserves_group_name_and_all_row_actions(self):
        page = self.new_page()
        try:
            devices, _ = self.open_inventory(page)
            group = 'ats-worker-controller'
            page.evaluate("""({group, deviceId}) => {
                state.deviceGroups = [{id:'long-group', name:group,
                    device_ids:[deviceId]}];
                displayDevicesManagement(allDevices);
            }""", {'group': group, 'deviceId': devices[0]['device_id']})
            table = page.locator('.device-management-table')
            row = page.locator('#devices-table-body tr[data-device-id]').first
            cell = row.locator('[data-device-field="group"]')
            expect(cell).to_have_text(group)
            expect(cell.locator('.ui-meta')).to_have_attribute('title', group)
            page.evaluate('mgmtUpdateFilterDropdown()')
            expect(page.locator('#device-group-filter option[value="long-group"]')).to_have_text(group)
            minimums = [30, 150, 130, 160, 90, 70, 120, 120, 150, 100, 70]
            desktop = [40, 200, 170, 200, 120, 100, 120, 120, 150, 120, 100]

            def assert_column_budget(geometry, action_minimum):
                extra = max(0, geometry['available'] - sum(minimums) - action_minimum)
                growth = min(1, extra / (sum(desktop) - sum(minimums)))
                for actual, minimum, target in zip(geometry['widths'], minimums, desktop):
                    self.assertAlmostEqual(actual, minimum + (target - minimum) * growth, delta=1)
                self.assertGreaterEqual(geometry['widths'][-1], action_minimum - 1)
                self.assertAlmostEqual(geometry['widths'][-1],
                                       geometry['tableWidth'] - sum(geometry['widths'][:-1]), delta=1)

            def assert_action_geometry():
                actions = table.evaluate("""table => [...table.querySelectorAll('tr[data-device-id]')].map(row => {
                    const cell = row.lastElementChild.getBoundingClientRect();
                    const group = row.querySelector('.ui-table-actions');
                    const buttons = [...group.querySelectorAll('button')];
                    return buttons.map((button, index) => {
                        const style = getComputedStyle(button), r = button.getBoundingClientRect();
                        const role = button.classList.contains('device-release-action') ? 'icon' : 'short';
                        const expected = parseFloat(style.getPropertyValue('--ui-action-width-' + role));
                        const height = parseFloat(style.getPropertyValue('--ui-control-height-dense'));
                        const gap = parseFloat(style.getPropertyValue('--ui-spacing-xs'));
                        return {
                            role, label: button.textContent.trim(), disabled: button.disabled,
                            valid: button.dataset.busySize === role && Math.abs(r.width - expected) <= 1
                                && Math.abs(r.height - height) <= 1
                                && r.left >= cell.left && r.right <= cell.right
                                && button.scrollWidth <= button.clientWidth + 1
                                && (index === 0 || Math.abs(r.left - buttons[index-1].getBoundingClientRect().right - gap) <= 1)
                        };
                    });
                })""")
                self.assertTrue(actions)
                for row in actions:
                    self.assertEqual([a['label'] for a in row[:3]], ['查看', '操控', 'Shell'])
                    self.assertTrue(all(a['valid'] for a in row), row)

            for width in (1920, 1792, 1440, 1280, 900):
                with self.subTest(width=width):
                    page.set_viewport_size({'width': width, 'height': 900})
                    geometry = table.evaluate("""table => {
                        const headers = [...table.tHead.rows[0].cells];
                        const rows = [...table.querySelectorAll('tr[data-device-id]')];
                        const widths = headers.map(h => h.getBoundingClientRect().width);
                        const aligned = rows.every(row => [...row.cells].every((c,i) =>
                            Math.abs(c.getBoundingClientRect().left - headers[i].getBoundingClientRect().left) < .1 &&
                            Math.abs(c.getBoundingClientRect().width - widths[i]) < .1));
                        const wrapper = table.parentElement;
                        const style = getComputedStyle(wrapper);
                        const available = wrapper.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
                        return {widths, aligned, available, tableWidth: table.getBoundingClientRect().width,
                                actionWidth: parseFloat(getComputedStyle(table).minWidth) - parseFloat(getComputedStyle(table).getPropertyValue('--inventory-fixed-minimum'))};
                    }""")
                    self.assertTrue(geometry['aligned'])
                    self.assertEqual(geometry['actionWidth'], 284)
                    assert_column_budget(geometry, 284)
                    assert_action_geometry()
                    self.assertTrue(cell.evaluate('el => el.scrollWidth <= el.clientWidth + 1'))
                    self.assertTrue(table.locator('.device-release-action').count() > 0)
            page.evaluate("""() => {
                allDevices.forEach(device => { device.locked_by = ''; });
                displayDevicesManagement(allDevices);
            }""")
            expect(table.locator('.device-release-action')).to_have_count(0)
            self.assertEqual(table.evaluate(
                "el => parseFloat(getComputedStyle(el).minWidth) - parseFloat(getComputedStyle(el).getPropertyValue('--inventory-fixed-minimum'))"), 198)
            for width in (1280, 1792, 1920):
                page.set_viewport_size({'width': width, 'height': 900})
                geometry = table.evaluate("""table => {
                    const wrapper = table.parentElement;
                    const style = getComputedStyle(wrapper);
                    const available = wrapper.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
                    return {available, tableWidth: table.getBoundingClientRect().width,
                        widths: [...table.tHead.rows[0].cells].map(cell => cell.getBoundingClientRect().width)};
                }""")
                assert_column_budget(geometry, 198)
                assert_action_geometry()
        finally:
            page.close()

    def test_inventory_fixed_columns_fit_status_badges_and_selection(self):
        page = self.new_page()
        try:
            self.open_inventory(page)
            page.evaluate("""() => {
                const variants = [
                    {source_type:'local', status:'online'},
                    {source_type:'adb_proxy', status:'unauthorized'},
                    {source_type:'local', status:'unresponsive'},
                    {source_type:'usbip', status:'usb_only'},
                    {source_type:'cluster', status:'offline'},
                    {source_type:'local', status:'fastboot'},
                    {source_type:'local', status:'loader'},
                    {source_type:'unknown', status:'unknown'}
                ];
                variants.forEach((variant, index) => {
                    Object.assign(allDevices[index], variant, {protocol:variant.status});
                });
                displayDevicesManagement(allDevices);
            }""")
            table = page.locator('.device-management-table')
            page.set_viewport_size({'width': 1792, 'height': 900})
            checkbox = table.locator('.inventory-device-select').first
            row = checkbox.locator('xpath=ancestor::tr[1]')
            page.mouse.move(0, 0)
            normal = row.evaluate("node => getComputedStyle(node).backgroundColor")
            checkbox.check()
            page.mouse.move(0, 0)
            self.assertTrue(row.evaluate("node => node.classList.contains('is-selected')"))
            selected = row.evaluate("""node => {
                const probe = document.createElement('div');
                probe.style.backgroundColor = 'var(--ui-row-selected-bg)';
                document.body.append(probe);
                const expected = getComputedStyle(probe).backgroundColor;
                probe.remove();
                return [getComputedStyle(node).backgroundColor, expected];
            }""")
            self.assertEqual(selected[0], selected[1])
            self.assertNotEqual(selected[0], normal)
            checkbox.uncheck()
            page.mouse.move(0, 0)
            self.assertEqual(row.evaluate("node => getComputedStyle(node).backgroundColor"), normal)
            for width in (1920, 1792, 1440, 1280, 900, 390):
                with self.subTest(width=width):
                    page.set_viewport_size({'width': width, 'height': 900})
                    clipped = table.evaluate("""table => {
                        const nodes = table.querySelectorAll(
                            '.inventory-select-cell input, [data-device-field="connection"] .ui-status, '
                            + '[data-device-field="runtime"] .ui-status');
                        return [...nodes].flatMap(node => {
                            const cell = node.closest('td, th');
                            const rect = node.getBoundingClientRect(), bounds = cell.getBoundingClientRect();
                            const style = getComputedStyle(cell);
                            const left = bounds.left + parseFloat(style.paddingLeft);
                            const right = bounds.right - parseFloat(style.paddingRight);
                            return rect.left >= left - 1 && rect.right <= right + 1
                                && node.scrollWidth <= node.clientWidth + 1
                                && cell.scrollWidth <= cell.clientWidth + 1
                                ? [] : [node.textContent || node.getAttribute('aria-label') || node.className];
                        });
                    }""")
                    self.assertEqual(clipped, [])
                    if width >= 900:
                        assert_table_content_centered(self, table, min_cells=10)
        finally:
            page.close()

    def test_list_controls_stay_within_page_and_header_is_unchanged(self):
        page = self.new_page()
        try:
            self.open_inventory(page)
            page.evaluate("devicesManagementClusterMode = true; displayDevicesManagement(allDevices)")
            header = page.locator('#page-devices > .page-header-row')
            before = header.inner_html()
            for sort in ('serial_no', 'model', 'battery_level'):
                expect(page.locator(f'#sort-{sort}').locator('..').locator('..').locator('button')).to_have_count(1)
            host = page.locator('#devices-table-body [data-device-field="host"]').first
            expect(host).to_have_text('hcq@172.16.14.233')
            self.assertIn('ats-worker-controller', host.locator('[title]').get_attribute('title'))
            expect(page.locator('#devices-table-body')).not_to_contain_text('ats-worker-controller')
            directory = os.getenv('GMS_UI_PREVIEW_DIR')
            if directory:
                Path(directory).mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(Path(directory) / 'device-inventory.png'))
            for width in (1920, 1440, 900, 390):
                with self.subTest(width=width):
                    page.set_viewport_size({'width': width, 'height': 960})
                    overflow = page.evaluate('document.documentElement.scrollWidth - innerWidth')
                    self.assertLessEqual(overflow, 1)
                    self.assertEqual(header.inner_html(), before)
                    rows_are_single_line = page.evaluate("""() =>
                        [...document.querySelectorAll('#devices-table-body tr[data-device-id]')].every(row =>
                            row.getBoundingClientRect().height <= 45 && [...row.querySelectorAll('.ui-stack')].every(stack => {
                                const children = [...stack.children].map(child => child.getBoundingClientRect());
                                return children.every(r => Math.abs(r.top + r.height / 2
                                    - children[0].top - children[0].height / 2) < 1);
                            }))""")
                    self.assertTrue(rows_are_single_line)
                    actions_fit = page.evaluate("""() =>
                        [...document.querySelectorAll('#devices-table-body tr[data-device-id]')].every(row => {
                            const cell = row.lastElementChild.getBoundingClientRect();
                            return [...row.querySelectorAll('.device-row-actions button')].every(button => {
                                const r = button.getBoundingClientRect();
                                const style = getComputedStyle(button);
                                const role = button.classList.contains('device-release-action') ? 'icon' : 'short';
                                const expected = parseFloat(style.getPropertyValue('--ui-action-width-' + role));
                                return r.left >= cell.left && r.right <= cell.right - 4
                                    && button.dataset.busySize === role
                                    && Math.abs(r.width - expected) <= 1
                                    && style.whiteSpace === 'nowrap'
                                    && button.scrollWidth <= button.clientWidth + 1;
                            });
                        })""")
                    self.assertTrue(actions_fit)
                    table = page.locator('.device-management-table')
                    wrapper = page.locator('#devices-main-view .devices-table-wrap')
                    if width >= 1792:
                        self.assertLessEqual(table.bounding_box()['x'] + table.bounding_box()['width'], width)
                    if wrapper.evaluate('el => el.scrollWidth > el.clientWidth + 1'):
                        wrapper.evaluate('el => { el.scrollLeft = el.scrollWidth; }')
                        last_action = page.locator('#devices-table-body tr[data-device-id]').first.locator(
                            '.device-row-actions button').last
                        expect(last_action).to_be_in_viewport()
                        wrapper.evaluate('el => { el.scrollLeft = 0; }')
                    for control in page.locator('.inventory-toolbar input, .inventory-toolbar select, .inventory-toolbar button').all():
                        self.assertTrue(control.evaluate("""node => {
                            const r = node.getBoundingClientRect();
                            return r.left >= 0 && r.right <= innerWidth && r.width > 0;
                        }"""))
                    expect(page.locator('.inventory-footer')).to_be_in_viewport()
        finally:
            page.close()
    REASON = '已确认旧任务与远端动作退出，设备可安全释放'

    def open_release_inventory(self, page, review_response=None):
        """Open the inventory with one isolated and one ordinary local claim.

        Only the two release endpoints are intercepted, so list refreshes keep
        using the fixture's own management route.
        """
        devices = [
            {'device_id': 'RK3588GMS2', 'serial_no': 'RK3588GMS2', 'worker_id': 'ats-worker-controller',
             'model': 'RK3588 隔离板', 'host_display_name': 'ats-worker-controller',
             'source_type': 'local', 'source_host': 'hcq@172.16.14.233', 'android_version': '14',
             'soc_model': 'RK3588', 'status': 'online', 'protocol': 'adb', 'battery_level': 80,
             'locked_by': 'qa-user', 'locked_by_self': False, 'claim_status': 'review_required',
             'lease_id': 'lease-iso-1', 'lease_generation': 7},
            {'device_id': 'RK3588GMS3', 'serial_no': 'RK3588GMS3', 'worker_id': 'ats-worker-controller',
             'model': 'RK3588 占用板', 'host_display_name': 'ats-worker-controller',
             'source_type': 'local', 'source_host': 'hcq@172.16.14.233', 'android_version': '14',
             'soc_model': 'RK3588', 'status': 'online', 'protocol': 'adb', 'battery_level': 60,
             'locked_by': 'qa-user', 'locked_by_self': True, 'claim_status': 'active',
             'lease_id': 'lease-active-1', 'lease_generation': 3},
        ]
        self.open_inventory(page, devices)
        calls = []

        def release(route):
            payload = route.request.post_data_json
            if payload.get('preview_only'):
                route.fulfill(status=200, content_type='application/json', body=json.dumps({
                    'success': True,
                    'ready': True,
                    'claims': [{'id': 'lease-iso-1', 'generation': 7,
                                'device_key': payload['device_id'], 'source_type': 'local'}],
                }))
                return
            calls.append({'url': route.request.url, 'method': route.request.method, 'json': payload})
            if review_response:
                status, body = review_response
                route.fulfill(status=status, content_type='application/json', body=json.dumps(body))
                return
            route.fulfill(status=200, content_type='application/json', body=json.dumps({
                'success': True,
                'results': [{'device_id': payload['device_id'], 'success': True, 'message': '已释放'}],
            }))

        page.route('**/api/devices/review-release', release)
        page.route('**/api/devices/force-release', release)
        # Elevation would open a credential prompt; record the requested purpose.
        page.evaluate("""() => {
            window.__elevation = [];
            window.requestElevatedAccess = async label => {
                window.__elevation.push(label);
                return true;
            };
        }""")
        return calls

    def click_release(self, page, device_id):
        page.locator(
            f'#devices-table-body tr[data-device-id="{device_id}"] .device-release-action').click()
        return page.locator('.modal.show, #confirm-modal.show')

    def submit_review_reason(self, page, reason=None):
        modal = page.locator('.modal.show').filter(has_text='审核释放')
        expect(modal).to_have_count(1)
        if reason is None:
            modal.get_by_role('button', name='取消').click()
        else:
            modal.get_by_label('核对依据').fill(reason)
            modal.get_by_role('button', name='确定').click()
        return modal

    def test_isolated_claim_uses_review_release_with_lease_fence(self):
        """An isolated claim is reviewed, never force-released, and lease-fenced."""
        page = self.new_page()
        try:
            calls = self.open_release_inventory(page)
            button = page.locator(
                '#devices-table-body tr[data-device-id="RK3588GMS2"] .device-release-action')
            expect(button).to_have_text('审核释放')
            expect(button).to_have_attribute('data-a1', 'review')
            self.click_release(page, 'RK3588GMS2')
            modal = page.locator('.modal.show').filter(has_text='审核释放')
            expect(modal).to_have_count(1)
            # The danger style replaces the intro paragraph with the same text.
            expect(modal.locator('.tech-danger-message')).to_contain_text('旧任务和远端操作均已退出')
            expect(modal.get_by_label('核对依据')).to_be_editable()
            # Cancelling the reason dialog sends nothing and requests no elevation.
            self.submit_review_reason(page)
            expect(page.locator('.modal.show')).to_have_count(0)
            self.assertEqual(calls, [])
            self.assertEqual(page.evaluate('window.__elevation'), ['审核释放设备 RK3588GMS2'])

            self.click_release(page, 'RK3588GMS2')
            self.submit_review_reason(page, self.REASON)
            expect(page.locator('.toast').filter(has_text='已释放')).to_have_count(1)
            self.assertEqual(page.evaluate('window.__elevation'),
                             ['审核释放设备 RK3588GMS2', '审核释放设备 RK3588GMS2'])
            self.assertEqual(calls, [{
                'url': f'{self.base_url}/api/devices/review-release', 'method': 'POST',
                'json': {'device_id': 'RK3588GMS2', 'reason': self.REASON,
                         'acknowledge_unconfirmed': True,
                         'claim_id': 'lease-iso-1', 'claim_generation': 7,
                         'expected_group': [{'id': 'lease-iso-1', 'generation': 7}]},
            }])
        finally:
            page.close()

    def test_ordinary_claim_keeps_force_release_path(self):
        """An active claim stays on force-release without a review reason."""
        page = self.new_page()
        try:
            calls = self.open_release_inventory(page)
            button = page.locator(
                '#devices-table-body tr[data-device-id="RK3588GMS3"] .device-release-action')
            expect(button).to_have_text('释放')
            expect(button).to_have_attribute('data-a1', 'force')
            self.click_release(page, 'RK3588GMS3')
            expect(page.locator('#confirm-modal.show')).to_have_count(1)
            expect(page.locator('#confirm-ok-btn')).to_have_text('强制释放')
            expect(page.locator('#confirm-message')).to_contain_text('RK3588GMS3')
            expect(page.locator('#confirm-message .ui-confirm-risk')).to_contain_text('AOA')
            page.locator('#confirm-ok-btn').click()
            expect(page.locator('.toast').filter(has_text='已释放')).to_have_count(1)
            self.assertEqual(page.evaluate('window.__elevation'), ['强制释放设备 RK3588GMS3'])
            self.assertEqual(calls, [{
                'url': f'{self.base_url}/api/devices/force-release', 'method': 'POST',
                'json': {'device_id': 'RK3588GMS3'},
            }])
            self.assertEqual(page.locator('.modal.show').filter(has_text='核对依据').count(), 0)
        finally:
            page.close()

    def test_review_release_conflict_refreshes_and_keeps_notice(self):
        """A stale lease is refused with a notice and a list refresh."""
        page = self.new_page()
        try:
            self.open_release_inventory(page, (409, {
                'success': False, 'error': '设备 RK3588GMS2 占用已变化，请刷新后重试'}))
            reloads = []
            page.on('request', lambda request: reloads.append(request.url)
                    if '/api/devices/management' in request.url else None)
            self.click_release(page, 'RK3588GMS2')
            self.submit_review_reason(page, '核对后认为占用已过期')
            expect(page.locator('.toast').filter(has_text='占用已变化')).to_have_count(1)
            # The refused fence must refresh the list instead of releasing again.
            page.wait_for_timeout(500)
            self.assertGreaterEqual(len(reloads), 1)
        finally:
            page.close()
