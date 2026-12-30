function serialForWorker(value, workerId) {
    const serial = String(value || '');
    const prefix = `${workerId}:`;
    return workerId && serial.startsWith(prefix) ? serial.slice(prefix.length) : serial;
}

// Cluster workspace, device inventory, and suite selection extracted from navigation.js.
// ==================== Device Management ====================
let _loadClusterWorkersInFlight = null;
async function loadClusterWorkers(forceRefresh = false) {
    const select = document.getElementById('cluster-worker');
    if (!select) return;
    if (typeof initializeClusterMode === 'function') {
        await initializeClusterMode();
    }
    if (_loadClusterWorkersInFlight) return _loadClusterWorkersInFlight;
    _loadClusterWorkersInFlight = (async () => {
        try {
            await (window.GmsWorkspace?.ready || Promise.resolve());
            const localWorkerId = workspaceLocalWorkerId();
            const workers = (await window.GmsWorkspace.loadClusterWorkers(forceRefresh)).filter(worker =>
                worker.status !== 'offline'
                && (state.clusterStatus?.enabled || worker.id === localWorkerId)
            );
            const context = window.GmsWorkspace?.get?.() || {};
            const optionData = [];
            if (!workers.some(worker => worker.id === localWorkerId)) {
                optionData.push({value: localWorkerId, label: localWorkerId});
            }
            for (const worker of workers) {
                optionData.push({
                    value: worker.id,
                    label: worker.id,
                });
            }

            const availableValues = new Set(optionData.map(option => option.value));
            const contextWorkerId = context.worker_id || localWorkerId;
            const selectedWorkerId = availableValues.has(contextWorkerId)
                ? contextWorkerId
                : (availableValues.has(select.value)
                    ? select.value
                    : (availableValues.has(localWorkerId) ? localWorkerId : optionData[0]?.value || ''));
            const optionsUnchanged = select.options.length === optionData.length
                && optionData.every((option, index) => {
                    const currentOption = select.options[index];
                    return currentOption.value === option.value
                        && currentOption.textContent === option.label;
                });

            // 列表没有变化时保留现有 DOM，避免自动刷新导致原生 select 重新绘制。
            if (!optionsUnchanged) {
                const fragment = document.createDocumentFragment();
                for (const item of optionData) {
                    const option = document.createElement('option');
                    option.value = item.value;
                    option.textContent = item.label;
                    option.selected = item.value === selectedWorkerId;
                    fragment.appendChild(option);
                }
                select.replaceChildren(fragment);
            } else if (select.value !== selectedWorkerId) {
                select.value = selectedWorkerId;
            }

            select.dataset.workersLoaded = 'true';
            select.setAttribute('aria-busy', 'false');
            const clusterModeEnabled = Boolean(
                state.clusterStatus?.enabled && context.scope_mode === 'cluster'
            );
            select.disabled = !clusterModeEnabled;
            if (selectedWorkerId) {
                window.gmsWritePrivateStorage?.(
                    'gms_cluster_worker_paint',
                    JSON.stringify({ workerId: selectedWorkerId, clusterModeEnabled }),
                    true
                );
            }
        } finally {
            _loadClusterWorkersInFlight = null;
        }
    })();
    return _loadClusterWorkersInFlight;
}

// F5 刷新首帧即恢复上次已确认的测试主机名称，避免下拉框闪现“加载中...”，
// 并在已有设备会话签名时避免设备区先闪出“点击刷新按钮获取设备列表...”。
(function restoreWorkspacePaintState() {
    const select = document.getElementById('cluster-worker');
    const rawWorker = window.gmsReadPrivateStorage?.('gms_cluster_worker_paint', true);
    let cachedWorkerId = '';
    if (select && rawWorker) {
        try {
            const saved = JSON.parse(rawWorker);
            cachedWorkerId = String(saved?.workerId || '');
            if (cachedWorkerId && select.dataset.workersLoaded !== 'true') {
                const option = document.createElement('option');
                option.value = cachedWorkerId;
                option.textContent = cachedWorkerId;
                option.selected = true;
                select.replaceChildren(option);
                select.setAttribute('aria-busy', 'false');
            }
        } catch (_) {
            window.gmsRemovePrivateStorage?.('gms_cluster_worker_paint', true);
        }
    }

    const leftCol = document.getElementById('device-list-left');
    const rawSig = window.gmsReadPrivateStorage?.('gms_last_device_refresh_sig', true);
    if (leftCol && rawSig) {
        try {
            const sigMap = JSON.parse(rawSig);
            const sig = sigMap && typeof sigMap === 'object'
                ? (sigMap[cachedWorkerId] || sigMap.__local__ || '')
                : '';
            const count = parseInt(String(sig).split(':')[0], 10) || 0;
            if (count > 0 && leftCol.querySelector('.empty-message')) {
                leftCol.replaceChildren();
            }
        } catch (_) {
            // ignore malformed cache
        }
    }
})();

async function resolveClusterHost(workerId) {
    let hosts;
    if (typeof window.loadClusterHostDirectory === 'function') {
        hosts = await window.loadClusterHostDirectory();
    } else {
        const payload = await window.GmsApi.requestJson('/api/cluster/hosts', {cache: 'no-store'});
        hosts = payload.hosts || [];
    }
    const host = hosts.find(item => item.worker_id === workerId);
    if (!host || !host.address || !host.ssh_user) {
        throw new Error(`Worker ${workerId} 缺少 SSH 主机信息`);
    }
    if (host.status === 'offline') {
        throw new Error(`Worker ${workerId} 当前离线`);
    }
    return host;
}

