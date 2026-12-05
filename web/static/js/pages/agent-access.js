// ==================== Agent 接入管理（2026-09-10 UI/交互整理） ====================
// 管理员创建一次性配对码并管理 Agent Service Token。原始 token 只在
// Agent 兑换配对码时返回一次，管理页只展示不敏感的 token 元数据。

let agentAccessLoaded = false;
let agentAccessScopesCache = null;
let agentAccessTokensCache = [];
let agentAccessReloadInFlight = false;
let agentAccessReloadQueued = false;
let agentAccessCreateSequence = 0;

const AGENT_ACCESS_DEFAULT_SCOPES = [
    'devices.read', 'devices.lease', 'devices.use_leased',
    'tests.execute', 'tests.cancel', 'jobs.read', 'reports.read',
    // 只读证据/分析链：默认勾选让 mint 出的
    // enrollment 能直接跑通 SKILL 文档化的 Redmine 工作流；写操作类
    // scope（devices.inventory 等）仍需手动勾选。
    'redmine.read', 'artifacts.read_own', 'apk.analyze_own', 'sdk.read',
];

const AGENT_ACCESS_SCOPE_LABELS = {
    'devices.read': '读取设备清单',
    'devices.lease': '租用与认领设备',
    'devices.use_leased': '操作已租用设备',
    'devices.inventory': '管理设备清单',
    'devices.database.read': '读取已获人工授权调试的应用数据库',
    'tests.execute': '启动测试任务',
    'tests.cancel': '取消自己的测试任务',
    'jobs.read': '读取任务状态与事件',
    'reports.read': '读取测试报告',
    'suites.read': '读取 Worker 测试套件文件',
    'redmine.read': '读取授权范围内的 Redmine 数据',
    'artifacts.read_own': '读取自己的证据与制品',
    'apk.analyze_own': '分析自己的 APK 制品',
    'sdk.read': '查询已配置的 SDK 源码',
    'knowledge.read': '检索 Android 背景知识',
    'build.read': '查看编译环境与配置',
    'build.execute': '创建与执行编译任务',
    'build.cancel': '取消自己的编译任务',
};

const AGENT_ACCESS_SCOPE_GROUPS = [
    {label: '设备与调试', prefixes: ['devices.']},
    {label: '测试与报告', prefixes: ['tests.', 'jobs.', 'reports.', 'suites.']},
    {label: '证据与分析', prefixes: ['redmine.', 'artifacts.', 'apk.', 'sdk.', 'knowledge.']},
    {label: '编译构建', prefixes: ['build.']},
    {label: '其他能力', prefixes: []},
];

function agentAccessScopeGroup(name) {
    return AGENT_ACCESS_SCOPE_GROUPS.find(group => group.prefixes.some(prefix => name.startsWith(prefix)))
        || AGENT_ACCESS_SCOPE_GROUPS[AGENT_ACCESS_SCOPE_GROUPS.length - 1];
}

function agentAccessPanelIsOpen() {
    const panel = document.getElementById('agent-access-panel');
    if (!panel) return false;
    // 状态判定不依赖 inline style（初始态来自 HTML 的
    // style="display:none"，toggle 后由 JS 改写）。computed style 同时
    // 覆盖"尚未触碰 inline style"与"已被 toggle"两种来源。
    if (panel.style.display === 'flex') return true;
    return getComputedStyle(panel).display !== 'none';
}

