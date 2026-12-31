// 防抖版本的刷新函数（force=true 时绕过缓存强制刷新）
const debouncedRefreshDevices = debounce((force = false) => loadDevices(Boolean(force)), 500);

function renderDevices() {
    debugLog('[renderDevices] Called, state.devices:', state.devices);
    const leftContainer = document.getElementById('device-list-left');
    const rightContainer = document.getElementById('device-list-right');
    const deviceCanvas = document.getElementById('device-canvas');

    debugLog('[renderDevices] Containers:', { leftContainer: !!leftContainer, rightContainer: !!rightContainer, deviceCanvas: !!deviceCanvas });

    if (!leftContainer || !rightContainer || !deviceCanvas) {
        console.warn('[renderDevices] Early return: containers not ready');
        return;
    }

    // 执行集合规范化必须先于渲染签名：剔除不可选设备会改变
    // state.selectedDevices，放在签名计算之后会把剔除前后当成两次渲染。
    pruneSelectionToExecutableDevices();

    // 设备数据签名：数据未变化时跳过整表重建。手动刷新是双次渲染
    // （缓存渲染 + worker refresh 回包渲染），叠加 devices_changed /
    // catch-up 补刷并发触发，同数据重复 innerHTML 重建会造成闪屏。
    const renderSignature = JSON.stringify([
        state.devices, Array.from(state.selectedDevices), state.deviceGroups,
        state.followFilter, window.GmsWorkspace?.get?.().device_ids || []
    ]);
    if (renderSignature === leftContainer.dataset.renderSignature) {
        debugLog('[renderDevices] Skip: device data unchanged');
        syncLocalUsbActionButtons();
        return;
    }
    leftContainer.dataset.renderSignature = renderSignature;

    if (state.devices.length === 0) {
        // 先加居中 class 再渲染消息，避免分两步布局导致空态提示先出现在
        // 左栏顶部、再被 class 拉到正中间的视觉跳变。
        rightContainer.innerHTML = '';
        deviceCanvas.classList.add('device-canvas-empty');
        leftContainer.innerHTML = '<div class="empty-message">点击刷新按钮获取设备列表...</div>';
        syncLocalUsbActionButtons();
        return;
    }

    deviceCanvas.classList.remove('device-canvas-empty');

    // ADB 区按"关注"筛选：开启且有关注分组时，只显示属于任一关注分组的设备
    const followedIds = new Set(
        (state.deviceGroups || []).filter(g => g.followed).flatMap(g => g.device_ids || [])
    );
    const visibleDevices = (state.followFilter && followedIds.size > 0)
        ? state.devices.filter(d => {
            const id = typeof d === 'string' ? d : d.device_id;
            return followedIds.has(id);
        })
        : state.devices;

    const deviceInfos = [];
    visibleDevices.forEach(device => {
        // Handle both string device IDs and device objects
        const deviceId = typeof device === 'string' ? device : device.device_id;
        const isLocked = typeof device === 'object' && device.locked;
        const lockedBy = typeof device === 'object' ? device.locked_by : '';
        const status = workspaceDeviceStatus(device);
        const selectable = isSelectableWorkspaceDevice(device);
        const transport = typeof device === 'object'
            ? (device.transport || 'local_usb')
            : 'local_usb';
        const adbProxySourceWorkerId = typeof device === 'object'
            ? (device.adb_proxy_source_worker_id || '')
            : '';
        const adbProxyTargetWorkerId = typeof device === 'object'
            ? (device.cluster_worker_id || device.worker_id || '')
            : '';
        const isUsbip = typeof device === 'object'
            && (device.is_usbip === true || transport === 'usbip');
        const usbipSourceHost = typeof device === 'object'
            ? (device.usbip_source_host || device.source || '')
            : '';
        const displaySerial = typeof device === 'object'
            ? (device.adb_proxy_source_serial || device.serial || deviceId)
            : deviceId;

        deviceInfos.push({
            deviceId, isLocked, lockedBy, status, selectable,
            transport, adbProxySourceWorkerId, adbProxyTargetWorkerId,
            isUsbip, usbipSourceHost, displaySerial
        });
    });

    const deviceFragment = document.createDocumentFragment();
    deviceInfos.forEach(deviceInfo => {
        deviceFragment.appendChild(buildDeviceItemEl(deviceInfo));
    });
    leftContainer.innerHTML = '';
    leftContainer.appendChild(deviceFragment);
    rightContainer.innerHTML = '';

    // 按 data 属性初始化一次事件委托。
    const setupDeviceDelegation = (container) => {
        if (container._delegated) return;
        container._delegated = true;
        container.addEventListener('click', (e) => {
            if (e.target.classList.contains('device-checkbox') && !e.target.disabled) {
                e.stopPropagation();
            }
            const item = e.target.closest('.device-item');
            if (!item || item.dataset.locked === 'true') return;
            const deviceId = item.dataset.deviceId;
            if (deviceId) toggleDevice(deviceId);
        });
    };
    setupDeviceDelegation(leftContainer);
    setupDeviceDelegation(rightContainer);
    syncLocalUsbActionButtons();
}