function updateTestHostScopedControls(workerId = workspaceWorkerId()) {
    const remoteSelected = Boolean(workerId && !isLocalWorkspaceWorker(workerId));
    // 诊断类按钮（SSHD/路由）作用于平台网络（Controller/设备源主机），
    // 与所选测试 Worker 无关；VPN 则按当前测试主机路由。
    // 远端 Worker 模式下均保持可点击，仅提示作用域。
    const controllerScoped = {
        'check-sshd-btn': 'SSHD 检查面向设备源主机（Controller 执行）',
        'check-routing-btn': '路由检查面向 Controller 与浏览器客户端',
        'vpn-connect-btn': 'VPN 连接由当前选中的测试主机管理',
    };
    Object.entries(controllerScoped).forEach(([id, message]) => {
        const control = document.getElementById(id);
        if (!control) return;
        control.disabled = false;
        control.title = remoteSelected
            ? `${message}；当前已选择远端 Worker`
            : '';
    });
    const usbip = document.getElementById('usbip-btn');
    if (usbip) {
        usbip.disabled = false;
        usbip.title = remoteSelected
            ? '选择设备来源和接入主机；远端 Worker 接入将在后端分发启用后开放'
            : '选择设备来源、接入主机和 USB 设备';
    }
    const adbForward = document.getElementById('adb-forward-btn');
    if (adbForward) {
        adbForward.disabled = adbProxyOperationRunning;
        adbForward.title = '选择ADB设备来源和接入主机（不依赖USB/IP内核模块）';
    }
}

function workspaceLocalWorkerId() {
    // 优先级：workspace context（模板注入的真实配置 + 唯一兜底源）→ Cluster Status →
    // bootstrap。
    return window.GmsWorkspace?.localWorkerId?.()
        || state.clusterStatus?.local_worker_id
        || window.__GMS_BOOTSTRAP__?.localWorkerId
        || '';
}

function isLocalWorkspaceWorker(workerId) {
    // 与 workspaceLocalWorkerId() 的解析值（context → Cluster Status →
    // bootstrap）比较，不在业务脚本中硬编码默认 Worker ID。
    return !workerId || workerId === workspaceLocalWorkerId();
}

function workspaceWorkerId() {
    const context = window.GmsWorkspace?.get?.() || {};
    if (!context.scope_mode) return '';
    if (context.scope_mode !== 'cluster') return workspaceLocalWorkerId();
    return context.worker_id || workspaceLocalWorkerId();
}

function syncWorkspaceWorkerSelectors(workerId, { includeSuiteBrowser = true } = {}) {
    // 只同步执行目标选择器（cluster-worker）；suite-worker-select 属于 Suite Browser
    // 页内浏览状态，仅在模式切换或显式切换执行主机（且用户不在 Suite Browser 页）时同步，
    // 避免后台 workspace-context 变更把正在浏览的套件页下拉框拉回旧主机。
    const targets = includeSuiteBrowser
        ? ['cluster-worker', 'suite-worker-select']
        : ['cluster-worker'];
    for (const id of targets) {
        const select = document.getElementById(id);
        if (!select) continue;
        if (Array.from(select.options).some(option => option.value === workerId)) {
            select.value = workerId;
        }
    }
}

function updateClusterToggleUI(enabled) {
    const row = document.getElementById('cluster-mode-toggle-row');
    const label = document.getElementById('cluster-mode-label');
    if (!row || !label) return;
    if (enabled) {
        label.textContent = '集群模式 · 点击切换单机';
        row.title = '当前为集群模式，点击切换到单机模式';
        row.classList.add('active');
    } else {
        label.textContent = '单机模式 · 点击切换集群';
        row.title = '当前为单机模式，点击切换到集群模式';
        row.classList.remove('active');
    }
}

function applyClusterMode(enabled) {
    const body = document.body;
    if (body) {
        body.classList.remove(
            'workspace-scope-pending',
            'workspace-scope-single',
            'workspace-scope-cluster'
        );
        body.classList.add(enabled ? 'workspace-scope-cluster' : 'workspace-scope-single');
        const paintScope = enabled ? 'cluster' : 'single';
        document.documentElement.dataset.workspacePaintScope = paintScope;
        window.gmsWritePrivateStorage('gms_workspace_paint_scope', paintScope, true);
    }
    document.querySelectorAll('.sidebar-item[data-page="cluster"]').forEach(item => {
        // 集群管理页也是启用集群模式和接入 Worker 的入口，单机模式下也必须可见。
        item.style.display = '';
    });
    const testHostSelect = document.getElementById('cluster-worker');
    if (testHostSelect) {
        const workersLoaded = testHostSelect.dataset.workersLoaded === 'true';
        testHostSelect.disabled = !enabled || !workersLoaded;
        testHostSelect.title = enabled
            ? (workersLoaded
                ? '选择执行测试的 Cluster Worker'
                : '正在加载测试主机列表')
            : '当前为单机模式；切换到集群模式后可选择远端测试主机';
    }
    const reportsWorkerSelect = document.getElementById('reports-worker-filter');
    if (reportsWorkerSelect) reportsWorkerSelect.disabled = !enabled;
    const terminalControl = document.getElementById('terminal-worker-control');
    if (terminalControl) terminalControl.style.display = enabled ? 'contents' : 'none';
    if (!enabled) {
        syncWorkspaceWorkerSelectors(workspaceLocalWorkerId());
    }
    if (typeof window.applyHostWorkspaceScopeMode === 'function') {
        window.applyHostWorkspaceScopeMode(enabled);
    }
    updateTestHostScopedControls(enabled
        ? (window.GmsWorkspace?.get?.().worker_id || workspaceLocalWorkerId())
        : workspaceLocalWorkerId());
    updateClusterToggleUI(enabled);
}

// toggleClusterMode 的统一清理；switchTestWorker 在下方内联同一组清理，
// 改动需两处同步。漏掉这组清理会把上一主机的活跃任务状态挂到新模式
// 上下文（job/attempt/testStopping/sessionStorage）。
function clearActiveTestContext() {
    state.clusterJobId = '';
    resetClusterEventCursor();
    state.testing = false;
    state.testStarting = false;
    state.testStopping = false;
    window.gmsRemovePrivateStorage('active_cluster_job', true);
    updateTestToggleButton(false);
}

