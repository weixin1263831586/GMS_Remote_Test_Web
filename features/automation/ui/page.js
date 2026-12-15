let atsBackgroundPane = 'runs';
let atsInitialFlight = null;
let atsDialogFocus = null;
let atsWizardStep = 1;
let atsReturnToPlanEditor = false;
const ATS_DIALOGS = ['create', 'events', 'plan-editor', 'plan-import', 'plan-history'];

function workflowTabGroupPrimary(pane) {
    if (pane === 'plans' || pane === 'ops') return pane;
    return pane === 'create' ? atsBackgroundPane : 'runs';
}

function setAtsDialog(id) {
    const open = Boolean(id);
    if (open && !document.querySelector('.ats-shell').inert) atsDialogFocus = document.activeElement;
    ModalLifecycle.selectExclusive(
        ATS_DIALOGS.map(key => qs('workflow-pane-' + key)),
        open ? qs('workflow-pane-' + id) : null
    );
    document.querySelector('.ats-shell').inert = open;
    syncAutomationOverlayState();
    if (open) qs('workflow-pane-' + id).querySelector('.modal-close')?.focus({preventScroll:true});
    else if (atsDialogFocus?.isConnected) { atsDialogFocus.focus({preventScroll:true}); atsDialogFocus = null; }
}

function closeAtsDialog() {
    if (qs('automation-create-run')?.dataset.busy === 'true') return;
    atsReads.cancel('retry-reports');
    if (qs('workflow-pane-create').classList.contains('show') && atsReturnToPlanEditor) {
        atsReturnToPlanEditor = false;
        switchWorkflowPane('plans');
        openPlanEditor();
    } else if (qs('workflow-pane-plan-editor').classList.contains('show')) closePlanEditor();
    else if (['plan-import','plan-history'].some(key => qs('workflow-pane-' + key).classList.contains('show'))) setAtsDialog('');
    else switchWorkflowPane(atsBackgroundPane);
}

