let gmsPolicyDetailGroup = 0;

function matchingGmsFeatureMinimum(result) {
    const matches = (result.feature_marked_matches || 0) + (result.feature_applicability_matches || 0);
    if (!result.requested_feature || !result.requested_android_version
        || result.index_consistent !== true || result.latest_scan_confirmed !== true
        || result.revision_text_scope !== 'active_markup_only' || result.truncated
        || !matches || !result.sections?.length) return null;

    // Summarize only the explicit minimum-version form in the source clause.
    const minimumRule = /^\[[\w.-]+\] MUST provide the ([\w.]+) feature flag, with version (\d{1,10}) \((0x[0-9a-f]{1,9}), corresponding to YYYY-MM-DD date (\d{4}-\d{2}-\d{2})\) or higher\.$/i;
    const clauses = [];
    for (const section of result.sections) {
        if (section.table_rows?.length || section.structured_evidence?.notes?.length
            || section.media?.length || !section.clauses?.length) return null;
        for (const clause of section.clauses) {
            const match = minimumRule.exec(clause.original_text);
            if (!match || match[1].toLowerCase() !== result.requested_feature
                || Number(match[2]) !== Number(match[3])
                || (clause.version_match_basis !== 'scope_condition' && (
                    !['added', 'changed'].includes(clause.change_kind)
                    || clause.change_version !== 'Android ' + result.requested_android_version))) return null;
            clauses.push({section, clause, version: match[2], hex: match[3].toLowerCase(), date: match[4]});
        }
    }
    const first = clauses[0];
    if (clauses.length !== matches || clauses.some(item =>
        item.version !== first.version || item.date !== first.date)) return null;
    clauses.sort((a, b) => Number(b.section.selector_panel?.label === 'DEVICE')
        - Number(a.section.selector_panel?.label === 'DEVICE'));
    return {version: first.version, hex: first.hex, date: first.date, clauses};
}

function appendGmsFeatureConditions(card, context, addText) {
    const boardCondition = /^(?:devices (running|launching with) Android (\d{2}) or higher and with )?chipsets that (?:both )?set ro\.board\.first_api_level or ro\.board\.api_level to (\d{6})( or higher)?( and support Vulkan)?:$/i;
    const match = boardCondition.exec(context);
    if (!match) {
        addText(card, 'p', context || '适用条件见条款原文');
        return;
    }
    const [, osState, version, apiLevel, higher, vulkan] = match;
    const conditions = document.createElement('dl');
    const row = label => {
        addText(conditions, 'dt', label);
        return addText(conditions, 'dd', '');
    };
    if (osState) {
        row(osState.toLowerCase() === 'running' ? '运行版本' : '首发版本').textContent =
            'Android ' + version + ' 或更高';
    }
    addText(row('板级 API'), 'code', (higher ? '≥ ' : '= ') + apiLevel);
    const properties = row('芯片属性');
    addText(properties, 'code', 'ro.board.first_api_level');
    properties.append(' 或 ');
    addText(properties, 'code', 'ro.board.api_level');
    if (vulkan) row('图形支持').textContent = '支持 Vulkan';
    card.append(conditions);
}

function appendPolicyTable(container, rows, addText) {
    const headers = rows[0].headers;
    const version = rows[0].version_column;
    const groups = new Map();
    for (const [index, heading] of headers.entries()) {
        const parts = heading.split(' / ');
        if (parts.length < 2) continue;
        const group = parts[0];
        if (!groups.has(group)) groups.set(group, []);
        groups.get(group).push([index, parts.slice(1).join(' / ')]);
    }
    const grouped = groups.size > 1 && Number.isInteger(version);
    const fields = grouped ? [...groups] : [['', headers.map((label, index) => [index, label])]];
    if (grouped) {
        const assigned = new Set([...groups.values()].flat().map(([index]) => index));
        const extra = headers.map((label, index) => [index, label])
            .filter(([index]) => index !== version && !assigned.has(index));
        if (extra.length) fields.push(['表格其他列', extra]);
    }
    for (const [order, [caption, columns]] of fields.entries()) {
        const parent = grouped && order > 0 ? addText(container, 'details', '') : container;
        if (grouped) {
            addText(parent, order > 0 ? 'summary' : 'strong', caption);
            columns.unshift([version, headers[version]]);
        }
        const wrapper = addText(parent, 'div', '');
        wrapper.className = 'agent-answer-table';
        const table = addText(wrapper, 'table', '');
        table.className = 'list-table';
        const headerRow = table.createTHead().insertRow();
        for (const [, label] of columns) addText(headerRow, 'th', label).scope = 'col';
        const body = table.createTBody();
        for (const row of rows) {
            const tr = body.insertRow();
            for (const [index] of columns) tr.insertCell().textContent = row.values[index] ?? '';
        }
    }
}

