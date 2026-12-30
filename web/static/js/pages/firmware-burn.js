// ==================== VNC & Remote Control ====================
let firmwareBurnSubmitting = false;
// 烧写会话是否活跃：本地烧写请求从提交到返回（含烧写+AOA 恢复全程，
// finally 里复位）。等待窗口内 wait_for_boot 的迁移日志（「消失（重枚举
// 中）/adbd 半死/已就绪」）已逐事件叙述 USB 变化，WebSocket devices_changed
// 与周期自动刷新的重复日志行由各自出口据此静默；未加载烧写模块的页面
// 走 typeof 守卫恒为否，行为不变。
function isFirmwareBurnSessionActive() {
    return firmwareBurnSubmitting;
}
async function burnFirmware() {
    if (selectedBurnableDeviceIds().length === 0) {
        showToast('请先选择要烧写固件的设备', 'warning');
        return;
    }
    if (!validateLocalUsbDeviceSelection('烧写固件')) return;

    document.getElementById('firmware-erase-flash').checked = false;
    updateFirmwareEraseNotice();
    renderFirmwareTargetDevices();
    const loading = loadFirmwareAoaProfiles();
    ModalManager.open('firmware-modal');
    await loading;
}

// 弹框内回显烧写目标（serial + 型号），避免回到设备列表逐一核对。
function renderFirmwareTargetDevices(targetId = 'firmware-target-devices', devices = selectedBurnableDeviceIds()) {
    const target = document.getElementById(targetId);
    if (!target) return;
    target.replaceChildren();
    if (!devices.length) {
        target.textContent = '未选择';
        return;
    }
    devices.forEach(id => {
        const device = state.devices.find(d =>
            (typeof d === 'string' ? d : d.device_id || d.serial_no) === id);
        const model = device?.model || device?.properties?.model || '';
        const chip = document.createElement('span');
        chip.className = 'firmware-target-chip';
        chip.textContent = model ? `${id}（${model}）` : id;
        target.appendChild(chip);
    });
}

const burnAoaLoadRevisions = {firmware: 0, gsi: 0};

function updateFirmwareEraseNotice() {
    const enabled = document.getElementById('firmware-erase-flash').checked;
    const notice = document.getElementById('firmware-erase-notice');
    notice.classList.toggle('tech-danger-message', enabled);
    notice.classList.toggle('tech-notice', !enabled);
    notice.classList.toggle('tech-notice--warning', !enabled);
    notice.textContent = enabled
        ? '将擦除 Flash 全部存储数据，擦除成功后烧写固件；仅支持单台本地 USB 设备，请确认目标设备。'
        : '固件烧写可能清除数据，请确认目标设备。';
}

function toggleBurnAoa(kind) {
    const field = suffix => document.getElementById(`${kind}-aoa-${suffix}`);
    const enabled = field('enabled').checked;
    field('profile').disabled = !enabled;
    field('boot-wait').disabled = !enabled;
    field('options').classList.toggle('is-disabled', !enabled);
    const hint = field('hint');
    if (!enabled && hint.dataset.state === 'error') {
        delete hint.dataset.state;
        hint.removeAttribute('title');
        hint.textContent = '已关闭自动 AOA，本次仅烧写镜像。';
    }
}

function toggleFirmwareAoa() { toggleBurnAoa('firmware'); }
function toggleGsiAoa() { toggleBurnAoa('gsi'); }