function renderTaskReview() {
    const kind = qs('automation-flash-mode');
    const selected = [...qs('automation-device-list').querySelectorAll('input:checked')].map(el => el.value);
    const plan = collectTestPlan();
    const optionText = id => qs(id).selectedOptions[0]?.textContent || '';
    const flow = [
        ...(kind.value === 'build' ? ['编译 SDK', '获取固件'] : kind.value === 'firmware' ? ['获取固件'] : []),
        '选择并锁定设备',
        ...(kind.value !== 'skip' ? ['烧写固件'] : []),
        ...(plan.aoa?.mode === 'user_build_recovery' ? ['AOA 恢复'] : []),
        ...(kind.value !== 'skip' || plan.retry_fingerprint ? ['验证设备版本'] : []),
        ...(plan.wifi?.ssid ? ['Wi-Fi 验证'] : []),
        ...(plan.test_mode === 'skip' ? [] : [plan.retry_dir ? '历史报告 Retry' : 'GMS 测试', '归档报告']),
    ];
    qs('task-review-flow').textContent = '执行流程：' + flow.join(' → ');
    const groups = [
        ['运行配置', [
            ['任务类型', optionText('automation-flash-mode')],
            ['运行模板', optionText('automation-profile') || '手动配置'],
        ]],
        ['固件与构建', kind.value === 'build' ? [
            ['编译服务器', optionText('build-server')],
            ['编译模板', optionText('build-template')],
            ['源码目录', qs('build-workspace').value],
            ['Lunch Target', qs('build-lunch-target').value],
            ['编译命令', plan.build?.parameters?.build_command],
            ['SDK 来源', plan.build?.sdk_source_id || '不绑定'],
            ...(plan.build?.sdk_revision ? [['SDK Revision', plan.build.sdk_revision]] : []),
            ...(plan.build?.gerrit_patch ? [['Gerrit 补丁', `Change ${plan.build.gerrit_patch.change_id} / Patchset ${plan.build.gerrit_patch.patchset}（服务端解析校验）`]] : []),
        ] : kind.value === 'firmware' ? [
            ['固件来源', qs('automation-artifact').value],
        ] : [['固件操作', '不编译、不烧写']]],
        ['设备与恢复', [
            ['测试主机', optionText('automation-worker')],
            ['目标设备', selected.join('、') || '按模板规则自动选择空闲设备'],
            ['AOA 恢复', plan.aoa?.mode === 'user_build_recovery' ? (optionText('automation-aoa-profile') || '任务模板') : '不执行'],
            ...(plan.aoa?.mode === 'user_build_recovery' ? [
                ['ADB 等待', plan.aoa.wait_adb_seconds ? plan.aoa.wait_adb_seconds + ' 秒' : '沿用配置'],
                ['回放时机', plan.aoa.run_when_adb_online ? '烧写后必须回放' : '仅在 ADB 不可用时恢复'],
            ] : []),
            ['Wi-Fi 验证', plan.wifi?.ssid || '不连接指定网络'],
        ]],
        ['测试与 Retry', [
            ['测试方式', plan.test_mode === 'skip' ? '跳过测试（仅固件准备）' : plan.retry_dir ? '历史报告 Retry' : '正常测试'],
            ...(plan.test_mode === 'skip' ? [] : [
                ['测试类型', plan.test_type],
                ['测试套件', plan.test_suite || optionText('automation-test-suite') || '自动匹配'],
                ...(plan.retry_dir ? [
                    ['历史报告目录', plan.retry_dir],
                    ['Retry 主机', plan.worker_id || optionText('automation-worker')],
                ] : [['测试范围', plan.test_module || '按测试配置执行']]),
                ['失败用例自动 Retry', plan.retry_policy.max_retries ? plan.retry_policy.max_retries + ' 次 / 间隔 ' + plan.retry_policy.delay_seconds + ' 秒（仅归档失败用例，不重复构建或烧写）' : '关闭'],
            ]),
        ]],
    ];
    qs('task-review').replaceChildren(...groups.map(([heading, fields]) => {
        const card = document.createElement('section');
        card.className = 'ui-panel-frame ats-wizard-group';
        const title = document.createElement('div');
        title.className = 'ui-panel-heading';
        const strong = document.createElement('strong');
        strong.textContent = heading;
        title.append(strong);
        const list = document.createElement('dl');
        list.className = 'ats-wizard-group-body task-review-fields';
        for (const [label, value] of fields) {
            const row = document.createElement('div');
            const term = document.createElement('dt');
            term.textContent = label;
            const detail = document.createElement('dd');
            detail.textContent = value || '—';
            row.append(term, detail);
            list.append(row);
        }
        card.append(title, list);
        return card;
    }));
}

function setTaskWizardStep(step) {
    const target = Math.max(1, Math.min(4, Number(step) || 1));
    if (target === 4) {
        try {
            if (qs('automation-flash-mode').value === 'firmware' && !qs('automation-artifact').value.trim()) throw new Error('请填写已有固件路径或 URL');
            renderTaskReview();
        } catch (error) { toast(error.message); return; }
    }
    if (target !== 3) atsReads.cancel('retry-reports');
    atsWizardStep = target;
    if (target === 3) syncRetryReportFields();
    qs('workflow-pane-create').querySelector('.task-wizard').dataset.wizardStep = String(target);
    qs('workflow-pane-create').querySelectorAll('.task-wizard-steps button').forEach((btn, i) => {
        btn.classList.toggle('active', i + 1 === target);
        btn.setAttribute('aria-current', i + 1 === target ? 'step' : 'false');
        btn.disabled = i + 1 > target + 1;
    });
    qs('task-wizard-back').disabled = target === 1;
    qs('task-wizard-next').hidden = target === 4;
    qs('workflow-pane-create').querySelectorAll('[data-task-final]').forEach(button => {
        button.hidden = target !== 4 || (atsReturnToPlanEditor && button.id === 'automation-create-run');
    });
    const launchDescription = qs('workflow-pane-create').querySelector('.launch-panel .panel-description');
    launchDescription.textContent = atsReturnToPlanEditor ? '仅添加配置；计划执行前重新检查资源' : '预检通过后才创建任务';
    const addStep = qs('automation-add-plan-step');
    addStep.textContent = atsReturnToPlanEditor ? '添加到计划' : '加入定时计划';
    addStep.classList.toggle('primary', atsReturnToPlanEditor);
    qs('workflow-pane-create').querySelector('.modal-body').scrollTop = 0;
}

