export function renderAuthGate(setupRequired = false) {
    setupRequired = Boolean(setupRequired || state.authSetupRequired);
    const gate = document.getElementById('auth-gate');
    if (!gate) return;
    // 用户手动关闭后仍处于未认证状态：后台轮询/初始化请求的 401 静默
    // 跳过（避免刚关掉就被弹回），只有主动操作会清除 dismissed 再弹出。
    if (!setupRequired && state.authGateDismissed) return;
    const active = document.activeElement;
    const focusInsideGate = active && gate.contains(active);
    // 登录层已显示时不重复抢占输入焦点。
    const wasVisible = gate.style.display === 'flex';
    const modeChanged = gate.classList.contains('setup-mode') !== setupRequired;
    // Publish the auth state before cancellation callbacks can request a dialog.
    gate.style.display = 'flex';
    document.body.classList.add('auth-gate-open');
    if (!wasVisible && typeof ModalManager !== 'undefined') ModalManager.closeAll();
    gate.classList.toggle('setup-mode', setupRequired);
    if (!wasVisible || modeChanged) {
        const guide = document.getElementById('auth-sshd-guide');
        if (guide) {
            guide.style.display = 'none';
            guide.setAttribute('aria-hidden', 'true');
        }
        const form = gate.querySelector('form.auth-panel');
        if (form) form.style.display = '';
    }
    const title = document.getElementById('auth-title');
    const submit = document.getElementById('auth-submit');
    const bootstrapTokenRow = document.getElementById('auth-bootstrap-token-row');
    const bootstrapTokenInput = document.getElementById('auth-bootstrap-token');
    const bootstrapTokenHelp = document.getElementById('auth-bootstrap-token-help');
    const usernameInput = document.getElementById('auth-username');
    const passwordInput = document.getElementById('auth-password');
    const usernameHelp = document.getElementById('auth-username-help');
    const passwordHelp = document.getElementById('auth-password-help');
    if (title) title.textContent = setupRequired ? '初始化管理员账户' : '登录';
    if (submit) submit.textContent = setupRequired ? '创建管理员并进入' : '登录';
    const needsBootstrapToken = setupRequired && state.authBootstrapTokenRequired !== false;
    if (bootstrapTokenRow) bootstrapTokenRow.style.display = needsBootstrapToken ? '' : 'none';
    if (bootstrapTokenHelp) bootstrapTokenHelp.hidden = !needsBootstrapToken;
    if (bootstrapTokenInput) bootstrapTokenInput.required = needsBootstrapToken;
    if (usernameInput) {
        usernameInput.placeholder = setupRequired ? '管理员账号' : '管理员账号，或正在读取客户端身份…';
        usernameInput.autocomplete = setupRequired ? 'off' : 'username';
        if (setupRequired && usernameInput.dataset.setupDefaultApplied !== 'true') {
            usernameInput.value = 'gms';
            usernameInput.dataset.setupDefaultApplied = 'true';
            delete usernameInput.dataset.autoFilled;
        }
    }
    if (passwordInput) {
        passwordInput.placeholder = setupRequired ? '管理员密码' : '管理员密码或客户端 SSH 密码';
        passwordInput.autocomplete = setupRequired ? 'new-password' : 'current-password';
    }
    // Setup already identifies both fields in the title and labels.
    // Keep the distinct platform/SSH guidance available for normal login.
    const switchTarget = usernameInput?.dataset.accountSwitchTarget;
    if (usernameHelp) {
        usernameHelp.hidden = setupRequired;
        if (!setupRequired) usernameHelp.textContent = switchTarget === 'admin'
            ? '请输入管理员账号，此处不使用客户端 SSH 账号。'
            : switchTarget === 'client'
                ? '当前客户端账号固定为本机身份。'
                : '管理员账号，或 用户名@客户端IP（SSH 账号）。';
    }
    if (passwordHelp) {
        passwordHelp.hidden = setupRequired;
        if (!setupRequired) passwordHelp.textContent = switchTarget === 'admin'
            ? '请输入管理员平台密码。'
            : switchTarget === 'client'
                ? '请输入该客户端账号的 SSH 密码。'
                : '管理员用平台密码；客户端用 SSH 密码。';
    }
    if (usernameInput) {
        if (setupRequired) usernameInput.removeAttribute('aria-describedby');
        else usernameInput.setAttribute('aria-describedby', 'auth-username-help');
    }
    if (passwordInput) {
        if (setupRequired) passwordInput.removeAttribute('aria-describedby');
        else passwordInput.setAttribute('aria-describedby', 'auth-password-help');
    }
    const message = document.getElementById('auth-message');
    if (message && (!wasVisible || modeChanged)) message.textContent = '';
    // 所有模式均允许关闭登录层：关闭后以未认证状态继续，受限操作会
    // 再次弹出登录层（而非把用户困在全屏遮罩里）。
    const closeBtn = document.getElementById('auth-close');
    if (closeBtn) closeBtn.style.display = 'block';
    if (setupRequired) {
        hideClientSshWarning();
    } else {
        if (usernameInput && usernameInput.dataset.sshProbeBound !== 'true') {
            usernameInput.dataset.sshProbeBound = 'true';
            usernameInput.addEventListener('input', scheduleClientSshCheck);
        }
        // 先完成客户端身份预填，再仅对 SSH用户@来源IP 账号探测端口。
        prefillAuthUsernameFromClient().finally(checkClientSshAtGate);
    }
    if (!wasVisible && !focusInsideGate) {
        window.GmsResources.timeout(() => {
            if (document.activeElement && gate.contains(document.activeElement)) return;
            const usernameInput = document.getElementById('auth-username');
            const passwordInput = document.getElementById('auth-password');
            (usernameInput?.value ? passwordInput : usernameInput)?.focus();
        }, 0);
    }
}

