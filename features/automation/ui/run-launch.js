// Configuration limits come from the same backend policy used at submission.
let atsStageRetryConfiguration = {};
const ATS_STAGE_RETRY_LABELS = {
    artifact_fetching: '固件获取',
    jenkins_building: '构建状态恢复',
    wifi_connecting: 'Wi-Fi 连接',
};

const ATS_STAGE_RETRY_GROUP = {
    artifact_fetching: 'firmware',
    jenkins_building: 'firmware',
    wifi_connecting: 'device',
};

function stageRetryInputs() {
    return [...qs('workflow-pane-create').querySelectorAll('[data-stage-retry-fields] input')];
}

function syncStageRetryVisibility() {
    // currentFlashMode intentionally merges build and existing firmware for
    // device constraints. Retry visibility needs the actual preparation mode.
    const mode = qs('automation-flash-mode').value;
    for (const container of qs('workflow-pane-create').querySelectorAll('[data-stage-retry-fields]')) {
        for (const group of container.children) {
            const stage = group.dataset.retryStage;
            group.hidden = (stage === 'jenkins_building' && mode !== 'build')
                || (stage === 'artifact_fetching' && mode === 'skip');
            if (stage === 'wifi_connecting') {
                for (const input of group.querySelectorAll('input')) {
                    input.disabled = !qs('automation-wifi-enabled').checked;
                }
            }
        }
        container.closest('[data-stage-retry-options]').hidden = ![...container.children].some(group => !group.hidden);
    }
    const settingsPanel = document.querySelector('.firmware-settings-panel');
    if (settingsPanel) {
        const hasBuildExtra = mode === 'build';
        const hasFirmwareRetry = !document.querySelector('[data-stage-retry-options="firmware"]')?.hidden;
        settingsPanel.hidden = mode === 'skip' || (!hasBuildExtra && !hasFirmwareRetry);
    }
}

function renderStageRetryFields(configured = {}) {
    const containers = new Map([...qs('workflow-pane-create').querySelectorAll('[data-stage-retry-fields]')]
        .map(node => [node.dataset.stageRetryFields, node]));
    for (const container of containers.values()) container.replaceChildren();
    for (const [stage, limits] of Object.entries(atsStageRetryConfiguration)) {
        const container = containers.get(ATS_STAGE_RETRY_GROUP[stage]);
        if (!container) continue;
        const group = document.createElement('div');
        // Stage retries share the same flat field layout in both wizard steps.
        const firmware = container.dataset.stageRetryFields === 'firmware';
        group.className = 'compact-stack';
        group.dataset.retryStage = stage;
        const fields = document.createElement('div');
        fields.className = 'ui-form-grid ui-form-grid--wide';
        for (const [key, caption, max] of [
            ['max_attempts', '最大尝试次数', limits.max_attempts],
            ['delay_seconds', '间隔（秒）', limits.max_delay_seconds],
        ]) {
            const label = document.createElement('label');
            label.textContent = firmware ? (ATS_STAGE_RETRY_LABELS[stage] || stage) + ' · ' + caption : caption;
            const input = document.createElement('input');
            input.className = 'ui-control ui-control--dense';
            input.type = 'number';
            input.min = '1';
            input.max = String(max);
            input.step = '1';
            input.dataset.stage = stage;
            input.dataset.policyKey = key;
            input.placeholder = '默认 ' + limits[key];
            input.value = configured?.[stage]?.[key] ?? '';
            input.addEventListener('input', () => invalidateRunPreflight());
            if (stage === 'wifi_connecting') {
                const row = document.createElement('div');
                row.className = 'modal-form-row';
                input.id = 'automation-wifi-retry-' + key;
                label.htmlFor = input.id;
                row.append(label, input);
                fields.append(row);
            } else {
                label.append(input);
                fields.append(label);
            }
        }
        group.append(fields);
        container.append(group);
    }
    syncStageRetryVisibility();
}

function collectStageRetryOverrides(plan) {
    const inputs = stageRetryInputs();
    if (!inputs.length) return;
    const policies = {...(plan.stage_retries || {})};
    for (const input of inputs) {
        const stage = input.dataset.stage;
        const key = input.dataset.policyKey;
        const policy = {...(policies[stage] || {})};
        if (!input.value) delete policy[key];
        else {
            const value = Number(input.value);
            if (!Number.isInteger(value) || value < Number(input.min) || value > Number(input.max)) {
                const error = new Error((ATS_STAGE_RETRY_LABELS[stage] || stage) + ' 重试参数超出服务端安全范围');
                error.atsStep = {firmware: ATS_WIZARD_STEP.FIRMWARE, device: ATS_WIZARD_STEP.DEVICE}[ATS_STAGE_RETRY_GROUP[stage]];
                throw error;
            }
            policy[key] = value;
        }
        if (Object.keys(policy).length) policies[stage] = policy;
        else delete policies[stage];
    }
    if (Object.keys(policies).length) plan.stage_retries = policies;
    else delete plan.stage_retries;
}

// Retry references are suite-relative directory names, not local browser uploads.
function syncAutoRetryState() {
    const delay = qs('automation-retry-delay');
    const enabled = Number(qs('automation-max-retries').value) > 0;
    delay.disabled = !enabled;
    invalidateRunPreflight();
}

function effectiveAutomationTestMode() {
    const mode = qs('automation-test-mode').value;
    const inherited = selectedProfile().test_plan || {};
    return mode || (inherited.test_mode === 'skip' ? 'skip' : inherited.retry_dir ? 'retry' : 'normal');
}

function syncRetryReportFields() {
    const mode = effectiveAutomationTestMode();
    const skip = mode === 'skip';
    const retry = mode === 'retry';
    qs('automation-test-enabled').checked = !skip;
    const panel = qs('automation-test-enabled').closest('[data-task-step]');
    panel.querySelector('[data-test-config]').hidden = skip;
    panel.querySelector('[data-test-skipped]').hidden = !skip;
    if (retry) clearOpposingTestScope('retry', {
        moduleField: qs('automation-test-module'), caseField: qs('automation-test-case'),
    });
    for (const id of ['automation-test-module', 'automation-test-case', 'automation-retry-dir']) qs(id).disabled = skip;
    panel.querySelector('[data-click="clearRetryReportSelection"]').hidden = !retry && !qs('automation-retry-dir').value;
    if (skip) {
        atsReads.cancel('retry-reports');
        atsReads.cancel('retry-report-options');
    }
    renderRetrySummary();
}