function moveTaskWizardStep(delta) { setTaskWizardStep(atsWizardStep + Number(delta)); }

function newTestPlan() {
    if (atsPlanDraft.length || atsEditingPlan) { openPlanEditor(); return; }
    clearTestPlanDraft();
    openPlanEditor();
    qs('test-plan-name').focus();
}

function openPlanEditor(batch = false) {
    qs('workflow-pane-plan-editor-title').textContent = batch ? '批量设置调度' : (atsEditingPlan ? '编辑定时计划' : '新建定时计划');
    qs('workflow-pane-plan-editor').querySelectorAll('[data-plan-single]').forEach(el => { el.hidden = batch; });
    qs('plan-apply-bulk').hidden = !batch;
    syncTestPlanSchedule();
    setAtsDialog('plan-editor');
}
function closePlanEditor() { atsReturnToPlanEditor = false; setAtsDialog(''); }
function openPlanImport() { document.querySelector('.ats-more-menu').open = false; setAtsDialog('plan-import'); }
function openPlanBatchEditor() {
    if (!selectedPlanIds.size) return;
    if (atsPlanDraft.length || atsEditingPlan) { toast('请先保存或清空当前计划草稿'); return; }
    document.querySelector('.ats-more-menu').open = false;
    openPlanEditor(true);
}

function switchWorkflowPane(pane, {persist = true, load = true} = {}) {
    const previous = activeWorkflowPane;
    const target = pane === 'overview' ? 'runs' : (AUTOMATION_WORKFLOW_PANES.has(pane) ? pane : 'runs');
    if (target === 'create' && (previous !== 'create' || !qs('workflow-pane-create').classList.contains('show'))) {
        atsReturnToPlanEditor = qs('workflow-pane-plan-editor').classList.contains('show');
        qs('workflow-pane-create-title').textContent = atsReturnToPlanEditor ? '配置计划步骤' : '新建自动化任务';
        qs('workflow-pane-create').querySelector('.profile-dryrun').open = false;
        atsBackgroundPane = ['plans', 'ops'].includes(previous) ? previous : 'runs';
        qs('automation-flash-mode').value = 'skip';
        handleFlashModeChange();
        setTaskWizardStep(1);
    } else if (target !== 'create') {
        atsReturnToPlanEditor = false;
        atsBackgroundPane = ['plans', 'ops'].includes(target) ? target : 'runs';
    }
    if (target !== previous) {
        // Initial dependency prefetch is document-owned, not pane-owned.
        if (atsInitialFlight) {
            for (const key of ['events', 'trace', 'build-log']) atsReads.cancel(key);
        } else atsReads.cancelAll();
    }
    activeWorkflowPane = target;
    const base = target === 'create' ? atsBackgroundPane : target === 'events' ? 'runs' : target;
    window.GmsEmbeddedWorkspace?.activateView?.(base);
    for (const key of ['runs', 'plans', 'build', 'ops']) {
        const el = qs('workflow-pane-' + key);
        el.classList.toggle('active', key === base);
        el.setAttribute('aria-hidden', String(key !== base));
    }
    setAtsDialog(['create','events'].includes(target) ? target : '');
    const planning = workflowTabGroupPrimary(target) === 'plans';
    document.querySelector('.ats-actions [data-workflow="create"]').hidden = planning;
    qs('ats-new-plan').hidden = !planning;
    qs('ats-plan-menu').hidden = !planning;
    document.querySelector('.ats-more-menu').open = false;
    document.querySelectorAll('.workflow-tab').forEach(tab => {
        const active = tab.dataset.workflow === workflowTabGroupPrimary(target);
        tab.classList.toggle('active', active);
        tab.setAttribute('aria-selected', String(active));
        tab.tabIndex = active ? 0 : -1;
    });
    if (persist) {
        try { window.GmsPageRefresh.tabs.write(AUTOMATION_WORKFLOW_STORAGE_KEY, target); } catch (_) {}
        const url = new URL(location.href);
        url.searchParams.set('tab', target);
        history.replaceState({}, '', url.toString());
    }
    if (target === 'create') loadAoaProfiles().catch(err => toast(err.message));
    if (!load || atsInitialFlight) return;
    if (base === 'runs') { loadDashboard().catch(err => toast(err.message)); loadRuns().catch(err => toast(err.message)); }
    if (target === 'build') loadBuildJobs().catch(err => toast(err.message));
    if (target === 'plans') loadTestPlans().catch(err => toast(err.message));
    if (target === 'ops') Promise.all([loadOpsStatus(), loadOpsEvents()]).catch(err => toast(err.message));
}

