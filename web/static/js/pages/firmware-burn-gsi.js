let gsiBurnSubmitting = false;

function resolveGsiWorkerId(aoaEnabled = false) {
    if (typeof resolvePreferredBurnWorker === 'function') {
        return resolvePreferredBurnWorker({
            devices: resolveGsiDevices(),
            eraseFlash: false,
            aoaEnabled,
        });
    }
    const clusterWorker = selectedClusterWorker();
    if (clusterWorker) return clusterWorker;
    if (!aoaEnabled) return '';
    return workspaceWorkerId() || workspaceLocalWorkerId() || '';
}

function resolveGsiDevices() {
    return selectedClusterWorker() ? selectedTestDeviceIds() : selectedWorkspaceDeviceIds();
}

async function burnGsiImage() {
    if (gsiBurnSubmitting) {
        showToast('GSI 烧写或检查正在进行', 'warning');
        return;
    }
    if (selectedWorkspaceDeviceIds().length === 0) {
        showToast('请先选择要烧写GSI的设备', 'warning');
        return;
    }
    if (!validateLocalUsbDeviceSelection('烧写GSI')) return;

    // Set default script path
    const scriptInput = document.getElementById('gsi-script');
    if (scriptInput && !scriptInput.value) {
        scriptInput.value = `${getDefaultSuitesPath()}/run_GSI_Burn.sh`;
    }

    syncGsiBootMode(false);
    const worker = selectedClusterWorker();
    renderFirmwareTargetDevices('gsi-target-devices', worker ? selectedTestDeviceIds() : selectedWorkspaceDeviceIds());
    document.getElementById('gsi-aoa-enabled').checked = false;
    const loading = loadGsiAoaProfiles();
    ModalManager.open('gsi-modal');
    await loading;
}

function gsiBootImageLabel(gki = document.getElementById('gsi-gki').checked) {
    return gki ? 'Vendor Boot' : 'Boot';
}

function syncGsiBootMode(clearSelection = true) {
    const label = gsiBootImageLabel();
    document.getElementById('gsi-boot-label').textContent = `${label} 镜像:`;
    const image = document.getElementById('gsi-vendor');
    image.placeholder = `选择 ${label} 镜像（可选）`;
    if (clearSelection !== false) {
        // A file selected for another partition must be explicitly reselected.
        image.value = '';
        state.gsiVendorFile = null;
        const picker = document.getElementById('gsi-vendor-file-input');
        if (picker) picker.value = '';
    }
}

function closeGsiModal() {
    ModalManager.close('gsi-modal');
}

// Browse remote file for GSI script
async function browseLocalFileForGsiScript() {
    return openServerFileBrowser({mode: 'gsi-script', title: '选择GSI烧写脚本',
        targetInputId: 'gsi-script', path: getDefaultSuitesPath(), rememberScope: 'gsi-script'});
}
async function browseLocalFileForGsiSystem() {
    const workerId = selectedClusterWorker();
    if (workerId) return browseWorkerFileForGsiSystem(workerId);
    return openServerFileBrowser({mode: 'gsi-system', title: '选择System镜像',
        targetInputId: 'gsi-system', path: getDefaultSuitesPath(), rememberScope: 'gsi-system'});
}
async function browseWorkerFileForGsiSystem(workerId) {
    return openServerFileBrowser({mode: 'gsi-system-worker', title: '选择Worker主机上的System镜像',
        targetInputId: 'gsi-system', workerId, rememberScope: 'gsi-system'});
}

// 选择浏览器所在电脑上的 System 镜像文件（集群模式下经 Controller 分发）。
function pickLocalGsiSystemFile() {
    const input = document.createElement('input');
    input.type = 'file';
    input.accept = '.img';
    input.onchange = () => {
        state.gsiSystemFile = input.files?.[0] || null;
        if (state.gsiSystemFile) {
            document.getElementById('gsi-system').value = state.gsiSystemFile.name;
            state.gsiSystemWorkerSource = null;
            showToast(`已选择本机System镜像: ${state.gsiSystemFile.name}`, 'info');
        }
    };
    input.click();
}

// Browse local file for GSI vendor image
function browseLocalFileForGsiVendor() {
    let input = document.getElementById('gsi-vendor-file-input');
    if (!input) {
        input = document.createElement('input');
        input.type = 'file';
        input.id = 'gsi-vendor-file-input';
        input.accept = '.img';
        input.style.display = 'none';
        document.body.appendChild(input);
    }

    input.onchange = (e) => {
        const file = e.target.files[0];
        if (!file) return;
        state.gsiVendorFile = file;
        const target = document.getElementById('gsi-vendor');
        if (target) {
            target.value = file.name;
        }
        showToast(`已选择本机${gsiBootImageLabel()}镜像: ${file.name}`, 'info');
        addLogEntry(`已选择本机${gsiBootImageLabel()}镜像: ${file.name}`, 'info');
    };
    input.click();
}

