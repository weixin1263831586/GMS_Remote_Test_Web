        // ==================== 多主机工作区 ====================
        const HOST_WORKSPACE_COUNTS = {single: 1, horizontal: 2, vertical: 2, quad: 4};
        let hostWorkspaceClusterEnabled = false;
        let hostWorkspaceScopeModeInitialized = false;
        const hostWorkspace = {layout: 'single', panes: [], instances: new Map(), paneGenerations: new Map(), maximized: null, renderGeneration: 0, clusterState: null};

        function setHostWorkspaceSurfaceReady(pageName, ready) {
            document.getElementById(`page-${pageName}`)?.classList.toggle(
                'host-workspace-ready', Boolean(ready)
            );
        }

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
                const saved = JSON.parse(window.gmsReadPrivateStorage('gms_host_workspace') || '{}');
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
                let hostId = pane?.type === 'empty' ? '' : pane?.hostId;
                if (!desktopHosts.some(host => host.id === hostId) || assigned.has(hostId)) {
                    hostId = desktopHosts.find(host => !host.offline && !assigned.has(host.id))?.id || '';
                }
                if (hostId) assigned.add(hostId);
                return {type: hostId ? 'desktop' : 'empty', hostId};
            });
        }

        function saveHostWorkspaceState() {
            if (hostWorkspaceClusterEnabled) {
                hostWorkspace.clusterState = snapshotHostClusterState();
            }
            const stateToSave = hostWorkspace.clusterState || snapshotHostClusterState();
            window.gmsWritePrivateStorage('gms_host_workspace', JSON.stringify({
                layout: stateToSave.layout,
                panes: stateToSave.panes
            }));
        }

        function ensureHostWorkspaceInitialized() {
            if (!window.hostWorkspaceInitialized) {
                loadHostWorkspaceState();
                window.hostWorkspaceInitialized = true;
            }
            renderHostWorkspace();
        }

        function disposeHostWorkspaceInstance(index) {
            const instance = hostWorkspace.instances.get(index);
            if (!instance) return;
            instance.disposed = true;
            if (instance.frame) {
                instance.frame.onload = null;
                instance.frame.src = 'about:blank';
                instance.frame.remove();
            }
            hostWorkspace.instances.delete(index);
        }

        function disposeAllHostWorkspaceInstances() {
            Array.from(hostWorkspace.instances.keys()).forEach(disposeHostWorkspaceInstance);
        }

        function hostWorkspaceHostOptions(selectedId, panes = [], paneIndex = -1) {
            const emptyOption = selectedId ? '' : '<option value="" selected>请选择主机</option>';
            return emptyOption + desktopHosts.map(host => {
                const assignedElsewhere = panes.some((pane, index) =>
                    index !== paneIndex && pane?.hostId === host.id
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
            });
        }

        function hostWorkspaceRenderSignature() {
            return JSON.stringify({
                layout: hostWorkspace.layout,
                panes: hostWorkspace.panes,
                maximized: hostWorkspace.maximized,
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
                ? `<button class="btn-xs host-desktop-connect-button host-pane-connect-button" type="button" data-click="refreshHostWorkspacePane" data-a0="${index}">${icon}${view.button}</button>`
                : view.action === 'reopenHostWorkspacePane'
                    ? `<button class="btn-xs host-desktop-connect-button host-pane-connect-button" type="button" data-click="reopenHostWorkspacePane" data-a0="${index}">${icon}${view.button}</button>`
                    : '<span class="host-desktop-waiting" aria-hidden="true"></span>';
            return `<div class="host-workspace-empty host-pane-placeholder host-desktop-placeholder host-desktop-placeholder-${kind}${kind === 'connecting' ? ' host-pane-placeholder-busy' : ''}">
                <div class="host-desktop-placeholder-content host-pane-placeholder-content">
                    <span class="host-desktop-placeholder-icon host-pane-placeholder-icon" aria-hidden="true"><svg class="ui-icon"><use href="/static/icons/ui.svg#${view.icon}"></use></svg></span>
                    <strong class="host-desktop-placeholder-title host-pane-placeholder-title">${view.title}</strong>
                    <span class="host-desktop-placeholder-hint host-pane-placeholder-hint">${escapeHtml(view.hint)}</span>
                    ${action}
                </div>
            </div>`;
        }

        function renderHostWorkspace() {
            const grid = document.getElementById('host-workspace-grid');
            if (!grid) return;
            normalizeHostWorkspacePanes();
            // If the pane layout hasn't changed since the last render and the
            // DOM still has children, keep existing VNC connections alive and
            // skip the dispose + remount cycle.
            const signature = hostWorkspaceRenderSignature();
            if (hostWorkspace.renderedSignature === signature && grid.children.length) {
                // The grid may have been rendered while this page was hidden.
                // In that case the delayed mount is intentionally skipped and
                // the pane is left at "准备中". Resume only those never-started
                // panes; preserve existing VNC frames.
                if (currentPage === 'desktop') {
                    const pendingPanes = hostWorkspace.panes
                        .map((pane, index) => ({pane, index}))
                        .filter(({index}) => {
                            const status = document.getElementById(`host-workspace-status-${index}`);
                            return !hostWorkspace.instances.has(index) && status?.textContent === '准备中';
                        });
                    if (pendingPanes.length) {
                        const generation = ++hostWorkspace.renderGeneration;
                        pendingPanes.forEach(({pane, index}) => {
                            mountHostWorkspacePane(index, pane, generation);
                        });
                    }
                }
                setHostWorkspaceSurfaceReady('desktop', true);
                return;
            }
            hostWorkspace.renderedSignature = signature;
            const generation = ++hostWorkspace.renderGeneration;
            saveHostWorkspaceState();
            const reconnectDelay = hostWorkspace.instances.size ? 350 : 0;
            disposeAllHostWorkspaceInstances();
            grid.className = `host-workspace-grid layout-${hostWorkspace.layout}`;
            document.querySelectorAll('[data-workspace-layout]').forEach(button => {
                button.classList.toggle('active', button.dataset.workspaceLayout === hostWorkspace.layout);
            });
            grid.classList.toggle('pane-maximized', hostWorkspace.maximized !== null);
            grid.innerHTML = hostWorkspace.panes.map((pane, index) => {
                const host = desktopHosts.find(item => item.id === pane.hostId);
                const hostName = pane.type === 'empty' ? '桌面未打开' : host?.name || '请选择主机';
                return `
                <section class="host-workspace-pane ui-workspace-panel${hostWorkspace.maximized === index ? ' maximized' : ''}" data-workspace-pane="${index}" aria-label="桌面 ${index + 1}">
                    <div class="host-workspace-pane-header ui-workspace-toolbar ui-workspace-divider">
                        <div class="host-desktop-identity host-pane-identity">
                            <span class="host-pane-label"><span class="host-desktop-screen-label host-pane-label-icon" aria-hidden="true">🖥️</span><span class="host-desktop-type-label">桌面</span></span>
                            <span class="host-desktop-single-name host-pane-single-name" title="${escapeHtml(hostName)}">${escapeHtml(hostName)}</span>
                            <select class="host-desktop-select host-pane-select" data-multi-host-control aria-label="主机" data-change="changeHostWorkspacePaneHost" data-a0="${index}" data-r1="value"${pane.type === 'empty' ? ' disabled' : ''}>
                                ${hostWorkspaceHostOptions(pane.hostId, hostWorkspace.panes, index)}
                            </select>
                        </div>
                        <span class="host-workspace-pane-status host-desktop-status host-pane-status" id="host-workspace-status-${index}" role="status" aria-live="polite" title="桌面连接状态">准备中</span>
                        <div class="host-desktop-pane-actions host-pane-actions">
                            <button class="btn-xs host-workspace-refresh-btn host-desktop-icon-button host-pane-icon-button ui-icon-button ui-icon-button--dense" type="button" data-click="refreshHostWorkspacePane" data-a0="${index}" title="重新连接桌面" aria-label="重新连接桌面 ${index + 1}"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#refresh"></use></svg></button>
                            <button data-multi-host-control class="btn-xs host-desktop-icon-button host-pane-icon-button ui-icon-button ui-icon-button--dense" type="button" data-click="maximizeHostWorkspacePane" data-a0="${index}" title="${hostWorkspace.maximized === index ? '恢复多屏布局' : '聚焦当前桌面'}" aria-label="${hostWorkspace.maximized === index ? '恢复多屏布局' : '聚焦桌面 ' + (index + 1)}"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#layout"></use></svg></button>
                            <button data-multi-host-control class="btn-xs host-desktop-icon-button host-desktop-close host-pane-icon-button ui-icon-button ui-icon-button--dense" type="button" data-click="closeHostWorkspacePane" data-a0="${index}" title="关闭此桌面窗格" aria-label="关闭桌面 ${index + 1}"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#close"></use></svg></button>
                        </div>
                    </div>
                    <div class="host-workspace-pane-body" id="host-workspace-body-${index}">
                        ${hostWorkspaceEmptyView(index, pane.type === 'empty' ? 'closed' : 'connecting')}
                    </div>
                </section>`;
            }).join('');
            // Give remote single-session VNC servers time to release the old
            // iframe socket. The generation guard also cancels mounts from a
            // superseded render, preventing duplicate connections.
            // A multi-host layout is intended to show all selected desktops
            // simultaneously. Each pane has its own host identity, so lazily
            // suppressing panes 1-3 silently changed the previous workflow.
            // When the desktop page is hidden, the generation/currentPage
            // guard still defers every connection until the page is shown.
            hostWorkspace.panes.forEach((pane, index) => {
                const paneGeneration = hostWorkspace.paneGenerations.get(index) || 0;
                setTimeout(() => {
                    if (generation === hostWorkspace.renderGeneration && currentPage === 'desktop') {
                        mountHostWorkspacePane(index, pane, generation, paneGeneration);
                    }
                }, reconnectDelay);
            });
            setHostWorkspaceSurfaceReady('desktop', true);
        }

        function setHostWorkspaceStatus(index, text, connected = false) {
            const status = document.getElementById(`host-workspace-status-${index}`);
            if (!status) return;
            status.textContent = text;
            status.classList.toggle('is-connected', connected);
            status.classList.toggle('is-pending', !connected && /正在|准备中|按需/.test(text));
            status.classList.toggle('is-error', !connected && /失败|离线|错误/.test(text));
            status.style.color = connected ? 'var(--success-color)' : 'var(--text-secondary)';
            // 单机模式下 pane header 被隐藏，状态文字和刷新按钮移到标题栏；
            // pane 0 是单机唯一的桌面，同步更新标题栏的镜像状态。
            const singleStatus = document.getElementById('host-workspace-status-single');
            if (singleStatus && index === 0) {
                singleStatus.textContent = text;
                singleStatus.style.color = connected ? 'var(--success-color)' : 'var(--text-secondary)';
            }
        }

        async function mountHostWorkspacePane(index, pane, generation = hostWorkspace.renderGeneration, paneGeneration = hostWorkspace.paneGenerations.get(index) || 0) {
            const body = document.getElementById(`host-workspace-body-${index}`);
            if (!body) return;
            if (paneGeneration !== (hostWorkspace.paneGenerations.get(index) || 0)) return;
            const host = desktopHosts.find(item => item.id === pane.hostId);
            if (pane.type === 'empty') {
                body.innerHTML = hostWorkspaceEmptyView(index, 'closed');
                setHostWorkspaceStatus(index, '未打开');
                return;
            }
            if (!host || host.offline) {
                body.innerHTML = hostWorkspaceEmptyView(index, 'offline');
                setHostWorkspaceStatus(index, '离线');
                return;
            }
            await mountHostWorkspaceDesktop(index, host, body, generation, pane.hostId, paneGeneration);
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

        async function resolveWorkspaceVncUrl(host, elevationRetried = false) {
            const workerId = host.worker_id || (host.id === 'default' ? workspaceLocalWorkerId() : '');
            if (!workerId) {
                throw new Error('该主机不在服务端授权目录中');
            }
            if (isLocalWorkspaceWorker(workerId)) {
                try {
                    // Grant issuance only validates the authorized Worker and
                    // session; it does not depend on VNC runtime state. Run it
                    // alongside the status request to remove one round trip
                    // from the common already-running path.
                    const [status, url] = await Promise.all([
                        apiCall('/api/desktop/vnc/status'),
                        requestNovncAccess(workerId),
                    ]);
                    if (!status.running) {
                        await apiCall('/api/desktop/vnc/start', 'POST', {worker_id: workerId});
                    }
                    return url;
                } catch (error) {
                    debugLog('[Desktop] Local VNC status/start failed:', error);
                    if (error?.status === 403 && !elevationRetried) {
                        const granted = await ensureTerminalElevation(true, '打开主机桌面', '主机桌面');
                        if (granted) return resolveWorkspaceVncUrl(host, true);
                    }
                    if (error?.status === 401 || /Authentication required/i.test(error?.message || '')) {
                        showAuthGate(false);
                    }
                    throw error;
                }
            }
            return requestNovncAccess(workerId);
        }

        async function mountHostWorkspaceDesktop(index, host, body, generation, expectedHostId, paneGeneration) {
            setHostWorkspaceStatus(index, '正在连接桌面…');
            try {
                const granted = await ensureTerminalElevation(false, '打开主机桌面', '主机桌面');
                if (!hostWorkspaceMountIsCurrent(
                    index, body, generation, expectedHostId, paneGeneration
                )) return;
                if (!granted) {
                    body.innerHTML = hostWorkspaceEmptyView(index, 'authorization');
                    setHostWorkspaceStatus(index, '等待管理员认证');
                    return;
                }
                const url = await resolveWorkspaceVncUrl(host);
                if (!hostWorkspaceMountIsCurrent(
                    index, body, generation, expectedHostId, paneGeneration
                )) return;
                const frame = document.createElement('iframe');
                frame.allowFullscreen = true;
                frame.allow = 'clipboard-read; clipboard-write';
                frame.src = url;
                frame.onload = () => {
                    const instance = hostWorkspace.instances.get(index);
                    if (instance?.frame === frame && !instance.disposed
                        && hostWorkspaceMountIsCurrent(
                            index, body, generation, expectedHostId, paneGeneration
                        )) {
                        setHostWorkspaceStatus(index, '桌面已连接', true);
                    }
                };
                body.replaceChildren(frame);
                hostWorkspace.instances.set(index, {
                    type: 'desktop', hostId: expectedHostId, frame, disposed: false
                });
            } catch (error) {
                if (!hostWorkspaceMountIsCurrent(
                    index, body, generation, expectedHostId, paneGeneration
                )) return;
                if (error?.status === 401 || /Authentication required/i.test(error?.message || '')) {
                    showAuthGate(false);
                }
                body.innerHTML = hostWorkspaceEmptyView(index, 'error', error.message);
                setHostWorkspaceStatus(index, '连接失败');
            }
        }

        function setHostWorkspaceLayout(layout) {
            if (!HOST_WORKSPACE_COUNTS[layout]) return;
            if (!hostWorkspaceClusterEnabled && layout !== 'single') return;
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
            if (hostWorkspace.panes.some((item, paneIndex) => paneIndex !== index && item.hostId === hostId)) {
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
            saveHostWorkspaceState();
            hostWorkspace.renderedSignature = hostWorkspaceRenderSignature();
            hostWorkspace.panes.forEach((item, paneIndex) => {
                const paneSelect = document.querySelector(`[data-workspace-pane="${paneIndex}"] select[aria-label="主机"]`);
                if (paneSelect) paneSelect.innerHTML = hostWorkspaceHostOptions(item.hostId, hostWorkspace.panes, paneIndex);
            });
            refreshHostWorkspacePane(index);
        }
        function refreshHostWorkspacePane(index) {
            const pane = hostWorkspace.panes[index];
            const body = document.getElementById(`host-workspace-body-${index}`);
            if (!pane || !body) return;
            disposeHostWorkspaceInstance(index);
            const paneGeneration = (hostWorkspace.paneGenerations.get(index) || 0) + 1;
            hostWorkspace.paneGenerations.set(index, paneGeneration);
            body.innerHTML = hostWorkspaceEmptyView(index, 'connecting');
            setHostWorkspaceStatus(index, '正在连接桌面…');
            mountHostWorkspacePane(index, pane, hostWorkspace.renderGeneration, paneGeneration);
        }
        function closeHostWorkspacePane(index) { hostWorkspace.panes[index].type = 'empty'; renderHostWorkspace(); }
        function reopenHostWorkspacePane(index) { hostWorkspace.panes[index].type = 'desktop'; renderHostWorkspace(); }
        function maximizeHostWorkspacePane(index) { hostWorkspace.maximized = hostWorkspace.maximized === index ? null : index; renderHostWorkspace(); }

        window.setHostWorkspaceLayout = setHostWorkspaceLayout;
        window.changeHostWorkspacePaneHost = changeHostWorkspacePaneHost;
        window.refreshHostWorkspacePane = refreshHostWorkspacePane;
        window.closeHostWorkspacePane = closeHostWorkspacePane;
        window.reopenHostWorkspacePane = reopenHostWorkspacePane;
        window.maximizeHostWorkspacePane = maximizeHostWorkspacePane;