// Automation page entry chunk; loaded by page.html in dependency order.
window.GmsResources.listen(document, 'keydown', event => {
    const drawer = qs('ats-trace-drawer');
    if (event.defaultPrevented || !drawer?.classList.contains('open') || document.querySelector('.password-backdrop, dialog[open]')) return;
    if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        closeTrace();
    } else {
        ModalLifecycle.trapFocus(event, drawer, 'button, input, select, textarea, summary, a[href]');
    }
});

window.GmsResources.listen(document, 'keydown', event => {
    const dialog = ATS_DIALOGS.map(key => qs('workflow-pane-' + key)).find(el => el.classList.contains('show'));
    if (event.defaultPrevented || !dialog || document.querySelector('.password-backdrop, dialog[open], #ats-trace-drawer.open')) return;
    if (event.key === 'Escape') { event.preventDefault(); closeAtsDialog(); }
    ModalLifecycle.trapFocus(event, dialog, 'button, input, select, textarea, summary, a[href]');
});

// 滚轮落在 tab 栏时转发给激活 workflow 面板的滚动容器：
// 页面本体 overflow:hidden，“页面滚动”由面板内层承载，与
// Gerrit/Redmine 的滚动语义保持一致；tab 栏自身永远不动。
window.GmsResources.listen(document.querySelector('.workflow-tabs'), 'wheel', event => {
    if (Math.abs(event.deltaY) <= Math.abs(event.deltaX)) return;
    const pane = document.querySelector('.workflow-pane.active');
    if (!pane) return;
    const delta = event.deltaMode === 1 ? event.deltaY * 40 : event.deltaY;
    const layers = [
        pane,
        ...pane.querySelectorAll(':scope > *'),
        ...pane.querySelectorAll(':scope > * > *'),
        ...pane.querySelectorAll(':scope > * > * > *'),
    ];
    const scroller = layers.find(node =>
        node.scrollHeight > node.clientHeight + 1
        && ['auto', 'scroll'].includes(getComputedStyle(node).overflowY));
    if (scroller) scroller.scrollTop += delta;
}, { passive: true });

async function dryRunProfile() {
    try {
        const profileId = qs('automation-profile').value;
        if (!profileId) throw new Error('请先选择运行配置');
        const payload = {
            project: qs('dryrun-project').value.trim(),
            branch: qs('dryrun-branch').value.trim(),
            change_id: qs('dryrun-change-id').value.trim(),
            patchset: qs('dryrun-patchset').value.trim(),
        };
        const data = await api(`/api/automation/profiles/${encodeURIComponent(profileId)}/dry-run`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(payload),
        });
        const result = qs('dryrun-result');
        const req = data.run_request || {};
        result.innerHTML = `<span class="badge ui-status ${data.matched ? 'completed is-success' : 'failed is-danger'}">${data.matched ? '匹配' : '未匹配'}</span>`
            + (data.matched ? `<div class="muted" style="margin-top:6px">匹配成功（预览，未创建运行）：${esc(req.profile_id || profileId)} / ${esc(req.test_plan?.test_type || '-')} / 设备 ${(req.devices || []).length}</div>` : '');
        toast(data.matched ? '试运行：匹配，会创建运行' : '试运行：未匹配');
    } catch (err) { toast(err.message); }
}

function setStatusFilter(status, {persist = true, load = true} = {}) {
    const target = AUTOMATION_STATUS_FILTERS.has(status) ? status : '';
    atsStatus = target;
    resetRunHistoryPage('runs');
    qs('history-status-runs').value = target;
    if (persist) {
        try { window.gmsPrivateSessionStorage.setItem(AUTOMATION_STATUS_STORAGE_KEY, target); } catch (_error) {}
        const url = new URL(window.location.href);
        if (target) url.searchParams.set('status', target);
        else url.searchParams.delete('status');
        window.history.replaceState({}, '', url.toString());
    }
    if (load) loadRuns().catch(err => toast(err.message));
}