async function toggleClusterMode() {
    await (window.GmsWorkspace?.ready || Promise.resolve());
    const row = document.getElementById('cluster-mode-toggle-row');
    if (row) { row.style.pointerEvents = 'none'; row.style.opacity = '0.6'; }
    try {
        const infrastructureEnabled = Boolean(state.clusterStatus?.enabled);
        const wasEnabled = window.GmsWorkspace?.get?.().scope_mode === 'cluster';
        if (!wasEnabled && !infrastructureEnabled) {
            throw new Error('集群基础设施未启用，请先在服务端 configs/local/cluster.json 启用集群能力');
        }
        const context = window.GmsWorkspace?.update({
            scope_mode: wasEnabled ? 'single' : 'cluster',
            worker_id: wasEnabled ? workspaceLocalWorkerId() : (window.GmsWorkspace?.get?.().worker_id || workspaceLocalWorkerId()),
            device_ids: [],
            cluster_job_id: '',
            attempt_id: ''
        }, {source: 'cluster-toggle'});
        const enabled = context?.scope_mode === 'cluster';
        applyClusterMode(enabled);
        clearActiveTestContext();
        if (enabled) {
            const directoryRefreshes = [
                loadClusterWorkers(true).catch(error =>
                    debugLog('[Cluster] Worker list unavailable:', error)),
            ];
            if (typeof window.refreshClusterHostDirectory === 'function') {
                directoryRefreshes.push(
                    window.refreshClusterHostDirectory(true).catch(error =>
                        debugLog('[Cluster] Host directory unavailable:', error))
                );
            }
            await Promise.all(directoryRefreshes);
            showToast('已切换到集群模式', 'success');
        } else {
            showToast('已切换到单机模式', 'success');
        }
        // 重新加载设备列表以反映模式变化
        await Promise.all([loadDevices(true), loadTestSuites(true)]);
        // 模式切换时同步刷新报告列表的 Worker 过滤器
        if (typeof loadTestReports === 'function') {
            loadTestReports(currentUserFilter, false, true).catch(() => {});
        }

    } catch (error) {
        showToast(`切换模式失败: ${error.message}`, 'error');
    } finally {
        if (row) { row.style.pointerEvents = ''; row.style.opacity = ''; }
    }
}

window.toggleClusterMode = toggleClusterMode;

let _initializeClusterModeInFlight = null;
let _clusterModeInitialized = false;
async function initializeClusterMode() {
    if (_clusterModeInitialized) {
        const context = window.GmsWorkspace?.get?.() || {};
        return Boolean(state.clusterStatus?.enabled && context.scope_mode === 'cluster');
    }
    if (_initializeClusterModeInFlight) return _initializeClusterModeInFlight;
    _initializeClusterModeInFlight = (async () => {
        try {
            const [status] = await Promise.all([
                window.GmsWorkspace.loadClusterStatus(),
                window.GmsWorkspace?.ready || Promise.resolve()
            ]);
            const context = window.GmsWorkspace.get();
            state.clusterStatus = status;
            const selectedCluster = context.scope_mode === 'cluster';
            applyClusterMode(selectedCluster);
            return Boolean(status.enabled && selectedCluster);
        } catch (error) {
            debugLog('[Cluster] Status unavailable; preserving the saved workspace mode:', error);
            const scope = window.GmsWorkspace?.get?.().scope_mode;
            if (scope) applyClusterMode(scope === 'cluster');
            return false;
        } finally {
            _clusterModeInitialized = true;
            _initializeClusterModeInFlight = null;
        }
    })();
    return _initializeClusterModeInFlight;
}

window.GmsResources.listen(window, 'gms:workspace-context-ready', event => {
    if (event.detail?.clusterStatus) state.clusterStatus = event.detail.clusterStatus;
    applyClusterMode(event.detail?.context?.scope_mode === 'cluster');
    if (typeof currentPage !== 'undefined' && currentPage === 'devices') {
        loadDevicesManagement().catch(error => debugLog('[Devices] Initial scope load failed:', error));
    }
});

window.GmsResources.listen(window, 'gms:workspace-context', event => {
    const context = event.detail?.context || {};
    const previous = event.detail?.previous || {};
    const enabled = context.scope_mode === 'cluster';
    const workerId = enabled ? (context.worker_id || workspaceLocalWorkerId()) : workspaceLocalWorkerId();
    const previousWorker = previous.scope_mode === 'cluster'
        ? (previous.worker_id || workspaceLocalWorkerId())
        : workspaceLocalWorkerId();
    applyClusterMode(enabled);
    syncWorkspaceWorkerSelectors(workerId, {
        includeSuiteBrowser: !enabled || (previousWorker !== workerId
            && (typeof currentPage === 'undefined' || currentPage !== 'test-suites')),
    });
    updateTestHostScopedControls(workerId);
    if (previous.scope_mode !== context.scope_mode
            && typeof currentPage !== 'undefined' && currentPage === 'devices'
            && typeof loadDevicesManagement === 'function') {
        // 模式切换后立即刷新对应设备清单。
        window.GmsResources.timeout(() => loadDevicesManagement().catch(error =>
            debugLog('[Devices] Scope refresh failed:', error)), 0);
    }
    const contextJobId = String(context.cluster_job_id || '');
    const contextSource = String(event.detail?.source || '');
    // Viewing another module's Job is provenance, not a request to bind the
    // manual test controller (which also owns the Stop action).
    const explicitTestNavigation = contextSource === 'navigate' && context.origin_page === 'test'
        && !context.automation_run_id;
    if (explicitTestNavigation && contextJobId) {
        if (contextJobId !== state.clusterJobId) {
            state.clusterJobId = contextJobId;
            resetClusterEventCursor();
            window.gmsWritePrivateStorage('active_cluster_job', contextJobId, true);
            wakeTestStatusPolling();
        }
        // Navigation selects the test output; background status updates must
        // not override the user's subsequent manual log-tab selection.
        switchLogTab('module');
    }

    if (previousWorker !== workerId) {
        state.selectedDevices.clear();
        testSuitesCache = [];
        testSuitesWorkerId = '';
        renderTestSuitesDropdown();
    }
});