// 构建单个设备项 DOM（renderDevices 奇偶分栏与分组视图共用）
function buildDeviceItemEl({
    deviceId,
    isLocked,
    lockedBy,
    status = 'unknown',
    selectable = true,
    transport = 'local_usb',
    adbProxySourceWorkerId = '',
    adbProxyTargetWorkerId = '',
    isUsbip = false,
    usbipSourceHost = '',
    displaySerial = ''
}) {
    const div = document.createElement('div');
    // 锁定项仍允许鼠标查看完整状态提示，但绝不允许被选中。
    selectable = selectable && !isLocked;
    // 不可选（占用/状态异常）设备保留在选中集合中，但复选框不显示勾选：
    // 复选框随不可选被禁用，设备恢复可选后勾选自动恢复。
    const isSelected = selectable && state.selectedDevices.has(deviceId);
    div.className = `device-item ${isSelected ? 'selected' : ''} ${isLocked ? 'locked' : ''}`;
    div.dataset.deviceId = deviceId;
    if (!selectable) div.dataset.locked = 'true';
    const adbProxyTargetHint = adbProxyTargetWorkerId
        ? `；接入：${adbProxyTargetWorkerId}`
        : '';
    const usbipSource = String(usbipSourceHost || '').split('@').pop() || '来源未知';
    const lockHint = isLocked ? `；占用：${lockedBy}` : '';
    div.title = transport === 'adb_proxy'
        ? `ADB Proxy远程设备，来源：${adbProxySourceWorkerId || '未知'}${adbProxyTargetHint}；可执行ADB/测试，不能执行Fastboot、锁定或烧写${lockHint}`
        : isUsbip
        ? `USB/IP远程设备，来源：${usbipSource}${lockHint}`
        : isLocked
        ? `已被 ${lockedBy} 占用`
        : status === 'fastboot'
        ? 'Fastboot/Fastbootd 设备可用于 GSI 烧写和重启'
        : status === 'maskrom'
        ? 'MaskROM 烧写模式设备（空片/BootROM），可直接选中重新烧写固件'
        : status === 'loader'
        ? 'Loader 烧写模式设备，可直接选中重新烧写固件'
        : status === 'usb_only'
        ? '仅检测到 USB 连接，ADB 未连接；USB-HID/AOA 能力待验证，可在 AOA 工作台探测'
        : status === 'unresponsive'
        ? 'ADB 往返无响应（设备可能在烧写后重启/进 loader）：不可执行 ADB 操作，等待设备就绪或走 AOA 恢复'
        : status === 'unknown'
        ? '设备状态待确认，请刷新设备列表后重试'
        : selectable ? 'ADB 已连接；测试就绪状态仍需执行前检查' : `设备当前处于 ${status} 状态`;

    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.className = 'device-checkbox';
    checkbox.checked = isSelected;
    if (!selectable) checkbox.disabled = true;

    const info = document.createElement('div');
    info.className = 'device-info';
    const idDiv = document.createElement('div');
    idDiv.className = 'device-id';
    idDiv.textContent = displaySerial || deviceId;
    idDiv.title = idDiv.textContent;
    info.appendChild(idDiv);
    if (transport === 'adb_proxy') {
        const sourceStatus = document.createElement('div');
        sourceStatus.className = 'device-source';
        const source = adbProxySourceWorkerId || '来源未知';
        sourceStatus.textContent = `ADB · ${source}`;
        info.appendChild(sourceStatus);
    } else if (isUsbip) {
        const sourceStatus = document.createElement('div');
        sourceStatus.className = 'device-source';
        sourceStatus.textContent = `USB/IP · ${usbipSource}`;
        info.appendChild(sourceStatus);
    }
    const statusesWrap = document.createElement('div');
    statusesWrap.className = 'device-statuses';

    const statusEl = document.createElement('span');
    statusEl.className = 'device-status';
    const statusLower = String(status || '').toLowerCase();
    const displayStatus = statusLower === 'fastboot'
        ? 'Fastboot'
        : statusLower === 'maskrom'
        ? 'MaskROM'
        : statusLower === 'loader'
        ? 'Loader'
        : statusLower === 'unauthorized'
        ? '未授权'
        : statusLower === 'usb_only'
        ? 'USB-HID / AOA（待验证）'
        : statusLower === 'unresponsive'
        ? 'ADB 无响应'
        : isLocked && !['online', 'available', 'offline', 'absent'].includes(statusLower) ? '已分配'
        : ['online', 'available'].includes(statusLower) ? 'ADB 已连接'
        : statusLower === 'offline' || statusLower === 'absent' ? '已断开'
        : '状态待确认';
    const semantics = window.GmsStatusSemantics;
    const stateMeta = semantics ? semantics.deviceMeta(displayStatus === '已分配' ? 'allocated' : statusLower) : null;
    const statusIcon = stateMeta ? stateMeta.icon
        : statusLower === 'fastboot' ? 'bolt'
        : (statusLower === 'loader' || statusLower === 'maskrom') ? 'chip'
        : ['online', 'available'].includes(statusLower) ? 'check'
        : statusLower === 'unresponsive' ? 'error'
        : statusLower === 'unauthorized' ? 'lock'
        : statusLower === 'usb_only' ? 'plug'
        : ['offline', 'absent'].includes(statusLower) ? 'close'
        : displayStatus === '已分配' ? 'lock'
        : 'info';
    const statusTone = stateMeta ? stateMeta.tone
        : ['online', 'available'].includes(statusLower) ? 'success'
        : ['fastboot', 'loader'].includes(statusLower) ? 'info'
        : statusLower === 'unresponsive' ? 'danger'
        : ['maskrom', 'usb_only', 'unauthorized'].includes(statusLower) || displayStatus === '已分配' ? 'warning'
        : 'neutral';
    statusEl.title = displayStatus;
    statusEl.innerHTML = GmsUi.icon(statusIcon);
    const statusText = document.createElement('span');
    statusText.className = 'device-status-text';
    statusText.textContent = displayStatus;
    statusEl.appendChild(statusText);
    statusEl.dataset.tone = statusTone;
    statusesWrap.appendChild(statusEl);

    if (isLocked && displayStatus !== '已分配') {
        const occupancyEl = document.createElement('span');
        occupancyEl.className = 'device-occupancy';
        occupancyEl.dataset.tone = 'warning';
        occupancyEl.title = lockedBy ? `已被 ${lockedBy} 占用` : '已占用';
        occupancyEl.innerHTML = GmsUi.icon('lock');
        const occupancyText = document.createElement('span');
        occupancyText.className = 'device-occupancy-text';
        occupancyText.textContent = '已占用';
        occupancyEl.appendChild(occupancyText);
        statusesWrap.appendChild(occupancyEl);
    }

    div.appendChild(checkbox);
    div.appendChild(info);
    div.appendChild(statusesWrap);
    return div;
}

// 加载分组定义（GET /api/device-groups）
async function loadDeviceGroups() {
    try {
        const res = await apiCall('/api/device-groups', 'GET');
        state.deviceGroups = res?.data?.groups || [];
    } catch (e) {
        debugLog('[loadDeviceGroups] error:', e);
        state.deviceGroups = [];
    }
    syncFollowFilterBtn();
}

// 主页 ADB 区"只看关注"开关
function toggleFollowFilter() {
    state.followFilter = !state.followFilter;
    window.gmsWritePrivateStorage('gms_follow_filter', state.followFilter ? '1' : '0');
    syncFollowFilterBtn();
    renderDevices();
}

function syncFollowFilterBtn() {
    const btn = $('btn-follow-filter');
    if (!btn) return;
    const hasFollowed = (state.deviceGroups || []).some(g => g.followed);
    btn.classList.toggle('active', state.followFilter && hasFollowed);
    btn.disabled = !hasFollowed;
    btn.title = hasFollowed
        ? (state.followFilter ? '当前只显示关注分组的设备，点击显示全部' : '点击只显示关注分组的设备')
        : '请先在设备管理页"关注"一个分组';
}
window.toggleFollowFilter = toggleFollowFilter;

// 设备分组的交互逻辑（视图切换/筛选/弹框/自动分组）由设备管理页面提供，
// 以下函数仅供设备管理页的 allDevices 表格使用。

function toggleDevice(deviceId) {
    const device = state.devices.find(item => {
        const id = typeof item === 'string' ? item : item.device_id;
        return id === deviceId;
    });
    if (device && !isSelectableWorkspaceDevice(device)) {
        showToast(`设备 ${deviceId} 当前不可选择`, 'warning');
        return;
    }
    if (state.selectedDevices.has(deviceId)) {
        state.selectedDevices.delete(deviceId);
    } else {
        state.selectedDevices.add(deviceId);
    }
    window.GmsWorkspace?.update({device_ids: Array.from(state.selectedDevices)}, {source: 'test'});
    renderDevices();
}

async function refreshDevices() {
    const button = document.getElementById('refresh-devices-btn');
    if (button?.disabled) return;
    return withActionButtonBusy(button, '刷新中', async () => {
        const workerId = workspaceWorkerId();
        try {
            if (state.clusterStatus?.enabled && workerId && !isLocalWorkspaceWorker(workerId)) {
                const result = await apiCall(
                    `/api/cluster/workers/${encodeURIComponent(workerId)}/refresh?inventory=devices`,
                    'POST', null, {silentToast: true});
                if (result?.success === false) throw new Error(result.error || 'Worker 设备扫描失败');
            }
            if (workspaceWorkerId() !== workerId) return;
            await loadDevices(true, {source: 'manual'});
            if (workspaceWorkerId() === workerId) showToast('设备列表已刷新', 'success');
        } catch (error) {
            if (workspaceWorkerId() === workerId) showToast(`刷新设备失败: ${error.message}`, 'error');
        }
    });
}

