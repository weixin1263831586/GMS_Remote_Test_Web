        // ==================== 多主机工作区 ====================
        let hostWorkspaceClusterEnabled = false;
        let hostWorkspaceScopeModeInitialized = false;
        const hostWorkspace = {layout: 'single', panes: [], instances: new Map(), mountingPanes: new Map(), paneGenerations: new Map(), maximized: null, renderGeneration: 0, clusterState: null};

        function snapshotHostClusterState() {
            return {
                layout: hostWorkspace.layout,
                panes: hostWorkspace.panes.map(pane => ({...pane})),
                maximized: hostWorkspace.maximized,
            };
        }

        function useSingleHostWorkspaceState() {
            const preferred = workspaceHostForWorker(workspaceLocalWorkerId())
                || desktopHosts.find(host => host.id === 'default')
                || desktopHosts[0];
            hostWorkspace.layout = 'single';
            hostWorkspace.maximized = null;
            hostWorkspace.panes = [{type: 'desktop', hostId: preferred?.id || 'default'}];
        }

        function loadHostWorkspaceState() {
            try {
                const saved = window.GmsPageRefresh.tabs.readState('gms_host_workspace', {reset: {layout: 'single'}});
                if (HOST_WORKSPACE_COUNTS[saved.layout]) hostWorkspace.layout = saved.layout;
                if (Array.isArray(saved.panes)) hostWorkspace.panes = saved.panes.slice(0, 4);
            } catch (error) {
                console.warn('[Workspace] Invalid saved layout:', error);
            }
            normalizeHostWorkspacePanes();
            if (hostWorkspaceClusterEnabled) {
                const preferred = workspaceHostForWorker();
                if (preferred && hostWorkspace.layout === 'single' && hostWorkspace.panes.length) {
                    hostWorkspace.panes[0] = {type: 'desktop', hostId: preferred.id};
                }
            }
            hostWorkspace.clusterState = snapshotHostClusterState();
            if (!hostWorkspaceClusterEnabled) useSingleHostWorkspaceState();
        }

        function normalizeHostWorkspacePanes() {
            const count = HOST_WORKSPACE_COUNTS[hostWorkspace.layout] || 1;
            const fallbackHost = currentHost?.id || desktopHosts[0]?.id || 'default';
            while (hostWorkspace.panes.length < count) {
                const used = new Set(hostWorkspace.panes.filter(p => p.type !== 'empty').map(p => p.hostId));
                const nextHost = desktopHosts.find(host => !host.offline && !used.has(host.id));
                hostWorkspace.panes.push(nextHost ? {type: 'desktop', hostId: nextHost.id} : {type: 'empty', hostId: ''});
            }
            const assigned = new Set();
            hostWorkspace.panes = hostWorkspace.panes.slice(0, count).map(pane => {
                // Closing a pane must not immediately assign another available host.
                if (pane?.type === 'empty') {
                    return {type: 'empty', hostId: desktopHosts.some(host => host.id === pane.hostId) ? pane.hostId : ''};
                }
                let hostId = pane?.hostId;
                if (!desktopHosts.some(host => host.id === hostId) || assigned.has(hostId)) {
                    hostId = desktopHosts.find(host => !host.offline && !assigned.has(host.id))?.id || '';
                }
                if (hostId) assigned.add(hostId);
                return {type: hostId ? 'desktop' : 'empty', hostId};
            });
            if (hostWorkspace.maximized !== null && hostWorkspace.maximized >= count) {
                hostWorkspace.maximized = null;
            }
        }

        function saveHostWorkspaceState() {
            if (hostWorkspaceClusterEnabled) {
                hostWorkspace.clusterState = snapshotHostClusterState();
            }
            const stateToSave = hostWorkspace.clusterState || snapshotHostClusterState();
            window.GmsPageRefresh.tabs.writeState('gms_host_workspace', {
                layout: stateToSave.layout,
                panes: stateToSave.panes
            });
        }

        function ensureHostWorkspaceInitialized() {
            if (!window.hostWorkspaceInitialized) {
                loadHostWorkspaceState();
                window.hostWorkspaceInitialized = true;
            }
            renderHostWorkspace();
        }

        function disposeHostWorkspaceInstance(index, preserveRecovery = false) {
            const instance = hostWorkspace.instances.get(index);
            // Invalidate pending authorization/grant requests even if no frame exists yet.
            GmsHostWorkspace.invalidatePane(hostWorkspace, index, preserveRecovery);
            if (!instance) return;
            instance.disposed = true;
            instance.scope?.dispose();
            hostWorkspace.instances.delete(index);
        }

        function disposeAllHostWorkspaceInstances() {
            hostWorkspace.renderGeneration++;
            new Set([...hostWorkspace.instances.keys(), ...hostWorkspace.mountingPanes.keys(), ...hostWorkspace.paneGenerations.keys(), ...(hostWorkspace.recoveries?.keys() || [])]).forEach(index => disposeHostWorkspaceInstance(index));
            // A later render must not reuse a pane whose resources were explicitly reset.
            GmsHostWorkspace.resetMarkup('host-workspace-grid', hostWorkspace);
        }

        function hostWorkspaceHostOptions(selectedId, panes = [], paneIndex = -1) {
            const emptyOption = selectedId ? '' : '<option value="" selected>请选择主机</option>';
            return emptyOption + desktopHosts.map(host => {
                const assignedElsewhere = panes.some((pane, index) =>
                    index !== paneIndex && pane?.type !== 'empty' && pane?.hostId === host.id
                );
                const disabled = host.offline || assignedElsewhere ? ' disabled' : '';
                const selected = host.id === selectedId ? ' selected' : '';
                return `<option value="${escapeHtml(host.id)}"${selected}${disabled}>${escapeHtml(host.name)}</option>`;
            }).join('');
        }

        function refreshHostWorkspaceHostSelectors() {
            hostWorkspace.panes.forEach((pane, index) => {
                const select = document.querySelector(
                    `[data-workspace-pane="${index}"] select[aria-label="主机"]`
                );
                if (!select) return;
                select.innerHTML = hostWorkspaceHostOptions(
                    pane.hostId,
                    hostWorkspace.panes,
                    index
                );
                select.disabled = pane.type === 'empty';
                const name = select.parentElement.querySelector('.host-desktop-single-name');
                if (name) {
                    const host = desktopHosts.find(item => item.id === pane.hostId);
                    name.textContent = pane.type === 'empty' ? '桌面未打开' : host?.name || '请选择主机';
                    name.title = name.textContent;
                }
            });
        }

        // Presentational placeholders only. Desktop connections remain owned by
        // mountHostWorkspaceDesktop and are never recreated by a status update.
        function hostWorkspaceEmptyView(index, kind = 'connecting', message = '') {
            const variants = {
                connecting: {icon: 'refresh', title: '正在连接远程桌面', hint: '正在准备 noVNC 会话，请稍候…'},
                on_demand: {icon: 'monitor', title: '桌面尚未连接', hint: '此主机已就绪，可按需建立远程桌面连接。',
                    action: 'refreshHostWorkspacePane', button: '连接此桌面'},
                closed: {icon: 'monitor', title: '桌面尚未打开', hint: '该窗格已关闭，重新打开后可建立远程会话。',
                    action: 'reopenHostWorkspacePane', button: '重新打开桌面'},
                offline: {icon: 'warning', title: '主机不可用', hint: '当前主机离线或无法访问，请检查主机状态。'},
                authorization: {icon: 'lock', title: '需要管理员认证', hint: '完成管理员提权后才能打开该主机桌面。',
                    action: 'refreshHostWorkspacePane', button: '重新尝试连接'},
                error: {icon: 'warning', title: '远程桌面连接失败', hint: message || '请检查网络和主机连接状态。',
                    action: 'refreshHostWorkspacePane', button: '重新连接'},
            };
            const view = variants[kind] || variants.connecting;
            const icon = '<svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#link"></use></svg>';
            // Explicit action bindings remain discoverable by the UI contract
            // scanner and by the event delegation bridge.
            const action = view.action === 'refreshHostWorkspacePane'
                ? `<button class="btn-xs btn-primary host-desktop-connect-button host-pane-connect-button" data-busy-size="long" type="button" data-click="refreshHostWorkspacePane" data-a0="${index}">${icon}${view.button}</button>`
                : view.action === 'reopenHostWorkspacePane'
                    ? `<button class="btn-xs btn-primary host-desktop-connect-button host-pane-connect-button" data-busy-size="long" type="button" data-click="reopenHostWorkspacePane" data-a0="${index}">${icon}${view.button}</button>`
                    : '<span class="host-desktop-waiting" aria-hidden="true"></span>';
            return `<div class="host-workspace-empty host-pane-placeholder host-desktop-placeholder host-desktop-placeholder-${kind}${kind === 'connecting' ? ' host-pane-placeholder-busy' : ''}">
                <div class="host-desktop-placeholder-content host-pane-placeholder-content">
                    <span class="host-desktop-placeholder-icon host-pane-placeholder-icon" aria-hidden="true">${GmsUi.icon(view.icon)}</span>
                    <strong class="host-desktop-placeholder-title host-pane-placeholder-title">${view.title}</strong>
                    <span class="host-desktop-placeholder-hint host-pane-placeholder-hint">${escapeHtml(view.hint)}</span>
                    ${action}
                </div>
            </div>`;
        }

        function hostWorkspacePaneMarkup(pane, index) {
            const host = desktopHosts.find(item => item.id === pane.hostId);
            const hostName = pane.type === 'empty' ? '桌面未打开' : host?.name || '请选择主机';
            return `
                <section class="host-workspace-pane ui-workspace-panel${hostWorkspace.maximized === index ? ' maximized' : ''}" data-workspace-pane="${index}" aria-label="桌面 ${index + 1}">
                    <div class="host-workspace-pane-header ui-workspace-toolbar ui-workspace-divider">
                        <div class="host-desktop-identity host-pane-identity">
                            <span class="host-pane-label"><span class="host-desktop-screen-label host-pane-label-icon" aria-hidden="true">🖥️</span><span class="host-desktop-type-label">桌面</span></span>
                            <span class="host-desktop-single-name host-pane-single-name" title="${escapeHtml(hostName)}">${escapeHtml(hostName)}</span>
                            <select class="host-desktop-select host-pane-select ui-control ui-control--dense" data-multi-host-control aria-label="主机" data-change="changeHostWorkspacePaneHost" data-a0="${index}" data-r1="value"${pane.type === 'empty' ? ' disabled' : ''}>
                                ${hostWorkspaceHostOptions(pane.hostId, hostWorkspace.panes, index)}
                            </select>
                        </div>
                        <span class="host-workspace-pane-status host-desktop-status host-pane-status" id="host-workspace-status-${index}" role="status" aria-live="polite" title="桌面连接状态">准备中</span>
                        <div class="host-desktop-pane-actions host-pane-actions">
                            <button class="btn-xs host-desktop-icon-button host-pane-icon-button ui-icon-button ui-icon-button--dense" type="button" data-click="syncHostWorkspaceClipboardPush" data-a0="${index}" title="将本地剪贴板同步到桌面（支持中文 UTF-8）" aria-label="粘贴到桌面 ${index + 1}"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#upload"></use></svg></button>
                            <button class="btn-xs host-desktop-icon-button host-pane-icon-button ui-icon-button ui-icon-button--dense" type="button" data-click="syncHostWorkspaceClipboardPull" data-a0="${index}" title="从桌面剪贴板复制到本地（支持中文 UTF-8）" aria-label="复制桌面剪贴板 ${index + 1}"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#copy"></use></svg></button>
                            <button class="btn-xs host-workspace-refresh-btn host-desktop-icon-button host-pane-icon-button ui-icon-button ui-icon-button--dense" type="button" data-click="refreshHostWorkspacePane" data-a0="${index}" title="重新连接桌面" aria-label="重新连接桌面 ${index + 1}">${GmsUi.icon('refresh')}</button>
                            <button data-multi-host-control class="btn-xs host-desktop-icon-button host-pane-icon-button ui-icon-button ui-icon-button--dense" type="button" data-click="maximizeHostWorkspacePane" data-a0="${index}" title="${hostWorkspace.maximized === index ? '恢复多屏布局' : '聚焦当前桌面'}" aria-label="${hostWorkspace.maximized === index ? '恢复多屏布局' : '聚焦桌面 ' + (index + 1)}"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#layout"></use></svg></button>
                            <button data-multi-host-control class="btn-xs host-desktop-icon-button host-desktop-close host-pane-close host-pane-icon-button ui-icon-button ui-icon-button--dense" type="button" data-click="closeHostWorkspacePane" data-a0="${index}" title="关闭此桌面窗格" aria-label="关闭桌面 ${index + 1}"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#close"></use></svg></button>
                        </div>
                    </div>
                    <div class="host-workspace-pane-body" id="host-workspace-body-${index}">
                        ${hostWorkspaceEmptyView(index, pane.type === 'empty' ? 'closed' : 'connecting')}
                    </div>
                </section>`;
        }

        function renderHostWorkspace() {
            normalizeHostWorkspacePanes();
            GmsHostWorkspace.reconcile({
                page: 'desktop', gridId: 'host-workspace-grid', tabsId: 'host-layout-tabs',
                paneAttribute: 'data-workspace-pane', state: hostWorkspace, focusLabel: '桌面',
                keyFor(pane) {
                    const host = desktopHosts.find(item => item.id === pane.hostId);
                    return JSON.stringify([pane.type, pane.hostId, host?.worker_id || '']);
                },
                markup: hostWorkspacePaneMarkup, dispose: disposeHostWorkspaceInstance,
                refreshSelectors: refreshHostWorkspaceHostSelectors, save: saveHostWorkspaceState,
                syncPane({pane, index, section}) {
                    const status = section.querySelector('.host-workspace-pane-status');
                    if (currentPage === 'desktop' && !hostWorkspace.instances.has(index) && !hostWorkspace.mountingPanes.has(index)
                            && status.textContent === '准备中') mountHostWorkspacePane(index, pane);
                },
                afterRender: syncHostWorkspaceVisibility,
            });
        }

        function setHostWorkspaceStatus(index, text, connected = false) {
            GmsHostWorkspace.setStatus('host-workspace-status-', index, text, connected);
        }

        async function mountHostWorkspacePane(index, pane, generation = hostWorkspace.renderGeneration, paneGeneration = hostWorkspace.paneGenerations.get(index) || 0, recovery = null) {
            const body = document.getElementById(`host-workspace-body-${index}`);
            if (!body) return;
            if (paneGeneration !== (hostWorkspace.paneGenerations.get(index) || 0)) return;
            const host = desktopHosts.find(item => item.id === pane.hostId);
            if (pane.type === 'empty') {
                body.innerHTML = hostWorkspaceEmptyView(index, 'closed');
                setHostWorkspaceStatus(index, '未打开');
                return;
            }
            if (!host || (host.offline && !recovery)) {
                if (recovery && !host) { GmsHostWorkspace.cancelRecovery(hostWorkspace, index); }
                body.innerHTML = hostWorkspaceEmptyView(index, 'offline');
                setHostWorkspaceStatus(index, '离线');
                return;
            }
            await mountHostWorkspaceDesktop(index, host, body, generation, pane.hostId, paneGeneration, recovery);
        }

        function hostWorkspaceMountIsCurrent(index, body, generation, expectedHostId, paneGeneration) {
            return Boolean(
                body?.isConnected
                && document.getElementById(`host-workspace-body-${index}`) === body
                && generation === hostWorkspace.renderGeneration
                && paneGeneration === (hostWorkspace.paneGenerations.get(index) || 0)
                && hostWorkspace.panes[index]?.hostId === expectedHostId
            );
        }

        function hostWorkspaceActiveDesktopCount() {
            return hostWorkspace.panes.filter(pane => pane?.type === 'desktop' && pane.hostId).length;
        }

        function postHostWorkspaceFrameVisibility(index, visible) {
            const instance = hostWorkspace.instances.get(index);
            if (!instance || instance.disposed || !instance.frame?.contentWindow) return;
            try {
                instance.frame.contentWindow.postMessage(
                    {type: 'gms-novnc-visibility', visible: Boolean(visible)},
                    window.location.origin
                );
            } catch (_) {
                // Ignore cross-origin or detached iframe transitions.
            }
        }

        function syncHostWorkspaceVisibility() {
            GmsHostWorkspace.syncRecovery();
            const pageVisible = currentPage === 'desktop' && !document.hidden;
            hostWorkspace.instances.forEach((_instance, index) => {
                const paneVisible = pageVisible
                    && (hostWorkspace.maximized === null || hostWorkspace.maximized === index);
                postHostWorkspaceFrameVisibility(index, paneVisible);
            });
        }
        window.GmsResources.listen(document, 'visibilitychange', syncHostWorkspaceVisibility);

        async function resolveWorkspaceVncUrl(host, elevationRetried = false, requestOptions = {}) {
            const workerId = host.worker_id || (host.id === 'default' ? workspaceLocalWorkerId() : '');
            if (!workerId) {
                throw new Error('该主机不在服务端授权目录中');
            }
            const multiPane = hostWorkspaceActiveDesktopCount() > 1;
            const accessOptions = {...(multiPane ? {quality: 4, compression: 1} : {compression: 1}), requestOptions};
            if (isLocalWorkspaceWorker(workerId)) {
                try {
                    // Grant issuance only validates the authorized Worker and
                    // session; it does not depend on VNC runtime state. Run it
                    // alongside the status request to remove one round trip
                    // from the common already-running path.
                    const [status, url] = await Promise.all([
                        apiCall('/api/desktop/vnc/status', 'GET', null, requestOptions),
                        requestNovncAccess(workerId, accessOptions),
                    ]);
                    if (!status.running) {
                        await apiCall('/api/desktop/vnc/start', 'POST', {worker_id: workerId}, requestOptions);
                    }
                    return url;
                } catch (error) {
                    debugLog('[Desktop] Local VNC status/start failed:', error);
                    if (error?.status === 403 && !elevationRetried && !requestOptions.background) {
                        const granted = await ensureTerminalElevation(true, '打开主机桌面', '主机桌面');
                        if (granted) return resolveWorkspaceVncUrl(host, true, requestOptions);
                    }
                    if (!requestOptions.background && (error?.status === 401 || /Authentication required/i.test(error?.message || ''))) {
                        showAuthGate(false);
                    }
                    throw error;
                }
            }
            return requestNovncAccess(workerId, accessOptions);
        }

        function blockDesktopRecovery(index, status) {
            const body = document.getElementById(`host-workspace-body-${index}`);
            if (body && hostWorkspace.instances.has(index)) {
                disposeHostWorkspaceInstance(index);
                body.innerHTML = hostWorkspaceEmptyView(index, status === 403 ? 'authorization' : 'error');
            }
            setHostWorkspaceStatus(index, status === 401 ? '登录状态已失效' : status === 403 ? '等待管理员认证' : '连接失败');
        }

        function recoverDesktopPane(index) {
            setHostWorkspaceStatus(index, '等待服务恢复…');
            GmsHostWorkspace.recover(hostWorkspace, index, 'desktop',
                recovery => refreshHostWorkspacePane(index, recovery),
                status => blockDesktopRecovery(index, status));
        }

        async function mountHostWorkspaceDesktop(index, host, body, generation, expectedHostId, paneGeneration, recovery = null) {
            if (hostWorkspace.mountingPanes.has(index)) return;
            const mountScope = window.GmsResources.scope('desktop-mount:' + index);
            const mountToken = {scope: mountScope};
            hostWorkspace.mountingPanes.set(index, mountToken);
            const signal = recovery?.signal ? AbortSignal.any([mountScope.signal, recovery.signal]) : mountScope.signal;
            const current = () => !signal.aborted && hostWorkspaceMountIsCurrent(index, body, generation, expectedHostId, paneGeneration);
            setHostWorkspaceStatus(index, '正在连接桌面…');
            try {
                const granted = recovery ? true : await ensureTerminalElevation(false, '打开主机桌面', '主机桌面');
                if (!current()) return;
                if (!granted) {
                    body.innerHTML = hostWorkspaceEmptyView(index, 'authorization');
                    setHostWorkspaceStatus(index, '等待管理员认证');
                    return;
                }
                const url = await resolveWorkspaceVncUrl(host, false, {signal, background: Boolean(recovery), silentToast: Boolean(recovery), timeoutMs: 30000});
                if (!current()) return;
                const frame = document.createElement('iframe');
                frame.allowFullscreen = true;
                frame.allow = 'clipboard-read; clipboard-write';
                const instanceScope = window.GmsResources.scope('desktop-pane:' + index);
                const paneWorkerId = host.worker_id || (host.id === 'default' ? workspaceLocalWorkerId() : '');
                const instance = {
                    type: 'desktop', hostId: expectedHostId, workerId: paneWorkerId,
                    frame, scope: instanceScope, disposed: false, connected: false,
                    lastClipboardText: null, pendingLocalCopyText: null, clipboardPullInFlight: false,
                };
                const active = () => hostWorkspace.instances.get(index) === instance && !instance.disposed
                    && hostWorkspaceMountIsCurrent(index, body, generation, expectedHostId, paneGeneration);
                const deliverRemoteClipboardToLocal = text => {
                    if (!text) return;
                    if (document.activeElement === instance.frame && document.hasFocus()) {
                        try {
                            instance.frame.contentWindow?.postMessage({type: 'gms-novnc-clipboard-write-local', text}, window.location.origin);
                            instance.pendingLocalCopyText = null;
                            return;
                        } catch (_) {}
                    }
                    if (document.hasFocus() && typeof copyTextToClipboard === 'function') {
                        instance.pendingLocalCopyText = null;
                        copyTextToClipboard(text).catch(() => { instance.pendingLocalCopyText = text; });
                        return;
                    }
                    instance.pendingLocalCopyText = text;
                };
                const pullHostClipboard = (forcePull = false, includePrimary = false, syncTerminalPrimary = false) => {
                    if (!active() || !instance.connected || instance.clipboardPullInFlight) return;
                    instance.clipboardPullInFlight = true;
                    const params = new URLSearchParams();
                    if (instance.workerId) params.set('worker_id', instance.workerId);
                    if (includePrimary) params.set('include_primary', '1');
                    if (syncTerminalPrimary) params.set('sync_terminal_primary', '1');
                    const q = params.toString() ? `?${params.toString()}` : '';
                    apiCall(`/api/desktop/clipboard${q}`, 'GET', null, {background: true, silentToast: true}).then(res => {
                        if (!active() || !res?.success) return;
                        const clipText = typeof res.text === 'string' ? res.text : '';
                        const primaryText = typeof res.primary === 'string' ? res.primary : '';
                        let chosen = '';
                        if (clipText && clipText !== instance.lastClipboardText) {
                            chosen = clipText;
                        } else if (includePrimary && primaryText && primaryText !== instance.lastClipboardText) {
                            chosen = primaryText;
                        } else if (forcePull && clipText) {
                            chosen = clipText;
                        } else if (forcePull && includePrimary && primaryText) {
                            chosen = primaryText;
                        }
                        if (!chosen) return;
                        instance.lastClipboardText = chosen;
                        deliverRemoteClipboardToLocal(chosen);
                    }).catch(() => {}).finally(() => {
                        instance.clipboardPullInFlight = false;
                    });
                };
                instanceScope.interval(() => {
                    if (!active() || !instance.connected || currentPage !== 'desktop' || document.hidden) return;
                    if (document.activeElement !== instance.frame || !document.hasFocus()) return;
                    pullHostClipboard(false);
                }, 2500);
                instanceScope.listen(window, 'focus', () => {
                    if (!active() || !instance.connected) return;
                    if (instance.pendingLocalCopyText && typeof copyTextToClipboard === 'function') {
                        const text = instance.pendingLocalCopyText;
                        instance.pendingLocalCopyText = null;
                        copyTextToClipboard(text).catch(() => {});
                    }
                });
                const cancelWatchdog = instanceScope.timeout(() => {
                    if (active() && !instance.connected) recoverDesktopPane(index);
                }, 30000);
                instanceScope.listen(window, 'message', event => {
                    if (!active() || event.origin !== window.location.origin || event.source !== frame.contentWindow
                            || !event.data?.type) return;
                    if (event.data.type === 'gms-novnc-state') {
                        if (event.data.state === 'connected') {
                            cancelWatchdog();
                            instance.connected = true;
                            GmsHostWorkspace.cancelRecovery(hostWorkspace, index);
                            setHostWorkspaceStatus(index, '桌面已连接', true);
                        } else if (event.data.state === 'disconnected') {
                            cancelWatchdog();
                            instance.connected = false;
                            if (event.data.manual) {
                                GmsHostWorkspace.cancelRecovery(hostWorkspace, index);
                                setHostWorkspaceStatus(index, '已断开');
                            } else {
                                recoverDesktopPane(index);
                            }
                        }
                        return;
                    }
                    if (event.data.type === 'gms-novnc-clipboard-push' && typeof event.data.text === 'string' && event.data.text) {
                        const reqId = event.data.reqId || '';
                        const ack = () => {
                            if (!reqId || !active()) return;
                            try { instance.frame?.contentWindow?.postMessage({type: 'gms-novnc-clipboard-push-ack', reqId}, window.location.origin); } catch (_) {}
                        };
                        if (event.data.text === instance.lastClipboardText && !event.data.force) {
                            ack();
                            return;
                        }
                        instance.lastClipboardText = event.data.text;
                        apiCall('/api/desktop/clipboard', 'POST', {worker_id: instance.workerId, text: event.data.text}, {background: true, silentToast: true})
                            .catch(() => {})
                            .finally(ack);
                    } else if (event.data.type === 'gms-novnc-clipboard-remote' && typeof event.data.text === 'string' && event.data.text) {
                        instance.lastClipboardText = event.data.text;
                        if (document.activeElement !== instance.frame) {
                            deliverRemoteClipboardToLocal(event.data.text);
                        }
                    } else if (event.data.type === 'gms-novnc-clipboard-pull') {
                        pullHostClipboard(
                            Boolean(event.data.force),
                            Boolean(event.data.includePrimary),
                            Boolean(event.data.syncTerminalPrimary)
                        );
                    }
                });
                frame.onload = () => {
                    if (active()) syncHostWorkspaceVisibility();
                };
                instanceScope.iframe(frame);
                instanceScope.onDispose(() => {
                    frame.onload = null;
                    try { frame.contentWindow?.__gmsDisposeNovnc?.(); }
                    catch (_) { /* Frame removal closes the transport. */ }
                });
                hostWorkspace.instances.set(index, instance);
                frame.src = url;
                body.replaceChildren(frame);
            } catch (error) {
                if (!current()) return;
                if (GmsHostWorkspace.retryable(error)) {
                    recoverDesktopPane(index);
                } else {
                    GmsHostWorkspace.cancelRecovery(hostWorkspace, index);
                    if (!recovery && (error?.status === 401 || /Authentication required/i.test(error?.message || ''))) showAuthGate(false);
                    body.innerHTML = hostWorkspaceEmptyView(index, error?.status === 403 ? 'authorization' : 'error', error.message);
                    blockDesktopRecovery(index, error?.status);
                }
            } finally {
                if (hostWorkspace.mountingPanes.get(index) === mountToken) hostWorkspace.mountingPanes.delete(index);
                mountScope.dispose();
            }
        }

        function setHostWorkspaceLayout(layout) {
            if (!HOST_WORKSPACE_COUNTS[layout]) return;
            if (!hostWorkspaceClusterEnabled && layout !== 'single') return;
            if (layout !== hostWorkspace.layout) hostWorkspace.maximized = null;
            hostWorkspace.layout = layout;
            renderHostWorkspace();
        }
        function changeHostWorkspacePaneHost(index, hostId) {
            const pane = hostWorkspace.panes[index];
            const host = desktopHosts.find(item => item.id === hostId);
            const select = document.querySelector(`[data-workspace-pane="${index}"] select[aria-label="主机"]`);
            if (!pane || !host || host.offline) {
                if (select && pane) select.value = pane.hostId;
                return;
            }
            if (hostWorkspace.panes.some((item, paneIndex) => paneIndex !== index && item.type !== 'empty' && item.hostId === hostId)) {
                if (select) select.value = pane.hostId;
                showToast('该主机已在其他桌面窗格中显示', 'warning');
                return;
            }
            if (pane.hostId === hostId) return;
            pane.hostId = hostId;
            pane.type = 'desktop';
            if (hostWorkspace.layout === 'single') {
                currentHost = host;
                updateWorkspaceForHost(host, 'desktop');
            }
            renderHostWorkspace();
        }
        async function refreshHostWorkspacePane(index, recovery = null) {
            const pane = hostWorkspace.panes[index];
            const body = document.getElementById(`host-workspace-body-${index}`);
            if (!pane || !body) return;
            disposeHostWorkspaceInstance(index, Boolean(recovery?.signal));
            const paneGeneration = hostWorkspace.paneGenerations.get(index);
            body.innerHTML = hostWorkspaceEmptyView(index, 'connecting');
            setHostWorkspaceStatus(index, '正在连接桌面…');
            await mountHostWorkspacePane(index, pane, hostWorkspace.renderGeneration, paneGeneration, recovery);
        }
        async function syncHostWorkspaceClipboardPush(index) {
            const instance = hostWorkspace.instances.get(index);
            if (!instance || instance.disposed) { showToast('桌面尚未连接', 'warning'); return; }
            let text = '';
            try {
                if (window.isSecureContext && navigator.clipboard?.readText) {
                    text = await navigator.clipboard.readText();
                } else {
                    const manual = window.prompt('当前环境无法自动读取浏览器剪贴板，请粘贴要发送到桌面的文本：', '');
                    if (manual === null) return;
                    text = manual;
                }
            } catch (_) {
                const manual = window.prompt('浏览器拒绝自动读取剪贴板，请在此粘贴要发送到桌面的文本：', '');
                if (manual === null) return;
                text = manual;
            }
            if (!text) { showToast('本地剪贴板为空', 'info'); return; }
            try {
                instance.frame?.contentWindow?.postMessage({type: 'gms-novnc-clipboard-set', text}, window.location.origin);
            } catch (_) {}
            try {
                const res = await apiCall('/api/desktop/clipboard', 'POST', {worker_id: instance.workerId, text}, {silentToast: true});
                instance.lastClipboardText = text;
                if (res?.success) {
                    showToast(`已同步 ${text.length} 字符到桌面剪贴板，可直接粘贴`, 'success');
                } else {
                    showToast(res?.error || '已通过 noVNC 发送（主机未安装 xclip/xsel）', 'warning');
                }
            } catch (error) {
                showToast(error?.message || '同步到桌面剪贴板失败', 'error');
            }
        }
        async function syncHostWorkspaceClipboardPull(index) {
            const instance = hostWorkspace.instances.get(index);
            if (!instance || instance.disposed) { showToast('桌面尚未连接', 'warning'); return; }
            const params = new URLSearchParams({include_primary: '1'});
            if (instance.workerId) params.set('worker_id', instance.workerId);
            const q = `?${params.toString()}`;
            try {
                const res = await apiCall(`/api/desktop/clipboard${q}`, 'GET', null, {silentToast: true});
                if (!res?.success) { showToast(res?.error || '读取桌面剪贴板失败', 'warning'); return; }
                const pulled = (typeof res.text === 'string' && res.text)
                    || (typeof res.primary === 'string' && res.primary)
                    || '';
                if (!pulled) { showToast('桌面剪贴板当前为空', 'info'); return; }
                instance.lastClipboardText = pulled;
                await copyTextToClipboard(pulled);
                showToast(`已复制桌面剪贴板（${pulled.length} 字符）到本地`, 'success');
            } catch (error) {
                showToast(error?.message || '复制桌面剪贴板到本地失败', 'error');
            }
        }
        function closeHostWorkspacePane(index) { hostWorkspace.panes[index].type = 'empty'; renderHostWorkspace(); }
        function reopenHostWorkspacePane(index) { hostWorkspace.panes[index].type = 'desktop'; renderHostWorkspace(); }
        function maximizeHostWorkspacePane(index) { hostWorkspace.maximized = hostWorkspace.maximized === index ? null : index; renderHostWorkspace(); }

        window.setHostWorkspaceLayout = setHostWorkspaceLayout;
        window.changeHostWorkspacePaneHost = changeHostWorkspacePaneHost;
        window.refreshHostWorkspacePane = refreshHostWorkspacePane;
        window.syncHostWorkspaceClipboardPush = syncHostWorkspaceClipboardPush;
        window.syncHostWorkspaceClipboardPull = syncHostWorkspaceClipboardPull;
        window.closeHostWorkspacePane = closeHostWorkspacePane;
        window.reopenHostWorkspacePane = reopenHostWorkspacePane;
        window.maximizeHostWorkspacePane = maximizeHostWorkspacePane;
        window.syncHostWorkspaceVisibility = syncHostWorkspaceVisibility;

