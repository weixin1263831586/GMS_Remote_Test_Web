"""External knowledge sources display the actual shared GMS scan state."""

import base64
import io
import json
import os
import re
from pathlib import Path
from zipfile import ZipFile

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class RuntimeKnowledgeSourceStatusTests(RuntimeUiHarness):
    def test_duplicate_import_does_not_add_another_navigation_entry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("async () => { switchPage('notes', null); await initNotesPage(); }")
            payload = b"# Duplicate browser guide\n\nContent"
            endpoint = self.base_url + "/api/knowledge/upload"
            first = page.request.post(endpoint, multipart={"file": {
                "name": "duplicate.md", "mimeType": "text/markdown", "buffer": payload}})
            self.assertTrue(first.ok, first.text())
            imported = first.json()["data"]
            doc_id = imported["doc_id"]
            second = page.request.post(endpoint, multipart={"file": {
                "name": "duplicate-copy.md", "mimeType": "text/markdown", "buffer": payload}})
            self.assertTrue(second.ok, second.text())
            self.assertEqual(second.json()["data"]["doc_id"], doc_id)
            self.assertEqual(second.json()["data"]["import_status"], "duplicate")
            page.evaluate("space => kbSelectSpace(space)", imported["space_id"])
            row = page.locator(f'#kb-tree [data-click="kbOpenDoc"][data-a0="{doc_id}"]')
            expect(row).to_have_count(1)
            expect(row.locator(".kb-nav-label")).to_have_text("duplicate.md")
            expect(row.locator(".kb-file-suffix")).to_have_text(".md")
            expect(row.locator(".kb-nav-label")).to_have_attribute("title", "duplicate.md")
            row.click()
            expect(page.locator("[data-kb-title-text]")).to_have_text("duplicate.md")
            expect(page.locator("#kb-doc-preview h1")).to_have_text("Duplicate browser guide")
            page.locator("#kb-search-input").fill("Duplicate browser guide")
            page.locator("#kb-search-input").press("Enter")
            expect(page.locator("#kb-doc-list .kb-nav-label").filter(has_text="duplicate.md")).to_have_count(1)
        finally:
            page.close()

    def test_tree_folder_toggle_and_automatic_sort(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("async () => { switchPage('notes', null); await initNotesPage(); }")
            base = self.base_url + "/api/knowledge/"
            space = page.request.post(base + "spaces", data={"name": "Sort test space"}).json()["data"]["space_id"]
            folder = page.request.post(base + "folders", data={"space_id": space, "title": "Sort test folder"}).json()["data"]
            parent = folder["node_id"]
            for title in ("File 2", "File 10", "File 1"):
                response = page.request.post(base + "docs", data={
                    "space_id": space, "parent_id": parent, "title": title, "content_md": title,
                })
                self.assertTrue(response.ok, response.text())
            page.evaluate("space => kbSelectSpace(space)", space)
            tree = page.locator("#kb-tree")
            toggle = tree.get_by_role("button", name="折叠目录：Sort test folder")
            children = page.locator("#kb-children-" + parent)
            toggle.click()
            expect(children).to_be_hidden()
            tree.get_by_role("button", name="展开目录：Sort test folder").click()
            expect(children).to_be_visible()
            sort = page.locator("#kb-tree-sort")
            expect(sort).to_have_value("name-asc")
            heading = page.locator(".kb-directory-heading")
            self.assertAlmostEqual(heading.bounding_box()["height"], 36, delta=1)
            self.assertLessEqual(sort.bounding_box()["width"], 32)
            expect(page.locator("#page-notes .kb-layout .ui-workspace-footer")).to_have_count(0)
            for action in ("kbNewFolder", "kbNewDoc", "kbOpenUpload"):
                button = heading.locator(f'[data-click="{action}"]')
                expect(button).to_be_visible()
                box = button.bounding_box()
                self.assertAlmostEqual(box["height"], 24, delta=1)
                # The upload action is a square dense icon button; the two text
                # actions keep the shared short action width.
                self.assertAlmostEqual(box["width"], 24 if action == "kbOpenUpload" else 56, delta=1)
                self.assertAlmostEqual(box["y"] + box["height"] / 2,
                                       sort.bounding_box()["y"] + sort.bounding_box()["height"] / 2, delta=1)
            self.assertEqual(children.locator(".kb-nav-label").all_text_contents(), ["File 1", "File 2", "File 10"])
            sort.select_option("name-desc")
            self.assertEqual(children.locator(".kb-nav-label").all_text_contents(), ["File 10", "File 2", "File 1"])
            sort.select_option("manual")
            self.assertEqual(children.locator(".kb-nav-label").all_text_contents(), ["File 1", "File 10", "File 2"])
            first = children.get_by_role("button", name="File 1", exact=True)
            last = children.get_by_role("button", name="File 2", exact=True)
            last.drag_to(first, target_position={"x": 20, "y": 2})
            expect(children.locator(".kb-nav-label")).to_have_text(["File 2", "File 1", "File 10"])
            page.evaluate("() => kbRefreshAll()")
            expect(children.locator(".kb-nav-label")).to_have_text(["File 2", "File 1", "File 10"])
            remove = tree.get_by_role("button", name="删除目录：Sort test folder")
            page.evaluate("window.showConfirmDialog = async () => false")
            remove.click()
            expect(children).to_be_visible()
            page.evaluate("window.showConfirmDialog = async () => true")
            remove.click()
            expect(children).to_have_count(0)
            remaining = page.request.get(base + f"tree?space_id={space}").json()["data"]["nodes"]
            self.assertFalse(any(n["node_id"] == parent or n["parent_id"] == parent for n in remaining))
        finally:
            page.close()

    def test_folder_document_totals_include_nested_documents_and_refresh(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("async () => { switchPage('notes', null); await initNotesPage(); }")
            base = self.base_url + "/api/knowledge/"

            def create(endpoint, **data):
                response = page.request.post(base + endpoint, data=data)
                self.assertTrue(response.ok, response.text())
                return response.json()["data"]

            space = create("spaces", name="Folder count test")["space_id"]
            parent = create("folders", space_id=space, title="Rockchip")["node_id"]
            child = create("folders", space_id=space, parent_id=parent, title="Nested")["node_id"]
            empty = create("folders", space_id=space, parent_id=parent, title="Empty")["node_id"]
            create("docs", space_id=space, parent_id=parent, title="Direct", content_md="Direct")
            nested = create("docs", space_id=space, parent_id=child, title="Nested document", content_md="Nested")
            create("docs", space_id=space, title="Outside", content_md="Outside")
            page.evaluate("async (space) => { await kbLoadSpaces(); await kbSelectSpace(space); }", space)
            tree = page.locator("#kb-tree")

            def count(node):
                return tree.locator(f'[data-kb-node="{node}"] > .kb-nav-node > .kb-nav-count')

            expect(count(parent)).to_have_text("(2)")
            expect(count(child)).to_have_text("(1)")
            expect(count(empty)).to_have_text("(0)")
            expect(tree.locator('[data-click="kbOpenDoc"] .kb-nav-count')).to_have_count(0)
            page.locator('#kb-space-list [data-click="kbSelectSpace"][data-a0="' + space + '"]').wait_for()
            expect(page.locator('#kb-space-list [data-a0="' + space + '"] .kb-nav-count')).to_have_text("(3)")
            toggle = tree.get_by_role("button", name="折叠目录：Rockchip")
            toggle.click()
            expect(count(parent)).to_have_text("(2)")
            create("docs", space_id=space, parent_id=child, title="Added", content_md="Added")
            page.evaluate("() => kbRefreshAll()")
            expect(count(parent)).to_have_text("(3)")
            page.locator("#kb-tree").get_by_role("button", name="展开目录：Rockchip").click()
            expect(count(child)).to_have_text("(2)")
            response = page.request.delete(base + "nodes/" + nested["node_id"])
            self.assertTrue(response.ok, response.text())
            page.evaluate("() => kbRefreshAll()")
            expect(count(parent)).to_have_text("(2)")
            expect(count(child)).to_have_text("(1)")
            expect(count(empty)).to_have_text("(0)")
            self.assertGreater(count(parent).bounding_box()["width"], 0)
            label = tree.locator(f'[data-kb-node="{parent}"] > .kb-nav-node > .kb-nav-label')
            self.assertLessEqual(label.bounding_box()["x"] + label.bounding_box()["width"],
                                 count(parent).bounding_box()["x"] + 1)
        finally:
            page.close()

    def test_private_library_delete_confirmation_and_selection_reset(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            base = self.base_url + "/api/knowledge/"
            space = page.request.post(base + "spaces", data={"name": "Delete browser library"})
            self.assertTrue(space.ok, space.text())
            space_id = space.json()["data"]["space_id"]
            doc = page.request.post(base + "docs", data={
                "space_id": space_id, "title": "Delete browser document", "content_md": "Delete browser content",
            })
            self.assertTrue(doc.ok, doc.text())
            doc_id = doc.json()["data"]["doc_id"]
            page.evaluate("async () => { switchPage('notes', null); await initNotesPage(); await kbRefreshAll(); }")
            listing = page.locator("#kb-space-list")
            expect(listing.locator('[data-click="kbDeleteSpace"][data-a0="public_knowledge"]')).to_be_visible()
            listing.locator(f'[data-click="kbSelectSpace"][data-a0="{space_id}"]').click()
            page.locator(f'#kb-tree [data-click="kbOpenDoc"][data-a0="{doc_id}"]').click()
            expect(page.locator("#kb-doc-preview")).to_contain_text("Delete browser content")
            remove = listing.get_by_role("button", name="删除知识库：Delete browser library")
            expect(remove).to_be_visible()
            page.evaluate("window.showConfirmDialog = async () => false")
            remove.click()
            expect(remove).to_be_visible()
            self.assertTrue(page.request.get(base + "docs/" + doc_id).ok)
            page.evaluate("window.showConfirmDialog = async () => true")
            remove.click()
            expect(remove).to_have_count(0)
            expect(page.locator("#kb-doc-preview")).not_to_contain_text("Delete browser content")
            expect(listing.locator('[data-click="kbSelectSpace"].is-selected')).to_have_count(1)
            self.assertEqual(page.request.get(base + "docs/" + doc_id).status, 404)
        finally:
            page.close()

    def test_public_library_stays_first_but_default_selection_is_server_directed(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            base = self.base_url + "/api/knowledge/"
            created = page.request.post(base + "spaces", data={"name": "Preferred private library"})
            self.assertTrue(created.ok, created.text())
            private = created.json()["data"]["space_id"]
            public = "public_knowledge"

            def ordinary_spaces(route):
                response = route.fetch()
                payload = response.json()
                payload["data"]["default_space_id"] = private
                for space in payload["data"]["spaces"]:
                    if space["space_id"] == public:
                        space["can_manage"] = False
                route.fulfill(response=response, json=payload)

            page.route("**/api/knowledge/spaces", ordinary_spaces)
            page.evaluate("async () => { switchPage('notes', null); await initNotesPage(); }")
            listing = page.locator("#kb-space-list")
            rows = listing.locator('[data-click="kbSelectSpace"]')
            expect(rows.first).to_have_attribute("data-a0", public)
            expect(listing.locator('[data-click="kbSelectSpace"].is-selected')).to_have_attribute("data-a0", private)
            listing.locator(f'[data-click="kbSelectSpace"][data-a0="{public}"]').click()
            page.evaluate("() => kbRefreshAll()")
            expect(listing.locator('[data-click="kbSelectSpace"].is-selected')).to_have_attribute("data-a0", public)
        finally:
            page.close()

    def test_public_readonly_navigation_and_document_actions(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            base = self.base_url + "/api/knowledge/"
            public = "public_knowledge"
            folder = page.request.post(base + "folders", data={"space_id": public, "title": "Shared read-only folder"})
            self.assertTrue(folder.ok, folder.text())
            parent = folder.json()["data"]["node_id"]
            imported = page.request.post(base + "upload", multipart={
                "space_id": public, "parent_id": parent,
                "file": {"name": "readonly.md", "mimeType": "text/markdown", "buffer": b"# Shared read-only document"},
            })
            self.assertTrue(imported.ok, imported.text())
            doc = imported.json()["data"]
            private = page.request.post(base + "spaces", data={"name": "Private editable library"})
            self.assertTrue(private.ok, private.text())
            private_id = private.json()["data"]["space_id"]
            # Exercise the ordinary-user API capability in the real browser.
            # Actual unauthorized HTTP requests are covered by the API tests.
            def readonly_spaces(route):
                response = route.fetch()
                payload = response.json()
                for space in payload["data"]["spaces"]:
                    if space["space_id"] == public:
                        space["can_manage"] = False
                route.fulfill(response=response, json=payload)

            def readonly_doc(route):
                response = route.fetch()
                payload = response.json()
                payload["data"]["can_manage"] = False
                route.fulfill(response=response, json=payload)

            page.route("**/api/knowledge/spaces", readonly_spaces)
            page.route("**/api/knowledge/docs/" + doc["doc_id"], readonly_doc)
            page.evaluate("async () => { switchPage('notes', null); await initNotesPage(); }")
            page.evaluate("async () => { await kbSelectSpace('public_knowledge'); }")
            notice = page.locator("[data-kb-space-readonly]")
            expect(notice).to_be_visible()
            expect(notice).to_have_text("公共知识库 · 仅管理员可修改")
            listing = page.locator("#kb-space-list")
            shared_delete = listing.locator('[data-click="kbDeleteSpace"][data-a0="public_knowledge"]')
            private_delete = listing.locator(f'[data-click="kbDeleteSpace"][data-a0="{private_id}"]')
            expect(shared_delete).to_be_visible()
            expect(shared_delete).to_be_disabled()
            expect(private_delete).to_be_enabled()
            for width in (1792, 1440, 960):
                page.set_viewport_size({"width": width, "height": 856})
                shared_row = shared_delete.locator("..")
                private_row = private_delete.locator("..")
                for selector in ('.kb-nav-button', '.kb-nav-count', '[data-click="kbDeleteSpace"]'):
                    first = shared_row.locator(selector).bounding_box()
                    second = private_row.locator(selector).bounding_box()
                    self.assertAlmostEqual(first["x"] + first["width"],
                                           second["x"] + second["width"], delta=1)
                    self.assertAlmostEqual(first["height"], second["height"], delta=1)
            # Direct handler calls also respect the capability, not just disabled HTML.
            page.evaluate("() => kbDeleteSpace('public_knowledge')")
            expect(page.locator("#kb-tree")).to_contain_text("Shared read-only folder")
            for action in ("kbNewFolder", "kbNewDoc", "kbOpenUpload"):
                expect(page.locator('#page-notes [data-click="' + action + '"]')).to_be_hidden()
            expect(page.locator("#kb-tree .kb-folder-delete")).to_have_count(0)
            page.locator("#kb-tree-sort").select_option("manual")
            expect(page.locator('#kb-tree [draggable="true"]')).to_have_count(0)
            page.evaluate("id => kbOpenDoc(id)", doc["doc_id"])
            expect(page.locator("#kb-doc-preview")).to_contain_text("Shared read-only document")
            for action in ("kbEditMetadata", "kbOpenVersionUpload", "kbStartEdit", "kbDeleteCurrent", "kbSaveDoc"):
                expect(page.locator('#kb-editor [data-click="' + action + '"]')).to_be_hidden()
            detail = page.locator("#kb-side-info")
            expect(detail).to_be_hidden()
            more = page.locator("[data-kb-more-menu]")
            more.locator("summary").click()
            for action in ("kbCopyMarkdown", "kbDownloadMarkdown"):
                expect(more.locator('[data-click="' + action + '"]')).to_be_visible()
            expect(more.locator("[data-kb-original]")).to_be_visible()
            for action in ("kbEditMetadata", "kbDeleteCurrent"):
                expect(more.locator('[data-click="' + action + '"]')).to_have_count(0)
                expect(page.locator('.kb-editor-toolbar > [data-click="' + action + '"]')).to_be_hidden()
            expect(detail).to_be_hidden()
            page.evaluate("() => kbOpenUpload()")
            expect(page.locator("#kb-upload-modal")).to_be_hidden()
            page.evaluate("id => kbSelectSpace(id)", private_id)
            expect(notice).to_be_hidden()
            for action in ("kbNewFolder", "kbNewDoc", "kbOpenUpload"):
                expect(page.locator('#page-notes [data-click="' + action + '"]')).to_be_visible()
        finally:
            page.close()

    def test_navigation_width_is_temporarily_resizable(self):
        page = self.new_page()
        try:
            page.set_viewport_size({"width": 1792, "height": 960})
            self.goto_shell(page)
            workspaces = (
                ("notes", "#page-notes .kb-layout", 2),
                ("agent", "#page-agent .agent-layout", 3),
                ("test-suites", "#page-test-suites .suite-browser-layout", 2),
            )

            def open_workspace(name, selector):
                page.evaluate("(name) => switchPage(name, null)", name)
                if name == "notes":
                    page.locator('#page-notes [data-kb-view="personal"]').click()
                layout = page.locator(selector)
                expect(layout).to_be_visible()
                return layout

            for name, selector, panel_count in workspaces:
                with self.subTest(workspace=name):
                    layout = open_workspace(name, selector)
                    panels = layout.locator(":scope > .ui-workspace-panel")
                    self.assertEqual(panels.count(), panel_count)
                    navigation = panels.first
                    separator = layout.get_by_role("separator")
                    expect(separator).to_be_visible()
                    initial = navigation.bounding_box()["width"]
                    self.assertAlmostEqual(initial, 250, delta=2)
                    bounds = separator.bounding_box()
                    x, y = bounds["x"] + bounds["width"] / 2, bounds["y"] + 80
                    page.mouse.move(x, y)
                    page.mouse.down()
                    page.mouse.move(x + 180, y, steps=8)
                    page.mouse.up()
                    self.assertAlmostEqual(navigation.bounding_box()["width"], initial + 180, delta=2)
                    self.assertFalse(layout.evaluate("el => el.classList.contains('is-resizing')"))
                    self.assertGreater(panels.last.bounding_box()["width"], 0)
                    separator.focus()
                    page.keyboard.press("ArrowLeft")
                    self.assertAlmostEqual(navigation.bounding_box()["width"], initial + 164, delta=2)
                    expect(separator).to_have_attribute("aria-valuenow", "414")
                    page.keyboard.press("End")
                    self.assertLessEqual(navigation.bounding_box()["width"], 620)
                    page.keyboard.press("Home")
                    self.assertAlmostEqual(navigation.bounding_box()["width"], initial, delta=2)
                    page.keyboard.press("ArrowRight")
                    # Leave a temporary width in this workspace; other layouts must still start at 250.
                    self.assertAlmostEqual(navigation.bounding_box()["width"], initial + 16, delta=2)

            for name, selector, _ in workspaces:
                layout = open_workspace(name, selector)
                navigation = layout.locator(":scope > .ui-workspace-panel").first
                self.assertAlmostEqual(navigation.bounding_box()["width"], 266, delta=2)
                layout.get_by_role("separator").dblclick()
                self.assertAlmostEqual(navigation.bounding_box()["width"], 250, delta=2)
                page.set_viewport_size({"width": 580, "height": 900})
                expect(layout.get_by_role("separator")).to_be_hidden()
                page.set_viewport_size({"width": 1792, "height": 960})
                expect(layout.get_by_role("separator")).to_be_visible()
        finally:
            page.close()

    def test_document_details_are_collapsed_and_history_preserves_tags(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                const originalFetch = kbFetch;
                kbFetch = (url, options) => {
                    if (url === '/api/knowledge/docs/doc-1/versions') {
                        return Promise.resolve({versions: [{
                            version_id: 'v1', version_no: 1, title: '旧版本'
                        }]});
                    }
                    if (url === '/api/knowledge/docs/doc-1') {
                        return Promise.resolve({doc_id: 'doc-1', node_id: 'node-1',
                            title: '测试文档', tags: ['GMS'], content_md: '# 内容',
                            source: 'md'});
                    }
                    return originalFetch(url, options);
                };
                switchPage('notes', null);
                return kbOpenDoc('doc-1');
            }""")
            page.locator('#page-notes [data-kb-view="personal"]').click()
            toolbar = page.locator("#kb-editor .kb-editor-toolbar")
            expect(toolbar.locator('[data-click="kbStartEdit"]')).to_be_visible()
            expect(toolbar.locator('[data-click="kbSaveDoc"]')).to_be_hidden()
            toolbar.locator('[data-click="kbStartEdit"]').click()
            expect(toolbar.locator('[data-click="kbSaveDoc"]')).to_be_visible()
            self.assertEqual(page.locator('[data-click="kbAsk"], [data-click="kbToggleFavorite"]').count(), 0)
            info = page.locator("#kb-side-info")
            expect(info).to_be_hidden()
            more = toolbar.locator("[data-kb-more-menu]")
            self.assertTrue(more.evaluate("el => el === el.parentElement.lastElementChild"))
            for action in ("kbEditMetadata", "kbDeleteCurrent"):
                expect(toolbar.locator(':scope > [data-click="' + action + '"]')).to_have_count(1)
                expect(more.locator('[data-click="' + action + '"]')).to_have_count(0)
            trigger = more.locator("summary")
            toggle = more.locator("[data-kb-info-toggle]")
            expect(trigger).to_have_text("更多")
            expect(toggle).to_be_hidden()
            expect(page.locator("#page-notes .kb-layout .ui-workspace-footer")).to_have_count(0)
            trigger.click()
            expect(toggle).to_have_attribute("aria-expanded", "false")
            expect(toggle).to_have_text("文档详情")
            dropdown = more.locator(".ui-more-dropdown")
            menu_box = dropdown.bounding_box()
            trigger_box = trigger.bounding_box()
            self.assertAlmostEqual(menu_box["width"], 82, delta=1)
            self.assertAlmostEqual(menu_box["x"] + menu_box["width"],
                                   trigger_box["x"] + trigger_box["width"], delta=1)
            for item in dropdown.locator("button:visible, a:visible").all():
                self.assertAlmostEqual(item.bounding_box()["height"], 24, delta=1)
                self.assertAlmostEqual(item.bounding_box()["width"], 72, delta=1)
                self.assertEqual(item.evaluate("el => getComputedStyle(el).textAlign"), "center")
                self.assertTrue(item.evaluate("el => el.scrollWidth <= el.clientWidth + 1"))
            expect(more.locator('[data-click="kbShowHistory"]')).to_be_visible()
            expect(info).to_be_hidden()
            trigger.press("Escape")
            expect(toggle).to_be_hidden()
            trigger.click()
            toggle.click()
            expect(info).to_be_visible()
            expect(toggle).to_be_hidden()
            tags = info.locator("#kb-doc-tags")
            expect(tags).to_have_value("GMS")
            tags.fill("GMS, Android")
            trigger.click()
            more.locator('[data-click="kbShowHistory"]').click()
            expect(info.locator("[data-kb-doc-history]")).to_contain_text("旧版本")
            expect(tags).to_have_value("GMS, Android")
            expect(info.locator('[data-kb-doc-info]')).to_contain_text("md")
            trigger.click()
            toggle.click()
            expect(info).to_be_hidden()
            await_save = page.evaluate("""async () => {
                const originalFetch = kbFetch;
                let payload;
                kbFetch = (url, options) => {
                    if (url === '/api/knowledge/docs/doc-1' && options?.method === 'PUT') {
                        payload = JSON.parse(options.body);
                        return Promise.resolve({doc_id: 'doc-1'});
                    }
                    return originalFetch(url, options);
                };
                await kbSaveDoc();
                return payload;
            }""")
            self.assertEqual(await_save["tags"], "GMS, Android")
        finally:
            page.close()

    def test_document_navigation_selects_immediately_without_reloading_sidebar(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""async () => {
                switchPage('notes', null);
                await initNotesPage();
                const original = kbFetch;
                const space = 'test-navigation-space';
                const nodes = ['one', 'two', 'three'].map(id => ({
                    node_id: 'node-' + id, doc_id: id, type: 'doc', title: id, parent_id: ''
                }));
                window.kbNavigationCalls = [];
                window.kbNavigationPending = {};
                kbFetch = (url, options) => {
                    if (url === '/api/knowledge/spaces') {
                        window.kbNavigationCalls.push('spaces');
                        return Promise.resolve({spaces: [{
                            space_id: space, name: '导航测试', doc_count: 3
                        }]});
                    }
                    if (url.startsWith('/api/knowledge/tree?')) {
                        window.kbNavigationCalls.push('tree');
                        return Promise.resolve({nodes});
                    }
                    if (/^\\/api\\/knowledge\\/docs\\/(one|two|three)$/.test(url)) {
                        const id = url.split('/').at(-1);
                        window.kbNavigationCalls.push(id);
                        return new Promise((resolve, reject) => {
                            window.kbNavigationPending[id] = {
                                resolve: () => resolve({doc_id: id, node_id: 'node-' + id,
                                    space_id: space, title: id, content_md: '# ' + id,
                                    read_only: true, tags: [], current_revision: 'rev-' + id}),
                                reject, signal: options?.signal
                            };
                        });
                    }
                    return original(url, options);
                };
                kbState.currentSpace = space;
                await kbLoadSpaces();
                await kbLoadTree();
                window.kbNavigationCalls = [];
            }""")
            rows = page.locator("#kb-tree [data-click=kbOpenDoc]")
            expect(rows).to_have_count(3)
            one, two, three = (rows.and_(page.locator(f'[data-a0="{doc_id}"]')) for doc_id in ("one", "two", "three"))
            one.click()
            expect(one).to_have_class(re.compile("is-loading"))
            expect(one).to_have_attribute("aria-busy", "true")
            self.assertNotEqual(one.evaluate("node => getComputedStyle(node).backgroundColor"),
                                two.evaluate("node => getComputedStyle(node).backgroundColor"))
            one.click()
            two.click()
            expect(two).to_have_class(re.compile("is-selected"))
            expect(one).not_to_have_class(re.compile("is-selected"))
            self.assertTrue(page.evaluate("window.kbNavigationPending.one.signal.aborted"))
            page.evaluate("window.kbNavigationPending.two.resolve()")
            expect(page.locator("[data-kb-title-text]")).to_have_text("two")
            expect(two).to_have_attribute("aria-current", "true")
            page.evaluate("window.kbNavigationPending.one.resolve()")
            expect(page.locator("[data-kb-title-text]")).to_have_text("two")
            three.click()
            expect(three).to_have_attribute("aria-busy", "true")
            page.evaluate("window.kbNavigationPending.three.reject(new Error('测试加载失败'))")
            expect(two).to_have_attribute("aria-current", "true")
            expect(three).not_to_have_class(re.compile("is-selected"))
            self.assertEqual(page.evaluate("window.kbNavigationCalls"), ["one", "two", "three"])
            expect(page.locator("#kb-tree .is-selected[data-click=kbOpenDoc]")).to_have_count(1)
            # A fresh authorized response is still required, but an unchanged
            # document may reuse its previously parsed and sanitized DOM.
            page.evaluate("window.kbCachedReader = document.querySelector('#kb-doc-preview .kb-document')")
            one.click()
            page.evaluate("window.kbNavigationPending.one.resolve()")
            expect(one).to_have_attribute("aria-current", "true")
            two.click()
            page.evaluate("window.kbNavigationPending.two.resolve()")
            expect(two).to_have_attribute("aria-current", "true")
            self.assertTrue(page.evaluate(
                "window.kbCachedReader === document.querySelector('#kb-doc-preview .kb-document')"
            ))
            self.assertEqual(page.evaluate("window.kbNavigationCalls"), ["one", "two", "three", "one", "two"])
            page.evaluate("""() => {
                const doc = {...kbState.currentDoc, current_revision: 'updated',
                    content_md: '# Updated'};
                kbApplyDocumentMode(doc);
            }""")
            expect(page.locator("#kb-doc-preview h1")).to_have_text("Updated")
            self.assertFalse(page.evaluate(
                "window.kbCachedReader === document.querySelector('#kb-doc-preview .kb-document')"
            ))
        finally:
            page.close()

    def test_manual_document_read_edit_preview_and_save(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            response = page.request.post(self.base_url + "/api/knowledge/docs", data={
                "space_id": "gms", "title": "Manual guide", "content_md": "# Original\n\nRead me."
            })
            self.assertTrue(response.ok, response.text())
            doc_id = response.json()["data"]["doc_id"]
            page.evaluate("async id => { switchPage('notes', null); await initNotesPage(); await kbOpenDoc(id); }", doc_id)
            preview = page.locator("#kb-doc-preview")
            editor = page.locator("#kb-doc-content")
            edit = page.locator('[data-click="kbStartEdit"]')
            save = page.locator('[data-click="kbSaveDoc"]')
            expect(preview.locator("h1")).to_have_text("Original")
            expect(editor).to_be_hidden()
            expect(save).to_be_hidden()
            edit.click()
            expect(editor).to_be_visible()
            draft = "# Changed\n\n==new content==\n\n" + "\x60" * 3 + 'shell title="Build"\nmake systemimage\n' + "\x60" * 3
            editor.fill(draft)
            page.locator('[data-click="kbToggleDraftPreview"]').click()
            expect(preview.locator("mark")).to_have_text("new content")
            expect(preview.locator(".markdown-code-title")).to_have_text("Build")
            expect(editor).to_have_value(draft)
            page.locator('[data-click="kbToggleDraftPreview"]').click()
            expect(editor).to_be_visible()
            save.click()
            expect(preview.locator("h1")).to_have_text("Changed")
            expect(edit).to_be_visible()
            expect(editor).to_be_hidden()
            persisted = page.request.get(self.base_url + "/api/knowledge/docs/" + doc_id).json()["data"]
            self.assertEqual(persisted["content_md"], draft)
        finally:
            page.close()

    def test_manual_document_clipboard_images_survive_version_restore(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            response = page.request.post(self.base_url + "/api/knowledge/docs", data={
                "space_id": "gms", "title": "Clipboard guide", "content_md": "# Clipboard"
            })
            self.assertTrue(response.ok, response.text())
            doc_id = response.json()["data"]["doc_id"]
            endpoint = self.base_url + "/api/knowledge/docs/" + doc_id
            page.evaluate("async id => { switchPage('notes', null); await initNotesPage(); await kbOpenDoc(id); }", doc_id)
            page.locator('[data-click="kbStartEdit"]').click()
            editor = page.locator("#kb-doc-content")
            preview = page.locator("#kb-doc-preview")
            editor.fill("# Clipboard\n\n")
            editor.evaluate("""el => {
                const data = new DataTransfer();
                const encoded = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jv1sAAAAASUVORK5CYII=';
                data.items.add(new File([Uint8Array.from(atob(encoded), ch => ch.charCodeAt(0))],
                    'clipboard.png', {type: 'image/png'}));
                el.setSelectionRange(el.value.length, el.value.length);
                el.dispatchEvent(new ClipboardEvent('paste', {clipboardData: data, bubbles: true, cancelable: true}));
            }""")
            self.assertRegex(editor.input_value(), r"!\[图片\]\(paste-[a-f0-9]{32}\.png\)")
            page.locator('[data-click="kbToggleDraftPreview"]').click()
            expect(preview.locator("img.markdown-document-image")).to_be_visible()
            page.wait_for_function("() => document.querySelector('#kb-doc-preview img')?.naturalWidth === 1")
            self.assertTrue(preview.locator("img").get_attribute("src").startswith("blob:"))
            self.assertEqual(page.request.get(endpoint).json()["data"]["attachments"], [])
            page.locator('[data-click="kbToggleDraftPreview"]').click()
            page.locator('[data-click="kbSaveDoc"]').click()
            page.wait_for_function("() => document.querySelector('#kb-doc-preview img')?.naturalWidth === 1")
            saved = page.request.get(endpoint).json()["data"]
            self.assertEqual(len(saved["attachments"]), 1)
            image_url = preview.locator("img").get_attribute("src")
            self.assertIn(saved["attachments"][0]["attachment_id"], image_url)
            version = page.request.get(endpoint + "/versions").json()["data"]["versions"][0]["version_id"]
            page.locator('[data-click="kbStartEdit"]').click()
            editor.fill("# Removed")
            page.locator('[data-click="kbSaveDoc"]').click()
            expect(preview.locator("h1")).to_have_text("Removed")
            expect(preview.locator("img")).to_have_count(0)
            page.evaluate("id => kbViewVersion(id)", version)
            expect(preview.locator("img")).to_have_attribute("src", image_url)
            page.wait_for_function("() => document.querySelector('#kb-doc-preview img')?.naturalWidth === 1")
            restored = page.request.post(endpoint + "/versions/" + version + "/restore")
            self.assertTrue(restored.ok, restored.text())
            page.evaluate("() => kbReturnCurrent()")
            expect(preview.locator("img")).to_have_attribute("src", image_url)
        finally:
            page.close()

    def test_weekly_report_uses_shared_markdown_at_business_entry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""() => {
                const text = ['## Weekly', '', '> Evidence', '', '2. Item', '', '| A | B |',
                    '|---|---|', '| one | two |', '', '~~~python', 'print("hello")', '~~~',
                    '', '<img src=x onerror=alert(1)>', '', '[safe](https://example.com)'].join('\\n');
                renderWeeklyReportAi({aiSummary: text, aiProvider: 'test'});
                const root = document.querySelector('#weekly-report-ai .weekly-markdown');
                return root && {heading: root.querySelector('h2')?.textContent,
                    quote: root.querySelector('blockquote')?.textContent.trim(),
                    ordered: root.querySelector('ol')?.getAttribute('start'),
                    cells: root.querySelectorAll('tbody td').length,
                    highlight: !!root.querySelector('.hljs-string'),
                    copy: !!root.querySelector('[data-markdown-copy]'),
                    safe: !root.querySelector('img,[onerror]'),
                    href: root.querySelector('a')?.href};
            }""")
            self.assertEqual(result, {"heading": "Weekly", "quote": "Evidence", "ordered": "2",
                                      "cells": 2, "highlight": True, "copy": True, "safe": True,
                                      "href": "https://example.com/"})
        finally:
            page.close()

    def test_shared_markdown_code_metadata_and_folding(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                switchPage('notes', null);
                const fence = String.fromCharCode(96).repeat(3);
                const content = ['# Guide', '', '==highlight==', '', 'one<br />two', '',
                    fence + 'shell title="编译命令"', 'make systemimage', '', 'make vendorbootimage', fence,
                    '', fence + 'git', 'git status', fence, '',
                    '<img src=x onerror=alert(1)>'].join('\\n');
                kbApplyDocumentMode({doc_id: 'code', title: 'Guide', read_only: true, content_md: content, tags: []});
                window.codeFixture = content;
            }""")
            preview = page.locator("#kb-doc-preview")
            blocks = preview.locator(".markdown-code")
            expect(blocks).to_have_count(2)
            first = blocks.first
            expect(first.locator(".markdown-code-title")).to_have_text("编译命令")
            expect(first.locator(".markdown-code-language")).to_have_text("shell")
            expect(first.locator(".markdown-code-gutter")).to_have_text(re.compile(r"1\s+2\s+3"))
            self.assertEqual(first.locator("pre code").text_content(), "make systemimage\n\nmake vendorbootimage\n")
            expect(preview.locator("mark")).to_have_text("highlight")
            paragraph = preview.locator("p").filter(has_text=re.compile(r"^one\s*two$"))
            expect(paragraph.locator("br")).to_have_count(1)
            expect(preview.locator("img")).to_have_count(0)
            fold = first.get_by_role("button", name="折叠代码")
            self.assertEqual(fold.evaluate("el => getComputedStyle(el, '::before').borderTopWidth"), "8px")
            self.assertEqual(fold.evaluate("el => getComputedStyle(el, '::before').borderLeftWidth"), "6px")
            fold.click()
            expect(first.locator("pre")).to_be_hidden()
            expect(first.get_by_role("button", name="展开代码")).to_have_attribute("aria-expanded", "false")
            first.get_by_role("button", name="展开代码").click()
            expect(first.locator("pre")).to_be_visible()
            expect(blocks.nth(1).locator(".markdown-code-title")).to_have_text("git")
            for profile in ("agent", "redmine", "weekly"):
                result = page.evaluate("""profile => {
                    const div = document.createElement('div');
                    div.innerHTML = GmsMarkdown.render(window.codeFixture, profile);
                    return [div.querySelector('.markdown-code-title').textContent,
                        div.querySelector('mark').textContent, div.querySelectorAll('img').length];
                }""", profile)
                self.assertEqual(result, ["编译命令", "highlight", 0])
        finally:
            page.close()

    def test_pdf_outline_uses_author_bookmarks_not_parser_minor_headings(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""() => {
                const preview = document.createElement('div');
                preview.innerHTML = '<h2 class="kb-pdf-page-marker">PDF 第 1 页</h2>'
                    + '<h2>认证测试</h2><h2>5. 各测试套件说明</h2>'
                    + '<h2>5.1 CTS</h2><h2>操作步骤：</h2>';
                const matched = kbPdfBookmarkHeadings(preview, [
                    {title:'认证测试',page:1,level:1},
                    {title:'各测试套件说明',page:1,level:2},
                    {title:'CTS',page:1,level:3}
                ]);
                return matched.headings.map(node => [node.textContent, matched.levels.get(node)]);
            }""")
            self.assertEqual(result, [["认证测试", 1], ["5. 各测试套件说明", 2], ["5.1 CTS", 3]])
        finally:
            page.close()

    def test_pdf_outline_partial_matches_keep_author_tree_and_page_fallback(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                switchPage('notes', null);
                kbApplyDocumentMode({
                    doc_id: 'pdf-bookmark-partial', title: 'Guide', read_only: true,
                    source_file: 'guide.pdf', tags: [],
                    content_md: '## PDF 第 1 页\\n\\n# Chapter\\n\\n## 操作步骤：\\n\\n'
                        + '| Package | Command |\\n| --- | --- |\\n'
                        + '| android-cts-xxx-arm_64.zip | run cts-on-gsi-soc -m module_name -t case_name |\\n\\n'
                        + '## PDF 第 2 页\\n\\n## 说明：\\n\\n' + '正文\\n\\n'.repeat(60),
                    pdf_bookmarks: [
                        {title:'Chapter',page:1,level:1},
                        {title:'Original subsection',page:2,level:2},
                        {title:'Original nested entry',page:2,level:3},
                    ],
                });
            }""")
            outline = page.locator("#kb-doc-outline")
            self.assertEqual(outline.locator("option").all_text_contents(), [
                "文档大纲", "Chapter", "　Original subsection（第 2 页）",
                "　　Original nested entry（第 2 页）",
            ])
            table = page.locator("#kb-doc-preview table")
            expect(table.locator("tbody tr")).to_have_count(1)
            expect(table.locator("tbody td").nth(1)).to_have_text("run cts-on-gsi-soc -m module_name -t case_name")
            self.assertEqual(table.locator("tbody td").nth(1).evaluate("el => getComputedStyle(el).overflowWrap"), "normal")
            outline.select_option("1")
            self.assertGreater(page.locator("#kb-doc-preview").evaluate("el => el.scrollTop"), 0)
        finally:
            page.close()

    def test_readonly_document_outline_and_markdown_geometry(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                switchPage('notes', null);
                const source = [
                    '# 3. 硬件与版本要求', '## 3.1 Android Go 认证',
                    '正文含 `BUILD_WITH_GO_OPT`。', '```shell', 'echo hello', '```',
                    ...Array.from({length: 40}, (_, index) => '段落 ' + index + '\\n'),
                    '## 3.2 PX30 / RK3568 认证说明', '### 配置',
                    '```makefile', 'PRODUCT_UBOOT_CONFIG := px30', '```',
                    ...Array.from({length: 40}, (_, index) => '后续段落 ' + index + '\\n'),
                ].join('\\n');
                kbApplyDocumentMode({doc_id: 'outline', title: '配置指南', read_only: true,
                    content_md: source, tags: []});
            }""")
            outline = page.locator("#kb-doc-outline")
            preview = page.locator("#kb-doc-preview")
            expect(outline).to_be_visible()
            expect(outline.locator("option")).to_have_count(5)
            expect(preview.locator("[data-kb-section-number]")).to_have_count(0)
            expect(preview.locator("h2").first).to_have_text("3.1 Android Go 认证")
            expect(preview.locator(".markdown-code")).to_have_count(2)
            expect(page.locator("#kb-doc-content")).to_be_hidden()
            for width in (1792, 1024):
                page.set_viewport_size({"width": width, "height": 856})
                outline.select_option("")
                outline.select_option("2")
                metrics = preview.evaluate("""node => {
                    const heading = node.querySelectorAll('h2')[1];
                    return {
                        offset: heading.getBoundingClientRect().top - node.getBoundingClientRect().top,
                        inset: parseFloat(getComputedStyle(node).paddingTop),
                        overflow: node.scrollWidth > node.clientWidth + 1,
                        scroll: node.scrollTop,
                    };
                }""")
                self.assertGreater(metrics["scroll"], 0, metrics)
                self.assertAlmostEqual(metrics["offset"], metrics["inset"], delta=2, msg=str(metrics))
                self.assertFalse(metrics["overflow"], metrics)
            page.evaluate("""() => kbApplyDocumentMode({
                doc_id: 'numbered', title: '文档标题', read_only: true, tags: [],
                content_md: '# 文档标题\\n\\n## 硬件\\n\\n### 配置\\n\\n## 软件\\n\\n## 附录 A'
            })""")
            self.assertEqual(preview.locator("[data-kb-section-number]").evaluate_all(
                "nodes => nodes.map(node => [node.dataset.kbSectionNumber, node.textContent])"
            ), [["1", "硬件"], ["1.1", "配置"], ["2", "软件"]])
            expect(outline.locator("option").nth(3)).to_contain_text("1.1")
            page.evaluate("""() => kbApplyDocumentMode({
                doc_id: 'next', title: '新文档', content_md: '可编辑', tags: []
            })""")
            expect(outline).to_be_hidden()
            expect(outline.locator("option")).to_have_count(1)
            expect(page.locator("#kb-doc-content")).to_be_hidden()
            expect(page.locator("#kb-doc-preview")).to_be_visible()
            page.locator('[data-click="kbStartEdit"]').click()
            expect(page.locator("#kb-doc-content")).to_be_visible()
        finally:
            page.close()

    def test_long_outline_selection_stays_inside_compact_control(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                switchPage('notes', null);
                kbApplyDocumentMode({doc_id: 'long-outline', title: '文档标题', read_only: true,
                    content_md: '# ' + 'Rockchip Android GMS用户配置指南及非常长的章节标题'.repeat(3), tags: []});
            }""")
            outline = page.locator('#kb-doc-outline')
            expect(outline).to_be_visible()
            for width, height in ((1920, 1080), (1280, 720), (1024, 768), (390, 844)):
                page.set_viewport_size({'width': width, 'height': height})
                outline.select_option('0')
                geometry = outline.evaluate("""el => {
                    const label = el.querySelector('selectedcontent');
                    const box = el.getBoundingClientRect();
                    const rect = label.getBoundingClientRect();
                    const style = getComputedStyle(label);
                    return {
                        nowrap: style.whiteSpace === 'nowrap',
                        ellipsis: style.textOverflow === 'ellipsis',
                        clipped: label.scrollWidth > label.clientWidth,
                        inside: rect.top >= box.top - .5 && rect.bottom <= box.bottom + .5 &&
                            rect.left >= box.left - .5 && rect.right < box.right,
                        singleLine: label.scrollHeight <= label.clientHeight + 1,
                        fullText: label.textContent === el.selectedOptions[0].textContent,
                        overflow: el.scrollWidth > el.clientWidth + 1,
                    };
                }""")
                with self.subTest(width=width):
                    for key in ('nowrap', 'ellipsis', 'inside', 'singleLine', 'fullText'):
                        self.assertTrue(geometry[key], geometry)
                    self.assertFalse(geometry['overflow'], geometry)
                    self.assertTrue(geometry['clipped'], geometry)
        finally:
            page.close()

    def test_outline_picker_expands_for_chapter_labels(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                switchPage('notes', null);
                kbApplyDocumentMode({doc_id: 'wide-outline', title: '配置指南', read_only: true,
                    content_md: '# Rockchip Android GMS用户配置指南\\n\\n## 版本发布类型 (IR / MR / LR / SMR)\\n\\n## PX30 / RK3568 认证说明', tags: []});
            }""")
            outline = page.locator('#kb-doc-outline')
            for width, height in ((1920, 1080), (1792, 856), (1280, 720)):
                page.set_viewport_size({'width': width, 'height': height})
                outline.click()
                page.wait_for_function("document.getElementById('kb-doc-outline').matches(':open')")
                page.evaluate("""async () => {
                    await Promise.all(document.getAnimations().filter(a => Number.isFinite(a.effect?.getComputedTiming().endTime)).map(a => a.finished.catch(() => {})));
                }""")
                geometry = outline.evaluate("""el => {
                    const box = el.getBoundingClientRect();
                    const options = [...el.options].map(option => {
                        const rect = option.getBoundingClientRect();
                        return {left: rect.left, right: rect.right, height: rect.height};
                    });
                    return {trigger: box.width, picker: parseFloat(getComputedStyle(el, '::picker(select)').width),
                        rowHeight: options[0].height, options, viewport: innerWidth};
                }""")
                with self.subTest(width=width):
                    self.assertGreater(geometry['picker'], geometry['trigger'], geometry)
                    self.assertLessEqual(geometry['picker'], 560, geometry)
                    for row in geometry['options']:
                        self.assertAlmostEqual(row['height'], geometry['rowHeight'], delta=.5, msg=str(geometry))
                        self.assertGreaterEqual(row['left'], 0, geometry)
                        self.assertLessEqual(row['right'], geometry['viewport'], geometry)
                outline.press('Escape')
            outline.select_option('1')
            self.assertEqual(outline.input_value(), '1')
        finally:
            page.close()

    def test_document_resources_duplicate_anchors_and_scroll_follow(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("""() => {
                switchPage('notes', null);
                kbApplyDocumentMode({doc_id: 'reader', title: '长文档', read_only: true, tags: [],
                    attachments: [{attachment_id: 'local-png', original_name: '图.png'},
                        {attachment_id: 'local-txt', original_name: '配置.txt'}],
                    content_md: ['# 长文档', '[跳转](#配置-1)', '## 硬件', '### 配置',
                        ...Array.from({length: 60}, (_, i) => '段落 ' + i + '\\n'),
                        '## 软件', '### 配置', '![本地图](./图.png)', '[附件](配置.txt)',
                        '![外部图](https://example.com/image.png)', '[越界](../secret.txt)',
                        ...Array.from({length: 60}, (_, i) => '后续 ' + i + '\\n')].join('\\n')});
            }""")
            preview = page.locator("#kb-doc-preview")
            outline = page.locator("#kb-doc-outline")
            expect(preview.locator("img")).to_have_count(1)
            expect(preview.locator("img")).to_have_attribute(
                "src", "/api/knowledge/docs/reader/attachments/local-png/download?preview=true")
            expect(preview.get_by_text("附件", exact=True)).to_have_attribute(
                "href", "/api/knowledge/docs/reader/attachments/local-txt/download")
            expect(preview.locator('a[href="https://example.com/image.png"]')).to_have_count(1)
            expect(preview.locator('a[href*="secret.txt"]')).to_have_count(0)
            preview.get_by_text("跳转", exact=True).click()
            expect(outline).to_have_value("4")
            self.assertTrue(page.evaluate("""() => kbFindPreviewHeading(
                document.getElementById('kb-doc-preview'), '长文档 / 软件 / 配置') ===
                document.querySelectorAll('#kb-doc-preview h3')[1]"""))
            self.assertTrue(page.evaluate("""() => kbFindPreviewHeading(
                document.getElementById('kb-doc-preview'), '配置') === null"""))
            preview.evaluate("node => { node.scrollTop = 0; }")
            expect(outline).to_have_value("0")
            page.evaluate("""() => kbApplyDocumentMode({doc_id: 'other', title: '新文档',
                read_only: true, content_md: '# 其他', tags: []})""")
            expect(outline.locator("option")).to_have_count(2)
            expect(preview.locator("img")).to_have_count(0)
        finally:
            page.close()

    def test_uploaded_markdown_bundle_renders_real_version_resources(self):
        def archive_bytes(label):
            stream = io.BytesIO()
            with ZipFile(stream, "w") as archive:
                archive.writestr("guide.md", "# Bundle\n\n![示意图](assets/diagram.png)\n\n[附件](assets/note.txt)")
                archive.writestr("assets/diagram.png", base64.b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jv1sAAAAASUVORK5CYII="))
                archive.writestr("assets/note.txt", label)
            return stream.getvalue()

        page = self.new_page()
        try:
            self.goto_shell(page)
            response = page.request.post(self.base_url + "/api/knowledge/upload", multipart={
                "space_id": "gms",
                "file": {"name": "bundle.zip", "mimeType": "application/zip", "buffer": archive_bytes("old")},
            })
            self.assertTrue(response.ok, response.text())
            doc = response.json()["data"]
            page.evaluate("switchPage('notes', null)")
            expect(page.locator("#page-notes .kb-layout")).to_be_visible()
            page.evaluate("id => kbOpenDoc(id)", doc["doc_id"])
            preview = page.locator("#kb-doc-preview")
            image = preview.locator("img.markdown-document-image")
            expect(image).to_be_visible()
            page.wait_for_function("() => document.querySelector('#kb-doc-preview img')?.naturalWidth === 1")
            original = doc["original_attachment_id"]
            old_href = preview.get_by_text("附件", exact=True).get_attribute("href")
            self.assertIn(original, old_href)
            self.assertEqual(page.request.get(self.base_url + old_href).text(), "old")
            endpoint = self.base_url + "/api/knowledge/docs/" + doc["doc_id"]
            update = page.request.post(endpoint + "/versions/upload", multipart={
                "file": {"name": "bundle.zip", "mimeType": "application/zip", "buffer": archive_bytes("new")},
            })
            self.assertTrue(update.ok, update.text())
            page.evaluate("id => kbOpenDoc(id)", doc["doc_id"])
            new_href = preview.get_by_text("附件", exact=True).get_attribute("href")
            self.assertNotEqual(new_href, old_href)
            self.assertEqual(page.request.get(self.base_url + new_href).text(), "new")
            versions = page.request.get(endpoint + "/versions").json()["data"]["versions"]
            page.evaluate("id => kbViewVersion(id)", versions[-1]["version_id"])
            expect(preview.get_by_text("附件", exact=True)).to_have_attribute("href", old_href)
            self.assertEqual(page.request.get(self.base_url + old_href).text(), "old")
            expect(page.locator("#kb-doc-content")).to_be_hidden()
        finally:
            page.close()

    def test_upload_shows_real_stage_progress_and_elapsed_without_fake_percentage(self):
        page = self.new_page()
        pending = []
        progress = {"phase": "converting", "percent": 30, "total": 80}
        try:
            self.goto_shell(page)
            response = page.request.post(self.base_url + "/api/knowledge/spaces",
                                         data={"name": "Parser progress browser test"})
            self.assertTrue(response.ok, response.text())
            space = response.json()["data"]["space_id"]
            page.evaluate("async () => { switchPage('notes', null); await initNotesPage(); await kbRefreshAll(); }")
            page.evaluate("id => kbSelectSpace(id)", space)
            page.route("**/api/knowledge/upload", lambda route: pending.append(route))
            page.route("**/api/knowledge/upload/progress/*",
                       lambda route: route.fulfill(json={"success": True, "data": progress}))
            page.evaluate("() => kbOpenUpload()")
            page.locator("#kb-upload-input").set_input_files({
                "name": "guide.pdf", "mimeType": "application/pdf", "buffer": b"test PDF",
            })
            label = page.locator("#kb-upload-status .kb-upload-label")
            value = page.locator("#kb-upload-status .kb-upload-percent")
            expect(label).to_contain_text("Docling / OCR 解析")
            expect(label).to_contain_text("共 80 页")
            expect(value).to_have_text(re.compile(r"^耗时 \d+:\d{2}$"))
            first = value.inner_text()
            expect(value).not_to_have_text(first, timeout=5000)
            modal = page.locator("#kb-upload-modal")
            chip = page.locator("#kb-upload-minimized")
            minimize = modal.get_by_role("button", name="缩小上传窗口")
            self.assertAlmostEqual(minimize.bounding_box()["width"], 30, delta=1)
            self.assertAlmostEqual(minimize.bounding_box()["height"], 30, delta=1)
            minimize.click()
            expect(modal).to_be_hidden()
            expect(chip).to_be_visible()
            expect(chip.get_by_role("button", name="关闭")).to_be_disabled()
            progress.update(phase="exporting", completed=32, total=80)
            expect(chip.locator(".modal-minimized-title")).to_contain_text("32/80 页", timeout=5000)
            expect(chip.locator(".modal-minimized-title")).to_contain_text("阶段 40%")
            chip.get_by_role("button", name="知识库上传").click()
            expect(modal).to_be_visible()
            expect(chip).to_be_hidden()
            expect(label).to_contain_text("32/80 页", timeout=5000)
            expect(value).to_have_text("阶段 40%")
            progress.update(phase="ocr_retry", completed=32)
            expect(label).to_contain_text("第 33/80 页", timeout=5000)
            expect(value).to_have_text(re.compile(r"^耗时 \d+:\d{2}$"))
            self.assertEqual(len(pending), 1)
            minimize.click()
            expect(chip).to_be_visible()
            pending.pop().fulfill(status=400, json={"success": False, "error": "PDF 解析失败"})
            expect(chip.locator(".modal-minimized-title")).to_have_text("PDF 解析失败")
            expect(chip.get_by_role("button", name="关闭")).to_be_enabled()
            chip.get_by_role("button", name="知识库上传").click()
            expect(page.locator("#kb-upload-status")).to_have_text("PDF 解析失败")
            expect(value).to_have_count(0)
            modal.get_by_role("button", name="关闭", exact=True).click()
            expect(modal).to_be_hidden()
            expect(chip).to_be_hidden()
        finally:
            page.close()

    def test_real_pdf_upload_and_markdown_reader(self):
        if os.environ.get("GMS_PDF_LIVE_TEST") != "1":
            self.skipTest("Actual local PDF decoder is supplied by its dedicated Runner")
        from tempfile import TemporaryDirectory

        from tools.scripts.testing.audit_pdf_decoder import write_native_pdf, write_scanned_pdf

        page = self.new_page()
        try:
            self.goto_shell(page)
            with TemporaryDirectory() as scratch:
                for name, create_pdf in (("native", write_native_pdf), ("scanned", write_scanned_pdf)):
                    with self.subTest(pdf=name):
                        source = Path(scratch) / f"{name}.pdf"
                        create_pdf(source)
                        response = page.request.post(self.base_url + "/api/knowledge/upload", multipart={
                            "space_id": "gms",
                            "file": {"name": source.name, "mimeType": "application/pdf", "buffer": source.read_bytes()},
                        }, timeout=600000)
                        self.assertTrue(response.ok, response.text())
                        doc = response.json()["data"]
                        self.assertTrue(doc["read_only"])
                        page.evaluate("switchPage('notes', null)")
                        expect(page.locator("#page-notes .kb-layout")).to_be_visible()
                        page.evaluate("id => kbOpenDoc(id)", doc["doc_id"])
                        expect(page.locator("[data-kb-title-text]")).to_have_text(source.name)
                        expect(page.locator("[data-kb-title-text] .kb-file-suffix")).to_have_text(".pdf")
                        expect(page.locator("#kb-doc-preview")).to_contain_text("Android API Level 33")
                        marker = page.locator("#kb-doc-preview .kb-pdf-page-marker")
                        expect(marker).to_have_text("PDF 第 1 页")
                        self.assertEqual(marker.evaluate("el => el.getBoundingClientRect().height"), 0)
                        expect(marker).to_be_hidden()
                        self.assertNotIn("PDF 第 1 页", page.locator("#kb-doc-outline").inner_text())
                        self.assertNotIn("## PDF 第 1 页", page.evaluate("() => kbReadableMarkdown(kbState.currentDoc)"))
                        expect(page.locator("#kb-doc-content")).to_be_hidden()
        finally:
            page.close()

    def test_pdf_recovered_code_preserves_copy_and_outline(self):
        page = self.new_page()
        code = ("device:/ $ getprop | grep api_level\n"
                "[ro.board.first_api_level]: [34]    # Vendor API Level\n"
                "## Code annotation, not a heading\n"
                "[ro.llndk.api_level]: [202404]\n")
        fence = "\x60" * 3
        diff = ("src$ git diff Camera.cpp\n"
                "-    facing = EXTERNAL;\n"
                "+    facing = FRONT; ## keep annotation\n"
                "     update(facing);\n")
        markdown = ("# Guide\n## GRF validation\n\n" + fence + "shell\n" + code + fence
                    + "\n\n" + fence + "diff\n" + diff + fence + "\n\n## Next section\n")
        try:
            self.goto_shell(page)
            page.evaluate("""markdown => {
                switchPage('notes', null);
                Object.defineProperty(navigator, 'clipboard', {
                    configurable: true,
                    value: {writeText: async value => { window.copiedPdfCode = value; }}
                });
                kbApplyDocumentMode({doc_id: 'recovered-pdf', title: 'Guide.pdf',
                    read_only: true, content_md: markdown, tags: []});
            }""", markdown)
            preview = page.locator("#kb-doc-preview")
            blocks = preview.locator(".markdown-code")
            expect(blocks).to_have_count(2)
            block = blocks.first
            self.assertEqual(block.locator("pre code").text_content(), code)
            expect(block.locator(".markdown-code-language")).to_have_text("shell")
            self.assertNotIn("Code annotation", page.locator("#kb-doc-outline").inner_text())
            self.assertNotIn("Code annotation", preview.locator("h1,h2,h3,h4,h5,h6").all_text_contents())
            block.get_by_role("button", name="复制代码").click()
            page.wait_for_function("() => window.copiedPdfCode !== undefined")
            self.assertEqual(page.evaluate("() => window.copiedPdfCode"), code)
            patch = blocks.nth(1)
            expect(patch.locator(".markdown-code-language")).to_have_text("diff")
            expect(patch.locator("pre code .hljs-deletion")).to_contain_text("-    facing = EXTERNAL;")
            expect(patch.locator("pre code .hljs-addition")).to_contain_text("+    facing = FRONT;")
            self.assertEqual(patch.locator("pre code").text_content(), diff)
            patch.get_by_role("button", name="复制代码").click()
            page.wait_for_function("value => window.copiedPdfCode === value", arg=diff)
        finally:
            page.close()

    def test_rockchip_original_long_document_reader(self):
        source = os.environ.get("GMS_ROCKCHIP_READER_FIXTURE")
        if not source:
            self.skipTest("Pinned Rockchip source is supplied by the isolated lab Runner")
        document = Path(source).read_text(encoding="utf-8")
        self.assertGreater(len(document), 100000)
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.set_viewport_size({"width": 1792, "height": 856})
            page.evaluate("""() => switchPage('notes', null)""")
            expect(page.locator("#page-notes .kb-layout")).to_be_visible()
            uploaded = page.request.post(self.base_url + "/api/knowledge/upload", multipart={
                "space_id": "gms",
                "file": {"name": "Android_GMS_Developer_Guide_CN.md", "mimeType": "text/markdown",
                         "buffer": Path(source).read_bytes()},
            })
            self.assertTrue(uploaded.ok, uploaded.text())
            doc = uploaded.json()["data"]
            self.assertTrue(doc["read_only"])
            elapsed = page.evaluate("""async id => {
                const apply = kbApplyDocumentMode;
                let renderMs = 0;
                kbApplyDocumentMode = (...args) => {
                    const before = performance.now();
                    try { return apply(...args); }
                    finally { renderMs += performance.now() - before; }
                };
                const start = performance.now();
                try {
                    await kbOpenDoc(id);
                    await document.fonts.ready;
                    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
                    return {open_ms: performance.now() - start, render_ms: renderMs};
                } finally { kbApplyDocumentMode = apply; }
            }""", doc["doc_id"])
            expect(page.locator("#kb-tree")).to_contain_text("Android_GMS_Developer_Guide_CN.md")
            expect(page.locator("[data-kb-title-text]")).to_have_text("Android_GMS_Developer_Guide_CN.md")
            expect(page.locator("[data-kb-doc-status]")).to_have_text("只读")
            expect(page.locator("[data-kb-doc-status]")).to_have_attribute("title", "导入文档 · 正文只读")
            preview = page.locator("#kb-doc-preview")
            outline = page.locator("#kb-doc-outline")
            expect(preview.locator("h1").first).to_have_text("Rockchip Android GMS用户配置指南")
            android_go = preview.locator("h3").filter(has_text="Android Go 认证")
            px30 = preview.locator("h3").filter(has_text="PX30 / RK3568 认证说明")
            windows = preview.locator("h2").filter(has_text="认证窗口与平台支持")
            expect(android_go).to_have_attribute("data-kb-section-number", "3.1")
            expect(px30).to_have_attribute("data-kb-section-number", "3.2")
            expect(windows).to_have_attribute("data-kb-section-number", "4")
            self.assertGreater(outline.locator("option").count(), 100)
            self.assertGreater(preview.locator(".markdown-code").count(), 10)
            out = Path(os.environ["GMS_UI_PREVIEW_DIR"])
            out.mkdir(parents=True, exist_ok=True)
            for width, height in ((1792, 856), (1440, 900)):
                page.set_viewport_size({"width": width, "height": height})
                page.evaluate("""() => kbLocateHeading('认证概览 / 认证资质与申请路径 / Android Go 认证')""")
                metrics = preview.evaluate("""node => ({
                    overflow: node.scrollWidth > node.clientWidth + 1,
                    scroll: node.scrollTop, headings: node.querySelectorAll('h1,h2,h3,h4,h5,h6').length
                })""")
                self.assertFalse(metrics["overflow"], metrics)
                self.assertGreater(metrics["scroll"], 0, metrics)
                page.screenshot(path=str(out / f"rockchip-reader-{width}.png"), animations="disabled")
            (out / "rockchip-reader-metrics.json").write_text(json.dumps({
                "source_chars": len(document), **elapsed, "headings": metrics["headings"],
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        finally:
            page.close()

    def test_gms_requirements_status_and_sync_reuse_update_center(self):
        page = self.new_page()
        requests = []
        current = {"coverage": None, "index_consistent": False,
                   "latest_confirmed": False, "latest_scan": {"state": "failed"}}
        scan = {"running": False, "state": "failed", "source": ["gms_requirements"]}

        def reply(route, data):
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"success": True, "data": data}))

        def start(route):
            requests.append((route.request.method, route.request.url))
            scan.update(running=True, state="running", sources=[{"source_key": "gms_requirements", "state": "running", "progress_done": 0, "progress_total": 0}])
            reply(route, {"status": scan})

        try:
            page.route("**/api/knowledge/external/web-sources", lambda route: reply(route, {"sources": []}))
            page.route("**/api/gms-update-center/requirements/coverage", lambda route: reply(route, current))
            page.route("**/api/gms-update-center/scan/status", lambda route: reply(route, {"status": scan}))
            page.route("**/api/gms-update-center/scan?mode=full&source=gms_requirements", start)
            self.goto_shell(page)
            page.evaluate("switchPage('notes', null)")
            page.locator('#page-notes [data-kb-view="external"]').click()
            row = page.locator('[data-kb-source="gms_requirements"]')
            expect(row.locator("td").nth(3)).to_have_text("0")
            expect(row.locator("td").nth(4)).to_have_text("同步失败")
            source_form = page.locator("[data-kb-source-form]")
            url = source_form.get_by_role("textbox", name="知识源网址")
            url.fill("https://docs.partner.android.com/gms/policies/domains/reqs")
            source_form.get_by_role("button", name="添加").click()
            expect(url).to_have_value("")
            self.assertEqual(requests, [])
            row.get_by_role("button", name="同步", exact=True).click()
            expect(row.locator("td").nth(4)).to_have_text("同步中 0%")
            expect(row.get_by_role("button", name="同步", exact=True)).to_be_disabled()
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0][0], "POST")
            scan["sources"][0].update(fetched=1, progress_percent=10, progress_phase="preparing")
            expect(row.locator("td").nth(4)).to_have_text("同步中 10%", timeout=10000)
            scan["sources"][0].update(progress_done=45, progress_total=100,
                                      progress_percent=50, progress_phase="parsing")
            expect(row.locator("td").nth(4)).to_have_text("同步中 50%", timeout=10000)
            # Another source may become the top-level run; use the matching active run.
            partner_run = {**scan}
            scan.update(source=["cts_downloads"], sources=[], busy_sources=["cts_downloads", "gms_requirements"],
                        active_runs=[partner_run])
            partner_run["sources"][0].update(progress_done=100, progress_percent=99, progress_phase="publishing")
            expect(row.locator("td").nth(4)).to_have_text("同步中 99%", timeout=10000)
            current.update(coverage={"clause_candidates": 8, "sections": 3, "table_rows": 4},
                           index_consistent=True, latest_confirmed=True, latest_scan={"state": "ready"},
                           selector_coverage={"indexed": 12, "observed": 12, "by_label": {"CHIPSET-17": 2}})
            partner_run.update(running=False, state="completed")
            partner_run["sources"][0].update(state="ready", progress_percent=100, progress_phase="completed")
            scan.update(running=True, busy_sources=["cts_downloads"], active_runs=[], runs=[partner_run])
            expect(row.locator("td").nth(3)).to_have_text("8")
            expect(row.locator("td").nth(4)).to_have_text("已同步（待核验）")
            expect(row.locator("td").nth(2)).to_have_text("12/12 面板")
            expect(row.locator("td").nth(2)).to_have_attribute("title", "CHIPSET-17：2")
            expect(row.get_by_role("button", name="同步", exact=True)).to_be_enabled()
        finally:
            page.close()


    def test_external_source_actions_fit_and_share_right_edge(self):
        page = self.new_page()

        def reply(route, data):
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"success": True, "data": data}))

        source = {
            "id": "cdd-17", "name": "Android 17 Compatibility Definition",
            "url": "https://source.android.com/docs/compatibility/17/android-17-cdd",
            "android_version": 17, "kind": "cdd", "enabled": True,
            "revision": "fixture", "indexed_count": 4441,
        }
        try:
            page.route("**/api/knowledge/external/web-sources",
                       lambda route: reply(route, {"sources": [source]}))
            page.route("**/api/gms-update-center/requirements/coverage",
                       lambda route: reply(route, {"coverage": None, "index_consistent": False}))
            page.route("**/api/gms-update-center/scan/status",
                       lambda route: reply(route, {"status": {"running": False}}))
            self.goto_shell(page)
            page.evaluate("switchPage('notes', null)")
            page.locator('#page-notes [data-kb-view="external"]').click()
            table = page.locator("#page-notes .kb-source-table")
            expect(table.locator("tbody tr")).to_have_count(2)
            expect(table.locator("tbody tr").first.get_by_role("button")).to_have_count(6)
            for width in (1920, 1440, 1024):
                page.set_viewport_size({"width": width, "height": 960})
                metrics = table.evaluate("""table => {
                    const wrap = table.closest('[data-kb-sources]');
                    const rows = [...table.tBodies[0].rows].map(row => {
                        const group = row.querySelector('.kb-source-actions');
                        const bounds = group.getBoundingClientRect();
                        const buttons = [...group.children].map(b => b.getBoundingClientRect());
                        return {
                            fits: buttons.every(b => b.left >= bounds.left - 1
                                && b.right <= bounds.right + 1),
                            singleLine: buttons.every(b => Math.abs(b.top - buttons[0].top) <= 1),
                            right: buttons.at(-1).right,
                            aligned: Math.abs(buttons.at(-1).right - bounds.right) <= 1,
                        };
                    });
                    const form = document.querySelector('#page-notes [data-kb-source-form]');
                    const toolbarPanel = form.closest('.ui-workspace-toolbar-panel');
                    const toolbar = toolbarPanel.getBoundingClientRect();
                    const panel = wrap.getBoundingClientRect();
                    const actionHeading = table.tHead.rows[0].cells[5];
                    const labelRange = document.createRange();
                    labelRange.selectNodeContents(actionHeading);
                    const headingRect = actionHeading.getBoundingClientRect();
                    const labelRect = labelRange.getBoundingClientRect();
                    return {rows, scrollable: wrap.scrollWidth > wrap.clientWidth,
                        actionHeadingCenterDelta: Math.abs(
                            headingRect.left + headingRect.width / 2 - (labelRect.left + labelRect.width / 2)),
                        panelGap: panel.top - toolbar.bottom,
                        leftEdgeDelta: panel.left - toolbar.left,
                        rightEdgeDelta: panel.right - toolbar.right,
                        toolbarHeight: toolbar.height,
                        toolbarBottomBorder: getComputedStyle(toolbarPanel).borderBottomWidth,
                        panelTopBorder: getComputedStyle(wrap).borderTopWidth,
                        inputWidth: form.elements.name.getBoundingClientRect().width,
                        urlWidth: form.elements.url.getBoundingClientRect().width,
                        nameWidth: table.tHead.rows[0].cells[0].getBoundingClientRect().width,
                        actionWidth: table.tHead.rows[0].cells[5].getBoundingClientRect().width};
                }""")
                self.assertAlmostEqual(metrics["panelGap"], 8, delta=0.5)
                self.assertAlmostEqual(metrics["leftEdgeDelta"], 0, delta=0.5)
                self.assertAlmostEqual(metrics["rightEdgeDelta"], 0, delta=0.5)
                self.assertEqual(metrics["toolbarHeight"], 36)
                self.assertEqual(metrics["toolbarBottomBorder"], "1px")
                self.assertEqual(metrics["panelTopBorder"], "1px")
                self.assertLessEqual(metrics["inputWidth"], 301)
                if width >= 1440:
                    self.assertGreater(metrics["urlWidth"], metrics["inputWidth"])
                self.assertGreaterEqual(metrics["nameWidth"], 299)
                self.assertGreaterEqual(metrics["actionWidth"], 410)
                self.assertLessEqual(metrics["actionHeadingCenterDelta"], 1)
                for row in metrics["rows"]:
                    self.assertTrue(row["fits"] and row["singleLine"] and row["aligned"], metrics)
                    self.assertAlmostEqual(row["right"], metrics["rows"][0]["right"], delta=1)
                if width == 1024:
                    self.assertTrue(metrics["scrollable"], metrics)
                stable = table.evaluate("""table => {
                    const measure = () => [...table.querySelectorAll('.kb-source-actions > button')]
                        .map(button => {
                            const r = button.getBoundingClientRect();
                            return [r.x, r.y, r.width, r.height];
                        });
                    const same = (a, b) => a.length === b.length && a.every((rect, i) =>
                        rect.every((value, j) => Math.abs(value - b[i][j]) <= 0.5));
                    const buttons = [...table.querySelectorAll('.kb-source-actions > button')]
                        .filter(button => ['语义索引', '同步'].includes(button.textContent) && !button.disabled);
                    return buttons.map(button => {
                        const label = button.textContent;
                        const before = measure();
                        setActionButtonBusy(button, true, label === '语义索引' ? '索引中' : '同步中');
                        const during = measure();
                        const busy = button.disabled && button.getAttribute('aria-busy') === 'true';
                        setActionButtonBusy(button, false);
                        return {label, busy, stable: same(before, during) && same(before, measure()),
                            restored: button.textContent === label && !button.disabled};
                    });
                }""")
                self.assertEqual(len(stable), 3)
                for item in stable:
                    self.assertTrue(item["busy"] and item["stable"] and item["restored"], item)
            page.set_viewport_size({"width": 1920, "height": 960})
            page.evaluate("""() => {
                window.__openedSourceUrls = [];
                window.open = (...args) => { window.__openedSourceUrls.push(args); return null; };
            }""")
            table.locator("tbody tr").first.get_by_role("button", name="打开网址", exact=True).click()
            table.locator('[data-kb-source="gms_requirements"]').get_by_role(
                "button", name="打开网址", exact=True).click()
            self.assertEqual(page.evaluate("window.__openedSourceUrls"), [
                [source["url"], "_blank", "noopener,noreferrer"],
                ["https://docs.partner.android.com/gms/policies/domains/reqs",
                 "_blank", "noopener,noreferrer"],
            ])
            self.assertEqual(table.get_by_role("button", name="打开网址", exact=True).count(), 2)
        finally:
            page.close()


    def test_semantic_index_builds_remaining_batches_and_stops_without_progress(self):
        page = self.new_page()
        calls = []
        state = {"status": "empty", "indexed": 0, "total": 260, "coverage_complete": False}

        def reply(route, data):
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"success": True, "data": data}))

        def sync(route):
            calls.append(route.request.method)
            if len(calls) <= 3:
                state["indexed"] = min(260, state["indexed"] + 128)
                state["coverage_complete"] = state["indexed"] == 260
                state["status"] = "ready" if state["coverage_complete"] else "partial"
            reply(route, state)

        try:
            page.route("**/api/knowledge/external/web-sources", lambda route: reply(route, {"sources": []}))
            page.route("**/api/gms-update-center/requirements/coverage", lambda route: reply(route, {}))
            page.route("**/api/gms-update-center/scan/status", lambda route: reply(route, {}))
            page.route("**/api/knowledge/semantic-index", lambda route: reply(route, {
                "status": "ready", "indexed": 1, "total": 1, "coverage_complete": True,
            }))
            page.route("**/api/knowledge/external/wiki-semantic-index", lambda route: reply(route, state))
            page.route("**/api/knowledge/external/wiki-semantic-index?batch_size=128", sync)
            self.goto_shell(page)
            page.evaluate("switchPage('notes', null)")
            root = page.locator("#page-notes")
            personal = root.locator("[data-kb-personal-index]")
            expect(personal).to_be_visible()
            with page.expect_response("**/api/knowledge/semantic-index"):
                personal.get_by_role("button", name="语义索引").click()
            root.get_by_role("tab", name="外部知识源").click()
            web_sources = root.locator("[data-kb-external]")
            expect(web_sources.locator('[data-kb-source="gms_requirements"]')).to_be_visible()
            expect(web_sources.get_by_text("Android Internals Wiki", exact=True)).to_have_count(0)
            expect(personal).to_be_hidden()
            form = web_sources.locator("[data-kb-source-form]")
            form.get_by_role("textbox", name="知识源网址").fill("https://github.com/Gracker/android-internals-wiki")
            form.get_by_role("button", name="添加").click()
            expect(root.get_by_role("tab", name="Android机制")).to_have_attribute("aria-selected", "true")
            wiki = root.locator("[data-kb-wiki]")
            expect(web_sources).to_be_hidden()
            expect(wiki.get_by_role("link", name="GitHub 上游")).to_have_attribute(
                "href", "https://github.com/Gracker/android-internals-wiki")
            page.evaluate("window.showConfirmDialog = async () => true")
            button = wiki.get_by_role("button", name="语义索引", exact=True)
            with page.expect_response(lambda response: response.url.endswith("?batch_size=128")
                                      and state["coverage_complete"]):
                button.click()
            expect(button).to_be_enabled(timeout=10000)
            self.assertEqual(calls, ["POST", "POST", "POST"])
            self.assertTrue(state["coverage_complete"])
            state.update(status="partial", indexed=128, coverage_complete=False)
            with page.expect_response("**/api/knowledge/external/wiki-semantic-index?batch_size=128"):
                button.click()
            expect(button).to_be_enabled(timeout=10000)
            self.assertEqual(len(calls), 4)
        finally:
            page.close()

    def test_scan_asks_for_elevation_before_posting_for_a_non_admin_session(self):
        """An un-elevated session must not send a request that is certain to be
        refused: browsers log every 4xx, so the expected 403 reads like a bug.
        Declining the prompt must send nothing at all."""
        page = self.new_page()
        posts = []

        def scan_status(route):
            route.fulfill(
                status=200, content_type="application/json",
                body=json.dumps({"success": True, "data": {"status": {
                    "running": False, "busy_sources": [], "active_runs": [], "runs": [],
                    "task_sources": {"requirements": ["gms_requirements"]},
                }}}),
            )

        try:
            page.route("**/api/gms-update-center/scan/status", scan_status)
            page.route(
                "**/api/gms-update-center/scan?**",
                lambda route: posts.append(route.request.url) or route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"success": True, "data": {"status": {
                        "run_id": 1, "source": ["gms_requirements"], "running": True,
                    }}}),
                ),
            )
            self.goto_shell(page)
            # A plain user without an active elevation grant, plus a prompt the
            # user cancels.
            scenario = page.evaluate("""() => {
                state.currentUser = {username: 'normal', role: 'user'};
                state.elevated = false;
                window.__prompts = [];
                window.requestElevatedAccess = label => {
                    window.__prompts.push(label);
                    return Promise.resolve(false);
                };
                return typeof GmsScanController;
            }""")
            self.assertEqual(scenario, "object")

            cancelled = page.evaluate("""async () => {
                const controller = GmsScanController.create({});
                await controller.refresh();
                const run = await controller.start('requirements', 'full', 'GMS 需求条款');
                return {run, prompts: window.__prompts, usable: controller.canStart('requirements')};
            }""")
            self.assertIsNone(cancelled["run"], cancelled)
            self.assertEqual(len(cancelled["prompts"]), 1, cancelled)
            self.assertIn("GMS 需求条款", cancelled["prompts"][0])
            self.assertEqual(posts, [], "a declined prompt must not reach the server")

            granted = page.evaluate("""async () => {
                window.requestElevatedAccess = () => Promise.resolve(true);
                const controller = GmsScanController.create({});
                await controller.refresh();
                return controller.start('requirements', 'full', 'GMS 需求条款');
            }""")
            self.assertIsNotNone(granted, granted)
            self.assertEqual(len(posts), 1, posts)
            self.assertEqual(page.evaluate("() => window.__prompts.length"), 1)
        finally:
            page.close()