function selectAllDevices() {
    const selectableDevices = state.devices.filter(isSelectableTestDevice);
    const selectableIds = selectableDevices.map(
        device => typeof device === 'string' ? device : device.device_id
    );
    if (
        selectableIds.length > 0
        && selectableIds.every(deviceId => state.selectedDevices.has(deviceId))
    ) {
        // Deselect all
        state.selectedDevices.clear();
    } else {
        // Select all - skip locked devices and non-ADB protocol states.
        let selectedCount = 0;
        let skippedUnavailable = 0;

        state.devices.forEach(device => {
            // Extract device_id from object or use string directly
            const deviceId = typeof device === 'string' ? device : device.device_id;
            const deviceObj = typeof device === 'string' ?
                state.devices.find(d => d.device_id === deviceId) : device;

            // 锁定设备以及 Fastboot 等非 ADB 可用状态均不可选。
            if (deviceObj && !isSelectableTestDevice(deviceObj)) {
                skippedUnavailable++;
                debugLog(`[SelectAll] Skipping unavailable device: ${deviceId} (${deviceObj.status || deviceObj.state || deviceObj.locked_by})`);
            } else {
                state.selectedDevices.add(deviceId);
                selectedCount++;
            }
        });

        if (skippedUnavailable > 0) {
            showToast(`跳过 ${skippedUnavailable} 台锁定或非 ADB 可用设备`, 'warning');
            addLogEntry(`全选设备：已选择 ${selectedCount} 台，跳过 ${skippedUnavailable} 台不可用设备`, 'warning');
        }
    }
    window.GmsWorkspace?.update({device_ids: Array.from(state.selectedDevices)}, {source: 'test'});
    renderDevices();
    addLogEntry(`已选择 ${state.selectedDevices.size} 台设备`, 'info');
}

async function rebootDevices() {
    if (!validateRebootDeviceSelection()) return;

    // 获取选中设备的序列号
    const selectedDeviceSerials = Array.from(state.selectedDevices).map(deviceId => {
        const device = state.devices.find(d =>
            (d.device_id && d.device_id === deviceId) ||
            (d.serial && d.serial === deviceId) ||
            d === deviceId
        );
        return device ? (device.device_id || device.serial || deviceId) : deviceId;
    });

    const confirmed = await showConfirmDialog(
        '重启设备',
        {confirmLabel: '重启设备', sections: [{fields: [
            {label: '设备数量', value: state.selectedDevices.size},
            {label: '设备列表', value: selectedDeviceSerials.join('\n'), fullWidth: true},
        ]}], risks: ['设备将重启，当前设备连接可能中断。']}
    );

    if (!confirmed) return;

    try {
        const workerId = selectedClusterWorker();
        const devices = selectedRebootDeviceIds();
        if (!devices.length) {
            showToast('所选设备当前不可重启，请重新选择', 'warning');
            return;
        }
        const response = await apiCall(
            workerId ? '/api/cluster/devices/actions' : '/api/devices/reboot',
            'POST',
            workerId ? {worker_id: workerId, devices, action: 'reboot'}
                     : {devices}
        );
        const results = response?.results
            || response?.data?.results
            || response?.command?.result?.results;
        if (Array.isArray(results) && results.length > 0) {
            const failed = results.filter(item => item && item.success === false);
            const succeeded = results.length - failed.length;
            if (failed.length === results.length) {
                const detail = failed
                    .map(item => `${item.device || ''}: ${item.output || item.error || '重启失败'}`.replace(/^:\s*/, ''))
                    .join('；');
                addWorkerLog(workerId, `重启设备失败：${detail}`, 'error');
                showToast(`重启设备失败：${detail}`, 'error');
                loadDevices(true).catch(() => {});
                return;
            }
            if (failed.length > 0) {
                const detail = failed
                    .map(item => `${item.device || ''}: ${item.output || item.error || '重启失败'}`.replace(/^:\s*/, ''))
                    .join('；');
                addWorkerLog(workerId, `部分设备重启失败（成功 ${succeeded} / 失败 ${failed.length}）：${detail}`, 'warning');
                showToast(`部分设备重启失败（成功 ${succeeded} / 失败 ${failed.length}）`, 'warning');
            } else {
                addWorkerLog(workerId, `正在重启 ${succeeded} 台设备...`, 'info');
                showToast('设备正在重启', 'success');
            }
        } else {
            addWorkerLog(workerId, `正在重启 ${devices.length} 台设备...`, 'info');
            showToast('设备正在重启', 'success');
        }
        if (state.usbipConnected) {
            scheduleUsbipReconnect('USB/IP 设备正在重启');
        } else {
            loadDevices(true).catch(() => {});
        }
    } catch (error) {
        addLogEntry('重启设备失败: ' + error.message, 'error');
    }
}

// 恢复出厂：MASTER_CLEAR 擦除 userdata 后自动重启，不可逆，确认文案
// 单独强调后果。通道与 reboot 一致：选了集群 Worker 走 actions 命令，
// 否则走本地 /api/devices/factory-reset。两条通道都返回逐台 results：
// POST 本身（200 信封或 accepted）只代表命令已受理，因此只有每台都确认
// 擦除成功才报完成。
async function factoryResetDevices() {
    if (!validateFactoryResetDeviceSelection()) return;

    const selectedDeviceSerials = Array.from(state.selectedDevices).map(deviceId => {
        const device = state.devices.find(d =>
            (d.device_id && d.device_id === deviceId) ||
            (d.serial && d.serial === deviceId) ||
            d === deviceId
        );
        return device ? (device.device_id || device.serial || deviceId) : deviceId;
    });

    const confirmed = await showConfirmDialog(
        '恢复出厂',
        {confirmLabel: '恢复出厂', sections: [{fields: [
            {label: '设备数量', value: state.selectedDevices.size},
            {label: '设备列表', value: selectedDeviceSerials.join('\n'), fullWidth: true},
        ]}], risks: ['设备数据将被全部擦除并自动重启，此操作不可撤销！']}
    );

    if (!confirmed) return;

    try {
        const workerId = selectedClusterWorker();
        const devices = selectedFactoryResetDeviceIds();
        if (!devices.length) {
            showToast('所选设备当前不可恢复出厂，请重新选择', 'warning');
            return;
        }
        addWorkerLog(workerId, `正在恢复出厂 ${devices.length} 台设备...`, 'info');
        // Cluster 通道是异步命令：等待窗口到期只回 accepted + command_id，
        // executeClusterCommandAndWait 继续轮询命令终态并返回 command.result。
        // silentToast 关闭 apiCall 的原始报错，由下方分支按结果语义补回。
        let result;
        try {
            result = workerId
                ? await executeClusterCommandAndWait({
                    worker_id: workerId,
                    devices,
                    action: 'factory_reset',
                }, null, {silentToast: true})
                : await apiCall('/api/devices/factory-reset', 'POST', {devices}, {silentToast: true});
        } catch (error) {
            // 只信任等待函数标注的 acceptedCommandId（等待超时、断网或取消）：
            // 命令已受理而擦除结果未定，提示待核对，不自动重试。
            if (error?.acceptedCommandId) {
                showToast(`命令已受理（${error.acceptedCommandId}），擦除结果待核对，请勿重复下发`, 'warning');
                addWorkerLog(workerId, `恢复出厂命令已受理待核对：${error.acceptedCommandId}`, 'warning');
                loadDevices(true).catch(() => {});
                return;
            }
            // 立即失败的 ApiError 逐台详情在 error.details；终态 failed/cancelled
            // 的详情挂在 error.command（已结算的失败，不是"已受理"）。
            const source = error?.command?.result ?? error?.details ?? {};
            const failure = settleFactoryResetOutcome(
                source, workerId, devices, error?.message || ''
            );
            if (failure !== null) {
                if (error.message) showToast(error.message, 'error');
                throw error;
            }
            return;
        }
        const failure = settleFactoryResetOutcome(result, workerId, devices);
        if (failure !== null) throw new Error(failure);
    } catch (error) {
        addLogEntry('恢复出厂失败: ' + error.message, 'error');
    }
}

