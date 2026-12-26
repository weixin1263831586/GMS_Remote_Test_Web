// Automation page build-config chunk; loaded by page.html in dependency order.
async function openRunAnalysis(event, runId) {
    event?.stopPropagation?.();
    const run = await resolveReportRun(runId);
    if (!run?.report_timestamp) return;
    const context = atsRunNavigationContext(run);
    if (typeof window.parent?.analyzeReport === 'function') {
        window.GmsEmbeddedWorkspace?.update(context);
        window.parent.analyzeReport(run.report_timestamp, run.report_id || '');
        return;
    }
    window.GmsEmbeddedWorkspace?.navigate('report-analysis', context);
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
        elevation: '执行自动工坊管理操作', ...options, requireSuccess: true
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
    atsStageRetryConfiguration = data.stage_retry_configuration || {};
    refreshHistoryFilterOptions();
    const select = qs('automation-profile');
    const firstLoad = select.dataset.loaded !== 'true';
    const previous = select.value;
    select.replaceChildren(new Option('手动配置（不使用模板）', ''),
        ...atsProfiles.map(profile => new Option(profile.name || profile.id, profile.id)));
    select.value = atsProfiles.some(profile => profile.id === previous) ? previous : '';
    select.dataset.loaded = 'true';
    select.onchange = applySelectedProfile;
    if (firstLoad) {
        renderStageRetryFields({});
        renderSelectedProfileSummary({});
        syncRetryReportFields();
    } else if (previous && !select.value) {
        applySelectedProfile();
    }
}

// Resolve saved references into concrete choices; never silently turn a
// missing or legacy inline replay into an off selection.
function selectAoaReference(select, reference, unavailableLabel) {
    const value = String(reference);
    const options = Array.from(select.options);
    const exact = options.find(option => option.value === value);
    const names = options.filter(option => !option.disabled && option.textContent === value);
    const match = exact || (names.length === 1 ? names[0] : null);
    if (match) {
        select.value = match.value;
        return !match.disabled;
    }
    const missing = new Option(unavailableLabel, value);
    missing.disabled = true;
    select.add(missing);
    select.value = value;
    return false;
}

async function loadAoaProfiles({signal} = {}) {
    return withAtsRead('aoa-profiles', signal, async current => {
        const result = await window.GmsApi.requestJson('/api/devices/aoa/profiles', {
            signal: current, requireSuccess: true
        });
        const data = result.data ?? result;
        if (current.aborted) return false;
        const select = qs('automation-aoa-profile');
        const selected = select.value || 'off';
        const profiles = data.profiles || [];
        const optionsFor = stage => profiles.filter(profile =>
            (profile.recovery_stages || []).includes(stage))
            .map(profile => new Option(profile.name || profile.id, profile.id));
        select.replaceChildren(new Option('不执行 AOA', 'off'), ...optionsFor('firmware_wizard'));
        if (!selectAoaReference(select, selected, '原固件 AOA 配置不可用，请重新选择')) {
            invalidateRunPreflight('AOA 配置已变更，请重新选择');
        }
        const partition = qs('automation-gsi-recovery-profile');
        const previous = partition.value;
        partition.replaceChildren(new Option('不执行 AOA（仅检测 ADB）', ''), ...optionsFor('gsi_launcher'));
        if (!selectAoaReference(partition, previous, '原 GSI AOA 配置不可用，请重新选择')) {
            invalidateRunPreflight('GSI AOA 配置已变更，请重新选择');
        }
        syncAoaReplayState();
    });
}

// 「烧写后必须回放」只在烧写流程 + 明确选择有效 AOA 配置时可用；
// 关闭或跳过烧写时清空；待验证的旧脚本保持配置但禁止提交。
function syncAoaReplayState() {
    const input = qs('automation-aoa-replay');
    if (!input) return;
    const select = qs('automation-aoa-profile');
    const aoa = select.value;
    const configured = Boolean(aoa) && aoa !== 'off' && !select.selectedOptions[0]?.disabled;
    const wait = qs('automation-aoa-wait');
    if (wait) {
        // 与 Wi-Fi SSID 同一规范：保持可见布局（24px 紧凑控件），仅在
        // AOA 不执行或未选择配置时禁用，避免隐藏字段破坏设备步骤的网格。
        wait.disabled = !configured;
    }
    const enabled = currentFlashMode() !== 'skip' && configured;
    input.disabled = !enabled;
    qs('automation-aoa-replay-field').hidden = !enabled;
    if (currentFlashMode() === 'skip' || !aoa || aoa === 'off') input.value = 'auto';
}

function onAoaProfileChange() {
    syncAoaReplayState();
    invalidateRunPreflight();
}

function onAoaReplayChange() {
    invalidateRunPreflight();
}

let workflowWifiGeneration = 0;

function populateWorkflowWifiOptions(profiles) {
    const datalist = qs('automation-wifi-ssid-options');
    if (!datalist) return;
    const list = Array.isArray(profiles) ? profiles : [];
    const seen = new Set();
    datalist.replaceChildren();
    list.forEach(item => {
        const ssid = String((item && typeof item === 'object' ? item.ssid : item) || '').trim();
        if (!ssid || seen.has(ssid)) return;
        seen.add(ssid);
        const option = document.createElement('option');
        option.value = ssid;
        if (item && typeof item === 'object') {
            const tags = [];
            if (item.is_default) tags.push('默认');
            else if (item.source === 'history') tags.push('历史');
            if (item.has_password) tags.push('已存密码');
            if (tags.length) option.label = `${ssid} (${tags.join(' · ')})`;
        }
        datalist.appendChild(option);
    });
}

