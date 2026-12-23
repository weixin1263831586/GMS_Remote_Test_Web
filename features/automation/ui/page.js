let atsBackgroundPane = 'runs';
let atsInitialFlight = null;
const ATS_CREATE_MODAL_ID = 'workflow-pane-create';
const ATS_WIZARD_STEP = Object.freeze({FIRMWARE: 1, TEST: 2, DEVICE: 3, EXECUTE: 4});
let atsWizardStep = ATS_WIZARD_STEP.FIRMWARE;
let atsReturnToPlanEditor = false;
const ATS_DIALOGS = ['create', 'plan-editor', 'plan-import', 'plan-history', 'convergence-create', 'convergence-detail'];

for (const key of ATS_DIALOGS) {
    EmbeddedModalController.onDismiss('workflow-pane-' + key, () => closeAtsDialog());
}

function workflowTabGroupPrimary(pane) {
    if (pane === 'plans' || pane === 'ops') return pane;
    return pane === 'create' ? atsBackgroundPane : 'runs';
}

function setAtsDialog(id, {restore = false} = {}) {
    const targetId = id ? 'workflow-pane-' + id : '';
    if (id !== 'create' && EmbeddedModalController.isOpen(ATS_CREATE_MODAL_ID)) {
        invalidateAutomationFirmwarePicker();
        buildGerritResolutionGeneration += 1;
    }
    for (const key of ATS_DIALOGS) {
        const modalId = 'workflow-pane-' + key;
        if (modalId !== targetId && EmbeddedModalController.isOpen(modalId)) {
            EmbeddedModalController.close(modalId);
        }
    }
    if (targetId) {
        if (restore) EmbeddedModalController.restore(targetId);
        else EmbeddedModalController.open(targetId);
    }
    syncAtsCreateMinimizePolicy();
    syncAutomationOverlayState();
}

function syncAtsCreateMinimizePolicy() {
    const minimize = qs('ats-create-minimize');
    minimize.disabled = atsReturnToPlanEditor;
    minimize.title = atsReturnToPlanEditor ? '配置计划步骤时不可缩小' : '缩小新建自动化任务';
}

function atsCreateMinimizedSummary() {
    const step = document.querySelector(`.task-wizard-steps [data-a0="${atsWizardStep}"]`)?.textContent?.trim();
    return step ? `新建自动化任务 · ${step}` : '新建自动化任务';
}

function minimizeAtsCreateDialog() {
    if (activeWorkflowPane !== 'create' || !EmbeddedModalController.isOpen(ATS_CREATE_MODAL_ID) ||
        atsReturnToPlanEditor) return;
    if (qs('automation-create-run')?.dataset.busy === 'true' || preflightInProgress() || automationFirmwareUpload) {
        toast('请等待当前操作完成后再缩小');
        return;
    }
    if (!EmbeddedModalController.minimize(ATS_CREATE_MODAL_ID, atsCreateMinimizedSummary())) return;
    invalidateRunPreflight();
    switchWorkflowPane(atsBackgroundPane);
}

function restoreAtsCreateDialog() {
    if (!EmbeddedModalController.isMinimized(ATS_CREATE_MODAL_ID) ||
        document.querySelector('.modal.show, .password-backdrop, dialog[open]')) return;
    switchWorkflowPane('create');
}

function discardMinimizedAtsCreate() {
    if (!EmbeddedModalController.isMinimized(ATS_CREATE_MODAL_ID)) return;
    EmbeddedModalController.close(ATS_CREATE_MODAL_ID);
    atsReads.cancel('retry-reports');
    atsReads.cancel('retry-report-options');
    invalidateAutomationFirmwarePicker();
    invalidateBuildDirectoryReads();
    invalidateRunPreflight();
    workflowWifiGeneration += 1;
    syncAutomationOverlayState();
}

function closeAtsDialog() {
    if (qs('automation-create-run')?.dataset.busy === 'true') return;
    atsReads.cancel('retry-reports');
    atsReads.cancel('retry-report-options');
    invalidateAutomationFirmwarePicker();
    workflowWifiGeneration += 1;
    if (EmbeddedModalController.isOpen(ATS_CREATE_MODAL_ID) && atsReturnToPlanEditor) {
        atsReturnToPlanEditor = false;
        switchWorkflowPane('plans');
        openPlanEditor();
    } else if (EmbeddedModalController.isOpen('workflow-pane-plan-editor')) closePlanEditor();
    else if (['plan-import', 'plan-history', 'convergence-create', 'convergence-detail'].some(key => EmbeddedModalController.isOpen('workflow-pane-' + key))) setAtsDialog('');
    else switchWorkflowPane(atsBackgroundPane);
}