async function loadBurnAoaProfiles(kind, stage, message) {
    const revision = ++burnAoaLoadRevisions[kind];
    const select = document.getElementById(`${kind}-aoa-profile`);
    const previous = select.value;
    const hint = document.getElementById(`${kind}-aoa-hint`);
    delete hint.dataset.state;
    hint.removeAttribute('title');
    select.replaceChildren(new Option('正在加载配置…', ''));
    hint.textContent = message;
    toggleBurnAoa(kind);
    try {
        const response = await apiCall('/api/devices/aoa/profiles?stage=' + encodeURIComponent(stage));
        if (revision !== burnAoaLoadRevisions[kind]) return;
        const profiles = response.profiles || [];
        select.replaceChildren(new Option(profiles.length ? '请选择已验证的 AOA 配置' : '暂无可用配置，请先在 AOA 工作台保存', ''));
        profiles.forEach(profile => select.add(new Option(`${profile.name}（${profile.commands.length} 条，ADB 等待 ${profile.wait_adb_seconds || 60}s）`, profile.id)));
        if (profiles.some(profile => profile.id === previous)) select.value = previous;
    } catch (error) {
        if (revision !== burnAoaLoadRevisions[kind]) return;
        select.replaceChildren(new Option('配置加载失败，请重新打开弹框重试', ''));
        hint.textContent = `AOA 配置加载失败：${error.message}`;
    }
    toggleBurnAoa(kind);
}

function loadFirmwareAoaProfiles() {
    return loadBurnAoaProfiles('firmware', 'firmware_wizard',
        '触摸配置须有实测标定及目标固件兼容声明；镜像不符时在烧写前停止，回放后验证 ADB。');
}

function loadGsiAoaProfiles() {
    return loadBurnAoaProfiles('gsi', 'gsi_launcher',
        '仅使用 GSI 场景配置；需要同设备可信基础固件回执、镜像兼容声明及支持恢复的 Worker。');
}

function closeFirmwareModal() {
    ModalManager.close('firmware-modal');
}

// 设备前端乐观锁定/解锁共用助手；后端锁由其 finally 释放，刷新同步。
function applyDevicesLockState(devices, locked) {
    devices.forEach(deviceId => {
        const idx = state.devices.findIndex(d =>
            (typeof d === 'string' ? d : d.device_id) === deviceId);
        if (idx === -1) return;
        const device = state.devices[idx];
        if (typeof device === 'string') {
            if (locked) {
                state.devices[idx] = { device_id: device, locked: true, locked_by: '当前用户', locked_at: new Date().toISOString() };
            }
        } else if (locked) {
            device.locked = true;
            device.locked_by = '当前用户';
            device.locked_at = new Date().toISOString();
        } else {
            delete device.locked; delete device.locked_by; delete device.locked_at;
        }
    });
    renderDevices();
}

function lockDevicesInUI(d) { applyDevicesLockState(d, true); }
function unlockDevicesInUI(d) { applyDevicesLockState(d, false); }

// Browse local file for firmware (uses native file picker)
function browseLocalFileForFirmware() {
    // 创建隐藏的文件输入框
    let fileInput = document.getElementById('firmware-file-input');
    if (!fileInput) {
        fileInput = document.createElement('input');
        fileInput.type = 'file';
        fileInput.id = 'firmware-file-input';
        fileInput.accept = '.img,.bin,.update';
        fileInput.style.display = 'none';
        document.body.appendChild(fileInput);
    }

    fileInput.onchange = (e) => {
        const file = e.target.files[0];
        if (file) {
            const target = document.getElementById('firmware-path');
            if (target) {
                target.value = file.name;  // 只显示文件名
                const savedName = window.gmsPrivateSessionStorage.getItem('firmwareUploadFileName');
                const savedSize = parseInt(window.gmsPrivateSessionStorage.getItem('firmwareUploadFileSize') || '0');
                const savedLastModified = parseInt(window.gmsPrivateSessionStorage.getItem('firmwareUploadLastModified') || '-1');
                const interrupted = window.gmsPrivateSessionStorage.getItem('firmwareUploadInterrupted') === 'true';
                if (interrupted && savedName === file.name && savedSize === file.size && savedLastModified === (file.lastModified || 0)) {
                    showToast(`已选择同名固件，将校验内容指纹后续传: ${file.name}`, 'info');
                    addLogEntry(`已选择同名固件，准备校验内容指纹: ${file.name}`, 'info');
                } else {
                    showToast(`已选择固件文件: ${file.name}`, 'info');
                }
            }
        }
    };
    fileInput.click();
}