// page.html 先绘制默认骨架；脚本加载后、首批 API 请求前恢复当前标签页状态，
// 避免刷新时先触发错误面板的额外请求或覆盖已保存筛选。
switchWorkflowPane(activeWorkflowPane, {persist: false, load: false});
// The active classes have moved; drop the first-paint override so a later
// pane switch is not pinned to the initial pane.
delete document.documentElement.dataset.automationInitialPane;
setStatusFilter(atsStatus, {persist: false, load: false});
restoreRunHistoryControls();

async function loadWorkerStatus({signal} = {}) {
    return withAtsRead('worker-status', signal, readWorkerStatus);
}

async function readWorkerStatus(signal) {
    try {
        const data = await api('/api/automation/worker/status', {signal});
        if (!signal.aborted) renderWorkerStatus(data);
    } catch { /* worker status is informational only */ }
}

function renderWorkerStatus(data) {
    const el = qs('worker-indicator');
    if (!el) return;
    if (!data) { el.className = 'worker-dot down'; el.title = 'Worker 未知'; return; }
    const ago = data.last_tick_seconds_ago;
    const alive = data.running && (ago === null || ago < data.interval_seconds * 4);
    el.className = `worker-dot ${alive ? 'up' : 'down'}`;
    el.title = alive
        ? `Worker 运行中（${data.executor}，${data.interval_seconds}s，上次 tick ${ago === null ? '-' : ago + 's'} 前）`
        : `Worker 未运行或停滞${ago !== null ? '（上次 tick ' + ago + 's 前）' : ''}`;
}

async function loadAll(silent = false) {
    if (this?.matches?.('button[data-busy-size]')) {
        return withActionButtonBusy(this, '刷新中', () => loadAll(silent));
    }
    if (document.documentElement.dataset.initialDataState !== 'settled') {
        return startAtsInitialData();
    }
    return loadAtsData(silent, false);
}

async function loadAtsData(silent, initial, signal) {
    const failures = [];
    const pane = activeWorkflowPane;
    const current = () => window.GmsEmbeddedWorkspace.isVisible() && activeWorkflowPane === pane;
    async function settle(tasks) {
        for (const result of await Promise.allSettled(tasks)) {
            if (result.status === 'rejected') failures.push(result.reason?.message || String(result.reason));
            else if (result.value === false) failures.push('部分数据读取失败');
        }
        signal?.throwIfAborted();
    }
    if (initial) {
        const options = {signal};
        signal.throwIfAborted();
        await settle([loadDashboard(options), loadBuildConfig(options), loadClusterWorkers(options), loadWorkerStatus(options), loadOpsStatus(options)]);
        await settle([loadTestSuitesForAutomation(options)]);
        await settle([loadDevices(false, options), loadProfiles(options), loadRuns(options), loadBuildJobs(options)]);
        await settle([applyAutomationWorkspaceContext(atsWorkspaceContext, false, options)]);
    } else {
        await settle([loadWorkerStatus(), loadOpsStatus()]);
        if (!current()) return;
        if (activeWorkflowPane === 'runs' || activeWorkflowPane === 'events') await settle([loadDashboard()]);
        if (!current()) return;
        if (activeWorkflowPane === 'create') {
            const checked = new Set([...document.querySelectorAll('#automation-device-list input:checked')].map(input => input.value));
            await settle([loadClusterWorkers(), refreshRegisteredBuildWorkspaces()]);
            if (!current()) return;
            await settle([loadTestSuitesForAutomation(), loadDevices(false)]);
            if (!current()) return;
            document.querySelectorAll('#automation-device-list input[type="checkbox"]').forEach(input => {
                if (!input.disabled) input.checked = checked.has(input.value);
            });
            updateStepIndicators();
            invalidateRunPreflight();
        }
        if (activeWorkflowPane === 'runs') await settle([loadRuns()]);
        if (!current()) return;
        if (activeWorkflowPane === 'build') {
            await settle([loadBuildJobs()]);
            if (current() && selectedBuildJobId) await settle([loadBuildLog(selectedBuildJobId, {silent:true})]);
        }
        if (current() && activeWorkflowPane === 'events' && selectedRunId) await settle([loadRuns(), refreshSelectedEvents()]);
        if (!current()) return;
    }
    if (activeWorkflowPane === 'plans') await settle([loadTestPlans({signal})]);
    if (activeWorkflowPane === 'ops') await settle([loadOpsEvents({signal})]);
    if (!initial && !current()) return;
    if (failures.length) {
        if (initial) throw new Error(failures.join('；'));
        toast(failures.join('；'));
    } else if (!silent) toast('已刷新');
}