function renderTaskReview() {
    const kind = qs('automation-flash-mode');
    const selected = [...qs('automation-device-list').querySelectorAll('input:checked')].map(el => el.value);
    const plan = collectTestPlan();
    const optionText = id => qs(id).selectedOptions[0]?.textContent || '';
    const aoaProfileText = (id, value) => Array.from(qs(id).options)
        .find(option => option.value === value)?.textContent || value || '—';
    const retryFields = stages => stages.flatMap(stage => {
        const policy = plan.stage_retries?.[stage];
        if (!policy || !Object.keys(policy).length) return [];
        const limit = atsStageRetryConfiguration[stage] || {};
        return [[(ATS_STAGE_RETRY_LABELS[stage] || stage) + '重试',
            `最多 ${policy.max_attempts ?? limit.max_attempts ?? '默认'} 次 / 间隔 ${policy.delay_seconds ?? limit.delay_seconds ?? '默认'} 秒`]];
    });
    const selector = plan.device_selector || {};
    const environmentLines = Object.entries(plan.build?.parameters?.environment || {})
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([name, value]) => `${name} := ${value}`);
    const groups = [
        ['run', '运行配置', [
            ['固件准备', optionText('automation-flash-mode')],
            ['运行模板', optionText('automation-profile') || '手动配置'],
            ...(plan.queue_timeout_seconds ? [['排队超时', plan.queue_timeout_seconds + ' 秒']] : []),
        ]],
        ['device', '设备配置', [
            ['测试主机', optionText('automation-worker')],
            ['目标设备', selected.join('、') || '按设备选择规则自动选择空闲设备'],
            ...(selected.length ? [] : [
                ['设备数量', String(selector.min_count || 1)],
                ...Object.entries({product: '产品', variant: '设备变体', build_id: '构建版本',
                    android_version: 'Android 版本', board: '板型包含', serial_prefix: '序列号前缀'})
                    .filter(([key]) => selector[key]).map(([key, label]) => [label, selector[key]]),
            ]),
            [kind.value === 'skip' ? '设备 AOA' : '开机向导AOA', plan.aoa?.mode === 'user_build_recovery' ? aoaProfileText('automation-aoa-profile', plan.aoa.profile) : '不执行'],
            ...(plan.aoa?.mode === 'user_build_recovery' ? [
                ['ADB 等待', plan.aoa.wait_adb_seconds ? plan.aoa.wait_adb_seconds + ' 秒' : '沿用配置'],
                ['回放时机', plan.aoa.run_when_adb_online ? '烧写后必须回放' : '仅在 ADB 不可用时恢复'],
            ] : []),
            ['Bootloader', {keep: '保持当前状态（GSI 烧写按需解锁）', unlock: '解锁设备', lock: '锁定设备'}[qs('automation-bootloader')?.value || 'keep'] || '保持当前状态'],
            ['Wi-Fi 验证', plan.wifi?.ssid || '不连接指定网络'],
            ...(plan.preparations?.length ? [['测试前准备', plan.preparations.map(action => ({stay_awake: '充电时常亮', animations_off: '关闭系统动画', wifi_on: '启用 Wi-Fi（已有网络）', wake_screen: '亮屏解锁'}[action] || action)).join(' → ')]] : []),
            ...(plan.wifi?.ssid ? retryFields(['wifi_connecting']) : []),
        ]],
        ['firmware', '固件与构建', kind.value === 'build' ? [
            ['编译架构', plan.build?.parameters?.build_architecture === 'grf_ssi' ? 'GRF + SSI 双 SDK（rkbuild_build）' : '单 SDK（build.sh）', {compact: true, pairStart: true}],
            ['编译方式', plan.build?.parameters?.clean_mode === 'make_clean' ? '全量编译（make clean）' : '增量编译', {compact: true}],
            ['编译服务器', optionText('build-server'), {compact: true, pairStart: true}],
            [plan.build?.parameters?.build_architecture === 'grf_ssi' ? 'System SDK' : 'SDK 来源', optionText('build-sdk-source'), {compact: true}],
            ...(plan.build?.parameters?.vendor_workspace ? [['Vendor SDK', plan.build.parameters.vendor_workspace, {compact: true, pairStart: true}]] : []),
            ...(plan.build?.parameters?.vendor_lunch_target ? [['Vendor Lunch', plan.build.parameters.vendor_lunch_target, {compact: true}]] : []),
            [plan.build?.parameters?.build_architecture === 'grf_ssi' ? 'System Lunch' : 'Lunch Target', plan.build?.parameters?.lunch_target || qs('build-lunch-target').value, {compact: true, pairStart: true}],
            ['编译命令', plan.build?.parameters?.build_command, {compact: true}],
            ...(plan.build?.parameters?.grf_config?.images_dir ? [['产物目录', plan.build.parameters.grf_config.images_dir, {compact: true}]] : []),
            ...(environmentLines.length ? [['环境变量', environmentLines, {compact: true}]] : []),
            ['烧写产物', '完整 update.img（编译后自动选取唯一产物）'],
            ...[plan.build?.gerrit_patch].flat().filter(Boolean).map((patch, i) =>
                ['Gerrit 补丁 ' + (i + 1), `Change ${patch.change_id} / Patchset ${patch.patchset}（服务端解析校验）`]),
            ...(plan.build?.gerrit_patch ? [['补丁策略', plan.build.gerrit_keep_patch === false ? '编译完成后自动移除' : '编译完成后保留在 SDK']] : []),
        ] : kind.value === 'firmware' ? [
            ['烧写产物', plan.flash?.firmware_share_id ? optionText('automation-firmware-share') : qs('automation-artifact').value],
            ['来源类型', plan.flash?.firmware_share_id ? '已登记远端分享' : /^https?:\/\//i.test(qs('automation-artifact').value.trim()) ? '授权下载 URL' : 'Controller 文件'],
        ] : [['烧写产物', '不烧写']]],
        ...(kind.value !== 'skip' ? [['flash', '烧写策略', [
            ...retryFields(kind.value === 'build' ? ['artifact_fetching', 'jenkins_building'] : ['artifact_fetching']),
        ]]] : []),
        ['test', '测试配置', [
            ['测试方式', plan.test_mode === 'skip' ? '跳过测试，只执行准备操作' : plan.retry_dir ? '历史报告 Retry' : '正常测试'],
            ...(plan.test_mode === 'skip' ? [] : [
                ['测试类型', plan.test_type],
                ['测试套件', plan.test_suite || optionText('automation-test-suite') || '自动匹配'],
                ...(plan.gsi ? [
                    ['分区烧写场景', ({
                        none: 'CTS/STS/GTS（不烧写额外分区）',
                        vts: 'VTS（Google system.img + Debug Boot）',
                        cts_on_gsi: 'CTS-ON-GSI（仅 Google system.img）',
                        gts_root: 'GTS-ROOT（仅 Debug Boot）',
                    })[qs('automation-gsi-preset')?.value] || '已启用'],
                    ...(plan.gsi.system_path ? [
                        ['GSI System', plan.gsi.system_path],
                        ...(plan.gsi.system_fingerprint ? [['System Fingerprint', plan.gsi.system_fingerprint]] : []),
                    ] : []),
                    ...(plan.gsi.vendor_from_build || plan.gsi.vendor_path ? [
                        ['Debug Boot', plan.gsi.vendor_from_build
                            ? `本次 update.img 同目录自动获取（${plan.gsi.gki ? 'vendor_boot-debug.img' : 'boot-debug.img'}）`
                            : plan.gsi.vendor_path],
                        ['GKI / 分区', plan.gsi.gki ? '开启 / vendor_boot' : '关闭 / boot'],
                    ] : []),
                    ...((plan.gsi.recovery_profile || (plan.gsi.system_path && !plan.gsi.vendor_from_build && !plan.gsi.vendor_path))
                        ? [['GSI 后 AOA', plan.gsi.recovery_profile ? optionText('automation-gsi-recovery-profile') : '不执行 AOA（仅检测 ADB）']]
                        : []),
                ] : []),
                ...(plan.retry_dir ? [
                    ['历史报告目录', plan.retry_dir],
                    ['Retry 主机', plan.worker_id || optionText('automation-worker')],
                ] : [
                    ['测试模块', plan.test_module || '按测试配置执行'],
                    ['测试用例', plan.test_case || '全部'],
                ]),
                ...(plan.shard_count ? [['分片数', String(plan.shard_count)]] : []),
                ...(plan.execution_timeout_seconds ? [['测试执行超时', plan.execution_timeout_seconds + ' 秒']] : []),
                ...(plan.output_idle_timeout_seconds ? [['无输出超时', plan.output_idle_timeout_seconds + ' 秒']] : []),
                ['自动 Retry', plan.retry_policy.max_retries ? plan.retry_policy.max_retries + ' 次 / 间隔 ' + plan.retry_policy.delay_seconds + ' 秒（仅归档失败用例，不重复构建或烧写）' : '关闭'],
            ]),
        ]],
    ];
    // One firmware summary in step order, without exposing internal
    // template/manifest fields already retained in build evidence.
    const byKey = Object.fromEntries(groups.map(([key, , fields]) => [key, fields]));
    const orderedGroups = [
        ['run', '1. 固件配置', [...byKey.run, ...byKey.firmware, ...(byKey.flash || [])]],
        ['test', '2. 测试配置', byKey.test],
        ['device', '3. 设备配置', byKey.device],
    ];
    const reviewStepMap = {run: ATS_WIZARD_STEP.FIRMWARE, test: ATS_WIZARD_STEP.TEST, device: ATS_WIZARD_STEP.DEVICE};
    qs('task-review').replaceChildren(...orderedGroups.filter(([, , fields]) => fields.length).map(([key, heading, fields]) => {
        const card = document.createElement('section');
        const half = key !== 'run';
        card.className = 'ui-panel-frame ats-wizard-group' + (half ? '' : ' ats-review-full');
        card.dataset.reviewGroup = key;
        const title = document.createElement('div');
        title.className = 'ui-panel-heading ats-review-heading';
        const strong = document.createElement('strong');
        strong.textContent = heading;
        title.append(strong);
        if (reviewStepMap[key]) {
            const editBtn = document.createElement('button');
            editBtn.type = 'button';
            editBtn.className = 'btn-xxs';
            editBtn.dataset.click = 'setTaskWizardStep';
            editBtn.dataset.a0 = String(reviewStepMap[key]);
            editBtn.textContent = '修改';
            title.append(editBtn);
        }
        const list = document.createElement('dl');
        list.className = 'ats-wizard-group-body task-review-fields' + (half ? '' : ' ui-form-grid ui-form-grid--wide');
        for (const [label, value, {compact = false, pairStart = false} = {}] of fields) {
            const row = document.createElement('div');
            if (pairStart) row.classList.add('ats-review-pair-start');
            if (!compact && (String(value || '').length > 48 || ['SDK 来源', '源码目录', '测试套件', '历史报告目录'].includes(label))) {
                row.className = 'ats-review-long';
            }
            const term = document.createElement('dt');
            term.textContent = label;
            const detail = document.createElement('dd');
            if (Array.isArray(value)) {
                for (const line of value) {
                    const item = document.createElement('div');
                    item.textContent = line;
                    detail.append(item);
                }
            } else {
                detail.textContent = value || '—';
            }
            row.append(term, detail);
            list.append(row);
        }
        card.append(title, list);
        return card;
    }));
}

