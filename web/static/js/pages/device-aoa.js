// 测试界面「设备AOA」快捷执行弹框：选择设备与已保存 AOA 配置文件直接回放，
// 复用 /api/devices/aoa/profiles 与 /api/devices/aoa/recover。
'use strict';

const DEVICE_AOA_PROFILE_STORAGE_KEY = 'gms_device_aoa_last_profile_id';
let deviceAoaRunning = false;
let deviceAoaProfiles = [];
let deviceAoaLoadRevision = 0;

function deviceAoaNormalizeId(device) {
    return typeof device === 'string'
        ? device
        : String(device?.device_id || device?.serial_no || device?.serial || '');
}

function deviceAoaDisplaySerial(device) {
    if (typeof device === 'string') return device;
    return String(device?.serial_no || device?.serial || '') || deviceAoaNormalizeId(device);
}

function deviceAoaResolveWorker(device = null) {
    if (device && typeof device === 'object') {
        const direct = device.cluster_worker_id || device.worker_id || '';
        if (direct) return String(direct);
    }
    return String(
        (typeof workspaceWorkerId === 'function' && workspaceWorkerId())
        || (typeof workspaceLocalWorkerId === 'function' && workspaceLocalWorkerId())
        || ''
    );
}

function deviceAoaCandidateDevices() {
    const list = Array.isArray(state.devices) ? state.devices : [];
    return list.filter(device => {
        if (typeof device === 'string') return Boolean(device.trim());
        if (device?.transport === 'adb_proxy') return false;
        const status = typeof workspaceDeviceStatus === 'function'
            ? workspaceDeviceStatus(device)
            : String(device?.status || device?.state || '').toLowerCase();
        return !['offline', 'absent'].includes(status);
    });
}

function deviceAoaStatusSuffix(device) {
    if (!device || typeof device === 'string') return '';
    if (device.claim_status === 'review_required') return '（占用待审核）';
    if (device.locked) return '（已占用）';
    const status = typeof workspaceDeviceStatus === 'function'
        ? workspaceDeviceStatus(device)
        : String(device.status || device.state || '').toLowerCase();
    if (status === 'usb_only') return '（USB-HID / AOA）';
    if (status === 'unresponsive') return '（ADB 无响应）';
    if (status === 'unauthorized') return '（未授权）';
    return '';
}

function renderDeviceAoaTargets() {
    const select = document.getElementById('device-aoa-target');
    if (!select) return [];
    const candidates = deviceAoaCandidateDevices();
    const selectedIds = Array.from(state.selectedDevices || []);
    const options = candidates.map(device => {
        const id = deviceAoaNormalizeId(device);
        const serial = deviceAoaDisplaySerial(device);
        const label = typeof GmsUi?.deviceLabel === 'function' && typeof device === 'object'
            ? GmsUi.deviceLabel(serial, device)
            : serial;
        const suffix = deviceAoaStatusSuffix(device);
        return typeof GmsUi?.deviceOption === 'function'
            ? GmsUi.deviceOption(id, serial, label, suffix)
            : new Option(`${label}${suffix}`, id);
    });
    if (typeof GmsUi?.replaceSelectOptions === 'function') {
        GmsUi.replaceSelectOptions(
            select,
            options.length ? options : [new Option('（当前测试主机无可用 USB 设备）', '')]
        );
    } else {
        select.replaceChildren(...(options.length ? options : [new Option('（当前测试主机无可用 USB 设备）', '')]));
    }
    const preferred = selectedIds.find(id => candidates.some(d => deviceAoaNormalizeId(d) === id));
    if (preferred) {
        select.value = preferred;
    } else if (candidates.length) {
        select.value = deviceAoaNormalizeId(candidates[0]);
    }
    return candidates;
}

function onDeviceAoaProfileChange() {
    const select = document.getElementById('device-aoa-profile');
    const waitInput = document.getElementById('device-aoa-wait');
    const hint = document.getElementById('device-aoa-profile-hint');
    const profile = deviceAoaProfiles.find(item => item.id === (select?.value || '')) || null;
    if (select) select.title = profile ? profile.name : '';
    if (profile && waitInput) {
        const waitSeconds = Math.max(1, Math.min(600, Number(profile.wait_adb_seconds) || 60));
        waitInput.value = String(waitSeconds);
    }
    if (!hint) return;
    delete hint.dataset.state;
    if (!profile) {
        hint.textContent = deviceAoaProfiles.length
            ? '请选择一个 AOA 配置文件。'
            : '暂无可用配置，请先在「设备管理 -> AOA工作台」录制并保存配置。';
        return;
    }
    const count = Array.isArray(profile.commands) ? profile.commands.length : 0;
    const updated = typeof formatLocalTimestamp === 'function'
        ? formatLocalTimestamp(profile.updated_at || profile.created_at, {precision: 'minute', fallback: '-'})
        : (profile.updated_at || profile.created_at || '-');
    hint.textContent = `${profile.name} · ${count} 条命令 · 默认 ADB 等待 ${profile.wait_adb_seconds || 60}s · 更新 ${updated}`;
    hint.title = hint.textContent;
}

