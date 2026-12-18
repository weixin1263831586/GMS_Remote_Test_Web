"""Firmware browsing uses server defaults instead of the browser return address."""

import json

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class FirmwareShareHostBrowserTests(RuntimeUiHarness):
    def test_browse_resolves_server_config_and_preserves_explicit_share_hosts(self):
        page = self.new_page()
        client_return = "windows-user@192.0.2.66"
        config = {"local_server": client_return, "ubuntu_host": "192.0.2.233", "ubuntu_user": "worker-user"}
        listings = []
        config_reads = []

        def config_handler(route):
            self.assertEqual(route.request.method, "GET")
            config_reads.append(True)
            route.fulfill(content_type="application/json", body=json.dumps(config))

        def browse_handler(route):
            body = route.request.post_data_json
            listings.append(body)
            route.fulfill(content_type="application/json", body=json.dumps({
                "success": True, "data": {
                    "host": body["host"], "user": body["user"], "path": body["path"] or "/home/worker-user",
                    "files": [{"name": "firmware.img", "type": "file", "size": 4096}],
                },
            }))

        page.route("**/api/config/read", config_handler)
        page.route("**/api/firmware-shares/browse", browse_handler)
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof browseRemoteFileForFirmwareShare === 'function'")
            page.evaluate("client => { state.config = {local_server: client, effective_ubuntu_user: 'worker-user'}; }", client_return)
            expected = [
                {"host": "192.0.2.233", "user": "worker-user", "path": ""},
                {"host": "192.0.2.206", "user": "build-user", "path": "/home/build"},
                {"host": "192.0.2.207", "user": "remote-user", "path": "/home/remote"},
            ]
            for index, target in enumerate(expected):
                if index == 1:
                    config["firmware_shares"] = {"default_host": "build-user@192.0.2.206", "default_path": "/home/build"}
                elif index == 2:
                    config["firmware_shares"] = {
                        "default_remote": "remote-user@192.0.2.207:/home/remote",
                        "default_host": "other-user@192.0.2.208", "default_path": "/home/other",
                    }
                page.evaluate("async () => { await browseRemoteFileForFirmwareShare(); }")
                expect(page.locator("#file-browser-modal")).to_be_visible()
                expect(page.locator("#file-browser-list")).to_contain_text("firmware.img")
                self.assertEqual(listings[-1], target)
                page.locator("#file-browser-list .file-browser-item").dblclick()
                expect(page.locator("#file-browser-modal")).to_be_hidden()
                directory = target["path"] or "/home/worker-user"
                expect(page.locator("#firmware-share-remote")).to_have_value(
                    f"{target['user']}@{target['host']}:{directory}/firmware.img"
                )
            self.assertEqual(len(config_reads), 3)

            config.clear()
            config["local_server"] = client_return
            page.evaluate("async () => { await browseRemoteFileForFirmwareShare(); }")
            self.assertEqual(len(listings), 3)
            expect(page.locator("#file-browser-modal")).to_be_hidden()
        finally:
            page.close()

    def test_compact_browser_displays_more_files_without_hiding_navigation(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                state.fileBrowser.mode = 'firmware-share';
                state.fileBrowser.currentPath =
                    '/home/hcq/7_Android17_1017/IMAGE/RK3588_A17_USERDEBUG_RK3588-EVB1-LP4-V10_RKR3_20261028.1731/IMAGES';
                state.fileBrowser.selectedFile = null;
                document.getElementById('file-browser-worker-row').style.display = 'none';
                document.getElementById('file-browser-title').textContent = '选择共享固件';
                ModalManager.open('file-browser-modal');
                renderFileList(Array.from({length: 32}, (_, index) => ({
                    name: 'firmware-' + String(index).padStart(2, '0') + '.img',
                    type: 'file', size: 4096, modified: 1790000000
                })));
            }""")
            expect(page.locator('#file-browser-modal')).to_be_visible()
            self.assertEqual(
                page.locator('#file-browser-modal .file-browser-nav-actions button').count(), 3
            )
            for label in ('根目录', '返回上级', '刷新'):
                expect(page.locator('#file-browser-modal').get_by_role(
                    'button', name=label
                )).to_be_visible()
            self.assertTrue(page.locator('#file-browser-current-path').get_attribute(
                'title'
            ).endswith('/IMAGES'))
            for width, height in ((1440, 856), (390, 740)):
                with self.subTest(width=width):
                    page.set_viewport_size({'width': width, 'height': height})
                    dims = page.locator('#file-browser-modal').evaluate("""modal => {
                        const rect = selector => modal.querySelector(selector).getBoundingClientRect();
                        const wrapper = rect('.modal-content');
                        const location = rect('.file-browser-location-toolbar');
                        const path = rect('.file-browser-path');
                        const list = modal.querySelector('.file-browser-list');
                        const listRect = list.getBoundingClientRect();
                        const footer = rect('.modal-buttons');
                        return {
                            dialogTop: wrapper.top, dialogBottom: wrapper.bottom,
                            locationHeight: location.height, pathHeight: path.height,
                            listHeight: listRect.height, listScroll: list.scrollHeight,
                            listClient: list.clientHeight, footerBottom: footer.bottom,
                            horizontalOverflow: document.documentElement.scrollWidth - innerWidth,
                        };
                    }""")
                    self.assertGreaterEqual(dims['dialogTop'], -1, dims)
                    self.assertLessEqual(dims['dialogBottom'], height + 1, dims)
                    self.assertLessEqual(dims['footerBottom'], height + 1, dims)
                    self.assertLessEqual(dims['locationHeight'], 40, dims)
                    self.assertLessEqual(dims['pathHeight'], 36, dims)
                    self.assertGreater(dims['listHeight'], 250, dims)
                    self.assertGreater(dims['listScroll'], dims['listClient'], dims)
                    self.assertLessEqual(dims['horizontalOverflow'], 1, dims)
            page.locator('#file-browser-modal').get_by_role('button', name='取消').click()
            expect(page.locator('#file-browser-modal')).to_be_hidden()
        finally:
            page.close()


    def test_picker_filters_types_and_never_selects_a_directory_as_an_image(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                state.fileBrowser.mode = 'gsi-system';
                state.fileBrowser.targetInputId = 'gsi-system';
                state.fileBrowser.currentPath = '/images';
                ModalManager.open('file-browser-modal');
                renderFileList([
                    {name: 'nested', type: 'directory'},
                    {name: 'readme.txt', type: 'file'},
                    {name: 'system.img', type: 'file', size: 4096},
                    {name: 'other.img', type: 'file', size: 8192},
                ]);
            }""")
            modal = page.locator('#file-browser-modal')
            expect(modal.locator('table.ui-table--scroll-rows')).to_have_count(1)
            expect(modal.locator('#file-browser-list .file-browser-item')).to_have_count(3)
            choose = modal.get_by_role('button', name='选择', exact=True)
            expect(choose).to_be_disabled()
            modal.get_by_text('nested', exact=True).click()
            expect(choose).to_be_disabled()
            expect(modal.locator('.file-browser-item[aria-selected="true"]')).to_contain_text('nested')
            expect(modal.locator('.modal-buttons')).not_to_contain_text('nested')
            expect(modal.locator('#file-browser-selection')).to_have_count(0)
            modal.locator('#file-browser-filter').fill('system')
            expect(modal.locator('#file-browser-list .file-browser-item')).to_have_count(1)
            row = modal.locator('#file-browser-list .file-browser-item')
            row.focus()
            row.press('Space')
            expect(choose).to_be_enabled()
            expect(row).to_have_attribute('aria-selected', 'true')
            expect(modal.locator('.modal-buttons')).not_to_contain_text('system.img')
            choose.click()
            expect(page.locator('#gsi-system')).to_have_value('/images/system.img')
        finally:
            page.close()


    def test_picker_close_cancels_old_context_and_does_not_reuse_selection(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.route('**/api/files/list', lambda route: route.fulfill(json={
                'success': True, 'path': route.request.post_data_json['path'],
                'files': [{'name': 'system.img', 'type': 'file', 'size': 20},
                          {'name': 'run.sh', 'type': 'file', 'size': 10}]}))
            page.evaluate("""() => openServerFileBrowser({mode: 'gsi-system', title: '镜像',
                targetInputId: 'gsi-system', path: '/images'})""")
            page.locator('#file-browser-list .file-browser-item').click()
            expect(page.locator('#file-browser-modal [data-click="confirmFileSelection"]')).to_be_enabled()
            page.evaluate("ModalManager.close('file-browser-modal')")
            self.assertTrue(page.evaluate("state.fileBrowser.selectedFile === null"))
            page.evaluate("""() => openServerFileBrowser({mode: 'gsi-script', title: '脚本',
                targetInputId: 'gsi-script', path: '/scripts'})""")
            expect(page.locator('#file-browser-list .file-browser-item')).to_have_count(1)
            expect(page.locator('#file-browser-list')).to_contain_text('run.sh')
            expect(page.locator('#file-browser-modal [data-click="confirmFileSelection"]')).to_be_disabled()
        finally:
            page.close()


    def test_picker_renders_file_size_and_directory_modified_time(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                state.fileBrowser.mode = 'gsi-system';
                state.fileBrowser.currentPath = '/images';
                ModalManager.open('file-browser-modal');
                renderFileList([
                    {name: 'sdk', type: 'directory', size: 0, modified: 1790000000},
                    {name: 'system.img', type: 'file', size: 4096, mtime: 1790000100},
                    {name: 'empty.img', type: 'file', size: 0, modified: 1790000100},
                ]);
            }""")
            rows = page.locator('#file-browser-list .file-browser-item')
            expect(rows).to_have_count(3)
            expect(rows.nth(0).locator('td').nth(1)).to_have_text('未统计')
            expected = page.evaluate('formatFileBrowserDate(1790000000)')
            self.assertTrue(expected)
            expect(rows.nth(0).locator('td').nth(2)).to_have_text(expected)
            system = rows.filter(has_text='system.img')
            empty = rows.filter(has_text='empty.img')
            expect(system.locator('td').nth(1)).to_have_text(page.evaluate('formatBytes(4096, true)'))
            expect(system.locator('td').nth(2)).to_have_text(page.evaluate('formatFileBrowserDate(1790000100)'))
            expect(empty.locator('td').nth(1)).to_have_text(page.evaluate('formatBytes(0, true)'))
        finally:
            page.close()


    def test_picker_xl_column_widths_share_available_space(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                state.fileBrowser.mode = 'gsi-system';
                state.fileBrowser.currentPath = '/images';
                ModalManager.open('file-browser-modal');
                renderFileList([
                    {name: 'signed-gsi_arm64-img-16523056', type: 'directory', modified: 1790000000},
                    {name: 'system.img', type: 'file', size: 4096, modified: 1790000000}
                ]);
            }""")
            table = page.locator('#file-browser-modal .file-browser-table')
            for width in (1792, 1280, 768, 390):
                with self.subTest(width=width):
                    page.set_viewport_size({'width': width, 'height': 856})
                    dims = table.evaluate("""table => {
                        const head = [...table.tHead.rows[0].cells];
                        const body = [...table.tBodies[0].rows[0].cells];
                        const widths = cells => cells.map(cell => cell.getBoundingClientRect().width);
                        return {head: widths(head), body: widths(body),
                            align: head.map(cell => getComputedStyle(cell).textAlign),
                            overflow: document.documentElement.scrollWidth - innerWidth};
                    }""")
                    total = sum(dims['head'])
                    self.assertLessEqual(dims['overflow'], 1, dims)
                    self.assertEqual(dims['align'], ['left', 'right', 'right'])
                    for header, cell in zip(dims['head'], dims['body']):
                        self.assertAlmostEqual(header, cell, delta=1, msg=str(dims))
                    if width >= 1280:
                        for actual, fraction in zip(dims['head'], (.60, .15, .25)):
                            self.assertAlmostEqual(actual / total, fraction, delta=.02, msg=str(dims))
                    elif width > 560:
                        self.assertGreaterEqual(dims['head'][1], 89)
                        self.assertGreaterEqual(dims['head'][2], 139)
        finally:
            page.close()

    def test_picker_sorts_names_and_modified_times_without_losing_selection(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                state.fileBrowser.mode = 'firmware-share';
                state.fileBrowser.currentPath = '/images';
                ModalManager.open('file-browser-modal');
                renderFileList([
                    {name: 'sdk-b', type: 'directory', modified: 300},
                    {name: 'sdk-a', type: 'directory', mtime: 100},
                    {name: 'image10.img', type: 'file', modified: 200},
                    {name: 'image2.img', type: 'file', mtime: 400},
                    {name: 'unknown.img', type: 'file', modified: ''},
                ]);
            }""")
            modal = page.locator('#file-browser-modal')
            names = modal.locator('.file-browser-name')
            name_header = modal.locator('[data-file-sort="name"]')
            time_header = modal.locator('[data-file-sort="modified"]')
            expect(names).to_have_text(['sdk-a', 'sdk-b', 'image2.img', 'image10.img', 'unknown.img'])
            expect(name_header).to_have_attribute('aria-sort', 'ascending')
            modal.get_by_text('image2.img', exact=True).click()
            choose = modal.get_by_role('button', name='选择', exact=True)
            expect(choose).to_be_enabled()
            name_header.get_by_role('button').click()
            expect(names).to_have_text(['sdk-b', 'sdk-a', 'unknown.img', 'image10.img', 'image2.img'])
            expect(name_header).to_have_attribute('aria-sort', 'descending')
            expect(modal.locator('.file-browser-item[aria-selected="true"]')).to_contain_text('image2.img')
            expect(choose).to_be_enabled()
            time_header.get_by_role('button').click()
            expect(names).to_have_text(['sdk-b', 'sdk-a', 'image2.img', 'image10.img', 'unknown.img'])
            expect(time_header).to_have_attribute('aria-sort', 'descending')
            time_header.get_by_role('button').press('Enter')
            expect(names).to_have_text(['sdk-a', 'sdk-b', 'image10.img', 'image2.img', 'unknown.img'])
            expect(time_header).to_have_attribute('aria-sort', 'ascending')
            modal.locator('#file-browser-filter').fill('image')
            expect(names).to_have_text(['image10.img', 'image2.img'])
            expect(choose).to_be_disabled()
            modal.locator('#file-browser-filter').fill('')
            expect(names).to_have_text(['sdk-a', 'sdk-b', 'image10.img', 'image2.img', 'unknown.img'])
            for width in (1792, 1280, 768, 390):
                page.set_viewport_size({'width': width, 'height': 856})
                expect(name_header.get_by_role('button')).to_be_visible()
                expect(time_header.get_by_role('button')).to_be_visible()
                self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth - innerWidth'), 1)
        finally:
            page.close()
