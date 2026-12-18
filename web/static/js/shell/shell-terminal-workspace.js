    // 动态加载 xterm.js（仅在访问终端页面时）
    function loadXTermScripts() {
        if (window.xtermLoadPromise) return window.xtermLoadPromise;
        if (window.xtermLoaded && typeof Terminal !== 'undefined' && typeof FitAddon !== 'undefined') {
            return Promise.resolve();
        }

        window.xtermLoadPromise = new Promise((resolve, reject) => {
            const script1 = document.createElement('script');
            script1.src = window.gmsDeploymentAssetUrl('/static/vendor/xterm/xterm.min.js');
            script1.onload = function() {
                const script2 = document.createElement('script');
                script2.src = window.gmsDeploymentAssetUrl('/static/vendor/xterm/xterm-addon-fit.min.js');
                script2.onload = function() {
                    window.xtermLoaded = true;
                    resolve();
                };
                script2.onerror = function(error) {
                    window.GmsService?.suspect();
                    window.xtermLoadPromise = null;
                    reject(error);
                };
                document.head.appendChild(script2);
            };
            script1.onerror = function(error) {
                window.GmsService?.suspect();
                    window.xtermLoadPromise = null;
                reject(error);
            };
            document.head.appendChild(script1);
        });

        return window.xtermLoadPromise;
    }

    // 标记：xterm.js 尚未加载
    window.xtermLoaded = false;

        // ==================== 多主机终端工作区 ====================
        const terminalWorkspace = {layout:'single', panes:[], instances:new Map(), mountingPanes:new Map(), paneGenerations:new Map(), maximized:null, generation:0, clusterState:null};

        function refreshTerminalWorkspaceHostSelectors() {
            terminalWorkspace.panes.forEach((pane, index) => {
                const select = document.querySelector(
                    `[data-terminal-pane="${index}"] select[aria-label="主机"]`
                );
                if (!select) return;
                select.innerHTML = hostWorkspaceHostOptions(
                    pane.hostId,
                    terminalWorkspace.panes,
                    index
                );
                const name = select.parentElement.querySelector('.host-terminal-single-name');
                if (name) {
                    name.textContent = pane.closed ? '终端未打开' : desktopHosts.find(host => host.id === pane.hostId)?.name || '请选择主机';
                    name.title = name.textContent;
                }
            });
        }
        function snapshotTerminalClusterState() {
            return {
                layout: terminalWorkspace.layout,
                // ADB Shell targets are one-shot sessions. Persist only host
                // selections so a mode change or reload cannot reopen/claim a
                // previously selected device automatically.
                panes: terminalWorkspace.panes.map(pane => ({hostId: pane.hostId})),
                maximized: terminalWorkspace.maximized,
            };
        }
        function useSingleTerminalWorkspaceState() {
            const preferred=workspaceHostForWorker(workspaceLocalWorkerId())
                ||desktopHosts.find(host=>host.id==='default')||desktopHosts[0];
            terminalWorkspace.layout='single';
            terminalWorkspace.maximized=null;
            terminalWorkspace.panes=[{hostId:preferred?.id||'default'}];
        }
        function normalizeTerminalWorkspace() {
            const count = HOST_WORKSPACE_COUNTS[terminalWorkspace.layout] || 1;
            const fallback = currentHost?.id || desktopHosts[0]?.id || 'default';
            while (terminalWorkspace.panes.length < count) terminalWorkspace.panes.push({hostId:''});
            const assigned = new Set();
            terminalWorkspace.panes = terminalWorkspace.panes.slice(0, count).map(p => {
                let hostId = p?.hostId;
                const adbSerial = String(p?.serialNo || '').trim();
                const adbWorkerId = String(p?.workerId || '').trim();
                if (p?.mode === 'adb' && adbSerial && adbWorkerId) {
                    if (hostId) assigned.add(hostId);
                    return {hostId, mode:'adb', serialNo:adbSerial, workerId:adbWorkerId};
                }
                if (!desktopHosts.some(h => h.id === hostId) || assigned.has(hostId)) {
                    hostId = (!assigned.has(fallback) && desktopHosts.some(h => h.id === fallback && !h.offline)
                        ? fallback
                        : desktopHosts.find(h => !h.offline && !assigned.has(h.id))?.id) || '';
                }
                if (hostId) assigned.add(hostId);
                return {hostId, ...(p?.closed ? {closed: true} : {})};
            });
        }
        function saveTerminalWorkspace() {
            if(hostWorkspaceClusterEnabled)terminalWorkspace.clusterState=snapshotTerminalClusterState();
            const stateToSave=terminalWorkspace.clusterState||snapshotTerminalClusterState();
            window.GmsPageRefresh.tabs.writeState('gms_terminal_workspace', {layout:stateToSave.layout,panes:stateToSave.panes});
        }
        function initializeTerminalWorkspaceState() {
            if (window.terminalWorkspaceInitialized) return;
            try {
                const saved=window.GmsPageRefresh.tabs.readState('gms_terminal_workspace', {reset: {layout: 'single'}});
                if(HOST_WORKSPACE_COUNTS[saved.layout])terminalWorkspace.layout=saved.layout;
                if(Array.isArray(saved.panes))terminalWorkspace.panes=saved.panes;
            } catch(_) {}
            normalizeTerminalWorkspace();
            terminalWorkspace.clusterState=snapshotTerminalClusterState();
            if(!hostWorkspaceClusterEnabled)useSingleTerminalWorkspaceState();
            window.terminalWorkspaceInitialized=true;
        }
        async function ensureTerminalWorkspaceInitialized() {
            if (!window.desktopHostsInitialized) {
                const hostsReady = initDesktopHosts();
                const context = window.GmsWorkspace?.get?.() || {};
                const canUseLocalBootstrap = context.scope_mode !== 'cluster'
                    && isLocalWorkspaceWorker(context.worker_id || workspaceLocalWorkerId())
                    && Boolean(workspaceHostForWorker(context.worker_id));
                if (!canUseLocalBootstrap) {
                    await hostsReady;
                } else {
                    hostsReady.catch(error =>
                        debugLog('[Terminal] Background host refresh failed:', error));
                }
                window.desktopHostsInitialized = true;
            }
            initializeTerminalWorkspaceState();
            const preferred=workspaceHostForWorker();
            if(preferred&&terminalWorkspace.layout==='single'&&terminalWorkspace.panes.length){
                const currentPane=terminalWorkspace.panes[0],preferredWorkerId=preferred.worker_id||workspaceLocalWorkerId();
                terminalWorkspace.panes[0]=currentPane?.mode==='adb'&&currentPane.workerId===preferredWorkerId
                    ? {...currentPane,hostId:preferred.id}:{hostId:preferred.id, ...(currentPane?.closed && currentPane.hostId === preferred.id ? {closed:true} : {})};
            }
            renderTerminalWorkspace();
        }
        function disposeTerminalWorkspaceInstance(index, preserveRecovery = false) {
            GmsHostWorkspace.invalidatePane(terminalWorkspace, index, preserveRecovery);
            const instance=terminalWorkspace.instances.get(index);if(!instance)return;
            instance.disposed=true;clearTerminalWorkspaceStartupTimer(instance);
            instance.scope?.dispose();
            if(instance.terminal){const oldTerminal=instance.terminal;window.GmsResources.timeout(()=>{try{oldTerminal.dispose();}catch(_){}},50);}
            terminalWorkspace.instances.delete(index);
        }
        function disposeTerminalWorkspace() {
            terminalWorkspace.generation+=1;
            new Set([...terminalWorkspace.instances.keys(), ...terminalWorkspace.mountingPanes.keys(), ...terminalWorkspace.paneGenerations.keys(), ...(terminalWorkspace.recoveries?.keys() || [])]).forEach(index => disposeTerminalWorkspaceInstance(index));
            terminalWorkspace.mountingPanes.clear();
            terminalWorkspace.paneGenerations.clear();
            GmsHostWorkspace.resetMarkup('terminal-workspace-grid', terminalWorkspace);
        }
        // Compact terminal states share the desktop pane's one-row hierarchy.
        // Keep connection actions explicit so delegated controls remain auditable.
        function hostTerminalEmptyView(index, kind = 'connecting') {
            const variants = {
                connecting: {icon: 'refresh', title: '正在连接主机终端', hint: '正在建立 SSH 会话…'},
                adb: {icon: 'refresh', title: '正在打开 ADB Shell', hint: '正在等待设备 Shell 就绪…'},
                closed: {icon: 'monitor', title: '终端尚未打开', hint: '该窗格已关闭，重新打开后可建立终端连接。', button: '重新打开终端'},
                on_demand: {icon: 'monitor', title: '终端尚未连接', hint: '当前主机已就绪，可按需建立终端连接。', button: '连接此终端'},
                no_host: {icon: 'monitor', title: '暂无可用主机', hint: '请先在主机集群中接入可用主机。'},
                offline: {icon: 'warning', title: '主机不可用', hint: '当前主机离线，请检查主机状态。'},
                invalid: {icon: 'warning', title: 'ADB Shell 目标无效', hint: '设备序列号无效，无法连接。'},
                error: {icon: 'warning', title: '终端加载失败', hint: 'xterm.js 加载失败，请重试。', button: '重新连接'},
                authorization: {icon: 'lock', title: '需要管理员认证', hint: '完成提权后才能连接主机终端。', button: '重新尝试连接'},
            };
            const view = variants[kind] || variants.connecting;
            const action = view.button
                ? `<button type="button" class="btn-xs btn-primary host-terminal-connect-button host-pane-connect-button" data-busy-size="long" data-click="refreshTerminalWorkspacePane" data-a0="${index}"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#link"></use></svg>${view.button}</button>`
                : '';
            return `<div class="host-workspace-empty host-pane-placeholder host-terminal-placeholder host-terminal-placeholder-${kind}${['connecting', 'adb'].includes(kind) ? ' host-pane-placeholder-busy' : ''}">
                <div class="host-terminal-placeholder-content host-pane-placeholder-content">
                    <span class="host-terminal-placeholder-icon host-pane-placeholder-icon" aria-hidden="true">${GmsUi.icon(view.icon)}</span>
                    <strong class="host-terminal-placeholder-title host-pane-placeholder-title">${view.title}</strong>
                    <span class="host-terminal-placeholder-hint host-pane-placeholder-hint">${view.hint}</span>
                    ${action}
                </div>
            </div>`;
        }

        function terminalWorkspacePaneMarkup(p,i) {
                const host=desktopHosts.find(item=>item.id===p.hostId);
                const hostName=p.closed?'终端未打开':host?.name||'请选择主机';
                return `<section class="host-workspace-pane ui-workspace-panel${terminalWorkspace.maximized===i?' maximized':''}" data-terminal-pane="${i}" aria-label="终端 ${i+1}">
                    <div class="host-workspace-pane-header host-terminal-pane-header ui-workspace-toolbar ui-workspace-divider">
                        <div class="host-terminal-identity host-pane-identity">
                            <span class="host-pane-label" data-terminal-pane-mode-label><span class="host-pane-label-icon" aria-hidden="true">🐧</span> <span>终端</span></span>
                            <span class="host-terminal-single-name host-pane-single-name" title="${escapeHtml(hostName)}">${escapeHtml(hostName)}</span>
                            <select class="host-terminal-select host-pane-select ui-control ui-control--dense" data-multi-host-control aria-label="主机" data-change="changeTerminalWorkspaceHost" data-a0="${i}" data-r1="value"${p.closed?' disabled':''}>${hostWorkspaceHostOptions(p.hostId,terminalWorkspace.panes,i)}</select>
                        </div>
                        <span class="host-workspace-pane-status host-terminal-status host-pane-status" id="terminal-workspace-status-${i}" role="status" aria-live="polite" title="终端连接状态">准备中</span>
                        <div class="host-terminal-pane-actions host-pane-actions">
                            <button data-terminal-pane-host-mode class="btn-xs host-terminal-return-button" data-busy-size="icon" type="button" data-click="restoreHostTerminalWorkspacePane" data-a0="${i}" title="关闭当前 ADB Shell，返回这台主机的 SSH 终端" style="${p.mode==='adb'?'':'display:none'}"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#back"></use></svg>主机终端</button>
                            <button class="btn-xs host-workspace-refresh-btn host-terminal-icon-button host-pane-icon-button ui-icon-button ui-icon-button--dense" type="button" data-click="refreshTerminalWorkspacePane" data-a0="${i}" title="重新连接终端" aria-label="重新连接终端 ${i+1}">${GmsUi.icon('refresh')}</button>
                            <button class="btn-xs host-terminal-icon-button host-pane-icon-button ui-icon-button ui-icon-button--dense" data-multi-host-control type="button" data-click="maximizeTerminalWorkspacePane" data-a0="${i}" title="${terminalWorkspace.maximized===i?'恢复多屏布局':'聚焦当前终端'}" aria-label="${terminalWorkspace.maximized===i?'恢复多屏布局':'聚焦终端 '+(i+1)}"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#layout"></use></svg></button>
                            <button data-multi-host-control class="btn-xs host-terminal-icon-button host-pane-close host-pane-icon-button ui-icon-button ui-icon-button--dense" type="button" data-click="closeTerminalWorkspacePane" data-a0="${i}" title="关闭此终端窗格" aria-label="关闭终端 ${i+1}">${GmsUi.icon('close')}</button>
                        </div>
                    </div>
                    <div class="host-workspace-pane-body" id="terminal-workspace-body-${i}">${hostTerminalEmptyView(i,p.closed?'closed':p.mode==='adb'?'adb':'connecting')}</div>
                </section>`;
        }

        function terminalWorkspacePaneKey(pane) {
            const host = desktopHosts.find(item => item.id === pane.hostId);
            // ADB identity is Worker + SN, independent of transient host aliases.
            if (pane.closed) return JSON.stringify(['closed', pane.hostId]);
            if (pane.mode === 'adb') return JSON.stringify(['adb', pane.workerId, pane.serialNo]);
            return JSON.stringify(['ssh', pane.hostId, host?.worker_id || '']);
        }

        function renderTerminalWorkspace(connectIndex = null) {
            normalizeTerminalWorkspace();
            GmsHostWorkspace.reconcile({
                page: 'terminal', gridId: 'terminal-workspace-grid', tabsId: 'terminal-layout-tabs',
                paneAttribute: 'data-terminal-pane', state: terminalWorkspace, focusLabel: '终端',
                keyFor: terminalWorkspacePaneKey, markup: terminalWorkspacePaneMarkup,
                dispose: disposeTerminalWorkspaceInstance, refreshSelectors: refreshTerminalWorkspaceHostSelectors,
                save: saveTerminalWorkspace,
                syncPane({pane, index, section}) {
                    if (pane.closed) {
                        terminalWorkspaceStatus(index, '未打开');
                        return;
                    }
                    const canMount = !terminalWorkspace.instances.has(index)
                        && !terminalWorkspace.mountingPanes.has(index);
                    if (!canMount) return;
                    const status = section.querySelector('.host-workspace-pane-status').textContent;
                    const host = desktopHosts.find(item => item.id === pane.hostId);
                    const autoConnect = index === (terminalWorkspace.maximized ?? 0) || index === connectIndex;
                    const interruptedMount = /正在加载终端|正在打开 ADB Shell|正在刷新/.test(status);
                    if (!autoConnect && !interruptedMount && host && !host.offline && status === '准备中') {
                        section.querySelector('.host-workspace-pane-body').innerHTML = hostTerminalEmptyView(index, 'on_demand');
                        terminalWorkspaceStatus(index, '按需连接');
                        return;
                    }
                    if (currentPage !== 'terminal') return;
                    if (status === '准备中' || interruptedMount || (autoConnect && status === '按需连接')) {
                        mountTerminalWorkspacePane(index, pane, terminalWorkspace.generation);
                    }
                },
                afterRender() {
                    const button = document.getElementById('terminal-workspace-host-mode-btn');
                    if (button) button.style.display = terminalWorkspace.panes[0]?.mode === 'adb' ? '' : 'none';
                    terminalWorkspace.instances.forEach(resizeTerminalWorkspace);
                },
            });
        }
        function terminalWorkspaceStatus(i,text,ok=false){
            const label = ok ? (terminalWorkspace.panes[i]?.mode === 'adb' ? 'ADB已连接' : '终端已连接') : text;
            GmsHostWorkspace.setStatus('terminal-workspace-status-', i, label, ok, text);
        }
        function resizeTerminalWorkspace(instance) {
            if (!instance || instance.disposed || !instance.terminal?.element?.isConnected) return;
            const page = instance.terminal.element.closest('.page-content');
            const body = instance.terminal.element.closest('.host-workspace-pane-body');
            // Skip hidden panes so the PTY only receives usable dimensions.
            if (page && !page.classList.contains('active')) return;
            if (!body || body.clientWidth < 20 || body.clientHeight < 20) return;
            try {
                instance.fit.fit();
                const cols = instance.terminal.cols;
                const rows = instance.terminal.rows;
                if (cols < 2 || rows < 1) return;
                // Cache the dimensions sent to the PTY after the socket opens.
                if (instance.socket?.readyState !== WebSocket.OPEN) return;
                if (cols === instance.lastResizeCols && rows === instance.lastResizeRows) return;
                instance.socket.send(JSON.stringify({type: 'terminal_resize', cols, rows}));
                instance.lastResizeCols = cols;
                instance.lastResizeRows = rows;
            } catch (_) {}
        }

        async function mountTerminalWorkspacePane(index,pane,generation,paneGeneration=terminalWorkspace.paneGenerations.get(index)||0, recovery=null) {
            const body=document.getElementById(`terminal-workspace-body-${index}`),host=desktopHosts.find(h=>h.id===pane.hostId); if(!body)return;
            if(!host){if(recovery)GmsHostWorkspace.cancelRecovery(terminalWorkspace,index);body.innerHTML=hostTerminalEmptyView(index,'no_host');terminalWorkspaceStatus(index,'空闲');return;}
            if(host.offline&&!recovery){body.innerHTML=hostTerminalEmptyView(index,'offline');terminalWorkspaceStatus(index,'离线');return;}
            const terminalMode=pane.mode==='adb'?'adb':'ssh',serialNo=String(pane.serialNo||'').trim();
            if(terminalMode==='adb'&&!serialNo){body.innerHTML=hostTerminalEmptyView(index,'invalid');terminalWorkspaceStatus(index,'连接失败');return;}
            const mountToken={generation,paneGeneration};
            const pendingMount=terminalWorkspace.mountingPanes.get(index);
            if(pendingMount&&pendingMount.generation===generation&&pendingMount.paneGeneration===paneGeneration)return;
            terminalWorkspace.mountingPanes.set(index,mountToken);
            terminalWorkspaceStatus(index,terminalMode==='adb'?'正在打开 ADB Shell…':'正在加载终端…');
            const mountIsCurrent = () => !recovery?.signal?.aborted && generation === terminalWorkspace.generation
                && paneGeneration === (terminalWorkspace.paneGenerations.get(index) || 0)
                && terminalWorkspace.mountingPanes.get(index) === mountToken
                && currentPage === 'terminal'
                && body.isConnected;
            try {
                await loadXTermScripts();
                if (!mountIsCurrent()) return;
                // A pane can be replaced while an administrator answers the prompt.
                const granted = recovery ? true : await ensureTerminalElevation(false, '打开主机终端', '主机终端');
                if (!mountIsCurrent()) return;
                if (!granted) {
                    body.innerHTML = hostTerminalEmptyView(index, 'authorization');
                    terminalWorkspaceStatus(index, '等待管理员认证');
                    return;
                }
            } catch (error) {
                if (mountIsCurrent()) {
                    console.error('[Terminal workspace] Initialization failed:', error);
                    body.innerHTML = hostTerminalEmptyView(index, 'error');
                    terminalWorkspaceStatus(index, '加载失败');
                    if (recovery && GmsHostWorkspace.retryable(error)) recoverTerminalWorkspacePane(index);
                }
                return;
            } finally {
                if (terminalWorkspace.mountingPanes.get(index) === mountToken) {
                    terminalWorkspace.mountingPanes.delete(index);
                }
            }
            const el=document.createElement('div');el.className='host-workspace-terminal ui-terminal-content';body.replaceChildren(el);
            let initialized;
            try {
                initialized = window.GmsTerminalRuntime.create(el, {
                    cursorBlink: true, theme: createTerminalTheme(),
                    scrollback: 2000, termName: 'xterm-256color',
                });
            } catch (error) {
                console.error('[Terminal workspace] Terminal initialization failed:', error);
                body.innerHTML = hostTerminalEmptyView(index, 'error');
                terminalWorkspaceStatus(index, '加载失败');
                return;
            }
            const {terminal: term, fitAddon: fit} = initialized;
            const workerId=pane.workerId||host.worker_id||(host.id==='default'?workspaceLocalWorkerId():'');
            const instance={type:'terminal',mode:terminalMode,paneIndex:index,hostId:host.id,workerId,serialNo,terminal:term,fit,socket:null,resizeObserver:null,disposed:false,initialData:'',shellReady:false,startupFailed:false,startupFailureStatus:'',startupTimer:null,lastResizeCols:0,lastResizeRows:0};terminalWorkspace.instances.set(index,instance);
            const parts=String(host.connection||'').split('@'),user=parts.shift()||'',address=parts.join('@');
            el.addEventListener('dragover', event => {
                event.preventDefault();
                el.style.outline = '2px solid var(--primary-color)';
            });
            el.addEventListener('dragleave', () => { el.style.outline = ''; });
            el.addEventListener('drop', async event => {
                event.preventDefault();
                el.style.outline = '';
                const file = event.dataTransfer?.files?.[0];
                if (!file || instance.disposed) return;
                const granted = await ensureTerminalElevation(false, '上传文件到主机', '主机文件上传');
                if (!granted || instance.disposed || !el.isConnected) return;
                term.writeln(`\r\n\x1b[33m📤 正在上传 ${file.name}...\x1b[0m`);
                const form = new FormData();
                form.append('file', file);
                form.append('worker_id', workerId);
                try {
                    const result = await apiCall('/api/terminal/push', 'POST', form);
                    if (!instance.disposed) term.writeln(`\r\n\x1b[32m✅ 已上传到 ${result.remote_path}\x1b[0m`);
                } catch (error) {
                    if (!instance.disposed) term.writeln(`\r\n\x1b[31m❌ 上传失败: ${error.message}\x1b[0m`);
                } finally {
                    if (!instance.disposed) {
                        if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({type: 'terminal_input', input: '\r'}));
                        term.focus();
                    }
                }
            });
            const protocol=location.protocol==='https:'?'wss:':'ws:',socket=window.gmsCreateSocket(`${protocol}//${location.host}/api/system/websocket/terminal_workspace_${index}_${Date.now()}_${Math.random().toString(36).slice(2)}`);instance.socket=socket;
            const instanceScope=window.GmsResources.scope('terminal-pane:'+index);
            instance.scope=instanceScope;
            instanceScope.socket(socket);
            const cancelHandshake = terminalMode === 'ssh' ? instanceScope.timeout(() => {
                if (!instance.disposed && !instance.protocolReady && !instance.recoveryBlocked) recoverTerminalWorkspacePane(index);
            }, 30000) : () => {};
            instanceScope.onDispose(()=>{if(socket.onclose)socket.onclose=null;});
            // ADB 启动时宿主 Shell 会依次回显 clear 和 adb shell 命令。
            // 状态栏已经提供连接反馈，终端画布等设备提示符就绪后再一次性显示，
            // 避免“加载文字 -> 清屏 -> 宿主输出 -> 再清屏”的闪烁。
            if(terminalMode!=='adb')term.writeln(`\x1b[33m⏳ 正在连接 ${user}@${address}...\x1b[0m`);
            term.onData(input=>{if(!instance.startupFailed&&instance.protocolReady&&socket.readyState===WebSocket.OPEN)socket.send(JSON.stringify({type:'terminal_input',input}));});
            let suppressPasteUntil=0;
            const sendInput=input=>{if(instance.startupFailed||!instance.protocolReady||socket.readyState!==WebSocket.OPEN)return false;socket.send(JSON.stringify({type:'terminal_input',input}));return true;};
            const pasteText=text=>sendInput(String(text||'').replace(/\r\n/g,'\n').replace(/\r/g,'\n'));
            const pasteClipboard=async()=>{try{if(navigator.clipboard?.readText)pasteText(await navigator.clipboard.readText());}catch(error){console.debug('[Terminal workspace] clipboard read failed',error);}finally{term.focus();}};
            term.attachCustomKeyEventHandler(event=>{if(event.type!=='keydown')return true;const key=event.key.length===1?event.key.toLowerCase():event.key,isCtrl=event.ctrlKey&&!event.altKey&&!event.metaKey;if(isCtrl&&key==='c'){if(term.hasSelection()){const text=term.getSelection();copyTextToClipboard(text).catch(()=>{});term.clearSelection();term.focus();}else sendInput('\x03');return false;}if(isCtrl&&key==='v'){suppressPasteUntil=Date.now()+500;pasteClipboard();return false;}if(isCtrl&&/^[a-z]$/.test(key)){sendInput(String.fromCharCode(key.charCodeAt(0)-96));return false;}return true;});
            el.addEventListener('click',()=>term.focus());
            el.addEventListener('paste',event=>{if(Date.now()<suppressPasteUntil){event.preventDefault();event.stopPropagation();return;}const text=event.clipboardData?.getData('text/plain');if(text){event.preventDefault();event.stopPropagation();pasteText(text);term.focus();}},true);
            el.addEventListener('contextmenu',event=>{if(navigator.clipboard?.readText){event.preventDefault();event.stopPropagation();pasteClipboard();}});
            socket.onopen=()=>{if(!instance.disposed)socket.send(JSON.stringify({type:'terminal_connect',mode:terminalMode,worker_id:workerId,...(terminalMode==='adb'?{serial_no:serialNo}:{})}));};
            socket.onmessage=e=>{if(instance.disposed)return;try{const m=JSON.parse(e.data);if(m.type==='terminal_data')writeTerminalWorkspaceData(instance,m.data||'');else if(m.type==='terminal_connected'){instance.protocolReady=true;cancelHandshake();if(terminalMode==='adb'){terminalWorkspaceStatus(index,'正在进入 ADB Shell…');clearTerminalWorkspaceStartupTimer(instance);if(!instance.shellReady)instance.startupTimer=instanceScope.timeout(()=>failTerminalWorkspaceStartup(instance,'ADB Shell 启动超时'),15000);}else{GmsHostWorkspace.cancelRecovery(terminalWorkspace,index);terminalWorkspaceStatus(index,`${user}@${address}`,true);}instanceScope.timeout(()=>resizeTerminalWorkspace(instance),0);}else if(m.type==='terminal_error'||m.type==='error'){clearTerminalWorkspaceStartupTimer(instance);cancelHandshake();instance.protocolReady=false;if(terminalMode==='ssh'&&m.retryable===true&&!m.elevation_required&&!m.credential_required){recoverTerminalWorkspacePane(index);return;}instance.recoveryBlocked=true;GmsHostWorkspace.cancelRecovery(terminalWorkspace,index);const error=m.error||m.message||'连接失败';if(terminalMode==='adb'&&!m.elevation_required&&!m.credential_required){failTerminalWorkspaceStartup(instance,'ADB Shell 连接失败',error);return;}term.writeln(`\r\n\x1b[31m${error}\x1b[0m`);if(m.elevation_required){terminalWorkspaceStatus(index,'等待管理员认证');if(!recovery)recoverTerminalElevation(instance,'重新连接主机终端',()=>refreshTerminalWorkspacePane(index));}else if(m.credential_required&&m.device_host&&typeof showDevicePasswordModal==='function'){terminalWorkspaceStatus(index,'等待 SSH 凭据');if(!recovery)showDevicePasswordModal(m.device_host,'terminal',()=>refreshTerminalWorkspacePane(index));}else{terminalWorkspaceStatus(index,'连接失败');}}}catch(_){}};
            socket.onclose=event=>{if(!instance.disposed){cancelHandshake();instance.protocolReady=false;clearTerminalWorkspaceStartupTimer(instance);if(instance.startupFailed){terminalWorkspaceStatus(index,instance.startupFailureStatus||'ADB Shell 启动失败');return;}term.writeln('\r\n\x1b[31m⚠️ 连接已断开\x1b[0m');if(instance.recoveryBlocked)return;terminalWorkspaceStatus(index,event.code===4401?'登录状态已失效':event.code===4403?'等待管理员认证':'已断开');if(terminalMode==='ssh'&&!instance.recoveryBlocked&&window.gmsSocketCanReconnect(event.code))recoverTerminalWorkspacePane(index);else GmsHostWorkspace.cancelRecovery(terminalWorkspace,index);}};
            socket.onerror=()=>{if(!instance.disposed)terminalWorkspaceStatus(index,instance.startupFailed?(instance.startupFailureStatus||'ADB Shell 启动失败'):'连接错误');};instance.resizeObserver=instanceScope.resizeObserver(()=>resizeTerminalWorkspace(instance),body);
        }
        function clearTerminalWorkspaceStartupTimer(instance){
            if(instance?.startupTimer){instance.startupTimer();instance.startupTimer=null;}
        }
        function terminalWorkspaceAdbStartupDetail(instance){
            const plain=String(instance?.initialData||'')
                .replace(/\x1b\][^\x07]*(?:\x07|\x1b\\)/g,'')
                .replace(/\x1b\[[0-?]*[ -\/]*[@-~]/g,'');
            const adbCommand=/\badb\s+-s\s+(?:"[^"]*"|'[^']*'|[^\s]+)\s+shell(?:\s|$)/.exec(plain);
            if(!adbCommand)return '';
            const lines=plain.slice(adbCommand.index+adbCommand[0].length).split(/\r\n|\n|\r/);
            const hostPrompt=lines.findIndex(line=>/^[^\s@]+@[^\s:]+:[^\r\n]*[$#]\s*$/.test(line));
            return lines.slice(0,hostPrompt<0?lines.length:hostPrompt)
                .map(line=>line.replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/g,'').trim())
                .filter(Boolean).join('\r\n').slice(-4096);
        }
        function terminalWorkspaceFailureStatus(reason,detail){
            const summary=String(detail||'').replace(/[\x00-\x1f\x7f]/g,' ').replace(/\s+/g,' ').trim();
            return summary?`${reason}：${summary.slice(0,180)}`:reason;
        }
        function failTerminalWorkspaceStartup(instance,reason,detail=''){
            if(!instance||instance.disposed||instance.shellReady||instance.startupFailed)return;
            clearTerminalWorkspaceStartupTimer(instance);
            instance.startupFailed=true;
            const failureDetail=detail||terminalWorkspaceAdbStartupDetail(instance);
            instance.startupFailureStatus=terminalWorkspaceFailureStatus(reason,failureDetail);
            instance.initialData='';
            instance.terminal.write(`\x1b[31m❌ ${reason}\x1b[0m${failureDetail?`\r\n\r\n${failureDetail}`:''}`);
            terminalWorkspaceStatus(instance.paneIndex,instance.startupFailureStatus);
            if(instance.socket?.readyState===WebSocket.OPEN)instance.socket.close();
        }
        function writeTerminalWorkspaceData(instance,data){
            if(instance.shellReady){instance.terminal.write(data);return;}
            if(instance.startupFailed)return;
            instance.initialData=(instance.initialData+String(data||'')).slice(-32768);
            const plain=instance.initialData
                .replace(/\x1b\][^\x07]*(?:\x07|\x1b\\)/g,'')
                .replace(/\x1b\[[0-?]*[ -\/]*[@-~]/g,'');
            const lines=plain.split(/\r\n|\n|\r/);
            if(instance.mode==='adb'){
                // The backend enters ADB through an interactive host shell.
                // Do not paint its welcome text, clear sequence, command echo,
                // and intermediate prompts. Reveal only once Android is ready.
                const adbCommand=/\badb\s+-s\s+(?:"[^"]*"|'[^']*'|[^\s]+)\s+shell(?:\s|$)/.exec(plain);
                if(!adbCommand)return;
                const adbLines=plain.slice(adbCommand.index+adbCommand[0].length).split(/\r\n|\n|\r/);
                const devicePromptIndex=adbLines.findIndex(line=>/^(?:[\w.-]+@)?[^\s:]+:\/[^\r\n]*[$#]\s*$/.test(line));
                const hostPromptIndex=adbLines.findIndex(line=>/^[^\s@]+@[^\s:]+:[^\r\n]*[$#]\s*$/.test(line));
                if(hostPromptIndex>=0&&(devicePromptIndex<0||hostPromptIndex<devicePromptIndex)){
                    failTerminalWorkspaceStartup(instance,'ADB Shell 启动失败',terminalWorkspaceAdbStartupDetail(instance));
                    return;
                }
                if(devicePromptIndex<0)return;
                const prompt=adbLines[devicePromptIndex];
                clearTerminalWorkspaceStartupTimer(instance);
                instance.shellReady=true;
                instance.initialData='';
                instance.terminal.write(`\x1b[32m✅ ADB Shell · ${instance.serialNo}\x1b[0m\r\n\r\n${prompt}`);
                terminalWorkspaceStatus(instance.paneIndex,`ADB · ${instance.serialNo}`,true);
                return;
            }
            const prompt=[...lines].reverse().find(line=>/@[^\s:]+:[^\r\n]*[$#]\s*$/.test(line));
            if(prompt){instance.shellReady=true;instance.initialData='';instance.terminal.write(prompt);}
        }
        function setTerminalWorkspaceLayout(v){if(HOST_WORKSPACE_COUNTS[v]&&(hostWorkspaceClusterEnabled||v==='single')){terminalWorkspace.layout=v;terminalWorkspace.maximized=null;renderTerminalWorkspace();}}
        function changeTerminalWorkspaceHost(i,v){
            const pane=terminalWorkspace.panes[i],host=desktopHosts.find(item=>item.id===v),select=document.querySelector(`[data-terminal-pane="${i}"] select[aria-label="主机"]`);
            if(!pane||!host||host.offline){if(select&&pane)select.value=pane.hostId;return;}
            if(terminalWorkspace.panes.some((item,paneIndex)=>paneIndex!==i&&item.hostId===v)){
                if(select)select.value=pane.hostId;
                showToast('该主机已在其他终端窗格中连接','warning');
                return;
            }
            if(pane.hostId===v)return;
            terminalWorkspace.panes[i]={hostId:v};
            if(terminalWorkspace.layout==='single'){
                currentHost=host;
                updateWorkspaceForHost(host,'terminal');
            }
            renderTerminalWorkspace(i);
        }
        function recoverTerminalWorkspacePane(i) {
            terminalWorkspaceStatus(i, '等待服务恢复…');
            GmsHostWorkspace.recover(terminalWorkspace, i, 'terminal',
                recovery => refreshTerminalWorkspacePane(i, recovery),
                status => terminalWorkspaceStatus(i, status === 401 ? '登录状态已失效' : status === 403 ? '等待管理员认证' : '连接失败'));
        }
        async function refreshTerminalWorkspacePane(i, recovery=null){
            const pane=terminalWorkspace.panes[i],body=document.getElementById(`terminal-workspace-body-${i}`);if(!pane||!body)return;
            if (pane.closed) {
                if (recovery) return;
                terminalWorkspace.panes[i] = {hostId: pane.hostId};
                renderTerminalWorkspace(i);
                return;
            }
            disposeTerminalWorkspaceInstance(i, Boolean(recovery?.signal));
            const paneGeneration=terminalWorkspace.paneGenerations.get(i);
            body.replaceChildren();
            terminalWorkspaceStatus(i,'正在刷新…');
            await mountTerminalWorkspacePane(i,pane,terminalWorkspace.generation,paneGeneration,recovery);
        }
        function closeTerminalWorkspacePane(i) {
            const pane = terminalWorkspace.panes[i];
            if (!pane || pane.closed) return;
            // Reconciliation invalidates only this pane and disposes its resource
            // scope; a closed ADB session must never reopen the device implicitly.
            terminalWorkspace.panes[i] = {hostId: pane.hostId, closed: true};
            renderTerminalWorkspace();
        }
        function restoreHostTerminalWorkspacePane(i){
            const pane=terminalWorkspace.panes[i];if(!pane||pane.mode!=='adb')return;
            terminalWorkspace.panes[i]={hostId:pane.hostId};
            renderTerminalWorkspace(i);
        }
        function maximizeTerminalWorkspacePane(i){terminalWorkspace.maximized=terminalWorkspace.maximized===i?null:i;renderTerminalWorkspace();}
        function applyHostWorkspaceScopeMode(clusterEnabled) {
            const nextClusterEnabled = Boolean(clusterEnabled);
            // An ADB pane is a user-requested, one-shot target. Scope
            // initialization can race with openDeviceShell and otherwise
            // restore the saved SSH pane over it, disposing its WebSocket
            // before terminal_connect is sent.
            const activeAdbPane = terminalWorkspace.panes.find(pane =>
                pane?.mode === 'adb' && pane.serialNo && pane.workerId
            );
            // Workspace context also changes when a user selects a Worker.
            // Restoring the saved layout on every context event rolls the
            // first host selection back to the previous pane; only restore
            // layouts when the single/cluster scope itself actually changes.
            if (hostWorkspaceScopeModeInitialized && nextClusterEnabled === hostWorkspaceClusterEnabled) {
                return;
            }
            hostWorkspaceScopeModeInitialized = true;
            setHostWorkspaceSurfaceReady('desktop', false);
            setHostWorkspaceSurfaceReady('terminal', false);
            if (!nextClusterEnabled && hostWorkspaceClusterEnabled) {
                hostWorkspace.clusterState = snapshotHostClusterState();
                terminalWorkspace.clusterState = snapshotTerminalClusterState();
            }
            hostWorkspaceClusterEnabled = nextClusterEnabled;
            if (nextClusterEnabled) {
                if (hostWorkspace.clusterState) {
                    hostWorkspace.layout = hostWorkspace.clusterState.layout;
                    hostWorkspace.panes = hostWorkspace.clusterState.panes.map(pane => ({...pane}));
                    hostWorkspace.maximized = hostWorkspace.clusterState.maximized;
                }
                if (terminalWorkspace.clusterState) {
                    terminalWorkspace.layout = terminalWorkspace.clusterState.layout;
                    terminalWorkspace.panes = terminalWorkspace.clusterState.panes.map(pane => ({...pane}));
                    terminalWorkspace.maximized = terminalWorkspace.clusterState.maximized;
                }
            } else {
                useSingleHostWorkspaceState();
                useSingleTerminalWorkspaceState();
            }
            if (activeAdbPane && (nextClusterEnabled || isLocalWorkspaceWorker(activeAdbPane.workerId))) {
                const targetHost = workspaceHostForWorker(activeAdbPane.workerId);
                terminalWorkspace.layout = 'single';
                terminalWorkspace.maximized = null;
                terminalWorkspace.panes = [{
                    ...activeAdbPane,
                    // ADB identity is Worker + SN; host aliases are presentation only.
                    ...(targetHost ? {hostId: targetHost.id} : {}),
                }];
            }
            if (window.hostWorkspaceInitialized) renderHostWorkspace();
            if (window.terminalWorkspaceInitialized) renderTerminalWorkspace();
        }
        Object.assign(window,{setTerminalWorkspaceLayout,changeTerminalWorkspaceHost,refreshTerminalWorkspacePane,closeTerminalWorkspacePane,restoreHostTerminalWorkspacePane,maximizeTerminalWorkspacePane,applyHostWorkspaceScopeMode});