// Browse remote file for GSI vendor image
async function browseRemoteFileForGsiVendor() {
    return openServerFileBrowser({mode: 'gsi-vendor', title: `选择${gsiBootImageLabel()}镜像`,
        targetInputId: 'gsi-vendor', path: getDefaultSuitesPath(), rememberScope: 'gsi-vendor'});
}

async function uploadGsiVendorBootToTestHost(file, imageLabel) {
    try {
        await apiCall('/api/terminal/open', 'GET', null, {
            elevationLabel: `上传 ${imageLabel} 镜像到测试主机`,
        });
    } catch (error) {
        if (error?.elevationDeclined) throw new Error('已取消管理员提权');
        throw error;
    }
    const targetDir = getDefaultSuitesPath();
    const formData = new FormData();
    formData.append('file', file);
    formData.append('path', targetDir);

    const uploadWorkerId = selectedClusterWorker() || workspaceWorkerId();
    addWorkerLog(uploadWorkerId, `正在上传${imageLabel}镜像到测试主机: ${file.name}`, 'info');
    const xhr = window.gmsCreateXhr();
    await window.gmsSendXhr(xhr, 'POST', '/api/terminal/push', formData, {
        onUploadProgress: (e) => {
            if (!e.lengthComputable) return;
            const percentage = (e.loaded / e.total) * 100;
            updateUploadProgress(percentage, file.name, e.loaded, e.total);
        },
    });
    let result = {};
    try {
        result = JSON.parse(xhr.responseText || '{}');
    } catch (_e) {
        throw new Error(`${imageLabel}上传响应解析失败`);
    }
    if (xhr.status === 200 && result.success) {
        updateUploadProgress(100, file.name, file.size, file.size);
        addWorkerLog(uploadWorkerId, `${imageLabel}镜像上传完成: ${result.remote_path}`, 'success');
        return result.remote_path;
    }
    throw new Error(result.error || `${imageLabel}上传失败: HTTP ${xhr.status}`);
}

// 轮询集群命令直至终结状态；completed 返回 result，failed/cancelled 抛错。
async function pollClusterCommand(commandId, label) {
    while (true) {
        await new Promise(resolve => window.GmsResources.timeout(resolve, 2000));
        const status = await apiCall(`/api/cluster/commands/${encodeURIComponent(commandId)}`);
        const command = status.command || {};
        if (command.status === 'completed') return command.result || {};
        if (['failed', 'cancelled'].includes(command.status)) {
            throw new Error(command.error || `${label || '集群命令'}执行失败`);
        }
    }
}

