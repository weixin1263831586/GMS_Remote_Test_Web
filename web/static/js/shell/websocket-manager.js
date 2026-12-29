// WebSocket lifecycle and server event dispatch extracted from navigation.js.
// 会话失效（401/4401）或服务端不可达时按指数退避重连：固定 5 秒重试
// 会让未登录的后台标签页无限空转，持续消耗本机连接资源。
let wsReconnectAttempts = 0;
let wsIdentityPending = false;
let wsRecoveryWake = false;
let wsRecoveryPending = false;

// RKDevTool 将 "Download Image... (N%)" 当作普通 stdout 逐行发送。
// 这是高频进度事件，不应污染日志；复用上传区域的进度条以呈现烧写进度。
function routeFirmwareDownloadProgress(log) {
    const match = String(log || '').match(
        /^\s*(?:\[[^\]\r\n]{1,128}\]\s*)?Download\s+Image\s*\.{3}\s*\(\s*(\d{1,3}(?:\.\d+)?)\s*%\s*\)\s*$/i
    );
    if (!match) return false;
    const percentage = Number(match[1]);
    if (!Number.isFinite(percentage) || percentage < 0 || percentage > 100) return false;
    if (percentage >= (state.currentBurningProgress || 0)) {
        state.currentBurningProgress = percentage;
        updateProgressBar(percentage, '', '固件下载');
    }
    return true;
}

// USB/IP 重新枚举到 ADB 注册之间存在窗口：devices_changed 事件可能先于
// ADB 可见到达，单次立即刷新会拿到旧快照（表现为界面停留在空态/旧列表，
// 提示"点击刷新按钮获取设备列表"）。对"已连接"设备做有界退避补刷。
function scheduleConnectedDeviceCatchup(expectedSerials, delays) {
    const schedule = Array.isArray(delays) && delays.length
        ? delays
        : (delays === undefined ? [2000, 5000, 10000] : []);
    if (!expectedSerials || !expectedSerials.length || !schedule.length) return;
    window.GmsResources.document.timeout(async () => {
        try {
            await loadDevices(true, { silent: true });
        } catch (error) {
            debugLog('[WebSocket] deferred device catch-up refresh failed:', error);
            return;
        }
        const currentIds = new Set(
            (state.devices || [])
                .map(item => typeof item === 'string' ? item : (item.device_id || item.serial))
                .filter(Boolean)
        );
        const missing = expectedSerials.filter(serial => !currentIds.has(serial));
        if (missing.length) {
            scheduleConnectedDeviceCatchup(missing, schedule.slice(1));
        }
    }, schedule[0]);
}

function scheduleWebSocketReconnect() {
    if (!window.gmsSocketSessionActive() || state.websocketReconnectTimer || !window.GmsService.available()) return;
    const delay = Math.min(5000 * 2 ** Math.min(wsReconnectAttempts, 4), 60000);
    wsReconnectAttempts += 1;
    state.websocketReconnectTimer = window.gmsScheduleSocketReconnect(() => {
        state.websocketReconnectTimer = null;
        debugLog('[WebSocket] Attempting to reconnect...');
        initWebSocket();
    }, delay);
}