function renderPolicyTopic(block, result, addText, addPolicyLink) {
    const requested = result.requested_policy_versions || [];
    block.className = 'gms-policy-answer';
    const header = addText(block, 'header', '');
    addText(header, 'h3', 'Google Partner 官方政策');
    addText(header, 'p', result.topic_title || '索引证据');
    if (requested.length) addText(header, 'p', '查询版本：Android ' + requested.join('、'));
    if (result.requested_chipset) addText(header, 'p', '面板：' + result.requested_chipset);
    if (result.index_consistent !== true) {
        addText(block, 'p', '官方索引目前不可用，请核对同步状态。');
        return;
    }
    if (result.latest_scan_confirmed === false && result.refresh_status !== 'partner_session_unverified') {
        addText(block, 'p', '当前显示上次成功同步的证据。');
    }
    if (!result.sections?.length) {
        addText(block, 'p', requested.length || result.requested_chipset ? '官方索引中未找到所查范围的对应证据。'
            : '官方索引中未找到匹配章节，请尝试更具体的技术术语或条款编号。');
        return;
    }
    if (result.truncated) addText(block, 'p', '当前结果仅显示匹配章节的一部分。');
    if (result.topic_match === 'content' || result.topic_match === 'heading_candidate') {
        addText(block, 'p', '以下为关键词命中的候选章节，请核对对应条款。');
    }
    const notes = new Map();
    for (const [index, section] of result.sections.entries()) {
        const sectionTitle = section.title?.split(' / ').at(-1) || '匹配章节';
        const scopedTable = section.table_rows?.some(row => Number.isInteger(row.version_column));
        const rows = requested.length && scopedTable ? section.version_rows : section.table_rows;
        const parent = index > 0 && !requested.length
            ? addText(block, 'details', '') : addText(block, 'section', '');
        addText(parent, parent.tagName === 'DETAILS' ? 'summary' : 'h4', sectionTitle);
        const tables = new Map();
        for (const row of rows || []) {
            if (!tables.has(row.table_index)) tables.set(row.table_index, []);
            tables.get(row.table_index).push(row);
        }
        for (const table of tables.values()) appendPolicyTable(parent, table, addText);
        if (requested.length && !scopedTable && section.clauses?.length) {
            addText(parent, 'p', '请按各条原文核对所查版本的适用条件。');
        }
        for (const clause of section.clauses || []) {
            addText(parent, 'strong', [clause.requirement_id, clause.change_version].filter(Boolean).join(' · '));
            if (clause.context_text) addText(parent, 'p', clause.context_text);
            addText(parent, 'p', clause.original_text);
        }
        if (section.text && !section.clauses?.length && !tables.size) addText(parent, 'p', section.text);
        addPolicyLink(parent, section.source_url, '查看 Google Partner 官方原文');
        for (const table of section.structured_evidence?.tables || []) {
            if (!tables.has(table.table_index)) continue;
            for (const note of table.footnotes || []) notes.set(note.anchor, note);
        }
    }
    if (result.missing_policy_versions?.length) {
        addText(block, 'p', '官方索引中未找到 Android ' + result.missing_policy_versions.join('、') + ' 的对应行。');
    }
    if (notes.size) {
        const details = addText(block, 'details', '');
        addText(details, 'summary', '表格脚注');
        for (const note of [...notes.values()].sort((a, b) => Number(a.label) - Number(b.label))) {
            addText(details, 'p', '[' + note.label + '] ' + note.text);
            addPolicyLink(details, note.source_url, '查看脚注 ' + note.label + ' 原文');
        }
    }
}