// 用户管理页三视图切换（用户列表 / Agent 接入 / SDK 配置）的唯一入口。
// 写操作视图（agent/sdk）读需管理员会话，服务端 require_elevated_admin
// 强制；切到「用户列表」恢复用户列表自动刷新。
async function usersViewSwitch(view) {
    const agentPanel = document.getElementById('agent-access-panel');
    const sdkPanel = document.getElementById('sdk-config-panel');
    const mainView = document.getElementById('users-main-view');
    if (!agentPanel || !mainView) return;
    if (view !== 'list' && !agentAccessIsAdmin() && !state.elevated) {
        const granted = window.requestElevatedAccess
            ? await window.requestElevatedAccess(view === 'sdk' ? '管理 SDK 配置' : '管理 Agent 接入')
            : false;
        if (!granted) return;
    }

    const visible = view !== 'list';
    agentPanel.style.display = view === 'agent' ? 'flex' : 'none';
    sdkPanel.style.display = view === 'sdk' ? 'flex' : 'none';
    mainView.style.display = visible ? 'none' : '';
    // 页签状态随 F5 刷新恢复（页面初始化经 runPageInitializers 读取）。
    try { window.gmsPrivateSessionStorage.setItem('gms_users_view', view); } catch (_error) {}
    // 左上角页面标题保持“👥 用户管理”不变：视图切换由下方
    // “用户列表 / Agent 接入 / SDK 配置”页签的 active 态表达，不重写标题。

    const usersTab = document.getElementById('users-list-tab');
    const agentTab = document.getElementById('agent-access-tab');
    const sdkTab = document.getElementById('sdk-config-tab');
    usersTab?.classList.toggle('active', view === 'list');
    agentTab?.classList.toggle('active', view === 'agent');
    sdkTab?.classList.toggle('active', view === 'sdk');
    usersTab?.setAttribute('aria-selected', String(view === 'list'));
    agentTab?.setAttribute('aria-selected', String(view === 'agent'));
    sdkTab?.setAttribute('aria-selected', String(view === 'sdk'));

    if (view === 'agent') {
        if (typeof stopUsersAutoRefresh === 'function') stopUsersAutoRefresh();
        agentAccessReload();
    } else if (view === 'sdk') {
        if (typeof stopUsersAutoRefresh === 'function') stopUsersAutoRefresh();
        sdkConfigLoadSources();
    } else if (typeof currentPage === 'undefined' || currentPage === 'users') {
        if (typeof loadUsersList === 'function') loadUsersList();
        if (typeof startUsersAutoRefresh === 'function') startUsersAutoRefresh();
    }
}

async function agentAccessToggle(show) {
    const target = (show === undefined ? !agentAccessPanelIsOpen() : Boolean(show)) ? 'agent' : 'list';
    return usersViewSwitch(target);
}

function agentAccessIsAdmin() {
    const user = state.currentUser || {};
    return user.role === 'admin' || user.is_admin === true;
}

function agentAccessEnsureVisibleForRole() {
    if (!state.authReady) return;
    const tabs = document.getElementById('users-view-tabs');
    // 入口对所有已登录用户可见；打开管理面板前仍要求管理员身份或
    // 当前会话已完成管理员验证，不能仅靠前端可见性放宽权限。
    if (tabs) tabs.style.display = 'flex';
}

async function agentAccessReload(button, {afterCurrent = false} = {}) {
    const container = document.getElementById('agent-access-tokens');
    const refreshButton = button || document.getElementById('agent-access-refresh');
    if (!container) return;
    // A close-triggered refresh must not be lost behind an older list request.
    if (agentAccessReloadInFlight) {
        if (afterCurrent) agentAccessReloadQueued = true;
        return;
    }
    if (refreshButton?.disabled) return;
    agentAccessReloadInFlight = true;
    if (refreshButton) {
        setActionButtonBusy(refreshButton, true, '刷新中');
    }
    if (!agentAccessLoaded) {
        container.innerHTML = '<tr><td colspan="11" class="agent-access-empty">正在加载接入凭据…</td></tr>';
    }
    try {
        const [tokensResp, scopesResp] = await Promise.all([
            apiCall('/api/auth/agent-tokens', 'GET', null, {silentToast: true}),
            agentAccessScopesCache
                ? Promise.resolve({scopes: agentAccessScopesCache})
                : apiCall('/api/auth/agent-scopes', 'GET', null, {silentToast: true}),
        ]);
        agentAccessScopesCache = agentAccessNormalizeScopes(scopesResp?.scopes);
        agentAccessTokensCache = Array.isArray(tokensResp?.tokens) ? tokensResp.tokens : [];
        agentAccessRenderScopeCheckboxes();
        agentAccessUpdateStats();
        agentAccessFilterTokens();
        agentAccessLoaded = true;
    } catch (error) {
        debugLog('[AgentAccess] load failed:', error);
        if (!agentAccessLoaded) {
            container.innerHTML = `<tr><td colspan="11" class="agent-access-empty">加载失败：${agentAccessEscape(error.message || '需要管理员会话')}</td></tr>`;
        } else {
            showToast(`Agent Token 刷新失败：${error.message}`, 'error');
        }
    } finally {
        if (refreshButton) {
            setActionButtonBusy(refreshButton, false);
        }
        agentAccessReloadInFlight = false;
        if (agentAccessReloadQueued) {
            agentAccessReloadQueued = false;
            void agentAccessReload();
        }
    }
}