function initWebSocket() {
    if (!window.gmsSocketSessionActive() || wsIdentityPending || !window.GmsService.available()) return;
    if (state.websocket && (
        state.websocket.readyState === WebSocket.OPEN
        || state.websocket.readyState === WebSocket.CONNECTING
    )) {
        return;
    }
    if (state.websocketReconnectTimer) {
        window.gmsCancelSocketReconnect(state.websocketReconnectTimer);
        state.websocketReconnectTimer = null;
    }

    // 获取客户端ID（后台链路：401 不弹登录层，尊重用户手动关闭）
    wsIdentityPending = true;
    const recoveredByService = wsRecoveryWake;
    wsRecoveryWake = false;
    apiCall('/api/users/current', 'GET', null, {background: true, silentToast: true, timeoutMs: 10000}).then(data => {
        if (!window.gmsSocketSessionActive() || !window.GmsService.available()) return;
        const clientId = data.client_id || 'unknown';
        state.clientId = clientId;
        state.clientDisplayId = data.display_client_id || clientId;

        const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
        const wsUrl = `${protocol}//${window.location.host}/api/system/websocket/${encodeURIComponent(clientId)}`;

        debugLog(`[WebSocket] Connecting to: ${wsUrl}`);
        const websocket = window.gmsCreateSocket(wsUrl);
        state.websocket = websocket;
        window.GmsResources.document.socket(websocket);

        let established = false;
        websocket.onopen = () => {
            if (state.websocket !== websocket) {
                return;
            }
            established = true;
            wsReconnectAttempts = 0;
            debugLog('[WebSocket] Connected');
            updateConnectionStatus(true);
            // 显示可读的 username@ip，而非平台用户安全边界（裸 ID）。
            // 同标签页 F5 刷新前后仍连接到同一 displayId 时，不重复刷屏“WebSocket已连接”。
            const displayId = data.display_client_id || clientId;
            const prevDisplayId = window.gmsReadPrivateStorage?.('gms_ws_connected_display_id', true) || '';
            if (prevDisplayId !== displayId) {
                addLogEntry(`WebSocket已连接 (${displayId})`, 'success');
                window.gmsWritePrivateStorage?.('gms_ws_connected_display_id', displayId, true);
            }
            if (!recoveredByService) wakeTestStatusPolling();
        };

        websocket.onclose = event => {
            if (state.websocket !== websocket) {
                return;
            }
            debugLog('[WebSocket] Disconnected');
            state.websocket = null;
            updateConnectionStatus(false);
            if (!window.gmsSocketSessionActive || window.gmsSocketSessionActive()) {
                window.gmsRemovePrivateStorage?.('gms_ws_connected_display_id', true);
                addLogEntry('WebSocket连接已断开', 'warning');
            }
            if (window.gmsSocketCanReconnect(event.code)) {
                // Only an established Controller event socket is a reachability
                // hint; failed handshake attempts keep their normal backoff.
                if (established) window.GmsService.suspect();
                scheduleWebSocketReconnect();
            }
        };

        websocket.onerror = (error) => {
            if (state.websocket !== websocket) {
                return;
            }
            debugLog('[WebSocket] Error:', error);
        };

        websocket.onmessage = (event) => {
            if (state.websocket !== websocket) {
                return;
            }
            try {
                const data = JSON.parse(event.data);
                const messageType = data.type;

                switch (messageType) {
                    case 'log_update':
                        debugLog('[WebSocket] log_update:', data.log);
                        if (routeFirmwareDownloadProgress(data.log)) break;
                        addNormalizedLogEntry(data);
                        break;

                    case 'test_complete':
                        if (!isLocalWorkspaceWorker(workspaceWorkerId()) || state.clusterJobId) break;
                        state.testing = false;
                        state.currentBurningProgress = 0;
                        updateTestToggleButton(false);
                        addLogEntry('测试完成', 'success');
                        if (data.notification) {
                            handleRealtimeNotification(data.notification, { toast: false, browser: true, forceBrowser: true });
                        } else {
                            handleRealtimeNotification({
                                title: '测试完成',
                                message: '测试已完成',
                                level: 'success',
                                category: 'test'
                            }, { toast: false, browser: true, forceBrowser: true });
                        }
                        break;

                    case 'devices_updated':
                        if (typeof scheduleDevicesManagementRefresh === 'function') scheduleDevicesManagementRefresh();
                        if (!isLocalWorkspaceWorker(workspaceWorkerId())) break;
                        state.devices = data.devices;
                        renderDevices();
                        break;

                    case 'device_lock_update':
                        if (!isLocalWorkspaceWorker(workspaceWorkerId())) break;
                        // 快速更新设备锁定状态（不需要重新查询设备列表）
                        debugLog('[WebSocket] device_lock_update:', data);
                        if (data.devices && Array.isArray(data.devices)) {
                            let updated = false;
                            data.devices.forEach(update => {
                                const deviceId = update.device_id;
                                debugLog(`[Device Lock] Updating ${deviceId}: locked=${update.locked}, by=${update.locked_by}`);
                                // 更新锁定状态后，由 renderDevices 同步清理不可选目标。
                                const device = state.devices.find(d => {
                                    const id = typeof d === 'string' ? d : d.device_id;
                                    return id === deviceId;
                                });
                                if (device) {
                                    updated = true;
                                    if (typeof device === 'string') {
                                        const idx = state.devices.indexOf(device);
                                        state.devices[idx] = {
                                            device_id: device,
                                            locked: update.locked,
                                            locked_by: update.locked_by || '',
                                            locked_at: update.locked_at || ''
                                        };
                                        debugLog(`[Device Lock] Converted to object:`, state.devices[idx]);
                                    } else {
                                        device.locked = update.locked;
                                        device.locked_by = update.locked_by || '';
                                        device.locked_at = update.locked_at || '';
                                        debugLog(`[Device Lock] Updated device:`, device);
                                    }
                                } else {
                                    console.warn(`[Device Lock] Device ${deviceId} not found in state.devices`);
                                }
                            });

                            if (updated) {
                                debugLog('[Device Lock] Re-rendering devices...');
                                try {
                                    renderDevices();
                                    debugLog('[Device Lock] Render completed successfully');
                                } catch (error) {
                                    console.error('[Device Lock] Render failed:', error);
                                }
                            } else {
                                console.warn('[Device Lock] No devices were updated, skipping render');
                            }
                        }
                        break;

                    case 'devices_changed': {
                        if (typeof scheduleDevicesManagementRefresh === 'function') scheduleDevicesManagementRefresh();
                        const activeWorkerId = String(workspaceWorkerId() || '');
                        const eventWorkerId = String(data.worker_id || '');
                        const matchesWorkspaceWorker = eventWorkerId
                            ? (eventWorkerId === activeWorkerId
                               || (isLocalWorkspaceWorker(activeWorkerId) && isLocalWorkspaceWorker(eventWorkerId)))
                            : isLocalWorkspaceWorker(activeWorkerId);
                        if (!matchesWorkspaceWorker) break;
                        // USB 设备插拔或协议切换事件（覆盖本机与远端 Worker），自动刷新设备列表
                        debugLog('[WebSocket] devices_changed received:', data);
                        debugLog('[WebSocket] devices_changed:', data.devices);
                        if (data.notification) {
                            handleRealtimeNotification(data.notification, { toast: false });
                        }

                        const connected = data.connected || [];
                        const disconnected = data.disconnected || [];
                        const stateChanged = data.state_changed && typeof data.state_changed === 'object'
                            ? Object.entries(data.state_changed)
                            : [];

                        // 刷新设备列表（静默：避免再打印一条泛泛的"[自动刷新]"日志，
                        // 下方的"检测到 USB 设备变化"信息量更高，作为 USB 事件的唯一日志）
                        loadDevices(true, {silent: true}).then(() => {
                            let changeMessage = '检测到 USB 设备变化';
                            if (connected.length > 0) {
                                changeMessage += `，连接：${connected.join(' ')}`;
                            }
                            if (disconnected.length > 0) {
                                changeMessage += `，断开：${disconnected.join(' ')}`;
                            }
                            if (stateChanged.length > 0) {
                                const transitions = stateChanged.map(
                                    ([id, info]) => `${id}(${info.from || '?'}→${info.to || '?'})`
                                );
                                changeMessage += `，协议切换：${transitions.join(' ')}`;
                            }
                            // 烧写会话期间等待门槛的迁移日志已逐事件叙述同一
                            // 物理事件，这里不再重复打印；列表刷新与 toast 保留。
                            if (!(typeof isFirmwareBurnSessionActive === 'function'
                                  && isFirmwareBurnSessionActive())) {
                                addLogEntry(changeMessage, 'info');
                            }

                            let message = '设备列表已更新';
                            if (connected.length > 0) {
                                message += `，连接：${connected.join(' ')}`;
                            }
                            if (disconnected.length > 0) {
                                message += `，断开：${disconnected.join(' ')}`;
                            }
                            if (stateChanged.length > 0) {
                                message += `，状态切换：${stateChanged.map(([id, info]) => `${id}→${info.to || '?'}`).join(' ')}`;
                            }
                            // 含断开或协议切换的变化不是单纯连接成功状态
                            showToast(
                                message,
                                (disconnected.length > 0 || stateChanged.length > 0) ? 'info' : 'success'
                            );

                            // USB/IP 重枚举后 ADB 注册滞后：仅本机 Worker 做有界退避补刷
                            if (connected.length > 0 && isLocalWorkspaceWorker(activeWorkerId)) {
                                scheduleConnectedDeviceCatchup(connected.slice());
                            }

                            // USB/IP 设备重启时优先自动重连。
                            // 只有断开设备属于当前记录的 USB/IP 接入
                            // （设备列表带 is_usbip，或归属当前
                            // pendingUsbipDeviceHost 的接入选择）才触发
                            // 自动重连；本地物理直连设备烧写进入 Loader
                            // 时也会出现在 disconnected 里，但不属于
                            // USB/IP 重枚举。
                            const usbipSerials = new Set(
                                (state.devices || [])
                                    .filter(device => device && device.is_usbip)
                                    .map(device => String(device.serial || device.device_id || ''))
                            );
                            const activeUsbipSerials = new Set(
                                ((activeUsbipSelection || {}).device_serials || [])
                            );
                            const disconnectedUsbip = disconnected.filter(serial =>
                                usbipSerials.has(serial) || activeUsbipSerials.has(serial)
                            );
                            if (
                                isLocalWorkspaceWorker(activeWorkerId)
                                && data.source !== 'usbip_disconnect'
                                && state.usbipConnected
                                && disconnectedUsbip.length > 0
                                && Date.now() > usbipManualDisconnectUntil
                            ) {
                                scheduleUsbipReconnect('检测到 USB/IP 设备断开: ' + disconnectedUsbip.join(' '));
                            }
                        }).catch(err => {
                            console.error('Failed to refresh devices:', err);
                        });
                        break;
                    }

                    case 'notification':
                        handleRealtimeNotification(data.notification);
                        break;

                    case 'firmware_progress':
                        debugLog('[WebSocket] firmware_progress:', data.percentage);
                        if (data.percentage !== undefined) {
                            // 只在百分比大于等于当前值时才更新（避免跳动）
                            const currentProgress = state.currentBurningProgress || 0;
                            if (data.percentage >= currentProgress) {
                                state.currentBurningProgress = data.percentage;
                                updateProgressBar(data.percentage, '', '烧写固件');
                            }
                        }
                        break;

                    case 'firmware_burn_complete':
                        if (!isLocalWorkspaceWorker(workspaceWorkerId())) break;
                        // 固件/GSI 烧写完成且设备锁已释放：自动刷新 ADB 设备状态，
                        // 避免界面仍显示"锁定/Allocated"需手动点刷新。
                        debugLog('[WebSocket] firmware_burn_complete:', data);
                        loadDevices(true).catch(err => {
                            console.error('[WebSocket] refresh after firmware burn failed:', err);
                        });
                        break;

                    case 'file_upload_progress':
                        // 文件上传进度更新（通用，用于固件上传等）
                        updateUploadProgress(data.percentage, data.filename, data.uploaded_size, data.total_size);
                        break;

                    case 'vpn_status_update':
                        updateVpnStatus(data.connected);
                        break;

                    case 'ping':
                        if (state.websocket.readyState === WebSocket.OPEN) {
                            state.websocket.send(JSON.stringify({ type: 'pong' }));
                        }
                        break;

                    case 'heartbeat':
                        // 服务器端心跳包，不需要响应
                        break;

                    case 'pong':
                        // 心跳响应，不需要处理
                        break;

                    case 'event':
                        handleServerEvent(data.event, data.payload);
                        break;

                    default:
                        debugLog('[WebSocket] Unknown message type:', messageType, data);
                }
            } catch (error) {
                console.error('[WebSocket] Error parsing message:', error);
            }
        };
    }).catch(error => {
        if (error?.name === 'AbortError' || (error?.network && !window.GmsService.available())) return;
        console.error('[WebSocket] Failed to get client ID:', error);
        if (error?.status !== 401 && error?.status !== 403) scheduleWebSocketReconnect();
    }).finally(() => {
        wsIdentityPending = false;
        if (wsRecoveryPending) {
            wsRecoveryPending = false;
            if (window.GmsService.available()) initWebSocket();
        }
    });
}