async function prefillAuthUsernameFromClient() {
    const usernameInput = document.getElementById('auth-username');
    const usernameHelp = document.getElementById('auth-username-help');
    const defaultPlaceholder = '用户名@客户端IP，例如 gms@192.0.2.10';
    if (!usernameInput) return;
    if (usernameInput.dataset.accountSwitchTarget === 'admin') {
        usernameInput.readOnly = false;
        usernameInput.placeholder = '管理员账号';
        return;
    }
    if (usernameInput.dataset.accountSwitchTarget === 'client') {
        usernameInput.readOnly = true;
        return;
    }
    if (usernameInput.value.trim()) {
        usernameInput.placeholder = defaultPlaceholder;
        return;
    }
    try {
        const response = await window.GmsApi.requestRaw('/api/users/current', { credentials: 'same-origin' });
        if (!response.ok) return;
        const client = await response.json();
        // A delayed login prefill must not overwrite setup or typed input.
        if (document.getElementById('auth-gate')?.classList.contains('setup-mode')
                || usernameInput.value.trim() || usernameInput.dataset.accountSwitchTarget) return;
        const clientIp = String(client.ip || '').trim();
        const identity = String(
            client.display_client_id
            || (client.username && client.ip ? `${client.username}@${client.ip}` : '')
            || ''
        ).trim();
        if (identity.includes('@') && identity !== 'unknown@unknown') {
            usernameInput.value = identity;
            usernameInput.dataset.autoFilled = 'true';
        } else if (clientIp && clientIp !== 'unknown') {
            // placeholder 已给出完整格式示例（用户名@IP，例如 gms@IP），
            // help 不再重复同样的内容。
            usernameInput.placeholder = `用户名@${clientIp}，例如 gms@${clientIp}`;
        }
    } catch (error) {
    } finally {
        if (usernameInput.placeholder.includes('正在读取客户端身份')) {
            usernameInput.placeholder = defaultPlaceholder;
        }
    }
}

async function copyAuthBootstrapCommand(button) {
    try {
        const command = button.closest('.auth-bootstrap-command')?.querySelector('.auth-bootstrap-command-text')?.textContent;
        if (!command) throw new Error('缺少初始化令牌命令');
        await copyTextToClipboard(command);
        showToast('获取初始化令牌命令已复制', 'success');
    } catch (_) {
        showToast('复制失败，请检查浏览器剪贴板权限后重试', 'error');
    }
}

function closeAuthGate() {
    // 关闭只解除遮罩，不授权未认证页面启动。账号切换取消时保留已确认会话。
    state.authGateDismissed = !state.authSetupRequired;
    const usernameInput = document.getElementById('auth-username');
    if (usernameInput) {
        delete usernameInput.dataset.accountSwitchTarget;
        usernameInput.readOnly = false;
    }
    hideAuthGate();
    if (state.authReady) continueAppInitialization();
}

window.GmsResources.listen(document, 'keydown', event => {
    if (event.key !== 'Escape') return;
    const gate = document.getElementById('auth-gate');
    if (gate && gate.style.display === 'flex') {
        // 登录层不是 ModalManager 管理的弹框；在其可见时优先关闭登录层，
        // 避免被底层弹框的 Esc 处理抢占。
        event.preventDefault();
        event.stopImmediatePropagation();
        closeAuthGate();
    }
}, true);

let clientSshCheckTimer = null;
let clientSshCheckGeneration = 0;

function hideClientSshWarning() {
    const banner = document.getElementById('auth-ssh-warning');
    if (banner) banner.style.display = 'none';
}

function scheduleClientSshCheck() {
    clientSshCheckGeneration += 1;
    hideClientSshWarning();
    clientSshCheckTimer?.();
    clientSshCheckTimer = window.GmsResources.timeout(() => {
        clientSshCheckTimer = null;
        checkClientSshAtGate();
    }, 350);
}