// 成功信封、502 的 details.results 与终态 failed/cancelled 的 command.result
// 共用同一逐台结算：擦除未确认（退出未确认/对账/漏报设备）与明确失败都
// 记录并刷新设备状态，只有每台确认成功才报完成。返回失败消息（调用方继续
// 抛出并保留错误语义）或 null（全部确认成功，已提示并刷新）。
function settleFactoryResetOutcome(payload, workerId, devices, envelopeError = '') {
    const envelope = payload && typeof payload === 'object' ? payload : {};
    const items = [envelope.data?.results, envelope.results, envelope.result?.results]
        .find(Array.isArray) || [];
    const envelopeMessage = envelopeError
        || (envelope.success === false ? (envelope.error || '') : '');
    const isUnconfirmed = item => item.retain_lock === true
        || item.remote_exit_confirmed === false
        || item.remote_confirmation === 'unconfirmed'
        || item.reconcile_required === true;
    // 漏报设备与空结果同义：擦除未被确认，不能当成成功。
    const reported = new Set(items.map(item => item.device));
    const missing = devices
        .filter(device => !reported.has(device))
        .map(device => ({device, error: '未返回擦除结果'}));
    const unconfirmed = items.filter(isUnconfirmed).concat(missing);
    const failed = items.filter(item => !item.success && !isUnconfirmed(item));
    const succeeded = items.filter(item => item.success && !isUnconfirmed(item));
    const detail = list => list.map(
        item => `${item.device}: ${item.error || item.output || '未知错误'}`
    ).join('; ');
    if (unconfirmed.length) {
        const text = `恢复出厂退出未确认，请核对设备占用锁：${detail(unconfirmed)}`;
        showToast(text, 'error');
        addWorkerLog(workerId, text, 'error');
    }
    if (failed.length) {
        const text = `恢复出厂 ${failed.length} 台失败：${detail(failed)}`;
        showToast(text, 'error');
        addWorkerLog(workerId, text, 'error');
    }
    if (unconfirmed.length || failed.length) {
        // 擦除会让设备重启：刷新直到重新上线；未确认的设备只列明细，
        // 不给整批重试建议。
        loadDevices(true).catch(() => {});
        startBurnDeviceProtocolRefresh(devices);
        return envelopeMessage || `恢复出厂未完成：成功 ${succeeded.length} 台，`
            + `失败 ${failed.length} 台，未确认 ${unconfirmed.length} 台`;
    }
    addWorkerLog(workerId, `恢复出厂完成：${devices.length} 台设备已擦除数据并重启`, 'warning');
    showToast('设备已擦除数据并重启，稍后自动开机', 'success');
    if (state.usbipConnected) {
        scheduleUsbipReconnect('USB/IP 设备正在恢复出厂');
    }
    return null;
}

const WAKE_BUSY_WAIT_TIMEOUT_MS = 30000;
const WAKE_BUSY_POLL_MS = 1000;

function isTransientActiveOperationConflict(error) {
    if (!error || error.acceptedCommandId || error.status !== 409) return false;
    const reason = error.details?.reason;
    if (reason === 'device_claim_review_required') return false;
    if (reason === 'device_claim_active') return true;
    const message = String(error.message || '');
    return message.includes('Device is reserved by an active operation')
        || message.includes('设备正被其它任务占用');
}

async function wakeSingleDevice(device, workerId, button) {
    const deadline = Date.now() + WAKE_BUSY_WAIT_TIMEOUT_MS;
    let waited = false;
    while (true) {
        try {
            return workerId
                ? await executeClusterCommandAndWait(
                    {worker_id: workerId, devices: [device], action: 'wake_screen'},
                    null,
                    {silentToast: true},
                )
                : await apiCall('/api/devices/wake-screen', 'POST', {devices: [device]}, {silentToast: true});
        } catch (error) {
            if (!isTransientActiveOperationConflict(error) || Date.now() >= deadline) {
                throw error;
            }
            if (!waited) {
                waited = true;
                addWorkerLog(workerId, `[${device}] 当前有其他操作正在执行，等待完成后继续亮屏解锁...`, 'info');
                if (button) setActionButtonBusy(button, true, '等待执行');
            }
            const remaining = Math.max(0, deadline - Date.now());
            const delay = Math.min(WAKE_BUSY_POLL_MS, remaining);
            if (delay <= 0) throw error;
            await new Promise(resolve => window.GmsResources.timeout(resolve, delay));
            if (window.GmsDocumentAbort?.signal?.aborted) {
                throw new DOMException('操作已取消', 'AbortError');
            }
        }
    }
}

async function wakeDevices() {
    const button = document.getElementById('btn-wake-devices');
    if (button?.disabled) return;
    const devices = selectedTestDeviceIds();
    if (!devices.length) {
        showToast('请选择要亮屏的 ADB 已连接设备', 'warning');
        return;
    }
    const workerId = selectedClusterWorker();
    if (button) setActionButtonBusy(button, true, '亮屏中');
    try {
        addWorkerLog(workerId, `正在唤醒 ${devices.length} 台设备屏幕并请求退出滑动锁屏...`, 'info');
        // Independent claims and bounded parallelism keep a stale device from blocking the others.
        const results = [];
        let next = 0;
        async function wakeNext() {
            while (next < devices.length) {
                const device = devices[next++];
                try {
                    const response = await wakeSingleDevice(device, workerId, button);
                    const item = (response?.data || response)?.results?.[0];
                    results.push(item || {device, output: '未收到设备唤醒结果'});
                } catch (error) {
                    results.push({device, output: error.message});
                }
            }
        }
        await Promise.all(Array.from({length: Math.min(3, devices.length)}, wakeNext));
        let succeeded = 0;
        let locked = 0;
        for (const item of results) {
            // 每条设置项单独一行日志，与设备上实际执行的两条命令一一对应，
            // 便于对照 Settings 页面逐项核对。
            const settingLogs = [];
            if (item.screen_timeout === '2147483647') {
                settingLogs.push('Settings -> Display -> Screen timeout -> None');
            }
            if (item.stay_on === '7') {
                settingLogs.push('Settings -> System -> Developer options -> Stay awake');
            }
            const logWithSettings = (message, type) => {
                addWorkerLog(workerId, message, type);
                for (const line of settingLogs) {
                    addWorkerLog(workerId, `[${item.device}] 已设置 ${line}`, 'success');
                }
            };
            if (item.success && item.screen === 'on' && item.keyguard === 'unlocked') {
                succeeded++;
                logWithSettings(`[${item.device}] 已亮屏并退出锁屏`, 'success');
            } else if (item.screen === 'on' && item.keyguard === 'locked') {
                locked++;
                logWithSettings(`[${item.device}] 已亮屏，仍处于锁屏状态`, 'warning');
            } else {
                addWorkerLog(workerId, `[${item.device}] 未确认亮屏及解锁: ${item.output || '状态未知'}`, 'error');
            }
        }
        const failed = devices.length - succeeded - locked;
        showToast(`已亮屏解锁 ${succeeded} 台，仍锁屏 ${locked} 台，未确认或失败 ${failed} 台`, failed || locked ? 'warning' : 'success');
    } catch (error) {
        addWorkerLog(workerId, '设备亮屏失败: ' + error.message, 'error');
        showToast('设备亮屏失败: ' + error.message, 'error');
    } finally {
        if (button) setActionButtonBusy(button, false);
    }
}

async function remountDevices() {
    const devices = selectedTestDeviceIds();
    if (!devices.length) {
        showToast('请重新选择要操作的设备', 'warning');
        return;
    }
    const button = document.getElementById('btn-remount-devices');

    // 禁用按钮，防止重复点击
    if (button) {
        button.disabled = true;
        button.style.opacity = '0.5';
        button.style.cursor = 'not-allowed';
    }

    try {
        const workerId = selectedClusterWorker();
        addWorkerLog(workerId, '正在执行 remount...', 'info');
        if (workerId) {
            await apiCall('/api/cluster/devices/actions', 'POST', {
                worker_id: workerId, devices, action: 'remount'
            });
        } else {
            await apiCall('/api/devices/remount', 'POST', {devices});
        }
    } catch (error) {
        addLogEntry('Remount失败: ' + error.message, 'error');
    } finally {
        // 恢复按钮状态
        if (button) {
            button.disabled = false;
            button.style.opacity = '1';
            button.style.cursor = 'pointer';
        }
    }
}

