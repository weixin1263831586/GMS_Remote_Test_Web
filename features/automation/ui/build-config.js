// Automation page build-config chunk; loaded by page.html in dependency order.
async function openRunAnalysis(event, runId) {
    event?.stopPropagation?.();
    const run = await resolveReportRun(runId);
    if (!run?.report_timestamp) return;
    syncAutomationWorkspaceSelection({
        worker_id: run.worker_id || atsLocalWorkerId,
        cluster_job_id: run.cluster_job_id || '',
        attempt_id: run.attempt_id || '',
        automation_run_id: run.id,
        report_id: run.report_id || '',
        report_timestamp: run.report_timestamp,
        origin_page: 'automation',
    });
    if (typeof window.parent?.analyzeReport === 'function') {
        window.parent.analyzeReport(run.report_timestamp, run.report_id || '');
        return;
    }
    window.GmsEmbeddedWorkspace?.navigate('report-analysis', {
        worker_id: run.worker_id || atsLocalWorkerId,
        cluster_job_id: run.cluster_job_id || '',
        attempt_id: run.attempt_id || '',
        automation_run_id: run.id,
        report_id: run.report_id || '',
        report_timestamp: run.report_timestamp,
        origin_page: 'automation',
    });
}

function downloadText(filename, content) {
    const blob = new Blob([String(content || '')], {type: 'text/plain;charset=utf-8'});
    triggerDownload(URL.createObjectURL(blob), filename, true);
}

async function copyText(content, successMessage) {
    const value = String(content || '');
    if (!value) throw new Error('当前没有可复制的日志');
    await copyTextToClipboard(value);
    toast(successMessage);
}
function renderStageBar(status, currentStage) {
    // 单索引模型：cursor 是“当前/失败”段的下标；它之前的段全部 done。
    // completed 时 cursor 越界 → 全 done；失败时 cursor 落在失败段并标红。
    let cursor = Math.max(0, PIPELINE_STAGES.indexOf(currentStage || status));
    const isCompleted = status === 'completed';
    const isFailed = FAILURE_STATUSES.has(status);
    if (isCompleted) cursor = PIPELINE_STAGES.length;
    else if (isFailed) cursor = FAILURE_STAGE_INDEX[status] ?? cursor;
    return `<div class="run-stage-bar">${PIPELINE_STAGES.map((stage, idx) => {
        let cls = '';
        if (idx < cursor) cls = 'done';
        else if (idx === cursor) cls = isFailed ? 'failed' : (isCompleted ? '' : 'current');
        const label = STAGE_LABELS_ZH[stage] || stage;
        return `<span class="stage-cell ${cls}" title="${esc(label)}（${esc(stage)}）"></span>`;
    }).join('')}</div>`;
}
async function api(path, options) {
    const result = await window.GmsApi.requestJson(path, {
        ...options, requireSuccess: true, elevation: '执行 GMS ATS 管理操作'
    });
    return result.data;
}

async function loadProfiles({signal} = {}) {
    return withAtsRead('profiles', signal, readProfiles);
}

async function readProfiles(signal) {
    const data = await api('/api/automation/profiles?enabled_only=true', {signal});
    if (signal.aborted) return false;
    atsProfiles = data.items || [];
    refreshHistoryFilterOptions();
    const select = qs('automation-profile');
    select.innerHTML = atsProfiles.length
        ? atsProfiles.map(p => `<option value="${esc(p.id)}">${esc(p.name || p.id)}</option>`).join('')
        : '<option value="">手动配置（未套用 Profile）</option>';
    select.onchange = applySelectedProfile;
    applySelectedProfile();
}

async function loadAoaProfiles({signal} = {}) {
    return withAtsRead('aoa-profiles', signal, async current => {
        const data = await api('/api/devices/aoa/profiles', {signal: current});
        if (current.aborted) return false;
        const select = qs('automation-aoa-profile');
        const selected = select.value;
        select.replaceChildren(new Option('沿用任务模板', ''), new Option('不执行 AOA', 'off'),
            ...(data.profiles || []).map(profile => new Option(profile.name || profile.id, profile.id)));
        if (Array.from(select.options).some(option => option.value === selected)) select.value = selected;
        else if (selected) invalidateRunPreflight('AOA 配置已变更，请重新选择');
        syncAoaReplayState();
    });
}

// 「烧写后必须回放」只在烧写流程 + 明确选择有效 AOA 配置时可用；
// 关闭 / 跳过烧写 / 沿用模板时一律清空，回到默认的按需恢复语义。
function syncAoaReplayState() {
    const input = qs('automation-aoa-replay');
    if (!input) return;
    const aoa = qs('automation-aoa-profile').value;
    const enabled = currentFlashMode() !== 'skip'
        && Boolean(aoa) && aoa !== 'off'
        && Array.from(qs('automation-aoa-profile').options).some(option => option.value === aoa);
    input.disabled = !enabled;
    if (!enabled && input.checked) {
        input.checked = false;
        invalidateRunPreflight();
    }
}

function onAoaProfileChange() {
    syncAoaReplayState();
    invalidateRunPreflight();
}

function onAoaReplayChange() {
    invalidateRunPreflight();
}