// 历史报告 Retry 上下文：报告属于「当前 Worker + 当前套件 + 相对目录」，
// 选择后随任务透传；这里同步说明，避免被当成完整重跑或本地路径。
function renderRetrySummary() {
    const target = qs('automation-retry-summary');
    if (!target) return;
    const dir = qs('automation-retry-dir').value.trim();
    const worker = qs('automation-worker').selectedOptions[0]?.textContent.trim() || '-';
    const suite = qs('automation-test-suite').value;
    target.textContent = dir
        ? `将按 ${worker} 的套件 ${suite || '-'} 重跑报告 ${dir} 的失败用例；${currentFlashMode() === 'skip' ? '不重新构建或烧写' : '固件按第一步配置准备'}。`
        : effectiveAutomationTestMode() === 'retry'
            ? '原报告已失效，请重新选择报告，或清除后恢复正常测试。'
            : '不选择报告时按模块、用例执行正常测试；选择报告后仅重跑失败用例。';
}

// Like the main test page, the most recently chosen scope wins. Explicit
// module/case editing is also an intentional escape from a stale Retry.
function onAutomationTestScopeInput() {
    const hasScope = ['automation-test-module', 'automation-test-case']
        .some(id => qs(id).value.trim());
    if (hasScope && effectiveAutomationTestMode() !== 'skip') {
        if (effectiveAutomationTestMode() === 'retry') clearRetryReportSelection(true);
        else {
            atsReads.cancel('retry-reports');
        }
    }
    invalidateRunPreflight();
}

function onAutomationTestModeChange() {
    qs('automation-test-mode').value = qs('automation-test-enabled').checked
        ? (qs('automation-retry-dir').value ? 'retry' : 'normal') : 'skip';
    syncRetryReportFields();
    invalidateRunPreflight();
}

function clearRetryReportSelection(userClear = false) {
    const previousMode = effectiveAutomationTestMode();
    atsReads.cancel('retry-reports');
    clearOpposingTestScope('module_case', {reportField: qs('automation-retry-dir')});
    qs('automation-retry-source').value = '';
    // Explicit clearing returns to normal testing. A changed Worker/suite must
    // not silently turn a pending Retry into a full test.
    if (previousMode === 'retry') qs('automation-test-mode').value = userClear === true || userClear === 'true' ? 'normal' : 'retry';
    syncRetryReportFields();
    invalidateRunPreflight();
}

function onRetryReportInput() {
    if (effectiveAutomationTestMode() === 'skip') return;
    atsReads.cancel('retry-reports');
    const dir = qs('automation-retry-dir').value.trim();
    if (!dir) {
        qs('automation-retry-source').value = '';
        qs('automation-test-mode').value = 'normal';
    } else {
        const worker = selectedWorkerId();
        const suite = qs('automation-test-suite').value;
        qs('automation-retry-source').value = worker && suite
            ? JSON.stringify({worker_id: worker, suite_path: suite}) : '';
        qs('automation-test-mode').value = 'retry';
    }
    syncRetryReportFields();
    invalidateRunPreflight();
}

const RETRY_REPORT_FOLDER_PATTERN = /^\d{4}\.\d{2}\.\d{2}_\d{2}\.\d{2}\.\d{2}(?:\.\d+)?(?:_\d+)?$/;

function setRetryReportSelectValue(value, {label = ''} = {}) {
    const field = qs('automation-retry-dir');
    if (!field) return;
    const normalized = String(value || '').trim();
    if (field.tagName === 'SELECT') {
        if (normalized && !Array.from(field.options).some(opt => opt.value === normalized)) {
            field.appendChild(new Option(label || normalized, normalized));
        }
        field.value = normalized;
    } else {
        field.value = normalized;
    }
}

async function loadRetryReportOptions({preserveValue = ''} = {}) {
    const field = qs('automation-retry-dir');
    if (!field || field.tagName !== 'SELECT') return;
    const worker = selectedWorkerId();
    const suite = qs('automation-test-suite')?.value || '';
    const desired = String(preserveValue || field.value || '').trim();
    const renderOptions = names => {
        field.replaceChildren(new Option('不使用历史报告（正常测试）', ''));
        for (const name of names) {
            field.appendChild(new Option(name, name));
        }
        setRetryReportSelectValue(desired);
    };
    if (!worker || !suite) {
        atsReads.cancel('retry-report-options');
        renderOptions([]);
        return;
    }
    try {
        await withAtsRead('retry-report-options', undefined, async signal => {
            const params = new URLSearchParams({suite_path: suite, path: 'results'});
            const isLocal = isLocalAutomationWorker(worker);
            if (!isLocal) params.set('worker_id', worker);
            const endpoint = isLocal ? '/api/test/suites/files' : '/api/cluster/suites/files';
            const resp = await window.GmsApi.requestJson(`${endpoint}?${params}`, {cache: 'no-store', signal});
            if (signal.aborted || selectedWorkerId() !== worker || qs('automation-test-suite')?.value !== suite) return;
            const items = resp?.data?.items || resp?.data?.files || resp?.items || resp?.files || [];
            const dirs = items
                .filter(item => item && item.type === 'directory' && RETRY_REPORT_FOLDER_PATTERN.test(String(item.name || '')))
                .map(item => String(item.name))
                .sort((a, b) => b.localeCompare(a));
            renderOptions(dirs);
        });
    } catch (_error) {
        if (selectedWorkerId() === worker && qs('automation-test-suite')?.value === suite) {
            renderOptions([]);
        }
    }
}

async function browseRetryReports() {
    if (effectiveAutomationTestMode() === 'skip') return;
    const worker = selectedWorkerId();
    if (!worker) return toast('请先选择测试主机');
    const suiteSelect = qs('automation-test-suite');
    const suite = suiteSelect?.value || '';
    const suitePath = suite || window.parent?.getDefaultSuitesPath?.() || '';
    if (!suitePath) return toast('请先选择测试主机和原始测试套件');
    const resultsPicker = window.parent?.openTestResultsPicker;
    const fallbackPicker = window.parent?.browseSuiteRetryReport;
    if (typeof resultsPicker !== 'function' && typeof fallbackPicker !== 'function') {
        return toast('请在系统工作区中选择测试报告');
    }
    const useResultsModal = typeof resultsPicker === 'function';
    if (useResultsModal && !suite) return toast('请先选择测试套件');
    const picker = useResultsModal ? resultsPicker : fallbackPicker;
    const suiteLabel = suiteSelect?.selectedOptions?.[0]?.textContent?.trim() || suitePath;
    // Shared read lifetime also invalidates a picker callback when leaving
    // the wizard, switching host/suite or editing the opposing test scope.
    try {
        await withAtsRead('retry-reports', undefined, async signal => {
            const field = qs('automation-retry-dir');
            const original = field.value;
            const current = () => !signal.aborted && activeWorkflowPane === 'create'
                && atsWizardStep === ATS_WIZARD_STEP.TEST
                && qs('workflow-pane-create').classList.contains('show')
                && effectiveAutomationTestMode() !== 'skip' && field.value === original
                && selectedWorkerId() === worker && qs('automation-test-suite').value === suite;
            await picker.call(window.parent, {
                workerId: worker, suitePath, suiteLabel, local: isLocalAutomationWorker(worker),
                signal, isCurrent: current,
                onSelect: name => {
                    if (!current() || !RETRY_DIR_PATTERN.test(name)) return;
                    setRetryReportSelectValue(name);
                    onRetryReportInput();
                    field.focus({preventScroll: true});
                },
            });
        });
    } catch (error) {
        toast('加载测试报告失败：' + error.message);
    }
}