function userIsEditing() {
    const el = document.activeElement;
    if (!el) return false;
    const tag = (el.tagName || '').toLowerCase();
    return tag === 'input' || tag === 'textarea' || tag === 'select' || el.isContentEditable;
}

// 统一定时刷新：用户正在编辑输入时跳过本轮，避免打断。
// 页面隐藏时暂停请求，重新进入后立即追平一次状态。
let automationRefreshInterval = null;
let automationRefreshStarted = false;
async function refreshAutomationActivity(signal) {
    if (atsInitialFlight || document.documentElement.dataset.initialDataState !== 'settled' || userIsEditing() || document.querySelector('#workflow-pane-plan-editor.show, #workflow-pane-plan-import.show, #workflow-pane-plan-history.show')) return;
    try {
        const pane = activeWorkflowPane;
        const current = () => !signal.aborted && activeWorkflowPane === pane;
        const options = {signal};
        await loadWorkerStatus(options);
        if (!current()) return;
        if (current() && activeWorkflowPane === 'runs') {
            await loadDashboard(options);
            if (current()) await loadRuns(options);
        }
        if (current() && activeWorkflowPane === 'plans') await loadTestPlans(options);
        if (current() && activeWorkflowPane === 'ops') {
            await Promise.all([loadOpsStatus(options), loadOpsEvents(options)]);
        }
        if (current() && activeWorkflowPane === 'build') {
            await loadBuildJobs(options);
            if (current() && selectedBuildJobId) await loadBuildLog(selectedBuildJobId, {silent: true, signal});
        }
        if (current() && activeWorkflowPane === 'events' && selectedRunId) {
            await loadRuns(options);
            if (current() && selectedRunId) await loadEvents(selectedRunId, options);
        }
    } catch (_) { /* 后台刷新静默失败 */ }
}

function syncAutomationAutoRefresh(event) {
    const visible = event?.detail?.visible
        ?? window.GmsEmbeddedWorkspace?.isVisible?.()
        ?? true;
    if (!visible) {
        atsReads.cancelAll();
        automationRefreshInterval?.stop();
        automationRefreshInterval = null;
        return;
    }
    if (!atsInitialFlight && document.documentElement.dataset.initialDataState === 'cancelled') {
        startAtsInitialData();
    }
    automationRefreshInterval ??= window.gmsStartPolling(refreshAutomationActivity, {
        interval: 8000, immediate: automationRefreshStarted
    });
    automationRefreshStarted = true;
}
window.GmsResources.listen(window, 'gms:embedded-workspace', event => {
    applyAutomationWorkspaceContext(
        event.detail?.context || {},
        event.detail?.type === 'workspace-context-navigate'
    ).catch(error => toast(error.message));
});
window.GmsResources.listen(window, 'gms:embedded-visibility', syncAutomationAutoRefresh);

// The actual list owns its first-load placeholder, independently of the
// dashboard statistics and of the Shell's surface-ready lifecycle.
function showAtsListLoading(kind) {
    const empty = qs(kind + '-list-empty');
    if (empty.dataset.listLoaded === 'true') return;
    empty.hidden = false;
    qs(kind + '-list-empty-message').hidden = true;
    qs(kind + '-empty-create').hidden = true;
    let host = empty.querySelector(':scope > [data-list-loading]');
    if (!host) {
        host = document.createElement('div');
        host.dataset.listLoading = '';
        empty.prepend(host);
    }
    setLoadingOrbit(host, kind === 'task' ? '正在加载自动化任务…' : '正在加载定时计划…', true);
}