async function loadDeviceAoaProfiles() {
    const revision = ++deviceAoaLoadRevision;
    const select = document.getElementById('device-aoa-profile');
    const hint = document.getElementById('device-aoa-profile-hint');
    const submit = document.getElementById('device-aoa-submit');
    if (!select) return;
    select.disabled = true;
    if (submit) submit.disabled = true;
    select.replaceChildren(new Option('正在加载配置…', ''));
    if (hint) {
        delete hint.dataset.state;
        hint.textContent = '正在加载已保存的 AOA 配置文件…';
    }
    try {
        const payload = await window.GmsApi.requestJson('/api/devices/aoa/profiles', {cache: 'no-store'});
        if (revision !== deviceAoaLoadRevision) return;
        const data = payload.data || payload;
        deviceAoaProfiles = Array.isArray(data.profiles) ? data.profiles : [];
        select.replaceChildren(new Option(
            deviceAoaProfiles.length ? '请选择 AOA 配置文件' : '暂无可用配置，请先在 AOA 工作台保存',
            ''
        ));
        deviceAoaProfiles.forEach(profile => {
            const count = Array.isArray(profile.commands) ? profile.commands.length : 0;
            select.add(new Option(`${profile.name}（${count} 条）`, profile.id));
        });
        let savedId = '';
        try { savedId = window.gmsReadPrivateStorage?.(DEVICE_AOA_PROFILE_STORAGE_KEY) || ''; } catch (_) {}
        if (savedId && deviceAoaProfiles.some(p => p.id === savedId)) {
            select.value = savedId;
        } else if (deviceAoaProfiles.length === 1) {
            select.value = deviceAoaProfiles[0].id;
        }
        select.disabled = !deviceAoaProfiles.length;
        if (submit) submit.disabled = !deviceAoaProfiles.length;
        onDeviceAoaProfileChange();
    } catch (error) {
        if (revision !== deviceAoaLoadRevision) return;
        deviceAoaProfiles = [];
        select.replaceChildren(new Option('配置加载失败，请重新打开弹框重试', ''));
        if (hint) {
            hint.dataset.state = 'error';
            hint.textContent = `AOA 配置加载失败：${error.message}`;
        }
    }
}

function isDeviceAoaConflictRunning() {
    return deviceAoaRunning
        || (typeof aoaPanelState !== 'undefined' && Boolean(aoaPanelState.running || aoaPanelState.recording));
}