function agentAccessNormalizeScopes(raw) {
    if (Array.isArray(raw)) {
        return raw.map(entry => {
            if (typeof entry === 'string') {
                return {name: entry, description: AGENT_ACCESS_SCOPE_LABELS[entry] || ''};
            }
            const name = entry?.name;
            return name ? {
                name,
                description: AGENT_ACCESS_SCOPE_LABELS[name] || entry.description || '',
            } : null;
        }).filter(Boolean);
    }
    if (raw && typeof raw === 'object') {
        return Object.entries(raw).map(([name, description]) => ({
            name,
            description: AGENT_ACCESS_SCOPE_LABELS[name] || String(description || ''),
        }));
    }
    return [];
}

function agentAccessRenderScopeCheckboxes() {
    const wrap = document.getElementById('agent-access-scopes');
    if (!wrap || !Array.isArray(agentAccessScopesCache)) return;
    const initialized = Boolean(wrap.querySelector('input'));
    const previousSelection = new Set(Array.from(
        wrap.querySelectorAll('input:checked'), input => input.value
    ));
    wrap.replaceChildren();
    const groups = new Map();
    AGENT_ACCESS_SCOPE_GROUPS.forEach(group => {
        const entries = agentAccessScopesCache.filter(scope => agentAccessScopeGroup(scope.name) === group);
        if (!entries.length) return;
        const section = document.createElement('section');
        section.className = 'agent-access-scope-group';
        const heading = document.createElement('h4');
        heading.textContent = group.label;
        const options = document.createElement('div');
        options.className = 'agent-access-scope-options';
        section.append(heading, options);
        wrap.appendChild(section);
        groups.set(group, options);
    });
    agentAccessScopesCache.forEach(scope => {
        const label = document.createElement('label');
        label.className = 'agent-access-scope-option';
        label.title = scope.description || scope.name;
        const input = document.createElement('input');
        input.type = 'checkbox';
        input.value = scope.name;
        input.className = 'agent-access-scope';
        input.checked = initialized
            ? previousSelection.has(scope.name)
            : AGENT_ACCESS_DEFAULT_SCOPES.includes(scope.name);
        const name = document.createElement('strong');
        name.textContent = scope.description || scope.name;
        const description = document.createElement('small');
        description.textContent = scope.name;
        label.append(input, name, description);
        groups.get(agentAccessScopeGroup(scope.name)).appendChild(label);
    });
}

function agentAccessSetScopeSelection(mode) {
    document.querySelectorAll('#agent-access-scopes input').forEach(input => {
        input.checked = mode === 'all'
            || (mode === 'default' && AGENT_ACCESS_DEFAULT_SCOPES.includes(input.value));
    });
}

function agentAccessUpdateTargetSummary() {
    const summary = document.getElementById('agent-access-target-summary');
    if (!summary) return;
    const descriptions = [['workers', 'Worker'], ['devices', '设备']].map(([id, label]) => {
        const value = document.getElementById('agent-access-' + id)?.value.trim() || '*';
        return value.split(',').some(part => part.trim() === '*')
            ? '全部 ' + label
            : `${value.split(',').filter(part => part.trim()).length} 个 ${label}`;
    });
    summary.textContent = descriptions.join(' · ');
}

function agentAccessToggleCreate(force) {
    const form = document.getElementById('agent-access-enroll-form');
    const toggle = document.getElementById('agent-access-create-toggle');
    if (!form) return;
    const modalId = 'agent-access-create-modal';
    const shouldOpen = force === undefined ? !ModalManager.isOpen(modalId) : Boolean(force);
    if (shouldOpen) {
        agentAccessCreateSequence += 1;
        agentAccessClearCode();
        form.hidden = false;
        document.getElementById('agent-access-create-actions').hidden = false;
        document.getElementById('agent-access-result-actions').hidden = true;
        document.getElementById('agent-access-create-title').textContent = '创建配对码';
        form.querySelectorAll('.agent-access-details').forEach(details => { details.open = true; });
        agentAccessUpdateTargetSummary();
        if (!agentAccessScopesCache) agentAccessReload();
        ModalManager.onClose(modalId, () => {
            agentAccessCreateSequence += 1;
            toggle?.setAttribute('aria-expanded', 'false');
            const generated = Boolean(document.getElementById('agent-access-code-result')?.textContent?.trim());
            agentAccessClearCode();
            // Tokens are issued when the target Agent redeems the code, not when it is generated.
            if (generated) void agentAccessReload(undefined, {afterCurrent: true});
        });
        toggle?.setAttribute('aria-expanded', 'true');
        ModalManager.open(modalId);
        document.querySelector('#agent-access-create-modal .modal-body').scrollTop = 0;
    } else {
        ModalManager.close(modalId);
    }
}

