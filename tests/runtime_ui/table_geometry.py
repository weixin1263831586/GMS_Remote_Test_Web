"""Rendered data table, status and utility workspace geometry checks."""




class TableGeometryMixin:
    def test_shared_scroll_rows_center_content_without_changing_cell_layout(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""() => {
                const host = document.createElement('div');
                host.style.cssText = 'position:fixed;top:0;left:0;width:360px;height:180px';
                host.innerHTML = '<table class="ui-table ui-table--scroll-rows" style="--ui-scroll-table-columns:1fr 1fr 1fr">'
                    + '<thead><tr><th>名称</th><th>状态</th><th>操作</th></tr></thead>'
                    + '<tbody><tr><td>普通文本</td><td><span class="ui-status">正常</span></td>'
                    + '<td><div class="ui-table-actions"><button>确认</button></div></td></tr></tbody></table>';
                document.body.append(host);
                try {
                    const rect = node => node.getBoundingClientRect();
                    const center = box => (box.top + box.bottom) / 2;
                    return [...host.querySelectorAll('th, td')].map(cell => {
                        const range = document.createRange();
                        range.selectNodeContents(cell);
                        const child = cell.querySelector('button, .ui-status');
                        const content = child ? rect(child) : range.getBoundingClientRect();
                        return {height: rect(cell).height, delta: center(content) - center(rect(cell)),
                            align: getComputedStyle(cell).alignContent,
                            display: getComputedStyle(cell).display};
                    });
                } finally { host.remove(); }
            }""")
            self.assertEqual(len(result), 6, result)
            for cell in result:
                self.assertAlmostEqual(cell["height"], 36, delta=1, msg=str(result))
                self.assertEqual(cell["align"], "center", result)
                self.assertEqual(cell["display"], "block", result)
                self.assertLessEqual(abs(cell["delta"]), 3, result)
        finally:
            page.close()

    def test_data_table_empty_rows_and_action_heading(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            geometry = page.evaluate("""() => {
                const host = document.createElement('div');
                host.innerHTML = '<table class="ui-table"><thead><tr><th>名称</th>'
                  + '<th>操作</th></tr></thead><tbody>'
                  + '<tr id="empty-row"></tr><tr id="empty-cells"><td></td><td></td></tr>'
                  + '<tr id="data-row"><td>设备</td><td></td></tr>'
                  + '<tr id="state-row"><td colspan="2">暂无数据</td></tr>'
                  + '<tr id="control-row"><td></td><td><input></td></tr>'
                  + '<tr id="group-row" class="group-row"><td></td><td></td></tr>'
                  + '</tbody></table>'
                  + '<table class="md-table"><tbody><tr id="document-row">'
                  + '<td></td></tr></tbody></table>';
                document.body.appendChild(host);
                const notes = document.getElementById('page-notes');
                const table = document.createElement('table');
                table.className = 'list-table kb-source-table';
                table.innerHTML = '<thead><tr><th>名称</th><th>地址</th><th>操作</th></tr></thead>'
                  + '<tbody><tr><td>来源</td><td>URL</td><td><button>编辑</button></td></tr></tbody>';
                notes.appendChild(table);
                try {
                    const ids = ['empty-row', 'empty-cells', 'data-row', 'state-row',
                                 'control-row', 'group-row', 'document-row'];
                    return {
                        rows: Object.fromEntries(ids.map(id => [
                            id, getComputedStyle(host.querySelector('#' + id)).display
                        ])),
                        heading: getComputedStyle(table.tHead.rows[0].cells[2]).textAlign,
                        action: getComputedStyle(table.tBodies[0].rows[0].cells[2]).textAlign,
                    };
                } finally {
                    host.remove();
                    table.remove();
                }
            }""")
            for key in ("empty-row", "empty-cells"):
                self.assertEqual(geometry["rows"][key], "none", geometry)
            for key in ("data-row", "state-row", "control-row", "group-row", "document-row"):
                self.assertEqual(geometry["rows"][key], "table-row", geometry)
            self.assertEqual(geometry["heading"], "center", geometry)
            self.assertEqual(geometry["action"], "right", geometry)
        finally:
            page.close()

    def test_policy_evidence_does_not_create_blank_dom_rows(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""() => {
                const row = values => ({table_index: 0, headers: ['版本', '要求'], values});
                const render = values => renderGmsPolicyEvidence({
                    sections: [{title: '测试证据', table_rows: values.map(row), clauses: [{
                        requirement_id: 'VSR-1-001', context_text: '适用于支持 Vulkan 的芯片',
                        original_text: '必须声明能力',
                    }]}],
                });
                const host = document.createElement('div');
                document.body.append(host);
                try {
                    const counts = [];
                    for (const values of [
                        [[], [' ', null], ['16', '3 GB'], ['17', ''], [0, false]],
                        [[], [' ', null]],
                        [['16', '3 GB']],
                    ]) {
                        host.replaceChildren(render(values));
                        counts.push({tables: host.querySelectorAll('table').length,
                            condition: [...host.children[0].querySelectorAll(':scope > p')]
                                .some(node => node.textContent.includes('适用于支持 Vulkan 的芯片')),
                            rows: [...host.querySelectorAll('tbody tr')].map(tr =>
                                [...tr.cells].map(td => td.textContent))});
                    }
                    return counts;
                } finally { host.remove(); }
            }""")
            self.assertEqual(result, [
                {"condition": True, "tables": 1, "rows": [["16", "3 GB"], ["17", ""], ["0", "false"]]},
                {"condition": True, "tables": 0, "rows": []},
                {"condition": True, "tables": 1, "rows": [["16", "3 GB"]]},
            ])
        finally:
            page.close()

    def test_embedded_status_renderers_use_shared_badge_geometry(self):
        page = self.new_page()
        try:
            page.set_viewport_size({"width": 1440, "height": 900})
            cases = (
                ("cluster", "badge", ["online", "external_busy", "failed"]),
                ("gerrit-dashboard", "renderGerritStatus", ["MERGED", "NEW", "ABANDONED"]),
            )
            for module, renderer, values in cases:
                page.goto(f"{self.base_url}/{module}", wait_until="domcontentloaded")
                page.wait_for_function("(name) => typeof window[name] === 'function'", arg=renderer)
                geometry = page.evaluate(
                    """({renderer, values}) => {
                        const sample = document.createElement('div');
                        sample.style.cssText = 'position:fixed;top:0;left:0;z-index:9999';
                        sample.innerHTML = values.map(value => window[renderer](value)).join('');
                        document.body.append(sample);
                        const badges = [...sample.children].map(node => {
                            const css = getComputedStyle(node);
                            return {role:node.classList.contains('ui-status'),
                                    height:node.getBoundingClientRect().height,
                                    radius:parseFloat(css.borderTopLeftRadius),
                                    nowrap:css.whiteSpace, display:css.display,
                                    tone:css.getPropertyValue('--status-color').trim()};
                        });
                        sample.remove();
                        return badges;
                    }""", {"renderer": renderer, "values": values},
                )
                self.assertEqual(len(geometry), 3)
                for badge in geometry:
                    self.assertTrue(badge["role"], badge)
                    self.assertGreaterEqual(badge["height"], 24, badge)
                    self.assertEqual(badge["radius"], 6, badge)
                    self.assertEqual(badge["nowrap"], "nowrap", badge)
                    self.assertEqual(badge["display"], "inline-flex", badge)
                self.assertEqual(len({badge["tone"] for badge in geometry}), 3, geometry)
        finally:
            page.close()

    def test_utility_cards_use_shared_chrome_and_no_inline_button_styles(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            result = page.evaluate("""() => {
                const fixture = document.createElement('div');
                fixture.className = 'tools-grid-frame';
                fixture.innerHTML = toolsRenderCategorySection({
                    category:'fixture',catIndex:0,icon:'📁',count:1,
                    cardsHtml:ut_createToolCard({title:'Fixture',url:'https://example.invalid'},'fixture',0,'#9479e9')
                });
                document.body.append(fixture);
                const card = fixture.querySelector('.tool-card');
                const css = getComputedStyle(card);
                const value = {shared:card.classList.contains('ui-card'),
                    radius:css.borderTopLeftRadius,
                    border:css.borderTopWidth,
                    actions:[...fixture.querySelectorAll('button')].map(button => ({
                        action:button.dataset.toolsAction,inline:button.hasAttribute('style')
                    }))};
                fixture.remove();
                return value;
            }""")
            self.assertTrue(result["shared"], result)
            self.assertEqual(result["radius"], "6px", result)
            self.assertEqual(result["border"], "2px", result)
            self.assertTrue(result["actions"], result)
            self.assertFalse(any(item["inline"] for item in result["actions"]), result)
        finally:
            page.close()

    def test_utility_pages_share_exact_card_and_action_coordinates(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width in (1920, 1792, 1440, 390):
                page.set_viewport_size({"width": width, "height": 900})
                result = {}
                for name in ("websites", "tools"):
                    page.evaluate("(name) => switchPage(name, null)", name)
                    result[name] = page.evaluate("""name => {
                        const root = document.getElementById('page-' + name);
                        const grid = root.querySelector('.tools-grid-frame');
                        const render = name === 'tools' ? ut_createToolCard : renderToolCard;
                        // A download-only tool renders the same action set on both
                        // pages; the download action itself is covered below.
                        const tool = {title:'Fixture',tool_id:'fixture'};
                        grid.innerHTML = toolsRenderCategorySection({
                            category:'Fixture',catIndex:0,icon:'📁',count:1,
                            cardsHtml:render(tool,'Fixture',0,'#9479e9')
                        });
                        const rect = selector => {
                            const r = root.querySelector(selector).getBoundingClientRect();
                            return {x:r.x,y:r.y,width:r.width,height:r.height};
                        };
                        return Object.fromEntries([
                            '.category-section','.category-header',
                            '[data-tools-action="add-tool"]','[data-tools-action="delete-category"]',
                            '.tool-card','.tool-icon','.tool-title','.tool-actions',
                            '.tool-actions .act-edit','.tool-actions .act-danger','.tools-add-category'
                        ].map(selector => [selector, rect(selector)]));
                    }""", name)
                self.assertEqual(result["websites"], result["tools"], result)
                self.assertEqual(result["tools"][".category-header"]["height"], 36)
                for name in ("tools", "websites"):
                    for selector in (".tool-actions .act-edit", ".tool-actions .act-danger"):
                        self.assertEqual(result[name][selector]["height"], 24, result)
                        self.assertGreaterEqual(result[name][selector]["width"], 24, result)
            # The tools page keeps its download action for a URL tool, rendered
            # through the same shared action template and control height.
            page.evaluate("switchPage('tools', null)")
            download = page.evaluate("""() => {
                const root = document.getElementById('page-tools');
                const grid = root.querySelector('.tools-grid-frame');
                grid.innerHTML = toolsRenderCategorySection({category:'Fixture',catIndex:0,icon:'📁',count:1,
                    cardsHtml:ut_createToolCard({title:'Fixture',url:'https://example.invalid',tool_id:'fixture'},
                        'Fixture',0,'#9479e9')});
                const action = root.querySelector('[data-tools-action="download-tool"]');
                const rect = action.getBoundingClientRect();
                return {height: rect.height, width: rect.width,
                    className: action.className};
            }""")
            self.assertEqual(download["height"], 24, download)
            self.assertIn("btn-act", download["className"], download)
        finally:
            page.close()

    def test_report_row_actions_use_shared_classes(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('reports', null)")
            result = page.evaluate("""() => {
                displayTestReports([{timestamp:'shared-actions',report_name:'shared-actions',
                    test_type:'CTS',pass:1,fail:0,total:1}]);
                const group = document.querySelector('#reports-table-body .ui-table-actions');
                return {display:getComputedStyle(group).display,
                    wrap:getComputedStyle(group).flexWrap,
                    actions:[...group.querySelectorAll('button')].map(button => ({
                        action:button.dataset.action,inline:button.hasAttribute('style')
                    }))};
            }""")
            self.assertEqual(result["display"], "flex")
            self.assertEqual(result["wrap"], "wrap")
            self.assertEqual([item["action"] for item in result["actions"]],
                             ["analyze", "retry", "results", "logs", "download", "delete"])
            self.assertFalse(any(item["inline"] for item in result["actions"]))
        finally:
            page.close()

    def test_report_identity_columns_fit_and_narrow_view_scrolls_inside_table(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('reports', null)")
            page.wait_for_function(
                "document.getElementById('page-reports').classList.contains('active')"
            )
            for width, height in ((1920, 1080), (1792, 856), (1440, 900), (390, 844)):
                with self.subTest(width=width):
                    page.set_viewport_size({"width": width, "height": height})
                    geometry = page.evaluate("""async () => {
                        await document.fonts.ready;
                        displayTestReports([{
                            timestamp:'2026.12.01_17.26.59',
                            report_name:'2026.11.26_15.38.54.930_5361',
                            display_client_id:'hcq@172.16.14.233',
                            test_type:'GTS-INTERACTIVE',
                            suite_path:'/suite/android-gts-17_r12-build123/android-gts/tools',
                            worker_id:'ats-worker-controller',
                            pass:12345678,fail:23456789,total:35802467
                        }, {
                            timestamp:'long-suite', test_type:'VTS',
                            suite_path:'/suite/android-vts-' + 'long-version-'.repeat(5) + '/tools'
                        }]);
                        const root = document.querySelector('#page-reports');
                        const wrap = root.querySelector('.list-table-wrap');
                        const table = root.querySelector('.list-table');
                        const headers = [...table.tHead.rows[0].cells];
                        const cells = [...table.tBodies[0].rows[0].cells];
                        const bounds = node => node.getBoundingClientRect();
                        const actions = [...cells[9].querySelectorAll('button')];
                        const overflow = table.tBodies[0].rows[1].cells[2];
                        return {
                            widths: headers.map(n => bounds(n).width),
                            aligned: cells.every((n,i) =>
                                bounds(n).left === bounds(headers[i]).left &&
                                bounds(n).width === bounds(headers[i]).width),
                            fits: cells.slice(0,9).every(n => n.scrollWidth <= n.clientWidth + 1),
                            cellOverflow: cells.slice(0,9).map(n => ({text:n.textContent.trim(), width:n.clientWidth, scroll:n.scrollWidth})),
                            identityAndCounts: cells.slice(4,8).map(n => {
                                const range = document.createRange();
                                range.selectNodeContents(n);
                                const textRect = range.getBoundingClientRect();
                                const cellRect = bounds(n);
                                const css = getComputedStyle(n);
                                return {
                                    value: n.textContent.trim(),
                                    fontSize: css.fontSize,
                                    lineCount: range.getClientRects().length,
                                    fits: textRect.left >= cellRect.left + parseFloat(css.paddingLeft) - 1 &&
                                          textRect.right <= cellRect.right - parseFloat(css.paddingRight) + 1
                                };
                            }),
                            rowHeight: bounds(cells[0]).height,
                            headerHeight: bounds(headers[0]).height,
                            actionTops: actions.map(n => bounds(n).top),
                            actionCount: actions.length,
                            actionLeftGap: bounds(actions[0]).left - bounds(cells[9]).left,
                            actionRightGap: bounds(cells[9]).right - bounds(actions.at(-1)).right,
                            actionFits: actions.every(n => bounds(n).right <= bounds(cells[9]).right),
                            longSuiteTitle: overflow.title,
                            longSuiteEllipsis: getComputedStyle(overflow).textOverflow,
                            longSuiteOverflow: overflow.scrollWidth > overflow.clientWidth,
                            tableWidth: bounds(table).width,
                            wrapWidth: wrap.clientWidth,
                            wrapScrollWidth: wrap.scrollWidth,
                            rootWidth: root.clientWidth,
                            rootScrollWidth: root.scrollWidth
                        };
                    }""")
                    self.assertGreaterEqual(geometry["widths"][1], 129, geometry)
                    self.assertAlmostEqual(geometry["widths"][2], 216, delta=1, msg=str(geometry))
                    self.assertGreaterEqual(geometry["widths"][3], 175, geometry)
                    self.assertGreaterEqual(geometry["widths"][4], 219, geometry)
                    for column_width in geometry["widths"][5:8]:
                        self.assertGreaterEqual(column_width, 99 if width == 1920 else 83, geometry)
                    self.assertEqual(
                        [cell["value"] for cell in geometry["identityAndCounts"]],
                        ["2026.11.26_15.38.54.930_5361", "12345678", "23456789", "35802467"],
                    )
                    for count in geometry["identityAndCounts"]:
                        self.assertTrue(count["fits"], geometry)
                        self.assertEqual(count["lineCount"], 1, geometry)
                        self.assertEqual(count["fontSize"], "12px", geometry)
                    self.assertTrue(geometry["aligned"], geometry)
                    self.assertTrue(geometry["fits"], geometry)
                    self.assertEqual(geometry["rowHeight"], 36, msg=str(geometry))
                    self.assertEqual(geometry["headerHeight"], 36, msg=str(geometry))
                    self.assertEqual(geometry["actionCount"], 6, geometry)
                    self.assertAlmostEqual(geometry["widths"][9], 420, delta=1, msg=str(geometry))
                    for gap in (geometry["actionLeftGap"], geometry["actionRightGap"]):
                        self.assertGreaterEqual(gap, 9, geometry)
                        self.assertLessEqual(gap, 32, geometry)
                    self.assertTrue(geometry["actionFits"], geometry)
                    self.assertEqual(max(geometry["actionTops"]) - min(geometry["actionTops"]), 0, geometry)
                    self.assertTrue(geometry["longSuiteOverflow"], geometry)
                    self.assertEqual(geometry["longSuiteEllipsis"], "ellipsis", geometry)
                    self.assertIn("long-version-", geometry["longSuiteTitle"], geometry)
                    self.assertLessEqual(geometry["rootScrollWidth"], geometry["rootWidth"] + 1, geometry)
                    if width >= 1792:
                        self.assertLessEqual(geometry["wrapScrollWidth"], geometry["wrapWidth"] + 1, geometry)
                    else:
                        self.assertGreater(geometry["wrapScrollWidth"], geometry["wrapWidth"], geometry)
        finally:
            page.close()
