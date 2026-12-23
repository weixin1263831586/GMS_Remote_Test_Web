let grfConfigExtra = {};
let grfConfigReadRequest = 0;
let vendorLunchOptions = [];
let vendorLunchDiscoveryRequest = 0;

function formatGrfConfigSummary(cfg) {
    if (!cfg || typeof cfg !== 'object') return '';
    const parts = [];
    if (cfg.platform_soc) parts.push(`SoC: ${cfg.platform_soc}`);
    if (cfg.build_thread) parts.push(`线程: ${cfg.build_thread}`);
    if (cfg.build_number) parts.push(`构建号: ${cfg.build_number}`);
    if (cfg.kernel_dts) parts.push(`DTS: ${cfg.kernel_dts}`);
    return parts.join(' · ');
}

function updateGrfConfigStatusFromExtra(prefix = '已加载 config.json') {
    const status = qs('build-grf-config-status');
    const preview = qs('build-grf-config-preview');
    const details = qs('build-grf-config-details');
    const keys = Object.keys(grfConfigExtra || {});
    if (!keys.length) {
        if (status) {
            status.textContent = '选择 System SDK 后自动读取根目录 config.json';
            status.title = status.textContent;
        }
        if (preview) {
            preview.textContent = '';
            preview.hidden = true;
        }
        if (details) {
            details.open = false;
            details.dataset.empty = 'true';
        }
        return;
    }
    const summary = formatGrfConfigSummary(grfConfigExtra);
    if (status) {
        status.textContent = summary ? `${prefix} · ${summary}` : prefix;
        status.title = `${status.textContent}（点击展开完整内容）`;
    }
    if (preview) {
        preview.textContent = JSON.stringify(grfConfigExtra, null, 2);
        preview.hidden = false;
    }
    if (details) details.dataset.empty = 'false';
}

function clearGrfConfigExtra(statusText = '') {
    grfConfigExtra = {};
    updateGrfConfigStatusFromExtra();
    const status = qs('build-grf-config-status');
    if (status && statusText) {
        status.textContent = statusText;
        status.title = statusText;
    }
}

function syncSystemLunchInputVisibility() {
    const select = qs('build-lunch-target');
    const input = qs('build-system-lunch-input');
    if (!input) return;
    const manual = currentBuildArchitecture() === 'grf_ssi' && select?.value === '__manual__';
    input.hidden = !manual;
    if (manual) input.focus();
}

function ensureSystemLunchOption(target) {
    const clean = String(target || '').trim();
    const select = qs('build-lunch-target');
    if (!select || !clean) return;
    let existing = Array.from(select.options).find(opt => opt.value === clean);
    if (!existing) {
        const placeholder = Array.from(select.options).find(opt => !opt.value);
        if (placeholder) placeholder.remove();
        const manualOpt = Array.from(select.options).find(opt => opt.value === '__manual__');
        existing = new Option(clean, clean);
        if (manualOpt) select.insertBefore(existing, manualOpt);
        else select.append(existing);
    }
    if (currentBuildArchitecture() === 'grf_ssi' && !Array.from(select.options).some(opt => opt.value === '__manual__')) {
        select.append(new Option('手动输入…', '__manual__'));
    }
    select.value = clean;
    select.disabled = false;
    if (qs('build-system-lunch-input')) {
        qs('build-system-lunch-input').value = clean;
        qs('build-system-lunch-input').hidden = true;
    }
}

function renderVendorLunchOptions(items = [], preferred = '') {
    const select = qs('build-vendor-lunch-select');
    const input = qs('build-vendor-lunch-target');
    if (!select) return;
    const currentVal = String(preferred || input?.value || '').trim();
    const unique = [];
    for (const item of items || []) {
        const val = String(item || '').trim();
        if (val && !unique.includes(val)) unique.push(val);
    }
    if (currentVal && !unique.includes(currentVal)) unique.unshift(currentVal);
    const opts = [
        ...(unique.length ? [] : [new Option('请选择或自动读取 Vendor Lunch', '')]),
        ...unique.map(val => new Option(val, val)),
        new Option('手动输入…', '__manual__'),
    ];
    select.replaceChildren(...opts);
    if (currentVal) {
        select.value = currentVal;
        if (input) {
            input.value = currentVal;
            input.hidden = true;
        }
    } else {
        select.value = '';
        if (input) input.hidden = true;
    }
}

function resetGrfVendorLunchSelection() {
    vendorLunchOptions = [];
    vendorLunchDiscoveryRequest += 1;
    const input = qs('build-vendor-lunch-target');
    if (input) {
        input.value = '';
        input.hidden = true;
    }
    renderVendorLunchOptions([], '');
}