let testWorkerSwitchGeneration = 0;

async function switchTestWorker() {
    const workerId = document.getElementById('cluster-worker')?.value || workspaceLocalWorkerId();
    const switchGeneration = ++testWorkerSwitchGeneration;
    const previousWorkerLabel = isLocalWorkspaceWorker(workspaceWorkerId())
        ? '本机测试主机'
        : (window.GmsWorkspace?.get?.().worker_id || '上一台主机');
    const interruptedJobId = state.testing && state.clusterJobId ? state.clusterJobId : '';
    state.selectedDevices.clear();
    window.GmsWorkspace?.update({
        scope_mode: isLocalWorkspaceWorker(workerId) ? window.GmsWorkspace.get().scope_mode : 'cluster',
        worker_id: workerId,
        device_ids: [],
        cluster_job_id: '',
        attempt_id: ''
    }, {source: 'test'});
    syncWorkspaceWorkerSelectors(workerId);
    updateTestHostScopedControls(workerId);
    // 立即清除旧主机的测试状态：内存、sessionStorage、workspace 持久层
    // 三处同步清理，否则 F5 后 active_cluster_job 会把旧 Worker 的 job
    // 恢复到新主机上下文。旧 job 继续在后端跑；refreshTestStatusForWorker
    // 查询到新主机有活跃测试时再绑定新 job。
    state.clusterJobId = '';
    resetClusterEventCursor();
    state.testing = false;
    state.testStarting = false;
    state.testStopping = false;
    window.gmsRemovePrivateStorage('active_cluster_job', true);
    updateTestToggleButton(false);
    // 切主机后按新的 worker scope 重过滤日志面板，
    // 其他 Worker 的历史保留在 DOM 中（隐藏而非删除）。
    if (typeof applyLogScopeFilter === 'function') {
        applyLogScopeFilter();
    }
    refreshTestStatusForWorker(workerId);
    try {
        testSuitesCache = [];
        testSuitesWorkerId = '';
        await Promise.all([loadDevices(true), loadTestSuites(true)]);
        if (
            switchGeneration !== testWorkerSwitchGeneration
            || workspaceWorkerId() !== workerId
        ) return;
        // 日志面板是会话级、跨主机共用的：写一条切换标记，
        // 避免不同主机的操作/测试日志混在一起无法分辨。
        addLogEntry(`已切换测试主机: ${isLocalWorkspaceWorker(workerId) ? '本机测试主机' : workerId}`, 'info');
        if (interruptedJobId) {
            addLogEntry(
                `${previousWorkerLabel} 上的测试仍在后台运行，测试日志已停止滚动；完成后可在测试报告中查看结果`,
                'info'
            );
        }
        showToast(isLocalWorkspaceWorker(workerId)
            ? '已切换到本机测试主机'
            : `已切换到 ${workerId}，发现 ${state.devices.length} 台设备`, 'success');
    } catch (error) {
        if (
            switchGeneration !== testWorkerSwitchGeneration
            || workspaceWorkerId() !== workerId
        ) return;
        showToast(`切换 Worker 失败: ${error.message}`, 'error');
    }
}

window.switchTestWorker = switchTestWorker;

let _refreshTestStatusGeneration = 0;
async function refreshTestStatusForWorker(workerId) {
    const generation = ++_refreshTestStatusGeneration;
    try {
        const status = await apiCall('/api/test/status?logs=false');
        // 丢弃过期响应：用户可能又切换到了另一台主机
        if (generation !== _refreshTestStatusGeneration) return;
        const activeJobs = Array.isArray(status.active_jobs) ? status.active_jobs : [];
        const job = activeJobs.find(j => j.worker_id === workerId && !j.automation_run_id);
        if (job) {
            state.testing = true;
            state.clusterJobId = job.id;
            resetClusterEventCursor();
            state.testStopping = job.status === 'stopping';
            window.gmsWritePrivateStorage('active_cluster_job', job.id, true);
            window.GmsWorkspace?.update(
                {cluster_job_id: job.id, attempt_id: job.attempt_id || ''},
                {source: 'worker-switch'}
            );
            updateTestToggleButton(true);
            wakeTestStatusPolling();
        } else {
            // 当前主机没有活跃测试，恢复空闲状态并清掉持久层的旧 job 绑定
            // （否则 F5 后 active_cluster_job 会恢复别的 Worker 的任务）。
            state.testing = false;
            state.testStarting = false;
            state.testStopping = false;
            state.clusterJobId = '';
            resetClusterEventCursor();
            window.gmsRemovePrivateStorage('active_cluster_job', true);
            window.GmsWorkspace?.update(
                {cluster_job_id: '', attempt_id: ''},
                {source: 'worker-switch-idle'}
            );
            updateTestToggleButton(false);
        }
    } catch (error) {
        debugLog('[Worker Switch] Failed to check test status:', error);
        // 请求失败时保守地保持当前状态不变，避免误清测试状态
    }
}

let deviceRefreshGeneration = 0;
const deviceRefreshFlights = new Map();

