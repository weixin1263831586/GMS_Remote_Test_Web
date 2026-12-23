// Automation page firmware source, upload, partition/GSI & flash-mode chunk;
// extracted from build-config.js and loaded by page.html right after build-config.js.

let automationFirmwarePickerGeneration = 0;
let automationFirmwareUpload = null;
let automationFirmwareUploadHint = null;
let automationLocalFirmwareInput = null;

function invalidateAutomationFirmwarePicker() {
    automationFirmwarePickerGeneration += 1;
    if (automationFirmwareUpload) {
        automationFirmwareUpload.abort();
        automationFirmwareUpload = null;
        if (automationFirmwareUploadHint) automationFirmwareUploadHint.textContent = '本机镜像上传已取消，请重新选择';
        automationFirmwareUploadHint = null;
    }
}

function onAutomationArtifactInput() {
    invalidateAutomationFirmwarePicker();
    syncArtifactMode();
}

const ATS_UPLOAD_FIELDS = Object.freeze({
    'automation-artifact': {kind: 'firmware', hint: 'artifact-mode-hint'},
    'automation-gsi-system': {kind: 'system', hint: 'automation-gsi-system-hint'},
    'automation-gsi-vendor': {kind: 'vendor', hint: 'automation-gsi-vendor-hint'},
});

function automationImageFieldAvailable(id) {
    if (!Object.hasOwn(ATS_UPLOAD_FIELDS, id) ||
        !qs('workflow-pane-create').classList.contains('show')) return false;
    if (id === 'automation-artifact') {
        return atsWizardStep === ATS_WIZARD_STEP.FIRMWARE
            && qs('automation-flash-mode').value === 'firmware'
            && qs('automation-firmware-source').value === 'direct';
    }
    return atsWizardStep === ATS_WIZARD_STEP.TEST && !qs('automation-gsi-fields').hidden;
}

function onPartitionImageInput() {
    const vendor = qs('automation-gsi-vendor');
    if (vendor && document.activeElement === vendor) delete vendor.dataset.autoDerived;
    invalidateAutomationFirmwarePicker();
    invalidateRunPreflight();
}

function browseLocalAutomationFirmware(id = 'automation-artifact') {
    if (typeof id !== 'string') id = 'automation-artifact';
    if (!automationImageFieldAvailable(id)) return;
    if (!automationLocalFirmwareInput) {
        automationLocalFirmwareInput = document.createElement('input');
        automationLocalFirmwareInput.type = 'file';
        automationLocalFirmwareInput.accept = '.img';
        automationLocalFirmwareInput.hidden = true;
        document.body.append(automationLocalFirmwareInput);
    }
    const input = automationLocalFirmwareInput;
    const generation = automationFirmwarePickerGeneration;
    input.value = '';
    input.onchange = () => {
        const file = input.files?.[0];
        if (file && generation === automationFirmwarePickerGeneration) uploadLocalAutomationFirmware(file, id);
    };
    input.click();
}

async function uploadLocalAutomationFirmware(file, id = 'automation-artifact') {
    if (!automationImageFieldAvailable(id)) return;
    if (!file.size || !/\.img$/i.test(file.name)) return toast('请选择有效的 .img 镜像');
    const {kind, hint: hintId} = ATS_UPLOAD_FIELDS[id];
    invalidateAutomationFirmwarePicker();
    const generation = automationFirmwarePickerGeneration;
    const controller = new AbortController();
    automationFirmwareUpload = controller;
    const field = qs(id);
    const hint = qs(hintId);
    automationFirmwareUploadHint = hint;
    // A new local selection must never silently fall back to an old image.
    field.value = '';
    const original = field.value;
    const active = () => generation === automationFirmwarePickerGeneration
        && !controller.signal.aborted && automationImageFieldAvailable(id) && field.value === original;
    if (hint) {
        hint.classList.remove('ready');
        hint.textContent = '准备上传：' + file.name;
    }
    invalidateRunPreflight();
    try {
        const fingerprint = await window.getFirmwareUploadFingerprint(file);
        if (!active()) return;
        const staged = await window.uploadViaUnifiedTransfer(file, {
            chunkSize: 32 * 1024 * 1024, concurrent: 4, fingerprint, signal: controller.signal,
            onProgress: percentage => {
                if (active() && hint) hint.textContent = '上传固件：' + file.name + ' · ' + Math.round(percentage) + '%';
            },
            onReElevate: () => window.GmsApi.requestElevation('上传 ATS 固件', controller.signal),
        });
        if (!active()) return;
        if (!staged?.transfer_id || staged.status !== 'completed') throw new Error('固件尚未完成上传校验，请重试');
        if (hint) hint.textContent = '固件已上传，正在校验并发布…';
        const form = new FormData();
        form.append('ats_upload', 'publish');
        form.append('ats_image_kind', kind);
        form.append('transfer_id', staged.transfer_id);
        const published = await api('/api/burn/firmware', {
            method: 'POST', body: form, signal: controller.signal,
        });
        if (!active()) return;
        if (!published?.artifact_path || !published.sha256) throw new Error('固件发布未返回可信路径');
        field.value = published.artifact_path;
        if (kind === 'firmware') syncArtifactMode();
        else invalidateRunPreflight();
        if (hint) hint.textContent = '已上传并校验：' + file.name;
        else toast('已上传并校验：' + file.name);
    } catch (error) {
        if (active()) {
            if (hint) hint.textContent = '固件上传未完成：' + error.message;
            toast(error.message);
        }
    } finally {
        if (automationFirmwareUpload === controller) {
            automationFirmwareUpload = null;
            automationFirmwareUploadHint = null;
        }
    }
}

