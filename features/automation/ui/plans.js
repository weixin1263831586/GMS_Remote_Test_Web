// Test plan drafts stay in memory; only explicit user actions save or dispatch.
function syncTestPlanSchedule() {
    const kind = qs('test-plan-kind').value;
    qs('test-plan-interval-field').hidden = kind !== 'interval';
    qs('test-plan-time-field').hidden = !['daily', 'weekly'].includes(kind);
    qs('test-plan-weekdays').hidden = kind !== 'weekly';
    qs('test-plan-timezone-field').hidden = kind === 'manual';
    qs('test-plan-timezone').disabled = kind === 'manual';
    const batch = !qs('plan-apply-bulk').hidden;
    const enabled = qs('test-plan-enabled');
    qs('test-plan-enabled-field').hidden = batch || kind === 'manual';
    enabled.disabled = batch || kind === 'manual';
}

function renderTestPlanDraft() {
    qs('test-plan-draft').innerHTML = atsPlanDraft.map((step, index) => `
        <li><div><span>${esc([step.test_plan?.test_type, step.test_plan?.test_mode === 'skip' ? '仅固件准备' : step.test_plan?.retry_dir ? 'Retry · ' + step.test_plan.retry_dir : step.test_plan?.test_module || '完整套件', step.test_plan?.worker_id].filter(Boolean).join(' · '))}</span>
        <span class="plan-step-actions"><button type="button" aria-label="上移步骤 ${index + 1}" data-click="moveTestPlanStep" data-a0="${index}" data-a1="-1" ${index === 0 ? 'disabled' : ''} data-busy-size="short">上移</button><button type="button" aria-label="下移步骤 ${index + 1}" data-click="moveTestPlanStep" data-a0="${index}" data-a1="1" ${index === atsPlanDraft.length - 1 ? 'disabled' : ''} data-busy-size="short">下移</button><button type="button" data-click="removeTestPlanStep" data-a0="${index}" data-busy-size="short">移除</button></span></div></li>`).join('');
    qs('test-plan-draft-description').textContent = atsEditingPlan && !atsPlanDraft.length
        ? `正在编辑「${atsEditingPlan.name}」的调度；保留已保存的 ${atsEditingPlan.step_count} 个步骤。添加草稿步骤后保存会替换完整步骤列表。`
        : atsPlanDraft.length ? `草稿共 ${atsPlanDraft.length} 步，按顺序执行。刷新会清空未保存草稿。` : '尚未添加测试步骤。点击“添加测试步骤”配置测试。';
}

async function addCurrentRunToPlan() {
    if (activeWorkflowPane !== 'create' || atsWizardStep !== ATS_WIZARD_STEP.EXECUTE) return;
    try {
        if (atsPlanDraft.length >= 20) throw new Error('每个计划最多 20 个步骤');
        const signature = runFormSignature();
        const {payload} = await collectRunPayload();
        if (signature !== runFormSignature() || activeWorkflowPane !== 'create' || atsWizardStep !== ATS_WIZARD_STEP.EXECUTE) {
            throw new Error('任务配置已变更，请重新确认');
        }
        if (payload.test_plan.test_mode !== 'skip' && !payload.test_plan.test_suite) throw new Error('请先选择测试套件');
        atsPlanDraft.push(payload);
        renderTestPlanDraft();
        switchWorkflowPane('plans');
        openPlanEditor();
        toast(`已加入第 ${atsPlanDraft.length} 步；尚未保存或启动`);
    } catch (error) { toast(error.message); }
}

function removeTestPlanStep(index) {
    atsPlanDraft.splice(index, 1);
    renderTestPlanDraft();
}

function moveTestPlanStep(index, delta) {
    const target = index + delta;
    if (target < 0 || target >= atsPlanDraft.length) return;
    [atsPlanDraft[index], atsPlanDraft[target]] = [atsPlanDraft[target], atsPlanDraft[index]];
    renderTestPlanDraft();
}