function renderGmsPolicyEvidence(result) {
    const lines = ['来源：GMS Requirements（本地授权扫描）',
        '索引时间：' + (result.indexed_at || '未知'),
        '状态：' + ({matched: '已找到章节', not_indexed: '尚未建立条款索引', scan_failed: '最近一次规范扫描失败',
            anchor_not_indexed: '未索引指定锚点', anchor_required: '需要指定章节锚点',
            no_match: '未找到匹配章节', revision_missing: '索引缺少修订信息'}
            [result.status] || result.status || '未知'),
        '未核验上游完整性、实时版本及产品适用性。'];
    if (result.requested_chipset) lines.push('筛选范围：' + result.requested_chipset);
    if (result.requested_feature) {
        lines.push('特征标志：' + result.requested_feature);
        if (result.requested_android_version) {
            const version = 'Android ' + result.requested_android_version;
            const matched = (result.feature_marked_matches || 0) + (result.feature_applicability_matches || 0);
            lines.push(matched ? `${version} 的修订标记或适用条件匹配 ${matched} 条，请核对各条原文。`
                : `未找到明确对应 ${version} 的条款，以下为同一特征的已索引候选。`);
        }
    }
    if (result.latest_scan) {
        const scan = result.latest_scan;
        lines.push('扫描批次：' + scan.run_id + ' · 获取文档：' + scan.fetched + ' · 解析记录：' + scan.parsed);
    }
    if (result.latest_scan_confirmed === false) lines.push('最近扫描未确认当前索引，请在 GMS 更新中心核查扫描结果。');
    if (result.truncated) lines.push('返回范围受限，请缩小章节范围。');
    if (result.index_consistent === false) lines.push('索引记录数量或修订不一致；仅供原文核查，请重新同步政策。');
    if (result.revision_text_scope !== 'active_markup_only') lines.push('当前索引未确认已清除删除线修订文本，请重新同步政策。');
    const block = document.createElement('div');
    const addText = (parent, tag, value) => {
        const node = document.createElement(tag);
        node.textContent = String(value ?? '');
        parent.append(node);
        return node;
    };
    const addPolicyLink = (parent, sourceUrl, label = '查看政策原文') => {
        if (!sourceUrl) return;
        try {
            const url = new URL(sourceUrl);
            if (url.origin !== 'https://docs.partner.android.com'
                || url.pathname !== '/gms/policies/domains/reqs') return;
            const link = addText(parent, 'a', label);
            link.href = url.href;
            link.target = '_blank';
            link.rel = 'noopener noreferrer';
        } catch (_) { /* Invalid retained URL. */ }
    };
    if (result.refresh_status === 'partner_session_unverified') {
        const message = result.indexed_at
            ? `本次同步未能验证 Google Partner 登录。以下内容来自上次成功索引（${result.indexed_at}）。`
            : '同步未能验证 Google Partner 登录，目前没有可用的本地索引。';
        addText(block, 'p', message).className = 'gms-policy-source';
        addText(block, 'p', '请在 Controller 主机的 Firefox 确认有权限的 Google 账号已登录，再到 GMS 更新中心重试同步。');
    }
    if (result.lookup_scope === 'policy_topic') {
        renderPolicyTopic(block, result, addText, addPolicyLink);
        return block;
    }
    const minimum = matchingGmsFeatureMinimum(result);
    if (minimum) {
        block.className = 'gms-policy-answer';
        const summary = addText(block, 'header', '');
        addText(summary, 'h3', 'Android ' + result.requested_android_version + ' · GMS/VSR');
        addText(summary, 'code', result.requested_feature);
        const threshold = addText(summary, 'p', '');
        threshold.className = 'gms-policy-threshold';
        addText(threshold, 'span', '要求版本');
        addText(threshold, 'strong', '≥ ' + minimum.version).className = 'page-stat-value';
        addText(threshold, 'span', minimum.hex + ' · ' + minimum.date);

        const detailsName = 'gms-policy-details-' + (++gmsPolicyDetailGroup);
        const cards = addText(block, 'div', '');
        cards.className = 'gms-policy-scopes';
        for (const {section, clause} of minimum.clauses) {
            const card = addText(cards, 'section', '');
            const scope = section.selector_panel?.label || '适用范围见原文';
            const heading = addText(card, 'header', '');
            addText(heading, 'h4', scope);
            addText(heading, 'code', clause.requirement_id);
            appendGmsFeatureConditions(card, clause.context_text, addText);

            const raw = addText(card, 'details', '');
            raw.setAttribute('name', detailsName);
            const disclosure = addText(raw, 'summary', '查看原文');
            disclosure.setAttribute('aria-label', '查看 ' + clause.requirement_id + ' 原文');
            if (clause.context_text) addText(raw, 'p', clause.context_text);
            addText(raw, 'p', clause.original_text);
            const basis = clause.version_match_basis === 'scope_condition' ? '按原文适用范围匹配'
                : clause.change_version + ' ' + (clause.change_kind === 'added' ? '新增' : '变更');
            addText(raw, 'p', section.title + ' · ' + basis).className = 'gms-policy-source';
            addPolicyLink(raw, clause.source_url || section.source_url, '在 Google Partner 查看 ' + clause.requirement_id);
        }
        const source = addText(block, 'details', '');
        source.setAttribute('name', detailsName);
        const batch = result.latest_scan?.run_id;
        addText(source, 'summary', batch ? '索引与来源 · 第 ' + batch + ' 批' : '索引与来源');
        addText(source, 'p', 'GMS Requirements · 本地授权扫描');
        addText(source, 'p', '索引时间：' + (result.indexed_at || '未知'));
        addText(source, 'p', '文档修订：' + (result.source_revision || '未知')).className = 'gms-policy-source';
        addText(source, 'p', '请按各条适用条件核对具体产品。');
        return block;
    }
    if (!result.sections?.length) lines.push('没有可返回章节，请核查采集和索引状态。');
    for (const section of result.sections || []) {
        addText(block, 'strong', section.title || '政策章节');
        if (section.selector_panel?.label && !section.title?.includes(section.selector_panel.label)) {
            addText(block, 'p', '来源标签：' + section.selector_panel.label);
        }
        for (const clause of section.clauses || []) {
            addText(block, 'p', [clause.requirement_id, clause.change_version,
                clause.change_kind].filter(Boolean).join(' · '));
            if (clause.context_text) addText(block, 'p', '条款前置条件（索引原文）：' + clause.context_text);
            if (clause.original_text) addText(block, 'p', clause.original_text);
        }
        const requested = result.requested_android_version;
        const matchedRows = section.version_rows || [];
        if (requested && result.lookup_scope === 'low_ram_declaration') {
            addText(block, 'strong', 'Android ' + requested + '：政策表格对应要求');
            if (result.index_consistent === false) {
                addText(block, 'p', '索引完整性检查未通过，不推断认证容量结论。');
            } else if (!matchedRows.length) {
                addText(block, 'p', '未找到明确适用的版本行，不推断 RAM 准入数值。');
            } else {
                for (const row of matchedRows) {
                    const headers = row.headers.map(value => String(value).trim().toLowerCase().replace(/\s+/g, ' '));
                    for (const [header, label] of [
                        ['must be low ram', '必须声明 Low RAM'],
                        ['optionally low ram', '可选声明 Low RAM'],
                        ['not qualified for gms', '不符合 GMS 资格']
                    ]) {
                        const index = headers.indexOf(header);
                        if (index >= 0) addText(block, 'p', label + '：' + (row.values[index] || '未列明'));
                    }
                }
                addText(block, 'strong', 'Go / 非 Go 设备 RAM 要求');
                addText(block, 'p', 'Low RAM 设备：必须声明与可选声明的容量见上表；Go 产品认证条件需按 Go 专项政策核验。');
                const optionalValues = new Set(matchedRows.map(row => {
                    const index = row.headers.findIndex(value =>
                        String(value).trim().toLowerCase().replace(/\s+/g, ' ') === 'optionally low ram');
                    return String(index >= 0 ? (row.values[index] ?? '') : '').trim();
                }));
                const optional = optionalValues.size === 1 ? [...optionalValues][0] : '';
                if (optional && !/^(?:n\s*\/?\s*a|none|not applicable|[-—–]+)$/i.test(optional)) {
                    addText(block, 'p', '非 Low RAM 设备：表中“可选声明 Low RAM”为 ' + optional
                        + '，即 ' + optional + ' 设备也可自行选择是否声明 Low RAM。');
                } else {
                    addText(block, 'p', '该版本表格未给出唯一的可选 Low RAM 容量，无法据此推断 Standard 设备最低 RAM。');
                }
                addText(block, 'p', 'Low RAM 声明不等同于 Android Go 产品认证，Go 产品适用条件另见 Go 专项政策。');
            }
            // Notes anchored to the retained clause carry the binding conditions
            // (for example the Android 16 upgrade limit); show them with the answer.
            const conditions = (section.structured_evidence?.notes || [])
                .filter(note => note.association === 'explicit_anchor' && note.text);
            if (conditions.length) {
                addText(block, 'strong', '适用条件与附注（原文）');
                for (const note of conditions) addText(block, 'p', note.text);
            }
        }
        if (section.context_limited) {
            addText(block, 'p', '本索引仅收录本条款及其对应表格与附注，相邻政策未纳入。');
        }
        const grouped = new Map();
        const displayRows = requested && result.lookup_scope === 'low_ram_declaration'
            ? matchedRows : (section.table_rows || []);
        for (const row of displayRows) {
            if (!Array.isArray(row.values) || !row.values.some(value => String(value ?? '').trim())) continue;
            const key = row.table_index;
            if (!grouped.has(key)) grouped.set(key, []);
            grouped.get(key).push(row);
        }
        for (const rows of grouped.values()) {
            const table = document.createElement('table');
            table.className = 'list-table';
            const header = table.createTHead().insertRow();
            for (const title of rows[0].headers || []) {
                const th = addText(header, 'th', title);
                th.scope = 'col';
            }
            const body = table.createTBody();
            for (const row of rows) {
                const tr = body.insertRow();
                for (const value of row.values || []) tr.insertCell().textContent = value;
            }
            block.append(table);
        }
        addPolicyLink(block, section.source_url);
        const details = document.createElement('details');
        addText(details, 'summary', '展开章节原文、Note、脚注及版本信息');
        addText(details, 'p', '文档修订：' + (section.source_revision || '未知'));
        if (requested && result.lookup_scope === 'low_ram_declaration') {
            for (const row of section.table_rows || []) {
                addText(details, 'p', (row.headers || []).map((header, i) =>
                    header + '：' + (row.values[i] || '')).join(' | '));
            }
        }
        const structured = section.structured_evidence;
        if (structured?.notes?.length) {
            addText(details, 'strong', '关联附注与脚注（待核验适用性）');
            for (const note of structured.notes) {
                const association = note.association === 'explicit_anchor' ? '明确锚点关联' : '相邻候选';
                addText(details, 'p', association + '：' + note.text);
            }
        }
        if (section.text) addText(details, 'p', section.text);
        else if (section.context_limited) addText(details, 'p', '原始上下文边界不明确，请查看官方章节。');
        if (section.media?.length) addText(details, 'p', '包含图片引用，图片内容尚未核验。');
        block.append(details);
    }
    if (result.related_ram) {
        const related = result.related_ram;
        const relatedDetails = document.createElement('details');
        addText(relatedDetails, 'summary', '展开其他 RAM 相关政策（功能及适用条件）');
        const definitions = related.go_product_definitions || [];
        if (definitions.length) {
            addText(block, 'strong', 'Go 产品定义（索引原文）');
            addText(block, 'p', definitions[0].text);
            addText(block, 'p', '定义不能替代 Go 专项认证条件；仍需核验。');
        } else {
            addText(block, 'p', '未找到明确的 Go 产品定义；仍需读取 Go 专项政策。');
        }
        block.append(relatedDetails);
        addText(relatedDetails, 'p', '已检索本地规范其他章节：' + related.scanned_sections + ' 个，命中 '
            + related.section_matches + ' 个章节、' + related.clause_matches + ' 个候选条款。');
        addText(relatedDetails, 'p', '以下是跨版本候选原文，需核验目标 Android 版本、首发/升级、设备及芯片条件；不能将功能触发门槛当作统一 GMS 准入门槛。');
        if (related.excluded_subsystem_sections) addText(relatedDetails, 'p', '已排除子系统内存相关章节：' + related.excluded_subsystem_sections + ' 个。');
        if (related.other_version_clauses) addText(relatedDetails, 'p', '明确涉及其他 Android 版本的候选条款：' + related.other_version_clauses + ' 条（仅供历史参考）。');
        if (related.truncated) addText(relatedDetails, 'p', '返回范围受限：部分候选或上下文未展示，请按章节或条款编号进一步读取。');
        for (const section of related.sections || []) {
            const details = document.createElement('details');
            addText(details, 'summary', section.title + '（' + section.clause_matches + ' 条候选）');
            const historical = [];
            for (const clause of section.clauses || []) {
                if (clause.version_applicability === 'other_version') {
                    historical.push(clause);
                    continue;
                }
                addText(details, 'strong', [clause.requirement_id, clause.change_version,
                    clause.change_kind].filter(Boolean).join(' · '));
                addText(details, 'p', clause.version_applicability === 'version_match'
                    ? '明确版本条件匹配；其他适用条件仍需核验。' : '版本适用性未确认。');
                if (clause.context_text) addText(details, 'p', '索引适用条件：' + clause.context_text);
                addText(details, 'p', clause.original_text);
                if (clause.scope_json && clause.scope_json !== '[]') {
                    addText(details, 'p', '索引范围：' + clause.scope_json);
                }
            }
            for (const row of section.table_rows || []) {
                addText(details, 'p', row.headers.map((header, i) =>
                    header + '：' + (row.values[i] || '')).join(' | '));
            }
            if (historical.length || section.fragments?.length) {
                const raw = document.createElement('details');
                addText(raw, 'summary', '历史版本及原始上下文（未核验）');
                for (const clause of historical) {
                    addText(raw, 'strong', clause.requirement_id);
                    if (clause.context_text) addText(raw, 'p', clause.context_text);
                    addText(raw, 'p', clause.original_text);
                }
                for (const fragment of section.fragments || []) {
                    addText(raw, 'p', '章节上下文' + (fragment.excerpt ? '（节选）' : '') + '：' + fragment.text);
                }
                details.append(raw);
            }
            addPolicyLink(details, section.source_url);
            addText(details, 'p', '文档修订：' + (section.source_revision || '未知'));
            relatedDetails.append(details);
        }
    }
    const meta = addText(block, 'p', lines.join('\n'));
    meta.className = 'agent-message-body';
    return block;
}