async function browseRemoteFileForFirmware() {
    const fileInput = document.getElementById('firmware-file-input');
    if (fileInput) {
        fileInput.value = '';
    }

    await browseControllerFirmware();
}

function isClusterWorkerOnline(workerId) {
    const id = String(workerId || '').trim();
    if (!id) return false;
    const workers = window.clusterWorkersSnapshot?.workers
        || state.clusterStatus?.workers
        || [];
    const record = workers.find(w => w && w.id === id);
    if (!record) return false;
    return ['online', 'busy', 'draining'].includes(String(record.status || '').toLowerCase());
}

function hasUsbipSelectedDevice(devices) {
    return (devices || []).some(id => {
        const device = (state.devices || []).find(item => typeof item !== 'string'
            && (item.device_id === id || item.serial === id || item.serial_no === id));
        if (!device) return false;
        return device.is_usbip === true
            || device.properties?.is_usbip === true
            || device.transport === 'usbip'
            || device.source_type === 'usbip';
    });
}

// 统一手动固件 / GSI 烧写的 Worker 优先路由决策：
// 目标 Worker 在线、单设备、非 erase_flash、非 USB/IP 时优先走 Cluster Worker 命令通道；
// 否则回落传统 SSH 入口（保留高危 erase_flash、USB/IP 源端路由与多设备批量兼容）。
function resolvePreferredBurnWorker({
    devices = [],
    eraseFlash = false,
    aoaEnabled = false,
    requireSingleDevice = true,
} = {}) {
    const explicitWorker = selectedClusterWorker();
    if (explicitWorker) return explicitWorker;
    if (eraseFlash) return '';
    if (requireSingleDevice && devices.length !== 1) return '';
    if (hasUsbipSelectedDevice(devices)) return '';
    const candidate = (typeof workspaceWorkerId === 'function' ? workspaceWorkerId() : '')
        || (typeof workspaceLocalWorkerId === 'function' ? workspaceLocalWorkerId() : '');
    if (!candidate) return '';
    if (aoaEnabled) return candidate;
    return isClusterWorkerOnline(candidate) ? candidate : '';
}

async function waitForBurnClusterCommand(commandId, workerId, label = '烧写') {
    const stopEvents = streamCommandEvents(commandId, workerId);
    try {
        while (true) {
            await new Promise(resolve => window.GmsResources.timeout(resolve, 2000));
            const status = await apiCall(`/api/cluster/commands/${encodeURIComponent(commandId)}`);
            const command = status.command || {};
            if (command.status === 'completed') {
                return command;
            }
            if (['failed', 'cancelled'].includes(command.status)) {
                const msg = command.error || `${label}失败`;
                addWorkerLog(workerId, `${label}失败: ${msg}（Worker: ${workerId}，命令: ${commandId}）`, 'error');
                const failure = new Error(msg);
                failure.clusterCommandDispatched = true;
                throw failure;
            }
        }
    } finally {
        stopEvents();
    }
}