function clearTestPlanDraft() {
    atsPlanDraft = [];
    atsEditingPlan = null;
    qs('test-plan-form').reset();
    syncTestPlanSchedule();
    renderTestPlanDraft();
}

function editTestPlanSettings(planId) {
    const plan = atsTestPlans.find(item => item.id === planId);
    if (!plan) return;
    atsEditingPlan = plan;
    openPlanEditor();
    atsPlanDraft = [];
    qs('test-plan-name').value = plan.name;
    qs('test-plan-labels').value = (plan.labels || []).join(', ');
    qs('test-plan-kind').value = plan.schedule.kind;
    qs('test-plan-timezone').value = plan.schedule.timezone;
    qs('test-plan-time').value = plan.schedule.time;
    qs('test-plan-interval').value = plan.schedule.interval_minutes;
    qs('test-plan-enabled').checked = Boolean(plan.enabled);
    qs('test-plan-stop-on-failure').checked = Boolean(plan.stop_on_failure);
    qs('test-plan-weekdays').querySelectorAll('input').forEach(input => {
        input.checked = plan.schedule.weekdays.includes(Number(input.value));
    });
    syncTestPlanSchedule();
    renderTestPlanDraft();
    qs('test-plan-name').focus();
}

function testPlanScheduleLabel(schedule) {
    if (schedule.kind === 'manual') return '手动';
    if (schedule.kind === 'interval') return `每 ${schedule.interval_minutes} 分钟`;
    const days = schedule.kind === 'weekly' ? `周 ${(schedule.weekdays || []).map(day => '一二三四五六日'[day]).join('、')}` : '每日';
    return `${days} ${schedule.time} (${schedule.timezone})`;
}

function testPlanLocalTime(value, zone) {
    return formatLocalTimestamp(value, {timeZone: zone, fallback: '—'});
}

const selectedPlanIds = new Set();
let planPage = 0;
let visiblePlanIds = [];

