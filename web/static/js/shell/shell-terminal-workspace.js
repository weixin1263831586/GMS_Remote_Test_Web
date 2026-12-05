    // 动态加载 xterm.js（仅在访问终端页面时）
    function loadXTermScripts() {
        if (window.xtermLoadPromise) return window.xtermLoadPromise;
        if (window.xtermLoaded && typeof Terminal !== 'undefined' && typeof FitAddon !== 'undefined') {
            return Promise.resolve();
        }

        window.xtermLoadPromise = new Promise((resolve, reject) => {
            const script1 = document.createElement('script');
            script1.src = '/static/vendor/xterm/xterm.min.js';
            script1.onload = function() {
                const script2 = document.createElement('script');
                script2.src = '/static/vendor/xterm/xterm-addon-fit.min.js';
                script2.onload = function() {
                    window.xtermLoaded = true;
                    resolve();
                };
                script2.onerror = function(error) {
                    window.xtermLoadPromise = null;
                    reject(error);
                };
                document.head.appendChild(script2);
            };
            script1.onerror = function(error) {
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
        const terminalWorkspace = {layout:'single', panes:[], instances:new Map(), mountingPanes:new Map(), paneGenerations:new Map(), maximized:null, generation:0, clusterState:null, pendingAdbTarget:null};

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
                return {hostId};
            });
        }
        function saveTerminalWorkspace() {
            if(hostWorkspaceClusterEnabled)terminalWorkspace.clusterState=snapshotTerminalClusterState();
            const stateToSave=terminalWorkspace.clusterState||snapshotTerminalClusterState();
            window.gmsWritePrivateStorage('gms_terminal_workspace',JSON.stringify({layout:stateToSave.layout,panes:stateToSave.panes}));
        }
        function initializeTerminalWorkspaceState() {
            if (window.terminalWorkspaceInitialized) return;
            try {
                const saved=JSON.parse(window.gmsReadPrivateStorage('gms_terminal_workspace')||'{}');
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
                    ? {...currentPane,hostId:preferred.id}:{hostId:preferred.id};
            }
            renderTerminalWorkspace();
        }
        function disposeTerminalWorkspaceInstance(index) {
            const instance=terminalWorkspace.instances.get(index);if(!instance)return;
            instance.disposed=true;clearTerminalWorkspaceStartupTimer(instance);instance.resizeObserver?.disconnect();
            if(instance.socket){instance.socket.onclose=null;instance.socket.close();}
            if(instance.terminal){const oldTerminal=instance.terminal;setTimeout(()=>{try{oldTerminal.dispose();}catch(_){}},50);}
            terminalWorkspace.instances.delete(index);
        }
        function disposeTerminalWorkspace() {
            terminalWorkspace.generation+=1;
            [...terminalWorkspace.instances.keys()].forEach(disposeTerminalWorkspaceInstance);
            terminalWorkspace.mountingPanes.clear();
            terminalWorkspace.paneGenerations.clear();
        }
        // Compact terminal states share the desktop pane's one-row hierarchy.
        // Keep connection actions explicit so delegated controls remain auditable.
        function hostTerminalEmptyView(index, kind = 'connecting') {
            const variants = {
                connecting: {icon: 'refresh', title: '正在连接主机终端', hint: '正在建立 SSH 会话…'},
                adb: {icon: 'refresh', title: '正在打开 ADB Shell', hint: '正在等待设备 Shell 就绪…'},
                on_demand: {icon: 'monitor', title: '终端尚未连接', hint: '当前主机已就绪，可按需建立终端连接。', button: '连接此终端'},
                no_host: {icon: 'monitor', title: '暂无可用主机', hint: '请先在主机集群中接入可用主机。'},
                offline: {icon: 'warning', title: '主机不可用', hint: '当前主机离线，请检查主机状态。'},
                invalid: {icon: 'warning', title: 'ADB Shell 目标无效', hint: '设备序列号无效，无法连接。'},
                error: {icon: 'warning', title: '终端加载失败', hint: 'xterm.js 加载失败，请重试。', button: '重新连接'},
                authorization: {icon: 'lock', title: '需要管理员认证', hint: '完成提权后才能连接主机终端。', button: '重新尝试连接'},
            };
            const view = variants[kind] || variants.connecting;
            const action = view.button
                ? `<button type="button" class="btn-xs host-terminal-connect-button host-pane-connect-button" data-click="refreshTerminalWorkspacePane" data-a0="${index}"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#link"></use></svg>${view.button}</button>`
                : '';
            return `<div class="host-workspace-empty host-pane-placeholder host-terminal-placeholder host-terminal-placeholder-${kind}${['connecting', 'adb'].includes(kind) ? ' host-pane-placeholder-busy' : ''}">
                <div class="host-terminal-placeholder-content host-pane-placeholder-content">
                    <span class="host-terminal-placeholder-icon host-pane-placeholder-icon" aria-hidden="true"><svg class="ui-icon"><use href="/static/icons/ui.svg#${view.icon}"></use></svg></span>
                    <strong class="host-terminal-placeholder-title host-pane-placeholder-title">${view.title}</strong>
                    <span class="host-terminal-placeholder-hint host-pane-placeholder-hint">${view.hint}</span>
                    ${action}
                </div>
            </div>`;
        }

        function renderTerminalWorkspace() {
            const grid=document.getElementById('terminal-workspace-grid'); if(!grid)return;
            normalizeTerminalWorkspace(); saveTerminalWorkspace();
            // Keep existing terminal sessions alive when the layout hasn't
            // changed. Matches renderHostWorkspace: switching away no longer
            // disposes instances, so revisiting should reuse them.
            const signature=terminalWorkspaceRenderSignature();
            if(terminalWorkspace.renderedSignature===signature && grid.children.length) {
                // A hidden-page mount stops after xterm finishes loading. On
                // return, resume panes that never produced a live instance;
                // refreshTerminalWorkspacePane invalidates any older pending
                // mount so duplicate WebSockets cannot be created.
                if(currentPage==='terminal') terminalWorkspace.panes.forEach((pane,index)=>{
                    const status=document.getElementById(`terminal-workspace-status-${index}`)?.textContent;
                    if(!terminalWorkspace.instances.has(index)&&!terminalWorkspace.mountingPanes.has(index)&&(status==='准备中'||status==='正在加载终端…')) {
                        refreshTerminalWorkspacePane(index);
                    }
                });
                setHostWorkspaceSurfaceReady('terminal',true);
                return;
            }
            // Workspace-context/host-directory updates may legitimately alter
            // only the host metadata while an ADB session is opening. A full
            // render would dispose the live WebSocket before terminal_connect
            // is sent. Keep the mounted one-shot ADB target alive when its
            // device identity is unchanged; a real device/layout change still
            // takes the normal teardown path below.
            const activeAdbInstance = terminalWorkspace.instances.get(0);
            const activeAdbPane = terminalWorkspace.panes[0];
            const pendingAdb = terminalWorkspace.pendingAdbTarget;
            if (grid.children.length && terminalWorkspace.layout === 'single'
                    && pendingAdb?.serialNo === activeAdbPane?.serialNo
                    && pendingAdb?.workerId === activeAdbPane?.workerId
                    && (!activeAdbInstance || (
                        activeAdbInstance.mode === 'adb'
                        && activeAdbInstance.serialNo === pendingAdb.serialNo
                        && activeAdbInstance.workerId === pendingAdb.workerId
                    ) || terminalWorkspace.mountingPanes.has(0))
                    && activeAdbPane?.mode === 'adb') {
                // xterm loading happens before the instance is registered.
                // Keep the already-mounted ADB DOM/socket lifecycle intact
                // during that gap as well.
                terminalWorkspace.renderedSignature=signature;
                refreshTerminalWorkspaceHostSelectors();
                setHostWorkspaceSurfaceReady('terminal',true);
                return;
            }
            if (grid.children.length && terminalWorkspace.layout === 'single'
                    && activeAdbInstance?.mode === 'adb'
                    && !activeAdbInstance.disposed
                    && activeAdbPane?.mode === 'adb'
                    && activeAdbPane.serialNo === activeAdbInstance.serialNo
                    && activeAdbPane.workerId === activeAdbInstance.workerId) {
                terminalWorkspace.renderedSignature=signature;
                refreshTerminalWorkspaceHostSelectors();
                setHostWorkspaceSurfaceReady('terminal',true);
                return;
            }
            terminalWorkspace.renderedSignature=signature;
            disposeTerminalWorkspace();
            grid.className=`host-workspace-grid layout-${terminalWorkspace.layout}${terminalWorkspace.maximized!==null?' pane-maximized':''}`;
            document.querySelectorAll('[data-terminal-layout]').forEach(b=>b.classList.toggle('active',b.dataset.terminalLayout===terminalWorkspace.layout));
            grid.innerHTML=terminalWorkspace.panes.map((p,i)=>{
                const host=desktopHosts.find(item=>item.id===p.hostId);
                const hostName=host?.name||'请选择主机';
                return `<section class="host-workspace-pane ui-workspace-panel${terminalWorkspace.maximized===i?' maximized':''}" data-terminal-pane="${i}" aria-label="终端 ${i+1}">
                    <div class="host-workspace-pane-header host-terminal-pane-header ui-workspace-toolbar ui-workspace-divider">
                        <div class="host-terminal-identity host-pane-identity">
                            <span class="host-pane-label" data-terminal-pane-mode-label><span class="host-pane-label-icon" aria-hidden="true">🐧</span> <span>终端</span></span>
                            <span class="host-terminal-single-name host-pane-single-name" title="${escapeHtml(hostName)}">${escapeHtml(hostName)}</span>
                            <select class="host-terminal-select host-pane-select" data-multi-host-control aria-label="主机" data-change="changeTerminalWorkspaceHost" data-a0="${i}" data-r1="value">${hostWorkspaceHostOptions(p.hostId,terminalWorkspace.panes,i)}</select>
                        </div>
                        <span class="host-workspace-pane-status host-terminal-status host-pane-status" id="terminal-workspace-status-${i}" role="status" aria-live="polite" title="终端连接状态">准备中</span>
                        <div class="host-terminal-pane-actions host-pane-actions">
                            <button data-terminal-pane-host-mode class="btn-xs host-terminal-return-button" type="button" data-click="restoreHostTerminalWorkspacePane" data-a0="${i}" title="关闭当前 ADB Shell，返回这台主机的 SSH 终端" style="${p.mode==='adb'?'':'display:none'}"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#back"></use></svg>主机终端</button>
                            <button class="btn-xs host-workspace-refresh-btn host-terminal-icon-button host-pane-icon-button ui-icon-button ui-icon-button--dense" type="button" data-click="refreshTerminalWorkspacePane" data-a0="${i}" title="重新连接终端" aria-label="重新连接终端 ${i+1}"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#refresh"></use></svg></button>
                            <button class="btn-xs host-terminal-icon-button host-pane-icon-button ui-icon-button ui-icon-button--dense" data-multi-host-control type="button" data-click="maximizeTerminalWorkspacePane" data-a0="${i}" title="${terminalWorkspace.maximized===i?'恢复多屏布局':'聚焦当前终端'}" aria-label="${terminalWorkspace.maximized===i?'恢复多屏布局':'聚焦终端 '+(i+1)}"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#layout"></use></svg></button>
                        </div>
                    </div>
                    <div class="host-workspace-pane-body" id="terminal-workspace-body-${i}">${hostTerminalEmptyView(i,p.mode==='adb'?'adb':'connecting')}</div>
                </section>`;
            }).join('');
            const singleHostModeButton=document.getElementById('terminal-workspace-host-mode-btn');
            if(singleHostModeButton)singleHostModeButton.style.display=terminalWorkspace.panes[0]?.mode==='adb'?'':'none';
            const generation=terminalWorkspace.generation;
            const autoMountIndex=terminalWorkspace.maximized??0;
            terminalWorkspace.panes.forEach((p,i)=>{
                const host=desktopHosts.find(item=>item.id===p.hostId);
                if(i!==autoMountIndex&&host&&!host.offline){
                    const body=document.getElementById(`terminal-workspace-body-${i}`);
                    if(body)body.innerHTML=hostTerminalEmptyView(i,'on_demand');
                    terminalWorkspaceStatus(i,'按需连接');
                    return;
                }
                mountTerminalWorkspacePane(i,p,generation);
            });
            setHostWorkspaceSurfaceReady('terminal',true);
        }
        function terminalWorkspaceStatus(i,text,ok=false){
            const color=ok?'var(--success-color)':'var(--text-secondary)';
            const e=document.getElementById(`terminal-workspace-status-${i}`);
            if(e){
                e.textContent=text;
                e.title=text;
                e.style.color=color;
                e.classList.toggle('is-connected',ok);
                e.classList.toggle('is-pending',!ok && /正在|准备中|按需|等待/.test(text));
                e.classList.toggle('is-error',!ok && /失败|离线|错误|断开|无效/.test(text));
            }
            const singleStatus=document.getElementById('terminal-workspace-status-single');
            if(singleStatus&&i===0){singleStatus.textContent=text;singleStatus.style.color=color;}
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

        async function mountTerminalWorkspacePane(index,pane,generation,paneGeneration=terminalWorkspace.paneGenerations.get(index)||0) {
            const body=document.getElementById(`terminal-workspace-body-${index}`),host=desktopHosts.find(h=>h.id===pane.hostId); if(!body)return;
            if(!host){body.innerHTML=hostTerminalEmptyView(index,'no_host');terminalWorkspaceStatus(index,'空闲');return;}
            if(host.offline){body.innerHTML=hostTerminalEmptyView(index,'offline');terminalWorkspaceStatus(index,'离线');return;}
            const terminalMode=pane.mode==='adb'?'adb':'ssh',serialNo=String(pane.serialNo||'').trim();
            if(terminalMode==='adb'&&!serialNo){body.innerHTML=hostTerminalEmptyView(index,'invalid');terminalWorkspaceStatus(index,'连接失败');return;}
            const mountToken={generation,paneGeneration};
            const pendingMount=terminalWorkspace.mountingPanes.get(index);
            if(pendingMount&&pendingMount.generation===generation&&pendingMount.paneGeneration===paneGeneration)return;
            terminalWorkspace.mountingPanes.set(index,mountToken);
            terminalWorkspaceStatus(index,terminalMode==='adb'?'正在打开 ADB Shell…':'正在加载终端…');
            const mountIsCurrent = () => generation === terminalWorkspace.generation
                && paneGeneration === (terminalWorkspace.paneGenerations.get(index) || 0)
                && terminalWorkspace.mountingPanes.get(index) === mountToken
                && currentPage === 'terminal'
                && body.isConnected;
            try {
                await loadXTermScripts();
                if (!mountIsCurrent()) return;
                // A pane can be replaced while an administrator answers the prompt.
                const granted = await ensureTerminalElevation(false, '打开主机终端', '主机终端');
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
                }
                return;
            } finally {
                if (terminalWorkspace.mountingPanes.get(index) === mountToken) {
                    terminalWorkspace.mountingPanes.delete(index);
                }
            }
            const el=document.createElement('div');el.className='host-workspace-terminal ui-terminal-content';body.replaceChildren(el);
            const term=new Terminal({cursorBlink:true,fontSize:13,fontFamily:getComputedStyle(document.documentElement).getPropertyValue('--ui-type-font-terminal').trim(),theme:createTerminalTheme(),scrollback:2000,termName:'xterm-256color'});
            const mount = document.createElement('div');
            mount.className = 'ui-terminal-mount';
            el.appendChild(mount);
            const fit=new FitAddon.FitAddon();term.loadAddon(fit);term.open(mount);fit.fit();
            const workerId=pane.workerId||host.worker_id||(host.id==='default'?workspaceLocalWorkerId():'');
            const instance={type:'terminal',mode:terminalMode,paneIndex:index,hostId:host.id,workerId,serialNo,terminal:term,fit,socket:null,resizeObserver:null,disposed:false,initialData:'',shellReady:false,startupFailed:false,startupFailureStatus:'',startupTimer:null,lastResizeCols:0,lastResizeRows:0};terminalWorkspace.instances.set(index,instance);
            const parts=String(host.connection||'').split('@'),user=parts.shift()||'',address=parts.join('@');
            el.addEventListener('dragover', event => {
                event.preventDefault();
                el.style.outline = '2px dashed var(--primary-color)';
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
            const protocol=location.protocol==='https:'?'wss:':'ws:',socket=new WebSocket(`${protocol}//${location.host}/api/system/websocket/terminal_workspace_${index}_${Date.now()}_${Math.random().toString(36).slice(2)}`);instance.socket=socket;
            // ADB 启动时宿主 Shell 会依次回显 clear 和 adb shell 命令。
            // 状态栏已经提供连接反馈，终端画布等设备提示符就绪后再一次性显示，
            // 避免“加载文字 -> 清屏 -> 宿主输出 -> 再清屏”的闪烁。
            if(terminalMode!=='adb')term.writeln(`\x1b[33m⏳ 正在连接 ${user}@${address}...\x1b[0m`);
            term.onData(input=>{if(!instance.startupFailed&&socket.readyState===WebSocket.OPEN)socket.send(JSON.stringify({type:'terminal_input',input}));});
            let suppressPasteUntil=0;
            const sendInput=input=>{if(instance.startupFailed||socket.readyState!==WebSocket.OPEN)return false;socket.send(JSON.stringify({type:'terminal_input',input}));return true;};
            const pasteText=text=>sendInput(String(text||'').replace(/\r\n/g,'\n').replace(/\r/g,'\n'));
            const pasteClipboard=async()=>{try{if(navigator.clipboard?.readText)pasteText(await navigator.clipboard.readText());}catch(error){console.debug('[Terminal workspace] clipboard read failed',error);}finally{term.focus();}};
            term.attachCustomKeyEventHandler(event=>{if(event.type!=='keydown')return true;const key=event.key.length===1?event.key.toLowerCase():event.key,isCtrl=event.ctrlKey&&!event.altKey&&!event.metaKey;if(isCtrl&&key==='c'){if(term.hasSelection()){const text=term.getSelection();navigator.clipboard?.writeText(text);term.clearSelection();term.focus();}else sendInput('\x03');return false;}if(isCtrl&&key==='v'){suppressPasteUntil=Date.now()+500;pasteClipboard();return false;}if(isCtrl&&/^[a-z]$/.test(key)){sendInput(String.fromCharCode(key.charCodeAt(0)-96));return false;}return true;});
            el.addEventListener('click',()=>term.focus());
            el.addEventListener('paste',event=>{if(Date.now()<suppressPasteUntil){event.preventDefault();event.stopPropagation();return;}const text=event.clipboardData?.getData('text/plain');if(text){event.preventDefault();event.stopPropagation();pasteText(text);term.focus();}},true);
            el.addEventListener('contextmenu',event=>{if(navigator.clipboard?.readText){event.preventDefault();event.stopPropagation();pasteClipboard();}});
            socket.onopen=()=>{if(!instance.disposed)socket.send(JSON.stringify({type:'terminal_connect',mode:terminalMode,worker_id:workerId,...(terminalMode==='adb'?{serial_no:serialNo}:{})}));};
            socket.onmessage=e=>{if(instance.disposed)return;try{const m=JSON.parse(e.data);if(m.type==='terminal_data')writeTerminalWorkspaceData(instance,m.data||'');else if(m.type==='terminal_connected'){if(terminalMode==='adb'){terminalWorkspaceStatus(index,'正在进入 ADB Shell…');clearTerminalWorkspaceStartupTimer(instance);if(!instance.shellReady)instance.startupTimer=setTimeout(()=>failTerminalWorkspaceStartup(instance,'ADB Shell 启动超时'),15000);}else{terminalWorkspaceStatus(index,`${user}@${address}`,true);}setTimeout(()=>resizeTerminalWorkspace(instance),0);}else if(m.type==='terminal_error'||m.type==='error'){clearTerminalWorkspaceStartupTimer(instance);const error=m.error||m.message||'连接失败';if(terminalMode==='adb'&&!m.elevation_required&&!m.credential_required){failTerminalWorkspaceStartup(instance,'ADB Shell 连接失败',error);return;}term.writeln(`\r\n\x1b[31m${error}\x1b[0m`);if(m.elevation_required){terminalWorkspaceStatus(index,'等待管理员认证');recoverTerminalElevation(instance,'重新连接主机终端',()=>refreshTerminalWorkspacePane(index));}else if(m.credential_required&&m.device_host&&typeof showDevicePasswordModal==='function'){terminalWorkspaceStatus(index,'等待 SSH 凭据');showDevicePasswordModal(m.device_host,'terminal',()=>refreshTerminalWorkspacePane(index));}else{terminalWorkspaceStatus(index,'连接失败');}}}catch(_){}};
            socket.onclose=()=>{if(!instance.disposed){clearTerminalWorkspaceStartupTimer(instance);if(instance.startupFailed){terminalWorkspaceStatus(index,instance.startupFailureStatus||'ADB Shell 启动失败');return;}term.writeln('\r\n\x1b[31m⚠️ 连接已断开\x1b[0m');terminalWorkspaceStatus(index,'已断开');}};
            socket.onerror=()=>{if(!instance.disposed)terminalWorkspaceStatus(index,instance.startupFailed?(instance.startupFailureStatus||'ADB Shell 启动失败'):'连接错误');};instance.resizeObserver=new ResizeObserver(()=>resizeTerminalWorkspace(instance));instance.resizeObserver.observe(body);
        }
        function clearTerminalWorkspaceStartupTimer(instance){
            if(instance?.startupTimer){clearTimeout(instance.startupTimer);instance.startupTimer=null;}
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
        function terminalWorkspaceRenderSignature(){return JSON.stringify({layout:terminalWorkspace.layout,panes:terminalWorkspace.panes,maximized:terminalWorkspace.maximized});}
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
            saveTerminalWorkspace();
            terminalWorkspace.renderedSignature=terminalWorkspaceRenderSignature();
            terminalWorkspace.panes.forEach((item,paneIndex)=>{
                const paneSelect=document.querySelector(`[data-terminal-pane="${paneIndex}"] select[aria-label="主机"]`);
                if(paneSelect)paneSelect.innerHTML=hostWorkspaceHostOptions(item.hostId,terminalWorkspace.panes,paneIndex);
            });
            refreshTerminalWorkspacePane(i);
        }
        function refreshTerminalWorkspacePane(i){
            const pane=terminalWorkspace.panes[i],body=document.getElementById(`terminal-workspace-body-${i}`);if(!pane||!body)return;
            disposeTerminalWorkspaceInstance(i);
            const paneGeneration=(terminalWorkspace.paneGenerations.get(i)||0)+1;terminalWorkspace.paneGenerations.set(i,paneGeneration);
            body.replaceChildren();
            terminalWorkspaceStatus(i,'正在刷新…');
            mountTerminalWorkspacePane(i,pane,terminalWorkspace.generation,paneGeneration);
        }
        function restoreHostTerminalWorkspacePane(i){
            const pane=terminalWorkspace.panes[i];if(!pane||pane.mode!=='adb')return;
            terminalWorkspace.panes[i]={hostId:pane.hostId};
            saveTerminalWorkspace();
            // Only reconnect the selected pane. Other terminals in a multi-pane
            // layout must keep their PTY/WebSocket sessions alive.
            terminalWorkspace.renderedSignature=terminalWorkspaceRenderSignature();
            const paneRoot=document.querySelector(`[data-terminal-pane="${i}"]`);
            const hostModeButton=paneRoot?.querySelector('[data-terminal-pane-host-mode]');
            if(hostModeButton)hostModeButton.style.display='none';
            const singleHostModeButton=document.getElementById('terminal-workspace-host-mode-btn');
            if(singleHostModeButton&&i===0)singleHostModeButton.style.display='none';
            refreshTerminalWorkspacePane(i);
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
                    // Preserve the pane identity while its WebSocket is
                    // mounting; changing hostId here changes the render
                    // signature and tears down the pending ADB connection.
                    ...(targetHost && !terminalWorkspace.instances.has(0)
                        && !terminalWorkspace.mountingPanes.has(0)
                        ? {hostId: targetHost.id} : {}),
                }];
            }
            if (window.hostWorkspaceInitialized) renderHostWorkspace();
            if (window.terminalWorkspaceInitialized) renderTerminalWorkspace();
        }
        Object.assign(window,{setTerminalWorkspaceLayout,changeTerminalWorkspaceHost,refreshTerminalWorkspacePane,restoreHostTerminalWorkspacePane,maximizeTerminalWorkspacePane,applyHostWorkspaceScopeMode});