function workspaceDeviceStatus(device) {
    if (typeof device === 'string') return 'online';
    if (device?.stale) return 'unknown';
    const status = String(device?.status || device?.state || 'unknown').toLowerCase();
    if (['online', 'available', 'device'].includes(status)) {
        if (device.protocol === 'usb_only') return 'usb_only';
        if (device.protocol === 'fastboot') return 'fastboot';
        if (device.protocol === 'rockusb-maskrom' || device.protocol === 'maskrom') return 'maskrom';
        if (device.protocol === 'rockusb-loader' || device.protocol === 'loader' || device.protocol === 'rockusb') return 'loader';
    }
    if (['rockusb-maskrom', 'maskrom'].includes(status)) return 'maskrom';
    if (['rockusb-loader', 'loader', 'rockusb'].includes(status)) return 'loader';
    return status === 'device' ? 'online' : status;
}

function isSelectableTestDevice(device) {
    if (typeof device === 'string') return true;
    const status = workspaceDeviceStatus(device);
    return !device.locked && ['online', 'available'].includes(status);
}

function isSelectableBootloaderDevice(device) {
    if (typeof device === 'string') return true;
    if (device.transport === 'adb_proxy') return false;
    const status = workspaceDeviceStatus(device);
    if (status === 'fastboot') {
        // 空闲的 Worker Fastboot 同样可执行 bootloader 锁定/解锁：
        // Worker API/执行器支持 fastboot 通道，执行集由 lockSelectedDevices
        // 按 isSelectableBootloaderDevice 过滤，与勾选资格共用同一谓词。
        return !device.locked;
    }
    return !device.locked && ['online', 'available'].includes(status);
}

function isSelectableWorkspaceDevice(device) {
    if (typeof device === 'string') return true;
    const status = workspaceDeviceStatus(device);
    if (status === 'fastboot') {
        // 勾选层：空闲的 Worker Fastboot 可勾选并进入专用 Bootloader 执行集
        // （lockSelectedDevices 按 isSelectableBootloaderDevice 过滤）。
        // CTS、重启和烧写仍用各自执行谓词，不继承这里的放宽。
        return !device.locked && device.transport !== 'adb_proxy';
    }
    if (status === 'loader' || status === 'maskrom') {
        // Loader/MaskROM 设备由本机或远端 Worker 固件烧写链路直接处理（跳过 reboot loader）。
        return !device.locked && device.transport !== 'adb_proxy';
    }
    return !device.locked && ['online', 'available'].includes(status);
}

function isSelectableBurnStateDevice(device) {
    if (typeof device === 'string') return true;
    if (device.transport === 'adb_proxy') return false;
    const status = workspaceDeviceStatus(device);
    // Loader/MaskROM 设备直接进入 upgrade_tool uf（本机与 Worker 均可直接烧写）。
    if (status === 'loader' || status === 'maskrom') {
        return !device.locked;
    }
    // Fastboot 设备烧写前由后端 fastboot reboot 回 ADB 再进 Loader，目前仅本机直连放行。
    return status === 'fastboot'
        && !device.locked
        && !device.cluster_worker_id;
}

function isSelectableRebootDevice(device) {
    if (isSelectableTestDevice(device)) return true;
    // 停在 Fastboot/Fastbootd 或 Rockusb Loader/MaskROM 的设备均支持重启：
    // Fastboot 走 fastboot reboot，Loader/MaskROM 走 upgrade_tool rd（后端校验单台设备）；
    // ADB Proxy 远程设备没有本地 USB 通道，不允许在 Fastboot/Loader 态重启。
    const status = workspaceDeviceStatus(device);
    return (status === 'fastboot' || status === 'loader' || status === 'maskrom')
        && !device.locked
        && device.transport !== 'adb_proxy';
}

function isSelectableFactoryResetDevice(device) {
    if (isSelectableTestDevice(device)) return true;
    // 恢复出厂仅支持 ADB 在线与 Fastboot/Fastbootd 设备，不支持 Loader 烧写态。
    const status = workspaceDeviceStatus(device);
    return status === 'fastboot' && !device.locked && device.transport !== 'adb_proxy';
}

// 设备选择的三类概念（审核 P2）：
// - 历史选择偏好（remembered）：GmsWorkspace.device_ids，跨会话记忆，
//   loadDevices 恢复勾选时使用，不直接参与执行；
// - 当前页面有效选择（selected）：state.selectedDevices，勾选框状态，
//   可能包含暂时不可用的设备（占用/失联时保留勾选以便恢复）；
// - 实际执行目标（execution）：下面 selected*DeviceIds() 系列——提交
//   烧写、CTS、设备操作请求时，只能使用经过最新库存与状态校验的集合，
//   后端仍会重复校验。禁止把 state.selectedDevices 原样发给执行接口。
function selectedDeviceIdsMatching(predicate) {
    return Array.from(state.selectedDevices).filter(deviceId => {
        const device = state.devices.find(item => (
            (typeof item === 'string' ? item : item.device_id) === deviceId
        ));
        return device && predicate(device);
    });
}

function selectedTestDeviceIds() {
    return selectedDeviceIdsMatching(isSelectableTestDevice);
}

function selectedRebootDeviceIds() {
    return selectedDeviceIdsMatching(isSelectableRebootDevice);
}

function selectedFactoryResetDeviceIds() {
    return selectedDeviceIdsMatching(isSelectableFactoryResetDevice);
}

function selectedWorkspaceDeviceIds() {
    // 旧执行契约：GSI/烧写等执行集只接受本机可操作的 Fastboot——勾选层
    // 放宽（isSelectableWorkspaceDevice 允许空闲 Worker Fastboot 勾选，
    // 供专用 Bootloader 谓词使用）后，这里必须重新排除远端 Fastboot。
    return selectedDeviceIdsMatching(device =>
        !(workspaceDeviceStatus(device) === 'fastboot' && device.cluster_worker_id)
        && isSelectableWorkspaceDevice(device)
    );
}