async function useDefaultWorkflowWifi() {
    const field = qs('automation-wifi-ssid');
    const initialValue = field.value;
    try {
        // The shared client configuration is intentionally password-free.
        // Preflight and the Worker action resolve the configured credential server-side.
        const result = await window.GmsApi.requestJson('/api/config/client', {method: 'GET', cache: 'no-store', page: 'automation'});
        const wifi = result.wifi || {};
        if (!wifi.ssid) throw new Error('测试界面尚未配置默认 Wi-Fi');
        if (!qs('workflow-pane-create').classList.contains('show') || field.value !== initialValue) return;
        field.value = wifi.ssid;
        invalidateRunPreflight();
        toast('已使用测试界面的默认 Wi-Fi，密码由服务端读取');
    } catch (error) {
        toast(error.message || '读取默认 Wi-Fi 失败');
    }
}

function selectedProfile() {
    return atsProfiles.find(profile => profile.id === qs('automation-profile').value) || {};
}

function setSelectValue(id, value) {
    const select = qs(id);
    if (!select || value === undefined || value === null || value === '') return;
    const text = String(value);
    if (select instanceof HTMLInputElement) {
        select.value = text;
        if (id === 'build-command') syncBuildCommandTitle();
        return;
    }
    if (!Array.from(select.options).some(option => option.value === text)) {
        select.insertAdjacentHTML('beforeend', `<option value="${esc(text)}">${esc(text)}</option>`);
    }
    select.value = text;
}

function renderSelectedProfileSummary(profile) {
    const summary = qs('automation-profile-summary');
    const dryrun = document.querySelector('.profile-dryrun');
    if (!profile?.id) {
        summary.textContent = '未套用 Profile；使用下方手动参数';
        if (dryrun) dryrun.hidden = true;
        return;
    }
    const build = profile.build || {};
    const plan = profile.test_plan || {};
    const selector = profile.device_selector || {};
    const parts = [];
    if (build.server_id || build.template_id) parts.push('构建默认值');
    if (plan.test_type) parts.push(String(plan.test_type).toUpperCase());
    if (plan.test_module || (plan.modules || []).length) parts.push('模块测试');
    parts.push(`设备 ${Math.max(1, Number(selector.min_count || 1))} 台`);
    summary.textContent = `已套用：${parts.join(' · ')}`;
    if (dryrun) dryrun.hidden = false;
}

function applySelectedProfile() {
    const profile = selectedProfile();
    qs('automation-wifi-ssid').value = profile.test_plan?.wifi?.ssid || '';
    qs('automation-aoa-profile').value = '';
    qs('automation-aoa-wait').value = 0;
    // 模板 / 计划步骤携带的回放语义按计划回填；无来源时保持按需恢复。
    qs('automation-aoa-replay').checked = Boolean(profile.test_plan?.aoa?.run_when_adb_online);
    qs('automation-test-mode').value = '';
    qs('automation-retry-dir').value = profile.test_plan?.retry_dir || '';
    qs('automation-retry-source').value = '';
    qs('automation-max-retries').value = profile.test_plan?.retry_policy?.max_retries ?? 0;
    qs('automation-retry-delay').value = profile.test_plan?.retry_policy?.delay_seconds ?? 60;
    for (const [id, key] of Object.entries({'automation-shard-count': 'shard_count', 'automation-queue-timeout': 'queue_timeout_seconds', 'automation-execution-timeout': 'execution_timeout_seconds', 'automation-idle-timeout': 'output_idle_timeout_seconds'})) {
        qs(id).value = profile.test_plan?.[key] || 0;
    }
    qs('automation-preparations').querySelectorAll('input').forEach(input => {
        input.checked = (profile.test_plan?.preparations || []).includes(input.value);
    });
    atsPreparationOrder = [...(profile.test_plan?.preparations || [])];
    renderPreparationOrder();
    const selector = profile.device_selector || profile.test_plan?.device_selector || {};
    qs('automation-selector-count').value = selector.min_count || 1;
    for (const key of ['product', 'variant', 'build_id', 'android_version', 'board', 'serial_prefix']) qs(`automation-selector-${key}`).value = selector[key] || '';
    renderSelectedProfileSummary(profile);
    if (!profile.id) {
        renderSdkSourceOptions();
        qs('build-sdk-revision').value = '';
        qs('build-gerrit-enabled').checked = false;
        syncGerritPatchInputs();
        syncArtifactMode();
        syncBuildSectionState();
        return;
    }
    const build = profile.build || {};
    const parameters = build.parameters || {};
    pendingBuildWorkspace = String(parameters.workspace || '');
    pendingBuildLunchTarget = String(parameters.lunch_target || '');
    setSelectValue('build-server', build.server_id);
    renderBuildTemplates(build.template_id);
    renderBuildWorkspaces(registeredWorkspaces(selectedBuildServer()), pendingBuildWorkspace);
    setSelectValue('build-workspace', pendingBuildWorkspace);
    renderSdkSourceOptions(build.sdk_source_id);
    setSelectValue('build-sdk-revision', build.sdk_revision);
    const gerritPatch = build.gerrit_patch && typeof build.gerrit_patch === 'object' ? build.gerrit_patch : null;
    qs('build-gerrit-enabled').checked = Boolean(gerritPatch);
    qs('build-gerrit-change').value = gerritPatch ? String(gerritPatch.change_id || '') : '';
    qs('build-gerrit-patchset').value = gerritPatch ? String(gerritPatch.patchset || '') : '';
    syncGerritPatchInputs();
    invalidateLunchOptions(pendingBuildLunchTarget
        ? `请读取源码目录，确认 Profile 中的 ${pendingBuildLunchTarget} 是否可用`
        : '选择源码目录后自动读取该目录的 Lunch Target');
    setSelectValue('build-command', parameters.build_command);
    syncBuildSectionState();

    const testPlan = profile.test_plan || {};
    const flashPlan = profile.flash || testPlan.flash || {};
    if (activeWorkflowPane !== 'create') qs('automation-flash-mode').value = flashPlan.mode === 'skip' ? 'skip' : 'build';
    setSelectValue('automation-test-type', testPlan.test_type);
    renderSuiteOptions(testPlan.test_suite);
    qs('automation-test-module').value = testPlan.test_module || (testPlan.modules || [])[0] || '';
    handleFlashModeChange({invalidate: false});
    invalidateRunPreflight();
    updateStepIndicators();
}