// 连接弹框本地记忆：兼容旧版单条记录并记住上次使用的 SSID；
// 密码统一由服务端加密保存在 runtime_credentials.json 中，不再向 localStorage 写入新明文密码。
const WIFI_CREDENTIALS_STORAGE_KEY = 'gms_wifi_credentials';
const wifiComboboxState = {
    profiles: [],
    filtered: [],
    activeIndex: -1,
    isOpen: false,
    initialized: false,
};

function readSavedWifiCredentials() {
    try {
        const saved = JSON.parse(
            window.gmsReadPrivateStorage(WIFI_CREDENTIALS_STORAGE_KEY) || 'null');
        return saved && typeof saved === 'object' ? saved : {};
    } catch (_) {
        return {};
    }
}

function saveLastWifiSsid(ssid) {
    const cleanSsid = String(ssid || '').trim();
    if (!cleanSsid) return;
    window.gmsWritePrivateStorage(WIFI_CREDENTIALS_STORAGE_KEY, JSON.stringify({ssid: cleanSsid}));
}

function findWifiProfileBySsid(ssid) {
    const target = String(ssid || '').trim();
    if (!target) return null;
    return wifiComboboxState.profiles.find(item => item.ssid === target) || null;
}

function mergeWifiProfiles(serverProfiles) {
    const merged = [];
    const seen = new Set();
    const prevSavedBySsid = new Map(
        (wifiComboboxState.profiles || [])
            .filter(item => item && item.ssid && item.savedPassword)
            .map(item => [item.ssid, item.savedPassword])
    );
    const list = Array.isArray(serverProfiles) ? serverProfiles : [];
    for (const item of list) {
        if (!item || typeof item !== 'object') continue;
        const ssid = String(item.ssid || '').trim();
        if (!ssid || seen.has(ssid)) continue;
        seen.add(ssid);
        const savedPassword = typeof item.password === 'string'
            ? item.password
            : (prevSavedBySsid.get(ssid) || '');
        merged.push({
            ssid,
            has_password: Boolean(item.has_password || savedPassword),
            is_default: Boolean(item.is_default),
            source: String(item.source || 'config'),
            removable: Boolean(item.removable),
            last_used_at: String(item.last_used_at || ''),
            savedPassword,
            legacyPassword: '',
        });
    }
    const legacy = readSavedWifiCredentials();
    const legacySsid = String(legacy.ssid || '').trim();
    if (legacySsid && !seen.has(legacySsid)) {
        merged.unshift({
            ssid: legacySsid,
            has_password: Boolean(legacy.password),
            is_default: false,
            source: 'history',
            removable: false,
            last_used_at: '',
            savedPassword: '',
            legacyPassword: String(legacy.password || ''),
        });
    } else if (legacySsid && legacy.password) {
        const existing = merged.find(item => item.ssid === legacySsid);
        if (existing && !existing.has_password) {
            existing.legacyPassword = String(legacy.password || '');
        }
    }
    wifiComboboxState.profiles = merged;
    if (state.config && typeof state.config === 'object') {
        state.config.wifi_profiles = merged.map(({legacyPassword, savedPassword, ...rest}) => rest);
    }
    return merged;
}

async function loadWifiProfiles({includePassword = false} = {}) {
    const endpoint = includePassword
        ? '/api/config/wifi-profiles?include_password=1'
        : '/api/config/wifi-profiles';
    try {
        const data = await apiCall(endpoint, 'GET');
        return mergeWifiProfiles(data?.wifi_profiles || []);
    } catch (_) {
        const fallback = Array.isArray(state.config?.wifi_profiles) ? state.config.wifi_profiles : [];
        if (fallback.length) return mergeWifiProfiles(fallback);
        const wifi = state.config?.wifi || {};
        return mergeWifiProfiles(wifi.ssid ? [{
            ssid: wifi.ssid,
            has_password: Boolean(wifi.has_password),
            is_default: true,
            source: 'config',
            removable: false,
            last_used_at: '',
        }] : []);
    }
}

function updateWifiPasswordFieldState(ssid, {prefillSaved = false} = {}) {
    const pwdInput = document.getElementById('wifi-password');
    const hint = document.getElementById('wifi-profile-hint');
    const profile = findWifiProfileBySsid(ssid);
    if (!pwdInput) return;

    if (profile && profile.savedPassword) {
        if (prefillSaved || !pwdInput.value || pwdInput.dataset.autofilledSsid) {
            pwdInput.value = profile.savedPassword;
            pwdInput.dataset.autofilledSsid = profile.ssid;
        }
        pwdInput.placeholder = '请输入 Wi-Fi 密码';
        pwdInput.dataset.hasSavedPassword = '1';
        if (hint) {
            hint.textContent = '已自动填充已存密码，可直接连接或修改更新。';
            hint.hidden = false;
        }
    } else if (profile && profile.has_password && !profile.legacyPassword) {
        if (pwdInput.dataset.autofilledSsid) {
            pwdInput.value = '';
            delete pwdInput.dataset.autofilledSsid;
        }
        pwdInput.placeholder = '已保存密码，留空沿用已存密码（输入可覆盖）';
        pwdInput.dataset.hasSavedPassword = '1';
        if (hint) {
            hint.textContent = '留空沿用已存密码，输入新密码可更新。';
            hint.hidden = false;
        }
    } else if (profile && profile.legacyPassword) {
        if (prefillSaved || !pwdInput.value || pwdInput.dataset.autofilledSsid) {
            pwdInput.value = profile.legacyPassword;
            pwdInput.dataset.autofilledSsid = profile.ssid;
        }
        pwdInput.placeholder = '请输入 Wi-Fi 密码';
        delete pwdInput.dataset.hasSavedPassword;
        if (hint) {
            hint.textContent = '已回填历史密码，连接后将加密保存。';
            hint.hidden = false;
        }
    } else {
        if (pwdInput.dataset.autofilledSsid) {
            pwdInput.value = '';
            delete pwdInput.dataset.autofilledSsid;
        }
        pwdInput.placeholder = '请输入 Wi-Fi 密码';
        delete pwdInput.dataset.hasSavedPassword;
        if (hint) {
            hint.textContent = '';
            hint.hidden = true;
        }
    }
}

function closeWifiCombobox() {
    const combobox = document.getElementById('wifi-ssid-combobox');
    const input = document.getElementById('wifi-ssid');
    const listbox = document.getElementById('wifi-ssid-listbox');
    wifiComboboxState.isOpen = false;
    wifiComboboxState.activeIndex = -1;
    if (combobox) combobox.classList.remove('is-open');
    if (input) input.setAttribute('aria-expanded', 'false');
    if (listbox) listbox.hidden = true;
}

