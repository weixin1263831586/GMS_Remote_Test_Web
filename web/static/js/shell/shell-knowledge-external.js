// Knowledge workspace external sources and view-tab controller; bundled via data-shell-runtime.
        function kbInitExternalSources() {
            const page = document.getElementById('page-notes');
            const panel = page?.querySelector('[data-kb-external]');
            const personal = page?.querySelector('.kb-layout');
            const wiki = page?.querySelector('[data-kb-wiki]');
            if (!panel || !personal || !wiki) return;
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
            let readonlyBar = null;

            function isPublicSpaceSelected() {
                return typeof kbState !== 'undefined' && kbState?.currentSpace === 'public_knowledge';
            }
            function appendQueryParam(endpoint, key, value) {
                const sep = endpoint.includes('?') ? '&' : '?';
                return endpoint + sep + encodeURIComponent(key) + '=' + encodeURIComponent(value);
            }
            function updateExternalToolbar(canManage) {
                const nameInput = controls.namedItem('name');
                const urlInput = controls.namedItem('url');
                if (nameInput) nameInput.hidden = !canManage;
                if (urlInput) urlInput.hidden = !canManage;
                submitButton.hidden = !canManage;
                if (!canManage) resetButton.hidden = true;
                if (canManage) {
                    if (readonlyBar) readonlyBar.hidden = true;
                    return;
                }
                if (!readonlyBar) {
                    readonlyBar = document.createElement('span');
                    readonlyBar.className = 'ui-meta pane-grow';
                    readonlyBar.dataset.kbExternalReadonly = 'true';
                    readonlyBar.textContent = '外部知识源为全局共享只读，仅管理员可管理';
                    const elevate = button('管理员提权', () => run(async () => {}, refreshButton, '验证中', panel, {requireManage: true, forceElevate: true}));
                    elevate.className = 'btn-xs ui-workspace-control';
                    elevate.style.marginLeft = 'var(--ui-spacing-sm)';
                    readonlyBar.append(elevate);
                    form.insertBefore(readonlyBar, refreshButton);
                }
                readonlyBar.hidden = false;
            }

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
            function button(label, action, danger = false) {
                const b = document.createElement('button');
                b.type = 'button';
                b.className = danger ? 'btn-xs btn-danger' : 'btn-xs';
                b.textContent = label;
                if (label === '同步') b.dataset.busySize = 'short';
                if (label === '语义索引' || label === '打开网址') b.dataset.busySize = 'plain';
                if (label === 'GMS 更新中心') b.dataset.busySize = 'long';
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
                const publicSpace = isPublicSpaceSelected();
                const approved = publicSpace ? false : await showConfirmDialog('文档理解范围',
                    '是否处理本人已授权导入的规范？取消则处理本人普通文档。');
                let endpoint = '/api/knowledge/semantic-index?kind=understanding&approved_only=' + (approved ? 'true' : 'false');
                if (publicSpace) endpoint = appendQueryParam(endpoint, 'space_id', 'public_knowledge');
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
            async function semanticIndex(endpoint, trigger, workspace = panel) {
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
                        if (!trigger.isConnected || workspace.hidden) break;
                        const result = await kbFetch(appendQueryParam(endpoint, 'batch_size', '128'), {method: 'POST'});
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
                }, trigger, '索引中', workspace);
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
            async function load({signal, promptElevation = false} = {}) {
                const options = {cache: 'no-store', signal, promptElevation};
                const data = await kbFetch(api, options);
                const canManage = data.can_manage !== undefined
                    ? Boolean(data.can_manage)
                    : (!state.authRequired || Boolean(state.elevated) || state.currentUser?.role === 'admin');
                updateExternalToolbar(canManage);
                const [partnerIndex, partnerScan] = await Promise.all([
                    kbFetch(partnerApi + '/requirements/coverage', {cache: 'no-store', signal, promptElevation: false}).catch(() => null),
                    kbFetch(partnerApi + '/scan/status', {cache: 'no-store', signal, promptElevation: false}).catch(() => null)
                ]);
                window.GmsApi.requireActiveRequest(signal);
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
                    if (title === '索引条目') th.className = 'ui-col-num';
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
                    row.cells[3].className = 'ui-col-num';
                    const actions = document.createElement('div');
                    actions.className = 'kb-source-actions ui-table-actions';
                    row.insertCell().append(actions);
                    if (canManage) {
                        actions.append(button('编辑', () => edit(source)),
                            button('同步', event => run(async () => {
                                const result = await kbFetch(api + '/' + encodeURIComponent(source.id) + '/sync', {method: 'POST'});
                                showToast(result.status === 'in_progress' ? '知识源正在同步' : '知识源同步完成', 'info');
                            }, event.currentTarget, '同步中')),
                            button(source.enabled ? '禁用' : '启用', () => run(() => sourceRequest(source, !source.enabled)), source.enabled),
                            button('删除', async () => {
                                if (await window.showConfirmDialog('删除外部知识源', '删除此知识源及其索引和历史修订？')) {
                                    run(async () => {
                                        await kbFetch(api + '/' + encodeURIComponent(source.id), {method: 'DELETE'});
                                        if (editing?.id === source.id) reset();
                                    });
                                }
                            }, true));
                        if (source.enabled && source.revision) {
                            actions.append(button('语义索引', event => {
                                semanticIndex(api + '/' + encodeURIComponent(source.id) + '/semantic-index',
                                    event.currentTarget).catch(error => showToast(error.message, 'warning'));
                            }));
                        }
                    }
                    const open = openUrlButton(source.url);
                    if (open) actions.append(open);
                }
                const partner = body.insertRow();
                partner.dataset.kbSource = 'gms_requirements';
                const scanStatus = partnerScan?.status;
                const {scan, source: sourceProgress, locked: partnerLocked, scanning,
                    label: progressText, title: progressTitle} = partnerScanState(scanStatus);
                const coverage = partnerIndex?.coverage;
                const panelCoverage = partnerIndex?.selector_coverage;
                const latest = partnerIndex?.latest_scan;
                const indexed = partnerIndex?.index_consistent === true;
                partnerNeedsPoll = Boolean(partnerLocked) || (partnerIndex !== null && !scanStatus);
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
                partner.cells[3].className = 'ui-col-num';
                partner.cells[3].title = indexed
                    ? `条款候选：${coverage.clause_candidates}；章节：${coverage.sections ?? 0}；表格行：${coverage.table_rows ?? 0}`
                    : count;
                partner.cells[4].title = (scanning ? progressTitle : status)
                    + (partnerIndex?.indexed_at ? '；索引时间：' + partnerIndex.indexed_at : '');
                const actions = document.createElement('div');
                actions.className = 'kb-source-actions ui-table-actions';
                partner.insertCell().append(actions);
                if (canManage) {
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
                    actions.append(sync);
                }
                actions.append(button('GMS 更新中心', () => window.open('/gms-update-center', '_blank', 'noopener,noreferrer')),
                    openUrlButton(partnerUrl));
                list.replaceChildren(table);
                schedulePartnerPoll();
            }
            function schedulePartnerPoll() {
                partnerPoll?.();
                partnerPoll = null;
                const viewScope = window.GmsPageLifecycle.viewScopeFor('notes', 'external');
                if (!partnerNeedsPoll || viewScope.disposed || panel.hidden) return;
                partnerPoll = viewScope.timeout(async () => {
                    partnerPoll = null;
                    if (!panel.hidden && !viewScope.disposed && page.getClientRects().length && !busy) {
                        busy = true;
                        const signal = AbortSignal.any([
                            viewScope.signal, AbortSignal.timeout(10000)
                        ]);
                        try {
                            const response = await kbFetch(partnerApi + '/scan/status',
                                {cache: 'no-store', signal, promptElevation: false});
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
                                await load({signal, promptElevation: false});
                            }
                        } catch (error) {
                            if (error.status === 401 || error.status === 403) partnerNeedsPoll = false;
                            const cell = list.querySelector('[data-kb-source="gms_requirements"]')?.cells[4];
                            if (cell && !isApiRequestCancelled(error, signal)) {
                                cell.title = cell.textContent + (partnerNeedsPoll ? '；状态获取失败，正在重试' : '；请重新授权后刷新');
                            }
                        } finally { busy = false; }
                    }
                    schedulePartnerPoll();
                }, 3000);
            }
            function navigateToDesktopForPartnerLogin(message) {
                showToast(message, 'warning');
                if (typeof switchPage === 'function') {
                    switchPage('desktop', null);
                }
            }
            async function run(action, trigger = refreshButton, label = '刷新中', workspace = panel, {requireManage = true, forceElevate = false} = {}) {
                const webSources = workspace === panel;
                if (workspace.getAttribute('aria-busy') === 'true' || (webSources && busy)) return;
                setActionButtonBusy(trigger, true, label);
                if (webSources) {
                    busy = true;
                    refreshButton.disabled = true;
                    submitButton.disabled = true;
                }
                workspace.setAttribute('aria-busy', 'true');
                const signal = window.GmsPageLifecycle.signalFor('notes');
                try {
                    window.GmsApi.requireActiveRequest(signal);
                    await action();
                    if (webSources) await load({signal, promptElevation: false});
                } catch (error) {
                    if (!isApiRequestCancelled(error, signal) && !error?.elevationDeclined) {
                        if (error?.details?.partner_auth_required === true) {
                            navigateToDesktopForPartnerLogin(error.message);
                        } else {
                            showToast(error.message, 'warning');
                        }
                    }
                } finally {
                    setActionButtonBusy(trigger, false);
                    if (webSources) {
                        busy = false;
                        refreshButton.disabled = false;
                        submitButton.disabled = false;
                        submitButton.textContent = editing ? '保存' : '添加';
                    }
                    workspace.setAttribute('aria-busy', 'false');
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
                        reset();
                        showToast('GMS Requirements 已配置，请使用列表中的「同步」更新授权网页索引。', 'info');
                        return;
                    }
                    if (!editing && parsed.hostname === 'github.com'
                            && /^\/gracker\/android-internals-wiki(?:\.git)?(?:\/|$)/i.test(parsed.pathname)) {
                        reset();
                        switchView('wiki');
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
                    if (result.sync?.error_code === 'partner_auth_required') {
                        const loginHint = result.sync.browser_opened
                            ? '知识源已添加，已在主机桌面打开 Firefox 登录页，正在跳转主机桌面，请登录后重试同步'
                            : '知识源已添加，Partner 登录态失效，正在跳转主机桌面，请在 Firefox 登录后重试同步';
                        navigateToDesktopForPartnerLogin(loginHint);
                    } else if (result.sync?.status === 'error') {
                        showToast('知识源已添加，首次同步失败，可重试同步', 'warning');
                    } else if (result.sync?.status === 'in_progress') {
                        showToast('知识源正在同步', 'info');
                    } else {
                        showToast(result.sync?.status === 'ready' ? '知识源已同步入库' : '知识源已保存', 'success');
                    }
                }, submitButton, editing ? '保存中' : '添加中');
            });
            resetButton.addEventListener('click', reset);
            refreshButton.addEventListener('click', () => run(async () => {}, refreshButton, '刷新中', panel, {requireManage: false}));
            personal.querySelector('[data-kb-build-semantic]').addEventListener('click', event => {
                const endpoint = isPublicSpaceSelected()
                    ? '/api/knowledge/semantic-index?space_id=public_knowledge'
                    : '/api/knowledge/semantic-index';
                semanticIndex(endpoint, event.currentTarget, personal)
                    .catch(error => showToast(error.message, 'warning'));
            });
            wiki.querySelector('[data-kb-build-semantic]').addEventListener('click', event => {
                semanticIndex('/api/knowledge/external/wiki-semantic-index', event.currentTarget, wiki)
                    .catch(error => showToast(error.message, 'warning'));
            });
            personal.querySelector('[data-kb-understanding]').addEventListener('click', event => {
                documentUnderstanding(event.currentTarget).catch(error => showToast(error.message, 'warning'));
            });
            personal.querySelector('[data-kb-policy-import]').addEventListener('click', openPolicyImport);
            const tabs = [...page.querySelectorAll('[data-kb-view]')];
            function switchView(view) {
                const selected = ['external', 'wiki'].includes(view) ? view : 'personal';
                window.GmsPageLifecycle?.activateView('notes', selected);
                const external = selected === 'external';
                panel.hidden = !external;
                personal.hidden = selected !== 'personal';
                wiki.hidden = selected !== 'wiki';
                window.GmsPageRefresh.tabs.commitMarkup(document.getElementById('knowledge-view-tabs'), selected);
                try { window.GmsPageRefresh.tabs.write('gms_knowledge_view', selected); } catch (_error) {}
                if (external) run(async () => {}, refreshButton, '刷新中', panel, {requireManage: false});
            }
            for (const tab of tabs) {
                tab.addEventListener('click', () => switchView(tab.dataset.kbView));
            }
            let saved = 'personal';
            try { saved = window.GmsPageRefresh.tabs.read('gms_knowledge_view', 'personal'); } catch (_error) {}
            switchView(saved);
        }