function onVendorLunchSelectChange() {
    const select = qs('build-vendor-lunch-select');
    const input = qs('build-vendor-lunch-target');
    if (!select) return;
    if (select.value === '__manual__') {
        if (input) {
            input.hidden = false;
            input.focus();
        }
    } else {
        if (input) {
            input.value = select.value || '';
            input.hidden = true;
        }
    }
    invalidateRunPreflight();
}

async function refreshVendorLunchOptions(vendorWorkspace) {
    const serverId = qs('build-server')?.value || '';
    const cleanWs = String(vendorWorkspace || '').trim();
    if (!serverId || !cleanWs || currentBuildArchitecture() !== 'grf_ssi') return;
    const requestId = ++vendorLunchDiscoveryRequest;
    try {
        const password = await getBuildPassword(serverId);
        const data = await api('/api/build/discover/lunch-options', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                server_id: serverId,
                workspace: cleanWs,
                server_password: password,
                force_refresh: false,
            }),
        });
        if (requestId !== vendorLunchDiscoveryRequest) return;
        if ((qs('build-vendor-workspace')?.value.trim() || '') !== cleanWs) return;
        vendorLunchOptions = Array.isArray(data?.items) ? data.items : [];
        renderVendorLunchOptions(vendorLunchOptions, qs('build-vendor-lunch-target')?.value || '');
    } catch (_) {
        // 静默回退：保留 config.json 读取值或手动输入项。
    }
}

function currentBuildArchitecture() {
    return qs('build-architecture')?.value === 'grf_ssi' ? 'grf_ssi' : 'single_sdk';
}

function renderVendorSdkSourceOptions() {
    const select = qs('build-vendor-sdk-source');
    const wsInput = qs('build-vendor-workspace');
    if (!select) return;
    const currentWs = wsInput?.value.trim() || '';
    const sources = registeredSdkSources();
    const options = sources.map(source => {
        const option = new Option(`${source.label || source.source_id}（${source.repo_root}）`, source.source_id);
        option.dataset.workspace = source.repo_root;
        return option;
    });
    const manualOption = new Option('手动输入路径…', '__manual__');
    select.replaceChildren(new Option('请选择已登记 Vendor SDK', ''), ...options, manualOption);
    const matched = options.find(opt => opt.dataset.workspace === currentWs);
    if (matched) {
        select.value = matched.value;
        if (wsInput) wsInput.hidden = true;
    } else if (currentWs) {
        select.value = '__manual__';
        if (wsInput) wsInput.hidden = false;
    } else {
        select.value = '';
        if (wsInput) wsInput.hidden = true;
    }
}

function onVendorSdkSourceChange() {
    const select = qs('build-vendor-sdk-source');
    const wsInput = qs('build-vendor-workspace');
    const selected = select?.selectedOptions?.[0];
    resetGrfVendorLunchSelection();
    if (select?.value === '__manual__') {
        if (wsInput) {
            wsInput.hidden = false;
            wsInput.focus();
        }
    } else {
        if (wsInput) {
            wsInput.value = selected?.dataset?.workspace || '';
            wsInput.hidden = true;
        }
        if (wsInput?.value) void refreshVendorLunchOptions(wsInput.value);
    }
    invalidateRunPreflight();
}

function setBuildArchitecture(value) {
    const normalized = value === 'grf_ssi' ? 'grf_ssi' : 'single_sdk';
    if (qs('build-architecture')) qs('build-architecture').value = normalized;
    document.querySelectorAll('input[name="build-architecture-choice"]').forEach(input => {
        input.checked = input.value === normalized;
    });
}

function setBuildCleanMode(value) {
    const normalized = value === 'make_clean' ? 'make_clean' : 'incremental';
    if (qs('build-clean-mode')) qs('build-clean-mode').value = normalized;
    document.querySelectorAll('input[name="build-clean-mode-choice"]').forEach(input => {
        input.checked = input.value === normalized;
    });
}

function syncBuildArchitectureFields({invalidate = true, adjustDefaultCommand = false} = {}) {
    const arch = currentBuildArchitecture();
    setBuildArchitecture(arch);
    const isGrf = arch === 'grf_ssi';
    document.querySelectorAll('#automation-build-fields [data-grf-only]').forEach(el => {
        el.hidden = !isGrf;
    });
    if (qs('build-grf-ssi-fields')) qs('build-grf-ssi-fields').hidden = !isGrf;
    const lunchSelect = qs('build-lunch-target');
    if (lunchSelect) {
        lunchSelect.hidden = false;
        if (!isGrf) {
            const wasManual = lunchSelect.value === '__manual__';
            Array.from(lunchSelect.options)
                .filter(opt => opt.value === '__manual__')
                .forEach(opt => opt.remove());
            if (wasManual) {
                const firstSelectable = Array.from(lunchSelect.options).find(opt => opt.value);
                lunchSelect.value = firstSelectable ? firstSelectable.value : '';
            }
        }
    }
    if (qs('build-sdk-source-label')) qs('build-sdk-source-label').textContent = 'System SDK';
    if (qs('build-lunch-target-label')) qs('build-lunch-target-label').textContent = isGrf ? 'System Lunch' : 'Lunch Target';
    if (isGrf && grfConfigExtra?.system_lunch) {
        ensureSystemLunchOption(grfConfigExtra.system_lunch);
    }
    syncSystemLunchInputVisibility();
    if (adjustDefaultCommand && qs('build-command')) {
        const cur = qs('build-command').value.trim();
        if (isGrf && (!cur || cur.startsWith('./build.sh'))) {
            qs('build-command').value = 'rkbuild_build all';
        } else if (!isGrf && cur === 'rkbuild_build all') {
            qs('build-command').value = './build.sh -UCKApu -J 8';
        }
        syncBuildCommandTitle();
    }
    renderVendorSdkSourceOptions();
    renderVendorLunchOptions(vendorLunchOptions, qs('build-vendor-lunch-target')?.value || '');
    syncBuildSectionState();
    if (invalidate) invalidateRunPreflight();
}