let registeredBuildSources = [];
async function refreshRegisteredBuildWorkspaces({signal} = {}) {
    return withAtsRead('registered-build-sources', signal, readRegisteredBuildWorkspaces);
}

async function readRegisteredBuildWorkspaces(signal) {
    const sources = await api('/api/sdk/manage/sources', {signal});
    if (signal.aborted) return false;
    registeredBuildSources = Array.isArray(sources?.sources) ? sources.sources : [];
    const select = qs('build-workspace');
    const values = [...select.options].map(option => option.value).filter(Boolean);
    renderBuildWorkspaces([...new Set([...values, ...registeredWorkspaces(selectedBuildServer())])], select.value);
}
async function loadBuildConfig({signal} = {}) {
    return withAtsRead('build-config', signal, readBuildConfig);
}

async function readBuildConfig(signal) {
    const [servers, templates, sources] = await Promise.all([
        api('/api/build/servers', {signal}), api('/api/build/templates?enabled_only=true', {signal}),
        api('/api/sdk/manage/sources', {signal}).catch(() => ({sources: []})),
    ]);
    if (signal.aborted) return false;
    registeredBuildSources = Array.isArray(sources?.sources) ? sources.sources : [];
    buildServers = servers.items || [];
    buildTemplates = templates.items || [];
    qs('build-server').innerHTML = buildServers.map(s => `<option value="${esc(s.id)}">${esc(s.name || s.id)}</option>`).join('');
    renderBuildTemplates();
    applyBuildTemplateDefaults();
    renderBuildWorkspaces(registeredWorkspaces(selectedBuildServer()));
    renderSdkSourceOptions();
    invalidateLunchOptions('选择源码目录后自动读取该目录的 Lunch Target');
    qs('build-server').onchange = handleBuildServerChange;
    qs('build-sdk-source').onchange = onBuildSdkSourceChange;
    qs('build-template').onchange = () => {
        applyBuildTemplateDefaults();
        invalidateRunPreflight();
        updateStepIndicators();
    };
    qs('build-workspace').onchange = handleBuildWorkspaceChange;
    qs('build-command').oninput = () => {
        syncBuildCommandTitle();
        invalidateRunPreflight();
    };
    syncBuildCommandTitle();
    syncArtifactMode();
    syncBuildSectionState();
}

function selectedBuildTemplate() {
    return buildTemplates.find(template => template.id === qs('build-template')?.value) || {};
}

function renderBuildTemplates(preferredTemplate = '') {
    const select = qs('build-template');
    if (!select) return;
    const serverId = qs('build-server')?.value || '';
    const matching = buildTemplates.filter(template => !template.server_id || template.server_id === serverId);
    select.innerHTML = matching.length
        ? matching.map(template => `<option value="${esc(template.id)}">${esc(template.name || template.id)}</option>`).join('')
        : '<option value="">当前服务器无可用模板</option>';
    if (preferredTemplate && matching.some(template => template.id === preferredTemplate)) {
        select.value = preferredTemplate;
    }
    syncBuildTemplateHint();
}

function syncBuildTemplateHint() {
    const hint = qs('build-template-hint');
    if (!hint) return;
    const template = selectedBuildTemplate();
    if (!template.id) {
        hint.textContent = '模板限定初始化、编译超时和产物规则';
        return;
    }
    const defaultCommand = template.parameters_schema?.build_command?.default || template.command || '';
    const init = (template.init_commands || []).join(' → ');
    hint.textContent = [init, defaultCommand ? `默认 ${defaultCommand}` : ''].filter(Boolean).join('；');
}

function applyBuildTemplateDefaults() {
    const template = selectedBuildTemplate();
    const defaultCommand = template.parameters_schema?.build_command?.default;
    if (defaultCommand) setSelectValue('build-command', defaultCommand);
    syncBuildTemplateHint();
}

function syncBuildCommandTitle() {
    const command = qs('build-command');
    if (command) command.title = command.value || '';
}

