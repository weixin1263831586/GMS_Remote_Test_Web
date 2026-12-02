        // ==================== 知识空间 ====================
        const kbState = {
            initialized: false,
            policyImport: false,
            uploadDropBound: false,
            spaces: [],
            nodes: [],
            currentSpace: 'gms',
            currentParent: '',
            currentDocId: '',
            currentNodeId: '',
            dirty: false,
            docsLoaded: false,
            docsRequestGeneration: 0,
        };

        function kbApiData(result) {
            if (result && result.success === false) throw new Error(result.error || '请求失败');
            return result && result.data !== undefined ? result.data : result;
        }

        async function kbFetch(url, options, retried = false) {
            const response = await fetch(url, {credentials: 'same-origin', ...(options || {})});
            const result = await response.json().catch(() => ({}));
            if (!retried && (url.startsWith('/api/knowledge/external/') || (url === '/api/knowledge/upload' && kbState.policyImport)) && response.status === 403 && result.detail?.elevation_required && typeof window.requestElevatedAccess === 'function') {
                if (await window.requestElevatedAccess('管理外部知识源')) return kbFetch(url, options, true);
                throw new Error('已取消管理员验证');
            }
            if (!response.ok || result.success === false) {
                if (response.status === 403 && url.startsWith('/api/knowledge/external/')) {
                    throw new Error('外部知识源管理需要管理员授权');
                }
                throw new Error(result.error || result.message || result.detail?.message || `HTTP ${response.status}`);
            }
            return kbApiData(result);
        }

        function kbEsc(text) {
            return String(text == null ? '' : text).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
        }

        function kbSnippet(text, size = 120) {
            const value = String(text || '').replace(/\s+/g, ' ').trim();
            return value.length > size ? value.slice(0, size) + '...' : value;
        }

        async function initNotesPage() {
            if (kbState.initialized) return;
            kbState.initialized = true;
            const content = document.getElementById('kb-doc-content');
            const title = document.getElementById('kb-doc-title');
            const tags = document.getElementById('kb-doc-tags');
            [content, title, tags].forEach(el => { if (el) el.addEventListener('input', () => kbState.dirty = true); });
            document.querySelector('[data-kb-info-toggle]')?.addEventListener('click', () => {
                const info = document.getElementById('kb-side-info');
                if (info) kbSetDetailsExpanded(info.hidden);
            });
            kbInitExternalSources();
            await kbRefreshAll();
        }


        function kbInitExternalSources() {
            const page = document.getElementById('page-notes');
            const panel = page?.querySelector('[data-kb-external]');
            const personal = page?.querySelector('.kb-layout');
            if (!panel || !personal) return;
            const form = panel.querySelector('[data-kb-source-form]');
            const list = panel.querySelector('[data-kb-sources]');
            const refreshButton = panel.querySelector('[data-kb-refresh]');
            const api = '/api/knowledge/external/web-sources';
            const controls = form.elements;
            const submitButton = panel.querySelector('[data-kb-submit]');
            const resetButton = panel.querySelector('[data-kb-reset]');
            const partnerUrl = 'https://docs.partner.android.com/gms/policies/domains/reqs';
            const partnerApi = '/api/gms-update-center';
            let editing = null;
            let busy = false;
            let partnerPoll = null;
            let partnerNeedsPoll = false;

            function reset() {
                form.reset();
                editing = null;
                controls.namedItem('url').readOnly = false;
                submitButton.textContent = '添加';
                resetButton.hidden = true;
            }
            function edit(source) {
                editing = source;
                controls.namedItem('name').value = source.name || '';
                controls.namedItem('url').value = source.url;
                controls.namedItem('url').readOnly = true;
                submitButton.textContent = '保存';
                resetButton.hidden = false;
                controls.namedItem('name').focus();
            }
            function button(label, action) {
                const b = document.createElement('button');
                b.type = 'button';
                b.className = 'btn-xs';
                b.textContent = label;
                if (label === '同步') b.dataset.busySize = 'short';
                if (label === '语义索引') b.dataset.busySize = 'plain';
                b.addEventListener('click', action);
                return b;
            }
            function openUrlButton(value) {
                let url;
                try {
                    url = new URL(value);
                } catch {
                    return null;
                }
                if (url.protocol !== 'https:' || url.username || url.password) return null;
                const action = button('打开网址', () => window.open(url.href, '_blank', 'noopener,noreferrer'));
                action.title = url.href;
                return action;
            }
            async function openPolicyImport() {
                if (await window.showConfirmDialog('授权规范导入', '仅导入你有权访问且允许当前已启用 AI 模型处理的 PDF/HTML 文件。文件仅供本账号的工单分析使用，内容或模型配置变更后需要重新授权。')) kbOpenUpload(true);
            }
            function sourceRequest(source, enabled) {
                return kbFetch(api + '/' + encodeURIComponent(source.id), {
                    method: 'PUT', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({url: source.url, name: source.name || '', enabled})
                });
            }
            async function documentUnderstanding(trigger) {
                const approved = await showConfirmDialog('文档理解范围',
                    '是否处理本人已授权导入的规范？取消则处理本人普通文档。');
                const endpoint = '/api/knowledge/semantic-index?kind=understanding&approved_only=' + (approved ? 'true' : 'false');
                const before = await kbFetch(endpoint);
                const counts = value => (value.processed ?? 0) + '/' + (value.total ?? 0);
                trigger.title = 'LLM 文档理解：' + counts(before);
                if (before.status === 'disabled') {
                    showToast('尚未启用本地个人文档理解，请检查 Controller retrieval 配置。', 'warning');
                    return;
                }
                if (!await showConfirmDialog('本地 LLM 文档理解',
                    '已处理 ' + counts(before) + '。继续处理最多四个原文窗口？')) return;
                trigger.disabled = true;
                try {
                    const result = await kbFetch(endpoint + '&batch_size=4', {method: 'POST'});
                    const message = 'LLM 文档理解 ' + counts(result)
                        + '；有效 ' + (result.enriched ?? 0) + '；失败 ' + (result.errors ?? 0)
                        + (result.corpus_bounded ? '；当前语料范围受限' : '');
                    trigger.title = message;
                    showToast(message + '；' + result.status, result.coverage_complete ? 'success' : 'warning');
                } finally {
                    trigger.disabled = false;
                }
            }
            async function semanticIndex(endpoint, trigger) {
                const status = await kbFetch(endpoint);
                const counts = (value) => `${value.indexed ?? 0}/${value.total ?? 0}`;
                const understanding = status.document_understanding;
                const understandingInfo = understanding && understanding.status !== 'disabled'
                    ? '；LLM 文档理解：' + (understanding.processed ?? 0) + '/' + (understanding.total ?? 0)
                        + '（有效提取 ' + (understanding.enriched ?? 0) + '，失败 ' + (understanding.errors ?? 0)
                        + '，截断 ' + (understanding.bounded ?? 0) + '）'
                    : '';
                const scheduling = (status.auto_index_enabled === true
                    ? 'Controller 自动索引已配置' + (status.last_auto_index_attempt
                        ? '；最近调度：' + status.last_auto_index_attempt : '；尚无调度记录')
                    : '手动索引') + understandingInfo;
                trigger.title = '语义索引覆盖：' + counts(status) + '；' + scheduling;
                const reasons = {
                    disabled: 'Controller 尚未启用 retrieval.enabled，请配置本地语义检索。',
                    source_disabled: '当前知识源未加入 retrieval.enabled_sources。',
                    invalid_config: 'Controller retrieval 配置格式不正确。',
                    model_unconfigured: '尚未配置本地 Embedding 模型目录或模型修订版本。',
                    model_missing: 'Controller 本地 Embedding 模型目录不存在或不可读。',
                    dependency_missing: 'Controller 服务 Python 环境缺少 sentence-transformers。',
                    configuration_error: 'Controller 本地语义检索配置读取失败。'
                };
                if (status.configuration_issue && reasons[status.configuration_issue]) {
                    showToast(reasons[status.configuration_issue] + understandingInfo, 'warning');
                    return;
                }
                if (!['empty', 'partial', 'ready'].includes(status.status)) {
                    const message = {disabled: '当前知识源的语义索引未启用。',
                        unavailable: '当前知识源索引不可用，请检查原始索引或 Wiki 审批状态。',
                        error: '语义索引状态读取失败，请检查 Controller 日志。'}[status.status];
                    showToast(message || '语义索引暂不可用。', 'warning');
                    return;
                }
                if (status.coverage_complete) {
                    showToast('语义索引已完整：' + counts(status) + '；' + scheduling, 'success');
                    return;
                }
                if (!await window.showConfirmDialog('语义索引', '当前覆盖：' + counts(status) + '；' + scheduling + '。连续构建剩余批次？')) return;
                run(async () => {
                    let current = status;
                    // Keep each server request bounded; committed batches can be resumed.
                    for (let batch = 0; batch < 256; batch++) {
                        if (!trigger.isConnected || panel.hidden) break;
                        const result = await kbFetch(endpoint + '?batch_size=128', {method: 'POST'});
                        trigger.title = '语义索引覆盖：' + counts(result) + '；' + scheduling;
                        if (result.coverage_complete) {
                            showToast('语义索引覆盖：' + counts(result), 'success');
                            return;
                        }
                        if (result.status === 'busy') {
                            showToast('已有索引任务运行，请完成后继续。', 'info');
                            return;
                        }
                        if (!['empty', 'partial', 'ready'].includes(result.status)) {
                            showToast('语义索引未完成：' + counts(result) + '，请检查来源和模型配置。', 'warning');
                            return;
                        }
                        if (!Number.isInteger(result.indexed) || result.indexed <= (current.indexed ?? 0)) {
                            showToast('语义索引无新增进度：' + counts(result) + '，请检查语料范围或模型状态。', 'warning');
                            return;
                        }
                        current = result;
                    }
                    showToast('本轮索引结束：' + counts(current) + '，可继续构建剩余批次。', 'info');
                }, trigger, '索引中');
            }
            function partnerScanState(scanStatus) {
                const matchesPartner = run => (run?.source || []).includes('gms_requirements');
                const active = (scanStatus?.active_runs || []).find(matchesPartner)
                    || (!Array.isArray(scanStatus?.active_runs) && scanStatus?.running
                        && matchesPartner(scanStatus) ? scanStatus : null);
                const locked = scanStatus?.busy_sources?.includes('gms_requirements') ?? Boolean(active);
                const scan = active || (!locked ? (scanStatus?.runs || []).find(matchesPartner)
                    || (matchesPartner(scanStatus) ? scanStatus : null) : null);
                const source = scan?.sources?.find(item => item.source_key === 'gms_requirements');
                const scanning = Boolean(locked)
                    && !['ready', 'unchanged', 'failed', 'interrupted', 'partial'].includes(source?.state);
                const total = Number(source?.progress_total || 0);
                const done = Number(source?.progress_done || 0);
                const known = total > 0 && Number.isFinite(total) && Number.isFinite(done)
                    && done >= 0 && done <= total;
                const reported = source?.progress_percent;
                // Old running batches may not have the new fields; only report
                // the work actually observed, never advance based on a timer.
                const percent = Number.isFinite(reported)
                    ? Math.max(0, Math.min(99, Math.floor(reported)))
                    : known ? Math.min(99, 10 + Math.floor(89 * done / total))
                    : source?.fetched > 0 ? 10 : 0;
                const phase = source?.progress_phase || (known
                    ? (done === total ? 'publishing' : 'parsing')
                    : source?.fetched > 0 ? 'preparing' : 'fetching');
                const phases = {pending: '等待扫描', fetching: '读取登录态及获取授权网页',
                    preparing: '准备解析文档', parsing: '正在解析文档', publishing: '正在发布索引'};
                const label = '同步中 ' + percent + '%';
                const title = label + '；' + (phases[phase] || '等待后端进度')
                    + (known ? '；已解析 ' + done + '/' + total + ' 个文档事件' : '');
                return {scan, source, locked, scanning, label, title};
            }
            async function load() {
                const [data, partnerIndex, partnerScan] = await Promise.all([
                    kbFetch(api),
                    kbFetch(partnerApi + '/requirements/coverage', {cache: 'no-store'}).catch(() => null),
                    kbFetch(partnerApi + '/scan/status', {cache: 'no-store'}).catch(() => null)
                ]);
                const table = document.createElement('table');
                table.className = 'list-table kb-source-table';
                const columns = ['知识源名称', '网址', '版本', '索引条目', '状态', '操作'];
                const colgroup = document.createElement('colgroup');
                for (let i = 0; i < columns.length; i++) colgroup.append(document.createElement('col'));
                table.append(colgroup);
                const header = table.createTHead().insertRow();
                for (const title of columns) {
                    const th = document.createElement('th');
                    th.textContent = title;
                    th.scope = 'col';
                    header.append(th);
                }
                const body = table.createTBody();
                for (const source of data.sources || []) {
                    const row = body.insertRow();
                    for (const value of [source.name || source.url, source.url, source.android_version ?? '通用',
                        source.indexed_count ?? '—',
                        !source.enabled ? '已禁用' : source.error ? (source.revision ? '同步失败，保留旧索引' : '同步失败') : source.revision ? '已同步' : '待同步']) {
                        const cell = row.insertCell();
                        cell.textContent = String(value);
                        cell.title = String(value);
                    }
                    const actions = document.createElement('div');
                    actions.className = 'kb-source-actions ui-table-actions ui-table-actions--end';
                    row.insertCell().append(actions);
                    actions.append(button('编辑', () => edit(source)),
                        button('同步', event => run(async () => {
                            const result = await kbFetch(api + '/' + encodeURIComponent(source.id) + '/sync', {method: 'POST'});
                            showToast(result.status === 'in_progress' ? '知识源正在同步' : '知识源同步完成', 'info');
                        }, event.currentTarget, '同步中')),
                        button(source.enabled ? '禁用' : '启用', () => run(() => sourceRequest(source, !source.enabled))),
                        button('删除', async () => {
                            if (await window.showConfirmDialog('删除外部知识源', '删除此知识源及其索引和历史修订？')) {
                                run(async () => {
                                    await kbFetch(api + '/' + encodeURIComponent(source.id), {method: 'DELETE'});
                                    if (editing?.id === source.id) reset();
                                });
                            }
                        }));
                    if (source.enabled && source.revision) {
                        actions.append(button('语义索引', event => {
                            semanticIndex(api + '/' + encodeURIComponent(source.id) + '/semantic-index',
                                event.currentTarget).catch(error => showToast(error.message, 'warning'));
                        }));
                    }
                    const open = openUrlButton(source.url);
                    if (open) actions.append(open);
                }
                const wiki = body.insertRow();
                for (const value of ['Android Internals Wiki', '本地已批准索引', '多版本', '—', '支持混合检索']) {
                    const cell = wiki.insertCell();
                    cell.textContent = value;
                    cell.title = value;
                }
                const wikiActions = document.createElement('div');
                wikiActions.className = 'kb-source-actions ui-table-actions ui-table-actions--end';
                wiki.insertCell().append(wikiActions);
                wikiActions.append(button('语义索引', event => {
                    semanticIndex('/api/knowledge/external/wiki-semantic-index',
                        event.currentTarget).catch(error => showToast(error.message, 'warning'));
                }));
                const personal = body.insertRow();
                for (const value of ['知识空间', '本账号普通文档', '当前修订', '—', '支持混合检索']) {
                    const cell = personal.insertCell();
                    cell.textContent = value;
                    cell.title = value;
                }
                const personalActions = document.createElement('div');
                personalActions.className = 'kb-source-actions ui-table-actions ui-table-actions--end';
                personal.insertCell().append(personalActions);
                personalActions.append(button('语义索引', event => {
                    semanticIndex('/api/knowledge/semantic-index', event.currentTarget)
                        .catch(error => showToast(error.message, 'warning'));
                }));
                personalActions.append(button('文档理解', event => {
                    documentUnderstanding(event.currentTarget).catch(error => showToast(error.message, 'warning'));
                }));
                const partner = body.insertRow();
                partner.dataset.kbSource = 'gms_requirements';
                const scanStatus = partnerScan?.status;
                const {scan, source: sourceProgress, locked: partnerLocked, scanning,
                    label: progressText, title: progressTitle} = partnerScanState(scanStatus);
                const coverage = partnerIndex?.coverage;
                const panelCoverage = partnerIndex?.selector_coverage;
                const latest = partnerIndex?.latest_scan;
                const indexed = partnerIndex?.index_consistent === true;
                partnerNeedsPoll = Boolean(partnerLocked) || !scanStatus;
                const failed = ['failed', 'interrupted', 'partial'].includes(latest?.state)
                    || ['failed', 'interrupted', 'partial'].includes(sourceProgress?.state)
                    || (!scan?.running && !sourceProgress && ['failed', 'interrupted', 'partial'].includes(scan?.state));
                const pending = ['pending', 'running'].includes(latest?.state);
                const count = partnerIndex === null ? '—' : indexed ? String(coverage.clause_candidates)
                    : coverage ? '—' : '0';
                const status = scanning ? progressText : !partnerIndex || !scanStatus ? '状态不可用'
                    : failed || (pending && !partnerLocked) ? (indexed ? '同步失败，保留旧索引' : '同步失败')
                    : partnerIndex.latest_confirmed ? '已同步（待核验）'
                    : indexed ? '索引待更新' : coverage ? '索引异常' : '待同步';
                const versions = panelCoverage?.observed
                    ? `${panelCoverage.indexed}/${panelCoverage.observed} 面板` : '多版本';
                for (const value of ['GMS Certification Requirements', partnerUrl, versions, count, status]) {
                    const cell = partner.insertCell();
                    cell.textContent = value;
                    cell.title = value;
                }
                if (panelCoverage?.observed) {
                    partner.cells[2].title = Object.entries(panelCoverage.by_label || {})
                        .map(([label, total]) => `${label}：${total}`).join('；');
                }
                partner.cells[3].title = indexed
                    ? `条款候选：${coverage.clause_candidates}；章节：${coverage.sections ?? 0}；表格行：${coverage.table_rows ?? 0}`
                    : count;
                partner.cells[4].title = (scanning ? progressTitle : status)
                    + (partnerIndex?.indexed_at ? '；索引时间：' + partnerIndex.indexed_at : '');
                const actions = document.createElement('div');
                actions.className = 'kb-source-actions ui-table-actions ui-table-actions--end';
                partner.insertCell().append(actions);
                const sync = button('同步', event => {
                    run(async () => {
                        const result = await kbFetch(partnerApi + '/scan?mode=full&source=gms_requirements', {method: 'POST'});
                        showToast(result.status?.running ? 'GMS Requirements 同步已启动，进度自动更新'
                            : '已提交同步请求', 'info');
                    }, event.currentTarget, '同步中');
                });
                sync.disabled = Boolean(partnerLocked) || !scanStatus;
                sync.title = !scanStatus ? '扫描状态不可用' : partnerLocked
                    ? 'GMS Requirements 正在同步' : '使用现有授权来源重新扫描 GMS Requirements';
                actions.append(sync, button('GMS 更新中心', () => window.open('/gms-update-center', '_blank', 'noopener,noreferrer')),
                    button('导入授权文档', openPolicyImport), openUrlButton(partnerUrl));
                list.replaceChildren(table);
                schedulePartnerPoll();
            }
            function schedulePartnerPoll() {
                clearTimeout(partnerPoll);
                if (!partnerNeedsPoll) return;
                partnerPoll = setTimeout(async () => {
                    if (!panel.hidden && page.getClientRects().length && !busy) {
                        busy = true;
                        try {
                            const response = await kbFetch(partnerApi + '/scan/status',
                                {cache: 'no-store', signal: AbortSignal.timeout(10000)});
                            const current = partnerScanState(response?.status);
                            const row = list.querySelector('[data-kb-source="gms_requirements"]');
                            if (current.scanning && row) {
                                row.cells[4].textContent = current.label;
                                row.cells[4].title = current.title;
                                const sync = row.cells[5].querySelector('button');
                                if (sync) sync.disabled = true;
                            } else {
                                // Refresh the published coverage and unlock the row
                                // only after the status endpoint confirms completion.
                                await load();
                            }
                        } catch (_) {
                            const cell = list.querySelector('[data-kb-source="gms_requirements"]')?.cells[4];
                            if (cell) cell.title = cell.textContent + '；状态获取失败，正在重试';
                        } finally { busy = false; }
                    }
                    schedulePartnerPoll();
                }, 3000);
            }
            async function run(action, trigger = refreshButton, label = '刷新中') {
                if (busy) return;
                busy = true;
                setActionButtonBusy(trigger, true, label);
                refreshButton.disabled = true;
                submitButton.disabled = true;
                panel.setAttribute('aria-busy', 'true');
                try {
                    await action();
                    await load();
                } catch (error) {
                    showToast(error.message, 'warning');
                } finally {
                    busy = false;
                    setActionButtonBusy(trigger, false);
                    refreshButton.disabled = false;
                    submitButton.disabled = false;
                    submitButton.textContent = editing ? '保存' : '添加';
                    panel.setAttribute('aria-busy', 'false');
                }
            }
            form.addEventListener('submit', event => {
                event.preventDefault();
                run(async () => {
                    const values = new FormData(form);
                    const url = String(values.get('url') || '').trim();
                    const name = String(values.get('name') || '').trim();
                    const parsed = new URL(url);
                    if (!editing && parsed.protocol === 'https:' && parsed.hostname === 'docs.partner.android.com'
                            && !parsed.username && !parsed.password && !parsed.port
                            && parsed.pathname.replace(/\/$/, '') === '/gms/policies/domains/reqs') {
                        await openPolicyImport();
                        reset();
                        return;
                    }
                    const payload = {url, name};
                    if (!editing && !(parsed.protocol === 'https:' && parsed.hostname === 'source.android.com'
                            && parsed.pathname.startsWith('/docs/'))) {
                        if (!await window.showConfirmDialog('确认知识源使用权限', '请确认此公开文档允许在本系统中建立共享索引，并允许已配置的 AI 模型处理相关内容。')) return;
                        payload.authorized_for_ai_processing = true;
                    }
                    if (!editing) setActionButtonBusy(submitButton, true, '入库中');
                    const result = await kbFetch(api + (editing ? '/' + encodeURIComponent(editing.id) : ''), {
                        method: editing ? 'PUT' : 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify(payload)
                    });
                    reset();
                    if (result.sync?.status === 'error') {
                        showToast('知识源已添加，首次同步失败，可重试同步', 'warning');
                    } else if (result.sync?.status === 'in_progress') {
                        showToast('知识源正在同步', 'info');
                    } else {
                        showToast(result.sync?.status === 'ready' ? '知识源已同步入库' : '知识源已保存', 'success');
                    }
                }, submitButton, editing ? '保存中' : '添加中');
            });
            resetButton.addEventListener('click', reset);
            refreshButton.addEventListener('click', () => run(async () => {}));
            const tabs = [...page.querySelectorAll('[data-kb-view]')];
            function switchView(view) {
                const selected = view === 'external' ? 'external' : 'personal';
                const external = selected === 'external';
                panel.hidden = !external;
                personal.hidden = external;
                for (const tab of tabs) {
                    const active = tab.dataset.kbView === selected;
                    tab.classList.toggle('active', active);
                    tab.setAttribute('aria-selected', String(active));
                }
                try { sessionStorage.setItem('gms_knowledge_view', selected); } catch (_error) {}
                if (external) run(async () => {});
            }
            for (const tab of tabs) {
                tab.addEventListener('click', () => switchView(tab.dataset.kbView));
            }
            let saved = 'personal';
            try { saved = sessionStorage.getItem('gms_knowledge_view'); } catch (_error) {}
            switchView(saved === 'external' && state.elevated ? 'external' : 'personal');
        }

        async function kbRefreshAll() {
            await kbLoadSpaces();
            await Promise.all([kbLoadTree(), kbLoadDocs()]);
        }

        async function kbLoadSpaces() {
            const data = await kbFetch('/api/knowledge/spaces');
            kbState.spaces = data.spaces || [];
            if (!kbState.spaces.find(s => s.space_id === kbState.currentSpace) && kbState.spaces.length) kbState.currentSpace = kbState.spaces[0].space_id;
            const box = document.getElementById('kb-space-list');
            if (!box) return;
            box.innerHTML = kbState.spaces.map(sp => `
                <button class="btn-xs kb-nav-button${sp.space_id === kbState.currentSpace ? ' is-selected' : ''}" data-click="kbSelectSpace" data-a0="${kbEsc(sp.space_id)}">
                    <span class="kb-nav-label" title="${kbEsc(sp.name)}">${kbEsc(sp.name)}</span><span style="flex-shrink:0;color:var(--text-secondary)">(${sp.doc_count || 0})</span>
                </button>
            `).join('');
        }

        async function kbLoadTree() {
            const data = await kbFetch('/api/knowledge/tree?space_id=' + encodeURIComponent(kbState.currentSpace));
            kbState.nodes = data.nodes || [];
            const tree = document.getElementById('kb-tree');
            if (!tree) return;
            const children = {};
            kbState.nodes.forEach(n => {
                const pid = n.parent_id || '';
                (children[pid] = children[pid] || []).push(n);
            });
            function render(pid, depth) {
                return (children[pid] || []).map(n => {
                    const isDoc = n.type === 'doc';
                    const active = (isDoc && n.doc_id === kbState.currentDocId) || (!isDoc && n.node_id === kbState.currentParent);
                    const click = isDoc ? 'kbOpenDoc' : 'kbSelectFolder';
                    const clickArg = isDoc ? kbEsc(n.doc_id) : kbEsc(n.node_id);
                    return `
                        <div>
                            <button class="btn-xs kb-nav-button kb-nav-node${active ? ' is-selected' : ''}" style="--kb-indent:${6 + depth * 14}px" data-click="${click}" data-a0="${clickArg}">
                                <span aria-hidden="true">${isDoc ? '📄' : '📁'}</span><span class="kb-nav-label" title="${kbEsc(n.title)}">${kbEsc(n.title)}</span>
                            </button>
                            ${!isDoc ? render(n.node_id, depth + 1) : ''}
                        </div>
                    `;
                }).join('');
            }
            tree.innerHTML = `<button class="btn-xs kb-nav-button${kbState.currentParent ? '' : ' is-selected'}" data-click="kbSelectFolder" data-a0="">全部文档</button>` + (render('', 0) || '<div class="ui-empty-state ui-empty-state--compact" data-ui-type-size="body">暂无目录</div>');
        }

        async function kbLoadDocs() {
            const box = document.getElementById('kb-doc-list');
            const requestGeneration = ++kbState.docsRequestGeneration;
            const tree = document.getElementById('kb-tree');
            const q = (document.getElementById('kb-search-input')?.value || '').trim();
            if (box) box.hidden = !q;
            if (tree) tree.hidden = !!q;
            if (!q) {
                kbState.docsLoaded = false;
                box?.replaceChildren();
                box?.removeAttribute('aria-busy');
                setActionButtonBusy(document.querySelector('#page-notes [data-click="kbSearch"]'), false);
                return;
            }
            const hadRenderedDocs = kbState.docsLoaded;
            const searchButton = document.querySelector('#page-notes [data-click="kbSearch"]');
            setActionButtonBusy(searchButton, true, '搜索中');
            if (box) {
                box.setAttribute('aria-busy', 'true');
                if (!hadRenderedDocs) {
                    box.innerHTML = '<div class="ui-empty-state">加载中...</div>';
                }
            }
            const params = new URLSearchParams({q});
            const url = '/api/knowledge/search?' + params.toString();
            try {
                const data = await kbFetch(url);
                if (requestGeneration !== kbState.docsRequestGeneration) return;
                const docs = data.docs || data.items || [];
                if (!box) return;
                if (!docs.length) {
                    box.innerHTML = '<div class="ui-empty-state">暂无文档</div>';
                    kbState.docsLoaded = true;
                    return;
                }
                box.innerHTML = docs.map(doc => `
                    <button type="button" class="btn-xs kb-nav-button kb-nav-node${doc.doc_id === kbState.currentDocId ? ' is-selected' : ''}" data-doc-id="${kbEsc(doc.doc_id)}" data-click="kbOpenDoc" data-a0="${kbEsc(doc.doc_id)}">
                        <span aria-hidden="true">📄</span><span class="kb-nav-label" title="${kbEsc(doc.title || '无标题')}">${kbEsc(doc.title || '无标题')}</span>
                    </button>
                `).join('');
                kbState.docsLoaded = true;
            } catch (error) {
                if (requestGeneration !== kbState.docsRequestGeneration) return;
                if (hadRenderedDocs) showToast('文档列表刷新失败: ' + error.message, 'error');
                else if (box) box.innerHTML = `<div class="ui-empty-state is-error">加载失败: ${kbEsc(error.message)}</div>`;
            } finally {
                if (requestGeneration === kbState.docsRequestGeneration) {
                    box?.setAttribute('aria-busy', 'false');
                    setActionButtonBusy(searchButton, false);
                }
            }
        }

        function kbSelectSpace(spaceId) {
            kbState.currentSpace = spaceId || 'gms';
            document.getElementById('kb-search-input').value = '';
            kbState.currentParent = '';
            kbState.currentDocId = '';
            kbClearEditor();
            kbRefreshAll();
        }

        function kbSelectFolder(nodeId) {
            kbState.currentParent = nodeId || '';
            kbLoadTree();
            kbLoadDocs();
        }

        function kbClearEditor() {
            const title = document.getElementById('kb-doc-title');
            const tags = document.getElementById('kb-doc-tags');
            const content = document.getElementById('kb-doc-content');
            if (title) title.value = '';
            if (tags) tags.value = '';
            if (content) content.value = '';
            kbState.currentDocId = '';
            kbState.currentNodeId = '';
            kbState.dirty = false;
            kbSetInfoStatus('选择或新建一篇文档。', false);
            document.querySelector('[data-kb-doc-info]')?.replaceChildren();
            const history = document.querySelector('[data-kb-doc-history]');
            if (history) {
                history.hidden = true;
                history.replaceChildren();
            }
        }

        async function kbOpenDoc(docId) {
            const doc = await kbFetch('/api/knowledge/docs/' + encodeURIComponent(docId));
            kbState.currentDocId = doc.doc_id;
            kbState.currentSpace = doc.space_id || kbState.currentSpace;
            kbState.currentNodeId = doc.node_id;
            kbState.currentParent = doc.parent_id || '';
            document.getElementById('kb-doc-title').value = doc.title || '';
            document.getElementById('kb-doc-tags').value = (doc.tags || []).join(', ');
            document.getElementById('kb-doc-content').value = doc.content_md || '';
            kbState.dirty = false;
            kbRenderInfo(doc);
            kbLoadSpaces();
            kbLoadTree();
            kbLoadDocs();
        }

        async function kbOpenCitedDocument(docId) {
            if (kbState.dirty && !await showConfirmDialog('打开引用文档', '当前文档存在未保存的修改，是否继续？')) return;
            await initNotesPage();
            document.querySelector('#page-notes [data-kb-view="personal"]')?.click();
            await kbOpenDoc(docId);
        }

        function kbSetDetailsExpanded(expanded) {
            const info = document.getElementById('kb-side-info');
            const toggle = document.querySelector('[data-kb-info-toggle]');
            if (info) info.hidden = !expanded;
            if (toggle) {
                toggle.setAttribute('aria-expanded', String(expanded));
                toggle.textContent = expanded ? '收起' : '展开';
            }
        }

        function kbSetInfoStatus(message, available = true) {
            const footer = document.querySelector('[data-kb-doc-footer]');
            if (footer) footer.textContent = message;
            for (const control of document.querySelectorAll('#page-notes [data-kb-info-toggle], #page-notes [data-click="kbShowHistory"]')) {
                control.hidden = !available;
            }
            kbSetDetailsExpanded(false);
        }

        function kbRenderInfo(doc) {
            kbSetInfoStatus('文档信息');
            const info = document.querySelector('[data-kb-doc-info]');
            const history = document.querySelector('[data-kb-doc-history]');
            if (history) {
                history.hidden = true;
                history.replaceChildren();
            }
            if (!info) return;
            const links = doc.links || [];
            const attachments = doc.attachments || [];
            info.innerHTML = `
                <div><b>更新：</b>${kbEsc(formatLocalTimestamp(doc.updated_at))}</div>
                <div><b>来源：</b>${kbEsc(doc.source || 'manual')}</div>
                ${doc.summary ? `<div style="margin-top:6px;"><b>摘要：</b>${kbEsc(doc.summary)}</div>` : ''}
                ${links.length ? `<div style="margin-top:6px;"><b>关联：</b><div style="display:flex;flex-wrap:wrap;gap:4px;margin-top:4px;">${links.map(l => `<button type="button" class="btn-xs" data-link-type="${kbEsc(l.target_type)}" data-link-id="${kbEsc(l.target_id)}" data-click="kbOpenKnowledgeLink" data-r0="dataset.linkType" data-r1="dataset.linkId">${kbEsc(kbKnowledgeLinkLabel(l))}</button>`).join('')}</div></div>` : ''}
                ${attachments.length ? `<div style="margin-top:6px;"><b>附件：</b><div style="margin-top:4px;">${attachments.map(a => `<a class="btn-xs" style="display:inline-block;margin:0 4px 4px 0;text-decoration:none;" href="/api/knowledge/docs/${encodeURIComponent(doc.doc_id)}/attachments/${encodeURIComponent(a.attachment_id)}/download">${kbEsc(a.original_name)}</a>`).join('')}</div></div>` : ''}
            `;
        }

        function kbKnowledgeLinkLabel(link) {
            const labels = {test_report:'测试报告', redmine_issue:'Redmine', gerrit_change:'Gerrit', test_case:'测试用例'};
            return `${labels[link.target_type] || link.target_type}: ${link.title || link.target_id}`;
        }

        function kbOpenKnowledgeLink(type, id) {
            const value = String(id || '').trim();
            if (!value) return;
            if (type === 'test_report') {
                if (typeof analyzeReport === 'function') analyzeReport(value);
                else window.GmsWorkspace?.navigate('reports', {report_timestamp:value, origin_page:'notes'});
                return;
            }
            if (type === 'redmine_issue') {
                window.GmsWorkspace?.navigate('redmine-agent', {redmine_issue_id:value, origin_page:'notes'});
                return;
            }
            if (type === 'gerrit_change') {
                window.GmsWorkspace?.navigate('gerrit-dashboard', {gerrit_change_id:value, origin_page:'notes'});
                return;
            }
            if (type === 'test_case') {
                window.GmsWorkspace?.navigate('test', {origin_page:'notes'});
            }
        }

        async function kbNewSpace() {
            const result = await GmsDialogs.form('知识库名称', [{name: 'value', label: '知识库名称', required: true}]);
            const name = result?.value;
            if (!name || !name.trim()) return;
            const sp = await kbFetch('/api/knowledge/spaces', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({name:name.trim()})});
            kbState.currentSpace = sp.space_id;
            await kbRefreshAll();
        }

        async function kbNewFolder() {
            const result = await GmsDialogs.form('目录名称', [{name: 'value', label: '目录名称', required: true}]);
            const title = result?.value;
            if (!title || !title.trim()) return;
            await kbFetch('/api/knowledge/folders', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({space_id:kbState.currentSpace, parent_id:kbState.currentParent, title:title.trim()})});
            await kbLoadTree();
        }

        async function kbNewDoc() {
            const doc = await kbFetch('/api/knowledge/docs', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({space_id:kbState.currentSpace, parent_id:kbState.currentParent, title:'新文档', content_md:'# 新文档\n\n'})});
            await kbRefreshAll();
            await kbOpenDoc(doc.doc_id);
        }

        async function kbSaveDoc() {
            const title = (document.getElementById('kb-doc-title') || {}).value || '';
            const tags = (document.getElementById('kb-doc-tags') || {}).value || '';
            const content = (document.getElementById('kb-doc-content') || {}).value || '';
            if (!content.trim()) { showToast('文档内容不能为空', 'warning'); return; }
            let doc;
            if (kbState.currentDocId) {
                doc = await kbFetch('/api/knowledge/docs/' + encodeURIComponent(kbState.currentDocId), {method:'PUT', headers:{'Content-Type':'application/json'}, body:JSON.stringify({title, tags, content_md:content, raw_content:content})});
            } else {
                doc = await kbFetch('/api/knowledge/docs', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({space_id:kbState.currentSpace, parent_id:kbState.currentParent, title, tags, content_md:content})});
            }
            kbState.dirty = false;
            showToast('已保存', 'success');
            await kbRefreshAll();
            await kbOpenDoc(doc.doc_id);
        }

        async function kbShowHistory() {
            const docId = kbState.currentDocId;
            if (!docId) { showToast('请先选择文档', 'warning'); return; }
            const data = await kbFetch('/api/knowledge/docs/' + encodeURIComponent(docId) + '/versions');
            if (kbState.currentDocId !== docId) return;
            const versions = data.versions || [];
            const info = document.querySelector('[data-kb-doc-history]');
            if (!info) return;
            info.hidden = false;
            kbSetDetailsExpanded(true);
            info.innerHTML = `<div data-ui-type-weight="semibold" class="kb-history-heading">版本历史</div>` + (versions.length
                ? versions.map(version => `<div class="kb-history-row">
                    <span style="flex:1;">v${version.version_no} · ${kbEsc(formatLocalTimestamp(version.created_at))}<br>${kbEsc(version.title)}</span>
                    <button class="btn-xs" data-version-id="${kbEsc(version.version_id)}" data-click="kbRestoreVersion" data-r0="dataset.versionId">恢复</button>
                  </div>`).join('')
                : '<div>暂无历史版本</div>');
        }

        async function kbRestoreVersion(versionId) {
            if (!kbState.currentDocId || !versionId) return;
            if (!await showConfirmDialog(
                '恢复历史版本',
                '恢复这个历史版本？\n当前内容也会保留为新版本。'
            )) return;
            const doc = await kbFetch('/api/knowledge/docs/' + encodeURIComponent(kbState.currentDocId) + '/versions/' + encodeURIComponent(versionId) + '/restore', {method:'POST'});
            await kbOpenDoc(doc.doc_id);
            showToast('历史版本已恢复', 'success');
        }

        async function kbDeleteCurrent() {
            if (!kbState.currentNodeId) return;
            if (!await showConfirmDialog(
                '删除知识库文档',
                '确定删除当前文档？此操作不可恢复。'
            )) return;
            await kbFetch('/api/knowledge/nodes/' + encodeURIComponent(kbState.currentNodeId), {method:'DELETE'});
            kbClearEditor();
            await kbRefreshAll();
        }

        function kbSearch() { kbLoadDocs(); }

        function kbBindUploadDropZone() {
            if (kbState.uploadDropBound) return;
            const zone = document.getElementById('kb-upload-drop-zone');
            if (!zone) return;
            zone.addEventListener('dragover', event => {
                event.preventDefault();
                event.stopPropagation();
                if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy';
            });
            zone.addEventListener('drop', event => {
                event.preventDefault();
                event.stopPropagation();
                const files = Array.from(event.dataTransfer?.files || []);
                if (!files.length) return;
                if (kbState.policyImport && files.some(file => !/\.(pdf|html?)$/i.test(file.name))) {
                    document.getElementById('kb-upload-status').textContent = '外部规范仅支持 PDF / HTML 文件。';
                    return;
                }
                void kbHandleFileSelect({files});
            });
            kbState.uploadDropBound = true;
        }

        function kbOpenUpload(policy = false) {
            kbBindUploadDropZone();
            kbState.policyImport = policy === true;
            const input = document.getElementById('kb-upload-input');
            if (!input.dataset.defaultAccept) input.dataset.defaultAccept = input.accept || '*/*';
            input.accept = kbState.policyImport ? '.pdf,.html,.htm' : input.dataset.defaultAccept;
            input.value = '';
            document.getElementById('kb-upload-status').textContent = '';
            ModalManager.open('kb-upload-modal');
        }
        function kbCloseUpload() { ModalManager.close('kb-upload-modal'); }

        async function kbHandleFileSelect(input) {
            const files = Array.from(input.files || []);
            const status = document.getElementById('kb-upload-status');
            if (!files.length) return;
            try {
                for (let i = 0; i < files.length; i++) {
                    if (status) status.textContent = `上传解析中 ${i + 1}/${files.length}: ${files[i].name}`;
                    const form = new FormData();
                    form.append('file', files[i]);
                    form.append('space_id', kbState.currentSpace);
                    form.append('parent_id', kbState.currentParent);
                    if (kbState.policyImport) form.append('tags', 'external-policy-ai-approved');
                    const doc = await kbFetch('/api/knowledge/upload', {method:'POST', body:form});
                    kbState.currentDocId = doc.doc_id;
                }
                kbCloseUpload();
                await kbRefreshAll();
                if (kbState.currentDocId) await kbOpenDoc(kbState.currentDocId);
            } catch (e) {
                if (status) status.textContent = e.message;
            }
        }

        Object.assign(window, {initNotesPage, kbOpenCitedDocument, kbNewSpace, kbSelectSpace, kbSelectFolder, kbNewFolder, kbNewDoc, kbOpenDoc, kbSaveDoc, kbShowHistory, kbRestoreVersion, kbDeleteCurrent, kbSearch, kbOpenUpload, kbCloseUpload, kbHandleFileSelect, kbOpenKnowledgeLink});

        async function saveToWiki(payload) {
            const notebookSpaces = {
                '测试问题库': 'issues', 'Redmine问题沉淀': 'issues',
                'Gerrit补丁说明': 'issues', '设备接入文档': 'devices',
                '固件烧录文档': 'devices', 'FAQ': 'gms'
            };
            const tags = payload.tags || (payload.notebook ? [payload.notebook] : '');
            const body = {
                space_id: payload.space_id || notebookSpaces[payload.notebook] || 'issues',
                title: payload.title || '',
                content_md: payload.content || payload.content_md || '',
                tags,
                source: payload.source || 'diagnosis',
                links: Array.isArray(payload.links) ? payload.links : [],
            };
            const resp = await fetch('/api/knowledge/docs', {method:'POST', headers:{'Content-Type':'application/json'}, credentials:'same-origin', body:JSON.stringify(body)});
            const result = await resp.json().catch(() => ({}));
            if (!resp.ok || result.success === false) throw new Error(result.error || result.message || '存入知识库失败');
            return result.data !== undefined ? result.data : result;
        }
        Object.assign(window, {saveToWiki});