function renderWifiComboboxOptions({showAll = false} = {}) {
    const input = document.getElementById('wifi-ssid');
    const listbox = document.getElementById('wifi-ssid-listbox');
    if (!listbox) return;

    const currentValue = String(input?.value || '').trim();
    const query = showAll ? '' : currentValue.toLowerCase();
    const filtered = query
        ? wifiComboboxState.profiles.filter(item => item.ssid.toLowerCase().includes(query))
        : wifiComboboxState.profiles.slice();
    wifiComboboxState.filtered = filtered;
    if (wifiComboboxState.activeIndex >= filtered.length) {
        wifiComboboxState.activeIndex = filtered.length ? 0 : -1;
    }

    listbox.replaceChildren();
    if (!filtered.length) {
        const empty = document.createElement('div');
        empty.className = 'wifi-combobox-empty';
        empty.textContent = currentValue
            ? `未匹配到历史记录，直接连接将新增 “${currentValue}”`
            : '暂无历史 Wi-Fi 记录，可直接输入新网络名称';
        listbox.appendChild(empty);
        return;
    }

    filtered.forEach((profile, index) => {
        const option = document.createElement('div');
        option.className = 'wifi-combobox-option';
        option.setAttribute('role', 'option');
        option.dataset.ssid = profile.ssid;
        if (profile.ssid === currentValue) {
            option.classList.add('is-selected');
            option.setAttribute('aria-selected', 'true');
        }
        if (index === wifiComboboxState.activeIndex) {
            option.classList.add('is-active');
        }

        const main = document.createElement('div');
        main.className = 'wifi-combobox-option-main';
        const ssidSpan = document.createElement('span');
        ssidSpan.className = 'wifi-combobox-ssid';
        ssidSpan.textContent = profile.ssid;
        ssidSpan.title = profile.ssid;
        main.appendChild(ssidSpan);

        const badges = document.createElement('span');
        badges.className = 'wifi-combobox-badges';
        if (profile.is_default) {
            const b = document.createElement('span');
            b.className = 'wifi-combobox-badge wifi-combobox-badge--default';
            b.textContent = '默认';
            badges.appendChild(b);
        } else if (profile.source === 'history') {
            const b = document.createElement('span');
            b.className = 'wifi-combobox-badge';
            b.textContent = '历史';
            badges.appendChild(b);
        }
        if (profile.has_password) {
            const b = document.createElement('span');
            b.className = 'wifi-combobox-badge wifi-combobox-badge--saved';
            b.textContent = '已存密码';
            badges.appendChild(b);
        }
        main.appendChild(badges);
        option.appendChild(main);

        if (profile.removable) {
            const removeBtn = document.createElement('button');
            removeBtn.type = 'button';
            removeBtn.className = 'wifi-combobox-remove';
            removeBtn.textContent = '×';
            removeBtn.title = `从历史记录移除 ${profile.ssid}`;
            removeBtn.setAttribute('aria-label', `移除历史 Wi-Fi ${profile.ssid}`);
            removeBtn.addEventListener('mousedown', (event) => {
                event.preventDefault();
                event.stopPropagation();
            });
            removeBtn.addEventListener('click', async (event) => {
                event.preventDefault();
                event.stopPropagation();
                await deleteWifiProfileFromHistory(profile.ssid);
            });
            option.appendChild(removeBtn);
        }

        option.addEventListener('mousedown', (event) => {
            event.preventDefault();
            selectWifiProfileOption(profile.ssid);
        });
        listbox.appendChild(option);
    });
}

function positionWifiComboboxDropdown() {
    const inputWrap = document.querySelector('#wifi-ssid-combobox .wifi-combobox-input-wrap')
        || document.getElementById('wifi-ssid-combobox');
    const listbox = document.getElementById('wifi-ssid-listbox');
    if (!inputWrap || !listbox || listbox.hidden) return;
    const rect = inputWrap.getBoundingClientRect();
    const dialogEl = document.querySelector('#wifi-modal .modal-content');
    const dialogRect = dialogEl ? dialogEl.getBoundingClientRect() : null;
    const gap = 4;
    const edgeMargin = 12;
    const dialogInset = 10;
    const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 600;
    const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 800;
    const bottomLimit = dialogRect
        ? Math.min(dialogRect.bottom - dialogInset, viewportHeight - edgeMargin)
        : viewportHeight - edgeMargin;
    const availableBelow = Math.max(72, bottomLimit - rect.bottom - gap);
    const maxHeight = Math.min(260, availableBelow);
    const width = Math.min(rect.width, Math.max(180, viewportWidth - edgeMargin * 2));
    const left = Math.max(edgeMargin, Math.min(rect.left, viewportWidth - width - edgeMargin));
    listbox.style.left = `${Math.round(left)}px`;
    listbox.style.width = `${Math.round(width)}px`;
    listbox.style.maxHeight = `${Math.round(maxHeight)}px`;
    listbox.style.bottom = 'auto';
    listbox.style.top = `${Math.round(rect.bottom + gap)}px`;
}

function openWifiCombobox({showAll = false} = {}) {
    const combobox = document.getElementById('wifi-ssid-combobox');
    const input = document.getElementById('wifi-ssid');
    const listbox = document.getElementById('wifi-ssid-listbox');
    if (!combobox || !listbox) return;
    wifiComboboxState.isOpen = true;
    combobox.classList.add('is-open');
    if (input) input.setAttribute('aria-expanded', 'true');
    listbox.hidden = false;
    renderWifiComboboxOptions({showAll});
    positionWifiComboboxDropdown();
}

function selectWifiProfileOption(ssid) {
    const input = document.getElementById('wifi-ssid');
    const pwdInput = document.getElementById('wifi-password');
    if (input) input.value = ssid;
    if (pwdInput) {
        pwdInput.value = '';
        delete pwdInput.dataset.autofilledSsid;
    }
    updateWifiPasswordFieldState(ssid, {prefillSaved: true});
    closeWifiCombobox();
}

async function deleteWifiProfileFromHistory(ssid) {
    try {
        const data = await apiCall(`/api/config/wifi-profiles?ssid=${encodeURIComponent(ssid)}`, 'DELETE');
        mergeWifiProfiles(data?.wifi_profiles || []);
        const input = document.getElementById('wifi-ssid');
        if (input && input.value.trim() === ssid) {
            updateWifiPasswordFieldState(ssid);
        }
        renderWifiComboboxOptions({showAll: true});
        showToast(`已移除历史 Wi-Fi: ${ssid}`, 'info');
    } catch (error) {
        showToast(`移除历史 Wi-Fi 失败: ${error.message}`, 'error');
    }
}

function initWifiComboboxEvents() {
    if (wifiComboboxState.initialized) return;
    const combobox = document.getElementById('wifi-ssid-combobox');
    const input = document.getElementById('wifi-ssid');
    const toggleBtn = document.getElementById('wifi-ssid-toggle');
    const pwdInput = document.getElementById('wifi-password');
    if (!combobox || !input || !toggleBtn) return;
    wifiComboboxState.initialized = true;

    if (pwdInput) {
        pwdInput.addEventListener('input', () => {
            delete pwdInput.dataset.autofilledSsid;
        });
    }

    input.addEventListener('focus', () => {
        if (wifiComboboxState.profiles.length) {
            openWifiCombobox({showAll: true});
        }
    });
    input.addEventListener('input', () => {
        wifiComboboxState.activeIndex = -1;
        updateWifiPasswordFieldState(input.value);
        openWifiCombobox({showAll: false});
    });
    input.addEventListener('keydown', (event) => {
        if (event.key === 'ArrowDown') {
            event.preventDefault();
            if (!wifiComboboxState.isOpen) {
                openWifiCombobox({showAll: true});
                wifiComboboxState.activeIndex = wifiComboboxState.filtered.length ? 0 : -1;
            } else if (wifiComboboxState.filtered.length) {
                wifiComboboxState.activeIndex = (wifiComboboxState.activeIndex + 1) % wifiComboboxState.filtered.length;
            }
            renderWifiComboboxOptions({showAll: !input.value.trim() || wifiComboboxState.filtered.length === wifiComboboxState.profiles.length});
        } else if (event.key === 'ArrowUp') {
            event.preventDefault();
            if (wifiComboboxState.isOpen && wifiComboboxState.filtered.length) {
                wifiComboboxState.activeIndex = (wifiComboboxState.activeIndex - 1 + wifiComboboxState.filtered.length) % wifiComboboxState.filtered.length;
                renderWifiComboboxOptions({showAll: !input.value.trim() || wifiComboboxState.filtered.length === wifiComboboxState.profiles.length});
            }
        } else if (event.key === 'Enter' && wifiComboboxState.isOpen && wifiComboboxState.activeIndex >= 0) {
            const chosen = wifiComboboxState.filtered[wifiComboboxState.activeIndex];
            if (chosen) {
                event.preventDefault();
                selectWifiProfileOption(chosen.ssid);
            }
        } else if (event.key === 'Escape' && wifiComboboxState.isOpen) {
            event.preventDefault();
            event.stopPropagation();
            closeWifiCombobox();
        }
    });
    toggleBtn.addEventListener('mousedown', (event) => {
        event.preventDefault();
    });
    toggleBtn.addEventListener('click', () => {
        if (wifiComboboxState.isOpen) {
            closeWifiCombobox();
        } else {
            openWifiCombobox({showAll: true});
            input.focus();
        }
    });
    document.addEventListener('mousedown', (event) => {
        const listbox = document.getElementById('wifi-ssid-listbox');
        if (
            wifiComboboxState.isOpen
            && !combobox.contains(event.target)
            && !(listbox && listbox.contains(event.target))
        ) {
            closeWifiCombobox();
        }
    });
    window.addEventListener('resize', () => {
        if (wifiComboboxState.isOpen) positionWifiComboboxDropdown();
    });
}