async function loadWorkflowWifiProfiles() {
    try {
        const result = await window.GmsApi.requestJson('/api/config/client', {method: 'GET', cache: 'no-store', page: 'automation'});
        const profiles = Array.isArray(result.wifi_profiles) ? result.wifi_profiles : [];
        if (profiles.length) {
            populateWorkflowWifiOptions(profiles);
        } else if (result.wifi && result.wifi.ssid) {
            populateWorkflowWifiOptions([{...result.wifi, is_default: true}]);
        }
        return result;
    } catch (_) {
        return null;
    }
}

function syncWorkflowWifiState() {
    const verified = qs('automation-wifi-enabled').checked;
    qs('automation-wifi-ssid').disabled = !verified;
    const legacy = qs('automation-preparations').querySelector('input[value="wifi_on"]');
    legacy.disabled = verified;
    if (verified && legacy.checked) {
        legacy.checked = false;
        atsPreparationOrder = atsPreparationOrder.filter(action => action !== 'wifi_on');
        renderPreparationOrder();
    }
    syncStageRetryVisibility();
}

function onWorkflowWifiChange() {
    workflowWifiGeneration += 1;
    syncWorkflowWifiState();
    if (qs('automation-wifi-enabled').checked) {
        loadWorkflowWifiProfiles();
    }
    invalidateRunPreflight();
}