function collectBuildPlan({forceBuild = false} = {}) {
    if (!forceBuild && qs('automation-flash-mode').value !== 'build') return null;
    const serverId = qs('build-server').value;
    const templateId = qs('build-template').value;
    const workspace = qs('build-workspace').value;
    const lunchTarget = qs('build-lunch-target').value;
    const buildCommand = qs('build-command').value.trim();
    if (!serverId || !templateId || !workspace) {
        throw new Error('请先选择编译服务器、模板和源码目录');
    }
    if (!lunchTarget || lunchOptionsContext !== buildSelectionContext(serverId, workspace)) {
        throw new Error('请先读取当前源码目录的 Lunch Target');
    }
    if (!buildCommand) throw new Error('请输入编译命令');
    const sdkSourceId = qs('build-sdk-source')?.value.trim() || '';
    const sdkRevision = qs('build-sdk-revision')?.value.trim() || '';
    const plan = {
        provider: 'ssh',
        server_id: serverId,
        template_id: templateId,
        parameters: {
            workspace,
            lunch_target: lunchTarget,
            build_command: buildCommand,
        },
    };
    if (sdkSourceId) {
        // SDK 绑定只放在构建顶层（sdk_source_id / sdk_revision），与
        // build 服务的 pin 链路字段对齐；parameters 仅保留模板参数。
        plan.sdk_source_id = sdkSourceId;
        if (sdkRevision) plan.sdk_revision = sdkRevision;
        const gerritPatch = collectGerritPatch();
        if (gerritPatch) plan.gerrit_patch = gerritPatch;
    }
    return plan;
}

// Gerrit 手动补丁：仅当选择已登记 SDK 来源并显式开启时生效；只提交
// 数字 Change 与 Patchset，commit SHA 由构建服务在服务端解析校验。
function gerritPatchActive() {
    const section = qs('gerrit-patch-section');
    return Boolean(section && !section.hidden && qs('build-gerrit-enabled')?.checked);
}

function collectGerritPatch() {
    if (!gerritPatchActive()) return null;
    const change = qs('build-gerrit-change').value.trim();
    const patchset = qs('build-gerrit-patchset').value.trim();
    if (!/^\d+$/.test(change) || !/^\d+$/.test(patchset)) {
        throw new Error('应用 Gerrit 补丁需要填写数字 Change 和 Patchset');
    }
    return {change_id: change, patchset};
}

async function resolveGerritPatchset() {
    if (this?.matches?.('button[data-busy-size]')) {
        return withActionButtonBusy(this, '查询中', () => resolveGerritPatchset());
    }
    const change = qs('build-gerrit-change').value.trim();
    const patchset = qs('build-gerrit-patchset').value.trim();
    if (!gerritPatchActive() || !/^\d+$/.test(change) || !/^\d+$/.test(patchset)) {
        setBuildFieldStatus('build-gerrit-patch-info', '请先填写数字 Change 和 Patchset', 'error');
        return;
    }
    setBuildFieldStatus('build-gerrit-patch-info', '正在查询 Gerrit…', 'loading');
    syncBuildSectionState();
    try {
        const data = await api('/api/automation/gerrit/patchset/resolve', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({change_id: change, patchset}),
        });
        // 返回期间用户可能切换 SDK 来源、关闭开关或修改输入：丢弃陈旧结果。
        const unchanged = gerritPatchActive()
            && qs('build-gerrit-change').value.trim() === change
            && qs('build-gerrit-patchset').value.trim() === patchset;
        if (!unchanged) return;
        setBuildFieldStatus('build-gerrit-patch-info', [
            data.project || '-', data.branch || '-', String(data.commit || '-').slice(0, 12),
        ].join(' · '), 'ready');
        if (data.patchset !== undefined && String(data.patchset) !== patchset) {
            toast(`Gerrit 返回 patchset ${data.patchset}，与输入不一致`);
        }
    } catch (error) {
        if (!gerritPatchActive()
            || qs('build-gerrit-change').value.trim() !== change
            || qs('build-gerrit-patchset').value.trim() !== patchset) return;
        setBuildFieldStatus('build-gerrit-patch-info', error.message, 'error');
    } finally {
        syncBuildSectionState();
    }
}

// 与 registeredWorkspaces 同一条过滤规则：来源必须与所选编译服务器
// （host/user/port）一致，且仓库根落在服务器 workspace_root 之内。
function registeredSdkSources(server = selectedBuildServer()) {
    const root = String(server.workspace_root || '').replace(/\/$/, '');
    if (!root || !server.host || !server.username) return [];
    return registeredBuildSources.filter(source => source.provider === 'ssh_git'
        && source.ssh_host === server.host && source.ssh_username === server.username
        && Number(source.ssh_port || 22) === Number(server.port || 22)
        && String(source.repo_root || '').startsWith(root + '/')
        && !String(source.repo_root).split('/').includes('..'));
}

function registeredWorkspaces(server) {
    return [...new Set(registeredSdkSources(server).map(source => source.repo_root))];
}

function renderSdkSourceOptions(preferredId = '') {
    const select = qs('build-sdk-source');
    if (!select) return;
    const workspace = qs('build-workspace').value;
    const preferred = String(preferredId || select.value || '');
    // 绑定必须与当前源码目录一致：目录 / 服务器切换后旧绑定立即失效，
    // 同时清掉随旧来源回填的 Revision，避免把上一棵源码树的 pin 带进新构建。
    const usable = registeredSdkSources()
        .filter(source => String(source.repo_root || '') === workspace);
    select.replaceChildren(new Option('不绑定 SDK 来源', ''),
        ...usable.map(source => new Option(`${source.source_id}（${source.repo_root}）`, source.source_id)));
    if (preferred && Array.from(select.options).some(option => option.value === preferred)) {
        select.value = preferred;
    } else if (usable.length === 1) {
        select.value = usable[0].source_id;
    } else {
        select.value = '';
    }
    if (select.value !== preferred) qs('build-sdk-revision').value = '';
    syncBuildSourceBindings();
    updateStepIndicators();
}