async function connectWifi() {
    if (!validateDeviceSelection()) return;
    initWifiComboboxEvents();
    closeWifiCombobox();

    const profiles = await loadWifiProfiles({includePassword: true});
    const saved = readSavedWifiCredentials();
    const wifi = state.config?.wifi || {};
    const ssidInput = document.getElementById('wifi-ssid');
    const pwdInput = document.getElementById('wifi-password');

    const initialSsid = (profiles[0] && profiles[0].ssid) || saved.ssid || wifi.ssid || '';
    if (ssidInput) ssidInput.value = initialSsid;
    if (pwdInput) {
        pwdInput.value = '';
        pwdInput.onfocus = null;
        delete pwdInput.dataset.savedPassword;
        delete pwdInput.dataset.autofilledSsid;
    }
    updateWifiPasswordFieldState(initialSsid, {prefillSaved: true});
    ModalManager.open('wifi-modal');
}

function closeWifiModal() {
    closeWifiCombobox();
    const pwdInput = document.getElementById('wifi-password');
    if (pwdInput) {
        pwdInput.value = '';
        delete pwdInput.dataset.autofilledSsid;
    }
    wifiComboboxState.profiles.forEach(item => {
        if (item) item.savedPassword = '';
    });
    ModalManager.close('wifi-modal');
}

async function submitWifiConfig() {
    const ssid = document.getElementById('wifi-ssid').value.trim();
    const password = document.getElementById('wifi-password').value.trim();
    const matchedProfile = findWifiProfileBySsid(ssid);
    const hasServerSavedPassword = Boolean(matchedProfile && matchedProfile.has_password && !matchedProfile.legacyPassword);

    if (!ssid) {
        showToast('Wi-Fi 名称 (SSID) 不能为空', 'error');
        return;
    }
    if (!password && !hasServerSavedPassword) {
        showToast('密码不能为空（或选择已保存密码的历史 Wi-Fi）', 'error');
        return;
    }

    try {
        closeWifiModal();

        const workerId = selectedClusterWorker();
        // 执行集：过滤掉不可用设备的恢复记忆勾选（审核 P2）。
        const devices = selectedTestDeviceIds();
        if (!devices.length) {
            showToast('所选设备当前不可连接 Wi-Fi，请重新选择', 'warning');
            return;
        }
        addWorkerLog(workerId, `正在连接 Wi-Fi (${ssid})...`, 'info');
        showToast('正在连接 Wi-Fi...', 'info');

        await apiCall(workerId ? '/api/cluster/devices/actions' : '/api/devices/wifi', 'POST',
            workerId ? {worker_id: workerId, devices, action: 'wifi', ssid, password}
                     : {devices, ssid, password});

        // 仅在本地记录最近使用的 SSID；密码由服务端加密保存在历史配置中。
        saveLastWifiSsid(ssid);
        loadWifiProfiles().catch(() => {});
        addWorkerLog(workerId, `Wi-Fi 连接命令已发送 (${ssid})`, 'success');
    } catch (error) {
        addLogEntry('连接 WiFi 失败: ' + error.message, 'error');
    }
}

// Bootloader 批量操作的逐设备结果分类（对应 features/devices/bootloader_api.py
// 的响应层契约）：
// - applied_pending_boot：命令已生效、设备未回到 Android——不是操作失败；
//   重复下发会重复执行解锁/上锁这类高风险操作；
// - 未确认退出：retain_lock、remote_exit_confirmed=false，或仅在未确认已生效时的
//   reconcile_required——错误语义优先于"已生效"展示；设备明确已生效待开机时
//   （applied_pending_boot=true 且退出已确认），reconcile_required 仅代表服务端保留
//   设备锁待确认开机，不应降级成"远端命令退出未确认"；
// - 其余失败：逐台保留错误详情。
function summarizeBootloaderResults(items) {
    const results = Array.isArray(items) ? items.filter(Boolean) : [];
    const succeeded = results.filter(item => item.success);
    const failed = results.filter(item => !item.success);
    const isUnconfirmed = item => item.retain_lock === true
        || item.remote_exit_confirmed === false
        || (item.reconcile_required === true && !item.applied_pending_boot);
    const unconfirmed = failed.filter(isUnconfirmed);
    const applied = failed.filter(item => item.applied_pending_boot && !isUnconfirmed(item));
    const plain = failed.filter(item => !isUnconfirmed(item) && !item.applied_pending_boot);
    return {results, succeeded, failed, unconfirmed, applied, plain};
}

const bootloaderResultDetail = items => items.map(
    item => `${item.device}: ${item.error || item.output || '未知错误'}`
).join('; ');

// 统一结算入口：成功/2xx 信封、502 的 details.results 与终态 failed/cancelled
// 的 command.result 共用同一分类与渲染，避免两份重复判断和 toast。
// 返回失败消息（调用方继续抛出，保留错误语义与提权流程）或 null。
// acceptedCommandId（已受理待核对）不经过这里，由调用方单独处理。
function settleBootloaderOutcome(payload, actionText, workerId, devices, envelopeError = '') {
    const envelope = payload && typeof payload === 'object' ? payload : {};
    const outcome = summarizeBootloaderResults(
        envelope.data?.results || envelope.results || envelope.result?.results || []
    );
    if (envelope.reconcile_required === true && !outcome.unconfirmed.length) {
        // 批次级对账标记：全部失败记录按未确认退出对待。
        outcome.unconfirmed = outcome.failed.slice();
        outcome.applied = [];
        outcome.plain = [];
    }
    const envelopeMessage = envelopeError
        || (envelope.success === false ? (envelope.error || '') : '');
    if (!outcome.results.length) {
        // 没有任何逐设备记录=操作未确认执行（accepted 不是成功，空结果
        // 不能当成全部成功）。
        const message = envelopeMessage || `设备${actionText}没有返回逐设备结果`;
        showToast(message, 'error');
        return message;
    }
    if (envelopeMessage && !outcome.failed.length) {
        // 信封报失败但逐设备全成功属矛盾状态，按失败处理（旧保护）。
        return envelopeMessage;
    }
    const failures = [];
    if (outcome.unconfirmed.length) {
        // 未确认退出：不显示"已生效"结论，保留设备占用锁待核对。
        const detail = bootloaderResultDetail(outcome.unconfirmed);
        showToast(`[${actionText}] 远端命令退出未确认，请核对设备占用锁：${detail}`, 'error');
        failures.push(`远端命令退出未确认：${detail}`);
    }
    if (outcome.plain.length) {
        const detail = bootloaderResultDetail(outcome.plain);
        showToast(`[${actionText}] ${outcome.plain.length} 台设备命令未生效：${detail}`, 'error');
        failures.push(`命令未生效：${detail}`);
    }
    for (const item of outcome.applied) {
        const reason = String(item.error || item.output || '').split('\n')
            .map(line => line.trim()).filter(Boolean).pop() || '等待设备启动';
        addLogEntry(`[${item.device}] ${actionText}命令已生效，设备未回到 Android：${reason}`, 'warning');
    }
    if (outcome.succeeded.length || outcome.applied.length) {
        // 分类别汇总，不提供整批重试建议：未生效与未确认只逐台列出。
        const parts = [];
        if (outcome.succeeded.length) parts.push(`成功 ${outcome.succeeded.length} 台`);
        if (outcome.applied.length) parts.push(`已生效待开机 ${outcome.applied.length} 台`);
        if (outcome.applied.length && !outcome.plain.length && !outcome.unconfirmed.length) {
            parts.push('请勿重复执行');
        }
        const summary = `设备${actionText}命令已下发：${parts.join('，')}`;
        showToast(summary, outcome.applied.length ? 'warning' : 'success');
        addWorkerLog(workerId, summary, outcome.applied.length ? 'warning' : 'info');
        // 已生效/成功的设备会经历 fastboot→正常启动的状态转换：轮询刷新
        // 直到设备重新上线，避免界面停留在旧状态。
        loadDevices(true).catch(() => {});
        startBurnDeviceProtocolRefresh(devices);
    }
    if (failures.length) {
        return envelopeMessage || failures.join('；');
    }
    if (!outcome.failed.length) {
        addWorkerLog(workerId, `设备${actionText}完成`, 'info');
    }
    return null;
}