function bindAgentPolicyLookup(container, getSessionId) {
    container.querySelectorAll('[data-gms-policy-query]').forEach(button => {
        button.addEventListener('click', async () => {
            const output = button.parentElement.nextElementSibling;
            if (!output) return;
            const sessionId = getSessionId();
            const stillCurrent = () => output.isConnected && getSessionId() === sessionId;
            button.disabled = true;
            output.textContent = '正在读取授权索引…';
            // The policy evidence arrives after the chat reply; settle the step
            // shown in the transcript once the evidence is actually on screen.
            const started = Date.now();
            const settle = (detail) => markAgentPolicyStepDone(sessionId, button.dataset.policyMessageId, detail, started);
            try {
                const result = await apiCall(
                    '/api/gms-update-center/requirements/clauses?q=' + button.dataset.gmsPolicyQuery,
                    'GET', null, {silentToast: true, cache: 'no-store', shouldRetry: stillCurrent},
                );
                if (!stillCurrent()) return;
                if (!result.success) {
                    output.textContent = 'GMS 政策检索暂不可用。';
                    settle('政策索引暂不可用');
                    return;
                }
                const data = result.data || {};
                const evidence = renderGmsPolicyEvidence(data);
                output.replaceChildren(evidence);
                if (data.status === 'matched') {
                    if (!button.hasAttribute('data-policy-with-cdd')) {
                        output.parentElement.querySelector(':scope > .agent-answer')?.remove();
                    }
                    button.textContent = '重新读取 GMS 政策';
                }
                const sections = Array.isArray(data.sections) ? data.sections.length : 0;
                settle(sections ? '已读取 ' + sections + ' 个政策章节原文' : '未找到匹配章节');
                if (evidence.classList.contains('gms-policy-answer')) {
                    output.scrollIntoView({block: 'start', inline: 'nearest'});
                } else {
                    container.scrollTop = container.scrollHeight;
                }
            } catch (error) {
                if (!stillCurrent()) return;
                output.textContent = error.status === 401 ? '登录已失效，请重新登录。'
                    : error.elevationRequired ? '需要有效的管理员授权，请重新读取。'
                    : error.status === 403 ? '当前身份无权读取 GMS 政策。'
                    : 'GMS 政策检索失败，请重新读取。';
                settle('政策索引读取未完成');
            } finally {
                button.disabled = false;
            }
        });
    });
}

function markAgentPolicyStepDone(sessionId, messageId, detail, started) {
    if (typeof agentCurrentSession === 'undefined' || !agentCurrentSession
        || agentCurrentSession.session_id !== sessionId) return;
    const steps = agentCurrentSession.steps || [];
    const step = steps.find(item => item.data?.policy_message_id === messageId && messageId)
        || steps.findLast(item => item.title === 'GMS 政策来源定位' && !item.data?.policy_message_id);
    if (!step) return;
    step.status = 'done';
    step.detail = detail;
    if (Number.isFinite(started)) {
        step.duration_seconds = Math.max(0, Math.round((Date.now() - started) / 1000 * 10) / 10);
        step.started_at = new Date(started).toISOString();
        step.finished_at = new Date().toISOString();
    }
    if (typeof renderAgentSteps === 'function') renderAgentSteps(agentCurrentSession);
}
