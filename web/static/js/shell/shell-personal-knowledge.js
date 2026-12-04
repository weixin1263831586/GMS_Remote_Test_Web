        // ==================== 知识空间 ====================
        const kbState = {
            initialized: false,
            initPromise: null,
            policyImport: false,
            uploadDropBound: false,
            spaces: [],
            nodes: [],
            collapsedFolders: new Set(),
            treeSort: 'name-asc',
            treeBusy: false,
            currentSpace: '',
            currentParent: '',
            currentDocId: '',
            currentNodeId: '',
            currentDoc: null,
            historyVersion: null,
            docGeneration: 0,
            pendingDoc: null,
            treeSpace: '',
            treeRequestGeneration: 0,
            spacesRequestGeneration: 0,
            renderedDocuments: new Map(),
            versionUploadId: '',
            uploadBusy: false,
            dirty: false,
            editing: false,
            draftPreview: false,
            draftImages: new Map(),
            saving: false,
            docsLoaded: false,
            docsRequestGeneration: 0,
        };

        function kbApiData(result) {
            if (result && result.success === false) throw new Error(result.error || '请求失败');
            return result && result.data !== undefined ? result.data : result;
        }

        async function kbFetch(url, options, retried = false, transport = fetch) {
            const response = await transport(url, {credentials: 'same-origin', ...(options || {})});
            const result = await response.json().catch(() => ({}));
            if (!retried && (url.startsWith('/api/knowledge/external/') || ((url === '/api/knowledge/upload' || url.endsWith('/versions/upload')) && kbState.policyImport)) && response.status === 403 && result.detail?.elevation_required && typeof window.requestElevatedAccess === 'function') {
                if (await window.requestElevatedAccess('管理外部知识源')) return kbFetch(url, options, true, transport);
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

        async function initNotesPage() {
            if (kbState.initialized) return kbState.initPromise;
            kbState.initialized = true;
            const content = document.getElementById('kb-doc-content');
            const title = document.getElementById('kb-doc-title');
            const tags = document.getElementById('kb-doc-tags');
            content?.addEventListener('paste', kbPasteImages);
            [content, title, tags].forEach(el => { if (el) el.addEventListener('input', () => { if (kbState.editing) kbState.dirty = true; }); });
            window.addEventListener('beforeunload', event => {
                if (kbState.editing && kbState.dirty) { event.preventDefault(); event.returnValue = ''; }
            });
            document.querySelector('[data-kb-info-toggle]')?.addEventListener('click', () => {
                const info = document.getElementById('kb-side-info');
                if (info) kbSetDetailsExpanded(info.hidden);
            });
            kbBindTreeActions();
            kbInitExternalSources();
            kbState.initPromise = kbRefreshAll();
            return kbState.initPromise;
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

        function kbCanManageSpace() {
            const space = kbState.spaces.find(space => space.space_id === kbState.currentSpace);
            return Boolean(space && (space.visibility === 'public' || space.space_id === 'public_knowledge'
                ? space.can_manage === true : space.can_manage !== false));
        }

        function kbCanManageDocument(doc = kbState.currentDoc) {
            if (!doc) return false;
            return doc.visibility === 'public' || doc.space_id === 'public_knowledge'
                ? doc.can_manage === true : doc.can_manage !== false;
        }

        function kbSyncNavSelection() {
            const canManage = kbCanManageSpace();
            for (const action of ['kbNewFolder', 'kbNewDoc', 'kbOpenUpload']) {
                const button = document.querySelector('#page-notes .kb-layout [data-click="' + action + '"]');
                if (button) button.hidden = !canManage;
            }
            const notice = document.querySelector('#page-notes [data-kb-space-readonly]');
            if (notice) {
                const space = kbState.spaces.find(item => item.space_id === kbState.currentSpace);
                notice.hidden = canManage || !space;
            }
            const pending = kbState.pendingDoc;
            const selectedDoc = pending?.docId || kbState.currentDocId;
            for (const button of document.querySelectorAll('#page-notes .kb-nav-button[data-click]')) {
                const action = button.dataset.click;
                const id = button.dataset.a0 || '';
                const isDoc = action === 'kbOpenDoc';
                const selected = isDoc ? id === selectedDoc
                    : action === 'kbSelectSpace' ? id === kbState.currentSpace
                    : id === kbState.currentParent;
                button.classList.toggle('is-selected', selected);
                if (isDoc) {
                    const loading = Boolean(pending && id === pending.docId);
                    button.classList.toggle('is-loading', loading);
                    if (loading) button.setAttribute('aria-busy', 'true');
                    else button.removeAttribute('aria-busy');
                    if (selected && !loading) button.setAttribute('aria-current', 'true');
                    else button.removeAttribute('aria-current');
                }
            }
            const panel = document.getElementById('kb-editor')?.closest('.ui-workspace-panel');
            if (panel) {
                panel.inert = Boolean(pending || kbState.saving);
                if (pending || kbState.saving) panel.setAttribute('aria-busy', 'true');
                else panel.removeAttribute('aria-busy');
            }
        }

        function kbCancelPendingDocument() {
            const pending = kbState.pendingDoc;
            if (!pending) return;
            kbState.pendingDoc = null;
            pending.controller.abort();
            kbSyncNavSelection();
        }

        async function kbLoadSpaces() {
            const generation = ++kbState.spacesRequestGeneration;
            const data = await kbFetch('/api/knowledge/spaces');
            if (generation !== kbState.spacesRequestGeneration) return;
            kbState.spaces = data.spaces || [];
            if (!kbState.spaces.find(s => s.space_id === kbState.currentSpace)) kbState.currentSpace = kbState.spaces[0]?.space_id || '';
            const box = document.getElementById('kb-space-list');
            if (!box) return;
            box.innerHTML = kbState.spaces.map(sp => `
                <div class="kb-space-row">
                    <button class="btn-xs kb-nav-button${sp.space_id === kbState.currentSpace ? ' is-selected' : ''}" data-click="kbSelectSpace" data-a0="${kbEsc(sp.space_id)}">
                        <span class="kb-nav-label" title="${kbEsc(sp.name)}">${kbEsc(sp.name)}</span><span class="kb-nav-count">(${Number(sp.doc_count) || 0})</span>
                    </button>
                    <button type="button" class="btn-xs ui-icon-button ui-icon-button--dense btn-danger-quiet kb-folder-delete" data-click="kbDeleteSpace" data-a0="${kbEsc(sp.space_id)}" aria-label="${kbIsPublicSpace(sp) ? '清空公共知识库' : '删除知识库：' + kbEsc(sp.name)}" title="${kbCanDeleteSpace(sp) ? (kbIsPublicSpace(sp) ? '清空公共知识库' : '删除知识库') : '无删除权限：公共知识库仅管理员可修改'}"${kbCanDeleteSpace(sp) ? '' : ' disabled'}><svg class="ui-icon" aria-hidden="true" focusable="false"><use href="/static/icons/ui.svg#trash"></use></svg></button>
                </div>
            `).join('');
            kbSyncNavSelection();
        }

        async function kbLoadTree() {
            const space = kbState.currentSpace;
            const requestGeneration = ++kbState.treeRequestGeneration;
            const data = space ? await kbFetch('/api/knowledge/tree?space_id=' + encodeURIComponent(space)) : {nodes: []};
            if (requestGeneration !== kbState.treeRequestGeneration || space !== kbState.currentSpace) return;
            kbState.treeSpace = space;
            kbState.nodes = data.nodes || [];
            kbRenderTree();
        }

        function kbDocumentName(doc) {
            return doc.source_file || doc.title || '无标题';
        }

        function kbDocumentNameMarkup(doc) {
            const name = kbDocumentName(doc);
            const suffix = doc.source_file && name.match(/\.[^./\\\s]+$/u);
            if (!suffix || suffix.index === 0) return kbEsc(name);
            return '<span class="kb-file-name"><span class="kb-file-stem">'
                + kbEsc(name.slice(0, suffix.index)) + '</span><span class="kb-file-suffix">'
                + kbEsc(suffix[0]) + '</span></span>';
        }

        function kbRenderTree() {
            const tree = document.getElementById('kb-tree');
            if (!tree) return;
            const scroll = tree.scrollTop;
            const canManage = kbCanManageSpace();
            const children = Object.create(null);
            kbState.nodes.forEach(n => {
                const pid = n.parent_id || '';
                (children[pid] = children[pid] || []).push(n);
            });
            // Count authorized document nodes from the complete tree, not visible rows
            // or immediate child counts. Cache subtree totals for this render only.
            const docCounts = new Map();
            function countDocs(pid) {
                if (docCounts.has(pid)) return docCounts.get(pid);
                const count = (children[pid] || []).reduce((total, node) =>
                    total + (node.type === 'folder' ? countDocs(node.node_id)
                        : node.type === 'doc' && node.doc_id ? 1 : 0), 0);
                docCounts.set(pid, count);
                return count;
            }
            const [field, direction] = kbState.treeSort.split('-');
            const collator = new Intl.Collator('zh-CN', {numeric:true, sensitivity:'base'});
            const compare = (a, b) => {
                if (a.type !== b.type) return a.type === 'folder' ? -1 : 1;
                const nameOrder = collator.compare(kbDocumentName(a), kbDocumentName(b));
                const delta = field === 'name' ? nameOrder
                    : (Date.parse(a[field + '_at']) || 0) - (Date.parse(b[field + '_at']) || 0);
                return (direction === 'desc' ? -delta : delta) || nameOrder || a.node_id.localeCompare(b.node_id);
            };
            function render(pid, depth) {
                const siblings = children[pid] || [];
                if (field !== 'manual') siblings.sort(compare);
                return siblings.map(n => {
                    const isDoc = n.type === 'doc';
                    const active = (isDoc && n.doc_id === kbState.currentDocId) || (!isDoc && n.node_id === kbState.currentParent);
                    const click = isDoc ? 'kbOpenDoc' : 'kbSelectFolder';
                    const clickArg = isDoc ? kbEsc(n.doc_id) : kbEsc(n.node_id);
                    const id = kbEsc(n.node_id);
                    const expanded = !kbState.collapsedFolders.has(n.node_id);
                    return `
                        <div class="kb-tree-node">
                            <div class="kb-tree-row" data-kb-node="${id}" style="--kb-indent:${Math.min(depth * 14, 56)}px">
                                ${isDoc ? '' : `<button type="button" class="btn-xs ui-icon-button ui-icon-button--dense kb-folder-toggle" data-kb-toggle="${id}" aria-expanded="${expanded}" aria-controls="kb-children-${id}" aria-label="${expanded ? '折叠' : '展开'}目录：${kbEsc(n.title)}"><svg class="ui-icon" aria-hidden="true" focusable="false"><use href="/static/icons/ui.svg#play"></use></svg></button>`}
                                <button type="button" class="btn-xs kb-nav-button kb-nav-node${active ? ' is-selected' : ''}" draggable="${canManage && field === 'manual'}" data-click="${click}" data-a0="${clickArg}">
                                    <span aria-hidden="true">${isDoc ? '📄' : '📁'}</span><span class="kb-nav-label" title="${kbEsc(kbDocumentName(n))}">${kbDocumentNameMarkup(n)}</span>
                                    ${isDoc ? '' : `<span class="kb-nav-count" title="含子目录的文档总数">(${countDocs(n.node_id)})</span>`}
                                </button>
                                ${isDoc || !canManage ? '' : `<button type="button" class="btn-xs ui-icon-button ui-icon-button--dense btn-danger-quiet kb-folder-delete" data-kb-delete="${id}" aria-label="删除目录：${kbEsc(n.title)}" title="删除目录"><svg class="ui-icon" aria-hidden="true" focusable="false"><use href="/static/icons/ui.svg#trash"></use></svg></button>`}
                            </div>
                            ${isDoc ? '' : `<div id="kb-children-${id}" class="kb-tree-children"${expanded ? '' : ' hidden'}>${render(n.node_id, depth + 1)}</div>`}
                        </div>
                    `;
                }).join('');
            }
            tree.innerHTML = `<button class="btn-xs kb-nav-button${kbState.currentParent ? '' : ' is-selected'}" data-click="kbSelectFolder" data-a0="">全部文档</button>` + (render('', 0) || '<div class="ui-empty-state ui-empty-state--compact" data-ui-type-size="body">暂无目录</div>');
            tree.scrollTop = scroll;
            kbSyncNavSelection();
        }

        function kbToggleFolder(nodeId, expanded = kbState.collapsedFolders.has(nodeId)) {
            const node = kbState.nodes.find(n => n.node_id === nodeId && n.type === 'folder');
            if (!node) return;
            if (expanded) kbState.collapsedFolders.delete(nodeId);
            else kbState.collapsedFolders.add(nodeId);
            const toggle = document.querySelector('#kb-tree [data-kb-toggle="' + CSS.escape(nodeId) + '"]');
            const children = document.getElementById('kb-children-' + nodeId);
            if (children) children.hidden = !expanded;
            if (toggle) {
                toggle.setAttribute('aria-expanded', String(expanded));
                toggle.setAttribute('aria-label', (expanded ? '折叠' : '展开') + '目录：' + node.title);
            }
        }

        async function kbDeleteFolder(nodeId) {
            if (!kbCanManageSpace() || kbState.treeBusy || kbState.saving || kbState.uploadBusy || kbState.pendingDoc) return;
            const folder = kbState.nodes.find(n => n.node_id === nodeId && n.type === 'folder');
            if (!folder) return;
            const descendants = new Set([nodeId]);
            const queue = [nodeId];
            for (let i = 0; i < queue.length; i++) {
                for (const node of kbState.nodes) {
                    if (node.parent_id === queue[i] && !descendants.has(node.node_id)) {
                        descendants.add(node.node_id);
                        queue.push(node.node_id);
                    }
                }
            }
            const docs = kbState.nodes.filter(n => descendants.has(n.node_id) && n.doc_id);
            const space = kbState.currentSpace;
            kbState.treeBusy = true;
            try {
                if (descendants.has(kbState.currentNodeId) && !await kbConfirmDiscard()) return;
                if (!await showConfirmDialog('删除目录', '确定删除目录「' + folder.title + '」？\n同时删除其全部子目录、文档（含 ' + docs.length + ' 篇已加载文档）、附件及历史版本。\n此操作不可恢复。')) return;
                if (space !== kbState.currentSpace || kbState.saving || kbState.uploadBusy || kbState.pendingDoc) return;
                await kbFetch('/api/knowledge/nodes/' + encodeURIComponent(nodeId), {method:'DELETE'});
                for (const id of descendants) kbState.collapsedFolders.delete(id);
                for (const doc of docs) kbState.renderedDocuments.delete(doc.doc_id);
                if (descendants.has(kbState.currentParent)) kbState.currentParent = folder.parent_id || '';
                if (descendants.has(kbState.currentNodeId)) kbClearEditor();
                await kbRefreshAll();
                showToast('目录已删除', 'success');
            } catch (error) { showToast('删除目录失败：' + error.message, 'error'); }
            finally { kbState.treeBusy = false; }
        }

        function kbBindTreeActions() {
            const tree = document.getElementById('kb-tree');
            const sort = document.getElementById('kb-tree-sort');
            if (!tree || !sort) return;
            let source = '', marked = null;
            const clear = () => {
                marked?.classList.remove('kb-drop-before', 'kb-drop-after');
                marked = null;
            };
            const stop = () => { source = ''; clear(); };
            const rowOf = event => event.target.closest?.('.kb-tree-row');
            const canDrop = row => {
                const node = kbState.nodes.find(n => n.node_id === source);
                const target = kbState.nodes.find(n => n.node_id === row?.dataset.kbNode);
                return kbCanManageSpace() && kbState.treeSort === 'manual' && !kbState.treeBusy && node && target &&
                    node !== target && (node.parent_id || '') === (target.parent_id || '');
            };
            const positionOf = (event, row) => event.clientY < row.getBoundingClientRect().top + row.offsetHeight / 2 ? 'before' : 'after';
            sort.addEventListener('change', () => {
                stop();
                kbState.treeSort = sort.value;
                const title = '目录排序：' + sort.selectedOptions[0].textContent;
                sort.title = title;
                sort.parentElement.title = title;
                if (kbState.treeSpace === kbState.currentSpace) kbRenderTree();
            });
            tree.addEventListener('click', event => {
                const toggle = event.target.closest?.('[data-kb-toggle]');
                const remove = event.target.closest?.('[data-kb-delete]');
                if (toggle) kbToggleFolder(toggle.dataset.kbToggle);
                if (remove) void kbDeleteFolder(remove.dataset.kbDelete);
            });
            tree.addEventListener('dragstart', event => {
                const row = rowOf(event);
                if (!kbCanManageSpace() || !row || kbState.treeBusy || kbState.treeSort !== 'manual' || !event.target.matches('[draggable="true"]')) {
                    event.preventDefault(); return;
                }
                source = row.dataset.kbNode;
                event.dataTransfer.setData('text/plain', source);
                event.dataTransfer.effectAllowed = 'move';
            });
            tree.addEventListener('dragover', event => {
                const row = rowOf(event);
                clear();
                if (!canDrop(row)) return;
                event.preventDefault();
                event.dataTransfer.dropEffect = 'move';
                marked = row;
                row.classList.add('kb-drop-' + positionOf(event, row));
            });
            tree.addEventListener('dragleave', event => { if (!tree.contains(event.relatedTarget)) clear(); });
            tree.addEventListener('dragend', stop);
            tree.addEventListener('drop', async event => {
                const row = rowOf(event);
                if (!canDrop(row)) { stop(); return; }
                event.preventDefault();
                const node = kbState.nodes.find(n => n.node_id === source);
                const target = row.dataset.kbNode;
                const position = positionOf(event, row);
                stop();
                kbState.treeBusy = true;
                try {
                    await kbFetch('/api/knowledge/nodes/' + encodeURIComponent(node.node_id) + '/move', {
                        method: 'POST', headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({parent_id: node.parent_id || '', relative_to: target, position})
                    });
                    await kbLoadTree();
                } catch (error) { showToast('排序失败：' + error.message, 'error'); }
                finally { kbState.treeBusy = false; }
            });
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
                        <span aria-hidden="true">📄</span><span class="kb-nav-label" title="${kbEsc(kbDocumentName(doc))}">${kbDocumentNameMarkup(doc)}</span>
                    </button>
                `).join('');
                kbState.docsLoaded = true;
                kbSyncNavSelection();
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

        function kbIsPublicSpace(space) {
            return space?.space_id === 'public_knowledge' || space?.visibility === 'public';
        }

        function kbCanDeleteSpace(space) {
            return Boolean(space && (kbIsPublicSpace(space)
                ? space.can_manage === true : space.can_manage !== false));
        }

        async function kbDeleteSpace(spaceId) {
            const space = kbState.spaces.find(item => item.space_id === spaceId);
            if (!kbCanDeleteSpace(space) || kbState.treeBusy || kbState.saving || kbState.uploadBusy || kbState.pendingDoc) return;
            const selected = kbState.currentSpace === spaceId;
            const shared = kbIsPublicSpace(space);
            kbState.treeBusy = true;
            try {
                if (selected && !await kbConfirmDiscard()) return;
                const action = shared ? '清空公共知识库' : '删除知识库';
                const warning = shared
                    ? '确定清空公共知识库？所有用户将无法再访问其中的内容，系统公共知识库入口会保留。'
                    : '确定删除知识库「' + space.name + '」？';
                if (!await showConfirmDialog(action, warning + '\n将同时删除其中的所有目录、文档（当前 ' + (Number(space.doc_count) || 0) + ' 篇）、附件和历史版本。\n此操作不可恢复。')) return;
                if (!kbCanDeleteSpace(kbState.spaces.find(item => item.space_id === spaceId)) ||
                    kbState.saving || kbState.uploadBusy || kbState.pendingDoc) return;
                await kbFetch('/api/knowledge/spaces/' + encodeURIComponent(spaceId), {method:'DELETE'});
                if (shared) space.doc_count = 0;
                else kbState.spaces = kbState.spaces.filter(item => item.space_id !== spaceId);
                kbState.renderedDocuments.clear();
                if (selected) {
                    kbState.currentSpace = shared ? spaceId : '';
                    kbState.currentParent = '';
                    kbState.treeSpace = '';
                    kbState.treeRequestGeneration++;
                    kbState.docsRequestGeneration++;
                    kbState.collapsedFolders.clear();
                    kbState.nodes = [];
                    document.getElementById('kb-tree')?.replaceChildren();
                    document.getElementById('kb-doc-list')?.replaceChildren();
                    document.getElementById('kb-search-input').value = '';
                    kbClearEditor();
                }
                await kbRefreshAll();
                showToast(shared ? '公共知识库已清空' : '知识库已删除', 'success');
            } catch (error) {
                showToast('删除或刷新知识库失败：' + error.message, 'error');
            } finally {
                kbState.treeBusy = false;
            }
        }

        async function kbSelectSpace(spaceId) {
            if (kbState.saving || kbState.treeBusy || !await kbConfirmDiscard()) return;
            const next = spaceId || '';
            if (next !== kbState.currentSpace) {
                kbState.treeRequestGeneration++;
                kbState.treeSpace = '';
                document.getElementById('kb-tree').replaceChildren();
            }
            kbState.currentSpace = next;
            document.getElementById('kb-search-input').value = '';
            kbState.currentParent = '';
            kbState.currentDocId = '';
            kbClearEditor();
            await kbRefreshAll();
        }

        function kbSelectFolder(nodeId) {
            if (kbState.treeBusy) return;
            kbState.currentParent = nodeId || '';
            if (nodeId) kbToggleFolder(nodeId, true);
            kbSyncNavSelection();
            if (kbState.treeSpace !== kbState.currentSpace) kbLoadTree();
            if (document.getElementById('kb-search-input')?.value.trim()) kbLoadDocs();
        }

        const KB_IMAGE_TYPES = {'image/png':'png', 'image/jpeg':'jpg', 'image/gif':'gif', 'image/webp':'webp'};
        const KB_IMAGE_LIMIT = 8 * 1024 * 1024;
        function kbClearDraftImages() {
            for (const item of kbState.draftImages.values()) URL.revokeObjectURL(item.url);
            kbState.draftImages.clear();
        }
        function kbPasteImages(event) {
            if (!kbState.editing || kbState.saving || kbState.draftPreview || kbState.currentDoc?.read_only) return;
            const files = Array.from(event.clipboardData?.items || [])
                .filter(item => item.kind === 'file' && item.type.startsWith('image/'))
                .map(item => item.getAsFile()).filter(Boolean);
            if (!files.length) return;
            event.preventDefault();
            const editor = event.currentTarget;
            let total = Array.from(kbState.draftImages.values()).reduce((sum, item) => sum + item.file.size, 0);
            if (files.some(file => !KB_IMAGE_TYPES[file.type] || file.size > KB_IMAGE_LIMIT) ||
                total + files.reduce((sum, file) => sum + file.size, 0) > KB_IMAGE_LIMIT * 2 ||
                files.length + kbState.draftImages.size > 32) {
                showToast('仅支持 PNG/JPEG/GIF/WebP，单张不超过 8 MB，本次合计不超过 16 MB', 'warning');
                return;
            }
            const snippets = files.map(file => {
                const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
                const name = 'paste-' + id + '.' + KB_IMAGE_TYPES[file.type];
                kbState.draftImages.set(name, {file, url: URL.createObjectURL(file)});
                return '![图片](' + name + ')';
            });
            editor.setRangeText(snippets.join('\n'), editor.selectionStart, editor.selectionEnd, 'end');
            editor.dispatchEvent(new Event('input', {bubbles: true}));
        }
        function kbImagePayload(name, file) {
            return new Promise((resolve, reject) => {
                const reader = new FileReader();
                reader.onload = () => resolve({name, data: String(reader.result).split(',', 2)[1]});
                reader.onerror = () => reject(new Error('读取粘贴图片失败'));
                reader.readAsDataURL(file);
            });
        }

        function kbApplyDocumentMode(doc, version = null, edit = false) {
            kbClearDraftImages();
            // Preserve the read-only boundary even when a stale API payload
            // predates the explicit read_only field.
            if (doc && (doc.source_file || doc.original_attachment_id ||
                (doc.tags || []).includes('external-policy-ai-approved'))) {
                doc = {...doc, read_only: true};
            }
            kbState.currentDoc = doc;
            kbState.historyVersion = version;
            const canManage = kbCanManageDocument(doc);
            const readonly = Boolean(doc && (doc.read_only || version || !canManage));
            const imported = Boolean(doc?.read_only);
            const editing = !readonly && Boolean(doc && edit);
            const reading = Boolean(doc) && !editing;
            kbState.editing = editing;
            kbState.draftPreview = false;
            const root = document.getElementById('kb-editor');
            const editor = document.getElementById('kb-doc-content');
            const preview = document.getElementById('kb-doc-preview');
            const title = document.getElementById('kb-doc-title');
            const tags = document.getElementById('kb-doc-tags');
            const shown = version || doc || {};
            title.value = shown.title || '';
            title.readOnly = !editing;
            title.hidden = !editing;
            const titleText = root.querySelector('[data-kb-title-text]');
            titleText.hidden = editing;
            titleText.innerHTML = doc ? kbDocumentNameMarkup(shown) : '';
            titleText.title = doc ? kbDocumentName(shown) : '';
            tags.readOnly = !editing;
            tags.value = (doc?.tags || []).join(', ');
            editor.readOnly = !editing;
            editor.hidden = !editing;
            editor.value = editing ? String(shown.content_md || shown.raw_content || '') : '';
            preview.hidden = editing;
            preview.replaceChildren();
            if (reading) {
                const text = String(shown.content_md || shown.raw_content || '');
                kbMountReadonlyDocument(preview, doc, version, text);
                preview.scrollTop = 0;
            } else if (!doc) {
                const empty = document.createElement('div');
                empty.className = 'ui-empty-state';
                empty.textContent = '选择或新建一篇文档。';
                preview.append(empty);
            }
            kbRenderOutline(preview, reading, shown.title, shown.pdf_bookmarks);
            root.querySelector('[data-kb-readonly]').hidden = !readonly;
            root.querySelector('[data-click="kbSaveDoc"]').hidden = !editing;
            root.querySelector('[data-click="kbStartEdit"]').hidden = !reading || readonly;
            root.querySelector('[data-click="kbCancelEdit"]').hidden = !editing;
            const draft = root.querySelector('[data-click="kbToggleDraftPreview"]');
            draft.hidden = !editing;
            draft.textContent = '预览';
            root.querySelector('[data-click="kbCopyMarkdown"]').hidden = !reading;
            root.querySelector('[data-click="kbDownloadMarkdown"]').hidden = !reading;
            root.querySelector('[data-click="kbEditMetadata"]').hidden = !canManage || !imported || Boolean(version);
            root.querySelector('[data-click="kbOpenVersionUpload"]').hidden = !canManage || !imported || Boolean(version);
            root.querySelector('[data-click="kbReturnCurrent"]').hidden = !version;
            root.querySelector('[data-click="kbDeleteCurrent"]').hidden = !canManage || !doc || Boolean(version) || editing;
            const original = root.querySelector('[data-kb-original]');
            const attachment = shown.original_attachment_id || (!version && shown.legacy_original_attachment_id);
            original.hidden = !attachment;
            original.removeAttribute('href');
            const originalPreview = root.querySelector('[data-kb-original-preview]');
            originalPreview.hidden = true;
            originalPreview.removeAttribute('href');
            if (attachment && doc?.doc_id) {
                original.href = kbOriginalUrl(doc.doc_id, attachment);
                if (/\.pdf$/i.test(shown.source_file || '')) {
                    originalPreview.href = original.href + '?preview=true';
                    originalPreview.hidden = false;
                }
            }
            const label = root.querySelector('[data-kb-readonly]');
            label.textContent = version ? '历史版本 v' + version.version_no : doc?.visibility === 'public' ? '公共 · 只读' : '只读';
            kbUpdateDocumentFooter();
        }

        function kbUpdateDocumentFooter() {
            const footer = document.querySelector('[data-kb-doc-footer]');
            if (!footer || !kbState.currentDoc) return;
            const doc = kbState.currentDoc;
            footer.textContent = !kbCanManageDocument(doc) ? '公共知识库 · 只读' : kbState.historyVersion ? '历史版本 · 正文只读'
                : doc.read_only ? (doc.original_sha256 ? '导入文档 · 正文只读' : '导入文档 · 正文只读 · 原件版本待核验')
                : '自建文档 · ' + (kbState.editing ? (kbState.draftPreview ? '编辑预览' : '编辑模式') : '阅读模式');
        }

        function kbConfirmDiscard() {
            return kbState.editing && kbState.dirty
                ? showConfirmDialog('未保存的修改', '当前文档存在未保存的修改，是否放弃？')
                : Promise.resolve(true);
        }

        function kbStartEdit() {
            if (kbState.editing || kbState.saving || kbState.pendingDoc || !kbState.currentDoc || !kbCanManageDocument() || kbState.currentDoc.read_only || kbState.historyVersion) return;
            kbApplyDocumentMode(kbState.currentDoc, null, true);
            kbState.dirty = false;
            document.getElementById('kb-doc-content').focus();
        }

        async function kbCancelEdit() {
            if (!kbState.editing || kbState.saving || !await kbConfirmDiscard()) return;
            kbApplyDocumentMode(kbState.currentDoc);
            kbState.dirty = false;
        }

        function kbToggleDraftPreview() {
            if (!kbState.editing || kbState.saving) return;
            const editor = document.getElementById('kb-doc-content');
            const preview = document.getElementById('kb-doc-preview');
            const title = document.getElementById('kb-doc-title').value;
            kbState.draftPreview = !kbState.draftPreview;
            editor.hidden = kbState.draftPreview;
            preview.hidden = !kbState.draftPreview;
            if (kbState.draftPreview) {
                GmsMarkdown.mount(preview, editor.value, 'document', {
                    resolveResource: kbDocumentResourceResolver(kbState.currentDoc, null)
                });
                kbRenderOutline(preview, true, title);
                preview.scrollTop = 0;
            } else {
                preview.replaceChildren();
                kbRenderOutline(preview, false, title);
                editor.focus();
            }
            document.querySelector('#kb-editor [data-click="kbToggleDraftPreview"]').textContent = kbState.draftPreview ? '继续编辑' : '预览';
            kbUpdateDocumentFooter();
        }

        function kbReadableMarkdown(shown) {
            const text = String(shown.content_md || shown.raw_content || '');
            if (!/\.pdf$/i.test(shown.source_file || '')) return text;
            let fence = null;
            return text.split('\n').filter(line => {
                const marker = line.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
                if (marker) {
                    if (!fence) fence = marker[1];
                    else if (marker[1][0] === fence[0] && marker[1].length >= fence.length && !marker[2].trim()) fence = null;
                    return true;
                }
                return fence || !/^## PDF 第 \d+ 页\s*$/.test(line);
            }).join('\n').trim();
        }

        async function kbCopyMarkdown() {
            const shown = kbState.historyVersion || kbState.currentDoc;
            if (!shown || kbState.editing) return;
            await copyTextToClipboard(kbReadableMarkdown(shown));
            showToast('Markdown 已复制', 'success');
        }

        function kbDownloadMarkdown() {
            const shown = kbState.historyVersion || kbState.currentDoc;
            if (!shown || kbState.editing) return;
            const blob = new Blob([kbReadableMarkdown(shown)], {type: 'text/markdown;charset=utf-8'});
            const url = URL.createObjectURL(blob);
            const link = document.createElement('a');
            link.href = url;
            link.download = String(shown.title || '文档').replace(/[\\/:*?"<>|\x00-\x1f]/g, '_').slice(0, 120) + '.md';
            document.body.append(link);
            link.click();
            link.remove();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
        }

        function kbMountReadonlyDocument(preview, doc, version, text) {
            // Only reuse a rendered tree after a fresh, authorized GET confirms
            // the exact revision, content and resource mapping. Keep memory bounded.
            const key = !version && doc?.doc_id && doc.current_revision && GmsMarkdown.available()
                ? doc.doc_id : '';
            const signature = key ? JSON.stringify([
                doc.current_revision, doc.title, doc.original_attachment_id,
                (doc.attachments || []).map(a => [a.attachment_id, a.original_name]),
                (doc.bundle_assets || []).map(a => [a.path, a.image, a.pdf])
            ]) : '';
            const cache = kbState.renderedDocuments;
            const cached = key ? cache.get(key) : null;
            if (cached && cached.signature === signature && cached.text === text) {
                cache.delete(key);
                cache.set(key, cached);
                preview.replaceChildren(cached.root);
                return;
            }
            GmsMarkdown.mount(preview, text, 'document', {
                resolveResource: kbDocumentResourceResolver(doc, version)
            });
            if (/\.pdf$/i.test((version || doc)?.source_file || '')) {
                preview.firstElementChild?.classList.add('kb-pdf-document');
                // Physical page boundaries remain in stored Markdown and evidence
                // offsets, but must not interrupt reading or become outline chapters.
                for (const node of preview.querySelectorAll('h2')) {
                    if (/^PDF 第 \d+ 页$/.test(node.textContent.trim())) {
                        node.classList.add('kb-pdf-page-marker');
                        node.setAttribute('aria-hidden', 'true');
                    }
                }
            }
            if (!key) return;
            cache.delete(key);
            const limit = 350000;
            if (text.length > limit || !preview.firstElementChild) return;
            cache.set(key, {signature, text, root: preview.firstElementChild});
            let size = Array.from(cache.values()).reduce((sum, entry) => sum + entry.text.length, 0);
            while (cache.size > 3 || size > limit) {
                const oldest = cache.keys().next().value;
                size -= cache.get(oldest).text.length;
                cache.delete(oldest);
            }
        }

        function kbDocumentResourceResolver(doc, version) {
            // Package resources are bound to the original archive of each version.
            // Legacy historical documents must not resolve current attachments.
            const shown = version || doc || {};
            const bundleAssets = new Map((shown.bundle_assets || []).map(asset => [asset.path, asset]));
            const attachments = shown.attachments || [];
            const drafts = !version && kbState.editing ? kbState.draftImages : new Map();
            const names = new Map();
            for (const attachment of attachments) {
                const name = attachment.original_name;
                if (name) names.set(name, names.has(name) ? null : attachment);
            }
            return reference => {
                let name;
                try { name = decodeURIComponent(reference.replace(/^\.\//, '')); }
                catch (_) { return null; }
                if (!name || /[\\:\x00-\x1f\x7f?#]/.test(name)
                    || name.split('/').some(part => !part || part === '.' || part === '..')) return null;
                const draft = drafts.get(name);
                if (draft) return {image: draft.url};
                const asset = bundleAssets.get(name);
                if (asset && shown.original_attachment_id && doc?.doc_id) {
                    const href = kbOriginalUrl(doc.doc_id, shown.original_attachment_id)
                        + '?resource=' + encodeURIComponent(name)
                        + (asset.pdf && shown.version_id ? '&pdf_version=' + encodeURIComponent(shown.version_id) : '');
                    return {href, image: asset.image ? href + '&preview=true' : ''};
                }
                const attachment = names.get(name);
                if (!attachment?.attachment_id || !doc?.doc_id) return null;
                const href = kbOriginalUrl(doc.doc_id, attachment.attachment_id);
                return {href, image: /\.(?:png|jpe?g|gif|webp)$/i.test(name) ? href + '?preview=true' : ''};
            };
        }

        function kbHeadingSlug(text) {
            return text.trim().normalize('NFC').toLowerCase()
                .replace(/[^\p{L}\p{N}\p{M}\s_-]/gu, '').replace(/\s+/g, '-');
        }

        function kbNumberHeadings(headings, documentTitle) {
            // Presentation-only numbers: never rewrite imported text or citation paths.
            const normalize = value => String(value || '').normalize('NFKC').replace(/\s+/g, '');
            const title = normalize(documentTitle).replace(/\.(?:md|markdown|docx|pdf)$/i, '');
            let sections = headings;
            const hasDocumentTitle = title && headings[0]?.tagName === 'H1'
                && normalize(headings[0].textContent) === title;
            if (hasDocumentTitle) sections = headings.slice(1);
            const appendix = sections.findIndex(node => /^(?:附录|Appendix\b)/i.test(node.textContent.trim()));
            if (appendix >= 0) sections = sections.slice(0, appendix);
            const explicit = /^(?:\d+(?:[.．]\d+)*(?:\s|[.．、)）])|第[一二三四五六七八九十百零〇\d]+[章节篇部分]|[（(][一二三四五六七八九十\d]+[)）]|[一二三四五六七八九十]+[、.．])/;
            if (sections.length < 2 || sections.some(node => explicit.test(node.textContent.trim()))) return;
            const root = {level: 0, count: 0, path: ''};
            const stack = [root];
            // A guide with a separate title and H1 chapter labels numbers sections
            // within each chapter (e.g. 3.1), not the chapter label itself.
            const chapterGroups = hasDocumentTitle && sections.some(node => node.tagName === 'H1');
            for (const node of sections) {
                const level = Number(node.tagName[1]);
                if (chapterGroups && level === 1) {
                    stack.length = 1;
                    root.count = 0;
                    continue;
                }
                while (stack.at(-1).level >= level) stack.pop();
                const parent = stack.at(-1);
                const path = parent.path ? parent.path + '.' + ++parent.count : String(++parent.count);
                node.dataset.kbSectionNumber = path;
                stack.push({level, count: 0, path});
            }
        }

        function kbPdfBookmarkHeadings(preview, bookmarks) {
            if (!Array.isArray(bookmarks) || !bookmarks.length) return null;
            const normalize = text => String(text || '').normalize('NFKC')
                .replace(/^\s*\d+(?:[.．]\d+)*(?:[.．、]\s*|\s+)/u, '')
                .replace(/[\s\p{P}]+/gu, '').toLowerCase();
            const byPage = new Map();
            const markers = new Map();
            let page = 0;
            for (const node of preview.querySelectorAll('h1,h2,h3,h4,h5,h6,p')) {
                if (node.classList.contains('kb-pdf-page-marker')) {
                    page = Number(node.textContent.match(/\d+/)?.[0] || 0);
                    markers.set(page, node);
                    continue;
                }
                if (!byPage.has(page)) byPage.set(page, []);
                byPage.get(page).push(node);
            }
            const entries = [];
            const used = new Set();
            for (const mark of bookmarks) {
                const key = normalize(mark.title);
                if (!key) continue;
                const candidates = (byPage.get(mark.page) || []).filter(node =>
                    !used.has(node) && normalize(node.textContent) === key);
                const headingMatches = candidates.filter(node => /^H[1-6]$/.test(node.tagName));
                const matches = headingMatches.length ? headingMatches : candidates;
                const exact = matches.length === 1;
                const node = exact ? matches[0] : markers.get(mark.page);
                if (exact) used.add(node);
                // Do not fabricate a heading location. Unmatched author entries
                // can still navigate to their real physical page, if retained.
                entries.push({node, exact, page: mark.page, title: mark.title,
                    level: Math.min(32, Math.max(1, Number(mark.level) || 1))});
            }
            if (!entries.length) return null;
            const levels = new Map(entries.filter(entry => entry.exact)
                .map(entry => [entry.node, entry.level]));
            const headings = Array.from(preview.querySelectorAll('h1,h2,h3,h4,h5,h6,p'))
                .filter(node => levels.has(node));
            return {headings, levels, entries};
        }

        function kbRenderOutline(preview, readonly, documentTitle, bookmarks) {
            const outline = document.getElementById('kb-doc-outline');
            const allHeadings = readonly ? Array.from(preview.querySelectorAll('h1,h2,h3,h4,h5,h6'))
                .filter(node => !node.classList.contains('kb-pdf-page-marker')) : [];
            const author = readonly ? kbPdfBookmarkHeadings(preview, bookmarks) : null;
            const headings = author ? author.headings : allHeadings;
            const levelOf = node => author ? author.levels.get(node) : Number(node.tagName[1]);
            outline.replaceChildren(new Option('文档大纲', ''));
            const entries = author ? author.entries : headings.map(node => ({
                node, exact: true, level: levelOf(node), title: node.textContent.trim().replace(/\s+/g, ' ')
            }));
            outline.hidden = !entries.length;
            if (!author) kbNumberHeadings(headings, documentTitle);
            const base = entries.reduce((level, entry) => Math.min(level, entry.level), 32);
            const explicit = new Map();
            for (const node of preview.querySelectorAll('[data-markdown-anchor-target]')) {
                const key = node.dataset.markdownAnchorTarget.normalize('NFC').toLowerCase();
                if (key) explicit.set(key, explicit.has(key) ? null : node);
            }
            const options = document.createDocumentFragment();
            entries.forEach((entry, index) => {
                const indent = '　'.repeat(Math.max(0, entry.level - base));
                const title = author && entry.exact ? entry.node.textContent.trim().replace(/\s+/g, ' ') : entry.title;
                const number = author ? '' : entry.node.dataset.kbSectionNumber;
                const suffix = author && !entry.exact ? '（第 ' + entry.page + ' 页）' : '';
                const option = new Option(indent + (number ? number + '  ' : '') + title + suffix, String(index));
                option.disabled = !entry.node;
                options.append(option);
            });
            outline.append(options);
            // Explicit Markdown anchors must still work for local subsections
            // that the PDF author did not include in the bookmark tree.
            const localAnchors = new Map();
            const localCounts = new Map();
            for (const node of allHeadings) {
                const slug = kbHeadingSlug(node.textContent);
                if (!slug) continue;
                let occurrence = localCounts.get(slug) || 0;
                let key = occurrence ? slug + '-' + occurrence : slug;
                while (localAnchors.has(key)) key = slug + '-' + ++occurrence;
                localCounts.set(slug, occurrence + 1);
                localAnchors.set(key, node);
            }
            function navigate(index) {
                const target = entries[index]?.node;
                if (!target || !preview.contains(target)) return;
                kbScrollPreviewHeading(preview, target);
                outline.value = String(index);
            }
            outline.onchange = () => {
                if (outline.value !== '') navigate(Number(outline.value));
            };
            preview.onclick = event => {
                const link = event.target.closest?.('a[data-markdown-anchor]');
                if (!link || !preview.contains(link)) return;
                event.preventDefault();
                let anchor;
                try { anchor = decodeURIComponent(link.dataset.markdownAnchor).normalize('NFC').toLowerCase(); }
                catch (_) { return; }
                if (explicit.has(anchor)) {
                    const target = explicit.get(anchor);
                    if (target && preview.contains(target)) kbScrollPreviewHeading(preview, target);
                    else showToast('文档锚点重复，无法准确定位。', 'warning');
                } else if (localAnchors.has(anchor)) {
                    const target = localAnchors.get(anchor);
                    const index = entries.findIndex(entry => entry.exact && entry.node === target);
                    if (index >= 0) navigate(index);
                    else kbScrollPreviewHeading(preview, target);
                } else showToast('当前文档中未找到该章节。', 'warning');
            };
            // Read at most log2(N) heading rectangles per frame, even for long documents.
            let frame = 0;
            if (preview._kbOutlineFrame) cancelAnimationFrame(preview._kbOutlineFrame);
            preview._kbOutlineFrame = 0;
            preview.onscroll = () => {
                if (!headings.length || frame) return;
                frame = requestAnimationFrame(() => {
                    frame = 0;
                    preview._kbOutlineFrame = 0;
                    if (preview.hidden || !preview.contains(headings[0])) return;
                    const top = preview.getBoundingClientRect().top
                        + (parseFloat(getComputedStyle(preview).paddingTop) || 0) + 2;
                    let low = 0, high = headings.length;
                    while (low < high) {
                        const middle = (low + high) >>> 1;
                        if (headings[middle].getBoundingClientRect().top <= top) low = middle + 1;
                        else high = middle;
                    }
                    const active = low ? headings[low - 1] : null;
                    const index = active ? entries.findIndex(entry => entry.exact && entry.node === active) : -1;
                    const value = index >= 0 ? String(index) : '';
                    if (outline.value !== value) outline.value = value;
                });
                preview._kbOutlineFrame = frame;
            };
        }

        function kbScrollPreviewHeading(preview, heading) {
            const inset = parseFloat(getComputedStyle(preview).paddingTop) || 0;
            preview.scrollTop += heading.getBoundingClientRect().top - preview.getBoundingClientRect().top - inset;
        }

        function kbOriginalUrl(docId, attachmentId) {
            return '/api/knowledge/docs/' + encodeURIComponent(docId) + '/attachments/' + encodeURIComponent(attachmentId) + '/download';
        }

        function kbClearEditor() {
            kbState.docGeneration++;
            kbCancelPendingDocument();
            kbApplyDocumentMode(null);
            const title = document.getElementById('kb-doc-title');
            const tags = document.getElementById('kb-doc-tags');
            const content = document.getElementById('kb-doc-content');
            if (title) title.value = '';
            if (tags) tags.value = '';
            if (content) content.value = '';
            kbState.currentDocId = '';
            kbState.currentNodeId = '';
            kbState.dirty = false;
            kbSyncNavSelection();
            kbSetInfoStatus('选择或新建一篇文档。', false);
            document.querySelector('[data-kb-doc-info]')?.replaceChildren();
            const history = document.querySelector('[data-kb-doc-history]');
            if (history) {
                history.hidden = true;
                history.replaceChildren();
            }
        }

        function kbFindHeading(text, heading) {
            const normalize = value => value.trim().replace(/\s+/g, ' ');
            const target = normalize(heading);
            const stack = [];
            const paths = [];
            const titles = [];
            let fence = '';
            for (const line of text.matchAll(/^.*$/gm)) {
                const marker = /^[ \t]{0,3}(`{3,}|~{3,})(.*)$/.exec(line[0]);
                if (marker) {
                    if (!fence) {
                        fence = marker[1];
                    } else if (marker[1][0] === fence[0] && marker[1].length >= fence.length && !marker[2].trim()) {
                        fence = '';
                    }
                    continue;
                }
                if (fence) continue;
                const match = /^[ \t]{0,3}(#{1,6})[ \t]+(.+?)\s*$/.exec(line[0]);
                if (!match) continue;
                const level = match[1].length;
                const title = normalize(match[2]);
                while (stack.at(-1)?.level >= level) stack.pop();
                stack.push({level, title});
                const range = {start: line.index, end: line.index + line[0].length};
                if (stack.map(item => item.title).join(' / ') === target) paths.push(range);
                if (title === target) titles.push(range);
            }
            const matches = paths.length ? paths : titles;
            return matches.length === 1 ? matches[0] : null;
        }

        function kbScrollToHeading(editor, range) {
            // Measure the wrapped prefix with the same text layout as the editor.
            const style = getComputedStyle(editor);
            const measure = document.createElement('textarea');
            measure.wrap = editor.wrap;
            measure.setAttribute('aria-hidden', 'true');
            measure.tabIndex = -1;
            Object.assign(measure.style, {
                position: 'fixed', visibility: 'hidden', top: '0', left: '0',
                boxSizing: 'border-box', width: editor.clientWidth + 'px',
                height: '0', minHeight: '0', overflow: 'hidden', border: '0',
                padding: style.padding, font: style.font, letterSpacing: style.letterSpacing,
                whiteSpace: style.whiteSpace, overflowWrap: style.overflowWrap,
                wordBreak: style.wordBreak, tabSize: style.tabSize,
            });
            document.body.append(measure);
            const firstLine = measure.scrollHeight;
            measure.value = editor.value.slice(0, range.start);
            const top = measure.scrollHeight - firstLine;
            measure.remove();
            editor.focus({preventScroll: true});
            editor.setSelectionRange(range.start, range.end);
            editor.scrollTop = top;
        }

        // Read-only imports render the body into the preview; heading levels
        // keep their relative nesting there, so the same path rule applies.
        function kbFindPreviewHeading(preview, heading) {
            const normalize = value => value.trim().replace(/\s+/g, ' ');
            const target = normalize(heading);
            const stack = [];
            const paths = [];
            const titles = [];
            for (const element of preview.querySelectorAll('h1,h2,h3,h4,h5,h6')) {
                const level = Number(element.tagName[1]);
                const title = normalize(element.textContent);
                while (stack.at(-1)?.level >= level) stack.pop();
                stack.push({level, title});
                if (stack.map(item => item.title).join(' / ') === target) paths.push(element);
                if (title === target) titles.push(element);
            }
            const matches = paths.length ? paths : titles;
            return matches.length === 1 ? matches[0] : null;
        }

        function kbLocateHeading(heading) {
            const editor = document.getElementById('kb-doc-content');
            const preview = document.getElementById('kb-doc-preview');
            if (!editor.hidden && editor.clientWidth) {
                editor.scrollTop = 0;
                const range = kbFindHeading(editor.value, heading);
                if (range) kbScrollToHeading(editor, range);
                else showToast('无法在当前文档中准确定位引用章节。', 'warning');
                return;
            }
            const element = kbFindPreviewHeading(preview, heading);
            if (element) {
                kbScrollPreviewHeading(preview, element);
                const outline = document.getElementById('kb-doc-outline');
                const index = Array.from(preview.querySelectorAll('h1,h2,h3,h4,h5,h6')).indexOf(element);
                if (index >= 0) outline.value = String(index);
            } else {
                showToast('无法在当前文档中准确定位引用章节。', 'warning');
            }
        }

        function kbOpenDoc(docId, revision = '', heading = '', confirmed = false) {
            if (kbState.saving || kbState.treeBusy) return Promise.resolve();
            if (!confirmed && kbState.editing && kbState.dirty) {
                return kbConfirmDiscard().then(allow => allow ? kbOpenDoc(docId, revision, heading, true) : undefined);
            }
            const key = JSON.stringify([docId, revision, heading]);
            const previous = kbState.pendingDoc;
            if (previous?.key === key) return previous.promise;
            const generation = ++kbState.docGeneration;
            previous?.controller.abort();
            const pending = {docId, key, controller: new AbortController(), promise: null};
            kbState.pendingDoc = pending;
            kbSyncNavSelection();
            pending.promise = (async () => {
                try {
                    const url = '/api/knowledge/docs/' + encodeURIComponent(docId)
                        + (revision ? '?revision=' + encodeURIComponent(revision) : '');
                    const doc = await kbFetch(url, {signal: pending.controller.signal});
                    if (generation !== kbState.docGeneration) return;
                    kbState.currentDocId = doc.doc_id;
                    kbState.currentSpace = doc.space_id || kbState.currentSpace;
                    kbState.currentNodeId = doc.node_id;
                    kbState.currentParent = doc.parent_id || '';
                    kbApplyDocumentMode(doc, doc.cited_version || null);
                    kbState.dirty = false;
                    kbRenderInfo(kbState.currentDoc);
                    if (typeof heading === 'string' && heading.trim()) kbLocateHeading(heading);
                    // Selecting another document is not a directory mutation.
                    // Keep the existing sidebar and its scroll/search state intact.
                    if (kbState.treeSpace !== kbState.currentSpace) {
                        kbLoadTree().catch(error => showToast('目录加载失败: ' + error.message, 'error'));
                    }
                } catch (error) {
                    if (generation === kbState.docGeneration && !pending.controller.signal.aborted) throw error;
                } finally {
                    if (kbState.pendingDoc === pending) {
                        kbState.pendingDoc = null;
                        kbSyncNavSelection();
                    }
                }
            })();
            return pending.promise;
        }

        async function kbOpenCitedDocument(docId, revision = '', heading = '') {
            if (kbState.saving || !await kbConfirmDiscard()) return;
            await initNotesPage();
            document.querySelector('#page-notes [data-kb-view="personal"]')?.click();
            await kbOpenDoc(docId, revision, heading, true);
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
            const version = kbState.historyVersion;
            const shown = version || doc;
            kbSetInfoStatus(version ? '历史版本 · 正文只读' : doc.read_only
                ? (doc.original_sha256 ? '导入文档 · 正文只读' : '导入文档 · 正文只读 · 原件版本待核验')
                : '自建文档 · 阅读模式');
            kbUpdateDocumentFooter();
            const info = document.querySelector('[data-kb-doc-info]');
            const history = document.querySelector('[data-kb-doc-history]');
            if (history && !version) {
                history.hidden = true;
                history.replaceChildren();
            }
            if (!info) return;
            const links = version ? [] : (doc.links || []);
            const attachments = shown.attachments || [];
            info.innerHTML = `
                <div><b>更新：</b>${kbEsc(formatLocalTimestamp(version?.created_at || doc.updated_at))}</div>
                <div><b>来源：</b>${kbEsc(doc.source || 'manual')}</div>
                ${shown.source_file ? `<div><b>原始文件：</b>${kbEsc(shown.source_file)}</div>` : ''}
                ${shown.original_sha256 ? `<div><b>SHA-256：</b><code>${kbEsc(shown.original_sha256)}</code></div>` : ''}
                ${shown.summary ? `<div style="margin-top:6px;"><b>摘要：</b>${kbEsc(shown.summary)}</div>` : ''}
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
            if (kbState.saving || kbState.treeBusy || !await kbConfirmDiscard()) return;
            const result = await GmsDialogs.form('知识库名称', [{name: 'value', label: '知识库名称', required: true}]);
            const name = result?.value;
            if (!name || !name.trim()) return;
            const sp = await kbFetch('/api/knowledge/spaces', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({name:name.trim()})});
            kbState.currentSpace = sp.space_id;
            kbState.currentParent = '';
            kbClearEditor();
            await kbRefreshAll();
        }

        async function kbNewFolder() {
            if (!kbCanManageSpace() || kbState.treeBusy) return;
            const result = await GmsDialogs.form('目录名称', [{name: 'value', label: '目录名称', required: true}]);
            const title = result?.value;
            if (!title || !title.trim() || !kbCanManageSpace()) return;
            await kbFetch('/api/knowledge/folders', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({space_id:kbState.currentSpace, parent_id:kbState.currentParent, title:title.trim()})});
            await kbLoadTree();
        }

        async function kbNewDoc() {
            if (!kbCanManageSpace() || kbState.saving || kbState.treeBusy || !await kbConfirmDiscard()) return;
            const doc = await kbFetch('/api/knowledge/docs', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({space_id:kbState.currentSpace, parent_id:kbState.currentParent, title:'新文档', content_md:'# 新文档\n\n'})});
            await kbRefreshAll();
            await kbOpenDoc(doc.doc_id, '', '', true);
            if (kbState.currentDocId === doc.doc_id) kbStartEdit();
        }

        async function kbEditMetadata() {
            const doc = kbState.currentDoc;
            if (!doc?.read_only || !kbCanManageDocument(doc) || kbState.historyVersion) return;
            const result = await GmsDialogs.form('文档信息', [
                {name: 'title', label: '文档标题', value: doc.title || '', required: true},
                {name: 'tags', label: '标签（逗号分隔）', value: (doc.tags || []).join(', ')},
            ]);
            if (!result || kbState.currentDocId !== doc.doc_id) return;
            await kbFetch('/api/knowledge/docs/' + encodeURIComponent(doc.doc_id), {
                method: 'PUT', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({title: result.title, tags: result.tags || ''}),
            });
            showToast('文档信息已更新', 'success');
            if (kbState.currentDocId === doc.doc_id) await kbOpenDoc(doc.doc_id);
            await Promise.all([kbLoadTree(), kbLoadDocs()]);
        }

        async function kbSaveDoc() {
            if (!kbState.editing || kbState.saving || kbState.treeBusy || !kbCanManageDocument() || kbState.currentDoc?.read_only || kbState.historyVersion) return;
            const title = (document.getElementById('kb-doc-title') || {}).value || '';
            const tags = (document.getElementById('kb-doc-tags') || {}).value || '';
            const content = (document.getElementById('kb-doc-content') || {}).value || '';
            if (!content.trim()) { showToast('文档内容不能为空', 'warning'); return; }
            const docId = kbState.currentDocId || kbState.currentDoc?.doc_id;
            if (!docId) return;
            kbState.saving = true;
            const save = document.querySelector('#kb-editor [data-click="kbSaveDoc"]');
            setActionButtonBusy(save, true, '保存中');
            kbSyncNavSelection();
            const editor = document.getElementById('kb-doc-content');
            const fields = [editor, document.getElementById('kb-doc-title'), document.getElementById('kb-doc-tags')];
            fields.forEach(field => { field.readOnly = true; });
            try {
                const inline_images = await Promise.all(Array.from(kbState.draftImages.entries())
                    .filter(([name]) => content.includes(name))
                    .map(([name, item]) => kbImagePayload(name, item.file)));
                const doc = await kbFetch('/api/knowledge/docs/' + encodeURIComponent(docId), {
                    method: 'PUT', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({title, tags, content_md: content, raw_content: content,
                        ...(inline_images.length ? {inline_images} : {})})
                });
                kbState.renderedDocuments.delete(docId);
                const saved = {...kbState.currentDoc, title, content_md: content, raw_content: content,
                    tags: tags.split(',').map(value => value.trim()).filter(Boolean), ...doc,
                    current_revision: doc.current_revision || ''};
                kbState.currentDocId = docId;
                kbState.currentNodeId = saved.node_id || kbState.currentNodeId;
                kbState.dirty = false;
                kbApplyDocumentMode(saved);
                kbRenderInfo(kbState.currentDoc);
                showToast('已保存', 'success');
            } finally {
                kbState.saving = false;
                fields.forEach(field => { field.readOnly = !kbState.editing; });
                setActionButtonBusy(save, false);
                kbSyncNavSelection();
            }
            await Promise.all([kbLoadTree(), kbLoadDocs()]);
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
                    <button class="btn-xs" data-version-id="${kbEsc(version.version_id)}" data-click="kbViewVersion" data-r0="dataset.versionId">查看</button>
                    ${version.original_attachment_id ? `<a class="btn-xs" download href="${kbEsc(kbOriginalUrl(docId, version.original_attachment_id))}">原文</a>` : ''}
                    ${kbState.currentDoc?.read_only || !kbCanManageDocument() ? '' : `<button class="btn-xs" data-version-id="${kbEsc(version.version_id)}" data-click="kbRestoreVersion" data-r0="dataset.versionId">恢复</button>`}
                  </div>`).join('')
                : '<div>暂无历史版本</div>');
        }

        async function kbViewVersion(versionId) {
            const doc = kbState.currentDoc;
            if (!doc || !versionId || kbState.saving || !await kbConfirmDiscard()) return;
            const generation = ++kbState.docGeneration;
            kbCancelPendingDocument();
            const version = await kbFetch('/api/knowledge/docs/' + encodeURIComponent(doc.doc_id) + '/versions/' + encodeURIComponent(versionId));
            if (generation !== kbState.docGeneration || kbState.currentDocId !== doc.doc_id) return;
            kbApplyDocumentMode(doc, version);
            kbRenderInfo(doc);
            kbState.dirty = false;
        }

        async function kbReturnCurrent() {
            if (kbState.currentDocId) await kbOpenDoc(kbState.currentDocId);
        }

        async function kbRestoreVersion(versionId) {
            if (!kbState.currentDocId || !versionId || !kbCanManageDocument() || kbState.currentDoc?.read_only || kbState.saving || !await kbConfirmDiscard()) return;
            if (!await showConfirmDialog(
                '恢复历史版本',
                '恢复这个历史版本？\n当前内容也会保留为新版本。'
            )) return;
            const doc = await kbFetch('/api/knowledge/docs/' + encodeURIComponent(kbState.currentDocId) + '/versions/' + encodeURIComponent(versionId) + '/restore', {method:'POST'});
            kbState.dirty = false;
            await kbOpenDoc(doc.doc_id, '', '', true);
            await Promise.all([kbLoadTree(), kbLoadDocs()]);
            showToast('历史版本已恢复', 'success');
        }

        async function kbDeleteCurrent() {
            if (!kbState.currentNodeId || !kbCanManageDocument() || kbState.historyVersion) return;
            if (!await showConfirmDialog(
                '删除知识库文档',
                '确定删除当前文档？此操作不可恢复。'
            )) return;
            await kbFetch('/api/knowledge/nodes/' + encodeURIComponent(kbState.currentNodeId), {method:'DELETE'});
            kbState.renderedDocuments.delete(kbState.currentDocId);
            kbClearEditor();
            await kbRefreshAll();
        }

        function kbSearch() { kbLoadDocs(); }

        function kbSetUploadStatus(message = '', percent = null) {
            const status = document.getElementById('kb-upload-status');
            if (!status) return;
            ModalManager.setMinimizedTitle('kb-upload-modal', [message, percent === null ? '' : typeof percent === 'number' ? percent + '%' : percent].filter(Boolean).join(' · '));
            if (percent === null) {
                status.textContent = message;
                return;
            }
            let label = status.querySelector('.kb-upload-label');
            let value = status.querySelector('.kb-upload-percent');
            if (!label || !value) {
                label = document.createElement('span');
                label.className = 'kb-upload-label';
                value = document.createElement('span');
                value.className = 'kb-upload-percent';
                status.replaceChildren(label, value);
            }
            label.textContent = message;
            label.title = message;
            value.textContent = typeof percent === 'number' ? `${percent}%` : percent;
        }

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
                    kbSetUploadStatus('外部规范仅支持 PDF / HTML 文件。');
                    return;
                }
                void kbHandleFileSelect({files});
            });
            kbState.uploadDropBound = true;
        }

        function kbOpenVersionUpload() {
            const doc = kbState.currentDoc;
            if (!doc?.read_only || !kbCanManageDocument(doc) || kbState.historyVersion) return;
            kbOpenUpload(doc.source === 'authorized_policy_import' || (doc.tags || []).includes('external-policy-ai-approved'), doc.doc_id);
        }

        function kbOpenUpload(policy = false, versionDocId = '') {
            if (kbState.uploadBusy || ModalManager.isMinimized('kb-upload-modal')) { kbRestoreUpload(); return; }
            if (kbState.treeBusy) return;
            if (versionDocId ? !kbCanManageDocument() || kbState.currentDocId !== versionDocId
                : policy ? state.currentUser?.role !== 'admin' || !state.elevated : !kbCanManageSpace()) return;
            kbBindUploadDropZone();
            kbState.versionUploadId = typeof versionDocId === 'string' ? versionDocId : '';
            kbState.policyImport = policy === true;
            const input = document.getElementById('kb-upload-input');
            if (!input.dataset.defaultAccept) input.dataset.defaultAccept = input.accept || '*/*';
            input.accept = kbState.policyImport ? '.pdf,.html,.htm' : input.dataset.defaultAccept;
            input.multiple = !kbState.versionUploadId;
            document.querySelector('#kb-upload-modal .modal-title').textContent = kbState.versionUploadId ? '上传新版本' : '上传文件到知识库';
            document.querySelector('#kb-upload-modal .tech-intro').textContent = kbState.versionUploadId
                ? '上传新的原始文件，保留历史版本并更新知识索引。' : '将文件加入当前知识库目录，上传后解析为只读正文。';
            if (kbState.spaces.find(space => space.space_id === kbState.currentSpace)?.visibility === 'public') {
                document.querySelector('#kb-upload-modal .tech-intro').textContent += ' 当前为公共知识库，文件及历史版本将向所有登录用户开放，请确认有共享授权且不含私人凭据。';
            }
            input.value = '';
            kbSetUploadStatus();
            ModalManager.open('kb-upload-modal');
        }
        function kbMinimizeUpload() {
            const status = document.getElementById('kb-upload-status');
            const parts = [...status.children].map(node => node.textContent);
            ModalManager.minimize('kb-upload-modal', parts.join(' · ') || status.textContent || '等待选择文件');
        }
        function kbRestoreUpload() { ModalManager.restore('kb-upload-modal'); }
        function kbCloseUpload() {
            if (kbState.uploadBusy && ModalManager.isOpen('kb-upload-modal')) { kbMinimizeUpload(); return; }
            if (!kbState.uploadBusy) ModalManager.close('kb-upload-modal');
        }

        function kbUploadTransport(uploadId, onProgress) {
            return async (url, options) => {
                const xhr = new XMLHttpRequest();
                await window.gmsSendXhr(xhr, options.method, url, options.body, {
                    headers: {'X-GMS-Upload-ID': uploadId},
                    onUploadProgress: event => {
                        if (!event.lengthComputable || event.total <= 0) return;
                        const stagePercent = Math.floor(100 * event.loaded / event.total);
                        onProgress('uploading', Math.floor(20 * event.loaded / event.total), {stagePercent});
                        if (event.loaded >= event.total) onProgress('received', 20);
                    },
                });
                return {status: xhr.status, ok: xhr.status >= 200 && xhr.status < 300,
                    json: async () => JSON.parse(xhr.responseText)};
            };
        }

        async function kbUploadWithProgress(url, form, onProgress) {
            const uploadId = Array.from(crypto.getRandomValues(new Uint8Array(16)),
                byte => byte.toString(16).padStart(2, '0')).join('');
            let milestone = 0;
            let latest = {phase: 'uploading', percent: 0};
            const started = performance.now();
            const render = () => {
                const elapsed = Math.max(0, Math.floor((performance.now() - started) / 1000));
                onProgress(latest, elapsed);
            };
            const update = (phase, value, details = {}) => {
                if (Number.isFinite(value) && value >= milestone) {
                    milestone = Math.min(100, value);
                    latest = {...details, phase, percent: milestone};
                    render();
                }
            };
            update('uploading', 0);
            const polling = window.gmsStartPolling(async signal => {
                try {
                    const progress = await kbFetch('/api/knowledge/upload/progress/' + uploadId, {signal});
                    if (progress?.phase !== 'inactive') update(progress.phase, progress.percent, progress);
                } finally {
                    if (!signal.aborted) render();
                }
            }, {interval: 1000, immediate: true});
            try {
                const doc = await kbFetch(url, {method:'POST', body:form}, false, kbUploadTransport(uploadId, update));
                update('complete', 100);
                return doc;
            } finally {
                polling.stop();
            }
        }

        async function kbHandleFileSelect(input) {
            const files = Array.from(input.files || []);
            if (!files.length || kbState.uploadBusy || kbState.treeBusy) return;
            const target = kbState.versionUploadId;
            if (target ? !kbCanManageDocument() || kbState.currentDocId !== target
                : kbState.policyImport ? state.currentUser?.role !== 'admin' || !state.elevated : !kbCanManageSpace()) {
                kbSetUploadStatus('当前知识库只读，无法上传文件。');
                return;
            }
            if (target && files.length !== 1) { kbSetUploadStatus('更新版本时仅可上传一个文件。'); return; }
            const space = kbState.policyImport ? 'gms' : kbState.currentSpace;
            const parent = kbState.policyImport ? '' : kbState.currentParent;
            const generation = kbState.docGeneration;
            kbState.uploadBusy = true;
            const closeChip = document.querySelector('#kb-upload-minimized [data-click="kbCloseUpload"]');
            if (closeChip) closeChip.disabled = true;
            let lastDocId = '';
            let duplicates = 0, historical = 0;
            try {
                for (let i = 0; i < files.length; i++) {

                    const form = new FormData();
                    form.append('file', files[i]);
                    form.append('space_id', space);
                    form.append('parent_id', parent);
                    if (kbState.policyImport) form.append('tags', 'external-policy-ai-approved');
                    const url = target ? '/api/knowledge/docs/' + encodeURIComponent(target) + '/versions/upload' : '/api/knowledge/upload';
                    const labels = {uploading: '上传中', received: '等待解析', parsing: '准备解析',
                        preflight: '检查 PDF', waiting_decoder: '等待解析资源', converting: 'Docling / OCR 解析',
                        reconciling: '校对原文', exporting: '导出图文', ocr_retry: '补充 OCR',
                        serializing: '整理解析产物', extracting: '提取文档正文',
                        saving: '保存及索引', finalizing: '正在完成', complete: '已完成'};
                    const doc = await kbUploadWithProgress(url, form, (progress, elapsed) => {
                        const {phase, percent, completed, total} = progress;
                        const measured = Number.isInteger(completed) && Number.isInteger(total)
                            && total > 0 && completed >= 0 && completed <= total;
                        const pages = measured ? (phase === 'ocr_retry'
                            ? ` · 第 ${completed + 1}/${total} 页` : ` · ${completed}/${total} 页`)
                            : Number.isInteger(total) && total > 0 ? ` · 共 ${total} 页` : '';
                        const time = `${Math.floor(elapsed / 60)}:${String(elapsed % 60).padStart(2, '0')}`;
                        const value = phase === 'uploading' ? (progress.stagePercent ?? 0) + '%'
                            : phase === 'complete' ? '100%'
                            : measured && phase !== 'ocr_retry' ? '阶段 ' + Math.floor(completed * 100 / total) + '%' : '耗时 ' + time;
                        kbSetUploadStatus(`${labels[phase] || '处理中'}${pages} · ${i + 1}/${files.length}: ${files[i].name}`, value);
                    });
                    lastDocId = doc.doc_id;
                    if (doc.import_status === 'duplicate') duplicates++;
                    if (doc.import_status === 'existing_version') historical++;
                }
                const background = !ModalManager.isOpen('kb-upload-modal');
                ModalManager.close('kb-upload-modal');
                if (background && !duplicates && !historical) showToast('知识库上传已完成', 'success');
                if (!target && (duplicates || historical)) {
                    showToast(`新增 ${files.length - duplicates - historical} 份，已存在 ${duplicates} 份，历史版本 ${historical} 份，未重复导入`, 'info');
                }
                await kbRefreshAll();
                if (!background && lastDocId && generation === kbState.docGeneration) await kbOpenDoc(lastDocId);
            } catch (e) {
                if (!window.GmsDocumentAbort.signal.aborted) {
                    kbSetUploadStatus(e.message || '上传失败');
                    if (!ModalManager.isOpen('kb-upload-modal')) showToast(e.message || '上传失败', 'error');
                }
            } finally {
                kbState.uploadBusy = false;
                if (closeChip) closeChip.disabled = false;
            }
        }

        Object.assign(window, {initNotesPage, kbStartEdit, kbCancelEdit, kbToggleDraftPreview, kbCopyMarkdown, kbDownloadMarkdown, kbOpenCitedDocument, kbNewSpace, kbDeleteSpace, kbSelectSpace, kbSelectFolder, kbNewFolder, kbNewDoc, kbOpenDoc, kbSaveDoc, kbEditMetadata, kbShowHistory, kbViewVersion, kbReturnCurrent, kbRestoreVersion, kbOpenVersionUpload, kbDeleteCurrent, kbSearch, kbOpenUpload, kbMinimizeUpload, kbRestoreUpload, kbCloseUpload, kbHandleFileSelect, kbOpenKnowledgeLink});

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