async function useDefaultWorkflowWifi() {
    const field = qs('automation-wifi-ssid');
    const initialValue = field.value;
    const generation = ++workflowWifiGeneration;
    try {
        // The shared client configuration is intentionally password-free.
        // Preflight and the Worker action resolve the configured credential server-side.
        const result = await window.GmsApi.requestJson('/api/config/client', {method: 'GET', cache: 'no-store', page: 'automation'});
        const profiles = Array.isArray(result.wifi_profiles) ? result.wifi_profiles : [];
        if (profiles.length) {
            populateWorkflowWifiOptions(profiles);
        } else if (result.wifi && result.wifi.ssid) {
            populateWorkflowWifiOptions([{...result.wifi, is_default: true}]);
        }
        const wifi = result.wifi || {};
        const preferredSsid = wifi.ssid || (profiles[0] && profiles[0].ssid) || '';
        if (!preferredSsid) throw new Error('测试界面尚未配置默认 Wi-Fi');
        if (generation !== workflowWifiGeneration || !qs('workflow-pane-create').classList.contains('show') || field.value !== initialValue) return;
        field.value = preferredSsid;
        qs('automation-wifi-enabled').checked = true;
        syncWorkflowWifiState();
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
    syncGerritMatchVisibility();
    clearDryrunResult();
    if (!summary) return;
    if (!profile?.id) {
        summary.textContent = '未加载模板，按手动配置执行';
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
}

function syncGerritMatchVisibility() {
    const panel = document.querySelector('.profile-dryrun');
    if (!panel) return;
    const visible = qs('automation-flash-mode').value === 'build' && Boolean(selectedProfile().id);
    panel.hidden = !visible;
    if (!visible) {
        panel.open = false;
        renderDryrunLinks();
    }
}

function applySelectedProfile({resetFirmwareSource = false} = {}) {
    const profile = selectedProfile();
    invalidateBuildDirectoryReads();
    if (resetFirmwareSource) {
        qs('automation-firmware-source').value = 'direct';
        qs('automation-firmware-share').replaceChildren(new Option('请加载授权分享', ''));
        qs('automation-artifact').value = '';
    }
    syncFirmwareSourceFields();
    const partition = profile.test_plan?.gsi || {};
    const hasPartition = Boolean(profile.test_plan?.gsi);
    const hasSystem = Boolean(partition.system_path);
    const hasVendor = Boolean(partition.vendor_from_build || partition.vendor_path);
    qs('automation-gsi-enabled').checked = hasPartition;
    if (qs('automation-gsi-system-enabled')) qs('automation-gsi-system-enabled').checked = hasSystem;
    if (qs('automation-gsi-vendor-enabled')) qs('automation-gsi-vendor-enabled').checked = hasVendor;
    if (qs('automation-gsi-vendor')) {
        qs('automation-gsi-vendor').value = partition.vendor_path || '';
        delete qs('automation-gsi-vendor').dataset.autoDerived;
    }
    setPartitionPresetValue(!hasPartition ? 'none'
        : (hasSystem && hasVendor) ? 'vts'
        : hasSystem ? 'cts_on_gsi'
        : hasVendor ? 'gts_root' : 'custom');
    qs('automation-gsi-system').value = partition.system_path || '';
    qs('automation-gsi-gki').checked = partition.gki !== false;
    const recoverySelect = qs('automation-gsi-recovery-profile');
    const recoveryId = partition.recovery_profile || '';
    selectAoaReference(recoverySelect, recoveryId, 'GSI AOA 配置待验证，请重新选择');
    setBootloaderValue(profile.test_plan?.bootloader || 'keep');
    syncPartitionFields({invalidate: false});
    workflowWifiGeneration += 1;
    invalidateAutomationFirmwarePicker();
    qs('automation-wifi-ssid').value = profile.test_plan?.wifi?.ssid || '';
    qs('automation-wifi-enabled').checked = Boolean(qs('automation-wifi-ssid').value);
    syncWorkflowWifiState();
    renderStageRetryFields(profile.test_plan?.stage_retries || {});
    // Loading a saved plan populates the visible controls once, not an
    // implicit inheritance option that can later override the user's choice.
    const savedAoa = profile.test_plan?.aoa;
    const aoaEnabled = savedAoa?.mode === 'user_build_recovery';
    const aoaReference = aoaEnabled ? (savedAoa.profile_id || savedAoa.profile || '') : 'off';
    selectAoaReference(qs('automation-aoa-profile'), aoaReference, '原固件 AOA 配置待验证，请重新选择');
    qs('automation-aoa-wait').value = aoaEnabled ? (savedAoa.wait_adb_seconds ?? 60) : 60;
    qs('automation-aoa-replay').value = aoaEnabled && savedAoa.run_when_adb_online ? 'always' : 'auto';
    qs('automation-test-mode').value = '';
    atsReads.cancel('retry-reports');
    atsReads.cancel('retry-report-options');
    setRetryReportSelectValue(profile.test_plan?.retry_dir || '');
    qs('automation-retry-source').value = JSON.stringify({
        worker_id: profile.test_plan?.worker_id || '',
        suite_path: profile.test_plan?.test_suite || '',
    });
    qs('automation-max-retries').value = profile.test_plan?.retry_policy?.max_retries ?? 0;
    qs('automation-retry-delay').value = profile.test_plan?.retry_policy?.delay_seconds ?? 60;
    syncAutoRetryState();
    for (const [id, key] of Object.entries({'automation-shard-count': 'shard_count', 'automation-execution-timeout': 'execution_timeout_seconds', 'automation-idle-timeout': 'output_idle_timeout_seconds'})) {
        qs(id).value = profile.test_plan?.[key] || 0;
    }
    qs('automation-preparations').querySelectorAll('input').forEach(input => {
        input.checked = (profile.test_plan?.preparations || []).includes(input.value);
    });
    atsPreparationOrder = [...(profile.test_plan?.preparations || [])];
    syncWorkflowWifiState();
    renderPreparationOrder();
    const selector = profile.device_selector || profile.test_plan?.device_selector || {};
    qs('automation-selector-count').value = selector.min_count || 1;
    for (const key of ['product', 'variant', 'build_id', 'android_version', 'board', 'serial_prefix']) qs(`automation-selector-${key}`).value = selector[key] || '';
    renderSelectedProfileSummary(profile);
    if (!profile.id) {
        pendingBuildWorkspace = '';
        pendingBuildLunchTarget = '';
        qs('build-server').selectedIndex = buildServers.length ? 0 : -1;
        renderBuildTemplates();
        qs('build-command').value = '';
        applyBuildTemplateDefaults();
        discoveredBuildWorkspaces = [];
        renderSdkSourceOptions({reset: true, allowDefault: true});
        qs('build-gerrit-enabled').checked = false;
        if (qs('build-gerrit-keep')) qs('build-gerrit-keep').checked = true;
        syncGerritPatchInputs();
        invalidateLunchOptions();
        qs('automation-test-type').value = 'CTS';
        qs('automation-test-module').value = '';
        qs('automation-test-case').value = '';
        qs('automation-test-mode').value = 'normal';
        renderSuiteOptions();
        syncGerritMatchVisibility();
        syncArtifactMode();
        syncBuildSectionState();
        syncAoaReplayState();
        syncRetryReportFields();
        invalidateRunPreflight();
        void ensureBuildLunchOptions();
        return;
    }
    const build = profile.build || {};
    const parameters = build.parameters || {};
    pendingBuildWorkspace = String(parameters.workspace || '');
    pendingBuildLunchTarget = String(parameters.lunch_target || '');
    setSelectValue('build-server', build.server_id);
    renderBuildTemplates(build.template_id);
    discoveredBuildWorkspaces = !build.sdk_source_id && authorizedBuildWorkspace(pendingBuildWorkspace)
        ? [pendingBuildWorkspace] : [];
    renderSdkSourceOptions({
        preferredId: build.sdk_source_id || '',
        preferredWorkspace: pendingBuildWorkspace,
        reset: true,
        allowDefault: !build.sdk_source_id && !pendingBuildWorkspace,
    });
    if (selectedBuildSourceId() === build.sdk_source_id && selectedBuildWorkspace() === pendingBuildWorkspace) {
        buildRevisionOverride = String(build.sdk_revision || '');
    }
    const savedPatches = [build.gerrit_patch].flat().filter(Boolean);
    qs('build-gerrit-enabled').checked = Boolean(savedPatches.length && selectedBuildSourceId());
    if (qs('build-gerrit-keep')) qs('build-gerrit-keep').checked = build.gerrit_keep_patch !== false;
    resetBuildGerritRows(qs('build-gerrit-enabled').checked ? savedPatches : []);
    syncGerritPatchInputs();
    invalidateLunchOptions(pendingBuildLunchTarget
        ? `请读取源码目录，确认 Profile 中的 ${pendingBuildLunchTarget} 是否可用`
        : '选择源码目录后自动读取该目录的 Lunch Target');
    setSelectValue('build-command', parameters.build_command);
    setBuildCleanMode(parameters.clean_mode || 'incremental');
    setBuildArchitecture(parameters.build_architecture || 'single_sdk');
    grfConfigExtra = parameters.grf_config && typeof parameters.grf_config === 'object' ? {...parameters.grf_config} : {};
    if (qs('build-vendor-workspace')) qs('build-vendor-workspace').value = parameters.vendor_workspace || grfConfigExtra.Android_VENDOR_SDK || '';
    if (qs('build-vendor-lunch-target')) qs('build-vendor-lunch-target').value = parameters.vendor_lunch_target || grfConfigExtra.vendor_lunch || '';
    const profileSystemLunch = parameters.build_architecture === 'grf_ssi' ? (parameters.lunch_target || grfConfigExtra.system_lunch || '') : '';
    if (qs('build-system-lunch-input')) qs('build-system-lunch-input').value = profileSystemLunch;
    if (profileSystemLunch) ensureSystemLunchOption(profileSystemLunch);
    renderVendorLunchOptions(vendorLunchOptions, qs('build-vendor-lunch-target')?.value || '');
    updateGrfConfigStatusFromExtra();
    syncBuildArchitectureFields({invalidate: false});
    renderBuildEnvironment(parameters.environment || {});
    syncBuildSectionState();

    const testPlan = profile.test_plan || {};
    // The operator's firmware preparation choice owns the execution mode.
    // Profiles supply defaults, not a different firmware source.
    setSelectValue('automation-test-type', normalizeTestType(testPlan.test_type));
    renderSuiteOptions(testPlan.test_suite);
    qs('automation-test-module').value = testPlan.test_module || (testPlan.modules || [])[0] || '';
    qs('automation-test-case').value = testPlan.test_case || '';
    handleFlashModeChange({invalidate: false});
    syncRetryReportFields();
    invalidateRunPreflight();
    updateStepIndicators();
}

let registeredBuildSources = [];
// The SDK dropdown owns the selected source and workspace. Legacy authorized
// directories are compatibility choices in the same dropdown, not another form.
let discoveredBuildWorkspaces = [];
let buildRevisionOverride = '';
async function refreshRegisteredBuildWorkspaces({signal} = {}) {
    return withAtsRead('registered-build-sources', signal, readRegisteredBuildWorkspaces);
}

async function readRegisteredBuildWorkspaces(signal) {
    const sources = await api('/api/sdk/manage/sources', {signal});
    if (signal.aborted) return false;
    const previousRevision = selectedBuildRevision();
    registeredBuildSources = Array.isArray(sources?.sources) ? sources.sources : [];
    renderSdkSourceOptions();
    if (previousRevision !== selectedBuildRevision()) invalidateRunPreflight();
    void ensureBuildLunchOptions();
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
    discoveredBuildWorkspaces = [];
    renderSdkSourceOptions({reset: true, allowDefault: true});
    qs('build-server').onchange = handleBuildServerChange;
    qs('build-sdk-source').onchange = onBuildSdkSourceChange;
    qs('build-template').onchange = () => {
        applyBuildTemplateDefaults();
        invalidateRunPreflight();
        updateStepIndicators();
    };
    qs('build-environment-fields').oninput = () => {
        syncBuildEnvironmentChoices();
        persistBuildEnvironmentDraft();
        invalidateRunPreflight();
    };
    qs('build-command').oninput = () => {
        syncBuildCommandTitle();
        invalidateRunPreflight();
    };
    syncBuildCommandTitle();
    syncArtifactMode();
    syncBuildSectionState();
    void ensureBuildLunchOptions();
}

function selectedBuildTemplate() {
    return buildTemplates.find(template => template.id === qs('build-template')?.value) || {};
}

function renderBuildTemplates(preferredTemplate = '') {
    const select = qs('build-template');
    if (!select) return;
    const serverId = qs('build-server')?.value || '';
    const matching = buildTemplates.filter(template => !template.server_id || template.server_id === serverId);
    const unavailablePreferred = Boolean(preferredTemplate && !matching.some(template => template.id === preferredTemplate));
    select.replaceChildren(
        ...(!matching.length || unavailablePreferred ? [new Option(matching.length
            ? '原编译模板不可用，请重新选择' : '当前服务器无可用模板', '')] : []),
        ...matching.map(template => new Option(template.name || template.id, template.id))
    );
    if (preferredTemplate && !unavailablePreferred) select.value = preferredTemplate;
    // Prefer the existing authorized RK default; an explicit profile still wins.
    const canonical = matching.find(template => template.id === 'rk-android-build');
    if (!preferredTemplate && canonical) select.value = canonical.id;
    // Keep the exceptional chooser when the configuration is genuinely ambiguous.
    qs('build-template-field').hidden = !unavailablePreferred &&
        (matching.length === 1 || Boolean(canonical) || Boolean(preferredTemplate));
    syncBuildTemplateHint();
}

function buildArtifactRules() {
    const patterns = selectedBuildTemplate().artifact_patterns;
    return Array.isArray(patterns) ? patterns.filter(pattern => typeof pattern === 'string' && pattern.trim()) : [];
}

function syncBuildTemplateHint() {
    const hint = qs('build-template-hint');
    if (!hint) return;
    const template = selectedBuildTemplate();
    const rules = qs('build-artifact-rules');
    if (rules) {
        const text = buildArtifactRules().join('；') || '模板未声明产物匹配规则';
        rules.textContent = text;
        rules.title = text;
        const chip = rules.closest('[data-artifact-rule-row]');
        if (chip) chip.title = `产物规则：${text}`;
    }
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
    renderBuildEnvironment();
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
    const workspace = selectedBuildWorkspace();
    const buildArchitecture = currentBuildArchitecture();
    const cleanMode = qs('build-clean-mode')?.value === 'make_clean' ? 'make_clean' : 'incremental';
    const selectLunch = qs('build-lunch-target')?.value || '';
    const manualSystemLunch = buildArchitecture === 'grf_ssi' && selectLunch === '__manual__'
        ? (qs('build-system-lunch-input')?.value.trim() || '')
        : '';
    const lunchTarget = manualSystemLunch || (selectLunch === '__manual__' ? '' : selectLunch);
    const buildCommand = qs('build-command').value.trim();
    if (!serverId || !templateId || !workspace) {
        throw new Error('请先选择编译服务器和 SDK 来源，并确认可用的编译模板');
    }
    if (!lunchTarget || (buildArchitecture !== 'grf_ssi' && lunchOptionsContext !== buildSelectionContext(serverId, workspace))) {
        throw new Error('请先读取当前源码目录的 Lunch Target');
    }
    if (!buildCommand) throw new Error('请输入编译命令');
    const environment = collectBuildEnvironment();
    const sdkSourceId = selectedBuildSourceId();
    const sdkRevision = selectedBuildRevision();
    if (!authorizedBuildWorkspace(workspace) || (sdkSourceId && !selectedRegisteredSdkSource())) {
        throw new Error('SDK 来源与当前编译服务器不匹配，请重新选择');
    }
    let grfFields = {};
    if (buildArchitecture === 'grf_ssi') {
        const vendorWorkspace = qs('build-vendor-workspace')?.value.trim() || '';
        const vendorLunch = qs('build-vendor-lunch-target')?.value.trim() || '';
        const vendorSdkRaw = qs('build-vendor-sdk-source')?.value || '';
        const vendorSdkSourceId = vendorSdkRaw && vendorSdkRaw !== '__manual__' ? vendorSdkRaw : '';
        if (!vendorWorkspace) throw new Error('GRF + SSI 模式请选择或填写 Vendor SDK 路径（Android_VENDOR_SDK）');
        if (!vendorLunch) throw new Error('GRF + SSI 模式请填写 Vendor Lunch（vendor_lunch）');
        grfFields = {
            ...(vendorSdkSourceId ? {vendor_sdk_source_id: vendorSdkSourceId} : {}),
            vendor_workspace: vendorWorkspace,
            vendor_lunch_target: vendorLunch,
            grf_config: collectGrfConfig(workspace, lunchTarget),
        };
    }
    const plan = {
        provider: 'ssh',
        server_id: serverId,
        template_id: templateId,
        parameters: {
            workspace,
            lunch_target: lunchTarget,
            build_command: buildCommand,
            ...(cleanMode !== 'incremental' ? {clean_mode: cleanMode} : {}),
            ...(buildArchitecture !== 'single_sdk' ? {build_architecture: buildArchitecture} : {}),
            ...grfFields,
            ...(Object.keys(environment).length ? {environment} : {}),
        },
    };
    if (sdkSourceId) {
        // SDK 绑定只放在构建顶层（sdk_source_id / sdk_revision），与
        // build 服务的 pin 链路字段对齐；parameters 仅保留模板参数。
        plan.sdk_source_id = sdkSourceId;
        if (sdkRevision) plan.sdk_revision = sdkRevision;
        const gerritPatch = collectGerritPatch();
        if (gerritPatch) {
            plan.gerrit_patch = gerritPatch;
            plan.gerrit_keep_patch = qs('build-gerrit-keep') ? Boolean(qs('build-gerrit-keep').checked) : true;
        }
    }
    return plan;
}

// Gerrit patch row management & patchset resolution live in
// features/automation/ui/build-gerrit.js (loaded right after this file).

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

function authorizedBuildWorkspace(workspace, server = selectedBuildServer()) {
    const root = String(server.workspace_root || '').replace(/\/$/, '');
    return Boolean(root && typeof workspace === 'string' && workspace.startsWith(root + '/')
        && !workspace.split('/').includes('..'));
}

function selectedBuildWorkspace() {
    return qs('build-sdk-source')?.selectedOptions[0]?.dataset.workspace || '';
}

function selectedBuildSourceId() {
    return qs('build-sdk-source')?.selectedOptions[0]?.dataset.sdkSourceId || '';
}

function selectedRegisteredSdkSource() {
    const id = selectedBuildSourceId();
    const workspace = selectedBuildWorkspace();
    return id ? registeredSdkSources().find(source => source.source_id === id && source.repo_root === workspace) : null;
}

function selectedBuildRevision() {
    const source = selectedRegisteredSdkSource();
    return source ? String(buildRevisionOverride || source.default_revision || '') : '';
}

function renderSdkSourceOptions({preferredId = '', preferredWorkspace = '', reset = false, allowDefault = false} = {}) {
    const select = qs('build-sdk-source');
    if (!select) return;
    const previousKey = select.value;
    const previousWorkspace = selectedBuildWorkspace();
    const previousId = selectedBuildSourceId();
    const sources = registeredSdkSources();
    const options = sources.map(source => {
        const option = new Option(`${source.label || source.source_id}（${source.repo_root}）`, source.source_id);
        option.dataset.workspace = source.repo_root;
        option.dataset.sdkSourceId = source.source_id;
        return option;
    });
    let chosen;
    if (preferredId) {
        chosen = options.find(option => option.dataset.sdkSourceId === preferredId
            && (!preferredWorkspace || option.dataset.workspace === preferredWorkspace));
    } else if (preferredWorkspace) {
        const matching = options.filter(option => option.dataset.workspace === preferredWorkspace);
        if (matching.length === 1) chosen = matching[0];
    } else if (!reset && previousKey) {
        // Removed or remapped sources must never silently downgrade to an unbound directory.
        chosen = options.find(option => option.value === previousKey && option.dataset.workspace === previousWorkspace
            && (option.dataset.sdkSourceId || '') === previousId);
    } else if (allowDefault) {
        chosen = options[0];
    }
    select.replaceChildren(new Option(options.length ? '请选择 SDK 来源' : '当前服务器无可用 SDK 来源', ''), ...options);
    select.value = chosen?.value || '';
    if (reset || previousWorkspace !== selectedBuildWorkspace() || previousId !== selectedBuildSourceId()) {
        buildRevisionOverride = '';
        clearBuildPatchSelection();
        invalidateLunchOptions();
        invalidateRunPreflight();
    }
    syncBuildSourceBindings();
    renderVendorSdkSourceOptions();
    syncBuildSectionState();
}

async function onBuildSdkSourceChange() {
    invalidateBuildDirectoryReads();
    pendingBuildWorkspace = '';
    pendingBuildLunchTarget = '';
    buildRevisionOverride = '';
    clearBuildPatchSelection();
    syncBuildSourceBindings();
    clearGrfConfigExtra();
    invalidateLunchOptions();
    invalidateRunPreflight();
    syncBuildSectionState();
    if (currentBuildArchitecture() === 'grf_ssi' && selectedBuildWorkspace()) {
        void refreshGrfConfig({silent: true});
    }
    await ensureBuildLunchOptions();
}

function ensureBuildLunchOptions() {
    if (activeWorkflowPane !== 'create' || atsWizardStep !== ATS_WIZARD_STEP.FIRMWARE
        || qs('automation-flash-mode').value !== 'build' || !selectedBuildWorkspace()
        || qs('build-lunch-refresh').dataset.loading === 'true'
        || lunchOptionsContext === buildSelectionContext()) return;
    return refreshLunchOptions({silent: true, preferredTarget: pendingBuildLunchTarget});
}

function clearBuildPatchSelection() {
    qs('build-gerrit-enabled').checked = false;
    if (qs('build-gerrit-keep')) qs('build-gerrit-keep').checked = true;
    syncGerritPatchInputs();
    clearDryrunResult();
    invalidateRunPreflight();
}

function buildServerSupportsGerritPatch(server = selectedBuildServer()) {
    if (!server || !server.id) return true;
    if (server.backend && server.backend !== 'ssh') return false;
    if (server.gerrit_patch_builds === false) return false;
    return Boolean(server.workspace_root);
}

function syncBuildSourceBindings() {
    const sdkSourceId = selectedBuildSourceId();
    const patchServerReady = buildServerSupportsGerritPatch();
    const status = qs('build-sdk-source-status');
    if (status) {
        setBuildFieldStatus('build-sdk-source-status', sdkSourceId
            ? (patchServerReady ? '' : '当前编译服务器未启用 Gerrit 补丁编译（需在配置中开启 gerrit_patch_builds）')
            : selectedBuildWorkspace()
                ? '历史兼容目录：未绑定 SDK 来源，不支持 Gerrit 补丁'
                : '');
    }
    const section = qs('gerrit-patch-section');
    if (!section) return;
    section.hidden = !sdkSourceId;
    if ((!sdkSourceId || !patchServerReady) && qs('build-gerrit-enabled')?.checked) {
        qs('build-gerrit-enabled').checked = false;
        if (qs('build-gerrit-keep')) qs('build-gerrit-keep').checked = true;
        syncGerritPatchInputs();
        invalidateRunPreflight();
    }
}

function syncGerritPatchInputs() {
    const enabled = Boolean(qs('build-gerrit-enabled')?.checked);
    qs('gerrit-patch-fields').hidden = !enabled;
    qs('gerrit-patch-section')?.querySelectorAll('[data-gerrit-enabled-only]').forEach(el => {
        el.hidden = !enabled;
    });
    if (!enabled) {
        if (qs('build-gerrit-keep')) qs('build-gerrit-keep').checked = true;
        resetBuildGerritRows();
    } else {
        refreshBuildGerritRows();
    }
}

function onBuildGerritKeepChange() {
    invalidateRunPreflight();
    updateStepIndicators();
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
                <div class="modal-header tech-dialog-header">${window.DialogFrameMarkup.headerRule}<div class="tech-title-group"><span class="tech-title-glyph" aria-hidden="true"><svg class="ui-icon" aria-hidden="true" focusable="false"><use href="/static/icons/ui.svg#lock"></use></svg></span><span class="tech-title-divider" aria-hidden="true"></span><h2 id="build-password-title" class="modal-title">编译服务器 SSH 密码</h2></div><button type="button" class="modal-close" id="build-password-close" aria-label="关闭">&times;</button></div>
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
        backdrop.querySelector('#build-password-close').onclick = () => finish('');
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

function buildSelectionContext(serverId = qs('build-server')?.value, workspace = selectedBuildWorkspace()) {
    return `${String(serverId || '')}\n${String(workspace || '')}`;
}

function setBuildFieldStatus(id, message, state = '') {
    const element = qs(id);
    if (!element) return;
    element.textContent = message;
    element.className = `field-status${state ? ` ${state}` : ''}`;
    // Lunch Target routine feedback belongs to the existing control/button.
    // Keep the status node only for genuine errors that need explanation.
    element.hidden = !message || (id === 'build-lunch-status' && state !== 'error');
}

function setBuildControlBusy(id, busy) {
    const element = qs(id);
    if (!element) return;
    element.dataset.loading = busy ? 'true' : 'false';
    if (id === 'build-lunch-refresh') setActionButtonBusy(element, busy, '扫描中');
}

function syncBuildSectionState() {
    const enabled = qs('automation-flash-mode').value === 'build';
    qs('automation-build-fields')?.classList.toggle('is-disabled', !enabled);
    qs('build-extra-settings').hidden = !enabled;
    const artifactRuleRow = document.querySelector('[data-artifact-rule-row]');
    if (artifactRuleRow) artifactRuleRow.hidden = !enabled;
    document.querySelectorAll('input[name="build-architecture-choice"], input[name="build-clean-mode-choice"]')
        .forEach(input => { input.disabled = !enabled; });
    const server = qs('build-server');
    const template = qs('build-template');
    const workspace = selectedBuildWorkspace();
    const command = qs('build-command');
    const lunch = qs('build-lunch-target');
    if (server) server.disabled = !enabled || !Array.from(server.options).some(option => option.value);
    if (template) template.disabled = !enabled || !Array.from(template.options).some(option => option.value);
    if (command) command.disabled = !enabled;
    qs('build-environment-fields')?.querySelectorAll('input, button').forEach(input => { input.disabled = !enabled; });
    syncBuildEnvironmentChoices();
    if (lunch) {
        const scoped = lunchOptionsContext === buildSelectionContext();
        const isGrf = currentBuildArchitecture() === 'grf_ssi';
        const hasSelectable = Array.from(lunch.options).some(option => option.value);
        lunch.disabled = !enabled || (!isGrf && !scoped) || !hasSelectable;
    }
    const workspaceRefresh = qs('build-sdk-source-refresh');
    if (workspaceRefresh) {
        workspaceRefresh.disabled = !enabled || !server?.value || workspaceRefresh.dataset.loading === 'true';
    }
    const lunchRefresh = qs('build-lunch-refresh');
    if (lunchRefresh) {
        lunchRefresh.disabled = !enabled || !workspace || lunchRefresh.dataset.loading === 'true';
    }
    const sdkSource = qs('build-sdk-source');
    const hasSdkSource = Boolean(selectedBuildSourceId());
    const patchSupported = hasSdkSource && buildServerSupportsGerritPatch();
    if (sdkSource) sdkSource.disabled = !enabled || !Array.from(sdkSource.options).some(option => option.value);
    const gerritEnabled = qs('build-gerrit-enabled');
    if (gerritEnabled) {
        gerritEnabled.disabled = !enabled || !patchSupported;
        const gerritLabel = gerritEnabled.closest('label');
        if (gerritLabel) {
            gerritLabel.title = hasSdkSource && !patchSupported
                ? '当前编译服务器未启用 Gerrit 补丁编译（需在 configs/local/build_servers.json 配置 gerrit_patch_builds=true 与 gerrit_fetch_base）'
                : '';
        }
    }
    const gerritKeep = qs('build-gerrit-keep');
    if (gerritKeep) gerritKeep.disabled = !enabled || !patchSupported || !gerritEnabled?.checked;
    refreshBuildGerritRows();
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

// Firmware upload/share, partition/GSI presets, and flash-mode handlers live in
// features/automation/ui/build-firmware.js (loaded right after this file).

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
        executionOptions: ['automation-shard-count', 'automation-execution-timeout', 'automation-idle-timeout', 'automation-selector-count', ...['product', 'variant', 'build_id', 'android_version', 'board', 'serial_prefix'].map(key => 'automation-selector-' + key)].map(id => qs(id)?.value),
        preparations: atsPreparationOrder,
        maxRetries: qs('automation-max-retries')?.value || '0',
        retryDelay: qs('automation-retry-delay')?.value || '60',
        profile: qs('automation-profile')?.value || '',
        profileDefaults: selectedProfile(),
        partition: [
            qs('automation-gsi-preset')?.value || '',
            Boolean(qs('automation-gsi-enabled')?.checked),
            Boolean(qs('automation-gsi-system-enabled')?.checked),
            Boolean(qs('automation-gsi-vendor-enabled')?.checked),
            qs('automation-gsi-vendor')?.value || '',
            qs('automation-gsi-system')?.value || '',
            Boolean(qs('automation-gsi-gki')?.checked),
            qs('automation-gsi-recovery-profile')?.value || '',
            qs('automation-bootloader')?.value || 'keep',
        ],
        buildArchitecture: currentBuildArchitecture(),
        cleanMode: qs('build-clean-mode')?.value || 'incremental',
        vendorWorkspace: qs('build-vendor-workspace')?.value.trim() || '',
        vendorLunch: qs('build-vendor-lunch-target')?.value.trim() || '',
        systemLunchManual: qs('build-system-lunch-input')?.value.trim() || '',
        grfConfigExtra: JSON.stringify(grfConfigExtra || {}),
        flash: qs('automation-flash-mode')?.value || 'skip', artifact: qs('automation-artifact')?.value.trim() || '',
        firmwareSource: qs('automation-firmware-source').value, firmwareShare: selectedFirmwareShare(),
        server: qs('build-server')?.value || '', template: qs('build-template')?.value || '',
        hasBuildPassword: Boolean(buildPasswordCache[qs('build-server')?.value || '']),
        workspace: selectedBuildWorkspace(), lunch: qs('build-lunch-target')?.value || '',
        command: qs('build-command')?.value || '', environment: readBuildEnvironmentRows(),
        worker: selectedWorkerId(), devices: checked,
        sdkSource: selectedBuildSourceId(), sdkRevision: selectedBuildRevision(),
        gerritPatch: gerritPatchActive() ? buildGerritRows().map(row => {
            const fields = gerritRowFields(row);
            return [fields.url.value.trim(), fields.change.value.trim(), fields.patchset.value.trim(), row.dataset.repoPath || ''];
        }) : [],
        gerritKeepPatch: gerritPatchActive() ? Boolean(qs('build-gerrit-keep')?.checked ?? true) : null,
        type: qs('automation-test-type')?.value || '', suite: qs('automation-test-suite')?.value || '',
        gerritChange: atsWorkspaceContext.gerrit_change_id || '',
        gerritPatchset: atsWorkspaceContext.gerrit_patchset || '',
        redmineIssue: atsWorkspaceContext.redmine_issue_id || '',
        wifiEnabled: qs('automation-wifi-enabled').checked,
        wifiSsid: qs('automation-wifi-ssid').value,
        stageRetries: stageRetryInputs().map(el => [el.dataset.stage, el.dataset.policyKey, el.value]),
        retrySource: qs('automation-retry-source').value,
        aoaProfile: qs('automation-aoa-profile').value, aoaWait: qs('automation-aoa-wait').value,
        aoaReplay: qs('automation-aoa-replay').value,
        testMode: qs('automation-test-mode').value, retryDir: qs('automation-retry-dir').value.trim(),
        module: qs('automation-test-module')?.value.trim() || '',
        testCase: qs('automation-test-case')?.value.trim() || '',
    });
}

function invalidateRunPreflight(message = '参数已变更，请重新预检') {
    if (activeWorkflowPane === 'create' && atsWizardStep === ATS_WIZARD_STEP.EXECUTE) refreshExecutionReview();
    atsReads.cancel('run-preflight');
    if (!lastPreflightSignature && !lastPreflightData) return;
    lastPreflightSignature = '';
    lastPreflightData = null;
    renderPreflightResult(null, 'stale', message);
    updateStepIndicators();
}

function updateStepIndicators() {
    const mode = qs('automation-flash-mode').value;
    const dialog = qs('workflow-pane-create');
    const firmwareStep = atsWizardStep === ATS_WIZARD_STEP.FIRMWARE;
    dialog.querySelector('[data-a0="automation-flash-mode"]').hidden = !firmwareStep;
    dialog.querySelector('[data-a0="build-server"]').hidden = !firmwareStep || mode !== 'build';
    dialog.querySelector('[data-a0="automation-firmware-source"]').hidden = !firmwareStep || mode !== 'firmware';
    qs('step-2').textContent = mode === 'build' ? '源码编译' : '已有固件';
    const count = qs('automation-device-list').querySelectorAll('input:checked').length;
    qs('step-3').textContent = count ? '已选 ' + count + ' 台' : '按规则选设备';
    const selectorPanel = document.querySelector('.device-selector-panel');
    if (selectorPanel) selectorPanel.classList.toggle('is-overridden', count > 0);
    const selectorHint = qs('device-selector-override-hint');
    if (selectorHint) selectorHint.hidden = count === 0;
}

function renderLunchOptions(items, preferredTarget = '') {
    const select = qs('build-lunch-target');
    const isGrf = currentBuildArchitecture() === 'grf_ssi';
    const merged = [...(items || [])];
    const extraTarget = isGrf ? String(preferredTarget || grfConfigExtra?.system_lunch || '').trim() : '';
    if (extraTarget && !merged.includes(extraTarget)) merged.unshift(extraTarget);
    const optionHtml = merged.length
        ? merged.map(item => `<option value="${esc(item)}">${esc(item)}</option>`).join('')
        : '<option value="">尚未读取 Lunch Target</option>';
    select.innerHTML = isGrf ? `${optionHtml}<option value="__manual__">手动输入…</option>` : optionHtml;
    const suggestions = qs('build-system-lunch-suggestions');
    if (suggestions) {
        suggestions.innerHTML = merged.map(item => `<option value="${esc(item)}"></option>`).join('');
    }
    const preferred = String(preferredTarget || extraTarget || '');
    if (preferred && Array.from(select.options).some(option => option.value === preferred)) {
        select.value = preferred;
    }
    syncSystemLunchInputVisibility();
    syncBuildSectionState();
    updateStepIndicators();
}

function invalidateLunchOptions(message = '选择 SDK 来源后自动读取 Lunch Target') {
    lunchDiscoveryRequest += 1;
    lunchOptionsContext = '';
    setBuildControlBusy('build-lunch-refresh', false);
    renderLunchOptions([]);
    const systemLunchInput = qs('build-system-lunch-input');
    if (systemLunchInput) systemLunchInput.value = '';
    setBuildFieldStatus('build-lunch-status', message);
}

async function handleBuildServerChange() {
    invalidateRunPreflight();
    clearBuildPatchSelection();
    invalidateBuildDirectoryReads();
    if (typeof resetGrfVendorLunchSelection === 'function') {
        resetGrfVendorLunchSelection();
    }
    pendingBuildWorkspace = '';
    pendingBuildLunchTarget = '';
    discoveredBuildWorkspaces = [];
    qs('build-command').value = '';
    renderBuildTemplates();
    applyBuildTemplateDefaults();
    renderSdkSourceOptions({reset: true, allowDefault: true});
    await ensureBuildLunchOptions();
}

function invalidateBuildDirectoryReads() {
    workspaceDiscoveryRequest += 1;
    lunchDiscoveryRequest += 1;
    setBuildControlBusy('build-sdk-source-refresh', false);
    setBuildControlBusy('build-lunch-refresh', false);
}

// Refresh the administrator's SDK registry, not a second directory picker.
// A server with no registered sources retains root-only legacy discovery.
async function refreshBuildSources() {
    const serverId = qs('build-server').value;
    if (!serverId) return toast('请先选择编译服务器');
    const requestId = ++workspaceDiscoveryRequest;
    const current = () => requestId === workspaceDiscoveryRequest && serverId === qs('build-server').value;
    setBuildControlBusy('build-sdk-source-refresh', true);
    syncBuildSectionState();
    try {
        const previousRevision = selectedBuildRevision();
        const data = await api('/api/sdk/manage/sources');
        if (!current()) return;
        registeredBuildSources = Array.isArray(data?.sources) ? data.sources : [];
        if (!registeredSdkSources().length) {
            const password = await getBuildPassword(serverId);
            if (!current()) return;
            const result = await api('/api/build/discover/workspaces', {
                method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({server_id: serverId, server_password: password, base_dir: ''}),
            });
            if (!current()) return;
            const root = String(selectedBuildServer().workspace_root || '').replace(/\/$/, '');
            discoveredBuildWorkspaces = (result.items || []).map(name => name.startsWith('/') ? name : root + '/' + name)
                .filter(workspace => authorizedBuildWorkspace(workspace));
        }
        renderSdkSourceOptions({allowDefault: true});
        if (previousRevision !== selectedBuildRevision()) invalidateRunPreflight();
        await ensureBuildLunchOptions();
        if (current()) toast('SDK 来源已刷新');
    } catch (err) {
        if (!current()) return;
        setBuildFieldStatus('build-sdk-source-status', err.message, 'error');
        toast(err.message);
    } finally {
        if (current()) {
            setBuildControlBusy('build-sdk-source-refresh', false);
            syncBuildSectionState();
        }
    }
}

async function refreshLunchOptions({silent = false, preferredTarget = '', forceRefresh = false} = {}) {
    const serverId = qs('build-server').value;
    const workspace = selectedBuildWorkspace();
    if (!workspace) {
        toast('请先选择 SDK 来源');
        return;
    }
    const context = buildSelectionContext(serverId, workspace);
    const previousTarget = qs('build-lunch-target').value;
    const requestId = ++lunchDiscoveryRequest;
    lunchOptionsContext = '';
    setBuildControlBusy('build-lunch-refresh', true);
    renderLunchOptions([]);
    setBuildFieldStatus('build-lunch-status', '');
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