function onBuildSdkSourceChange() {
    const source = registeredSdkSources()
        .find(item => item.source_id === qs('build-sdk-source').value);
    // 切换来源时重新推导 Revision：有默认值回填默认值，否则清空，
    // 不残留上一个来源的 Revision。
    qs('build-sdk-revision').value = source?.default_revision ? String(source.default_revision) : '';
    syncBuildSourceBindings();
    invalidateRunPreflight();
    updateStepIndicators();
}

function syncBuildSourceBindings() {
    const sdkSourceId = qs('build-sdk-source')?.value.trim() || '';
    const status = qs('build-sdk-source-status');
    if (status) {
        status.textContent = sdkSourceId
            ? 'SDK 来源随构建任务透传；构建服务在编译前校验来源与 Revision'
            : '不绑定 SDK 来源；仍按源码目录与 Lunch Target 执行';
    }
    const section = qs('gerrit-patch-section');
    if (!section) return;
    section.hidden = !sdkSourceId;
    if (section.hidden && qs('build-gerrit-enabled')?.checked) {
        qs('build-gerrit-enabled').checked = false;
        syncGerritPatchInputs();
        invalidateRunPreflight();
    }
}

function syncGerritPatchInputs() {
    const enabled = Boolean(qs('build-gerrit-enabled')?.checked);
    qs('gerrit-patch-fields').hidden = !enabled;
    if (!enabled) {
        qs('build-gerrit-change').value = '';
        qs('build-gerrit-patchset').value = '';
        setBuildFieldStatus('build-gerrit-patch-info', '');
    }
}

function toggleGerritPatchInputs() {
    syncGerritPatchInputs();
    syncBuildSectionState();
    invalidateRunPreflight();
    updateStepIndicators();
}

function promptBuildPassword(serverId) {
    return ModalLifecycle.serialize('ats-build-password', String(serverId || ''),
        renderBuildPasswordPrompt, '');
}

function renderBuildPasswordPrompt() {
    return new Promise(resolve => {
        const focusOrigin = document.activeElement;
        const backdrop = document.createElement('div');
        backdrop.id = ModalLifecycle.nextId('ats-build-password');
        backdrop.className = 'modal password-backdrop show';
        backdrop.setAttribute('role', 'dialog');
        backdrop.setAttribute('aria-modal', 'true');
        backdrop.setAttribute('aria-labelledby', 'build-password-title');
        backdrop.innerHTML = `
            <div class="modal-content modal-xs password-dialog tech-dialog tech-dialog--build-password">${window.DialogFrameMarkup.perimeter}
                <div class="modal-header tech-dialog-header">${window.DialogFrameMarkup.headerRule}<div class="tech-title-group"><span class="tech-title-glyph" aria-hidden="true"><svg class="ui-icon" aria-hidden="true" focusable="false"><use href="/static/icons/ui.svg#lock"></use></svg></span><span class="tech-title-divider" aria-hidden="true"></span><h2 id="build-password-title" class="modal-title">编译服务器 SSH 密码</h2></div></div>
                <div class="modal-body">
                    <span class="password-input-wrap"><input id="build-password-input" type="password" autocomplete="current-password" placeholder="请输入密码"><button type="button" class="password-visibility-toggle" data-click="togglePasswordVisibility" data-r0="el" aria-controls="build-password-input" aria-label="显示密码" title="显示密码"></button></span>
                </div>
                <div class="modal-buttons tech-dialog-actions"><span class="tech-footer-decoration" aria-hidden="true"></span>
                    <button type="button" id="build-password-cancel">取消</button>
                    <button type="button" class="primary" id="build-password-ok">确认</button>
                </div>
            </div>
        `;
        ModalLifecycle.mount(backdrop);
        syncAutomationOverlayState();
        const input = backdrop.querySelector('#build-password-input');
        let settled = false;
        const finish = value => {
            if (settled) return;
            settled = true;
            backdrop.remove();
            syncAutomationOverlayState();
            if (focusOrigin && focusOrigin.isConnected && typeof focusOrigin.focus === 'function') {
                focusOrigin.focus({preventScroll: true});
            }
            resolve(value || '');
        };
        backdrop.addEventListener('click', event => {
            if (event.target === backdrop) finish('');
        });
        backdrop.querySelector('#build-password-cancel').onclick = () => finish('');
        backdrop.querySelector('#build-password-ok').onclick = () => finish(input.value);
        backdrop.addEventListener('keydown', event => {
            if (event.key === 'Escape') {
                event.preventDefault();
                event.stopPropagation();
                finish('');
            } else if (event.key === 'Enter' && event.target === input) {
                event.preventDefault();
                finish(input.value);
            } else {
                ModalLifecycle.trapFocus(event, backdrop, 'button, input');
            }
        });
        input.focus();
    });
}

async function getBuildPassword(serverId) {
    const server = buildServers.find(item => item.id === serverId);
    if (server?.auth?.type === 'env_password') return '';
    if (buildPasswordCache[serverId]) return buildPasswordCache[serverId];
    const password = await promptBuildPassword(serverId);
    if (password) buildPasswordCache[serverId] = password;
    return password;
}

function selectedBuildServer() {
    return buildServers.find(s => s.id === qs('build-server').value) || {};
}

function buildSelectionContext(serverId = qs('build-server')?.value, workspace = qs('build-workspace')?.value) {
    return `${String(serverId || '')}\n${String(workspace || '')}`;
}

function setBuildFieldStatus(id, message, state = '') {
    const element = qs(id);
    if (!element) return;
    element.textContent = message;
    element.className = `field-status${state ? ` ${state}` : ''}`;
}