async function checkClientSshAtGate() {
    const banner = document.getElementById('auth-ssh-warning');
    const username = document.getElementById('auth-username')?.value.trim() || '';
    const at = username.lastIndexOf('@');
    const loginHost = at > 0 ? username.slice(at + 1).trim() : '';
    const looksLikeIp = /^(?:\d{1,3}\.){3}\d{1,3}$/.test(loginHost) || loginHost.includes(':');
    if (!banner || !looksLikeIp) {
        hideClientSshWarning();
        return;
    }
    const generation = ++clientSshCheckGeneration;
    let result = null;
    try {
        const response = await window.GmsApi.requestRaw('/api/auth/client-ssh-status', { credentials: 'same-origin' });
        if (response.ok) result = await response.json();
    } catch (error) {
    }
    if (generation !== clientSshCheckGeneration) return;
    // 只解释“当前浏览器来源主机”的客户端 SSH 登录。管理员账号或
    // 显式填写其他主机时不展示无关警告。
    if (!result || result.ssh_reachable || loginHost !== String(result.client_ip || '')) {
        hideClientSshWarning();
        return;
    }
    const textEl = document.getElementById('auth-ssh-warning-text');
    if (textEl) textEl.textContent = result.hint || '未检测到本机 SSH 服务（端口 22），登录验证需要它。';
    const link = document.getElementById('auth-ssh-warning-link');
    if (link) {
        link.onclick = () => showAuthSshdGuide(
            result.hint || '无法通过 SSH 连接到客户端主机',
            result.install_guide || ''
        );
    }
    banner.style.display = 'block';
}

function showAuthSshdGuide(reason, guide) {
    const panel = document.getElementById('auth-sshd-guide');
    const form = document.getElementById('auth-gate')?.querySelector('form.auth-panel');
    if (!panel || !form) return;
    const reasonEl = document.getElementById('auth-sshd-guide-reason');
    const guideEl = document.getElementById('auth-sshd-guide-content');
    if (reasonEl) reasonEl.textContent = reason;
    if (guideEl) guideEl.textContent = guide || '未获取到安装指南，请在 Windows 上以管理员身份安装 OpenSSH Server 并启动 sshd 服务。';
    form.style.display = 'none';
    panel.style.display = 'flex';
    panel.setAttribute('aria-hidden', 'false');
}

function closeAuthSshdGuide() {
    const panel = document.getElementById('auth-sshd-guide');
    const form = document.getElementById('auth-gate')?.querySelector('form.auth-panel');
    if (panel) {
        panel.style.display = 'none';
        panel.setAttribute('aria-hidden', 'true');
    }
    if (form) form.style.display = '';
    const message = document.getElementById('auth-message');
    if (message) message.textContent = '';
    const passwordInput = document.getElementById('auth-password');
    if (passwordInput) passwordInput.focus();
}

async function submitAuthForm() {
    const username = document.getElementById('auth-username')?.value.trim() || '';
    const password = document.getElementById('auth-password')?.value || '';
    const bootstrapToken = document.getElementById('auth-bootstrap-token')?.value || '';
    const accountSwitchTarget = document.getElementById('auth-username')?.dataset.accountSwitchTarget || '';
    const setupRequired = document.getElementById('auth-gate')?.classList.contains('setup-mode');
    const message = document.getElementById('auth-message');
    const submit = document.getElementById('auth-submit');
    if (submit?.disabled) return;
    if (message) message.textContent = '';
    if (submit) submit.disabled = true;
    try {
        const headers = { 'Content-Type': 'application/json' };
        if (setupRequired && bootstrapToken) {
            headers['X-GMS-Bootstrap-Token'] = bootstrapToken;
        }
        const response = await window.GmsApi.requestRaw(setupRequired ? '/api/auth/setup' : '/api/auth/login', {
            method: 'POST',
            credentials: 'same-origin',
            headers,
            body: JSON.stringify({
                username, password, display_name: setupRequired ? username : '',
                account_switch_target: accountSwitchTarget,
            })
        });
        const result = await response.json().catch(() => ({ success: false, error: '认证响应解析失败' }));
        if (!response.ok || result.success === false) {
            // 客户端 SSH 服务不可达（未安装 SSHD 等）：登录验证依赖回连客户端
            // 的 SSH，此时在登录层内直接展示安装指南，用户装好后返回重试即可。
            if (result.error_code === 'client_ssh_unavailable') {
                showAuthSshdGuide(result.error || '无法通过 SSH 连接到客户端主机', result.install_guide || '');
                return;
            }
            throw new Error(result.error || result.message || '认证失败');
        }
        // A successful login replaces the prior cookie. Rebuild all modules
        // and embedded pages; never re-use the previous account's state.
        gmsPublishIdentityChange();
    } catch (error) {
        if (message) message.textContent = error.message;
    } finally {
        if (submit) submit.disabled = false;
    }
}

window.closeAuthGate = closeAuthGate;
window.showAuthSshdGuide = showAuthSshdGuide;
window.closeAuthSshdGuide = closeAuthSshdGuide;
window.submitAuthForm = submitAuthForm;
window.prefillAuthUsernameFromClient = prefillAuthUsernameFromClient;
window.copyAuthBootstrapCommand = copyAuthBootstrapCommand;