let serviceOutageReported = false;
window.GmsService.subscribe(phase => {
    if (phase === 'unavailable' && !serviceOutageReported) {
        serviceOutageReported = true;
        addLogEntry('无法连接到服务端，正在等待自动恢复', 'warning');
    }
    if (phase === 'online') {
        serviceOutageReported = false;
        wsRecoveryWake = true;
        if (wsIdentityPending) wsRecoveryPending = true;
        else initWebSocket();
    } else if (state.websocketReconnectTimer) {
        window.gmsCancelSocketReconnect(state.websocketReconnectTimer);
        state.websocketReconnectTimer = null;
    }
}, window.GmsDocumentAbort.signal);

// ==================== Server Event Handler ====================
// Dispatches resource events pushed by the backend EventBus through WebSocket.
// Each handler refreshes the relevant UI state without a full polling cycle.

function handleServerEvent(eventType, payload) {
    debugLog('[EventBus] Received:', eventType, payload);
    switch (eventType) {
        case 'worker.updated':
            // Heartbeats from every Worker emit this event. Keep the full
            // Worker-list request scoped to the test page; the host-directory
            // helper only requests when this Worker is missing or its status
            // changed, so steady heartbeats stay request-free.
            if (currentPage === 'test' && typeof loadClusterWorkers === 'function') {
                loadClusterWorkers(true).catch(() => {});
            }
            if (
                window.GmsWorkspace?.get?.().scope_mode === 'cluster'
                && typeof window.refreshClusterHostDirectoryForWorker === 'function'
            ) {
                window.refreshClusterHostDirectoryForWorker(
                    payload?.worker_id,
                    payload?.status
                ).catch(() => {});
            }
            break;
        case 'worker.availability_changed': {
            if (typeof scheduleDevicesManagementRefresh === 'function') scheduleDevicesManagementRefresh();
            // Emitted only on real online/offline flips (not per heartbeat).
            // Surface it through the notification center, a toast and, when
            // the tab is hidden, a browser notification.
            const workerId = String(payload?.worker_id || '');
            if (!workerId) break;
            if (
                window.GmsWorkspace?.get?.().scope_mode === 'cluster'
                && typeof window.refreshClusterHostDirectoryForWorker === 'function'
            ) {
                window.refreshClusterHostDirectoryForWorker(
                    workerId,
                    payload?.status
                ).catch(() => {});
            }
            const name = String(payload?.name || '');
            const label = name && name !== workerId ? `${name}（${workerId}）` : workerId;
            if (payload?.status === 'offline') {
                handleRealtimeNotification({
                    title: '主机离线',
                    message: `${label} 心跳超时，已标记为离线`,
                    level: 'warning',
                    category: 'cluster',
                    data: { worker_id: workerId, status: 'offline' }
                });
            } else if (payload?.status === 'online') {
                handleRealtimeNotification({
                    title: '主机上线',
                    message: `${label} 已重新上线`,
                    level: 'success',
                    category: 'cluster',
                    data: { worker_id: workerId, status: 'online' }
                });
            }
            break;
        }
        case 'job.transition':
            // Wake the test status poller so it picks up the new job state
            // immediately rather than waiting for the next interval.
            if (payload && payload.job_id && state.clusterJobId === payload.job_id) {
                wakeTestStatusPolling();
            }
            // Refresh devices to reflect allocation changes.
            if (typeof loadDevices === 'function') {
                loadDevices(true, {silent: true}).catch(() => {});
            }
            break;
        case 'device_lock.changed':
            // The existing device_lock_update WS message already handles
            // per-device lock rendering; this is a supplementary trigger
            // for pages that don't show lock_update messages.
            break;
        default:
            debugLog('[EventBus] Unknown event type:', eventType);
    }
}