function refreshExecutionReview() {
    try { renderTaskReview(); }
    catch (error) {
        qs('task-review').textContent = '配置待修正：' + error.message;
    }
}

function jumpTaskField(id) {
    let field = qs(id);
    if (field && field.type === 'hidden') {
        const group = field.closest('.build-choice-group');
        field = group?.querySelector('input[type="radio"]:checked') || group?.querySelector('input[type="radio"]') || group || field;
    }
    if (!field || !field.getClientRects().length) return;
    field.scrollIntoView({block: 'center', inline: 'nearest'});
    if (typeof field.focus === 'function') field.focus({preventScroll: true});
    const highlightTarget = field.closest('.build-choice-group, .modal-form-row') || field;
    highlightTarget.classList.remove('ats-jump-highlight');
    void highlightTarget.offsetWidth;
    highlightTarget.classList.add('ats-jump-highlight');
}

function setTaskWizardStep(step) {
    const target = Math.max(1, Math.min(ATS_WIZARD_STEP.EXECUTE, Number(step) || 1));
    if (target > atsWizardStep) {
        const mode = qs('automation-flash-mode').value;
        if (mode === 'firmware') {
            if (automationFirmwareUpload) {
                toast('请等待本机固件上传及校验完成');
                return;
            }
            const shared = qs('automation-firmware-source').value === 'share';
            if (!(shared ? selectedFirmwareShare() : qs('automation-artifact').value.trim())) {
                if (atsWizardStep !== 1) setTaskWizardStep(1);
                jumpTaskField(shared ? 'automation-firmware-share' : 'automation-artifact');
                toast(shared ? '请选择授权固件分享' : '请选择固件文件或输入下载 URL');
                return;
            }
        }
        if (mode === 'build') {
            try { collectBuildPlan(); }
            catch (error) {
                if (atsWizardStep !== ATS_WIZARD_STEP.FIRMWARE) setTaskWizardStep(ATS_WIZARD_STEP.FIRMWARE);
                const fields = ['build-server', 'build-sdk-source', 'build-template', 'build-lunch-target', 'build-command'];
                const missing = fields.find(id => !qs(id).value.trim());
                jumpTaskField(missing || error.fieldId || (gerritPatchActive() ? 'build-gerrit-url' : 'build-lunch-target'));
                toast(error.message);
                return;
            }
        }
    }
    if (target > ATS_WIZARD_STEP.TEST && target > atsWizardStep) {
        try { collectPartitionPlan(); }
        catch (error) {
            if (atsWizardStep !== ATS_WIZARD_STEP.TEST) setTaskWizardStep(ATS_WIZARD_STEP.TEST);
            toast(error.message);
            return;
        }
        if (qs('automation-gsi-enabled').checked && currentFlashMode() !== 'skip') {
            const recovery = qs('automation-gsi-recovery-profile');
            if (recovery.value && recovery.selectedOptions[0]?.disabled) {
                setTaskWizardStep(ATS_WIZARD_STEP.TEST);
                jumpTaskField('automation-gsi-recovery-profile');
                toast('GSI 后 AOA 配置不可用，请重新选择');
                return;
            }
        }
    }
    if (target > ATS_WIZARD_STEP.DEVICE && target > atsWizardStep) {
        const selected = qs('automation-device-list').querySelectorAll('input:checked').length;
        const wifi = qs('automation-wifi-enabled').checked;
        const ssid = qs('automation-wifi-ssid').value;
        if ((currentFlashMode() !== 'skip' || wifi || qs('automation-bootloader').value !== 'keep') && selected > 1) {
            setTaskWizardStep(ATS_WIZARD_STEP.DEVICE);
            toast('烧写或 Wi-Fi 验证仅支持单台设备');
            return;
        }
        const aoaSelect = qs('automation-aoa-profile');
        if (!aoaSelect.value || aoaSelect.selectedOptions[0]?.disabled) {
            setTaskWizardStep(ATS_WIZARD_STEP.DEVICE);
            jumpTaskField('automation-aoa-profile');
            toast('完整固件 AOA 配置不可用，请重新选择');
            return;
        }
        if (qs('automation-gsi-enabled').checked && qs('automation-gsi-preset')?.value === 'cts_on_gsi'
                && currentFlashMode() !== 'skip' && (aoaSelect.value || 'off') === 'off') {
            setTaskWizardStep(ATS_WIZARD_STEP.DEVICE);
            jumpTaskField('automation-aoa-profile');
            toast('CTS-ON-GSI 烧写前，请先配置完整固件后 AOA，开启 USB 调试');
            return;
        }
        if (wifi && (!ssid || new TextEncoder().encode(ssid).length > 32)) {
            setTaskWizardStep(ATS_WIZARD_STEP.DEVICE);
            jumpTaskField('automation-wifi-ssid');
            toast('请选择有效的已配置 Wi-Fi SSID');
            return;
        }
    }
    if (target === ATS_WIZARD_STEP.EXECUTE) {
        try { renderTaskReview(); }
        catch (error) {
            if (error.atsStep && error.atsStep !== atsWizardStep) setTaskWizardStep(error.atsStep);
            toast(error.message);
            return;
        }
    }
    if (target !== ATS_WIZARD_STEP.EXECUTE && atsWizardStep === ATS_WIZARD_STEP.EXECUTE
        && preflightInProgress()) {
        invalidateRunPreflight('已停止当前页面的预检查询，请重新预检');
    }
    if (target !== ATS_WIZARD_STEP.TEST) atsReads.cancel('retry-reports');
    if (target !== atsWizardStep) {
        invalidateAutomationFirmwarePicker();
    }
    if (target !== 1) {
        atsReads.cancel('firmware-shares');
        atsReads.cancel('build-directory-browser');
    }
    atsWizardStep = target;
    const links = qs('workflow-pane-create').querySelector('.task-section-links');
    links.hidden = target !== ATS_WIZARD_STEP.FIRMWARE;
    updateStepIndicators();
    if (target === ATS_WIZARD_STEP.TEST) {
        syncPartitionFields({invalidate: false});
        syncRetryReportFields();
        syncAutoRetryState();
    } else if (target === ATS_WIZARD_STEP.DEVICE) {
        syncPartitionFields({invalidate: false});
    }
    qs('workflow-pane-create').querySelector('.task-wizard').dataset.wizardStep = String(target);
    qs('workflow-pane-create').querySelectorAll('.task-wizard-steps button').forEach((btn, i) => {
        btn.classList.toggle('active', i + 1 === target);
        btn.setAttribute('aria-current', i + 1 === target ? 'step' : 'false');
        btn.disabled = i + 1 > target + 1;
    });
    qs('task-wizard-back').disabled = target === 1;
    qs('task-wizard-next').hidden = target === ATS_WIZARD_STEP.EXECUTE;
    qs('workflow-pane-create').querySelectorAll('[data-task-final]').forEach(button => {
        button.hidden = target !== ATS_WIZARD_STEP.EXECUTE || (atsReturnToPlanEditor && button.id === 'automation-create-run');
    });
    const addStep = qs('automation-add-plan-step');
    addStep.textContent = atsReturnToPlanEditor ? '添加到计划' : '加入定时计划';
    addStep.classList.toggle('primary', atsReturnToPlanEditor);
    qs('workflow-pane-create').querySelector('.task-wizard').scrollTop = 0;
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
    const restoring = target === 'create' && EmbeddedModalController.isMinimized(ATS_CREATE_MODAL_ID);
    if (restoring && EmbeddedModalController.isOpen('workflow-pane-plan-editor')) {
        toast('请先关闭计划编辑窗口，再恢复或关闭已缩小的自动化任务');
        return;
    }
    if (restoring) {
        atsBackgroundPane = ['plans', 'ops', 'convergence'].includes(previous) ? previous : 'runs';
    } else if (target === 'create' && (previous !== 'create' || !EmbeddedModalController.isOpen(ATS_CREATE_MODAL_ID))) {
        atsReturnToPlanEditor = EmbeddedModalController.isOpen('workflow-pane-plan-editor');
        qs('workflow-pane-create-title').textContent = atsReturnToPlanEditor ? '配置计划步骤' : '新建自动化任务';
        qs('workflow-pane-create').querySelectorAll('.profile-dryrun').forEach(details => {
            details.open = false;
        });
        renderDryrunLinks();
        atsBackgroundPane = ['plans', 'ops', 'convergence'].includes(previous) ? previous : 'runs';
        qs('automation-profile').value = '';
        qs('automation-flash-mode').value = 'skip';
        applySelectedProfile({resetFirmwareSource: true});
        handleFlashModeChange();
        setTaskWizardStep(1);
    } else if (target !== 'create') {
        invalidateAutomationFirmwarePicker();
        invalidateBuildDirectoryReads();
        workflowWifiGeneration += 1;
        atsReturnToPlanEditor = false;
        atsBackgroundPane = ['plans', 'ops', 'convergence'].includes(target) ? target : 'runs';
    }
    if (target !== previous) {
        // Initial dependency prefetch is document-owned, not pane-owned.
        if (atsInitialFlight) {
            for (const key of ['events', 'build-log']) atsReads.cancel(key);
        } else atsReads.cancelAll();
    }
    if (previous === 'events' && target !== 'events') leaveRunWorkspace();
    activeWorkflowPane = target;
    const base = target === 'create' ? atsBackgroundPane : target;
    window.GmsEmbeddedWorkspace?.activateView?.(base);
    for (const key of ['runs', 'plans', 'convergence', 'build', 'ops', 'events']) {
        const el = qs('workflow-pane-' + key);
        if (!el) continue;
        const hidden = key !== base;
        if (hidden && document.activeElement && el.contains(document.activeElement)) {
            document.activeElement.blur?.();
        }
        el.classList.toggle('active', !hidden);
        el.inert = hidden;
        el.setAttribute('aria-hidden', String(hidden));
    }
    setAtsDialog(target === 'create' ? target : '', {restore: restoring});
    const planning = workflowTabGroupPrimary(target) === 'plans';
    const converging = target === 'convergence';
    const ops = target === 'ops';
    document.querySelector('.ats-actions [data-workflow="create"]').hidden = planning || converging || ops;
    const globalRefresh = qs('ats-global-refresh');
    if (globalRefresh) globalRefresh.hidden = target === 'events';
    qs('ats-new-plan').hidden = !planning;
    if (qs('ats-new-convergence')) qs('ats-new-convergence').hidden = !converging;
    if (qs('ops-kill-switch')) qs('ops-kill-switch').hidden = !ops;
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
        if (target === 'events' && selectedRunId) {
            url.searchParams.set('run', selectedRunId);
            url.searchParams.set('view', selectedRunView);
        } else { url.searchParams.delete('run'); url.searchParams.delete('view'); }
        history.replaceState({}, '', url.toString());
    }
    if (restoring) {
        if (qs('automation-flash-mode')?.value === 'build') void ensureBuildLunchOptions();
    } else if (target === 'create') loadAoaProfiles().catch(err => toast(err.message));
    if (!load || atsInitialFlight) return;
    if (base === 'runs') { loadDashboard().catch(err => toast(err.message)); loadRuns().catch(err => toast(err.message)); }
    if (target === 'build') loadBuildJobs().catch(err => toast(err.message));
    if (target === 'plans') loadTestPlans().catch(err => toast(err.message));
    if (target === 'convergence') loadConvergenceSessions().catch(err => toast(err.message));
    if (target === 'ops') Promise.all([loadOpsStatus(), loadOpsEvents()]).catch(err => toast(err.message));
}