// 历史报告 Retry 固定携带查询时的 Worker 与套件（旧数据缺省时回退到当前
// 选择），保证目录始终按「同一主机 + 同一套件」的相对路径解释。
function retryReportScope() {
    const raw = qs('automation-retry-source');
    if (raw?.value) {
        try {
            const stored = JSON.parse(raw.value);
            const worker = String(stored.worker_id || '').trim();
            const suite = String(stored.suite_path || '').trim();
            if (worker && suite) return {worker_id: worker, suite_path: suite};
        } catch (_) { /* legacy plain value falls through */ }
    }
    return {worker_id: selectedWorkerId(), suite_path: qs('automation-test-suite').value};
}

// 测试范围按模式序列化：向导中隐藏的模块/用例输入、以及 extra JSON 里
// 的同类值（test_module / test_case / modules / retry_dir）都可能残留
// 模板或上一模式的旧值，必须先统一裁剪，再写入当前模式的范围，避免
// 历史 Retry 目录把旧模块范围一起带进新任务。
const PLAN_SCOPE_KEYS = ['test_module', 'test_case', 'modules'];
const RETRY_DIR_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,255}$/;

function serializeTestPlanByMode(plan) {
    const mode = effectiveAutomationTestMode();
    if (mode === 'normal') {
        // 正常测试：范围来自模板与模块/用例输入；历史 Retry 目录不生效。
        delete plan.test_mode;
        delete plan.retry_dir;
        return;
    }
    if (mode === 'skip') {
        // 跳过测试（仅固件准备）：不携带任何测试范围或 Retry 目录。
        plan.test_mode = 'skip';
        for (const key of [...PLAN_SCOPE_KEYS, 'retry_dir']) delete plan[key];
        return;
    }
    if (qs('automation-test-mode').value === 'retry') {
        // 历史报告 Retry：只保留套件内相对目录，模块/用例范围一律裁剪；
        // 报告归属的 Worker 与套件一起透传，避免目录被别处解释。
        delete plan.test_mode;
        for (const key of PLAN_SCOPE_KEYS) delete plan[key];
        const folder = qs('automation-retry-dir').value.trim();
        if (!RETRY_DIR_PATTERN.test(folder)) throw new Error('请选择有效的历史报告原始结果目录');
        const scope = retryReportScope();
        if (!scope.worker_id || !scope.suite_path) throw new Error('Retry 必须指定原始测试主机和套件');
        plan.test_suite = scope.suite_path;
        plan.worker_id = scope.worker_id;
        plan.retry_dir = folder;
        return;
    }
    // 沿用模板：模板携带的历史 retry_dir 优先生效；此时模块输入
    // 在向导中同样被隐藏，一并裁剪（兼容同时存在两类字段的旧模板）。
    if (plan.retry_dir) {
        for (const key of PLAN_SCOPE_KEYS) delete plan[key];
        delete plan.test_mode;
        const scope = retryReportScope();
        if (scope.suite_path) {
            plan.test_suite = scope.suite_path;
            plan.worker_id = scope.worker_id;
        }
    }
}

function collectTestPlan() {
    const profile = selectedProfile();
    const profilePlan = profile.test_plan || {};
    const plan = {
        ...profilePlan,
        device_selector: profile.device_selector || profilePlan.device_selector || {},
        reporting: profile.reporting || profilePlan.reporting || {},
        flash: {...(profile.flash || profilePlan.flash || {}), mode: currentFlashMode()},
        test_type: qs('automation-test-type').value.trim(),
        test_suite: qs('automation-test-suite').value,
        test_module: qs('automation-test-module').value.trim(),
        test_case: qs('automation-test-case').value.trim(),
        worker_id: selectedWorkerId(),
        shard_count: Number(qs('automation-shard-count').value),
        queue_timeout_seconds: Number(profilePlan.queue_timeout_seconds ?? 0),
        execution_timeout_seconds: Number(qs('automation-execution-timeout').value),
        output_idle_timeout_seconds: Number(qs('automation-idle-timeout').value),
        preparations: [...atsPreparationOrder],
        retry_policy: {
            max_retries: Number(qs('automation-max-retries').value),
            delay_seconds: Number(qs('automation-retry-delay').value),
        },
    };
    delete plan.gsi;
    const partition = collectPartitionPlan();
    if (partition) plan.gsi = partition;
    delete plan.bootloader;
    if (qs('automation-bootloader').value !== 'keep') plan.bootloader = qs('automation-bootloader').value;
    // Only the selected source may survive template/advanced JSON merging.
    delete plan.flash.firmware_share_id;
    const shareId = selectedFirmwareShare();
    if (shareId) plan.flash.firmware_share_id = shareId;
    const aoaSelect = qs('automation-aoa-profile');
    const aoa = aoaSelect.value;
    if (!aoa || aoaSelect.selectedOptions[0]?.disabled) throw new Error('完整固件 AOA 配置不可用，请重新选择');
    // The visible choice is authoritative, including explicit off.
    // Do not merge hidden template commands or recovery snapshots.
    delete plan.aoa;
    const wait = Number(qs('automation-aoa-wait').value);
    if (aoa === 'off') plan.aoa = {mode: 'off'};
    else if (aoa) {
        plan.aoa = {mode: 'user_build_recovery', profile: aoa};
        if (wait) plan.aoa.wait_adb_seconds = wait;
        if (qs('automation-aoa-replay').value === 'always' && currentFlashMode() !== 'skip') {
            plan.aoa.run_when_adb_online = true;
        }
    }
    if (plan.gsi && !plan.gsi.vendor_path && !plan.gsi.vendor_from_build && plan.aoa?.mode !== 'user_build_recovery') {
        throw new Error('CTS-ON-GSI 烧写前必须配置完整固件后 AOA，开启 USB 调试');
    }
    if (plan.bootloader && plan.bootloader !== 'keep' && plan.aoa?.mode !== 'user_build_recovery') {
        throw new Error('修改 Bootloader 状态前必须配置 AOA 恢复，开启 USB 调试');
    }
    if (plan.gsi?.recovery_profile && qs('automation-gsi-recovery-profile').selectedOptions[0]?.disabled) {
        throw new Error('GSI 后 AOA 配置不可用，请重新选择');
    }
    const wifiSsid = qs('automation-wifi-ssid').value;
    if (qs('automation-wifi-enabled').checked) {
        if (!wifiSsid || new TextEncoder().encode(wifiSsid).length > 32) throw new Error('请选择有效的已配置 Wi-Fi SSID');
        plan.wifi = {ssid: wifiSsid};
        plan.preparations = plan.preparations.filter(action => action !== 'wifi_on');
    } else delete plan.wifi;
    collectStageRetryOverrides(plan);
    serializeTestPlanByMode(plan);
    if (plan.test_mode === 'skip') plan.retry_policy.max_retries = 0;
    if (plan.test_mode === 'skip' && currentFlashMode() === 'skip' && plan.aoa?.mode !== 'user_build_recovery' && !plan.wifi && !plan.bootloader) {
        throw new Error('没有启用任何固件、AOA 或 Wi-Fi 操作，不能跳过测试');
    }
    const build = currentFlashMode() === 'skip' ? null : collectBuildPlan();
    plan.device_selector = {...plan.device_selector, min_count: Number(qs('automation-selector-count').value)};
    for (const key of ['product', 'variant', 'build_id', 'android_version', 'board', 'serial_prefix']) {
        plan.device_selector[key] = qs(`automation-selector-${key}`).value.trim();
    }
    if (build) plan.build = build;
    else delete plan.build;
    return plan;
}