function selectedBurnableDeviceIds() {
    return selectedDeviceIdsMatching(
        device => isSelectableTestDevice(device) || isSelectableBurnStateDevice(device)
    );
}

let _pruningSelection = false;

function pruneSelectionToExecutableDevices() {
    // state.selectedDevices 是当前页面有效选择（保留勾选记忆语义），而
    // 执行目标必须是当前库存里至少本机可操作（isSelectableWorkspaceDevice：
    // ADB online 或本机 fastboot/loader，供解锁/bootloader 操作）的设备；
    // 设备转为占用、失联、离线或已从库存消失后，渲染前把它从集合移除，
    // 避免"勾选已消失但提交仍包含"的隐性选中。恢复记忆由 loadDevices 从
    // GmsWorkspace.device_ids 重新加回，这里是同一语义的执行侧兜底。
    // 设备清单未加载时不动集合，防止把恢复流程误清空。执行请求本身只
    // 允许携带 selected*DeviceIds() 执行集；操作门槛仍由各入口的
    // validate* 函数把关（如 fastboot 设备不可执行 ADB 测试）。
    if (_pruningSelection || state.devices.length === 0) return;
    _pruningSelection = true;
    try {
        const actionable = new Set(selectedDeviceIdsMatching(isSelectableWorkspaceDevice));
        const stale = Array.from(state.selectedDevices).filter(id => !actionable.has(id));
        if (stale.length === 0) return;
        for (const id of stale) state.selectedDevices.delete(id);
        window.GmsWorkspace?.update(
            {device_ids: Array.from(state.selectedDevices)},
            {source: 'selection-prune', persist: false}
        );
    } finally {
        _pruningSelection = false;
    }
}

function fetchDevicesForWorker(workerId, forceRefresh, source) {
    const localWorker = isLocalWorkspaceWorker(workerId);
    const requestKey = JSON.stringify([workerId, forceRefresh, localWorker ? source || '' : '']);
    const existing = deviceRefreshFlights.get(requestKey);
    if (existing) return existing;

    const request = (async () => {
        if (localWorker) {
            const params = new URLSearchParams();
            if (forceRefresh) params.set('force_refresh', '1');
            if (source) params.set('source', source);
            const query = params.toString();
            const url = `/api/devices/list${query ? '?' + query : ''}`;
            return apiCall(url);
        }
        const payload = await window.GmsApi.requestJson(
            `/api/cluster/devices?worker_id=${encodeURIComponent(workerId)}`, {cache: 'no-store'}
        );
        return (payload.devices || [])
            .filter(device => !['offline', 'unknown'].includes(device.state))
            .map(device => {
                const lockedStates = ['allocated', 'leased', 'busy', 'external_busy', 'reserved'];
                const isLocked = Boolean(device.claimed || lockedStates.includes(device.state));
                const lockLabels = {
                    'cluster-job': '测试任务',
                    'cluster-device-action': '设备操作',
                    'cluster-firmware': '固件烧写'
                };
                return {
                    ...(device.properties || {}),
                    device_id: device.id,
                    serial: device.serial,
                    worker_id: workerId,
                    cluster_worker_id: workerId,
                    transport: device.transport || 'local_usb',
                    locked: isLocked,
                    locked_by: isLocked
                        ? (lockLabels[device.claim_source_type]
                            || device.claim_source_type
                            || device.state
                            || '平台操作')
                        : '',
                    locked_by_self: false,
                    state: device.state,
                    status: device.state === 'available' ? 'online' : device.state
                };
            });
    })();
    deviceRefreshFlights.set(requestKey, request);
    const clearFlight = () => {
        if (deviceRefreshFlights.get(requestKey) === request) {
            deviceRefreshFlights.delete(requestKey);
        }
    };
    request.then(clearFlight, clearFlight);
    return request;
}