async function agentAccessCreateEnrollment() {
    const nameInput = document.getElementById('agent-access-name');
    const submit = document.getElementById('agent-access-create-submit');
    if (submit?.disabled || !ModalManager.isOpen('agent-access-create-modal')) return;
    const sequence = agentAccessCreateSequence;
    const name = nameInput?.value?.trim() || '';
    const workers = document.getElementById('agent-access-workers')?.value?.trim() || '*';
    const devices = document.getElementById('agent-access-devices')?.value?.trim() || '*';
    const days = Number(document.getElementById('agent-access-days')?.value || '90');
    const scopes = Array.from(
        document.querySelectorAll('#agent-access-scopes input:checked'), input => input.value
    );
    if (!name) {
        nameInput?.focus();
        showToast('请填写 Agent 标识名', 'warning');
        return;
    }
    if (!Number.isInteger(days) || days < 1 || days > 365) {
        showToast('Token 有效期需为 1–365 天', 'warning');
        return;
    }
    if (scopes.length === 0) {
        showToast('请至少选择一个授权范围', 'warning');
        return;
    }
    if (submit) {
        submit.disabled = true;
        submit.textContent = '生成中…';
    }
    try {
        const granted = window.requestElevatedAccess
            ? await window.requestElevatedAccess(`创建 Agent 配对码：${name}`)
            : false;
        if (!granted || sequence !== agentAccessCreateSequence || !ModalManager.isOpen('agent-access-create-modal')) return;
        const resp = await apiCall('/api/auth/agent-enrollment-codes', 'POST', {
            name,
            scopes,
            allowed_workers: workers,
            allowed_devices: devices,
            expires_days: days,
        }, {silentToast: true});
        if (sequence !== agentAccessCreateSequence || !ModalManager.isOpen('agent-access-create-modal')) return;
        const enrollment = resp.enrollment || {};
        const code = String(enrollment.code || '');
        if (!code) throw new Error('服务未返回配对码，请重试');
        const codeCard = document.getElementById('agent-access-code-card');
        const codeResult = document.getElementById('agent-access-code-result');
        if (codeResult) codeResult.textContent = code;
        const context = document.getElementById('agent-access-code-context');
        if (context) context.textContent = `${name} · ${scopes.length} 项权限 · 接入凭据 ${days} 天有效`;
        const expiry = document.getElementById('agent-access-code-expiry');
        if (expiry) expiry.textContent = enrollment.expires_at
            ? `有效至 ${agentAccessFormatDate(enrollment.expires_at)}，只能使用一次`
            : '5 分钟内有效，只能使用一次';
        document.getElementById('agent-access-enroll-form').hidden = true;
        document.getElementById('agent-access-create-actions').hidden = true;
        document.getElementById('agent-access-result-actions').hidden = false;
        document.getElementById('agent-access-create-title').textContent = '配对码已生成';
        if (codeCard) codeCard.hidden = false;
        if (nameInput) nameInput.value = '';
        showToast('配对码已生成，请立即复制到目标服务器', 'success');
        document.querySelector('#agent-access-create-modal .modal-body').scrollTop = 0;
        document.getElementById('agent-access-copy-code')?.focus({preventScroll: true});
    } catch (error) {
        debugLog('[AgentAccess] enrollment failed:', error);
        showToast(`配对码创建失败：${error.message}`, 'error');
    } finally {
        if (submit) {
            submit.disabled = false;
            submit.textContent = '生成配对码';
        }
    }
}

function agentAccessClearCode() {
    const card = document.getElementById('agent-access-code-card');
    if (card) card.hidden = true;
    const code = document.getElementById('agent-access-code-result');
    if (code) code.textContent = '';
}

function agentAccessDismissCode() {
    ModalManager.close('agent-access-create-modal');
}