function changePreparation(input) {
    atsPreparationOrder = atsPreparationOrder.filter(action => action !== input.value);
    if (input.checked) atsPreparationOrder.push(input.value);
    renderPreparationOrder();
    invalidateRunPreflight();
}

function movePreparation(index, delta) {
    const next = index + delta;
    if (next < 0 || next >= atsPreparationOrder.length) return;
    [atsPreparationOrder[index], atsPreparationOrder[next]] = [atsPreparationOrder[next], atsPreparationOrder[index]];
    renderPreparationOrder();
    invalidateRunPreflight();
}

function renderPreparationOrder() {
    const container = qs('automation-preparation-order');
    if (!container) return;
    const labels = {stay_awake: '充电时常亮', animations_off: '关闭系统动画', wifi_on: '启用 Wi-Fi', wake_screen: '亮屏解锁'};
    container.innerHTML = atsPreparationOrder.map((action, index) => `<div role="listitem"><span>${index + 1}. ${esc(labels[action] || action)}</span><div class="ui-action-group"><button type="button" class="ui-control ui-control--dense" data-busy-size="short" data-click="movePreparation" data-a0="${index}" data-a1="-1" aria-label="上移${esc(labels[action] || action)}" ${index ? '' : 'disabled'}>上移</button><button type="button" class="ui-control ui-control--dense" data-busy-size="short" data-click="movePreparation" data-a0="${index}" data-a1="1" aria-label="下移${esc(labels[action] || action)}" ${index === atsPreparationOrder.length - 1 ? 'disabled' : ''}>下移</button></div></div>`).join('');
}

async function collectRunPayload() {
    const kind = qs('automation-flash-mode').value;
    if (automationFirmwareUpload) throw new Error('请等待镜像上传及校验完成');
    const artifact = kind === 'firmware' && qs('automation-firmware-source').value === 'direct'
        ? qs('automation-artifact').value.trim() : '';
    if (kind === 'firmware' && !artifact && !selectedFirmwareShare()) throw new Error('请选择固件文件、下载 URL 或授权固件分享');
    const checkedDevices = Array.from(qs('automation-device-list').querySelectorAll('input[type="checkbox"]:checked'))
        .map(opt => opt.value)
        .filter(Boolean);
    const devices = [...new Set(checkedDevices)];
    if (currentFlashMode() !== 'skip' && devices.length > 1) {
        throw new Error('固件烧写只允许选择 1 台设备');
    }
    const testPlan = collectTestPlan();
    if (atsWorkspaceContext.redmine_issue_id) {
        testPlan.redmine_issue_id = atsWorkspaceContext.redmine_issue_id;
    }
    const buildServerPassword = testPlan.build
        ? await getBuildPassword(testPlan.build.server_id) : '';
    return {
        payload: {
            profile_id: qs('automation-profile').value,
            source_type: 'manual',
            artifact_path: /^https?:\/\//i.test(artifact) ? '' : artifact,
            artifact_url: /^https?:\/\//i.test(artifact) ? artifact : '',
            devices,
            test_plan: testPlan,
            build_server_password: buildServerPassword,
            gerrit_change_id: atsWorkspaceContext.gerrit_change_id || '',
            gerrit_patchset: atsWorkspaceContext.gerrit_patchset || '',
        },
        devices,
    };
}

let lastPreflightErrorMessage = '';