async function loadDevices(forceRefresh = false, options = {}) {
    await (window.GmsWorkspace?.ready || Promise.resolve());
    const signal = options?.signal;
    if (signal?.aborted) return state.devices;
    const workerId = workspaceWorkerId();
    const generation = ++deviceRefreshGeneration;
    const silent = Boolean(options && options.silent);
    const source = (options && options.source) || 'auto';
    state.isRefreshingDevices = true;
    state.deviceRefreshPromise = fetchDevicesForWorker(workerId, forceRefresh, source);

    try {
        const devices = await state.deviceRefreshPromise;
        // 丢弃非当前 Worker 的延迟响应。
        if (signal?.aborted || generation !== deviceRefreshGeneration || workspaceWorkerId() !== workerId) {
            return state.devices;
        }
        state.devices = devices;
        // 设备列表更新后，只清理选中集合里已消失的设备。
        // 已不可选（占用/状态异常）的设备保留在选中集合和列表展示中：
        // 复选框由渲染层按"可选才显示勾选"处理，设备恢复可选后勾选自动恢复。
        const currentIds = new Set(devices.map(d => typeof d === 'string' ? d : d.device_id).filter(Boolean));
        for (const id of Array.from(state.selectedDevices)) {
            if (!currentIds.has(id)) {
                state.selectedDevices.delete(id);
            }
        }
        for (const id of window.GmsWorkspace?.get?.().device_ids || []) {
            if (currentIds.has(id)) state.selectedDevices.add(id);
        }
        // 先用已有数据渲染设备，让 ADB 区立刻显示，不被分组加载阻塞
        renderDevices();
        // 首次加载时并行拉取分组定义（用于按"关注"筛选），到位后再重渲染一次
        if (!state.deviceGroupsLoaded) {
            state.deviceGroupsLoaded = true;
            loadDeviceGroups()
                .then(() => renderDevices())
                .catch((err) => debugLog('[Devices] loadDeviceGroups failed:', err));
        }

        // 烧写会话期间静默周期刷新行（[自动刷新]），避免插进等待门槛的
        // 迁移日志中间；手动刷新行保留。
        // 同标签页 F5 刷新前后同一 Worker 设备列表未变化时，不再重复打印 [自动刷新]。
        const burnQuiet = source !== 'manual'
            && typeof isFirmwareBurnSessionActive === 'function'
            && isFirmwareBurnSessionActive();
        if (!silent && !burnQuiet) {
            const serials = devices.map(d => d.device_id || d.serial || '未知').filter(s => s).join(' ');
            const workerKey = String(workerId || '__local__');
            const signature = `${devices.length}:${serials}`;
            let signatureMap = {};
            const rawSignatures = window.gmsReadPrivateStorage?.('gms_last_device_refresh_sig', true);
            if (rawSignatures) {
                try {
                    const parsed = JSON.parse(rawSignatures);
                    if (parsed && typeof parsed === 'object') signatureMap = parsed;
                } catch (_) {
                    signatureMap = {};
                }
            }
            const isManual = source === 'manual';
            if (isManual || signatureMap[workerKey] !== signature) {
                const sourceLabel = isManual ? '[手动刷新] ' : '[自动刷新] ';
                let deviceInfo = `${sourceLabel}已刷新设备列表，找到 ${devices.length} 台设备`;
                if (devices.length > 0 && serials) {
                    deviceInfo += ` (${serials})`;
                }
                addWorkerLog(workerId, deviceInfo, 'info');
                signatureMap[workerKey] = signature;
                window.gmsWritePrivateStorage?.('gms_last_device_refresh_sig', JSON.stringify(signatureMap), true);
            }
        }

        // 不在此处检查 USB/IP 状态，避免覆盖连接状态
        // （USB/IP 状态只在连接/断开操作时更新）。
        return devices;
    } catch (error) {
        if (signal?.aborted || generation !== deviceRefreshGeneration || workspaceWorkerId() !== workerId) {
            return state.devices;
        }
        if (silent) {
            debugLog('[Devices] Silent refresh failed:', error.message);
        } else {
            addWorkerLog(workerId, '加载设备列表失败: ' + error.message, 'error');
        }
        throw error;
    } finally {
        if (generation === deviceRefreshGeneration) {
            state.isRefreshingDevices = false;
            state.deviceRefreshPromise = null;
        }
    }
}

function startBurnDeviceProtocolRefresh(deviceIds, options = {}) {
    const targets = new Set(
        (deviceIds || []).map(deviceId => String(deviceId || '').trim()).filter(Boolean)
    );
    const workerId = workspaceWorkerId();
    if (!targets.size || !isLocalWorkspaceWorker(workerId)) {
        return () => {};
    }

    const requestedInterval = Number(options.intervalMs);
    const requestedTimeout = Number(options.timeoutMs);
    const refreshDevices = typeof options.refreshDevices === 'function'
        ? options.refreshDevices
        : signal => loadDevices(true, {silent: true, signal});
    const intervalMs = Number.isFinite(requestedInterval) && requestedInterval > 0
        ? Math.max(10, requestedInterval)
        : 1500;
    const timeoutMs = Number.isFinite(requestedTimeout) && requestedTimeout > 0
        ? Math.max(intervalMs, requestedTimeout)
        : 45000;
    const timeout = AbortSignal.timeout(timeoutMs);
    const pageSignal = window.GmsPageLifecycle?.signalFor(currentPage);
    const lifetime = pageSignal ? AbortSignal.any([pageSignal, timeout]) : timeout;
    const hasTargetFastbootDevice = devices => (devices || []).some(device => {
        const deviceId = typeof device === 'string'
            ? device
            : device.device_id || device.serial;
        const protocol = typeof device === 'string'
            ? ''
            : device.protocol || device.status || device.state;
        return targets.has(String(deviceId || ''))
            && String(protocol || '').toLowerCase() === 'fastboot';
    });
    const polling = window.gmsStartPolling(async signal => {
        if (workspaceWorkerId() !== workerId) {
            polling.stop();
            return;
        }
        try {
            const devices = await refreshDevices(signal);
            if (!signal.aborted && hasTargetFastbootDevice(devices)) {
                debugLog('[Burn] Fastboot device became visible; stopping transition refresh');
                polling.stop();
            }
        } catch (error) {
            if (!signal.aborted) debugLog('[Burn] Device transition refresh failed:', error.message);
        }
    }, {interval: intervalMs, signal: lifetime, immediate: true});
    return polling.stop;
}

// 测试套件管理
let testSuitesCache = [];
let _loadSuitesInFlight = null;
let testSuitesWorkerId = '';
let _testSuitesRequestGeneration = 0;

function awaitTestSuitesEntry(entry, signal) {
    entry.waiters += 1;
    let released = false;
    const release = (abortReason) => {
        if (released) return;
        released = true;
        entry.waiters = Math.max(0, entry.waiters - 1);
        if (abortReason !== undefined && entry.waiters === 0 && !entry.controller.signal.aborted) {
            entry.controller.abort(abortReason);
        }
    };
    if (!signal) {
        return entry.promise.finally(() => release());
    }
    if (signal.aborted) {
        const reason = signal.reason ?? new DOMException('The operation was aborted.', 'AbortError');
        release(reason);
        return Promise.reject(reason);
    }
    return new Promise((resolve, reject) => {
        const onAbort = () => {
            const reason = signal.reason ?? new DOMException('The operation was aborted.', 'AbortError');
            release(reason);
            reject(reason);
        };
        signal.addEventListener('abort', onAbort, { once: true });
        entry.promise.then(
            value => {
                signal.removeEventListener('abort', onAbort);
                release();
                resolve(value);
            },
            error => {
                signal.removeEventListener('abort', onAbort);
                release();
                reject(error);
            }
        );
    });
}