function onBuildArchitectureChange(element) {
    if (element && element.value) setBuildArchitecture(element.value);
    syncBuildArchitectureFields({invalidate: true, adjustDefaultCommand: true});
    if (currentBuildArchitecture() === 'grf_ssi' && selectedBuildWorkspace()) {
        void refreshGrfConfig({silent: true});
    }
}

function onBuildCleanModeChange(element) {
    if (element && element.value) setBuildCleanMode(element.value);
    invalidateRunPreflight();
}

async function refreshGrfConfig({silent = false} = {}) {
    if (currentBuildArchitecture() !== 'grf_ssi') return;
    const serverId = qs('build-server')?.value || '';
    const workspace = selectedBuildWorkspace();
    const status = qs('build-grf-config-status');
    if (!serverId || !workspace) {
        clearGrfConfigExtra('请先选择编译服务器和 System SDK 来源');
        return;
    }
    const requestId = ++grfConfigReadRequest;
    const context = buildSelectionContext(serverId, workspace);
    setBuildControlBusy('build-grf-config-refresh', true);
    if (status) status.textContent = `正在读取 ${workspace}/config.json …`;
    try {
        const password = await getBuildPassword(serverId);
        const data = await api('/api/automation/build/grf-config', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                server_id: serverId,
                workspace,
                server_password: password,
            }),
        });
        if (requestId !== grfConfigReadRequest || context !== buildSelectionContext()) return;
        const payload = data?.data || data || {};
        if (!payload.found) {
            clearGrfConfigExtra(`未在 ${workspace} 根目录发现 config.json（可手动填写 Vendor 与 Lunch）`);
            if (!silent) toast(`未在 ${workspace} 根目录发现 config.json`);
            invalidateRunPreflight();
            return;
        }
        if (payload.error) {
            clearGrfConfigExtra(payload.error);
            if (!silent) toast(payload.error);
            invalidateRunPreflight();
            return;
        }
        const parsed = payload.config && typeof payload.config === 'object' ? payload.config : {};
        grfConfigExtra = {...parsed};
        if (parsed.Android_VENDOR_SDK && qs('build-vendor-workspace')) {
            qs('build-vendor-workspace').value = String(parsed.Android_VENDOR_SDK);
            renderVendorSdkSourceOptions();
            void refreshVendorLunchOptions(String(parsed.Android_VENDOR_SDK));
        }
        if (parsed.system_lunch) {
            ensureSystemLunchOption(String(parsed.system_lunch));
        }
        if (parsed.vendor_lunch && qs('build-vendor-lunch-target')) {
            qs('build-vendor-lunch-target').value = String(parsed.vendor_lunch);
            renderVendorLunchOptions(vendorLunchOptions, String(parsed.vendor_lunch));
        }
        updateGrfConfigStatusFromExtra('已自动读取 config.json');
        syncBuildSectionState();
        invalidateRunPreflight();
        if (!silent) toast(`已读取 config.json：${parsed.system_lunch || ''} + ${parsed.vendor_lunch || ''}`);
    } catch (err) {
        if (requestId !== grfConfigReadRequest) return;
        clearGrfConfigExtra(`读取 config.json 失败：${err.message}`);
        if (!silent) toast(err.message);
        invalidateRunPreflight();
    } finally {
        if (requestId === grfConfigReadRequest) {
            setBuildControlBusy('build-grf-config-refresh', false);
        }
    }
}

function collectGrfConfig(workspace, lunchTarget) {
    const vendorWorkspace = qs('build-vendor-workspace')?.value.trim() || '';
    const vendorLunch = qs('build-vendor-lunch-target')?.value.trim() || '';
    return {
        ...grfConfigExtra,
        Android_SYSTEM_SDK: workspace,
        Android_VENDOR_SDK: vendorWorkspace,
        system_lunch: lunchTarget,
        vendor_lunch: vendorLunch,
    };
}
