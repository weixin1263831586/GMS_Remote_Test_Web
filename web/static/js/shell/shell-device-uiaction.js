        // ==================== 智能 UI 操控（截图 + 布局元素 + 点按）====================
        let uiControlSerial = null;
        let uiControlElements = [];
        let uiControlRefreshId = 0;
        let uiControlLayoutState = 'idle';

        function resetUiControl() {
            uiControlSerial = null;
            uiControlElements = [];
            uiControlLayoutState = 'idle';
            uiControlRefreshId += 1;
        }

        function minimizeUiControl() {
            if (!uiControlSerial) return;
            ModalManager.minimize('ui-control-modal', uiControlSerial);
        }

        function restoreUiControl() {
            if (uiControlSerial) ModalManager.restore('ui-control-modal');
        }

        function clusterManagedDevice(fullSerial, workerId) {
            const rawSerial = String(fullSerial || '').startsWith(`${workerId}:`)
                ? String(fullSerial).slice(workerId.length + 1)
                : String(fullSerial || '');
            return allDevices.find(item =>
                item.cluster_readonly
                && item.worker_id === workerId
                && (item.serial_no === rawSerial
                    || item.device_id === `${workerId}:${rawSerial}`)
            );
        }

        async function openClusterDeviceShell(fullSerial, workerId) {
            if (requestedDevicesManagementScope() !== 'cluster') {
                showToast('当前为单机模式，请切换到集群模式后再打开远程 ADB Shell', 'warning');
                return;
            }
            const managed = clusterManagedDevice(fullSerial, workerId);
            if (!managed || managed.cluster_state !== 'available' || !managed.cluster_shell_available) {
                showToast('该远程设备或 Worker 当前不可用于 ADB Shell，请刷新设备列表', 'warning');
                return;
            }
            await openDeviceShell(fullSerial, workerId);
        }
        window.openClusterDeviceShell = openClusterDeviceShell;

        async function openClusterDeviceInfo(fullSerial, workerId) {
            if (!fullSerial || !workerId || isLocalWorkspaceWorker(workerId)) {
                showToast('远程设备信息需要有效的 Worker', 'error');
                return;
            }
            if (requestedDevicesManagementScope() !== 'cluster') {
                showToast('当前为单机模式，请切换到集群模式后再查看远程 Device Info', 'warning');
                return;
            }
            const managed = clusterManagedDevice(fullSerial, workerId);
            if (!managed) {
                showToast('远程设备已不在当前 Worker 清单中，请刷新设备列表', 'warning');
                return;
            }
            if (!managed.cluster_device_inspection) {
                showToast(`${workerId} 的 Worker Agent 版本过旧，请在主机集群页重新部署后再查看 Device Info`, 'warning');
                return;
            }
            if (managed.claimed) {
                showToast('设备正被测试或平台操作占用，请释放后再查看 Device Info', 'warning');
                return;
            }
            const rawSerial = String(fullSerial).startsWith(`${workerId}:`)
                ? String(fullSerial).slice(workerId.length + 1)
                : String(fullSerial);
            // Device Info 是独立的 inspection 上下文：只维护 dcfg* 状态，
            // 绝不修改 state.selectedDevices / 全局测试工作区（否则在
            // Worker A 测试页选中的设备会被 Worker B 的 Device Info 覆盖，
            // 随后 startTest 会提交跨 Worker 的 devices 组合）。
            await openDeviceConfigExplorer(`${workerId}:${rawSerial}`, workerId);
        }
        window.openClusterDeviceInfo = openClusterDeviceInfo;

        async function openClusterDeviceUiControl(serial, workerId) {
            if (!serial || !workerId || isLocalWorkspaceWorker(workerId)) {
                showToast('远程设备操控需要有效的 Worker 信息', 'error');
                return;
            }
            if (requestedDevicesManagementScope() !== 'cluster') {
                showToast('当前为单机模式，请切换到集群模式后再操控远程设备', 'warning');
                return;
            }
            const managed = clusterManagedDevice(serial, workerId);
            if (!managed || managed.cluster_state !== 'available') {
                showToast('远程设备当前不可操控，请刷新设备列表', 'warning');
                return;
            }
            if (!managed.cluster_device_inspection) {
                showToast(`${workerId} 的 Worker Agent 版本过旧，请在主机集群页重新部署后再使用 UI 操控`, 'warning');
                return;
            }
            const fullSerial = serial.startsWith(`${workerId}:`)
                ? serial
                : `${workerId}:${serial}`;
            // UI 操控以浮层展示，保持在设备管理页面：它只是 inspection 上下文，
            // 绝不修改全局 Test Workspace（worker_id / device_ids），
            // 也不触碰 state.selectedDevices——否则当前 Worker A 的测试上下文
            // 会被 Worker B 的 UI 操控静默切走。openUiControl 自己持有
            // uiControlSerial/uiControlRefreshId，按设备直连 API，无需全局状态。
            await openUiControl(fullSerial);
        }
        window.openClusterDeviceUiControl = openClusterDeviceUiControl;

        async function openUiControl(serialNo) {
            if (!serialNo || serialNo === '-') {
                showToast('设备序列号无效', 'error');
                return;
            }
            uiControlSerial = serialNo;
            uiControlElements = [];
            const serialEl = document.getElementById('ui-control-serial');
            if (serialEl) serialEl.textContent = `· ${serialNo}`;
            ModalManager.onClose('ui-control-modal', resetUiControl);
            ModalManager.open('ui-control-modal');
            if (ModalManager.isOpen('ui-control-modal')) await refreshUiControl();
        }

        function closeUiControl() {
            ModalManager.close('ui-control-modal');
        }

        // 已受理但结果未定（等待超时/页面切换取消）：带 acceptedCommandId
        // 抛出，调用方按"已受理待核对"提示，不算操作失败。
        function acceptedButUnverified(message, commandId, name = 'Error') {
            const error = name === 'AbortError'
                ? new DOMException(message, 'AbortError')
                : new Error(message);
            error.acceptedCommandId = commandId;
            return error;
        }

        // 远端 device action 统一等待：Controller 等待窗口超时返回
        // accepted + command_id 时继续轮询命令终态，避免把 accepted
        // 误当最终数据（截图/布局/包列表显示为空）。
        async function executeClusterCommandAndWait(payload, pollContext = null, options = {}) {
            const result = await apiCall('/api/cluster/devices/actions', 'POST', payload, options);
            if (!result || !result.accepted) return result;
            const commandId = result.command_id;
            const deadline = Date.now() + 200000;
            while (Date.now() < deadline) {
                if (pollContext && !pollContext()) {
                    throw acceptedButUnverified('操作已取消（页面已切换）', commandId);
                }
                await new Promise(resolve => window.GmsResources.timeout(resolve, 2000));
                if (options.signal?.aborted) {
                    // signal 抛出的是原始 abort reason；已拿到命令 ID 的取消
                    // 同样按"已受理待核对"标注，供调用方区分于真实失败。
                    throw acceptedButUnverified(
                        options.signal.reason?.message || '操作已取消', commandId, 'AbortError'
                    );
                }
                if (pollContext && !pollContext()) {
                    throw acceptedButUnverified('操作已取消（页面已切换）', commandId, 'AbortError');
                }
                let status;
                try {
                    status = await apiCall(
                        `/api/cluster/commands/${encodeURIComponent(commandId)}`, 'GET', null, options
                    );
                } catch (pollError) {
                    // 断网/取消属于"结果未知"：命令已受理，带 acceptedCommandId
                    // 抛出；5xx 等真实失败保持原始错误语义不变。
                    if (isApiRequestCancelled(pollError, options.signal) || pollError?.network === true) {
                        throw acceptedButUnverified(
                            pollError.message || '命令状态查询中断',
                            commandId,
                            isApiRequestCancelled(pollError, options.signal) ? 'AbortError' : 'Error'
                        );
                    }
                    throw pollError;
                }
                const command = status.command || {};
                if (command.status === 'completed') {
                    return command.result || {};
                }
                if (['failed', 'cancelled'].includes(command.status)) {
                    const error = new Error(command.error || '远端设备操作失败');
                    // 终态 failed/cancelled 仍可能携带 command.result 的逐设备
                    // 详情（bootloader 等操作要区分已生效/未确认退出）：挂在
                    // 错误上供调用方分类，message 语义不变。
                    error.command = command;
                    throw error;
                }
            }
            // 超时不是失败：命令已受理（accepted），结果待核对。
            throw acceptedButUnverified('远端设备操作超时', commandId);
        }

        async function refreshUiControl() {
            if (this?.matches?.('button[data-busy-size]')) {
                return withActionButtonBusy(this, '刷新中', () => refreshUiControl());
            }
            if (!uiControlSerial) return;
            const refreshId = ++uiControlRefreshId;
            const serial = uiControlSerial;
            const managedDevice = allDevices.find(item => item.device_id === serial || item.serial_no === serial);
            const workerId = managedDevice?.worker_id || (serial.includes(':') ? serial.split(':', 1)[0] : '');
            const isRemote = Boolean(workerId && !isLocalWorkspaceWorker(workerId));
            const statusEl = document.getElementById('ui-control-status');
            const imgEl = document.getElementById('ui-control-screenshot');
            const listEl = document.getElementById('ui-control-elements');
            uiControlLayoutState = 'loading';
            uiControlElements = [];
            const screenEmpty = document.getElementById('ui-control-screen-empty');
            if (screenEmpty) screenEmpty.textContent = '正在加载设备截图…';
            if (statusEl) statusEl.textContent = '正在截图并解析布局...';
            if (imgEl) imgEl.removeAttribute('src'); // Never show a stale screenshot from another device.
            if (listEl) listEl.innerHTML = '<div class="ui-control-empty">加载中...</div>';
            // 截图和布局独立结算：其中一项失败时，另一项仍正常展示。
            // accepted 异步结果统一由 executeClusterCommandAndWait 轮询。
            const pollAlive = () => refreshId === uiControlRefreshId && serial === uiControlSerial;
            const [shotResult, layoutResult] = await Promise.allSettled([
                isRemote
                    ? executeClusterCommandAndWait({worker_id: workerId, devices: [serial], action: 'screenshot'}, pollAlive)
                    : apiCall('/api/devices/ui/screenshot', 'POST', { serial }),
                isRemote
                    ? executeClusterCommandAndWait({worker_id: workerId, devices: [serial], action: 'layout'}, pollAlive)
                    : apiCall('/api/devices/ui/layout', 'POST', { serial }),
            ]);
            if (refreshId !== uiControlRefreshId || serial !== uiControlSerial) return;

            const errors = [];
            if (shotResult.status === 'fulfilled' && shotResult.value?.success && imgEl) {
                imgEl.src = shotResult.value.image;
            } else {
                if (screenEmpty) screenEmpty.textContent = '设备截图读取失败，请刷新重试。';
                errors.push(`截图失败：${shotResult.reason?.message || shotResult.value?.error || '未知错误'}`);
            }

            if (layoutResult.status === 'fulfilled' && layoutResult.value?.success) {
                const layoutRes = layoutResult.value;
                uiControlLayoutState = 'ready';
                uiControlElements = layoutRes.elements || [];
                const actionableCount = uiControlElements.filter(isUiControlActionable).length;
                const source = layoutRes.source === 'uiautomator2' ? 'UIAutomator2' : 'Android CLI';
                if (statusEl) statusEl.textContent = `已加载 ${uiControlElements.length} 个元素，${actionableCount} 个可操作 · ${source}`;
                renderUiControlElements();
            } else {
                uiControlLayoutState = 'failed';
                uiControlElements = [];
                errors.push(`布局失败：${layoutResult.reason?.message || layoutResult.value?.error || '未知错误'}`);
                renderUiControlElements();
            }
            if (errors.length && statusEl) statusEl.textContent = errors.join('；');
        }

        function isUiControlActionable(el) {
            const interactions = el.interactions || [];
            return Boolean(el.center && el.enabled !== false && interactions.some(value =>
                ['clickable', 'long_clickable', 'checkable', 'focusable', 'editable'].includes(value)
            ));
        }

        function renderUiControlElements(elements = uiControlElements) {
            const listEl = document.getElementById('ui-control-elements');
            if (!listEl) return;
            if (!Array.isArray(elements)) elements = uiControlElements;
            if (elements === uiControlElements && ['loading','failed'].includes(uiControlLayoutState)) {
                const empty = document.createElement('div');
                empty.className = 'ui-control-empty';
                empty.textContent = uiControlLayoutState === 'failed'
                    ? '设备 UI 布局读取失败，请刷新重试。'
                    : '正在读取设备 UI 布局…';
                listEl.replaceChildren(empty);
                return;
            }
            const query = (document.getElementById('ui-control-search')?.value || '').trim().toLowerCase();
            const actionableOnly = document.getElementById('ui-control-actionable-only')?.checked ?? true;
            elements = elements.filter(el => {
                if (actionableOnly && !isUiControlActionable(el)) return false;
                if (!query) return true;
                return [el.text, el.content_desc, el.resource_id, el.class_name]
                    .some(value => String(value || '').toLowerCase().includes(query));
            });
            if (!elements.length) {
                const empty = document.createElement('div');
                empty.className = 'ui-control-empty';
                empty.textContent = '没有符合条件的 UI 元素，可取消“仅可操作”或修改搜索词';
                listEl.replaceChildren(empty);
                return;
            }
            // All device-provided strings and coordinates are untrusted. Build
            // the DOM via textContent/dataset, never interpolated HTML attributes.
            const fragment = document.createDocumentFragment();
            const sorted = [...elements].sort((a, b) =>
                Number(!(a.interactions || []).includes('clickable')) -
                Number(!(b.interactions || []).includes('clickable')));
            sorted.forEach(el => {
                const row = document.createElement('div');
                row.className = 'ui-ctrl-el hover-soft';
                const center = Array.isArray(el.center) ? el.center : [];
                const hasPoint = center.length >= 2 && center[0] !== null && center[1] !== null
                    && center[0] !== '' && center[1] !== ''
                    && Number.isFinite(Number(center[0])) && Number.isFinite(Number(center[1]));
                const x = hasPoint ? Number(center[0]) : null;
                const y = hasPoint ? Number(center[1]) : null;
                const label = String(el.text || el.resource_id || '(无文本)').slice(0, 80);
                if (hasPoint) {
                    row.dataset.x = String(x);
                    row.dataset.y = String(y);
                    row.setAttribute('role', 'button');
                    row.setAttribute('tabindex', '0');
                    row.setAttribute('aria-label', '点按 UI 元素：' + label);
                    row.addEventListener('click', () => uiControlTap(x, y));
                    row.addEventListener('keydown', event => {
                        if (event.key === 'Enter' || event.key === ' ') {
                            event.preventDefault();
                            uiControlTap(x, y);
                        }
                    });
                } else {
                    row.classList.add('is-inert');
                }
                const line = document.createElement('div');
                line.className = 'ui-ctrl-el-main';
                const symbol = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
                symbol.setAttribute('class', 'ui-icon');
                symbol.setAttribute('aria-hidden', 'true');
                const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
                use.setAttribute('href', '/static/icons/ui.svg#'
                    + (isUiControlActionable(el) ? 'target' : 'layout'));
                symbol.append(use);
                const coordinates = document.createElement('span');
                coordinates.className = 'ui-ctrl-el-coordinates';
                coordinates.textContent = '[' + (hasPoint ? x + ',' + y : '-') + ']';
                line.append(symbol, document.createTextNode(label), coordinates);
                const meta = document.createElement('div');
                meta.className = 'ui-ctrl-el-meta';
                const type = String(el.class_name || '').split('.').pop();
                meta.textContent = type + (el.resource_id ? ' · ' + String(el.resource_id) : '');
                row.append(line, meta);
                fragment.append(row);
            });
            listEl.replaceChildren(fragment);
        }

        async function uiControlTap(x, y) {
            if (!uiControlSerial) return;
            const serial = uiControlSerial;
            const refreshId = uiControlRefreshId;
            const statusEl = document.getElementById('ui-control-status');
            if (statusEl) statusEl.textContent = `点按 (${x}, ${y}) 中...`;
            try {
                const managedDevice = allDevices.find(item => item.device_id === uiControlSerial || item.serial_no === uiControlSerial);
                const workerId = managedDevice?.worker_id || (uiControlSerial.includes(':') ? uiControlSerial.split(':', 1)[0] : '');
                const res = workerId && !isLocalWorkspaceWorker(workerId)
                    ? await apiCall('/api/cluster/devices/actions', 'POST', {worker_id: workerId, devices: [uiControlSerial], action: 'tap', x, y})
                    : await apiCall('/api/devices/ui/tap', 'POST', { serial: uiControlSerial, x, y });
                if (serial !== uiControlSerial || refreshId !== uiControlRefreshId) return;
                if (res && res.success) {
                    // 点按后等界面刷新，再重新截图+解析。
                    window.GmsResources.timeout(() => {
                        if (serial === uiControlSerial && refreshId === uiControlRefreshId) refreshUiControl();
                    }, 600);
                } else {
                    if (statusEl) statusEl.textContent = `点按失败: ${(res && (res.error || res.detail)) || '未知'}`;
                }
            } catch (err) {
                if (serial === uiControlSerial && refreshId === uiControlRefreshId && statusEl) statusEl.textContent = `点按失败: ${err.message || err}`;
            }
        }