function resolvePreflightFailureTarget(stageId, errorText = '') {
    const text = String(errorText || '').toLowerCase();
    const gsiActive = currentFlashMode() !== 'skip' && (qs('automation-gsi-preset')?.value || 'none') !== 'none';
    const bootloaderChanged = (qs('automation-bootloader')?.value || 'keep') !== 'keep';
    if (stageId === 'validation') {
        if (text.includes('bootloader') && text.includes('gsi')) {
            return gsiActive
                ? {step: ATS_WIZARD_STEP.TEST, field: 'automation-gsi-preset'}
                : {step: ATS_WIZARD_STEP.DEVICE, field: 'automation-bootloader'};
        }
        if (text.includes('bootloader')) return {step: ATS_WIZARD_STEP.DEVICE, field: 'automation-bootloader'};
        if (text.includes('gsi') || text.includes('partition') || text.includes('vendor_boot') || text.includes('system.img')) {
            return {step: ATS_WIZARD_STEP.TEST, field: 'automation-gsi-preset'};
        }
        if (text.includes('wifi') || text.includes('ssid')) return {step: ATS_WIZARD_STEP.DEVICE, field: 'automation-wifi-ssid'};
        if (text.includes('aoa')) return {step: ATS_WIZARD_STEP.DEVICE, field: 'automation-aoa-profile'};
        if (text.includes('retry') || text.includes('report')) return {step: ATS_WIZARD_STEP.TEST, field: 'automation-retry-dir'};
        if (text.includes('shard') || text.includes('timeout')) return {step: ATS_WIZARD_STEP.TEST, field: 'automation-shard-count'};
        if (text.includes('gerrit') || text.includes('patch')) return {step: ATS_WIZARD_STEP.FIRMWARE, field: 'build-gerrit-url'};
        if (text.includes('artifact') || text.includes('firmware') || text.includes('build')) {
            return {step: ATS_WIZARD_STEP.FIRMWARE, field: 'automation-flash-mode'};
        }
        if (text.includes('device') || text.includes('worker')) return {step: ATS_WIZARD_STEP.DEVICE, field: 'automation-worker'};
        if (gsiActive) return {step: ATS_WIZARD_STEP.TEST, field: 'automation-gsi-preset'};
        if (bootloaderChanged) return {step: ATS_WIZARD_STEP.DEVICE, field: 'automation-bootloader'};
        return {step: ATS_WIZARD_STEP.FIRMWARE, field: 'automation-flash-mode'};
    }
    if (stageId === 'recovery') {
        if (text.includes('wifi') || text.includes('ssid')) return {step: ATS_WIZARD_STEP.DEVICE, field: 'automation-wifi-ssid'};
        if (text.includes('gsi') || text.includes('system') || text.includes('vendor')) {
            return {step: ATS_WIZARD_STEP.TEST, field: 'automation-gsi-system'};
        }
        return {step: ATS_WIZARD_STEP.DEVICE, field: 'automation-aoa-profile'};
    }
    if (stageId === 'build') {
        if (text.includes('lunch')) {
            return {
                step: ATS_WIZARD_STEP.FIRMWARE,
                field: text.includes('vendor') ? 'build-vendor-lunch-select' : 'build-lunch-target',
            };
        }
        if (text.includes('sdk') || text.includes('workspace')) return {step: ATS_WIZARD_STEP.FIRMWARE, field: 'build-sdk-source'};
        if (text.includes('command')) return {step: ATS_WIZARD_STEP.FIRMWARE, field: 'build-command'};
        return {step: ATS_WIZARD_STEP.FIRMWARE, field: 'build-server'};
    }
    if (stageId === 'artifact') {
        const shared = qs('automation-firmware-source')?.value === 'share';
        return {step: ATS_WIZARD_STEP.FIRMWARE, field: shared ? 'automation-firmware-share' : 'automation-artifact'};
    }
    if (stageId === 'worker_suite') {
        if (text.includes('suite') || text.includes('test') || text.includes('retry') || text.includes('module')) {
            return {step: ATS_WIZARD_STEP.TEST, field: 'automation-test-suite'};
        }
        return {step: ATS_WIZARD_STEP.DEVICE, field: 'automation-worker'};
    }
    if (stageId === 'device') {
        return {step: ATS_WIZARD_STEP.DEVICE, field: 'automation-device-list'};
    }
    if (stageId === 'target_recovery') {
        return {step: ATS_WIZARD_STEP.DEVICE, field: 'automation-aoa-profile'};
    }
    if (stageId === 'patch') {
        return {step: ATS_WIZARD_STEP.FIRMWARE, field: gerritPatchActive() ? 'build-gerrit-url' : 'build-gerrit-enabled'};
    }
    return null;
}

function jumpToPreflightFailure(stageId) {
    const target = resolvePreflightFailureTarget(stageId, lastPreflightErrorMessage);
    if (!target) return;
    setTaskWizardStep(target.step);
    requestAnimationFrame(() => jumpTaskField(target.field));
    const lower = String(lastPreflightErrorMessage || '').toLowerCase();
    if (lower.includes('administrator authorization') || lower.includes('管理员授权')) {
        const label = (lower.includes('gerrit') || lower.includes('补丁'))
            ? '授权 Gerrit 补丁编译'
            : '授权 GSI 分区烧写 / Bootloader 变更';
        if (typeof window.GmsApi?.requestElevation === 'function') {
            window.GmsApi.requestElevation(label).then(granted => {
                if (granted) toast('管理员提权已生效，请点击「重新预检」');
            }).catch(() => {
                toast(`${label}需要临时管理员提权`);
            });
            return;
        }
        toast(`${label}需要临时管理员提权`);
    } else if (lastPreflightErrorMessage) {
        toast('预检失败项：' + lastPreflightErrorMessage);
    }
}

function bindPreflightFailureJumps(progressContainer) {
    if (!progressContainer) return;
    progressContainer.querySelectorAll('.ui-task-stage-row[data-stage-state="failed"]').forEach(row => {
        const stageId = row.dataset.taskStage || '';
        const target = resolvePreflightFailureTarget(stageId, lastPreflightErrorMessage);
        if (!target) return;
        row.classList.add('is-jumpable');
        row.setAttribute('role', 'button');
        row.setAttribute('tabindex', '0');
        row.title = '点击跳转到对应配置项';
        if (!row.querySelector('.ats-preflight-jump-hint')) {
            const hint = document.createElement('span');
            hint.className = 'ats-preflight-jump-hint';
            hint.textContent = '去定位 →';
            const statusBadge = row.querySelector('.ui-status');
            if (statusBadge) row.insertBefore(hint, statusBadge);
            else row.append(hint);
        }
        row.onclick = () => jumpToPreflightFailure(stageId);
        row.onkeydown = event => {
            if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                jumpToPreflightFailure(stageId);
            }
        };
    });
}

function renderPreflightTask(task) {
    const panel = qs('automation-preflight');
    const metrics = panel.querySelector('[data-preflight-metrics]');
    const progress = panel.querySelector('[data-preflight-progress]');
    if (task?.error) lastPreflightErrorMessage = typeof task.error === 'string' ? task.error : (task.error.message || '');
    window.GmsTaskProgress.render(progress, task);
    bindPreflightFailureJumps(progress);
    const hasStages = Array.isArray(task?.stages) && task.stages.length > 0;
    metrics.hidden = !hasStages;
    if (hasStages) {
        const percent = Number.isFinite(task.progress) ? ' · ' + task.progress + '%' : '';
        const isTerminalTask = ['failed', 'completed', 'cancelled'].includes(task.status);
        metrics.textContent = '耗时 ' + window.GmsTaskProgress.elapsed(task.elapsed_seconds) + percent;
        const startMs = !isTerminalTask && window.GmsLiveClock
            ? window.GmsLiveClock.startMsFromElapsed(task.elapsed_seconds)
            : NaN;
        if (Number.isFinite(startMs)) {
            metrics.dataset.liveElapsedStart = String(startMs);
            metrics.dataset.liveElapsedFormat = 'clock';
            metrics.dataset.liveElapsedPrefix = '耗时 ';
            metrics.dataset.liveElapsedSuffix = percent;
        } else {
            delete metrics.dataset.liveElapsedStart;
        }
        const active = task.stages.find(stage => ['running', 'stopping', 'failed'].includes(stage.state));
        if (active && !isTerminalTask) {
            panel.querySelector('[data-preflight-body] p')?.replaceChildren(
                (task.status === 'stopping' ? '正在停止：' : '当前阶段：') + active.label
            );
        }
    } else {
        delete metrics.dataset.liveElapsedStart;
    }
    window.GmsLiveClock?.sync();
    if (task?.status === 'stopping') {
        const status = panel.querySelector('[data-preflight-status]');
        status.textContent = '正在停止';
        status.className = 'ui-status is-warning';
    }
    setPreflightCancelVisible(Boolean(task?.task_id && !['completed', 'failed', 'cancelled', 'stopping'].includes(task.status)));
}