function setBuildControlBusy(id, busy) {
    const element = qs(id);
    if (!element) return;
    element.dataset.loading = busy ? 'true' : 'false';
}

function syncBuildSectionState() {
    const enabled = qs('automation-flash-mode').value === 'build';
    qs('automation-build-fields')?.classList.toggle('is-disabled', !enabled);
    const server = qs('build-server');
    const template = qs('build-template');
    const workspace = qs('build-workspace');
    const command = qs('build-command');
    const lunch = qs('build-lunch-target');
    if (server) server.disabled = !enabled || !Array.from(server.options).some(option => option.value);
    if (template) template.disabled = !enabled || !Array.from(template.options).some(option => option.value);
    if (workspace) workspace.disabled = !enabled || !Array.from(workspace.options).some(option => option.value);
    if (command) command.disabled = !enabled;
    if (lunch) {
        const scoped = lunchOptionsContext === buildSelectionContext();
        lunch.disabled = !enabled || !scoped || !Array.from(lunch.options).some(option => option.value);
    }
    const workspaceRefresh = qs('build-workspace-refresh');
    if (workspaceRefresh) {
        workspaceRefresh.disabled = !enabled || !server?.value || workspaceRefresh.dataset.loading === 'true';
    }
    const lunchRefresh = qs('build-lunch-refresh');
    if (lunchRefresh) {
        lunchRefresh.disabled = !enabled || !workspace?.value || lunchRefresh.dataset.loading === 'true';
    }
    const sdkSource = qs('build-sdk-source');
    const sdkRevision = qs('build-sdk-revision');
    const hasSdkSource = Boolean(sdkSource?.value);
    if (sdkSource) sdkSource.disabled = !enabled || !Array.from(sdkSource.options).some(option => option.value);
    if (sdkRevision) sdkRevision.disabled = !enabled || !hasSdkSource;
    const gerritEnabled = qs('build-gerrit-enabled');
    const gerritActive = !enabled || !hasSdkSource ? false : Boolean(gerritEnabled?.checked);
    if (gerritEnabled) gerritEnabled.disabled = !enabled || !hasSdkSource;
    for (const id of ['build-gerrit-change', 'build-gerrit-patchset']) {
        const input = qs(id);
        if (input) input.disabled = !gerritActive;
    }
    const gerritResolve = document.querySelector('[data-click="resolveGerritPatchset"]');
    if (gerritResolve) gerritResolve.disabled = !gerritActive;
    const compileButton = document.querySelector('.build-panel-actions [data-click="compileAndJump"]');
    if (compileButton) {
        const patchActive = !enabled ? false : gerritPatchActive();
        compileButton.disabled = patchActive;
        compileButton.title = patchActive
            ? '已开启 Gerrit 补丁：独立编译不会检出补丁，请通过「预检并启动」创建任务'
            : '只创建独立构建任务，不会继续烧写和测试';
    }
    updateStepIndicators();
}

function syncArtifactMode() {
    const artifact = qs('automation-artifact')?.value.trim() || '';
    const hint = qs('artifact-mode-hint');
    if (hint) {
        hint.textContent = artifact
            ? '本次运行将直接使用已有固件，源码编译参数已隐藏'
            : '留空时按下方参数从源码编译；填写后直接使用该固件';
        hint.classList.toggle('ready', Boolean(artifact));
    }
    const buildSection = qs('build-config-section');
    if (buildSection) buildSection.hidden = qs('automation-flash-mode').value !== 'build';
    syncBuildSectionState();
    invalidateRunPreflight();
    updateStepIndicators();
}

function currentFlashMode() {
    return qs('automation-flash-mode')?.value === 'skip' ? 'skip' : 'firmware';
}

function handleFlashModeChange({invalidate = true} = {}) {
    const skip = currentFlashMode() === 'skip';
    const fields = document.querySelector('.create-fields');
    if (fields) fields.dataset.flashMode = skip ? 'skip' : 'firmware';
    const buildPanel = document.querySelector('.build-panel');
    if (buildPanel) buildPanel.hidden = skip;
    const hint = qs('flash-mode-hint');
    if (hint) {
        hint.textContent = skip
            ? '仅测试不会编译或烧写固件，可选择多台设备'
            : '烧写模式只允许选择 1 台本地 USB / USB-IP 设备';
        hint.classList.toggle('ready', skip);
    }
    const artifact = qs('automation-artifact');
    if (artifact) artifact.disabled = qs('automation-flash-mode').value !== 'firmware';
    const artifactRow = document.querySelector('[data-firmware-input]');
    if (artifactRow) artifactRow.hidden = qs('automation-flash-mode').value !== 'firmware';
    const buildSection = qs('build-config-section');
    if (buildSection) buildSection.hidden = qs('automation-flash-mode').value !== 'build';
    const compile = document.querySelector('.build-panel-actions');
    if (compile) compile.hidden = qs('automation-flash-mode').value !== 'build' || atsReturnToPlanEditor;
    qs('automation-aoa-caption').textContent = skip ? 'AOA 恢复（可选）' : '烧写后 AOA 恢复（仅 ADB 不可用时）';
    const label = qs('device-selection-label');
    if (label) label.textContent = skip ? '目标设备（可多选）' : '目标设备（烧写模式限选 1 台）';
    document.querySelectorAll('#automation-device-list input[type="checkbox"]').forEach(input => {
        const baseDisabled = input.dataset.baseDisabled === 'true';
        const flashUnsupported = !skip && input.dataset.transport === 'adb_proxy';
        input.disabled = baseDisabled || flashUnsupported;
        input.closest('.checkbox-item')?.classList.toggle('muted', input.disabled);
        if (input.disabled) input.checked = false;
    });
    if (!skip) {
        const checked = Array.from(document.querySelectorAll(
            '#automation-device-list input[type="checkbox"]:checked'
        ));
        checked.slice(1).forEach(input => { input.checked = false; });
    }
    syncBuildSectionState();
    syncAoaReplayState();
    syncAutomationWorkspaceSelection();
    if (invalidate) invalidateRunPreflight();
    updateStepIndicators();
}