function selectedFirmwareShare() {
    return qs('automation-flash-mode').value === 'firmware' &&
        qs('automation-firmware-source').value === 'share'
        ? qs('automation-firmware-share').value : '';
}

function syncFirmwareSourceFields() {
    const shared = qs('automation-firmware-source').value === 'share';
    qs('automation-firmware-direct').hidden = shared;
    qs('automation-firmware-share-field').hidden = !shared;
}

function onFirmwareSourceChange() {
    invalidateAutomationFirmwarePicker();
    atsReads.cancel('firmware-shares');
    syncFirmwareSourceFields();
    invalidateRunPreflight();
    updateStepIndicators();
}

async function loadAutomationFirmwareShares() {
    if (qs('automation-flash-mode').value !== 'firmware' || qs('automation-firmware-source').value !== 'share') return;
    try {
        await withAtsRead('firmware-shares', undefined, async signal => {
            const data = await api('/api/firmware-shares', {signal, cache:'no-store'});
            if (signal.aborted || activeWorkflowPane !== 'create' || atsWizardStep !== 1 ||
                qs('automation-flash-mode').value !== 'firmware' || qs('automation-firmware-source').value !== 'share') return;
            const field = qs('automation-firmware-share');
            const selected = field.value;
            field.replaceChildren(new Option('请选择固件分享', ''), ...(data.records || [])
                .filter(item => item.id)
                .map(item => new Option(String(item.name || item.filename || item.id), String(item.id))));
            if ([...field.options].some(option => option.value === selected)) field.value = selected;
            invalidateRunPreflight();
            updateStepIndicators();
        });
    } catch (error) { if (activeWorkflowPane === 'create') toast(error.message); }
}

async function browseAutomationFirmware() {
    if (qs('automation-flash-mode').value !== 'firmware') return;
    const picker = window.parent?.browseControllerFirmware;
    if (typeof picker !== 'function') return toast('请在系统工作区中选择 Controller 固件');
    invalidateAutomationFirmwarePicker();
    const generation = automationFirmwarePickerGeneration;
    const field = qs('automation-artifact');
    const original = field.value;
    await picker.call(window.parent, {
        scope: 'ats-firmware',
        onSelect: path => {
            if (generation !== automationFirmwarePickerGeneration ||
                !qs('workflow-pane-create').classList.contains('show') ||
                atsWizardStep !== ATS_WIZARD_STEP.FIRMWARE || qs('automation-flash-mode').value !== 'firmware' ||
                qs('automation-firmware-source').value !== 'direct' || field.value !== original) return;
            field.value = path;
            syncArtifactMode();
            qs('automation-artifact-browse').focus({preventScroll:true});
        }
    });
}

function syncArtifactMode() {
    const artifact = qs('automation-artifact')?.value.trim() || '';
    const hint = qs('artifact-mode-hint');
    if (hint) {
        hint.textContent = artifact
            ? '本次运行将直接使用已有固件，源码编译参数已隐藏'
            : '请选择本机或服务器固件，也可输入受支持的下载 URL';
        hint.classList.toggle('ready', Boolean(artifact));
    }
    const buildSection = qs('build-config-section');
    if (buildSection) buildSection.hidden = qs('automation-flash-mode').value !== 'build';
    syncBuildSectionState();
    invalidateRunPreflight();
    updateStepIndicators();
}