async function loadTestSuites(forceRefresh = false, {signal} = {}) {
    await (window.GmsWorkspace?.ready || Promise.resolve());
    signal?.throwIfAborted();
    const requestedWorker = workspaceWorkerId();
    // 同一 Worker 非强制刷新时复用在途请求（各调用方独立监听自身 signal，
    // 仅当全部等待方均取消或被新请求取代时才中止底层 HTTP 请求）；
    // 切换 Worker 或强制刷新时立即中止旧请求，避免慢远端 Worker 覆盖最新主机。
    if (!forceRefresh && _loadSuitesInFlight && _loadSuitesInFlight.workerId === requestedWorker) {
        return awaitTestSuitesEntry(_loadSuitesInFlight, signal);
    }

    if (!forceRefresh && testSuitesCache.length > 0 && testSuitesWorkerId === requestedWorker) {
        return testSuitesCache;
    }

    const generation = ++_testSuitesRequestGeneration;
    _loadSuitesInFlight?.controller.abort();
    const requestController = new AbortController();
    const requestSignal = requestController.signal;
    const isStale = () => requestSignal.aborted
        || generation !== _testSuitesRequestGeneration
        || workspaceWorkerId() !== requestedWorker;

    const entry = {
        workerId: requestedWorker,
        controller: requestController,
        waiters: 0,
        promise: null,
    };

    entry.promise = (async () => {
        try {
            let response;
            if (isLocalWorkspaceWorker(requestedWorker)) {
                const url = forceRefresh ? '/api/test/suites?force_refresh=1' : '/api/test/suites';
                response = await apiCall(url, 'GET', null, {signal: requestSignal});
            } else {
                // forceRefresh 时触发真正的 Worker 端套件扫描（refresh
                // 命令回写 Controller），随后读取回写后的清单——否则
                // "刚解压 suite" 点刷新仍看到旧缓存。
                if (forceRefresh) {
                    try {
                        // silentToast：refresh 失败由随后的 suites 读取
                        // 给出权威错误，后台回写失败不单独弹 toast。
                        await apiCall(
                            `/api/cluster/workers/${encodeURIComponent(requestedWorker)}/refresh?inventory=suites`,
                            'POST',
                            null,
                            {signal: requestSignal, silentToast: true});
                    } catch (refreshError) {
                        if (isApiRequestCancelled(refreshError, requestSignal) || isStale()) {
                            return testSuitesCache;
                        }
                        debugLog(`[loadTestSuites] worker refresh failed: ${refreshError.message}`);
                    }
                    if (isStale()) return testSuitesCache;
                }
                const payload = await window.GmsApi.requestJson(
                    `/api/cluster/suites?worker_id=${encodeURIComponent(requestedWorker)}`,
                    {cache: 'no-store', signal: requestSignal}
                );
                response = {
                    success: true,
                    count: (payload.suites || []).length,
                    suites: (payload.suites || []).filter(suite => suite.available).map(suite => ({
                        tools_path: suite.tools_path,
                        test_type: String(suite.test_type || '').toLowerCase(),
                        version: suite.version,
                        suite_key: suite.suite_key,
                        worker_id: requestedWorker
                    }))
                };
            }

            if (isStale()) return testSuitesCache;
            if (response.suites) {
                testSuitesCache = response.suites || [];
                testSuitesWorkerId = requestedWorker;
                renderTestSuitesDropdown();
                if (typeof renderTestSuiteBrowserList === 'function') {
                    renderTestSuiteBrowserList();
                }
                if (response.success === false) {
                    showToast(response.warning || response.error || '测试套件主机不可用', 'warning');
                    return testSuitesCache;
                }
                debugLog('[loadTestSuites] 已加载测试套件:', response.count, '个', response.cached ? '(缓存)' : '(实时)');
                return testSuitesCache;
            } else {
                showToast('加载测试套件失败', 'error');
            }
        } catch (error) {
            if (isApiRequestCancelled(error, requestSignal) || isStale()) {
                return testSuitesCache;
            }
            console.error('[loadTestSuites] 错误:', error);
            showToast('加载测试套件失败: ' + error.message, 'error');
        } finally {
            if (_loadSuitesInFlight === entry) {
                _loadSuitesInFlight = null;
            }
        }
        return testSuitesCache;
    })();

    _loadSuitesInFlight = entry;
    return awaitTestSuitesEntry(entry, signal);
}

async function refreshTestSuites() {
    const button = document.getElementById('refresh-suites-btn');
    if (button?.disabled) return;
    if (button) {
        setActionButtonBusy(button, true, '刷新中');
    }
    try {
        await loadTestSuites(true);
    } finally {
        if (button) {
            setActionButtonBusy(button, false);
        }
    }
}

function renderTestSuitesDropdown({persistSelection = false} = {}) {
    const selectElement = document.getElementById('test-suite');

    // Capture the user's current selection BEFORE clearing the DOM.
    // The old order (innerHTML='' → autoSelectTestSuite) left the select
    // empty when the guard ran, so currentTestSuiteStillValid('') was
    // always false and every refresh re-selected the newest version
    // (r1 → r2). Restore the selection after re-render when it is still
    // valid for the current test type.
    const previousSelection = selectElement?.value || '';

    renderGroupedSuiteOptions(selectElement, testSuitesCache, {includeEmpty: true});

    // 渲染完成后恢复原选择（仍存在且匹配当前测试类型时），
    // 否则按当前测试类型自动选择。
    const currentTestType = $('test-type')?.value;
    if (
        previousSelection &&
        typeof currentTestSuiteStillValid === 'function' &&
        currentTestSuiteStillValid(previousSelection, currentTestType) &&
        Array.from(selectElement.options).some(option => option.value === previousSelection)
    ) {
        selectElement.value = previousSelection;
        return;
    }
    if (currentTestType) {
        autoSelectTestSuite(currentTestType, {persist: persistSelection});
    }
}

