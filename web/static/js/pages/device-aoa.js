// 测试界面「设备AOA」快捷执行弹框：支持选择一台或多台设备与已保存 AOA 配置文件并行回放，
// 复用 /api/devices/aoa/profiles 与 /api/devices/aoa/recover。
'use strict';

const DEVICE_AOA_PROFILE_STORAGE_KEY = 'gms_device_aoa_last_profile_id';
const deviceAoaRunningDevices = new Map();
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

function deviceAoaTargetSerial(deviceId, workerId) {
    return typeof serialForWorker === 'function'
        ? serialForWorker(deviceId, workerId)
        : deviceId;
}

function deviceAoaRunKey(workerId, serial) {
    return `${String(workerId || '')}::${String(serial || '')}`;
}

function isDeviceAoaDeviceRunning(device) {
    const id = deviceAoaNormalizeId(device);
    const workerId = deviceAoaResolveWorker(device);
    const serial = deviceAoaTargetSerial(id, workerId);
    return deviceAoaRunningDevices.has(deviceAoaRunKey(workerId, serial));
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
    if (isDeviceAoaDeviceRunning(device)) return 'AOA 执行中';
    if (device.claim_status === 'review_required') return '占用待审核';
    if (device.locked) return '已占用';
    const status = typeof workspaceDeviceStatus === 'function'
        ? workspaceDeviceStatus(device)
        : String(device.status || device.state || '').toLowerCase();
    if (status === 'usb_only') return 'USB-HID / AOA';
    if (status === 'unresponsive') return 'ADB 无响应';
    if (status === 'unauthorized') return '未授权';
    return '';
}

function deviceAoaSelectedCheckboxes() {
    const container = document.getElementById('device-aoa-target');
    if (!container) return [];
    return Array.from(container.querySelectorAll('input[type="checkbox"][data-device-id]:not(:disabled)'));
}

function deviceAoaTargetToolbar() {
    return document.querySelector('#device-aoa-modal .device-aoa-target-toolbar');
}

function updateDeviceAoaTargetSummary() {
    const container = document.getElementById('device-aoa-target');
    if (!container) return;
    const boxes = deviceAoaSelectedCheckboxes();
    const checked = boxes.filter(cb => cb.checked).length;
    const summary = deviceAoaTargetToolbar()?.querySelector('.device-aoa-target-summary')
        || container.querySelector('.device-aoa-target-summary');
    if (summary) {
        const runningCount = container.querySelectorAll('input[type="checkbox"][data-running="true"]').length;
        summary.textContent = runningCount > 0
            ? `已选 ${checked} / ${boxes.length} 台可用（${runningCount} 台执行中）`
            : `已选 ${checked} / ${boxes.length} 台可用`;
    }
    updateDeviceAoaSubmitState();
}

function updateDeviceAoaSubmitState() {
    const submit = document.getElementById('device-aoa-submit');
    if (!submit) return;
    const profileSelect = document.getElementById('device-aoa-profile');
    const checkedCount = deviceAoaSelectedCheckboxes().filter(cb => cb.checked).length;
    const hasProfiles = deviceAoaProfiles.length > 0 && !profileSelect?.disabled;
    submit.disabled = !hasProfiles || checkedCount === 0;
    submit.textContent = checkedCount > 1 ? `并行执行 (${checkedCount} 台)` : '开始执行';
}