function handleDeviceSelection(input) {
    if (currentFlashMode() !== 'skip' && input?.checked) {
        document.querySelectorAll('#automation-device-list input[type="checkbox"]:checked')
            .forEach(item => { if (item !== input) item.checked = false; });
    }
    syncAutomationWorkspaceSelection();
    invalidateRunPreflight();
    updateStepIndicators();
}

function runFormSignature() {
    const checked = Array.from(document.querySelectorAll(
        '#automation-device-list input[type="checkbox"]:checked'
    )).map(input => input.value);
    return JSON.stringify({
        executionOptions: ['automation-shard-count', 'automation-queue-timeout', 'automation-execution-timeout', 'automation-idle-timeout', 'automation-selector-count', ...['product', 'variant', 'build_id', 'android_version', 'board', 'serial_prefix'].map(key => 'automation-selector-' + key)].map(id => qs(id)?.value),
        preparations: atsPreparationOrder,
        maxRetries: qs('automation-max-retries')?.value || '0',
        retryDelay: qs('automation-retry-delay')?.value || '60',
        profile: qs('automation-profile')?.value || '',
        flash: currentFlashMode(), artifact: qs('automation-artifact')?.value.trim() || '',
        server: qs('build-server')?.value || '', template: qs('build-template')?.value || '',
        workspace: qs('build-workspace')?.value || '', lunch: qs('build-lunch-target')?.value || '',
        command: qs('build-command')?.value || '', worker: selectedWorkerId(), devices: checked,
        sdkSource: qs('build-sdk-source')?.value || '', sdkRevision: qs('build-sdk-revision')?.value.trim() || '',
        gerritPatch: gerritPatchActive()
            ? `${qs('build-gerrit-change')?.value.trim() || ''}/${qs('build-gerrit-patchset')?.value.trim() || ''}` : '',
        type: qs('automation-test-type')?.value || '', suite: qs('automation-test-suite')?.value || '',
        wifiSsid: qs('automation-wifi-ssid').value,
        aoaProfile: qs('automation-aoa-profile').value, aoaWait: qs('automation-aoa-wait').value,
        aoaReplay: qs('automation-aoa-replay')?.checked === true,
        testMode: qs('automation-test-mode').value, retryDir: qs('automation-retry-dir').value.trim(),
        module: qs('automation-test-module')?.value.trim() || '', extra: qs('automation-test-plan')?.value.trim() || '',
    });
}

function invalidateRunPreflight(message = '参数已变更，请重新预检') {
    if (!lastPreflightSignature && !lastPreflightData) return;
    lastPreflightSignature = '';
    lastPreflightData = null;
    const result = qs('automation-preflight');
    if (result) {
        result.className = 'preflight-result idle';
        result.innerHTML = `<strong>需要重新预检</strong><span>${esc(message)}</span>`;
    }
    updateStepIndicators();
}

function updateStepIndicators() {
    const step1 = qs('step-1');
    const step2 = qs('step-2');
    const step3 = qs('step-3');
    if (step1) step1.classList.toggle('done', Boolean(qs('automation-profile')?.options.length));
    if (step2) {
        const hasArtifact = Boolean(qs('automation-artifact')?.value.trim());
        const hasBuildParams = qs('build-server')?.value && qs('build-template')?.value
            && qs('build-workspace')?.value && qs('build-lunch-target')?.value
            && qs('build-command')?.value.trim();
        step2.classList.toggle('done', currentFlashMode() === 'skip' || hasArtifact || Boolean(hasBuildParams));
    }
    if (step3) step3.classList.toggle('done', Boolean(selectedWorkerId()));
    const step4 = qs('step-4');
    if (step4) step4.classList.toggle('done', Boolean(
        lastPreflightData?.ready && lastPreflightSignature === runFormSignature()
    ));
}

function renderBuildWorkspaces(items, preferredWorkspace = '') {
    const server = selectedBuildServer();
    const root = String(server.workspace_root || '').replace(/\/$/, '');
    const options = (items || []).map(name => {
        const value = name.startsWith('/') ? name : `${root}/${name}`;
        return `<option value="${esc(value)}">${esc(name)}</option>`;
    });
    const select = qs('build-workspace');
    select.innerHTML = options.length ? options.join('') : '<option value="">请先扫描源码目录</option>';
    const preferred = String(preferredWorkspace || pendingBuildWorkspace || '');
    if (preferred && Array.from(select.options).some(option => option.value === preferred)) {
        select.value = preferred;
    }
    syncBuildSectionState();
    updateStepIndicators();
}