async function submitFirmwareBurn() {
    if (firmwareBurnSubmitting) return;
    const firmwarePath = document.getElementById('firmware-path').value.trim();
    if (!firmwarePath) {
        showToast('请选择固件文件', 'error');
        return;
    }

    const fileInput = document.getElementById('firmware-file-input');
    const selectedFirmwareFile = fileInput?.files?.[0] || null;

    const devices = selectedBurnableDeviceIds();
    if (!devices.length) {
        showToast('请重新选择要烧写的设备', 'warning');
        return;
    }
    const eraseFlash = document.getElementById('firmware-erase-flash').checked;
    const aoaEnabled = document.getElementById('firmware-aoa-enabled').checked;
    const aoaProfile = document.getElementById('firmware-aoa-profile').value;
    const bootWaitText = document.getElementById('firmware-aoa-boot-wait').value.trim();
    const bootWait = Number(bootWaitText);
    if (aoaEnabled && (devices.length < 1 || !aoaProfile || !bootWaitText || !Number.isInteger(bootWait) || bootWait < 0 || bootWait > 600)) {
        showToast('启用 AOA 时请至少选择一台设备、一个已验证的配置，并填写 0..600 秒的启动等待', 'warning');
        return;
    }
    const explicitClusterWorker = selectedClusterWorker();
    if (eraseFlash && (explicitClusterWorker || devices.length !== 1)) {
        showToast('擦除 Flash 仅支持单台本地 USB 设备，不支持远端 Worker', 'warning');
        return;
    }
    const workerId = resolvePreferredBurnWorker({devices, eraseFlash, aoaEnabled: false, requireSingleDevice: false});
    const isLocalWorker = Boolean(workerId)
        && typeof isLocalWorkspaceWorker === 'function'
        && isLocalWorkspaceWorker(workerId);
    if (workerId && (!selectedFirmwareFile && !isLocalWorker)) {
        showToast('远端 Worker 烧写须选择本机固件文件', 'warning'); return;
    }
    if (workerId && !isLocalWorker && !isClusterWorkerOnline(workerId)) {
        showToast(`远端 Worker ${workerId} 当前不在线，请等待重连后再烧写`, 'warning'); return;
    }
    const appendBurnOptions = (form) => {
        if (eraseFlash) form.append('erase_flash', 'true');
        if (aoaEnabled) {
            form.append('aoa_profile_id', aoaProfile);
            form.append('aoa_boot_wait_seconds', String(bootWait));
        }
    };
    // 声明在 try 外：catch 中也要能移除刷新拦截。
    const warnBeforeRefresh = (e) => {
        e.preventDefault();
        e.returnValue = '固件上传中，刷新会暂停浏览器上传；重新选择同一文件后可从已上传分片续传。确定要离开吗？';
        return e.returnValue;
    };
    const submitButton = document.querySelector('#firmware-modal [data-click="submitFirmwareBurn"]');
    firmwareBurnSubmitting = true;
    submitButton.disabled = true;
    let burnStarted = false;
    try {
        if (aoaEnabled) await checkFirmwareAoaBeforeUpload(workerId, devices, aoaProfile, bootWait);
        if (!ModalManager.isOpen('firmware-modal')) return;
        const granted = await window.GmsApi.requestElevation(eraseFlash ? '擦除设备 Flash 全部数据并烧写固件' : '烧写设备固件');
        if (!granted) return;
        if (!ModalManager.isOpen('firmware-modal')) return;
        if (workerId !== resolvePreferredBurnWorker({devices, eraseFlash, aoaEnabled: false, requireSingleDevice: false})
                || JSON.stringify(devices) !== JSON.stringify(selectedBurnableDeviceIds())
                || firmwarePath !== document.getElementById('firmware-path').value.trim()
                || selectedFirmwareFile !== (document.getElementById('firmware-file-input')?.files?.[0] || null)
                || eraseFlash !== document.getElementById('firmware-erase-flash').checked
                || aoaEnabled !== document.getElementById('firmware-aoa-enabled').checked
                || (aoaEnabled && (aoaProfile !== document.getElementById('firmware-aoa-profile').value
                    || bootWaitText !== document.getElementById('firmware-aoa-boot-wait').value.trim()))) {
            throw new Error('检查期间设备、固件或烧写选项已改变，请核对后重试');
        }
        burnStarted = true;
        closeFirmwareModal();
        showToast('正在烧写固件...', 'info');
        addLogEntry(`${eraseFlash ? '擦除 Flash 后烧写' : '开始烧写'}固件: ${firmwarePath}`, 'info');

        const cleanupUploadState = () => {
            if (selectedFirmwareFile) {
                window.removeEventListener('beforeunload', warnBeforeRefresh);
                clearFirmwareUploadState();
            }
        };

        let uploadedTransferId = '';
        if (selectedFirmwareFile) {
            const identity = await getReusableFirmwareUploadId(selectedFirmwareFile);
            const firmwareUploadId = identity.uploadId;
            const firmwareFingerprint = identity.fingerprint;
            const persistUploadState = (startedAt, progress, uploadedSize) => saveFirmwareUploadState(
                selectedFirmwareFile.name,
                selectedFirmwareFile.size,
                startedAt,
                progress,
                uploadedSize,
                selectedFirmwareFile.size,
                firmwareUploadId,
                selectedFirmwareFile.lastModified || 0,
                firmwareFingerprint
            );
            // 设置上传状态标记，防止刷新导致进度丢失
            persistUploadState(Date.now(), 0, 0);

            // 添加beforeunload事件监听，警告用户不要刷新
            window.GmsResources.listen(window, 'beforeunload', warnBeforeRefresh);

            const startedAt = parseInt(window.gmsPrivateSessionStorage.getItem('firmwareUploadStartTime') || Date.now());
            notifyOperationResult('固件上传已启动', '固件分片上传任务已开始', 'info', 'firmware-burn');
            if (workerId) {
                addWorkerLog(workerId, `固件上传任务已启动（${selectedFirmwareFile.name}，${formatBytes(selectedFirmwareFile.size)}），目标设备: ${devices.join(', ')}`, 'info');
            } else {
                addLogEntry(`固件上传任务已启动，设备: ${devices.join(', ')}`, 'success');
            }

            const transferSession = await window.uploadViaUnifiedTransfer(
                selectedFirmwareFile,
                {
                    fingerprint: firmwareFingerprint,
                    onResume: (session) => {
                        const uploadedSize = Number(session.uploaded_bytes || 0);
                        const progress = selectedFirmwareFile.size > 0
                            ? (uploadedSize / selectedFirmwareFile.size) * 100
                            : 0;
                        const resumeMsg = `检测到已上传分片，继续上传: ${progress.toFixed(1)}% (${formatBytes(uploadedSize)}/${formatBytes(selectedFirmwareFile.size)})`;
                        if (workerId) {
                            addWorkerLog(workerId, resumeMsg, 'info');
                        } else {
                            addLogEntry(resumeMsg, 'info');
                        }
                        showToast('检测到已上传分片，正在续传', 'info');
                    },
                    onProgress: (progress, uploadedSize) => {
                        persistUploadState(startedAt, progress, uploadedSize);
                        updateUploadProgress(progress, selectedFirmwareFile.name, uploadedSize, selectedFirmwareFile.size);
                    },
                    onReElevate: async () => {
                        if (workerId) {
                            addWorkerLog(workerId, '管理员提权已过期，固件上传已暂停', 'warning');
                        } else {
                            addLogEntry('管理员提权已过期，固件上传已暂停', 'warning');
                        }
                        return window.GmsApi.requestElevation('继续固件上传（管理员验证已过期）');
                    },
                }
            );
            cleanupUploadState();
            updateUploadProgress(
                100,
                selectedFirmwareFile.name,
                selectedFirmwareFile.size,
                selectedFirmwareFile.size
            );
            uploadedTransferId = transferSession.transfer_id;
            if (workerId) {
                addWorkerLog(workerId, '固件上传并校验完成，正在暂存并下发 Worker 烧写命令...', 'success');
            } else {
                addLogEntry('固件已完成校验暂存，正在启动烧写', 'success');
            }
        } else if (workerId) {
            addWorkerLog(workerId, `使用服务器固件路径，正在暂存并下发 Worker 烧写命令: ${firmwarePath}`, 'info');
        } else {
            addLogEntry(`使用服务器固件路径，跳过本机上传: ${firmwarePath}`, 'info');
        }

        if (workerId) {
            const workerLabel = isLocalWorker ? '本机 Worker 固件烧写' : '远端固件烧写';
            lockDevicesInUI(devices);
            const form = new FormData();
            form.append('worker_id', workerId);
            form.append('devices', devices.join(','));
            if (uploadedTransferId) {
                form.append('transfer_id', uploadedTransferId);
            } else {
                form.append('controller_source_path', firmwarePath);
            }
            appendBurnOptions(form);
            notifyOperationResult('固件烧写已启动', '固件已就绪，正在下发 Worker 烧写任务', 'info', 'firmware-burn');
            let staged = null;
            try {
                staged = await apiCall('/api/cluster/firmware/stage', 'POST', form);
            } catch (stageError) {
                const stageMsg = String(stageError?.message || '');
                const pathOutsideRoots = /outside allowed roots/i.test(stageMsg);
                const workerUnavailable = /worker is not online|operation requires a Worker agent/i.test(stageMsg);
                if (isLocalWorker && !aoaEnabled && (workerUnavailable || pathOutsideRoots)) {
                    const reason = pathOutsideRoots
                        ? '所选路径不在本机 Worker 允许目录内'
                        : '本机 Worker 暂不在线';
                    addWorkerLog(workerId, `${reason}，已自动回落本机烧写通道继续执行...`, 'warning');
                    addLogEntry(`${reason}，已自动回落本机烧写通道...`, 'warning');
                } else {
                    throw stageError;
                }
            }
            if (staged) {
                addWorkerLog(workerId, `固件已暂存，Worker 命令: ${staged.command_id}`, 'success');
                addWorkerLog(workerId, `${workerLabel}开始: ${devices.join(', ')}（Worker: ${workerId}）`, 'info');
                const command = await waitForBurnClusterCommand(staged.command_id, workerId, workerLabel);
                unlockDevicesInUI(devices);
                const doneDevices = Array.isArray(command.result?.devices) && command.result.devices.length
                    ? command.result.devices.join(', ')
                    : (command.result?.device || devices.join(', '));
                addWorkerLog(workerId, `${workerLabel}完成: ${doneDevices}`, 'success');
                showToast(aoaEnabled ? '固件烧写、AOA 回放及 ADB 验证完成' : `${workerLabel}完成`, 'success');
                await refreshDevicesAfterBurn(workerId);
                return;
            }
        }

        let uploadResult;
        if (selectedFirmwareFile) {
            lockDevicesInUI(devices);
            const burnForm = new FormData();
            burnForm.append('transfer_id', uploadedTransferId);
            appendBurnOptions(burnForm);
            notifyOperationResult('固件烧写已启动', '固件上传完成，烧写任务已开始', 'info', 'firmware-burn');
            uploadResult = await apiCall(
                `/api/burn/firmware?devices=${encodeURIComponent(devices.join(','))}`,
                'POST',
                burnForm
            );
        } else {
            const formData = new FormData();
            formData.append('firmware_path', firmwarePath);
            appendBurnOptions(formData);
            lockDevicesInUI(devices);
            // 使用XMLHttpRequest提交服务器路径烧写请求
            const xhr = window.gmsCreateXhr();
            const sending = window.gmsSendXhr(xhr, 'POST', `/api/burn/firmware?devices=${encodeURIComponent(devices.join(','))}`, formData);
            // 烧写请求发出时立即提示已启动。
            // 否则会被后端烧写完成的通知晚到，导致时序颠倒。
            notifyOperationResult('固件烧写已启动', '烧写任务已开始', 'info', 'firmware-burn');
            addLogEntry(`固件烧写任务已启动，设备: ${devices.join(', ')}`, 'success');
            await sending;
            let result;
            try {
                result = JSON.parse(xhr.responseText);
            } catch (e) {
                if (xhr.status === 200) throw new Error('Invalid response');
            }
            if (xhr.status !== 200) throw new Error(result?.error || result?.message || `HTTP ${xhr.status}`);
            uploadResult = result;
        }

        const result = uploadResult;
        if (!result.success) {
            // 后端对烧写失败已通过 WebSocket 推送通知；这里只写页面日志，
            // 不再回存通知中心，避免重复通知。200+success:false（服务器
            // 路径 XHR 分支）同样回滚前端乐观锁定。
            unlockDevicesInUI(devices);
            addLogEntry(`固件烧写失败: ${result.error}`, 'error');
        } else {
            // 本地烧写请求在烧写+AOA 恢复（含 ADB 验证）全部结束后才返回：
            // 返回即设备已回到可用状态，立即刷新设备列表并解除乐观锁定，
            // 无需等待周期性自动刷新。
            unlockDevicesInUI(devices);
            addLogEntry(aoaEnabled ? '固件烧写与 AOA 恢复完成，已刷新设备列表'
                                   : '固件烧写完成，已刷新设备列表', 'success');
            await refreshDevicesAfterBurn();
            // 恢复收尾（accessory→原生重枚举 + adb 会话结束）与 worker 心跳
            // 之间存在分钟级窗口：完成瞬间的库存快照可能仍是 accessory 窗口
            // 的 usb_only（徽标停在「USB-HID / AOA（待验证）」）。延迟补一次
            // 刷新兜住心跳尾巴；refreshDevicesAfterBurn 幂等，重复调用安全。
            window.GmsResources.timeout(() => { void refreshDevicesAfterBurn(); }, 6000);
        }
    } catch (error) {
        if (!burnStarted) {
            firmwareAoaPreflightFailed(error);
            return;
        }
        // 网络层异常（后端不可达等）后端无法自行通知，保留本地通知。
        // Worker 命令已创建的失败由 Controller 终态通知负责，不重复回存。
        if (!error.clusterCommandDispatched) {
            notifyOperationResult('固件烧写失败', error.message, 'error', 'firmware-burn');
        }
        addLogEntry(`固件烧写异常: ${error.message}`, 'error');
        // 上传失败后移除刷新拦截，避免 beforeunload 警告常驻并随重试叠加；
        // 续传状态（sessionStorage）保留，刷新后仍可校验指纹续传。
        if (selectedFirmwareFile) {
            window.removeEventListener('beforeunload', warnBeforeRefresh);
        }
        // 回滚前端乐观锁定；后端锁由其 finally 释放并经下方刷新同步。
        unlockDevicesInUI(devices);
        loadDevices(true).catch(refreshError => {
            console.error('[Firmware Burn] Failed to refresh devices after error:', refreshError);
        });
    } finally {
        firmwareBurnSubmitting = false;
        submitButton.disabled = false;
    }
}