function recommendedPartitionPresetForTestType(testType) {
    const normalized = normalizeTestType(testType);
    if (normalized === 'VTS') return 'vts';
    if (normalized === 'CTS-ON-GSI') return 'cts_on_gsi';
    if (normalized === 'GTS-ROOT') return 'gts_root';
    return 'none';
}

function setBootloaderValue(value) {
    const normalized = ['keep', 'unlock', 'lock'].includes(value) ? value : 'keep';
    const hidden = qs('automation-bootloader');
    if (hidden) hidden.value = normalized;
    document.querySelectorAll('input[name="automation-bootloader-choice"]').forEach(radio => {
        radio.checked = radio.value === normalized;
    });
}

function onBootloaderChange(element) {
    if (element && element.value) setBootloaderValue(element.value);
    syncPartitionFields({invalidate: true});
}

function setPartitionPresetValue(value) {
    const normalized = ['none', 'vts', 'cts_on_gsi', 'gts_root', 'custom'].includes(value) ? value : 'none';
    if (qs('automation-gsi-preset')) qs('automation-gsi-preset').value = normalized;
    document.querySelectorAll('input[name="automation-gsi-preset-choice"]').forEach(input => {
        input.checked = input.value === normalized;
    });
}

function syncPartitionPresetFromTestType({invalidate = true} = {}) {
    const presetEl = qs('automation-gsi-preset');
    if (!presetEl || currentFlashMode() === 'skip') return;
    const recommended = recommendedPartitionPresetForTestType(qs('automation-test-type')?.value);
    if (presetEl.value !== recommended) {
        setPartitionPresetValue(recommended);
    }
    onPartitionPresetChange({invalidate});
}

function onPartitionPresetChange(arg = {invalidate: true}) {
    let invalidate = true;
    if (arg && typeof arg === 'object' && 'value' in arg) {
        setPartitionPresetValue(arg.value);
    } else if (arg && typeof arg === 'object' && 'invalidate' in arg) {
        invalidate = Boolean(arg.invalidate);
    }
    const preset = qs('automation-gsi-preset')?.value || 'none';
    const sysCheck = qs('automation-gsi-system-enabled');
    const venCheck = qs('automation-gsi-vendor-enabled');
    const enabled = qs('automation-gsi-enabled');
    if (preset === 'none') {
        if (enabled) enabled.checked = false;
        if (sysCheck) sysCheck.checked = false;
        if (venCheck) venCheck.checked = false;
    } else {
        if (enabled) enabled.checked = true;
        if (preset === 'vts') {
            if (sysCheck) sysCheck.checked = true;
            if (venCheck) venCheck.checked = true;
        } else if (preset === 'cts_on_gsi') {
            if (sysCheck) sysCheck.checked = true;
            if (venCheck) venCheck.checked = false;
        } else if (preset === 'gts_root') {
            if (sysCheck) sysCheck.checked = false;
            if (venCheck) venCheck.checked = true;
        }
    }
    syncPartitionFields({invalidate});
}

function onPartitionToggleChange() {
    const sys = Boolean(qs('automation-gsi-system-enabled')?.checked);
    const ven = Boolean(qs('automation-gsi-vendor-enabled')?.checked);
    const preset = qs('automation-gsi-preset');
    const enabled = qs('automation-gsi-enabled');
    if (enabled) enabled.checked = sys || ven;
    if (preset && preset.value !== 'custom') {
        setPartitionPresetValue((!sys && !ven) ? 'none'
            : (sys && ven) ? 'vts'
            : sys ? 'cts_on_gsi' : 'gts_root');
    }
    syncPartitionFields({invalidate: true});
}