function renderLunchOptions(items, preferredTarget = '') {
    const select = qs('build-lunch-target');
    select.innerHTML = (items || []).length
        ? items.map(item => `<option value="${esc(item)}">${esc(item)}</option>`).join('')
        : '<option value="">尚未读取 Lunch Target</option>';
    const preferred = String(preferredTarget || '');
    if (preferred && Array.from(select.options).some(option => option.value === preferred)) {
        select.value = preferred;
    }
    syncBuildSectionState();
    updateStepIndicators();
}

function invalidateLunchOptions(message = '选择源码目录后自动读取该目录的 Lunch Target') {
    lunchDiscoveryRequest += 1;
    lunchOptionsContext = '';
    setBuildControlBusy('build-lunch-refresh', false);
    renderLunchOptions([]);
    setBuildFieldStatus('build-lunch-status', message);
}

async function handleBuildServerChange() {
    invalidateRunPreflight();
    workspaceDiscoveryRequest += 1;
    renderBuildTemplates();
    applyBuildTemplateDefaults();
    const registered = registeredWorkspaces(selectedBuildServer());
    renderBuildWorkspaces(registered);
    renderSdkSourceOptions();
    invalidateLunchOptions();
    if (registered.length) {
        setBuildFieldStatus('build-workspace-status', `已复用 ${registered.length} 个 SDK 配置源码目录`, 'ready');
        await handleBuildWorkspaceChange();
    } else {
        setBuildFieldStatus('build-workspace-status', '正在扫描所选服务器的源码目录…', 'loading');
        await refreshBuildWorkspaces();
    }
}

async function handleBuildWorkspaceChange() {
    invalidateRunPreflight();
    renderSdkSourceOptions();
    invalidateLunchOptions('正在读取所选源码目录的 Lunch Target…');
    if (qs('build-workspace').value) await refreshLunchOptions({silent: true});
}

async function refreshBuildWorkspaces() {
    const serverId = qs('build-server').value;
    if (!serverId) {
        toast('请先选择编译服务器');
        return;
    }
    const requestId = ++workspaceDiscoveryRequest;
    const preferredWorkspace = qs('build-workspace').value || pendingBuildWorkspace;
    setBuildControlBusy('build-workspace-refresh', true);
    setBuildFieldStatus('build-workspace-status', '正在扫描源码目录…', 'loading');
    syncBuildSectionState();
    try {
        const password = await getBuildPassword(serverId);
        const data = await api('/api/build/discover/workspaces', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({server_id: serverId, server_password: password}),
        });
        if (requestId !== workspaceDiscoveryRequest || serverId !== qs('build-server').value) return;
        const items = [...new Set([...(data.items || []), ...registeredWorkspaces(selectedBuildServer())])];
        renderBuildWorkspaces(items, preferredWorkspace);
        invalidateLunchOptions();
        setBuildFieldStatus(
            'build-workspace-status',
            items.length ? `已在当前服务器发现 ${items.length} 个源码目录` : '当前服务器未发现源码目录',
            items.length ? 'ready' : 'error',
        );
        if (qs('build-workspace').value) {
            await refreshLunchOptions({silent: true, preferredTarget: pendingBuildLunchTarget});
        }
        toast(`已刷新 ${items.length} 个源码目录`);
    } catch (err) {
        if (requestId !== workspaceDiscoveryRequest) return;
        setBuildFieldStatus('build-workspace-status', err.message, 'error');
        toast(err.message);
    } finally {
        if (requestId === workspaceDiscoveryRequest) {
            setBuildControlBusy('build-workspace-refresh', false);
            syncBuildSectionState();
        }
    }
}

async function refreshLunchOptions({silent = false, preferredTarget = '', forceRefresh = false} = {}) {
    const serverId = qs('build-server').value;
    const workspace = qs('build-workspace').value;
    if (!workspace) {
        toast('请先选择源码目录');
        return;
    }
    const context = buildSelectionContext(serverId, workspace);
    const previousTarget = qs('build-lunch-target').value;
    const requestId = ++lunchDiscoveryRequest;
    lunchOptionsContext = '';
    setBuildControlBusy('build-lunch-refresh', true);
    renderLunchOptions([]);
    setBuildFieldStatus('build-lunch-status', `正在从 ${workspace} 读取…`, 'loading');
    syncBuildSectionState();
    try {
        const password = await getBuildPassword(serverId);
        const data = await api('/api/build/discover/lunch-options', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                server_id: serverId,
                workspace,
                server_password: password,
                force_refresh: forceRefresh,
            }),
        });
        if (requestId !== lunchDiscoveryRequest || context !== buildSelectionContext()) return;
        const items = data.items || [];
        lunchOptionsContext = context;
        renderLunchOptions(items, preferredTarget || previousTarget || pendingBuildLunchTarget);
        setBuildFieldStatus(
            'build-lunch-status',
            items.length
                ? `已从当前源码树发现 ${items.length} 个 Lunch Target`
                : `${workspace} 中未发现 Lunch Target`,
            items.length ? 'ready' : 'error',
        );
        if (!silent) toast(`已从 ${workspace} 读取 ${items.length} 个 Lunch Target`);
    } catch (err) {
        if (requestId !== lunchDiscoveryRequest) return;
        lunchOptionsContext = '';
        renderLunchOptions([]);
        setBuildFieldStatus('build-lunch-status', err.message, 'error');
        toast(err.message);
    } finally {
        if (requestId === lunchDiscoveryRequest) {
            setBuildControlBusy('build-lunch-refresh', false);
            syncBuildSectionState();
        }
    }
}