async function lockSelectedDevices(action) {
    if (!validateBootloaderDeviceSelection()) return;

    const buttonId = action === 'lock' ? 'btn-lock-device' : 'btn-unlock-device';
    const button = document.getElementById(buttonId);
    const actionText = action === 'lock' ? '锁定' : '解锁';

    // 禁用按钮，防止重复点击
    if (button) {
        button.disabled = true;
        button.style.opacity = '0.5';
        button.style.cursor = 'not-allowed';
    }

    try {
        const workerId = selectedClusterWorker();
        // 执行集：专用 Bootloader 谓词——空闲的本机或 Worker Fastboot 及
        // ADB 可用设备；ADB Proxy 与占用设备被谓词排除（审核 P2）。
        const devices = selectedDeviceIdsMatching(isSelectableBootloaderDevice);
        if (!devices.length) {
            showToast('所选设备当前不可执行 Bootloader 操作，请重新选择', 'warning');
            return;
        }
        addWorkerLog(workerId, `正在${actionText}设备...`, 'info');
        // Cluster 通道是异步命令：等待窗口到期 POST 只回 accepted + command_id
        // （accepted 表示"已受理"，不是成功），executeClusterCommandAndWait
        // 继续轮询命令终态并返回 command.result。silentToast 关闭 apiCall 的
        // 原始报错，由下方分支按结果语义补回。
        let result;
        const elevationLabel = `${actionText}设备 Bootloader`;
        try {
            result = workerId
                ? await executeClusterCommandAndWait({
                    worker_id: workerId,
                    devices,
                    action: action === 'lock' ? 'bootloader_lock' : 'bootloader_unlock',
                }, null, {silentToast: true, elevationLabel})
                : await apiCall(`/api/devices/bootloader-${action}`, 'POST', {devices}, {silentToast: true, elevationLabel});
        } catch (error) {
            if (error?.elevationDeclined) return;
            // 只信任等待函数标注的 acceptedCommandId（仅在等待窗口超时、
            // 断网或取消时出现）：终态 502 信封里的 details.command_id 属于
            // 已结算的失败命令，不得当成"已受理待核对"（尤其
            // reconcile_required）。
            if (error?.acceptedCommandId) {
                showToast(`命令已受理（${error.acceptedCommandId}），结果待核对，请勿重复下发`, 'warning');
                addWorkerLog(workerId, `Bootloader 命令已受理待核对：${error.acceptedCommandId}`, 'warning');
                // 刷新意图已表达；断网时传输层会在 requestRaw 正确拒绝
                // （GmsService 断路器），结果未知阶段不进入协议刷新。
                loadDevices(true).catch(() => {});
                return;
            }
            // 立即失败的 ApiError 逐设备详情在 error.details；等待函数抛出的
            // 终态 failed/cancelled 详情挂在 error.command。两者都不含
            // acceptedCommandId。
            const source = error?.command?.result ?? error?.details ?? {};
            const failureMessage = settleBootloaderOutcome(
                source, actionText, workerId, devices, error?.message || ''
            );
            if (failureMessage !== null) {
                // 失败语义：原始报错补回（silentToast 已关闭 apiCall 的报错），
                // 继续抛出保留提权与错误日志。
                if (error.message) showToast(error.message, 'error');
                throw error;
            }
            // 已生效待开机/混合批次已由统一结算展示并刷新，不再按失败上报。
            return;
        }
        const successMessage = settleBootloaderOutcome(result, actionText, workerId, devices);
        if (successMessage !== null) {
            throw new Error(successMessage);
        }
    } catch (error) {
        addLogEntry(`设备${actionText}失败: ${error.message}`, 'error');
    } finally {
        // 恢复按钮状态
        if (button) {
            button.disabled = false;
            button.style.opacity = '1';
            button.style.cursor = 'pointer';
        }
    }
}

async function checkDeviceLockStatus() {
    if (!validateDeviceSelection()) return;

    const button = document.getElementById('btn-check-lock-status');

    // 禁用按钮，防止重复点击
    if (button) {
        button.disabled = true;
        button.style.opacity = '0.5';
        button.style.cursor = 'not-allowed';
    }

    try {
        const workerId = selectedClusterWorker();
        const devices = selectedWorkspaceDeviceIds();
        if (!devices.length) {
            showToast('所选设备当前不可查询，请重新选择', 'warning');
            return;
        }
        const result = await apiCall(workerId ? '/api/cluster/devices/actions' : '/api/devices/bootloader-status', 'POST',
            workerId ? {worker_id: workerId, devices, action: 'bootloader_status'}
                     : {devices});
        addWorkerLog(workerId, '设备锁定状态: ' + JSON.stringify(result, null, 2), 'info');
    } catch (error) {
        addLogEntry('获取锁定状态失败: ' + error.message, 'error');
    } finally {
        // 恢复按钮状态
        if (button) {
            button.disabled = false;
            button.style.opacity = '1';
            button.style.cursor = 'pointer';
        }
    }
}

async function collectDeviceInfo() {
    if (!validateDeviceSelection()) return;

    const button = document.getElementById('btn-device-info');
    const workerId = selectedClusterWorker();
    const requestScope = workspaceWorkerId();

    // 禁用按钮，防止重复点击
    if (button) {
        button.disabled = true;
        button.style.opacity = '0.5';
        button.style.cursor = 'not-allowed';
    }

    try {
        const devices = selectedWorkspaceDeviceIds();
        if (!devices.length) {
            showToast('所选设备当前不可查询，请重新选择', 'warning');
            return;
        }
        const result = await apiCall(workerId ? '/api/cluster/devices/actions' : '/api/devices/info', 'POST',
            workerId ? {worker_id: workerId, devices, action: 'get_properties'}
                     : {devices});
        const partial = (result.data?.results || []).some(item => item.complete === false);
        addWorkerLog(workerId, `${partial ? '设备信息（部分字段缺失）' : '设备信息'}: ` + JSON.stringify(result, null, 2), partial ? 'warning' : 'info');
    } catch (error) {
        const deviceId = error.details?.device;
        const status = {absent: 'offline', offline: 'offline', unauthorized: 'unauthorized', unknown: 'unknown'}[error.details?.adb_state];
        if (deviceId && status && workspaceWorkerId() === requestScope) {
            state.devices = state.devices.map(device => typeof device === 'object' && device.device_id === deviceId
                ? {...device, status, state: status, stale: status === 'unknown'} : device);
            renderDevices();
        }
        addLogEntry('获取设备信息失败: ' + error.message, 'error');
    } finally {
        // 恢复按钮状态
        if (button) {
            button.disabled = false;
            button.style.opacity = '1';
            button.style.cursor = 'pointer';
        }
    }
}