function syncPartitionFields({invalidate = true} = {}) {
    const enabled = qs('automation-gsi-enabled');
    const preset = qs('automation-gsi-preset');
    const skipped = currentFlashMode() === 'skip';
    const partitionSection = qs('automation-partition-section');
    if (partitionSection) partitionSection.hidden = skipped;
    enabled.disabled = skipped;
    if (preset) preset.disabled = skipped;
    document.querySelectorAll('input[name="automation-gsi-preset-choice"]').forEach(input => {
        input.disabled = skipped;
    });
    const active = !skipped && (preset ? preset.value !== 'none' : enabled.checked);
    const needsPostPartitionAoa = active && preset?.value === 'cts_on_gsi';
    const needsFullFirmwareAoa = active && preset?.value === 'cts_on_gsi';
    enabled.checked = active;
    qs('automation-gsi-recovery-field').hidden = !needsPostPartitionAoa;
    qs('automation-gsi-recovery-profile').disabled = !needsPostPartitionAoa;
    qs('automation-aoa-caption').textContent = needsFullFirmwareAoa ? '完整固件后 AOA（必选）'
        : skipped ? '设备 AOA（可选）' : '完整固件后 AOA（可选）';
    const aoaWarning = qs('automation-gsi-aoa-warning');
    if (aoaWarning) {
        const aoaOff = (qs('automation-aoa-profile')?.value || 'off') === 'off';
        aoaWarning.hidden = !needsFullFirmwareAoa || !aoaOff;
    }
    const sceneHint = qs('automation-partition-scene-hint');
    if (sceneHint) {
        const testType = qs('automation-test-type')?.value || 'CTS';
        const hintMap = {
            none: `${testType} 标准场景 · 无需额外分区`,
            vts: 'VTS 场景 · Google system.img + Debug Boot',
            cts_on_gsi: 'CTS-ON-GSI 场景 · 仅 Google system.img',
            gts_root: 'GTS-ROOT 场景 · 仅 Debug Boot',
            custom: '自定义分区烧写组合',
        };
        sceneHint.textContent = hintMap[preset?.value || 'none'] || '按所选测试类型自动匹配';
    }
    const isBuild = qs('automation-flash-mode').value === 'build';
    if (qs('automation-gsi-custom-toggles')) {
        qs('automation-gsi-custom-toggles').hidden = !active || (preset?.value !== 'custom');
    }
    const sysEnabled = active && Boolean(qs('automation-gsi-system-enabled')?.checked);
    const venEnabled = active && Boolean(qs('automation-gsi-vendor-enabled')?.checked);
    const gkiChecked = Boolean(qs('automation-gsi-gki')?.checked ?? true);
    const expectedBootName = gkiChecked ? 'vendor_boot-debug.img' : 'boot-debug.img';
    const gkiLabel = qs('automation-gki-label');
    if (gkiLabel) {
        gkiLabel.textContent = `GKI 镜像 (${expectedBootName})`;
    }
    const manualVendor = venEnabled && !isBuild;
    qs('automation-gsi-fields').hidden = !(sysEnabled || manualVendor || needsPostPartitionAoa);
    if (qs('automation-gsi-system-row')) qs('automation-gsi-system-row').hidden = !sysEnabled;
    if (qs('automation-gsi-vendor-row')) qs('automation-gsi-vendor-row').hidden = !manualVendor;
    if (qs('automation-gsi-vendor-manual-field')) qs('automation-gsi-vendor-manual-field').hidden = !manualVendor;
    if (qs('automation-gsi-vendor-label')) {
        qs('automation-gsi-vendor-label').textContent = 'Debug Boot';
    }
    const vendorInput = qs('automation-gsi-vendor');
    if (vendorInput) {
        vendorInput.placeholder = `默认取自 update.img 同目录（${expectedBootName}）`;
        if (manualVendor) {
            const artifact = (qs('automation-artifact')?.value || '').trim();
            if (artifact.startsWith('/') && /\/update\.img$/i.test(artifact)
                    && (!vendorInput.value.trim() || vendorInput.dataset.autoDerived === 'true')) {
                vendorInput.value = artifact.replace(/\/update\.img$/i, '/' + expectedBootName);
                vendorInput.dataset.autoDerived = 'true';
            }
        }
    }
    qs('automation-gki-field').hidden = !venEnabled;
    qs('automation-gsi-gki').disabled = !venEnabled;
    const lock = document.querySelector('input[name="automation-bootloader-choice"][value="lock"]');
    if (lock) {
        lock.disabled = active;
        if (lock.disabled && qs('automation-bootloader').value === 'lock') setBootloaderValue('keep');
    }
    if (invalidate) {
        if (qs('automation-gsi-fields').hidden) invalidateAutomationFirmwarePicker();
        invalidateRunPreflight();
    }
}