function syncPlanSelection() {
    qs('plan-selection-count').textContent = `已选 ${selectedPlanIds.size} 项`;
    qs('plan-bulk-pause').disabled = !selectedPlanIds.size;
    qs('plan-bulk-edit').disabled = !selectedPlanIds.size;
    qs('plan-export-selected').disabled = selectedPlanIds.size !== 1;
    const all = qs('plan-select-page');
    all.disabled = !visiblePlanIds.length;
    all.checked = visiblePlanIds.length > 0 && visiblePlanIds.every(id => selectedPlanIds.has(id));
    all.indeterminate = !all.checked && visiblePlanIds.some(id => selectedPlanIds.has(id));
}
function selectVisiblePlans() {
    const checked = qs('plan-select-page').checked;
    for (const id of visiblePlanIds) checked ? selectedPlanIds.add(id) : selectedPlanIds.delete(id);
    renderPlanTable();
}
function selectPlan(id) {
    if (selectedPlanIds.has(id)) selectedPlanIds.delete(id);
    else selectedPlanIds.add(id);
    syncPlanSelection();
}
function applyPlanFilters() { planPage = 0; selectedPlanIds.clear(); renderPlanTable(); }
function resetPlanFilters() {
    qs('test-plan-label-filter').value = '';
    qs('test-plan-status-filter').value = '';
    applyPlanFilters();
}
function changePlanPage(delta) { planPage += Number(delta); renderPlanTable(); }
function renderPlanTable() {
    const query = qs('test-plan-label-filter').value.trim().toLocaleLowerCase();
    const status = qs('test-plan-status-filter').value;
    const matches = atsTestPlans.filter(plan => (!query || [plan.name, ...(plan.labels || [])].some(value => String(value).toLocaleLowerCase().includes(query)))
        && (!status || (plan.schedule.kind === 'manual' ? status === 'manual' : status === (plan.enabled ? 'enabled' : 'paused'))));
    const limit = Number(qs('plan-page-limit').value) || 25;
    planPage = Math.min(Math.max(0, planPage), Math.max(0, Math.ceil(matches.length / limit) - 1));
    const page = matches.slice(planPage * limit, (planPage + 1) * limit);
    visiblePlanIds = page.map(plan => plan.id);
    qs('test-plan-list').innerHTML = page.map(plan => `
        <tr><td><input type="checkbox" class="test-plan-selection" value="${esc(plan.id)}" aria-label="选择计划 ${esc(plan.name)}" data-change="selectPlan" data-a0="${esc(plan.id)}" ${selectedPlanIds.has(plan.id) ? 'checked' : ''}></td>
        <td title="${esc([plan.name, ...(plan.labels || [])].join(' · '))}"><strong>${esc(plan.name)}</strong> <span class="muted">${esc((plan.labels || []).join('、'))}</span></td>
        <td title="${plan.stop_on_failure ? '失败停止' : '失败继续'}">${esc(plan.step_count)} 步</td>
        <td title="${esc(testPlanScheduleLabel(plan.schedule))}">${esc(testPlanScheduleLabel(plan.schedule))}</td>
        <td>${esc(testPlanLocalTime(plan.next_run_at, plan.schedule.timezone))}</td>
        <td title="${esc(plan.last_error || '')}">${esc(testPlanLocalTime(plan.last_run_at, plan.schedule.timezone))}${plan.last_error ? ' · 异常' : ''}</td>
        <td><span class="badge ui-status ${window.GmsStatusSemantics ? window.GmsStatusSemantics.verificationToneClass(plan.schedule.kind === 'manual' ? 'manual' : plan.enabled ? 'enabled' : 'paused') : (plan.schedule.kind === 'manual' ? '' : plan.enabled ? 'is-success' : '')}">${plan.schedule.kind === 'manual' ? '手动执行' : plan.enabled ? '已启用' : '已暂停'}</span>${plan.active_batch_id ? ' · 执行中' : ''}</td>
        <td><div class="ui-table-actions"><button type="button" class="btn-xs" data-click="editTestPlanSettings" data-a0="${esc(plan.id)}" data-busy-size="plain">编辑调度</button><button type="button" class="btn-xs" data-busy-size="plain" data-click="toggleTestPlan" data-a0="${esc(plan.id)}" ${plan.schedule.kind === 'manual' ? 'disabled title="请先设置自动执行周期"' : ''}>${plan.enabled ? '暂停调度' : '启用调度'}</button><button type="button" class="btn-xs" data-click="runTestPlan" data-a0="${esc(plan.id)}" ${plan.active_batch_id ? 'disabled' : ''} data-busy-size="plain">执行一次</button><button type="button" class="btn-xs" data-click="showTestPlanBatches" data-a0="${esc(plan.id)}" data-busy-size="plain">执行历史</button>${plan.active_batch_id ? `<button type="button" class="btn-xs btn-danger" data-click="stopTestPlanBatch" data-a0="${esc(plan.id)}" title="停止当前批次后续步骤和自动重试；不取消已运行测试" data-busy-size="plain">停止后续</button>` : ''}</div></td></tr>`).join('');
    const empty = qs('plan-list-empty');
    empty.hidden = page.length > 0;
    qs('plan-list-empty-message').textContent = query || status ? '没有匹配的计划，可调整筛选条件。' : '暂无定时计划';
    qs('plan-empty-create').hidden = Boolean(query || status || page.length);
    const hasPrev = planPage > 0;
    const hasNext = (planPage + 1) * limit < matches.length;
    const label = qs('plan-page-label');
    const pager = label?.closest('.ui-pagination-footer');
    if (pager) pager.hidden = !(hasPrev || hasNext);
    label.textContent = `共 ${matches.length} 项 · 第 ${planPage + 1} 页`;
    qs('plan-page-prev').disabled = !hasPrev;
    qs('plan-page-next').disabled = !hasNext;
    syncPlanSelection();
}

