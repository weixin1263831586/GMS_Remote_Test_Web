// Automation page devices chunk; loaded by page.html in dependency order.

async function loadDevices(forceRefresh = false, {signal} = {}) {
    if (this?.matches?.('button[data-busy-size]')) {
        return withActionButtonBusy(this, '刷新中', async () => {
            if (await loadDevices(forceRefresh, {signal})) toast('设备列表已刷新');
        });
    }
    return withAtsRead('devices', signal, currentSignal => readDevices(forceRefresh, currentSignal));
}

async function readDevices(forceRefresh, signal) {
    try {
        const workerId = selectedWorkerId();
        const endpoint = isLocalAutomationWorker(workerId)
            ? `/api/devices/list?force_refresh=${forceRefresh ? '1' : '0'}`
            : `/api/cluster/devices?worker_id=${encodeURIComponent(workerId)}`;
        const payload = await window.GmsApi.requestJson(endpoint, {cache: 'no-store', signal});
        if (signal.aborted || workerId !== selectedWorkerId()) return false;
        connectedDevices = isLocalAutomationWorker(workerId) ? payload : (payload.devices || []);
        const items = Array.isArray(connectedDevices) ? connectedDevices : [];
        qs('automation-device-list').innerHTML = items.length
            ? items.map(d => {
                const id = d.id || d.device_id || d.serial || d.serial_no || '';
                const deviceState = isLocalAutomationWorker(workerId)
                    ? (d.locked ? 'allocated' : (d.status || 'available'))
                    : (d.state || 'unknown');
                const unavailable = isLocalAutomationWorker(workerId)
                    ? Boolean(d.locked || ['offline', 'unauthorized', 'unknown', 'fastboot'].includes(deviceState))
                    : Boolean(d.claimed || deviceState !== 'available');
                const transport = String(d.transport || d.properties?.transport || '').toLowerCase();
                const sourceWorker = d.adb_proxy_source_worker_id
                    || d.properties?.adb_proxy_source_worker_id
                    || d.usbip_source_worker_id
                    || d.properties?.usbip_source_worker_id
                    || '';
                const transportLabel = transport === 'adb_proxy'
                    ? ` · ADB Proxy${sourceWorker ? ` · ${sourceWorker}` : ''} · 仅免刷机测试`
                    : (transport === 'usbip'
                        ? ` · USB/IP${sourceWorker ? ` · ${sourceWorker}` : ''}`
                        : '');
                const label = `${id}${transportLabel}${unavailable ? `（${statusLabel(deviceState)}）` : ''}`;
                const flashUnsupported = currentFlashMode() !== 'skip' && transport === 'adb_proxy';
                return `<label class="checkbox-item ui-choice-row${unavailable || flashUnsupported ? ' muted' : ''}"><input type="checkbox" value="${esc(id)}" data-transport="${esc(transport)}" data-base-disabled="${unavailable ? 'true' : 'false'}"${unavailable || flashUnsupported ? ' disabled' : ''} data-change="handleDeviceSelection" data-r0="el"> <span title="${esc(label)}">${esc(label)}</span></label>`;
            }).join('')
            : '<div class="muted">未发现设备</div>';
        restoreAtsDeviceSelection();
        handleFlashModeChange({invalidate: false});
        updateStepIndicators();
        return true;
    } catch (err) { if (!signal.aborted) toast(err.message); return false; }
}

async function loadTestSuitesForAutomation({signal} = {}) {
    return withAtsRead('suites', signal, readTestSuitesForAutomation);
}

async function readTestSuitesForAutomation(signal) {
    try {
        const previousType = qs('automation-test-type')?.value || '';
        const previousSuite = qs('automation-test-suite')?.value || '';
        const workerId = selectedWorkerId();
        const endpoint = isLocalAutomationWorker(workerId) ? '/api/test/suites'
            : `/api/cluster/suites?worker_id=${encodeURIComponent(workerId)}`;
        const data = await window.GmsApi.requestJson(endpoint, {cache: 'no-store', signal});
        if (signal.aborted || workerId !== selectedWorkerId()) return false;
        testSuites = (data.suites || data.data?.suites || [])
            .filter(suite => suite.available !== false)
            .map(suite => ({...suite,
            test_type: suite.test_type || suite.suite_type,
            full_path: suite.full_path || suite.tools_path}));
        qs('automation-test-type').innerHTML = TEST_TYPE_OPTIONS
            .map(type => `<option value="${type}">${type}</option>`).join('');
        setSelectValue('automation-test-type', TEST_TYPE_OPTIONS.includes(previousType) ? previousType : 'CTS');
        renderSuiteOptions(atsWorkspaceContext.suite_path || previousSuite);
    } catch (err) { if (!signal.aborted) toast(err.message); return false; }
}

function renderSuiteOptions(preferredSuite = '') {
    const select = qs('automation-test-suite');
    const grouped = {};
    testSuites.forEach(suite => {
        const groupType = String(suite.test_type || '').trim().toUpperCase();
        if (!groupType) return;
        if (!grouped[groupType]) grouped[groupType] = [];
        grouped[groupType].push(suite);
    });
    const groups = Object.keys(grouped).sort().map(type => {
        const options = grouped[type].sort(compareSuitesNewest).map(suite => {
            const path = suite.tools_path || suite.full_path || '';
            return `<option value="${esc(path)}">${esc(path)}</option>`;
        }).join('');
        return `<optgroup label="${esc(type)}">${options}</optgroup>`;
    }).join('');
    select.innerHTML = groups || '<option value="" disabled>当前 Worker 暂无测试套件</option>';

    const preferred = String(preferredSuite || '');
    const hasPreferred = preferred && Array.from(select.options).some(option => option.value === preferred);
    if (hasPreferred) {
        select.value = preferred;
    } else {
        const suiteType = suiteTypeForTest(qs('automation-test-type').value);
        const latest = testSuites
            .filter(suite => String(suite.test_type || '').trim().toUpperCase() === suiteType)
            .sort(compareSuitesNewest)[0];
        select.value = latest ? (latest.tools_path || latest.full_path || '') : '';
    }
    invalidateRunPreflight();
    syncAutomationWorkspaceSelection();
    updateStepIndicators();
}