// 烧写完成后的"刷新"不能复用 switchTestWorker()——那是完整的
// 用户切机生命周期（清设备/清 job/清套件缓存）。这里只做 scoped 设备
// 刷新：仅当用户还停留在发起烧写的 Worker 上时刷新设备清单，避免旧
// Promise 竞态重置用户已切到的另一台 Worker 的上下文。
async function refreshDevicesAfterBurn(originalWorkerId) {
    const target = originalWorkerId || workspaceWorkerId();
    if (workspaceWorkerId() !== target) {
        // 用户已切走：不碰当前上下文，后端终态通知会告知结果。
        addLogEntry(`烧写完成，但当前已切换到其他测试主机，跳过设备刷新（原主机: ${target}）`, 'info');
        return;
    }
    try {
        await loadDevices(true);
    } catch (error) {
        showToast(`刷新设备列表失败: ${error.message}`, 'warning');
    }
}

// 拉取 Worker 烧写命令的实时过程日志（command events），
// 输出到系统日志面板（带 worker scope）。后台低频轮询，命令终态后停止。
function streamCommandEvents(commandId, workerId) {
    let sequence = -1;
    let stopped = false;
    state.currentBurningProgress = 0;
    const poll = async () => {
        while (!stopped) {
            try {
                const response = await apiCall(
                    `/api/cluster/commands/${encodeURIComponent(commandId)}/events?after=${sequence}&limit=500`,
                    'GET', null, {background: true}
                );
                const events = response.events || [];
                if (events.length) {
                    sequence = Math.max(...events.map(event => Number(event.sequence)));
                    events.forEach(event => {
                        if (
                            typeof routeFirmwareDownloadProgress === 'function'
                            && routeFirmwareDownloadProgress(event.message)
                        ) {
                            return;
                        }
                        addLogEntry(
                            event.message, event.level === 'error' ? 'error' : 'info', true, 'system', workerId
                        );
                    });
                }
                const status = response.command?.status || '';
                if (['completed', 'failed', 'cancelled'].includes(status)) {
                    if (status === 'completed' && (state.currentBurningProgress || 0) > 0 && state.currentBurningProgress < 100) {
                        updateProgressBar(100, '', '固件下载');
                    } else if (status !== 'completed') {
                        state.currentBurningProgress = 0;
                    }
                    stopped = true;
                    return;
                }
            } catch (error) {
                // 轮询失败（网络/权限）不中断烧写主流程，静默重试。
            }
            await new Promise(resolve => window.GmsResources.timeout(resolve, 2000));
        }
    };
    poll();  // 后台执行，不 await：烧写状态轮询仍由主循环负责。
    return () => { stopped = true; };
}