function renderPreflightResult(data, state = 'ready', error = '') {
    const target = qs('automation-preflight');
    if (!target) return;
    const status = target.querySelector('[data-preflight-status]');
    const body = target.querySelector('[data-preflight-body]');
    const captions = {
        idle: '等待预检',
        stale: '需要重新预检',
        loading: '正在预检',
        ready: '预检通过',
        error: '预检未通过',
        cancelled: '预检已取消',
        timeout: '等待超时',
    };
    if (['idle', 'stale', 'loading'].includes(state)) {
        lastPreflightErrorMessage = '';
        window.GmsTaskProgress.reset(target.querySelector('[data-preflight-progress]'));
        target.querySelector('[data-preflight-metrics]').hidden = true;
    } else if (state === 'error' && error) {
        lastPreflightErrorMessage = error;
        bindPreflightFailureJumps(target.querySelector('[data-preflight-progress]'));
    }
    const caption = captions[state] || state;
    const tone = window.GmsStatusSemantics ? window.GmsStatusSemantics.taskToneClass(state) : '';
    target.className = `ui-panel-frame preflight-result ${state}`;
    status.className = 'ui-status' + (tone ? ' ' + tone : '');
    status.textContent = caption;
    status.hidden = state === 'idle';
    const runBtn = qs('automation-preflight-run');
    if (runBtn) {
        runBtn.hidden = state === 'loading';
        runBtn.textContent = state === 'idle' ? '运行预检' : '重新预检';
    }
    body.replaceChildren();
    if (state !== 'ready') {
        const message = document.createElement('p');
        message.className = 'ats-help field-hint';
        message.textContent = state === 'loading' ? '正在提交预检任务，等待服务端状态…'
            : ['error', 'cancelled', 'timeout'].includes(state) ? (error || '资源或参数未就绪')
            : state === 'stale' ? (error || '参数已变更，请重新预检')
            : '服务端将检查主机及 Agent、资源、套件、设备与固件；创建任务时再次校验。';
        body.append(message);
        return;
    }
    // Keep the completed stage view above the resolved parameters.
    const buildText = data.artifact_configured ? '已有固件'
        : data.build_configured ? '自动编译'
        : data.artifact_configured === false && data.build_configured === false ? '跳过固件' : '—';
    const devices = (data.devices || []).length
        ? (data.devices || []).map(item => typeof item === 'string' ? item : item.serial).join(', ')
        : '自动选择';
    const checks = [
        ['测试主机', data.worker_id || '—'],
        ['目标设备', devices],
        ...(typeof data.runtime_checked === 'boolean' ? [['运行时检查', data.runtime_checked ? '已执行' : '未执行']] : []),
        ...(typeof data.available_device_count === 'number' ? [['可用设备', String(data.available_device_count) + ' 台']] : []),
        ['固件来源', buildText],
        ['烧写策略', data.flash_mode === 'skip' ? '不烧写' : data.flash_mode ? '烧写并校验' : '—'],
        ['测试套件', `${data.test_type || '—'} / ${data.test_suite || '自动套件'}`],
        ...(data.project_identity?.projects || []).map(project => [
            '补丁仓库', [project.project, project.repo_path, project.remote_verified ? 'Remote 已校验' : 'Remote 未校验'].join(' · '),
        ]),
        ...(data.patch_compatibility?.status === 'compatible'
            ? [['补丁兼容性', '隔离检查通过（分支、依赖、SHA 及冲突）']]
            : data.project_identity ? [['补丁兼容性', '尚未完成隔离检查']] : []),
    ];
    const list = document.createElement('dl');
    list.className = 'task-review-fields ui-form-grid ui-form-grid--wide';
    for (const [label, value] of checks) {
        const row = document.createElement('div');
        if (label === '测试套件' || String(value).length > 48) row.className = 'ats-review-long';
        const term = document.createElement('dt');
        const detail = document.createElement('dd');
        term.textContent = label;
        detail.textContent = value;
        row.append(term, detail);
        list.append(row);
    }
    body.append(list);
}

const PREFLIGHT_TASK_POLL_INTERVAL_MS = 400;
const PREFLIGHT_TASK_POLL_TIMEOUT_MS = 300000;
// 预检面板内的取消按钮沿用共享控件规范（ui-control 尺寸体系 +
// data-busy-size），只在预检任务执行期间可见。
function preflightCancelButton() {
    return qs('automation-preflight-cancel');
}

function setPreflightCancelVisible(visible) {
    const button = preflightCancelButton();
    if (button) button.hidden = !visible;
}

async function cancelCurrentPreflightTask() {
    const button = preflightCancelButton();
    if (button?.dataset.busy === 'true') return;
    const taskId = window.__atsPreflightTaskId || '';
    if (!taskId) return;
    if (button) {
        button.dataset.busy = 'true';
        button.disabled = true;
    }
    try {
        await api(`/api/automation/runs/preflight/tasks/${encodeURIComponent(taskId)}/cancel`, {method: 'POST', elevation: false});
    } catch (_) { /* 轮询端会以任务终态收尾 */ } finally {
        if (button) {
            button.dataset.busy = 'false';
            button.disabled = false;
        }
    }
}

