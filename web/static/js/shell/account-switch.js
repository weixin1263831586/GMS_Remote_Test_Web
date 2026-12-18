// Web login account switch: the sidebar entry, its dialog identity and the
// hand-off to the login gate. Only the shell exposes this control, so it lives
// with the shell instead of the startup bundle every page loads.

function clientAccountIdentity() {
    return String(document.getElementById('client-identity')?.textContent || '').trim();
}

function isClientAccountIdentity(identity) {
    return /^[^@\s]+@[^@\s]+$/.test(String(identity || ''));
}

async function resolveClientAccountSwitchIdentity() {
    const displayed = clientAccountIdentity();
    if (isClientAccountIdentity(displayed)) return displayed;
    try {
        const response = await window.GmsApi.requestRaw('/api/users/current', {credentials: 'same-origin'});
        if (!response.ok) return '';
        const client = await response.json();
        const ip = String(client.ip || '').trim();
        const storedUsername = ip ? String(localStorage.getItem(`gms_username_${ip}`) || '').trim() : '';
        const identity = storedUsername && ip ? `${storedUsername}@${ip}` : '';
        if (isClientAccountIdentity(identity)) {
            const identityLine = document.getElementById('client-identity');
            if (identityLine) identityLine.textContent = identity;
            return identity;
        }
    } catch (error) {
    }
    return '';
}

function renderClientAccountSwitchIdentity(identity) {
    const identityEl = document.getElementById('client-account-switch-identity');
    const clientLabel = document.getElementById('client-account-switch-client-label');
    const clientOption = document.getElementById('client-account-switch-client-option');
    const adminOption = document.getElementById('client-account-switch-admin-option');
    const status = document.getElementById('client-account-switch-status');
    if (identityEl) identityEl.textContent = identity || '正在识别客户端身份…';
    if (clientLabel) clientLabel.textContent = identity || '当前客户端账号';
    if (clientOption) clientOption.disabled = !identity;
    const user = state.currentUser || state.lastConfirmedUser || {};
    const isAdmin = user.role === 'admin';
    const isClient = !!identity && !isAdmin && user.username === identity;
    [
        [adminOption, isAdmin],
        [clientOption, isClient],
    ].forEach(function ([option, current]) {
        if (!option) return;
        option.classList.toggle('is-current', current);
        option.setAttribute('aria-current', current ? 'true' : 'false');
    });
    if (status) status.textContent = identity
        ? '仅切换网页登录账号，需输入目标账号密码。'
        : '仅切换网页登录账号，需输入目标账号密码；客户端身份识别中。';
}

async function openClientAccountSwitchModal() {
    renderClientAccountSwitchIdentity('');
    ModalManager.open('client-account-switch-modal');
    renderClientAccountSwitchIdentity(await resolveClientAccountSwitchIdentity());
}

function closeClientAccountSwitchModal() {
    ModalManager.close('client-account-switch-modal');
}

async function selectClientAccountSwitch(target) {
    if (target !== 'admin' && target !== 'client') return;
    const identity = target === 'client' ? await resolveClientAccountSwitchIdentity() : '';
    if (target === 'client' && !identity) {
        renderClientAccountSwitchIdentity('');
        ModalManager.open('client-account-switch-modal');
        return;
    }
    // Keep the existing authenticated session until the replacement succeeds.
    closeClientAccountSwitchModal();
    const usernameInput = document.getElementById('auth-username');
    if (usernameInput) {
        usernameInput.dataset.accountSwitchTarget = target;
        usernameInput.readOnly = target === 'client';
        const adminUsername = String(state.defaultAdminUsername || '').trim();
        usernameInput.value = target === 'client' ? identity : adminUsername;
        usernameInput.placeholder = target === 'client' ? identity : '管理员账号';
    }
    state.authGateDismissed = false;
    await showAuthGate(false);
    document.getElementById('auth-password')?.focus();
}

window.openClientAccountSwitchModal = openClientAccountSwitchModal;
window.closeClientAccountSwitchModal = closeClientAccountSwitchModal;
window.selectClientAccountSwitch = selectClientAccountSwitch;
