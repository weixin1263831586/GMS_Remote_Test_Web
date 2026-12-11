// One in-flight ensure per host, shared by the button and local screen casting.
const vncEnsureRequests = new Map();

async function initAndStartVnc() {
    const workerId = workspaceWorkerId();
    if (vncEnsureRequests.has(workerId)) return vncEnsureRequests.get(workerId);
    const button = document.getElementById('start-vnc-btn');
    const task = (async () => {
        if (button) setActionButtonBusy(button, true, '启动中');
        try {
            addWorkerLog(workerId, '正在检查并启动 VNC 服务...', 'info');
            const local = isLocalWorkspaceWorker(workerId);
            if (!local) {
                const host = await resolveClusterHost(workerId);
                addWorkerLog(workerId, `目标测试主机: ${workerId} (${host.address})`, 'info');
            }
            const result = local
                ? await apiCall('/api/desktop/vnc/start', 'POST', {worker_id: workerId})
                : await apiCall(`/api/cluster/workers/${encodeURIComponent(workerId)}/ensure-vnc`, 'POST');
            if (!result.success) {
                throw new Error(result.error || result.result?.error || 'VNC 服务未就绪');
            }
            addWorkerLog(workerId, result.message || result.result?.message || 'VNC 服务已就绪', 'success');
            return result;
        } catch (error) {
            addWorkerLog(workerId, '启动 VNC 失败: ' + error.message, 'error');
            throw error;
        } finally {
            vncEnsureRequests.delete(workerId);
            if (button && !vncEnsureRequests.size) setActionButtonBusy(button, false);
        }
    })();
    vncEnsureRequests.set(workerId, task);
    return task;
}

async function showDeviceScreen() {
    const devices = selectedTestDeviceIds();
    if (!devices.length) {
        showToast('请先选择设备', 'warning');
        return;
    }
    const workspaceWorker = workspaceWorkerId();
    const pageSignal = window.GmsPageLifecycle?.signalFor('test');
    const shouldFollow = () => !pageSignal?.aborted && document.getElementById('page-test')?.classList.contains('active')
        && workspaceWorkerId() === workspaceWorker;

    try {
        const workerId = selectedClusterWorker();
        if (workerId) {
            addWorkerLog(workerId, `正在 ${workerId} 启动设备投屏...`, 'info');
            const result = await executeClusterCommandAndWait({
                worker_id: workerId, devices, action: 'scrcpy_start'
            });
            const succeeded = result.summary?.success ?? 0;
            if (!succeeded) throw new Error('未确认任何设备投屏成功，请检查 VNC 服务及设备状态');
            addWorkerLog(workerId, `已在 ${workerId} 启动 ${succeeded} 个投屏窗口`, succeeded === devices.length ? 'success' : 'warning');
            if (shouldFollow()) {
                window.GmsWorkspace?.update({worker_id: workerId, origin_page: 'desktop'}, {source: 'device-screen'});
                switchPage('desktop');
            }
            return;
        }
        addLogEntry('正在检查 VNC 服务...', 'info');
        await initAndStartVnc();

        addLogEntry('正在启动屏幕投屏...', 'info');
        const result = await apiCall('/api/devices/scrcpy', 'POST', {
            devices
        });

        // Display result message
        if (result.success) {
            // Display the detailed message from backend
            if (result.message) {
                // Split multi-line message and log each part
                const lines = result.message.split('\n');
                lines.forEach(line => {
                    if (line.includes('✅')) {
                        addLogEntry(line, 'success');
                    } else if (line.includes('ℹ️')) {
                        addLogEntry(line, 'info');
                    } else if (line.includes('❌')) {
                        addLogEntry(line, 'error');
                    } else {
                        addLogEntry(line, 'success');
                    }
                });
            } else {
                addLogEntry(`屏幕投屏已启动，共 ${result.results?.length || 0} 个设备`, 'success');
            }

            // Display device info
            if (result.vnc_sessions && result.vnc_sessions.length > 0) {
                result.vnc_sessions.forEach(session => {
                    addLogEntry(`  设备 ${session.device}: ${session.message || '已启动'}`, 'info');
                });
            }

            // Show note if available
            if (result.note) {
                addLogEntry(`ℹ️ ${result.note}`, 'info');
            }

            setTimeout(() => {
                if (shouldFollow()) switchPage('desktop');
            }, 500);

            // Show appropriate toast message
            if (result.already_running && result.already_running.length > 0) {
                if (result.newly_started && result.newly_started.length > 0) {
                    showToast(`已启动 ${result.newly_started.length} 个设备，${result.already_running.length} 个设备已在投屏`, 'success');
                } else {
                    showToast(`所有 ${result.already_running.length} 个设备已在投屏`, 'info');
                }
            } else {
                showToast('屏幕投屏已启动', 'success');
            }
        } else {
            // Screen casting failed - show errors
            addLogEntry(result.message || '屏幕投屏启动失败', 'error');

            // Display detailed error for each device
            if (result.errors && result.errors.length > 0) {
                result.errors.forEach(errorMsg => {
                    addLogEntry(`  ❌ ${errorMsg}`, 'error');
                });
            }

            // Show results for each device. The backend reports per-device
            // `started` + `error`; this page never receives `success`/`running`
            // keys, so the reason must come from `error` (not from a ternary
            // that silently collapsed every failure into "进程未运行").
            if (result.results && result.results.length > 0) {
                result.results.forEach(r => {
                    if (r.started || r.already_running) {
                        addLogEntry(`  ✅ ${r.device}: 已启动`, 'success');
                        return;
                    }
                    addLogEntry(`  ❌ ${r.device}: ${r.error || '启动失败（无就绪日志）'}`, 'error');
                });
            }

            showToast('屏幕投屏启动失败，请查看日志', 'error');
        }
    } catch (error) {
        addLogEntry('显示屏幕失败: ' + error.message, 'error');
        showToast('显示屏幕失败: ' + error.message, 'error');
    }
}