function deviceAoaCreateControlId() {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
        return `pb-${crypto.randomUUID()}`;
    }
    return `pb-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

async function openDeviceAoaModal() {
    if (isDeviceAoaConflictRunning()) {
        showToast('当前已有 AOA 任务或录制正在进行，请等待完成后再试', 'warning');
        return;
    }
    const candidates = renderDeviceAoaTargets();
    if (!candidates.length) {
        const onlyProxy = typeof selectedAdbProxyDeviceIds === 'function' && selectedAdbProxyDeviceIds().length > 0;
        showToast(
            onlyProxy
                ? 'ADB Proxy 远程设备不支持设备 AOA，请在设备来源主机或本地/USB/IP 设备上操作'
                : '当前测试主机没有可执行 AOA 的本地/USB 设备，请先刷新设备列表',
            'warning'
        );
        return;
    }
    const loading = loadDeviceAoaProfiles();
    ModalManager.open('device-aoa-modal');
    await loading;
}

function closeDeviceAoaModal() {
    ModalManager.close('device-aoa-modal');
}

function setDeviceAoaButtonBusy(busy) {
    const btn = document.getElementById('device-aoa-btn');
    if (!btn) return;
    btn.disabled = busy;
    if (typeof GmsUi?.testEmoji === 'function') {
        btn.innerHTML = busy
            ? `${GmsUi.testEmoji('🎮')} 执行中...`
            : `${GmsUi.testEmoji('🎮')} 设备AOA`;
    } else {
        btn.textContent = busy ? '执行中...' : '设备AOA';
    }
}

async function awaitDeviceAoaCommand(workerId, deviceLabel, payload) {
    if (!payload?.accepted) return payload;
    const phaseLabels = {
        running: '执行中',
        reconnecting: 'USB 重连中',
        checking: '检查页面',
        verifying: '验证结果',
        skipped: '已跳过',
        completed: '已完成',
        failed: '执行失败',
        cancelled: '已停止',
    };
    return aoaAwaitCommand(payload, {
        trackPlayback: false,
        onProgress: ev => {
            const phase = ev.phase || 'running';
            const index = Number(ev.index);
            const total = Number(ev.total);
            const progress = index >= 1 && total >= 1 ? `${index}/${total}` : '';
            const cmd = ev.command ? ` ${ev.command}` : '';
            const level = phase === 'failed' ? 'error' : phase === 'completed' ? 'success' : 'info';
            addWorkerLog(workerId, `[AOA ${deviceLabel}] ${phaseLabels[phase] || phase} ${progress}${cmd}`.trim(), level);
        },
    });
}

async function submitDeviceAoa() {
    if (isDeviceAoaConflictRunning()) {
        showToast('当前已有 AOA 任务或录制正在进行，请等待完成后再试', 'warning');
        return;
    }
    const targetId = document.getElementById('device-aoa-target')?.value || '';
    const profileId = document.getElementById('device-aoa-profile')?.value || '';
    const rawWait = Number(document.getElementById('device-aoa-wait')?.value);
    if (!targetId) {
        showToast('请选择目标设备', 'warning');
        return;
    }
    const profile = deviceAoaProfiles.find(item => item.id === profileId) || null;
    if (!profile) {
        showToast('请选择 AOA 配置文件', 'warning');
        return;
    }
    if (!Array.isArray(profile.commands) || !profile.commands.length) {
        showToast('所选 AOA 配置命令为空，请先在 AOA 工作台完善', 'warning');
        return;
    }
    const targetDevice = (state.devices || []).find(d => deviceAoaNormalizeId(d) === targetId) || null;
    if (targetDevice?.claim_status === 'review_required') {
        const serial = deviceAoaDisplaySerial(targetDevice);
        showToast(`设备 ${serial} 的占用待审核，请先到设备管理页核对并「审核释放」`, 'warning');
        return;
    }
    const workerId = deviceAoaResolveWorker(targetDevice);
    if (!workerId) {
        showToast('未能识别当前测试主机（Worker），请刷新页面后重试', 'warning');
        return;
    }
    const targetSerial = typeof serialForWorker === 'function'
        ? serialForWorker(targetId, workerId)
        : targetId;
    const displaySerial = targetDevice ? deviceAoaDisplaySerial(targetDevice) : targetSerial;
    const waitSeconds = Number.isFinite(rawWait) && rawWait >= 1
        ? Math.min(600, Math.round(rawWait))
        : Math.max(1, Number(profile.wait_adb_seconds) || 60);

    try { window.gmsWritePrivateStorage?.(DEVICE_AOA_PROFILE_STORAGE_KEY, profile.id); } catch (_) {}
    closeDeviceAoaModal();

    deviceAoaRunning = true;
    const acquiredPanelLock = typeof aoaPanelState !== 'undefined' && !aoaPanelState.running;
    if (acquiredPanelLock) aoaPanelState.running = true;
    setDeviceAoaButtonBusy(true);
    addWorkerLog(workerId, `[AOA ${displaySerial}] 开始执行配置「${profile.name}」（${profile.commands.length} 条命令，ADB 等待 ${waitSeconds}s）`, 'info');
    showToast(`正在对 ${displaySerial} 执行 AOA：${profile.name}`, 'info');

    try {
        const response = await window.GmsApi.requestJson('/api/devices/aoa/recover', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                worker_id: workerId,
                device: targetSerial,
                profile_id: profile.id,
                wait_adb_seconds: waitSeconds,
                playback_control_id: deviceAoaCreateControlId(),
            }),
        });
        const accepted = response.data || response;
        const result = await awaitDeviceAoaCommand(workerId, displaySerial, accepted);
        const entry = result?.entries?.[0] || result || {};
        const parts = [`[AOA ${displaySerial}] 执行完成：${profile.name}`];
        if (entry.commands_executed !== undefined) {
            parts.push(`命令 ${entry.commands_executed}/${entry.commands_total}`);
        }
        if (entry.adb_recovered !== undefined) {
            parts.push(`ADB ${entry.adb_recovered ? '已恢复' : `未恢复（${entry.adb_state || 'absent'}）`}`);
        }
        const ok = result?.success !== false && entry.adb_recovered !== false;
        addWorkerLog(workerId, parts.join(' · '), ok ? 'success' : 'warning');
        showToast(ok ? `AOA 执行完成：${displaySerial}` : `AOA 已执行但 ADB 尚未恢复：${displaySerial}`, ok ? 'success' : 'warning');
    } catch (error) {
        const reason = error?.details?.reason === 'device_claim_review_required'
            ? `设备 ${displaySerial} 占用已隔离待审核，请到设备管理页执行「审核释放」`
            : (error?.message || 'AOA 执行失败');
        addWorkerLog(workerId, `[AOA ${displaySerial}] 执行失败：${reason}`, 'error');
        showToast(`AOA 执行失败：${reason}`, 'error');
    } finally {
        deviceAoaRunning = false;
        if (acquiredPanelLock && typeof aoaPanelState !== 'undefined') {
            aoaPanelState.running = false;
        }
        setDeviceAoaButtonBusy(false);
        if (typeof loadDevices === 'function') {
            Promise.resolve(loadDevices(true)).catch(() => {});
        }
    }
}