async function agentAccessCopyEnrollmentCode() {
    const code = document.getElementById('agent-access-code-result')?.textContent?.trim();
    if (!code) {
        showToast('暂无可复制的配对码，请先生成', 'warning');
        return;
    }
    if (navigator.clipboard?.writeText) {
        try {
            await navigator.clipboard.writeText(code);
            showToast('配对码已复制', 'success');
            return;
        } catch (error) {
            // 权限被拒或焦点竞争：落到 execCommand 降级路径。
            debugLog('[AgentAccess] clipboard API failed:', error);
        }
    }
    // 降级复制：隐藏 textarea + execCommand，兼容无 Clipboard API 的
    // 环境（HTTP 非安全上下文、旧浏览器）。
    try {
        const helper = document.createElement('textarea');
        helper.value = code;
        helper.setAttribute('readonly', '');
        helper.style.position = 'fixed';
        helper.style.opacity = '0';
        document.body.appendChild(helper);
        helper.select();
        const copied = document.execCommand('copy');
        helper.remove();
        if (copied) {
            showToast('配对码已复制', 'success');
            return;
        }
        throw new Error('execCommand returned false');
    } catch (error) {
        debugLog('[AgentAccess] copy fallback failed:', error);
        showToast('复制失败，请手动选中配对码后按 Ctrl+C', 'warning');
    }
}

function agentAccessTokenStatus(token) {
    if (token.revoked_at) return 'revoked';
    const expiresAt = parseTimestampMillis(token.expires_at);
    if (Number.isFinite(expiresAt) && expiresAt <= Date.now()) return 'expired';
    return 'active';
}

function agentAccessUpdateStats() {
    const active = agentAccessTokensCache.filter(token => agentAccessTokenStatus(token) === 'active').length;
    const inactive = agentAccessTokensCache.length - active;
    const total = document.getElementById('agent-token-total-count');
    const activeCount = document.getElementById('agent-token-active-count');
    const inactiveCount = document.getElementById('agent-token-inactive-count');
    if (total) total.textContent = agentAccessTokensCache.length;
    if (activeCount) activeCount.textContent = active;
    if (inactiveCount) inactiveCount.textContent = inactive;
}

function agentAccessFilterTokens() {
    const query = (document.getElementById('agent-access-search')?.value || '').trim().toLowerCase();
    const status = document.getElementById('agent-access-status-filter')?.value || '';
    const tokens = agentAccessTokensCache.filter(token => {
        const tokenStatus = agentAccessTokenStatus(token);
        if (status === 'inactive' && tokenStatus === 'active') return false;
        if (status && status !== 'inactive' && tokenStatus !== status) return false;
        if (!query) return true;
        return [token.name, token.id, token.owner_user_id, token.allowed_workers, token.allowed_devices]
            .join(' ').toLowerCase().includes(query);
    });
    const count = document.getElementById('agent-access-list-count');
    if (count) count.textContent = `显示 ${tokens.length} / ${agentAccessTokensCache.length} 个凭据 · 原始 Token 不会再次显示`;
    agentAccessRenderTokens(tokens);
}

function agentAccessRenderTokens(tokens) {
    const container = document.getElementById('agent-access-tokens');
    if (!container) return;
    if (!Array.isArray(tokens) || tokens.length === 0) {
        const filtersActive = Boolean(
            document.getElementById('agent-access-search')?.value
            || document.getElementById('agent-access-status-filter')?.value
        );
        container.innerHTML = `<tr><td colspan="11" class="agent-access-empty">${filtersActive ? '没有匹配的接入凭据，请调整搜索或筛选条件。' : '尚无 Agent 接入。点击「创建配对码」，完成目标服务器的安装与配对。'}</td></tr>`;
        return;
    }
    const statusLabels = {active: '有效', expired: '已过期', revoked: '已吊销'};
    container.innerHTML = tokens.map(token => {
        const status = agentAccessTokenStatus(token);
        const scopes = Array.isArray(token.scopes)
            ? token.scopes
            : String(token.scopes || '').split(',').filter(Boolean);
        const scopesText = scopes.length ? scopes.join(', ') : '无授权范围';
        const groupLabels = [...new Set(scopes.map(scope => agentAccessScopeGroup(scope).label))];
        const workers = token.allowed_workers === '*' || !token.allowed_workers ? '全部 Worker' : token.allowed_workers;
        const devices = token.allowed_devices === '*' || !token.allowed_devices ? '全部设备' : token.allowed_devices;
        const revokeButton = status === 'active'
            ? `<button class="btn-xxs btn-danger" data-busy-size="plain" type="button" data-agent-token-id="${agentAccessEscape(token.id)}">吊销</button>`
            : '—';
        return `
            <tr>
                <td class="agent-token-cell-name" title="${agentAccessEscape(token.name || '')}"><strong>${agentAccessEscape(token.name || '未命名 Agent')}</strong></td>
                <td title="${agentAccessEscape(token.id || '')}"><code class="agent-token-id">${agentAccessEscape(token.id || '—')}</code></td>
                <td><span class="agent-token-status ui-status ${status === 'expired' ? 'is-warning' : status === 'revoked' ? '' : 'is-success'} ${status}">${statusLabels[status]}</span></td>
                <td title="${agentAccessEscape(scopesText)}"><button class="agent-token-scope-link" type="button" data-click="agentAccessShowScopes" data-a0="${agentAccessEscape(token.id)}">${scopes.length} 项权限</button></td>
                <td title="${agentAccessEscape(groupLabels.join(' · ') || '未授权')}">${agentAccessEscape(groupLabels.join(' · ') || '未授权')}</td>
                <td title="${agentAccessEscape(workers)}">${agentAccessEscape(workers)}</td>
                <td title="${agentAccessEscape(devices)}">${agentAccessEscape(devices)}</td>
                <td title="${agentAccessEscape(token.owner_user_id || '')}">${agentAccessEscape(token.owner_user_id || '—')}</td>
                <td title="${agentAccessEscape(agentAccessFormatDate(token.expires_at))}">${token.expires_at ? agentAccessFormatShortDate(token.expires_at) : '长期有效'}</td>
                <td title="${agentAccessEscape(agentAccessFormatDate(token.last_used_at))}">${token.last_used_at ? agentAccessFormatShortDate(token.last_used_at, true) : '尚未使用'}</td>
                <td>${revokeButton}</td>
            </tr>`;
    }).join('');
    container.querySelectorAll('[data-agent-token-id]').forEach(button => {
        button.addEventListener('click', () => agentAccessRevoke(button.dataset.agentTokenId, button));
    });
}