async function loadTestPlans({signal} = {}) {
    return withAtsRead('plans', signal, currentSignal => readAtsList('plan', currentSignal, readTestPlans));
}

async function readTestPlans(signal) {
    const data = await api('/api/automation/plans', {signal});
    if (signal.aborted) return;
    atsTestPlans = data.items || [];
    for (const id of selectedPlanIds) if (!atsTestPlans.some(plan => plan.id === id)) selectedPlanIds.delete(id);
    renderPlanTable();
}

async function confirmTestPlanAction(title, message) {
    return GmsDialogs.confirm(title, message);
}

async function saveTestPlan() {
    if (!qs('plan-apply-bulk').hidden) return;
    const button = qs('test-plan-save');
    if (button.disabled) return;
    button.disabled = true;
    try {
        if (!atsPlanDraft.length && !atsEditingPlan) throw new Error('请先添加测试步骤');
        const body = {
            name: qs('test-plan-name').value.trim(), enabled: qs('test-plan-kind').value !== 'manual' && qs('test-plan-enabled').checked,
            labels: qs('test-plan-labels').value.split(',').map(value => value.trim()).filter(Boolean),
            stop_on_failure: qs('test-plan-stop-on-failure').checked,
            schedule: {
                kind: qs('test-plan-kind').value, timezone: qs('test-plan-timezone').value.trim() || 'Asia/Shanghai',
                time: qs('test-plan-time').value, interval_minutes: Number(qs('test-plan-interval').value),
                weekdays: Array.from(qs('test-plan-weekdays').querySelectorAll('input:checked')).map(input => Number(input.value)),
            }, version: atsEditingPlan?.version || 0,
        };
        if (atsPlanDraft.length) body.runs = atsPlanDraft;
        if (!await confirmTestPlanAction('保存测试计划', {
            confirmLabel: '保存计划',
            danger: Boolean(body.enabled),
            sections: [{fields: [
                {label: '计划', value: body.name, fullWidth: true},
                {label: '步骤', value: atsPlanDraft.length || atsEditingPlan.step_count},
                {label: '调度', value: testPlanScheduleLabel(body.schedule), fullWidth: true},
            ]}],
            message: body.enabled ? '' : '保存后保持暂停，执行一次需点击计划按钮。',
            risks: body.enabled ? ['启用后将按计划自动执行已配置的构建、烧写和测试。'] : [],
        })) return;
        const suffix = atsEditingPlan ? `/${encodeURIComponent(atsEditingPlan.id)}${body.runs ? '' : '/settings'}` : '';
        await api('/api/automation/plans' + suffix, {method: atsEditingPlan ? 'PUT' : 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
        clearTestPlanDraft();
        closePlanEditor();
        await loadTestPlans();
        toast('测试计划已保存');
    } catch (error) { toast(error.message); }
    finally { button.disabled = false; }
}

async function toggleTestPlan(planId) {
    const plan = atsTestPlans.find(item => item.id === planId);
    if (!plan || plan.schedule.kind === 'manual') return;
    try {
        if (!plan.enabled && !await confirmTestPlanAction('启用自动调度', {
            confirmLabel: '启用调度',
            sections: [{fields: [
                {label: '调度', value: testPlanScheduleLabel(plan.schedule), fullWidth: true},
                {label: '步骤', value: plan.step_count},
            ]}],
            risks: ['将自动执行此计划，包含已配置的构建、烧写和测试。'],
        })) return;
        await api(`/api/automation/plans/${encodeURIComponent(planId)}/enabled`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({enabled: !plan.enabled, version: plan.version})});
        await loadTestPlans();
    } catch (error) { toast(error.message); }
}

async function runTestPlan(planId) {
    try {
        if (!await confirmTestPlanAction('执行测试计划', '将依次执行计划的所有步骤，包含已配置的构建、烧写和测试。是否继续？')) return;
        await api(`/api/automation/plans/${encodeURIComponent(planId)}/run`, {method: 'POST'});
        await loadTestPlans();
        toast('已创建计划批次，后台 Worker 将顺序执行');
    } catch (error) { toast(error.message); }
}

async function stopTestPlanBatch(planId) {
    try {
        await api(`/api/automation/plans/${encodeURIComponent(planId)}/stop`, {method: 'POST'});
        await loadTestPlans();
        toast('已停止后续步骤和自动重试；当前已运行测试仍继续，定时调度可单独暂停');
    } catch (error) { toast(error.message); }
}

async function showTestPlanBatches(planId) {
    try {
        const data = await api(`/api/automation/plans/${encodeURIComponent(planId)}/batches`);
        setAtsDialog('plan-history');
        qs('test-plan-batches').innerHTML = (data.items || []).map(batch => `<article class="run-card"><div class="run-main"><strong>${esc(batch.id)}</strong><div class="muted">${esc(statusLabel(batch.status))} · 已派发 ${esc(batch.next_step)} / ${esc(batch.step_count)} 步 · ${esc(compactTime(batch.created_at))}</div></div><button type="button" data-click="loadEvents" data-a0="${esc(batch.last_run_id)}" data-busy-size="long">最近运行日志</button></article>`).join('') || '<div class="empty-state">暂无执行历史</div>';
    } catch (error) { toast(error.message); }
}

async function exportSelectedPlan() {
    if (selectedPlanIds.size !== 1) return;
    document.querySelector('.ats-more-menu').open = false;
    await exportTestPlan([...selectedPlanIds][0]);
}

async function exportTestPlan(planId) {
    try {
        const data = await api(`/api/automation/plans/${encodeURIComponent(planId)}/export`);
        downloadText(`${planId}.json`, JSON.stringify(data, null, 2));
        toast('已导出无凭据模板；导入后需要重新确认本地资源配置');
    } catch (error) { toast(error.message); }
}

async function importTestPlan() {
    try {
        const body = JSON.parse(qs('test-plan-import').value);
        await api('/api/automation/plans/import', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
        qs('test-plan-import').value = '';
        setAtsDialog('');
        await loadTestPlans();
        toast('已导入为暂停的新计划，请核对资源和调度后启用');
    } catch (error) { toast(error.message); }
}

async function bulkTestPlanChanges(changes) {
    try {
        const selected = selectedPlanIds;
        const selections = atsTestPlans.filter(plan => selected.has(plan.id)).map(plan => ({id: plan.id, version: plan.version}));
        if (!selections.length) throw new Error('请先选择计划');
        if (!await confirmTestPlanAction('批量修改计划', {
            confirmLabel: '批量修改',
            sections: [{fields: [{label: '计划数量', value: selections.length}]}],
            risks: ['启用的计划会按修改后的调度执行，当前批次保留原配置。'],
        })) return;
        await api('/api/automation/plans/bulk-settings', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({selections, changes})});
        await loadTestPlans();
        selectedPlanIds.clear();
        renderPlanTable();
        if (qs('workflow-pane-plan-editor').classList.contains('show')) closePlanEditor();
        document.querySelector('.ats-more-menu').open = false;
        toast('批量修改已完成');
    } catch (error) { toast(error.message); }
}

function bulkPauseTestPlans() { return bulkTestPlanChanges({enabled: false}); }
function bulkScheduleTestPlans() {
    return bulkTestPlanChanges({schedule: {kind: qs('test-plan-kind').value, timezone: qs('test-plan-timezone').value.trim() || 'Asia/Shanghai', time: qs('test-plan-time').value, interval_minutes: Number(qs('test-plan-interval').value), weekdays: Array.from(qs('test-plan-weekdays').querySelectorAll('input:checked')).map(input => Number(input.value))}, labels: qs('test-plan-labels').value.split(',').map(value => value.trim()).filter(Boolean)});
}