function collectPartitionPlan() {
    if (automationFirmwareUpload) throw new Error('请等待镜像上传及校验完成');
    const active = currentFlashMode() !== 'skip' && (qs('automation-gsi-preset') ? qs('automation-gsi-preset').value !== 'none' : qs('automation-gsi-enabled').checked);
    if (!active) return null;
    const isBuild = qs('automation-flash-mode').value === 'build';
    const sysEnabled = Boolean(qs('automation-gsi-system-enabled')?.checked);
    const venEnabled = Boolean(qs('automation-gsi-vendor-enabled')?.checked);
    if (!sysEnabled && !venEnabled) throw new Error('请至少勾选 Google system.img 或 Debug Boot 镜像之一');
    const system_path = sysEnabled ? qs('automation-gsi-system').value.trim() : '';
    const vendor_from_build = venEnabled && isBuild;
    const vendor_path = (venEnabled && !vendor_from_build) ? (qs('automation-gsi-vendor')?.value.trim() || '') : '';
    const gki = venEnabled ? Boolean(qs('automation-gsi-gki').checked) : true;
    if (sysEnabled && !system_path) throw new Error('请选择 Google System 镜像（system.img）');
    if (venEnabled && !vendor_from_build && !vendor_path) {
        throw new Error(`请选择 Debug Boot 镜像（${gki ? 'vendor_boot-debug.img' : 'boot-debug.img'}）`);
    }
    const presetValue = qs('automation-gsi-preset')?.value || 'none';
    const recovery_profile = presetValue === 'cts_on_gsi' ? qs('automation-gsi-recovery-profile').value : '';
    return {
        ...(system_path ? {system_path} : {}),
        ...(vendor_from_build ? {vendor_from_build: true} : {}),
        ...(vendor_path ? {vendor_path} : {}),
        ...(recovery_profile ? {recovery_profile} : {}),
        gki,
    };
}

async function browsePartitionImage(id) {
    if (!automationImageFieldAvailable(id) || id === 'automation-artifact') return;
    const picker = window.parent?.browseControllerFirmware;
    if (typeof picker !== 'function') return toast('请在系统工作区中选择 Controller 镜像');
    invalidateAutomationFirmwarePicker();
    const generation = automationFirmwarePickerGeneration;
    const field = qs(id);
    const original = field.value;
    const scope = id === 'automation-gsi-vendor' ? 'ats-gsi-vendor' : 'ats-gsi-system';
    await picker.call(window.parent, {scope, onSelect: path => {
        if (generation !== automationFirmwarePickerGeneration || atsWizardStep !== ATS_WIZARD_STEP.TEST
                || !qs('workflow-pane-create').classList.contains('show')
                || qs('automation-gsi-fields').hidden || field.value !== original) return;
        field.value = path;
        delete field.dataset.autoDerived;
        invalidateRunPreflight();
    }});
}

function currentFlashMode() {
    return qs('automation-flash-mode')?.value === 'skip' ? 'skip' : 'firmware';
}

function handleFlashModeChange({invalidate = true} = {}) {
    if (qs('automation-flash-mode').value !== 'build') buildGerritResolutionGeneration += 1;
    invalidateAutomationFirmwarePicker();
    atsReads.cancel('firmware-shares');
    syncFirmwareSourceFields();
    const skip = currentFlashMode() === 'skip';
    if (!skip && qs('automation-gsi-preset')?.value === 'none') {
        const recommended = recommendedPartitionPresetForTestType(qs('automation-test-type')?.value);
        if (recommended !== 'none') {
            setPartitionPresetValue(recommended);
            onPartitionPresetChange({invalidate: false});
        } else {
            syncPartitionFields({invalidate: false});
        }
    } else {
        syncPartitionFields({invalidate: false});
    }
    syncStageRetryVisibility();
    syncGerritMatchVisibility();
    const fields = document.querySelector('.create-fields');
    if (fields) fields.dataset.flashMode = skip ? 'skip' : 'firmware';
    const buildPanel = document.querySelector('.build-panel');
    if (buildPanel) buildPanel.hidden = skip;
    const skipNotice = qs('automation-skip-firmware-notice');
    if (skipNotice) skipNotice.hidden = !skip;
    const hasBuildExtra = qs('automation-flash-mode').value === 'build';
    const hasFirmwareRetry = !document.querySelector('[data-stage-retry-options="firmware"]')?.hidden;
    document.querySelector('.firmware-settings-panel').hidden = skip || (!hasBuildExtra && !hasFirmwareRetry);
    const hint = qs('flash-mode-hint');
    if (hint) {
        hint.textContent = skip
            ? '不编译、不烧写，可选择多台设备'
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
    void ensureBuildLunchOptions();
}