// 提交持久预检任务并轮询 GET /runs/preflight/tasks/{id}。轮询订阅只属于
// 当前视图：切页、关闭弹框或再次发起预检会通过 atsReads 的 AbortSignal 停止
// 本次轮询，服务端任务与其他订阅者不受影响；显式取消按钮才会请求服务端取消。
async function pollPreflightTask(taskId, signature, signal) {
    const timeout = AbortSignal.timeout(PREFLIGHT_TASK_POLL_TIMEOUT_MS);
    const waitSignal = AbortSignal.any([signal, timeout]);
    let poll;
    let onAbort;
    try {
        return await new Promise((resolve, reject) => {
            onAbort = () => reject(signal.aborted ? signal.reason
                : new DOMException('等待预检超时，后台任务可能仍在运行', 'TimeoutError'));
            waitSignal.addEventListener('abort', onAbort, {once: true});
            if (waitSignal.aborted) { onAbort(); return; }
            poll = window.gmsStartPolling(async tickSignal => {
                let received = false;
                try {
                    const task = await api(`/api/automation/runs/preflight/tasks/${encodeURIComponent(taskId)}`, {
                        signal: tickSignal, elevation: false, background: true,
                    });
                    received = true;
                    waitSignal.throwIfAborted();
                    if (signature !== runFormSignature()) throw new Error('任务配置已变更，请重新预检');
                    renderPreflightTask(task);
                    if (task?.status === 'completed') {
                        const result = task.result || {};
                        if (!result?.ready) throw new Error('服务端未确认任务已就绪');
                        poll.stop();
                        const receiptId = task.receipt_id || result.preflight_receipt_id;
                        resolve({...result, receipt_id: receiptId, preflight_receipt_id: receiptId});
                    } else if (task?.status === 'cancelled') {
                        const error = new Error('预检已取消');
                        error.preflightCancelled = true;
                        throw error;
                    } else if (task?.status === 'failed') {
                        throw window.GmsApi.taskError(task, '预检未通过');
                    }
                } catch (error) {
                    if (!received && !waitSignal.aborted && window.GmsApi.isTemporarilyUnavailable(error)) return;
                    poll.stop();
                    reject(error);
                }
            }, {interval: PREFLIGHT_TASK_POLL_INTERVAL_MS, signal: waitSignal, immediate: true});
        });
    } finally {
        poll?.stop();
        if (onAbort) waitSignal.removeEventListener('abort', onAbort);
    }
}

let activePreflightSignal = null;
function preflightInProgress() { return activePreflightSignal && !activePreflightSignal.aborted; }

async function runPreflight() {
    const signature = runFormSignature();
    const signal = atsReads.begin('run-preflight');
    activePreflightSignal = signal;
    window.__atsPreflightTaskId = '';
    lastPreflightSignature = signature;
    lastPreflightData = null;
    renderPreflightResult(null, 'loading');
    setPreflightCancelVisible(false);
    try {
        const request = await collectRunPayload();
        signal.throwIfAborted();
        if (signature !== runFormSignature()) throw new Error('任务配置已变更，请重新预检');
        const task = await api('/api/automation/runs/preflight/tasks', {
            signal,
            elevation: '授权自动工坊任务预检',
            shouldRetry: () => !signal.aborted && signature === runFormSignature()
                && activeWorkflowPane === 'create' && atsWizardStep === ATS_WIZARD_STEP.EXECUTE,
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(request.payload),
        });
        signal.throwIfAborted();
        if (signature !== runFormSignature()) throw new Error('任务配置已变更，请重新预检');
        const taskId = task?.task_id || '';
        if (!taskId) throw new Error('服务端未返回预检任务');
        window.__atsPreflightTaskId = taskId;
        renderPreflightTask(task);
        const data = await pollPreflightTask(taskId, signature, signal);
        signal.throwIfAborted();
        if (signature !== runFormSignature()) throw new Error('任务配置已变更，请重新预检');
        if (!data?.ready) throw new Error('服务端未确认任务已就绪');
        lastPreflightData = {...data, _cachedAtMs: Date.now()};
        renderPreflightResult(data);
        updateStepIndicators();
        return {...request, preflight: lastPreflightData, signature};
    } catch (error) {
        signal.throwIfAborted();
        lastPreflightSignature = '';
        lastPreflightData = null;
        if (error.elevationDeclined) error.message = '已取消管理员授权，当前任务配置已保留';
        const state = error.preflightCancelled ? 'cancelled' : error.name === 'TimeoutError' ? 'timeout' : 'error';
        renderPreflightResult(null, state, error.message);
        updateStepIndicators();
        throw error;
    } finally {
        if (activePreflightSignal === signal) {
            activePreflightSignal = null;
            window.__atsPreflightTaskId = '';
            setPreflightCancelVisible(false);
        }
        atsReads.finish('run-preflight', signal);
    }
}

async function preflightRunOnly() {
    if (activeWorkflowPane !== 'create' || atsWizardStep !== ATS_WIZARD_STEP.EXECUTE || preflightInProgress()
        || qs('automation-create-run')?.dataset.busy === 'true') return;
    const button = qs('automation-preflight-run');
    const launch = qs('automation-create-run');
    if (button) button.disabled = true;
    if (launch) launch.disabled = true;
    try {
        const {preflight} = await runPreflight();
        toast(`预检通过：${preflight.worker_id} / ${preflight.test_type}`);
    } catch (error) {
        if (error.name !== 'AbortError') toast(error.message);
    } finally {
        if (button) button.disabled = false;
        if (launch && launch.dataset.busy !== 'true') launch.disabled = false;
    }
}

function preflightReceiptExpiresAt(data) {
    const raw = String(data?.preflight_receipt_expires_at || '');
    const parsed = parseTimestampMillis(raw);
    return Number.isFinite(parsed) ? parsed : NaN;
}

// 收据是否仍可复用由服务端下发的过期时间决定，不再用本地固定 10 分钟。
function preflightReceiptUsable(data) {
    const expiresAt = preflightReceiptExpiresAt(data);
    return Number.isFinite(expiresAt) && Date.now() < expiresAt;
}