function renderDeviceAoaTargets() {
    const container = document.getElementById('device-aoa-target');
    if (!container) return [];
    const toolbarHost = deviceAoaTargetToolbar();
    const candidates = deviceAoaCandidateDevices();
    const selectedSet = new Set(Array.from(state.selectedDevices || []));
    container.replaceChildren();
    if (toolbarHost) toolbarHost.replaceChildren();
    if (!candidates.length) {
        const empty = document.createElement('div');
        empty.className = 'device-aoa-pick-empty';
        empty.textContent = '（当前测试主机无可用 USB 设备）';
        container.appendChild(empty);
        updateDeviceAoaSubmitState();
        return [];
    }

    const summary = document.createElement('span');
    summary.className = 'device-aoa-target-summary';
    const actions = document.createElement('div');
    actions.className = 'device-aoa-target-actions';
    const selectAllBtn = document.createElement('button');
    selectAllBtn.type = 'button';
    selectAllBtn.className = 'btn-xxs';
    selectAllBtn.textContent = '全选可用';
    selectAllBtn.addEventListener('click', () => {
        deviceAoaSelectedCheckboxes().forEach(cb => { cb.checked = true; });
        updateDeviceAoaTargetSummary();
    });
    const clearBtn = document.createElement('button');
    clearBtn.type = 'button';
    clearBtn.className = 'btn-xxs';
    clearBtn.textContent = '清空';
    clearBtn.addEventListener('click', () => {
        deviceAoaSelectedCheckboxes().forEach(cb => { cb.checked = false; });
        updateDeviceAoaTargetSummary();
    });
    actions.append(selectAllBtn, clearBtn);
    if (toolbarHost) {
        toolbarHost.append(summary, actions);
    } else {
        const fallbackToolbar = document.createElement('div');
        fallbackToolbar.className = 'device-aoa-target-toolbar';
        fallbackToolbar.append(summary, actions);
        container.appendChild(fallbackToolbar);
    }

    const listEl = document.createElement('div');
    listEl.className = 'device-aoa-picklist';

    const idleCandidates = candidates.filter(d => !isDeviceAoaDeviceRunning(d) && d?.claim_status !== 'review_required');
    const preselectedIds = new Set(
        idleCandidates
            .map(d => deviceAoaNormalizeId(d))
            .filter(id => selectedSet.has(id))
    );
    if (preselectedIds.size === 0 && idleCandidates.length > 0) {
        preselectedIds.add(deviceAoaNormalizeId(idleCandidates[0]));
    }

    candidates.forEach(device => {
        const id = deviceAoaNormalizeId(device);
        const serial = deviceAoaDisplaySerial(device);
        const running = isDeviceAoaDeviceRunning(device);
        const reviewBlocked = device?.claim_status === 'review_required';
        const disabled = running || reviewBlocked;
        const labelText = typeof GmsUi?.deviceLabel === 'function' && typeof device === 'object'
            ? GmsUi.deviceLabel(serial, device)
            : serial;
        const suffix = deviceAoaStatusSuffix(device);

        const row = document.createElement('label');
        row.className = `device-aoa-pick-item${disabled ? ' is-disabled' : ''}`;
        const checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.dataset.deviceId = id;
        if (running) checkbox.dataset.running = 'true';
        checkbox.disabled = disabled;
        checkbox.checked = !disabled && preselectedIds.has(id);
        checkbox.addEventListener('change', updateDeviceAoaTargetSummary);

        const nameSpan = document.createElement('span');
        nameSpan.className = 'device-aoa-pick-label';
        nameSpan.textContent = labelText;
        nameSpan.title = labelText;
        row.append(checkbox, nameSpan);

        if (suffix) {
            const badge = document.createElement('span');
            badge.className = `device-aoa-pick-status${running ? ' is-running' : ''}`;
            badge.textContent = suffix;
            row.appendChild(badge);
        }
        listEl.appendChild(row);
    });

    container.append(listEl);
    updateDeviceAoaTargetSummary();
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
        ? formatLocalTimestamp(profile.updated_at || profile.created_at, {precision: 'minute', fallback: '—'})
        : (profile.updated_at || profile.created_at || '—');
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
        onDeviceAoaProfileChange();
        updateDeviceAoaSubmitState();
    } catch (error) {
        if (revision !== deviceAoaLoadRevision) return;
        deviceAoaProfiles = [];
        select.replaceChildren(new Option('配置加载失败，请重新打开弹框重试', ''));
        if (hint) {
            hint.dataset.state = 'error';
            hint.textContent = `AOA 配置加载失败：${error.message}`;
        }
        updateDeviceAoaSubmitState();
    }
}

function isDeviceAoaRecordingConflict() {
    return typeof aoaPanelState !== 'undefined' && Boolean(aoaPanelState.recording);
}

