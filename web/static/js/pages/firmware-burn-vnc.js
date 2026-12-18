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

        // The local API may report `success: false` with usable devices, so
        // per-device rows decide availability; responses without `results`
        // fall back to the top-level flag.
        const rows = (Array.isArray(result.results) ? result.results : [])
            .filter(row => row && row.device);
        const started = rows.filter(row => row.started).length;
        const already = rows.filter(row => !row.started && row.already_running).length;
        const failed = rows.length - started - already;
        const viewable = started + already;
        const follow = rows.length ? viewable > 0 : !!result.success;

        if (rows.length) {
            // Rows are authoritative; `message` repeats the same per-device
            // lines, so it is skipped here to keep each reason once.
            rows.forEach(row => {
                if (row.started) addLogEntry(`  ✅ ${row.device}: 投屏已就绪`, 'success');
                else if (row.already_running) addLogEntry(`  ✅ ${row.device}: 已在投屏中`, 'info');
                else addLogEntry(`  ❌ ${row.device}: ${row.error || '启动失败（无就绪日志）'}`, 'error');
            });
        } else {
            const message = String(result.message || '').trim();
            if (!message) {
                addLogEntry(
                    result.error || (result.success
                        ? `屏幕投屏已启动，共 ${devices.length} 个设备`
                        : '屏幕投屏启动失败'),
                    result.success ? 'success' : 'error',
                );
            }
            message.split('\n').filter(line => line.trim()).forEach(line => {
                addLogEntry(line, line.includes('✅') ? 'success'
                    : line.includes('❌') ? 'error'
                    : line.includes('ℹ️') ? 'info'
                    : result.success ? 'success' : 'error');
            });
            (result.errors || []).forEach(errorMsg => {
                addLogEntry(`  ❌ ${errorMsg}`, 'error');
            });
        }
        // A row set is authoritative for availability, so VNC 会话与说明仅对
        // 真正可查看的设备输出；全部失败时既没有桌面也不存在可查看会话。
        const viewableSerials = rows.filter(row => row.started || row.already_running)
            .map(row => row.device);
        (result.vnc_sessions || []).forEach(session => {
            if (!session?.device) return;
            if (rows.length && !viewableSerials.includes(session.device)) return;
            addLogEntry(`  设备 ${session.device}: ${session.message || '已启动'}`, 'info');
        });
        if (result.note && (!rows.length || viewableSerials.length)) {
            addLogEntry(`ℹ️ ${result.note}`, 'info');
        }

        // Mirrored devices stay usable on a partial failure, so desktop is
        // entered whenever one is mirrored and missed only on total failure.
        if (follow) {
            window.GmsResources.timeout(() => {
                if (shouldFollow()) switchPage('desktop');
            }, 500);
        }

        if (!follow) {
            showToast('屏幕投屏启动失败，请查看日志', 'error');
        } else if (failed) {
            showToast(`${viewable} 台可查看，${failed} 台投屏失败，请查看日志`, 'warning');
        } else if (started && already) {
            showToast(`已启动 ${started} 个设备，${already} 个设备已在投屏`, 'success');
        } else if (started) {
            showToast('屏幕投屏已启动', 'success');
        } else if (already) {
            showToast(`所有 ${already} 个设备已在投屏`, 'info');
        } else {
            showToast('屏幕投屏已启动', 'success');
        }
    } catch (error) {
        addLogEntry('显示屏幕失败: ' + error.message, 'error');
        showToast('显示屏幕失败: ' + error.message, 'error');
    }
}