// Automation page entry chunk; loaded by page.html in dependency order.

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

let dryrunGeneration = 0;
const MAX_DRYRUN_LINKS = 10;

function clearDryrunResult() {
    dryrunGeneration += 1;
    qs('dryrun-result').textContent = '';
}

function renderDryrunLinks(values = ['']) {
    const container = qs('dryrun-links');
    container.replaceChildren();
    values.forEach((value, index) => {
        const row = document.createElement('div');
        row.className = 'inline-field';
        const input = document.createElement('input');
        input.type = 'url';
        input.className = 'ui-control ui-control--dense';
        input.maxLength = 2048;
        input.placeholder = 'https://gerrit.example/c/project/+/123456';
        input.setAttribute('aria-label', 'Gerrit 提交链接 ' + (index + 1));
        input.value = value;
        input.addEventListener('input', clearDryrunResult);
        const actions = document.createElement('div');
        actions.className = 'ats-dryrun-actions';
        if (values.length > 1) {
            const remove = document.createElement('button');
            remove.type = 'button';
            remove.className = 'ui-icon-button';
            remove.textContent = '−';
            remove.title = '删除提交';
            remove.setAttribute('aria-label', '删除提交 ' + (index + 1));
            remove.addEventListener('click', () => {
                const current = dryrunLinks();
                current.splice(index, 1);
                renderDryrunLinks(current);
            });
            actions.append(remove);
        }
        if (index === values.length - 1) {
            const add = document.createElement('button');
            add.type = 'button';
            add.className = 'ui-icon-button';
            add.textContent = '+';
            add.title = '添加提交';
            add.setAttribute('aria-label', '添加 Gerrit 提交');
            add.disabled = values.length >= MAX_DRYRUN_LINKS;
            add.addEventListener('click', () => {
                renderDryrunLinks([...dryrunLinks(), '']);
                [...container.querySelectorAll('input')].at(-1)?.focus();
            });
            actions.append(add);
        }
        row.append(input, actions);
        container.append(row);
    });
    clearDryrunResult();
}