// ==================== 烧写操作辅助函数 ====================
async function executeBurnOperation(endpoint, data, operationName, closeModalFunc) {
    const devices = endpoint === '/api/burn/gsi'
        ? selectedWorkspaceDeviceIds()
        : selectedTestDeviceIds();
    if (!devices.length) {
        showToast('请重新选择要操作的设备', 'warning');
        return;
    }
    let stopDeviceProtocolRefresh = () => {};
    try {
        if (closeModalFunc) {
            closeModalFunc();
        }

        addLogEntry(`正在${operationName}...`, 'info');
        showToast(`正在${operationName}...`, 'info');

        // 立即在UI上标记设备为锁定状态
        lockDevicesInUI(devices);

        if (endpoint === '/api/burn/gsi') {
            stopDeviceProtocolRefresh = startBurnDeviceProtocolRefresh(devices);
        }

        // 调用API
        const result = await apiCall(endpoint, 'POST', {
            ...data,
            devices: devices
        }, { elevationLabel: operationName });

        if (result.success) {
            // 显示详细结果
            addLogEntry(`${operationName}完成`, 'success');
            if (result.results && result.results.length > 0) {
                result.results.forEach(item => {
                    if (item.success) {
                        addLogEntry(`  设备 ${item.device}: 成功`, 'success');
                    } else {
                        addLogEntry(`  设备 ${item.device}: 失败 - ${item.error || item.output}`, 'error');
                    }
                });
            }
        } else {
            addLogEntry(`${operationName}失败: ${result.error || '未知错误'}`, 'error');
            notifyOperationResult(`${operationName}失败`, result.error || '未知错误', 'error', 'burn-operation', {
                operation: operationName,
                endpoint
            });
        }
    } catch (error) {
        if (error?.elevationDeclined) return;
        addLogEntry(`${operationName}失败: ${error.message}`, 'error');
        notifyOperationResult(`${operationName}失败`, error.message, 'error', 'burn-operation', {
            operation: operationName,
            endpoint
        });
    } finally {
        stopDeviceProtocolRefresh();
        try {
            await loadDevices(true);
            if (typeof currentPage !== 'undefined' && currentPage === 'devices' && typeof loadDevicesManagement === 'function') {
                await loadDevicesManagement();
            }
        } catch (refreshError) {
            console.warn('[Burn] Failed to refresh devices after operation:', refreshError);
        }
    }
}

