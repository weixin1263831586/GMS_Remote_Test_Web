(() => {
    'use strict';

    const WORKSPACE_STORAGE_KEY = document.getElementById('console-view-tabs').dataset.collectionStateKey;
    let pendingWorkspace = null;
    let restoringWorkspace = false;

    // 每个控制台 tab 对应一个 session（终端、WebSocket、输入、历史日志各自独立），
    // 同一串口同一时刻只保留一个 session，重复“打开控制台”只会切换到已有 tab。
    const state = {
        ports: [],
        editingKey: '',
        sessions: [],
        sessionCounter: 0,
        activeKey: '',
        portsRequestGeneration: 0,
        portsRequestsInFlight: 0,
        refreshTimer: null,
        noticeTimer: null,
        activeView: 'ports',
        modalReturnFocus: null,
    };

    const $ = id => document.getElementById(id);

    async function api(path, options = {}) {
        const request = {...options, headers: {...(options.headers || {})}};
        if (request.body && typeof request.body !== 'string') {
            request.headers['Content-Type'] = 'application/json';
            request.body = JSON.stringify(request.body);
        }
        try {
            const payload = await window.GmsApi.requestJson(path, request);
            return payload.data || payload;
        } catch (error) {
            error.message = error.elevationDeclined ? '已取消管理员验证'
                : error.elevationRequired ? '管理员验证未完成，请重试'
                : friendlyError(error.message);
            throw error;
        }
    }

    function friendlyError(message) {
        if (/permission denied/i.test(message)) {
            return '权限不足：此操作需要 devices.inventory 权限（device_operator 或 admin 角色，或先完成管理员二次验证）';
        }
        return message;
    }

    function notice(message, type = '') {
        const resolvedType = type || 'info';
        try {
            if (window.parent && window.parent !== window && typeof window.parent.showToast === 'function') {
                window.parent.showToast(message, resolvedType);
                return;
            }
        } catch (_) {}
        const node = $('page-notice');
        node.textContent = message;
        node.className = `notice ${resolvedType}`;
        node.hidden = false;
        state.noticeTimer?.();
        state.noticeTimer = window.GmsResources.timeout(() => {
            state.noticeTimer = null;
            node.hidden = true;
        }, 4500);
    }

    function element(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined) node.textContent = text;
        return node;
    }

    function addMeta(container, label, value) {
        container.append(element('span', '', label), element('span', 'mono', value || '—'));
    }

    function addIdentityMeta(container, port) {
        // 稳定标识 + 可靠性合并为一行：徽标区分 by-id/usb-path（稳定）与
        // 裸 tty 名（临时节点），tooltip 保留完整提示，端口卡矮一行。
        const unstable = port.identity_stable === false;
        const value = element('span', 'mono', port.by_id || port.port_key);
        const toneCls = window.GmsStatusSemantics
            ? window.GmsStatusSemantics.verificationToneClass(unstable ? 'unstable' : 'verified')
            : '';
        const badge = element('span', `identity-badge ui-status${unstable ? ' unstable' : ''}${toneCls ? ' ' + toneCls : ''}`,
            unstable ? '临时节点' : '稳定');
        badge.title = unstable
            ? '只有易变的 tty 名称，重插后可能指向不同硬件，不能持久绑定'
            : 'by-id / usb-path 稳定标识，重插后绑定保持';
        value.append(badge);
        container.append(element('span', '', '稳定标识'), value);
    }

    function button(text, action, className = '') {
        const node = element('button', className, text);
        const name = {'打开控制台': 'terminal', '切换控制台': 'terminal', '编辑绑定': 'edit',
            '绑定': 'link', '启动采集': 'play', '停止采集': 'stop', '删除': 'trash'}[text];
        if (name) node.innerHTML = GmsUi.icon(name) + GmsUi.escape(text);
        node.type = 'button';
        node.addEventListener('click', action);
        return node;
    }

    function portTitle(port) {
        return port.binding?.label || port.devname || port.port_key;
    }

    function friendlySerialError(value) {
        const text = String(value || '');
        if (/Errno 5|Input\/output error|protocol error/i.test(text)) {
            return 'USB 串口通信异常：请重新插拔 FTDI 或更换 USB 端口，系统将自动重连';
        }
        return text;
    }

    function sessionByKey(portKey) {
        return state.sessions.find(session => session.portKey === portKey) || null;
    }

    function readWorkspace() {
        const initial = window.GmsWorkspaceTabs.initialCollection($('console-view-tabs'));
        return {portKeys: initial?.keys || [], activeView: initial?.view || 'ports', activeKey: initial?.activeKey || ''};
    }

    function persistWorkspace() {
        try {
            window.GmsPageRefresh.tabs.writeState(WORKSPACE_STORAGE_KEY, {
                portKeys: state.sessions.map(session => session.portKey),
                activeView: state.activeView,
                activeKey: state.activeKey,
            }, {session: true});
        } catch {
            // sessionStorage may be unavailable in an opaque embedded context.
        }
    }

    function renderPorts() {
        const list = $('ports-list');
        list.replaceChildren();
        if (!state.ports.length) {
            list.append(element('div', 'empty ui-empty-state', '未发现 ttyUSB/ttyACM 串口。插入 USB 转串口线后点击刷新。'));
            return;
        }
        state.ports.forEach(port => {
            const session = sessionByKey(port.port_key);
            const card = element('article', `port-card${session ? ' selected' : ''}`);
            const head = element('div', 'port-card-head');
            head.append(element('div', 'port-title', portTitle(port)));
            const portTone = window.GmsStatusSemantics
                ? window.GmsStatusSemantics.deviceToneClass(port.online ? 'online' : 'offline')
                : (port.online ? 'is-success' : '');
            head.append(element('span', `port-state ui-status ${port.online ? 'online' : 'offline'} ${portTone}`.trim(), port.online ? '在线' : '离线'));
            card.append(head);

            const meta = element('div', 'port-meta');
            // 硬件身份行按实际有值展示：离线绑定卡（list_ports 无设备
            // 节点、USB 字段为空）不再渲染整排 "—" 占位。
            if (port.devname) addMeta(meta, '设备节点', port.devname);
            addIdentityMeta(meta, port);
            const chipLine = [port.vendor_product, port.usb_vendor_name, port.usb_model_name, port.driver].filter(Boolean).join(' · ');
            if (chipLine) addMeta(meta, 'USB 芯片/驱动', chipLine);
            if (port.usb_serial) addMeta(meta, 'USB 序列号', port.usb_serial);
            if (port.usb_bus_node) addMeta(meta, 'USB 总线节点', port.usb_bus_node);
            addMeta(meta, '绑定设备', port.binding
                ? (port.binding.device_id
                    || (port.binding.note ? '未关联（见备注）' : '未关联（可补填）'))
                : '未绑定');
            addMeta(meta, '波特率', port.binding ? String(port.binding.baudrate) : '未绑定');
            addMeta(meta, '常驻采集', port.capture_enabled ? (port.capture_active ? '采集中' : '等待端口') : '关闭');
            addMeta(meta, '最近输出', formatLocalTimestamp(port.last_output_at, {fallback: '—'}));
            if (port.binding?.note) addMeta(meta, '备注', port.binding.note);
            card.append(meta);
            if (port.error) card.append(element('div', 'port-error', friendlySerialError(port.error)));

            const actions = element('div', 'port-actions');
            actions.append(button(port.binding ? '编辑绑定' : '绑定', () => openBinding(port)));
            const captureButton = () => button(
                port.capture_enabled ? '停止采集' : '启动采集',
                () => toggleCapture(port),
                port.capture_enabled ? 'capture-on' : ''
            );
            if (session) {
                actions.append(button('切换控制台', () => switchView('console', session.portKey), 'primary'));
                actions.append(captureButton());
            } else if (port.binding) {
                actions.append(button('打开控制台', () => openConsole(port), 'primary'));
                actions.append(captureButton());
            }
            if (!port.online && port.binding) {
                const removeBtn = button('删除', () => removeBinding(port.port_key), 'danger btn-danger');
                removeBtn.title = '删除离线串口绑定';
                actions.append(removeBtn);
            }
            card.append(actions);
            list.append(card);
        });
    }

    function switchView(view, portKey = '') {
        const target = view === 'console' ? sessionByKey(portKey) : null;
        if (view === 'console' && !target) return;
        state.activeView = view;
        state.activeKey = target ? target.portKey : '';
        window.GmsEmbeddedWorkspace?.activateView?.(target ? `console:${target.portKey}` : view);
        const isPorts = view === 'ports';
        $('ports-section').hidden = !isPorts;
        $('console-section').hidden = isPorts;
        $('ports-tab').classList.toggle('active', isPorts);
        $('ports-tab').setAttribute('aria-selected', String(isPorts));
        $('ports-tab').tabIndex = isPorts ? 0 : -1;
        state.sessions.forEach(session => {
            const active = session === target;
            session.tab.classList.toggle('active', active);
            session.tab.setAttribute('aria-selected', String(active));
            session.tab.tabIndex = active ? 0 : -1;
            session.pane.hidden = !active;
        });
        syncConsoleToolbar();
        renderPorts();
        if (target) {
            requestAnimationFrame(() => {
                target.fitAddon?.fit();
                target.terminal?.scrollToBottom();
            });
        }
        persistWorkspace();
    }

    async function loadPorts(silent = false, signal) {
        if (silent && state.portsRequestsInFlight > 0) return;
        const generation = ++state.portsRequestGeneration;
        state.portsRequestsInFlight += 1;
        if (!silent) {
            $('refresh-status').textContent = '';
            $('refresh-status').hidden = true;
        }
        try {
            const data = await api('/api/devices/console/ports', {signal});
            if (generation !== state.portsRequestGeneration) return;
            state.ports = data.ports || [];
            renderPorts();
            syncSessionHeadings();
            if (pendingWorkspace) {
                const saved = pendingWorkspace;
                pendingWorkspace = null;
                restoreWorkspace(saved);
            }
            $('refresh-status').textContent = '';
            $('refresh-status').hidden = true;
        } catch (error) {
            if (signal?.aborted || error.name === 'AbortError' || generation !== state.portsRequestGeneration) return;
            $('refresh-status').textContent = '刷新失败';
            $('refresh-status').hidden = false;
            if (!silent) notice(error.message, 'error');
        } finally {
            state.portsRequestsInFlight = Math.max(0, state.portsRequestsInFlight - 1);
        }
    }

    function syncPortAutoRefresh(visible) {
        if (!visible) {
            state.refreshTimer?.stop();
            state.refreshTimer = null;
        } else if (!state.refreshTimer) {
            state.refreshTimer = window.gmsStartPolling(signal => loadPorts(true, signal), {interval: 3000});
        }
    }

    const LOCAL_MANAGEMENT_SOURCES = new Set(['local', 'worker-heartbeat']);

    function isLocalManagementInventory(data) {
        if (typeof data?.is_local === 'boolean') return data.is_local;
        return LOCAL_MANAGEMENT_SOURCES.has(String(data?.source || '').trim());
    }

    async function loadBindingDeviceOptions(selectedDevice, editingKey, token) {
        const current = () => state.editingKey === editingKey && ModalLifecycle.isCurrentRequest($('binding-modal'), token);
        const select = $('binding-label');
        select.disabled = true;
        GmsUi.replaceSelectOptions(select, [new Option('正在加载设备…', '')]);
        try {
            const data = await api('/api/devices/management');
            if (!current()) return;
            const localInventory = isLocalManagementInventory(data);
            const devices = localInventory && Array.isArray(data.devices) ? data.devices : [];
            const options = new Map();
            devices.forEach(device => {
                const value = String(device.device_id || device.serial_no || '').trim();
                if (!value || options.has(value)) return;
                const serial = String(device.serial_no || device.serial || value).trim() || value;
                const option = GmsUi.deviceOption(value, serial,
                    GmsUi.deviceLabel(serial, device, value === serial ? [] : [value]));
                option.dataset.workerId = String(device.worker_id || '').trim();
                options.set(value, option);
            });
            const choices = [new Option(
                options.size ? '不关联设备（无法开机/未枚举的板卡）' : '未发现本机设备，可直接保存绑定',
                '',
            ), ...options.values()];
            if (selectedDevice && !options.has(selectedDevice)) {
                choices.push(GmsUi.deviceOption(selectedDevice, selectedDevice, selectedDevice, ' · 当前绑定'));
            }
            GmsUi.replaceSelectOptions(select, choices);
            select.value = selectedDevice || '';
            if (!localInventory && (data.is_local === false || data.source)) {
                notice('当前设备清单来自远端主机，不能与 Controller 本机串口绑定', 'error');
            }
        } catch (error) {
            if (!current()) return;
            const choices = [new Option('设备列表加载失败，可不关联设备直接保存', '')];
            if (selectedDevice) choices.push(GmsUi.deviceOption(selectedDevice, selectedDevice, selectedDevice, ' · 当前绑定'));
            GmsUi.replaceSelectOptions(select, choices);
            select.value = selectedDevice || '';
            notice(`设备列表加载失败：${error.message}`, 'error');
        } finally {
            if (current()) select.disabled = false;
        }
    }

    function openBinding(port) {
        if ($('binding-modal').hidden) state.modalReturnFocus = document.activeElement;
        const token = ModalLifecycle.beginRequest($('binding-modal'));
        state.editingKey = port.port_key;
        const binding = port.binding || {};
        $('binding-port').textContent = `${port.devname || '离线端口'} · ${port.port_key}`;
        loadBindingDeviceOptions(binding.device_id || binding.label || '', port.port_key, token);
        $('binding-note').value = binding.note || '';
        $('binding-baudrate').value = binding.baudrate || 1500000;
        $('binding-newline').value = binding.newline || 'cr';
        $('binding-capture').checked = port.binding ? Boolean(binding.capture_enabled) : true;
        $('delete-binding').hidden = !port.binding;
        $('binding-modal').hidden = false;
        $('binding-label').focus();
    }

    function closeBinding() {
        ModalLifecycle.invalidateRequests($('binding-modal'));
        $('binding-modal').hidden = true;
        state.editingKey = '';
        state.modalReturnFocus?.focus?.();
        state.modalReturnFocus = null;
    }

    async function saveBinding(event) {
        event.preventDefault();
        const key = state.editingKey;
        if (!key) return;
        const token = ModalLifecycle.requestToken($('binding-modal'));
        if (!ModalLifecycle.isCurrentRequest($('binding-modal'), token)) return;
        try {
            await api(`/api/devices/console/bindings/${encodeURIComponent(key)}`, {
                method: 'PUT',
                elevation: '保存串口绑定',
                shouldRetry: () => window.GmsEmbeddedWorkspace.isVisible()
                    && ModalLifecycle.isCurrentRequest($('binding-modal'), token),
                body: {
                    label: $('binding-label').value,
                    device_id: $('binding-label').value,
                    worker_id: $('binding-label').selectedOptions[0]?.dataset.workerId || '',
                    note: $('binding-note').value,
                    baudrate: Number($('binding-baudrate').value),
                    newline: $('binding-newline').value,
                    capture_enabled: $('binding-capture').checked,
                },
            });
            if (ModalLifecycle.isCurrentRequest($('binding-modal'), token)) closeBinding();
            notice('串口绑定已保存', 'success');
            await loadPorts(true);
        } catch (error) {
            notice(error.message, 'error');
        }
    }

    async function removeBinding(key, {token = null} = {}) {
        if (!key) return;
        const isModal = token !== null;
        if (!await GmsDialogs.confirm('删除串口绑定', '删除此串口绑定？历史日志不会自动删除。')) return;
        if (isModal && !ModalLifecycle.isCurrentRequest($('binding-modal'), token)) return;
        try {
            await api(`/api/devices/console/bindings/${encodeURIComponent(key)}`, {method: 'DELETE',
                elevation: '删除串口绑定',
                shouldRetry: () => window.GmsEmbeddedWorkspace.isVisible()
                    && (!isModal || ModalLifecycle.isCurrentRequest($('binding-modal'), token)),
            });
            if (isModal && ModalLifecycle.isCurrentRequest($('binding-modal'), token)) closeBinding();
            const session = sessionByKey(key);
            if (session) closeConsole(key);
            notice('串口绑定已删除', 'success');
            await loadPorts(true);
        } catch (error) {
            notice(error.message, 'error');
        }
    }

    async function deleteBinding() {
        const key = state.editingKey;
        if (!key) return;
        await removeBinding(key, {token: ModalLifecycle.requestToken($('binding-modal'))});
    }

    async function toggleCapture(port) {
        const operation = port.capture_enabled ? 'stop' : 'start';
        try {
            await api(`/api/devices/console/ports/${encodeURIComponent(port.port_key)}/capture/${operation}`, {method: 'POST',
                elevation: port.capture_enabled ? '停止串口采集' : '启动串口采集',
                shouldRetry: () => window.GmsEmbeddedWorkspace.isVisible(),
            });
            notice(port.capture_enabled ? '常驻采集已停止' : '常驻采集已启动', 'success');
            await loadPorts(true);
        } catch (error) {
            notice(error.message, 'error');
        }
    }

    function syncSessionHeading(session, port) {
        session.title = portTitle(port);
        // 标题/副标题行已删（信息在右侧栏设备信息里），只更新 Tab 标题
        // 与 header 操作区（激活会话）。
        const details = session.pane.querySelector('.console-info-grid');
        details.replaceChildren();
        for (const [label, value] of [
            ['绑定设备', port.binding?.label || port.binding?.device_id || '未关联'],
            ['串口节点', port.devname || '离线'],
            ['波特率', port.binding?.baudrate ?? '未配置'],
            ['回车格式', port.binding?.newline || '未配置'],
            ['芯片 / 驱动', [port.usb_vendor_name, port.usb_model_name, port.driver].filter(Boolean).join(' / ') || '未上报'],
            ['备注', port.binding?.note || '无'],
        ]) {
            details.append(element('dt', '', label), element('dd', '', String(value)));
        }
        const others = session.pane.querySelector('.console-other-list');
        others.replaceChildren();
        state.ports.filter(item => item.port_key !== session.portKey && item.binding).forEach(item => {
            const row = element('div', 'console-other-port');
            row.append(element('span', '', portTitle(item)), button('打开控制台', () => openConsole(item)));
            others.append(row);
        });
        if (!others.childElementCount) others.append(element('span', 'muted', '暂无其他已绑定串口'));
        const tabTitle = session.tab?.querySelector('.workspace-file-tab-label');
        const caption = `控制台${session.id}`;
        if (tabTitle && tabTitle.textContent !== caption) tabTitle.textContent = caption;
        if (!port.online) setSocketStatus(session, '串口离线', 'offline');
        else if (port.capture_active) setSocketStatus(session, '串口已打开', 'online');
        else if (session.socket?.readyState === WebSocket.OPEN) setSocketStatus(session, '等待串口', 'waiting');
        syncConsoleToolbar();
    }

    // 控制台操作区跟随激活 Tab：激活的是控制台会话时显示，按钮作用于
    // 该会话；激活本机串口列表时隐藏。状态胶囊取当前会话的实时状态。
    function activeConsoleSession() {
        if (state.activeView !== 'console') return null;
        return sessionByKey(state.activeKey);
    }

    function socketStatusMarkup(text, className) {
        return GmsUi.icon(className === 'online' ? 'check' : className === 'offline' ? 'close' : 'clock') + GmsUi.escape(text);
    }

    function socketStatusClassName(className) {
        const sem = window.GmsStatusSemantics;
        const tone = sem
            ? (className === 'waiting' ? sem.toneClass('warning') : sem.deviceToneClass(className))
            : (className === 'online' ? 'is-success' : className === 'waiting' ? 'is-warning' : '');
        return `socket-status status-pill ui-status ${className}${tone ? ` ${tone}` : ''}`;
    }

    function syncConsoleToolbar() {
        if (restoringWorkspace || pendingWorkspace) return;
        const toolbar = $('console-toolbar');
        if (!toolbar) return;
        const session = activeConsoleSession();
        toolbar.hidden = !session;
        // 刷新端口/更新时间是本机串口列表专属，控制台激活时让位给操作区。
        const portsActions = document.querySelector('.toolbar-actions');
        if (portsActions) portsActions.hidden = Boolean(session);
        if (!session) return;
        const mirror = $('console-socket-status');
        if (mirror) {
            const status = session.socketStatus || {text: '未连接', className: 'offline'};
            mirror.className = socketStatusClassName(status.className);
            mirror.innerHTML = socketStatusMarkup(status.text, status.className);
        }
        const pause = $('console-pause');
        if (pause) pause.textContent = session.paused ? '继续' : '暂停';
    }

    function setSocketStatus(session, text, className) {
        session.socketStatus = {text, className};
        if (session === activeConsoleSession()) syncConsoleToolbar();
    }

    function syncSessionHeadings() {
        state.sessions.forEach(session => {
            const port = state.ports.find(item => item.port_key === session.portKey);
            if (port) syncSessionHeading(session, port);
        });
    }

    function setWritable(session, writable, elevationRequired = false) {
        const pane = session.pane;
        pane.querySelector('.serial-elevate').hidden = !elevationRequired;
        pane.querySelector('.terminal-input').disabled = !writable;
        pane.querySelector('.send-input').disabled = !writable;
        pane.querySelector('.send-ctrl-c').disabled = !writable;
    }

    function rememberConsoleAction(session, label) {
        const list = session.pane.querySelector('.console-activity');
        list.querySelector('.empty')?.remove();
        const row = element('li');
        row.append(element('time', 'mono', formatLocalTimestamp(new Date(), {precision: 'time'})), element('span', '', label));
        list.prepend(row);
        while (list.children.length > 4) list.lastElementChild.remove();
    }

    function ensureTerminal(session) {
        if (session.terminal) return true;
        if (!window.GmsTerminalRuntime?.isAvailable()) {
            notice('终端渲染组件加载失败，请刷新页面重试', 'error');
            return false;
        }
        const output = session.pane.querySelector('.terminal-output');
        let initialized;
        try {
            initialized = window.GmsTerminalRuntime.create(output, {
                convertEol: true,
                cursorBlink: false,
                disableStdin: true,
                scrollback: 10000,
                theme: window.GmsTerminalRuntime.theme?.(),
            });
        } catch (error) {
            console.error('[Serial console] Terminal initialization failed:', error);
            notice('终端渲染组件初始化失败，请重试', 'error');
            return false;
        }
        const sessionScope = window.GmsResources.scope('serial:' + session.portKey);
        session.scope = sessionScope;
        const {terminal, fitAddon} = initialized;
        session.terminal = terminal;
        session.fitAddon = fitAddon;
        session.resizeObserver = sessionScope.resizeObserver(() => {
            if (state.activeView === 'console' && state.activeKey === session.portKey) fitAddon.fit();
        }, output);
        return true;
    }

    function clearTerminal(session) {
        if (session.terminal) session.terminal.reset();
        else session.pane.querySelector('.terminal-output').textContent = '';
    }

    function terminalText(session) {
        const output = session.pane.querySelector('.terminal-output');
        if (!session.terminal) return output.textContent;
        if (session.terminal.hasSelection()) return session.terminal.getSelection();
        session.terminal.selectAll();
        const text = session.terminal.getSelection();
        session.terminal.clearSelection();
        return text;
    }

    function appendOutput(session, text) {
        if (!text) return;
        if (session.paused) {
            session.pendingOutput += text;
            if (session.pendingOutput.length > 2_000_000) session.pendingOutput = session.pendingOutput.slice(-2_000_000);
            return;
        }
        if (session.terminal) {
            session.terminal.write(text);
            return;
        }
        const output = session.pane.querySelector('.terminal-output');
        output.textContent = `${output.textContent}${text}`.slice(-2_000_000);
        output.scrollTop = output.scrollHeight;
    }

    function connectSocket(session) {
        if (!window.gmsSocketSessionActive()) return;
        window.gmsCancelSocketReconnect(session.reconnectTimer);
        session.socketGeneration += 1;
        const generation = session.socketGeneration;
        if (session.socket) session.socket.close();
        setWritable(session, false);
        setSocketStatus(session, '连接中', 'waiting');
        const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
        const socket = window.gmsCreateSocket(`${protocol}//${location.host}/api/devices/console/ws/${encodeURIComponent(session.portKey)}`);
        session.socket = socket;
        session.scope?.socket(socket);
        socket.onopen = () => {
            if (generation !== session.socketGeneration || session.closed) return;
            setSocketStatus(session, '通道已连接', 'waiting');
            rememberConsoleAction(session, 'WebSocket 通道已连接');
        };
        let pendingAckBytes = 0;
        let ackFlushTimer = null;
        const ackUtf8Encoder = typeof TextEncoder !== 'undefined' ? new TextEncoder() : null;
        const flushSerialAck = () => {
            ackFlushTimer = null;
            if (pendingAckBytes <= 0) return;
            if (generation !== session.socketGeneration || session.closed) return;
            if (socket.readyState !== WebSocket.OPEN) return;
            const ackBytes = pendingAckBytes;
            pendingAckBytes = 0;
            try {
                socket.send(JSON.stringify({type: 'ack', bytes: ackBytes}));
            } catch {
                // Socket teardown handles cleanup.
            }
        };
        socket.onmessage = event => {
            if (generation !== session.socketGeneration || session.closed) return;
            let message;
            try { message = JSON.parse(event.data); } catch { return; }
            if (message.type === 'data' || message.type === 'backlog') {
                const payloadText = message.data || '';
                appendOutput(session, payloadText);
                if (message.type === 'data' && payloadText.length > 0) {
                    pendingAckBytes += ackUtf8Encoder
                        ? ackUtf8Encoder.encode(payloadText).length
                        : payloadText.length;
                    if (pendingAckBytes >= 16384) {
                        if (ackFlushTimer) {
                            ackFlushTimer();
                            ackFlushTimer = null;
                        }
                        flushSerialAck();
                    } else if (!ackFlushTimer) {
                        ackFlushTimer = window.GmsResources.timeout(flushSerialAck, 50);
                    }
                }
            }
            if (message.type === 'backlog') setWritable(session, Boolean(message.writable), Boolean(message.elevation_required));
            if (message.type === 'backlog') {
                const status = message.port_status || {};
                if (!status.device_online) setSocketStatus(session, '串口离线', 'offline');
                else if (status.capture_active) setSocketStatus(session, '串口已打开', 'online');
            }
            if (message.type === 'error') {
                if (message.elevation_required) setWritable(session, false, true);
                notice(friendlySerialError(message.error) || '串口操作失败', 'error');
            }
        };
        socket.onerror = () => {
            if (generation !== session.socketGeneration || session.closed) return;
            setWritable(session, false);
            setSocketStatus(session, '连接失败', 'offline');
        };
        socket.onclose = event => {
            if (generation !== session.socketGeneration || session.closed) return;
            session.socket = null;
            setWritable(session, false);
            setSocketStatus(session, event.code === 4404 ? '请先绑定' : '已断开', 'offline');
            if (window.gmsSocketCanReconnect(event.code)) {
                session.reconnectTimer = window.gmsScheduleSocketReconnect(() => connectSocket(session), 2000, session.scope);
            }
        };
    }

    async function elevateSerialInput(session) {
        if (session.closed || session.elevationPending) return;
        session.elevationPending = true;
        try {
            const granted = await window.GmsApi.requestElevation('串口交互写入');
            if (granted && !session.closed && window.GmsEmbeddedWorkspace.isVisible()) {
                connectSocket(session);
            }
        } catch (error) {
            if (error.name !== 'AbortError') notice(error.message, 'error');
        } finally {
            session.elevationPending = false;
        }
    }

    function sendInput(session, data, appendNewline) {
        if (!session.socket || session.socket.readyState !== WebSocket.OPEN) {
            setWritable(session, false);
            notice('串口尚未连接', 'error');
            return false;
        }
        try {
            session.socket.send(JSON.stringify({type: 'input', data, append_newline: appendNewline}));
            rememberConsoleAction(session, '已发送输入');
            return true;
        } catch (error) {
            setWritable(session, false);
            notice(`串口发送失败：${error.message}`, 'error');
            return false;
        }
    }

    function sendInputField(session) {
        const input = session.pane.querySelector('.terminal-input');
        if (sendInput(session, input.value, true)) input.value = '';
        input.focus();
    }

    async function loadHistory(session) {
        if (!session || session.closed) return;
        const portKey = session.portKey;
        const generation = ++session.historyGeneration;
        const dateSelect = session.pane.querySelector('.log-date');
        const selectedDate = dateSelect.value;
        const params = new URLSearchParams({tail: session.pane.querySelector('.log-tail').value});
        if (selectedDate) params.set('date', selectedDate);
        try {
            const data = await api(`/api/devices/console/ports/${encodeURIComponent(portKey)}/logs?${params}`);
            if (generation !== session.historyGeneration || session.closed) return;
            session.pane.querySelector('.history-output').textContent =
                data.content || data.capture_status?.hint || '暂无日志';
            const effectiveDate = selectedDate || data.date || '';
            dateSelect.replaceChildren(new Option('最新', ''));
            (data.available_dates || []).forEach(date => dateSelect.add(new Option(date, date)));
            if (selectedDate && (data.available_dates || []).includes(selectedDate)) dateSelect.value = selectedDate;
            dateSelect.dataset.effectiveDate = effectiveDate;
        } catch (error) {
            if (generation !== session.historyGeneration || session.closed) return;
            session.pane.querySelector('.history-output').textContent = `日志读取失败：${error.message}`;
        }
    }

    function downloadLog(session) {
        if (!session || session.closed) return;
        const params = new URLSearchParams();
        const dateSelect = session.pane.querySelector('.log-date');
        const date = dateSelect.value || dateSelect.dataset.effectiveDate;
        if (date) params.set('date', date);
        location.href = `/api/devices/console/ports/${encodeURIComponent(session.portKey)}/logs/download?${params}`;
    }

    async function clearLogs(session) {
        if (!session || session.closed) return;
        if (!await GmsDialogs.confirm('清空串口日志', {confirmLabel: '清空日志',
            sections: [{fields: [{label: '控制台', value: `${session.id}（${session.title}）`, fullWidth: true}]}],
            risks: ['全部历史日志将被清空，此操作不可恢复。']})) return;
        try {
            await api(`/api/devices/console/ports/${encodeURIComponent(session.portKey)}/logs`, {method: 'DELETE',
                elevation: '清空串口日志',
                shouldRetry: () => !session.closed && window.GmsEmbeddedWorkspace.isVisible(),
            });
            notice('串口日志已清空', 'success');
            await loadHistory(session);
        } catch (error) {
            notice(error.message, 'error');
        }
    }

    function renderConsoleTabs() {
        const tablist = $('console-view-tabs');
        const keys = new Set(state.sessions.map(session => session.portKey));
        tablist.querySelectorAll('.console-tab').forEach(node => {
            if (!keys.has(node.dataset.portKey)) node.remove();
        });
        const existing = new Map([...tablist.querySelectorAll('.console-tab')].map(tab => [tab.dataset.portKey, tab]));
        let anchor = $('ports-tab');
        state.sessions.forEach(session => {
            const tab = existing.get(session.portKey) || element('button', 'view-tab console-tab workspace-tab');
            tab.type = 'button';
            tab.setAttribute('role', 'tab');
            tab.dataset.portKey = session.portKey;
            tab.setAttribute('aria-controls', session.pane.id);
            const active = state.activeView === 'console' && state.activeKey === session.portKey;
            tab.classList.toggle('active', active);
            tab.setAttribute('aria-selected', String(active));
            tab.tabIndex = active ? 0 : -1;
            if (session.tab !== tab) {
                const {close} = window.GmsWorkspaceTabs.appendClosable(tab, {
                    label: `控制台${session.id}`,
                    title: '关闭控制台',
                    onClose: () => {
                        closeConsole(session.portKey);
                        return tablist.querySelector('[aria-selected="true"]');
                    },
                });
                close.classList.add('tab-close');
                tab.addEventListener('click', () => switchView('console', session.portKey));
                delete tab.dataset.collectionPending;
            }
            if (anchor.nextElementSibling !== tab) anchor.after(tab);
            anchor = tab;
            session.tab = tab;
            session.pane.hidden = !active;
        });
    }

    function buildConsolePane(session, port) {
        const pane = element('section', 'console-session');
        pane.dataset.portKey = session.portKey;
        pane.id = `console-pane-${session.id}`;
        pane.setAttribute('role', 'tabpanel');
        pane.hidden = true;
        pane.innerHTML = `
            <div class="console-layout ui-workspace-grid ui-workspace-grid--aside ui-workspace-grid--aside-persistent">
                <div class="terminal-column">
                    <div class="terminal-output terminal ui-terminal-content" tabindex="0" aria-label="串口输出"></div>
                    <div class="input-dock">
                        <div class="input-row">
                            <input class="terminal-input" type="text" autocomplete="off" placeholder="输入命令，按 Enter 发送">
                            <button class="send-input primary" type="button" data-busy-size="icon">${GmsUi.icon('play')}发送</button>
                            <button class="send-ctrl-c" type="button" data-busy-size="plain" title="发送 0x03">Ctrl+C</button>
                            <button class="serial-elevate" type="button" data-busy-size="plain" hidden>申请提权</button>
                        </div>
                    </div>
                </div>
                <aside class="console-sidebar ui-aside-stack ui-aside-stack--scroll" aria-label="串口辅助信息">
                    <section class="console-device-info ui-panel-frame ui-aside-card">
                        <div class="ui-panel-heading ui-panel-heading--table">${GmsUi.icon('device')}<strong>设备信息</strong></div>
                        <dl class="console-info-grid ui-aside-body"></dl>
                    </section>
                    <section class="console-operation-history ui-panel-frame ui-aside-card">
                        <div class="ui-panel-heading ui-panel-heading--table">${GmsUi.icon('clock')}<strong>本次操作</strong></div>
                        <ul class="console-activity ui-aside-body"><li class="empty ui-empty-state ui-empty-state--inline">尚无操作</li></ul>
                    </section>
                    <section class="history-column ui-panel-frame ui-aside-card ui-aside-card--fill">
                        <div class="history-head ui-log-toolbar ui-panel-heading ui-panel-heading--table">
                            <strong>历史日志</strong>
                            <button class="reload-log ui-control ui-control--dense" type="button" data-busy-size="short">刷新</button>
                        </div>
                        <div class="history-body ui-aside-body">
                            <label>日期<select class="log-date ui-control ui-control--dense"><option value="">最新</option></select></label>
                            <label>尾部行数<select class="log-tail ui-control ui-control--dense"><option>200</option><option selected>500</option><option>2000</option><option>10000</option></select></label>
                            <pre class="history-output ui-log-content">暂无日志</pre>
                            <div class="history-actions ui-log-actions">
                                <button class="download-log ui-control ui-control--dense" type="button" data-busy-size="icon">${GmsUi.icon('download')}下载</button>
                                <button class="clear-logs danger ui-control ui-control--dense" type="button" data-busy-size="icon">${GmsUi.icon('trash')}清空日志</button>
                            </div>
                        </div>
                    </section>
                    <section class="console-other-ports ui-panel-frame ui-aside-card">
                        <div class="ui-panel-heading ui-panel-heading--table">${GmsUi.icon('plug')}<strong>其他已绑定串口</strong></div>
                        <div class="console-other-list ui-aside-body"></div>
                    </section>
                </aside>
            </div>`;
        $('console-section').append(pane);
        session.pane = pane;
        syncSessionHeading(session, port);
        bindConsolePaneEvents(session);
    }

    function bindConsolePaneEvents(session) {
        const pane = session.pane;
        // 重连/暂停/清屏/复制/关闭已上移 header 操作区（#console-toolbar），
        // 按 data-console-action 委托绑定，统一作用于当前激活会话。
        pane.querySelector('.serial-elevate').addEventListener('click', () => elevateSerialInput(session));
        pane.querySelector('.send-input').addEventListener('click', () => sendInputField(session));
        pane.querySelector('.terminal-input').addEventListener('keydown', event => {
            if (event.key === 'Enter') { event.preventDefault(); sendInputField(session); }
        });
        pane.querySelector('.send-ctrl-c').addEventListener('click', () => sendInput(session, '\u0003', false));
        pane.querySelector('.reload-log').addEventListener('click', () => loadHistory(session));
        pane.querySelector('.log-date').addEventListener('change', () => loadHistory(session));
        pane.querySelector('.log-tail').addEventListener('change', () => loadHistory(session));
        pane.querySelector('.download-log').addEventListener('click', () => downloadLog(session));
        pane.querySelector('.clear-logs').addEventListener('click', () => clearLogs(session));
    }

    function createSession(port, render = true) {
        state.sessionCounter += 1;
        const session = {
            id: state.sessionCounter,
            portKey: port.port_key,
            title: portTitle(port),
            closed: false,
            socket: null,
            socketStatus: {text: '未连接', className: 'offline'},
            socketGeneration: 0,
            reconnectTimer: null,
            historyGeneration: 0,
            paused: false,
            pendingOutput: '',
            terminal: null,
            fitAddon: null,
            resizeObserver: null,
            tab: null,
            pane: null,
        };
        state.sessions.push(session);
        buildConsolePane(session, port);
        if (render) renderConsoleTabs();
        return session;
    }

    function openConsole(port) {
        const existing = sessionByKey(port.port_key);
        if (!existing) {
            const session = createSession(port);
            // 先切换视图让面板可见，再创建 xterm：在 display:none 的容器里
            // open/fit 会拿到 0 尺寸，渲染出默认 80x24 的“半屏”终端且不自愈。
            switchView('console', session.portKey);
            ensureTerminal(session);
            session.fitAddon?.fit();
            connectSocket(session);
            void loadHistory(session);
            return;
        }
        syncSessionHeading(existing, port);
        switchView('console', existing.portKey);
    }

    function closeConsole(portKey) {
        const session = sessionByKey(portKey);
        if (!session) return;
        session.closed = true;
        session.socketGeneration += 1;
        session.historyGeneration += 1;
        if (session.socket) session.socket.close();
        session.socket = null;
        window.gmsCancelSocketReconnect(session.reconnectTimer);
        session.scope?.dispose();
        session.terminal?.dispose();
        session.pane.remove();
        const index = state.sessions.indexOf(session);
        state.sessions = state.sessions.filter(item => item !== session);
        renderConsoleTabs();
        if (state.activeKey === portKey && state.activeView === 'console') {
            const next = state.sessions[index] || state.sessions[index - 1];
            if (next) switchView('console', next.portKey);
            else switchView('ports');
        } else {
            renderPorts();
        }
        persistWorkspace();
    }

    function restoreWorkspace(workspace = readWorkspace()) {
        restoringWorkspace = true;
        try {
            workspace.portKeys.forEach(portKey => {
                const port = state.ports.find(item => item.port_key === portKey && item.binding);
                if (port) createSession(port, false);
            });
            const target = workspace.activeView === 'console' && sessionByKey(workspace.activeKey);
            state.activeView = target ? 'console' : 'ports';
            state.activeKey = target ? target.portKey : '';
            renderConsoleTabs();
            $('console-restore-status')?.remove();
        } finally {
            restoringWorkspace = false;
        }
        // Commit the final selection once, before opening authorized sessions.
        switchView(state.activeView, state.activeKey);
        document.querySelectorAll('[data-collection-actions]').forEach(node => { node.inert = false; });
        window.GmsEmbeddedWorkspace.commitTabInteraction($('console-view-tabs'));
        state.sessions.forEach(session => {
            ensureTerminal(session);
            if (session === activeConsoleSession()) session.fitAddon?.fit();
            connectSocket(session);
            void loadHistory(session);
        });
    }

    function bindEvents() {
        $('ports-tab').addEventListener('click', () => switchView('ports'));
        $('refresh-ports').addEventListener('click', () => withActionButtonBusy($('refresh-ports'), '刷新中', () => loadPorts()));
        // header 控制台操作区：按钮作用于当前激活会话（data-console-action 分发）。
        const consoleToolbar = $('console-toolbar');
        consoleToolbar.addEventListener('click', async event => {
            const session = activeConsoleSession();
            if (!session) return;
            const action = event.target.closest('[data-console-action]')?.dataset.consoleAction;
            if (action === 'reconnect') connectSocket(session);
            else if (action === 'clear') clearTerminal(session);
            else if (action === 'copy') {
                try { await copyTextToClipboard(terminalText(session)); notice('控制台内容已复制', 'success'); }
                catch (error) { notice(`复制失败：${error.message}`, 'error'); }
            } else if (action === 'close') closeConsole(session.portKey);
            else if (action === 'pause') {
                session.paused = !session.paused;
                syncConsoleToolbar();
                if (!session.paused && session.pendingOutput) {
                    const pending = session.pendingOutput;
                    session.pendingOutput = '';
                    appendOutput(session, pending);
                }
            }
        });
        $('binding-form').addEventListener('submit', saveBinding);
        $('close-binding').addEventListener('click', closeBinding);
        $('cancel-binding').addEventListener('click', closeBinding);
        $('delete-binding').addEventListener('click', deleteBinding);
        $('binding-modal').addEventListener('click', event => { if (event.target === $('binding-modal')) closeBinding(); });
        window.GmsResources.listen(document, 'keydown', event => {
            if (event.key === 'Escape' && !$('binding-modal').hidden) closeBinding();
        });
        window.GmsResources.listen(window, 'gms:embedded-visibility', event => {
            syncPortAutoRefresh(event.detail?.visible !== false);
        });
        window.GmsResources.listen(window, 'beforeunload', () => {
            syncPortAutoRefresh(false);
            state.sessions.forEach(session => {
                session.closed = true;
                window.gmsCancelSocketReconnect(session.reconnectTimer);
                session.scope?.dispose();
                session.terminal?.dispose();
            });
        });
    }

    async function initialize() {
        bindEvents();
        const initialWorkspace = readWorkspace();
        if (initialWorkspace.portKeys.length) pendingWorkspace = initialWorkspace;
        else $('console-restore-status')?.remove();
        window.GmsEmbeddedWorkspace.markReady();
        await window.GmsEmbeddedWorkspace.trackInitialData(loadPorts());
        syncPortAutoRefresh(window.GmsEmbeddedWorkspace.isVisible());
    }

    initialize();
})();