function dryrunLinks() {
    return Array.from(qs('dryrun-links').querySelectorAll('input'), input => input.value.trim());
}

async function dryRunProfile() {
    const generation = ++dryrunGeneration;
    try {
        if (qs('automation-flash-mode').value !== 'build') throw new Error('仅 SDK 编译模式支持 Gerrit 匹配');
        const profileId = qs('automation-profile').value;
        if (!profileId) throw new Error('请先选择运行模板');
        const links = dryrunLinks().filter(Boolean);
        if (!links.length) throw new Error('请输入 Gerrit 提交链接');
        const result = qs('dryrun-result');
        result.textContent = '正在读取并匹配 Gerrit 提交…';
        const data = await api(`/api/automation/profiles/${encodeURIComponent(profileId)}/dry-run`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({change_urls: links}),
        });
        if (generation !== dryrunGeneration) return;
        result.textContent = data.results.map(item =>
            `Change ${item.change_id} / ${item.patchset} · ${item.project} · ${item.branch} · ${item.matched ? '匹配' : '未匹配'}`
        ).join('\n');
        toast('匹配完成（未创建任务）');
    } catch (err) {
        if (generation !== dryrunGeneration) return;
        qs('dryrun-result').textContent = err.message;
        toast(err.message);
    }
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
window.GmsWorkspaceTabs.bind(qs('ats-run-tabs'));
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
        // List and statistics are independent of SDK discovery and remote
        // inventory. Request the active list before warming wizard dependencies.
        await settle([
            loadDashboard(options), loadRuns(options), loadConvergenceSessions(options),
            ...(pane === 'plans' ? [loadTestPlans(options)] : []),
            ...(pane === 'ops' ? [loadOpsEvents(options)] : []),
        ]);
        await settle([loadBuildConfig(options), loadClusterWorkers(options), loadWorkerStatus(options), loadOpsStatus(options)]);
        await settle([loadTestSuitesForAutomation(options)]);
        await settle([loadDevices(false, options), loadProfiles(options), loadBuildJobs(options)]);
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
        if (current() && activeWorkflowPane === 'events' && selectedRunId) await settle([refreshSelectedEvents()]);
        if (!current()) return;
    }
    if (activeWorkflowPane === 'plans' && (!initial || pane !== 'plans')) await settle([loadTestPlans({signal})]);
    if (activeWorkflowPane === 'convergence' && (!initial || pane !== 'convergence')) await settle([loadConvergenceSessions({signal})]);
    if (activeWorkflowPane === 'ops' && (!initial || pane !== 'ops')) await settle([loadOpsEvents({signal})]);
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
    if (atsInitialFlight || document.documentElement.dataset.initialDataState !== 'settled' || userIsEditing() || document.querySelector('#workflow-pane-plan-editor.show, #workflow-pane-plan-import.show, #workflow-pane-plan-history.show, #workflow-pane-convergence-create.show, #workflow-pane-convergence-detail.show')) return;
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
        if (current() && activeWorkflowPane === 'convergence') await loadConvergenceSessions(options);
        if (current() && activeWorkflowPane === 'ops') {
            await Promise.all([loadOpsStatus(options), loadOpsEvents(options)]);
        }
        if (current() && activeWorkflowPane === 'build') {
            await loadBuildJobs(options);
            if (current() && selectedBuildJobId) await loadBuildLog(selectedBuildJobId, {silent: true, signal});
        }
        if (current() && activeWorkflowPane === 'events' && selectedRunId) {
            await loadEvents(selectedRunId, options);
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
    const createActions = document.querySelectorAll('.ats-actions [data-workflow="create"], #ats-new-plan, #ats-new-convergence, #ats-plan-menu [data-click="openPlanImport"]');
    const refresh = document.querySelector('.ats-actions [data-click="loadAll"]');
    createActions.forEach(button => { button.disabled = true; });
    if (refresh) refresh.disabled = true;
    const signal = atsReads.begin('initial');
    const pending = window.GmsEmbeddedWorkspace.trackInitialData(loadAtsData(true, true, signal));
    atsInitialFlight = pending.then(() => {
        createActions.forEach(button => { button.disabled = false; });
        if (initialRunRestore && activeWorkflowPane === 'runs') {
            loadEvents(initialRunRestore, {view:initialRunView}).catch(error => {
                switchWorkflowPane('runs', {load:false});
                toast('打开 ATS 任务失败：' + error.message);
            });
        } else focusRunFromDeepLink();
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


function jumpToDeviceAoa() {
    setTaskWizardStep(ATS_WIZARD_STEP.DEVICE);
    jumpTaskField('automation-aoa-profile');
}

// act-bridge 委托目标（替代历史 inline handler）。
function onLunchTargetChange(){if(typeof syncSystemLunchInputVisibility==='function')syncSystemLunchInputVisibility();invalidateRunPreflight();updateStepIndicators();}
function refreshLunchOptionsForced(){refreshLunchOptions({forceRefresh:true});}
function onAutomationWorkerChange(){clearRetryReportSelection();syncAutomationWorkspaceSelection();loadDevices(true);loadTestSuitesForAutomation();updateStepIndicators();}
function onTestTypeChange(){clearRetryReportSelection();renderSuiteOptions();syncPartitionPresetFromTestType({invalidate:true});syncAutomationWorkspaceSelection();updateStepIndicators();}
function onTestSuiteChange(){clearRetryReportSelection();if(typeof loadRetryReportOptions==='function')loadRetryReportOptions();syncAutomationWorkspaceSelection();updateStepIndicators();}