async function createRun() {
    if (atsReturnToPlanEditor || activeWorkflowPane !== 'create' || atsWizardStep !== ATS_WIZARD_STEP.EXECUTE || preflightInProgress()) return;
    const button = qs('automation-create-run');
    if (button?.dataset.busy === 'true') return;
    const preflightButton = qs('automation-preflight-run');
    if (preflightButton) preflightButton.disabled = true;
    if (button) {
        button.dataset.busy = 'true';
        button.disabled = true;
        button.textContent = '正在预检…';
    }
    try {
        const currentSignature = runFormSignature();
        const cachedPreflight = lastPreflightData;
        const reusable = cachedPreflight?.ready
            && lastPreflightSignature === currentSignature
            && cachedPreflight.preflight_receipt_id
            && preflightReceiptUsable(cachedPreflight);
        // Both paths collect the same validated payload, including asynchronous
        // build authentication. Bind the cached receipt before awaiting input.
        const {payload, devices, preflight, signature} = reusable
            ? {...await collectRunPayload(), preflight: cachedPreflight, signature: currentSignature}
            : await runPreflight();
        if (preflight !== lastPreflightData || signature !== runFormSignature() ||
            activeWorkflowPane !== 'create' || atsWizardStep !== ATS_WIZARD_STEP.EXECUTE) {
            throw new Error('任务配置或页面已变更，请重新确认执行');
        }
        if (!preflight.preflight_receipt_id || !preflightReceiptUsable(preflight)) {
            invalidateRunPreflight('预检凭据已失效，请重新预检');
            throw new Error('预检凭据已失效，请重新预检');
        }
        const plan = payload.test_plan || {};
        const flash = preflight.flash_mode !== 'skip';
        const field = (label, value, fullWidth = false) => ({label, value, fullWidth});
        const selectedDevices = formatDevices(preflight.devices || devices, preflight.worker_id);
        const bootloader = plan.bootloader && plan.bootloader !== 'keep'
            ? (plan.bootloader === 'lock' ? '锁定' : '解锁') : '';
        const environment = Object.entries(plan.build?.parameters?.environment || {})
            .map(([name, value]) => `${name}=${value}`).join('\n');
        const gsi = plan.gsi;
        const gsiRecoveryLabel = gsi?.recovery_profile
            ? (Array.from(qs('automation-gsi-recovery-profile')?.options || [])
                .find(option => option.value === gsi.recovery_profile)?.textContent || gsi.recovery_profile)
            : '';
        const risks = [
            ...(flash ? ['将锁定单台设备并执行固件烧写；刷机阶段不可取消。'] : []),
            ...(gsi ? ['将执行 GSI 分区烧写，请确认 System / Vendor Boot 及 GKI 配置。'] : []),
            ...(bootloader ? [`将${bootloader} Bootloader；当前状态已满足时跳过实际操作。`] : []),
        ];
        const message = {
            confirmLabel: '启动流水线',
            danger: risks.length > 0,
            sections: [
                {title: '执行配置', fields: [
                    field('Worker', preflight.worker_id || '—', true),
                    field('设备', selectedDevices === '-' ? '按 Profile 自动选择' : selectedDevices, true),
                    field('固件来源', preflight.artifact_configured ? '使用已有固件' : preflight.build_configured ? '自动编译' : '设备当前固件'),
                    field('烧写策略', flash ? '烧写并校验' : '跳过固件烧写'),
                    ...(environment ? [field('编译环境', environment, true)] : []),
                    field('Wi-Fi', plan.wifi?.ssid || '不连接指定网络'),
                    field('AOA', plan.aoa?.mode === 'user_build_recovery' ? '启用恢复' : '关闭'),
                    ...(plan.build?.parameters?.build_architecture === 'grf_ssi' ? [field('编译架构', 'GRF + SSI 双 SDK（rkbuild_build）')] : []),
                    ...(plan.build?.parameters?.clean_mode === 'make_clean' ? [field('编译方式', '全量编译（make clean）')] : []),
                    ...(gsi ? [
                        field('GSI System', gsi.system_path ? 'System 镜像已选择' : '不烧写', true),
                        ...(gsi.vendor_from_build || gsi.vendor_path ? [
                            field('Debug Boot', gsi.vendor_from_build
                                ? `同源构建产物（${gsi.gki === false ? 'boot-debug.img' : 'vendor_boot-debug.img'}）`
                                : '已手动选择 Debug Boot 镜像', true),
                            field('GKI', gsi.gki === false ? '关闭（烧写 boot 分区）' : '开启（烧写 vendor_boot 分区）'),
                        ] : []),
                        ...(gsi.system_fingerprint ? [field('System 指纹', gsi.system_fingerprint, true)] : []),
                        ...(gsiRecoveryLabel ? [field('GSI 后 AOA', gsiRecoveryLabel, true)] : []),
                    ] : []),
                    ...(bootloader ? [field('Bootloader', bootloader)] : []),
                ]},
                {title: '测试配置', fields: [
                    field('测试类型', preflight.test_type || '—'),
                    field('测试方式', plan.test_mode === 'skip' ? '跳过测试（仅固件准备）' : plan.retry_dir ? '历史报告 Retry' : '正常测试'),
                    field('测试套件', preflight.test_suite || '自动套件', true),
                    ...(plan.retry_dir ? [field('Retry 目录', plan.retry_dir, true)] : []),
                    field('自动重试', `${plan.retry_policy?.max_retries || 0} 次（不重复构建或烧写）`, true),
                ]},
            ],
            risks,
        };
        const confirmed = await GmsDialogs.confirm('启动自动工坊流水线', message);
        if (!confirmed) {
            toast('已取消启动，预检结果仍然有效');
            return;
        }
        if (preflight !== lastPreflightData || signature !== runFormSignature() ||
            activeWorkflowPane !== 'create' || atsWizardStep !== ATS_WIZARD_STEP.EXECUTE) {
            throw new Error('任务配置或页面已变更，请重新确认执行');
        }
        if (!preflightReceiptUsable(preflight)) {
            invalidateRunPreflight('预检凭据已过期，请重新预检');
            throw new Error('预检凭据已过期，请重新预检');
        }
        if (button) button.textContent = '正在创建运行…';
        if (preflight.patch_resolution) payload.expected_patch_resolution = preflight.patch_resolution;
        if (preflight.preflight_receipt_id) payload.preflight_receipt_id = preflight.preflight_receipt_id;
        const run = await api('/api/automation/runs', { 
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(payload),
        });
        toast(`流水线已启动：${run.id} / ${preflight.worker_id} / ${preflight.test_type}`);
        syncAutomationWorkspaceSelection({
            automation_run_id: run.id,
            worker_id: preflight.worker_id,
            suite_path: preflight.test_suite,
            device_ids: preflight.devices || devices,
        });
        await loadRuns();
        await loadEvents(run.id);
    } catch (err) {
        // 服务端对失效/过期/篡改的收据统一回 409：清掉本地缓存的旧收据，
        // 引导用户重新预检，而不是保留一个必然再失败的复用路径。
        if (Number(err?.status) === 409 && lastPreflightData?.preflight_receipt_id) {
            invalidateRunPreflight('预检凭据已失效，请重新预检');
        }
        if (err.name !== 'AbortError') toast(err.message);
    } finally {
        if (button) {
            button.dataset.busy = 'false';
            button.disabled = false;
            button.textContent = '预检并启动';
        }
        if (preflightButton) preflightButton.disabled = false;
    }
}