async function submitGsiBurn() {
    if (gsiBurnSubmitting) return;
    const scriptPath = document.getElementById('gsi-script').value.trim();
    const systemImg = document.getElementById('gsi-system').value.trim();
    let vendorImg = document.getElementById('gsi-vendor').value.trim();
    const gki = document.getElementById('gsi-gki').checked;
    const imageLabel = gsiBootImageLabel(gki);

    if (!scriptPath) {
        showToast('请选择GSI烧写脚本', 'error');
        return;
    }
    if (!systemImg && !vendorImg) {
        showToast(`请至少选择 System 镜像或 ${imageLabel} 镜像之一`, 'error');
        return;
    }

    const submitButton = document.querySelector('#gsi-modal [data-click="submitGsiBurn"]');
    gsiBurnSubmitting = true;
    if (submitButton) submitButton.disabled = true;
    let lockedWorker = '';
    let lockedDevices = [];
    try {
        const aoaEnabled = document.getElementById('gsi-aoa-enabled').checked;
        const aoaProfile = document.getElementById('gsi-aoa-profile').value;
        const aoaWait = Number(document.getElementById('gsi-aoa-boot-wait').value);
        const workerId = resolveGsiWorkerId(aoaEnabled);
        const devices = resolveGsiDevices();
        if (!devices.length) throw new Error('请重新选择要烧写GSI的设备');
        if (aoaEnabled && (!workerId || devices.length !== 1)) {
            throw new Error('GSI 自动 AOA 需要选择支持恢复的 Worker 及单台本地 USB 设备；传统 SSH 烧写暂不支持');
        }
        if (aoaEnabled && (!aoaProfile || !Number.isInteger(aoaWait) || aoaWait < 0 || aoaWait > 600)) {
            throw new Error('请选择 GSI AOA 配置并填写 0–600 秒启动等待');
        }
        const appendRecovery = form => {
            if (aoaEnabled) {
                form.append('aoa_profile_id', aoaProfile);
                form.append('aoa_boot_wait_seconds', String(aoaWait));
            }
        };
        if (workerId) {
            const initialSystemWorkerSource = state.gsiSystemWorkerSource || null;
            const selectedSystemFile = state.gsiSystemFile || null;
            const selectedVendorFile = state.gsiVendorFile || null;
            const localWorkerMode = typeof isLocalWorkspaceWorker === 'function'
                && isLocalWorkspaceWorker(workerId);
            const systemSource = initialSystemWorkerSource
                || (!selectedSystemFile && systemImg && localWorkerMode
                    ? {worker_id: workerId, path: systemImg}
                    : null);
            const vendorSourcePath = !selectedVendorFile && vendorImg && localWorkerMode
                ? vendorImg
                : '';
            if (aoaEnabled) {
                await checkFirmwareAoaBeforeUpload(workerId, devices, aoaProfile, aoaWait, 'gsi', gki);
            }
            if (!ModalManager.isOpen('gsi-modal')) return;
            const granted = await window.GmsApi.requestElevation('烧写GSI');
            if (!granted || !ModalManager.isOpen('gsi-modal')) return;
            if (workerId !== resolveGsiWorkerId(aoaEnabled)
                    || JSON.stringify(devices) !== JSON.stringify(resolveGsiDevices())
                    || systemImg !== document.getElementById('gsi-system').value.trim()
                    || vendorImg !== document.getElementById('gsi-vendor').value.trim()
                    || gki !== document.getElementById('gsi-gki').checked
                    || initialSystemWorkerSource !== (state.gsiSystemWorkerSource || null)
                    || selectedSystemFile !== (state.gsiSystemFile || null)
                    || selectedVendorFile !== (state.gsiVendorFile || null)
                    || aoaEnabled !== document.getElementById('gsi-aoa-enabled').checked
                    || (aoaEnabled && (aoaProfile !== document.getElementById('gsi-aoa-profile').value
                        || aoaWait !== Number(document.getElementById('gsi-aoa-boot-wait').value)))) {
                throw new Error('检查期间设备、镜像或烧写选项已改变，请核对后重试');
            }
            if (vendorImg && !selectedVendorFile && !vendorSourcePath) {
                throw new Error(`集群烧写暂不支持直接使用服务器上的 ${imageLabel} 路径，请选择本机镜像文件`);
            }
            if (selectedSystemFile && vendorSourcePath) {
                throw new Error(`本机上传 System 镜像时请同时选择本机 ${imageLabel} 镜像文件，或改用服务器上的 System 路径`);
            }
            if (!systemSource && !vendorSourcePath && !selectedSystemFile && !selectedVendorFile) {
                throw new Error(`远端 GSI 烧写必须选择 System 或 ${imageLabel} 镜像`);
            }
            if (devices.length !== 1) throw new Error('集群 GSI 烧写一次只允许一台设备');
            if (!localWorkerMode && typeof isClusterWorkerOnline === 'function' && !isClusterWorkerOnline(workerId)) {
                throw new Error(`远端 Worker ${workerId} 当前不在线，请等待重连后再烧写`);
            }
            lockDevicesInUI(devices);
            lockedWorker = workerId;
            lockedDevices = devices;
            if (!selectedSystemFile && (systemSource || vendorSourcePath)) {
                // System/Vendor 镜像来自 Worker/Controller 主机目录，无需浏览器上传。
                closeGsiModal();
                const sourceWorkerId = systemSource ? systemSource.worker_id : workerId;
                if (systemSource) {
                    addWorkerLog(workerId, `System 镜像来源: ${systemSource.worker_id}:${systemSource.path}`, 'info');
                }
                if (vendorSourcePath) {
                    addWorkerLog(workerId, `${imageLabel} 镜像来源: ${sourceWorkerId}:${vendorSourcePath}`, 'info');
                }
                const form = new FormData();
                form.append('worker_id', workerId);
                form.append('devices', devices.join(','));
                form.append('gki', String(gki));
                appendRecovery(form);
                form.append('source_worker_id', sourceWorkerId);
                if (systemSource) {
                    form.append('system_path', systemSource.path);
                }
                if (vendorSourcePath) {
                    form.append('vendor_path', vendorSourcePath);
                }
                if (selectedVendorFile) {
                    form.append('vendor_file', selectedVendorFile, selectedVendorFile.name);
                }
                const staged = await apiCall('/api/cluster/gsi/stage-from-source', 'POST', form);
                let flashCommandId = staged.command_id || '';
                if (Array.isArray(staged.pulls) && staged.pulls.length) {
                    const sourceWorkers = Array.from(
                        new Set(staged.pulls.map(item => item.worker_id))
                    ).join(', ');
                    addWorkerLog(workerId, `正在从 ${sourceWorkers} 传输镜像到测试主机...`, 'info');
                    for (const pull of staged.pulls) {
                        await pollClusterCommand(
                            pull.command_id,
                            `从 ${pull.worker_id} 传输 ${pull.kind} 镜像`
                        );
                    }
                    const finalizeForm = new FormData();
                    finalizeForm.append('worker_id', workerId);
                    finalizeForm.append('devices', devices.join(','));
                    finalizeForm.append('gki', String(gki));
                    appendRecovery(finalizeForm);
                    finalizeForm.append(
                        'transfer_ids',
                        staged.pulls.map(pull => pull.transfer_id).join(',')
                    );
                    if (selectedVendorFile) {
                        finalizeForm.append('vendor_file', selectedVendorFile, selectedVendorFile.name);
                    }
                    const finalized = await apiCall(
                        '/api/cluster/gsi/stage-from-transfer', 'POST', finalizeForm
                    );
                    flashCommandId = finalized.command_id;
                }
                state.gsiSystemFile = null;
                state.gsiVendorFile = null;
                state.gsiSystemWorkerSource = null;
                const gsiLabel = localWorkerMode ? '本机 Worker GSI 烧写' : '远端 GSI 烧写';
                addWorkerLog(workerId, `${gsiLabel}开始: ${devices.join(', ')}（Worker: ${workerId}，命令: ${flashCommandId}）`, 'info');
                await waitForBurnClusterCommand(flashCommandId, workerId, gsiLabel);
                unlockDevicesInUI(devices);
                addWorkerLog(workerId, `${gsiLabel}完成: ${devices.join(', ')}（Worker: ${workerId}）`, 'success');
                showToast(`${gsiLabel}完成`, 'success');
                await refreshDevicesAfterBurn(workerId);
                return;
            }
            const form = new FormData();
            form.append('worker_id', workerId);
            form.append('devices', devices.join(','));
            form.append('gki', String(gki));
            appendRecovery(form);
            if (selectedSystemFile) form.append('system_file', selectedSystemFile, selectedSystemFile.name);
            if (selectedVendorFile) form.append('vendor_file', selectedVendorFile, selectedVendorFile.name);
            closeGsiModal();
            const gsiLabel = localWorkerMode ? '本机 Worker GSI 烧写' : '远端 GSI 烧写';
            const staged = await apiCall('/api/cluster/gsi/stage', 'POST', form);
            addWorkerLog(workerId, `GSI 已暂存，Worker 命令: ${staged.command_id}`, 'success');
            addWorkerLog(workerId, `${gsiLabel}开始: ${devices.join(', ')}（Worker: ${workerId}）`, 'info');
            await waitForBurnClusterCommand(staged.command_id, workerId, gsiLabel);
            unlockDevicesInUI(devices);
            state.gsiSystemFile = null; state.gsiVendorFile = null; state.gsiSystemWorkerSource = null;
            addWorkerLog(workerId, `${gsiLabel}完成: ${devices.join(', ')}（Worker: ${workerId}）`, 'success');
            showToast(`${gsiLabel}完成`, 'success');
            await refreshDevicesAfterBurn(workerId);
            return;
        }
        if (state.gsiVendorFile) {
            vendorImg = await uploadGsiVendorBootToTestHost(state.gsiVendorFile, imageLabel);
            const vendorInput = document.getElementById('gsi-vendor');
            if (vendorInput) {
                vendorInput.value = vendorImg;
            }
            state.gsiVendorFile = null;
        }

        await executeBurnOperation('/api/burn/gsi', {
            system_img: systemImg,
            vendor_img: vendorImg,
            gki,
            script_path: scriptPath
        }, '烧写GSI', closeGsiModal);
    } catch (error) {
        showToast(error.message, 'error');
        addLogEntry(`GSI 烧写失败: ${error.message}`, 'error');
        // Controller 终态通知已覆盖 Worker 命令创建后的失败；
        // 仅命令创建前（staging/参数校验）失败时本地通知。
        if (!error.clusterCommandDispatched) {
            notifyOperationResult('远端 GSI 烧写失败', error.message, 'error', 'gsi-burn');
        }
        if (lockedWorker) {
            unlockDevicesInUI(lockedDevices);
            await refreshDevicesAfterBurn(lockedWorker);
        }
    } finally {
        gsiBurnSubmitting = false;
        if (submitButton) submitButton.disabled = false;
    }
}