async function readAtsList(kind, signal, read) {
    const empty = qs(kind + '-list-empty');
    const first = empty.dataset.listLoaded !== 'true';
    if (first) showAtsListLoading(kind);
    try {
        const value = await read(signal);
        if (!signal.aborted && first) {
            empty.dataset.listLoaded = 'true';
            empty.querySelector(':scope > [data-list-loading]')?.remove();
            qs(kind + '-list-empty-message').hidden = false;
        }
        return value;
    } catch (error) {
        if (!signal.aborted && first) {
            empty.querySelector(':scope > [data-list-loading]')?.remove();
            const label = qs(kind + '-list-empty-message');
            label.textContent = '加载失败，请刷新重试';
            label.hidden = false;
            empty.hidden = false;
            qs(kind + '-empty-create').hidden = true;
        }
        throw error;
    }
}

// All business scripts and the complete DOM are available at this point.
// Publish layout readiness before starting polling or waiting for any API.
showAtsListLoading('task');
showAtsListLoading('plan');
setLoadingOrbit(qs('ops-events'), '正在加载运维事件...', true);
window.GmsEmbeddedWorkspace.markReady();
syncAutomationAutoRefresh();
startAtsInitialData();

// A failed initial load can be retried through the existing Refresh action.
function startAtsInitialData() {
    if (atsInitialFlight) return atsInitialFlight;
    const createActions = document.querySelectorAll('.ats-actions [data-workflow="create"], #ats-new-plan, #ats-plan-menu [data-click="openPlanImport"]');
    const refresh = document.querySelector('.ats-actions [data-click="loadAll"]');
    createActions.forEach(button => { button.disabled = true; });
    if (refresh) refresh.disabled = true;
    const signal = atsReads.begin('initial');
    const pending = window.GmsEmbeddedWorkspace.trackInitialData(loadAtsData(true, true, signal));
    atsInitialFlight = pending.then(() => {
        createActions.forEach(button => { button.disabled = false; });
        focusRunFromDeepLink();
    }, error => {
        if (!signal.aborted) toast('初始化未完成，请刷新重试：' + error.message);
    }).finally(() => {
        atsReads.finish('initial', signal);
        atsInitialFlight = null;
        if (refresh) refresh.disabled = false;
        if (signal.aborted && !window.GmsDocumentAbort.signal.aborted && window.GmsEmbeddedWorkspace.isVisible()) {
            queueMicrotask(() => {
                if (!atsInitialFlight && document.documentElement.dataset.initialDataState === 'cancelled') startAtsInitialData();
            });
        }
    });
    return atsInitialFlight;
}

// 深链直达：shell 侧把 #automation?run=<id> 解析为 sessionStorage 暂存，
// iframe 首帧加载后消费并打开该 run 的全链路时间线。60 秒新鲜度防止
// 旧暂存在无 hash 的后续访问中劫持页面。
function focusRunFromDeepLink() {
    let stashed = null;
    try {
        const raw = window.gmsPrivateSessionStorage.getItem('gms_automation_focus_run');
        if (raw) {
            window.gmsPrivateSessionStorage.removeItem('gms_automation_focus_run');
            stashed = JSON.parse(raw);
        }
    } catch (_error) { return; }
    const runId = String(stashed?.id || '').trim();
    const age = Date.now() - Number(stashed?.ts || 0);
    if (window.gmsForceFirstTab || !runId || age < 0 || age > 60000) return;
    applyAutomationWorkspaceContext({automation_run_id:runId,cluster_job_id:'',attempt_id:'',report_id:'',report_timestamp:'',artifact_id:''}, true).catch(error => toast(error.message));
}


// act-bridge 委托目标（替代历史 inline handler）。
function onLunchTargetChange(){invalidateRunPreflight();updateStepIndicators();}
function refreshLunchOptionsForced(){refreshLunchOptions({forceRefresh:true});}
function onAutomationWorkerChange(){clearRetryReportSelection();syncAutomationWorkspaceSelection();loadDevices(true);loadTestSuitesForAutomation();updateStepIndicators();}
function onTestTypeChange(){clearRetryReportSelection();renderSuiteOptions();syncAutomationWorkspaceSelection();updateStepIndicators();}
function onTestSuiteChange(){clearRetryReportSelection();syncAutomationWorkspaceSelection();updateStepIndicators();}
function loadTraceSelected(){if(selectedRunId)loadTrace(selectedRunId);}
function closeTraceOpenReport(event,runId){closeTrace();openRunReport(event,runId);}
function closeTraceOpenAnalysis(event,runId){closeTrace();openRunAnalysis(event,runId);}