function deviceAoaCreateControlId() {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
        return `pb-${crypto.randomUUID()}`;
    }
    return `pb-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

async function openDeviceAoaModal() {
    if (isDeviceAoaRecordingConflict()) {
        showToast('AOA 工作台正在录制，请先停止录制后再执行设备 AOA', 'warning');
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

function updateDeviceAoaButtonState() {
    const btn = document.getElementById('device-aoa-btn');
    if (!btn) return;
    const count = deviceAoaRunningDevices.size;
    btn.disabled = false;
    const runningSerials = Array.from(deviceAoaRunningDevices.values()).map(item => item.displaySerial);
    btn.title = count > 0
        ? `正在并行执行 AOA：${runningSerials.join('、')}（点击可继续为其他设备启动 AOA）`
        : '';
    const label = count > 0 ? `设备AOA (${count})` : '设备AOA';
    if (typeof GmsUi?.testEmoji === 'function') {
        btn.innerHTML = `${GmsUi.testEmoji('🎮')} ${label}`;
    } else {
        btn.textContent = label;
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
            // 与后端 format_aoa_recovery_log_line 一致：过滤每步的“执行中”，
            // 仅在步骤“已完成”及重连/校验/跳过/失败/停止等阶段输出日志，避免重复刷屏。
            if (phase === 'running') return;
            const index = Number(ev.index);
            const total = Number(ev.total);
            const progress = index >= 1 && total >= 1 ? `${index}/${total}` : '';
            const rawCmd = String(ev.command || '').trim();
            const prefix = `[${deviceLabel}]`;
            const cleanCmd = rawCmd.startsWith(prefix) ? rawCmd.slice(prefix.length).trim() : rawCmd;
            const cmd = cleanCmd ? ` ${cleanCmd}` : '';
            const level = phase === 'failed' ? 'error' : phase === 'completed' ? 'success' : 'info';
            addWorkerLog(workerId, `[AOA ${deviceLabel}] ${phaseLabels[phase] || phase} ${progress}${cmd}`.trim(), level);
        },
    });
}

async function finishSingleDeviceAoa(target, profile, acceptedPayload) {
    const {workerId, displaySerial, runKey} = target;
    try {
        const result = await awaitDeviceAoaCommand(workerId, displaySerial, acceptedPayload);
        const entry = result?.entries?.[0] || result?.results?.[target.targetSerial] || result || {};
        const parts = [`[AOA ${displaySerial}] 执行完成：${profile.name}`];
        if (entry.commands_executed !== undefined) {
            parts.push(`命令 ${entry.commands_executed}/${entry.commands_total}`);
        }
        if (entry.adb_recovered !== undefined) {
            parts.push(`ADB ${entry.adb_recovered ? '已恢复' : `未恢复（${entry.adb_state || 'absent'}）`}`);
        }
        const ok = result?.success !== false && entry.adb_recovered !== false;
        addWorkerLog(workerId, parts.join(' · '), ok ? 'success' : 'warning');
        showToast(
            ok ? `AOA 执行完成：${displaySerial}` : `AOA 已执行但 ADB 尚未恢复：${displaySerial}`,
            ok ? 'success' : 'warning'
        );
    } catch (error) {
        const reason = error?.details?.reason === 'device_claim_review_required'
            ? `设备 ${displaySerial} 占用已隔离待审核，请到设备管理页执行「审核释放」`
            : (error?.message || 'AOA 执行失败');
        addWorkerLog(workerId, `[AOA ${displaySerial}] 执行失败：${reason}`, 'error');
        showToast(`AOA 执行失败（${displaySerial}）：${reason}`, 'error');
    } finally {
        deviceAoaRunningDevices.delete(runKey);
        updateDeviceAoaButtonState();
        if (typeof loadDevices === 'function') {
            Promise.resolve(loadDevices(true)).catch(() => {});
        }
    }
}

async function submitDeviceAoa() {
    if (isDeviceAoaRecordingConflict()) {
        showToast('AOA 工作台正在录制，请先停止录制后再执行设备 AOA', 'warning');
        return;
    }
    const checkedIds = deviceAoaSelectedCheckboxes()
        .filter(cb => cb.checked)
        .map(cb => cb.dataset.deviceId || '')
        .filter(Boolean);
    const profileId = document.getElementById('device-aoa-profile')?.value || '';
    const rawWait = Number(document.getElementById('device-aoa-wait')?.value);
    if (!checkedIds.length) {
        showToast('请至少选择一台可用目标设备', 'warning');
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

    const targets = [];
    for (const targetId of checkedIds) {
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
        const targetSerial = deviceAoaTargetSerial(targetId, workerId);
        const runKey = deviceAoaRunKey(workerId, targetSerial);
        if (deviceAoaRunningDevices.has(runKey)) continue;
        const displaySerial = targetDevice ? deviceAoaDisplaySerial(targetDevice) : targetSerial;
        targets.push({targetId, workerId, targetSerial, displaySerial, runKey});
    }
    if (!targets.length) {
        showToast('所选设备已在执行 AOA，请勿重复启动', 'warning');
        return;
    }

    const waitSeconds = Number.isFinite(rawWait) && rawWait >= 1
        ? Math.min(600, Math.round(rawWait))
        : Math.max(1, Number(profile.wait_adb_seconds) || 60);

    try { window.gmsWritePrivateStorage?.(DEVICE_AOA_PROFILE_STORAGE_KEY, profile.id); } catch (_) {}
    closeDeviceAoaModal();

    targets.forEach(target => {
        deviceAoaRunningDevices.set(target.runKey, {
            workerId: target.workerId,
            targetSerial: target.targetSerial,
            displaySerial: target.displaySerial,
            profileName: profile.name,
        });
        addWorkerLog(
            target.workerId,
            `[AOA ${target.displaySerial}] 开始执行配置「${profile.name}」（${profile.commands.length} 条命令，ADB 等待 ${waitSeconds}s）`,
            'info'
        );
    });
    updateDeviceAoaButtonState();

    const serialListText = targets.map(t => t.displaySerial).join('、');
    showToast(
        targets.length > 1
            ? `正在并行对 ${targets.length} 台设备执行 AOA（${serialListText}）：${profile.name}`
            : `正在对 ${serialListText} 执行 AOA：${profile.name}`,
        'info'
    );

    const groups = new Map();
    targets.forEach(target => {
        if (!groups.has(target.workerId)) groups.set(target.workerId, []);
        groups.get(target.workerId).push(target);
    });

    await Promise.allSettled(Array.from(groups.entries()).map(async ([workerId, groupTargets]) => {
        try {
            const requestBody = groupTargets.length === 1
                ? {
                    worker_id: workerId,
                    device: groupTargets[0].targetSerial,
                    profile_id: profile.id,
                    wait_adb_seconds: waitSeconds,
                    playback_control_id: deviceAoaCreateControlId(),
                }
                : {
                    worker_id: workerId,
                    devices: groupTargets.map(t => t.targetSerial),
                    profile_id: profile.id,
                    wait_adb_seconds: waitSeconds,
                    playback_control_id: deviceAoaCreateControlId(),
                };
            const response = await window.GmsApi.requestJson('/api/devices/aoa/recover', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify(requestBody),
            });
            const data = response.data || response;
            if (groupTargets.length === 1) {
                await finishSingleDeviceAoa(groupTargets[0], profile, data);
                return;
            }
            const bySerial = new Map(groupTargets.map(t => [t.targetSerial, t]));
            const items = Array.isArray(data.results) ? data.results : [];
            const handledKeys = new Set();
            const awaitTasks = items.map(item => {
                const target = bySerial.get(String(item.device || ''));
                if (!target) return Promise.resolve();
                handledKeys.add(target.runKey);
                if (item.accepted === false || item.success === false) {
                    const reason = item?.details?.reason === 'device_claim_review_required'
                        ? `设备 ${target.displaySerial} 占用已隔离待审核，请到设备管理页执行「审核释放」`
                        : (item.error || 'AOA 派发失败');
                    addWorkerLog(workerId, `[AOA ${target.displaySerial}] 执行失败：${reason}`, 'error');
                    showToast(`AOA 执行失败（${target.displaySerial}）：${reason}`, 'error');
                    deviceAoaRunningDevices.delete(target.runKey);
                    updateDeviceAoaButtonState();
                    return Promise.resolve();
                }
                return finishSingleDeviceAoa(target, profile, item);
            });
            groupTargets.forEach(target => {
                if (!handledKeys.has(target.runKey)) {
                    deviceAoaRunningDevices.delete(target.runKey);
                }
            });
            updateDeviceAoaButtonState();
            await Promise.allSettled(awaitTasks);
        } catch (error) {
            groupTargets.forEach(target => {
                const reason = error?.details?.reason === 'device_claim_review_required'
                    ? `设备 ${target.displaySerial} 占用已隔离待审核，请到设备管理页执行「审核释放」`
                    : (error?.message || 'AOA 执行失败');
                addWorkerLog(workerId, `[AOA ${target.displaySerial}] 执行失败：${reason}`, 'error');
                deviceAoaRunningDevices.delete(target.runKey);
            });
            updateDeviceAoaButtonState();
            showToast(`AOA 执行失败：${error?.message || '请求失败'}`, 'error');
            if (typeof loadDevices === 'function') {
                Promise.resolve(loadDevices(true)).catch(() => {});
            }
        }
    }));
}