function agentAccessShowScopes(tokenId) {
    const token = agentAccessTokensCache.find(item => item.id === tokenId);
    if (!token) return;
    const body = document.getElementById('agent-access-token-scope-list');
    if (!body) return;
    const scopes = Array.isArray(token.scopes) ? token.scopes : String(token.scopes || '').split(',').filter(Boolean);
    body.replaceChildren();
    const identity = document.createElement('p');
    identity.className = 'agent-access-form-hint';
    identity.textContent = `${token.name || '未命名 Agent'} · ${token.id}`;
    body.appendChild(identity);
    const list = document.createElement('ul');
    list.className = 'agent-access-token-scope-list';
    scopes.forEach(scope => {
        const item = document.createElement('li');
        const name = document.createElement('span');
        name.textContent = AGENT_ACCESS_SCOPE_LABELS[scope] || scope;
        const code = document.createElement('code');
        code.textContent = scope;
        item.append(name, code);
        list.appendChild(item);
    });
    if (!scopes.length) list.textContent = '无授权范围';
    body.appendChild(list);
    ModalManager.open('agent-access-scopes-modal');
}

function agentAccessCloseScopes() {
    ModalManager.close('agent-access-scopes-modal');
}

function agentAccessFormatShortDate(value, includeTime = false) {
    const text = formatLocalTimestamp(value, {
        precision: includeTime ? 'minute' : 'date', fallback: '',
    });
    return text ? text.slice(includeTime ? 5 : 2) : '—';
}

function agentAccessFormatDate(value) {
    return formatLocalTimestamp(value, {precision: 'minute', fallback: '—'});
}

function agentAccessEscape(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
}

async function agentAccessRevoke(tokenId, button) {
    if (!tokenId) return;
    const token = agentAccessTokensCache.find(item => item.id === tokenId);
    const confirmed = await showConfirmDialog(
        '吊销 Agent Token',
        `确定吊销 ${token?.name || tokenId} 吗？该 Agent 将立即失去平台访问权。`
    );
    if (!confirmed) return;
    const granted = window.requestElevatedAccess
        ? await window.requestElevatedAccess(`吊销 Agent Token：${token?.name || tokenId}`)
        : false;
    if (!granted) return;
    if (button) {
        button.disabled = true;
        button.textContent = '吊销中…';
    }
    try {
        await apiCall(`/api/auth/agent-tokens/${encodeURIComponent(tokenId)}`, 'DELETE', null, {silentToast: true});
        showToast('Agent Token 已吊销', 'success');
        await agentAccessReload(undefined, {afterCurrent: true});
    } catch (error) {
        debugLog('[AgentAccess] revoke failed:', error);
        showToast(`吊销失败：${error.message}`, 'error');
        if (button) {
            button.disabled = false;
            button.textContent = '吊销';
        }
    }
}

document.addEventListener('DOMContentLoaded', () => {
    runAfterAuthReady(agentAccessEnsureVisibleForRole);
    window.addEventListener('gms:auth-ready', agentAccessEnsureVisibleForRole);
});
