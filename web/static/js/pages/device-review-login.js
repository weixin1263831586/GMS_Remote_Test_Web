'use strict';

(() => {
    const modalId = 'review-login-modal';
    const form = document.getElementById('review-login-form');
    const username = document.getElementById('review-login-username');
    const password = document.getElementById('review-login-password');
    const message = document.getElementById('review-login-message');
    const error = document.getElementById('review-login-error');
    const submit = document.getElementById('review-login-submit');
    let busy = false;

    function open(reason) {
        message.textContent = reason || '请登录发起申请的 Agent 所属平台账号后查看和批准请求。';
        error.textContent = '';
        if (!ModalManager.isOpen(modalId)) ModalManager.open(modalId);
    }

    ModalManager.onClose(modalId, () => { password.value = ''; });
    document.getElementById('review-login-cancel').addEventListener('click', () => ModalManager.close(modalId));
    document.getElementById('review-login-close')?.addEventListener('click', () => ModalManager.close(modalId));
    document.getElementById('review-login-open').addEventListener('click', () => open());
    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (busy || !form.reportValidity()) return;
        busy = true;
        submit.disabled = true;
        error.textContent = '';
        try {
            const body = JSON.stringify({username: username.value.trim(), password: password.value});
            password.value = '';
            const response = await window.GmsApi.requestRaw('/api/auth/login', {method: 'POST', credentials: 'same-origin',
                headers: {'Content-Type': 'application/json', 'Accept': 'application/json'}, body});
            const result = await response.json();
            if (!response.ok || result.success === false || !result.authenticated) {
                throw new Error(result.error || result.detail || '登录失败，请重新输入密码');
            }
            ModalManager.close(modalId);
            history.replaceState({...history.state, reviewLogin: {
                actor: 'user:' + result.user.id,
                username: result.user.username,
            }}, '');
            window.gmsPublishIdentityChange();
        } catch (failure) {
            error.textContent = failure.message;
            if (ModalManager.isOpen(modalId)) password.focus();
        } finally {
            password.value = '';
            busy = false;
            submit.disabled = false;
        }
    });
    function consumeSuccessfulLogin() {
        const {reviewLogin, ...rest} = history.state || {};
        if (!reviewLogin) return '';
        history.replaceState(rest, '');
        return reviewLogin.actor === window.gmsExpectedDocumentActor() ? reviewLogin.username : '';
    }

    function createRequest({poll, reviewAccount, clearViews = []}) {
        const clear = () => {
            for (const view of clearViews) view?.replaceChildren?.();
        };
        return async function request(method, path) {
            try {
                return await window.GmsApi.requestJson(path, {
                    method,
                    credentials: 'same-origin',
                    headers: {'Accept': 'application/json'},
                    signal: poll.signal,
                });
            } catch (error) {
                if ([401, 403].includes(error.status)) {
                    poll.stop();
                    clear();
                    const reason = '登录已失效或权限不足，请重新登录发起申请的 Agent 所属平台账号。';
                    open(reason);
                    throw new Error(reason);
                }
                if (error.status === 404) {
                    poll.stop();
                    clear();
                    const reason = reviewAccount
                        ? `账号 ${reviewAccount} 已登录成功，但无法读取此请求。请求不存在或属于其他账号，请切换为发起申请的 Agent 所属平台账号；仍不可用时请由原 Agent 重新申请。`
                        : '请求不存在或不属于当前登录账号。请登录发起申请的 Agent 所属平台账号；仍不可用时请由原 Agent 重新申请。';
                    if (!reviewAccount) open(reason);
                    throw new Error(reason);
                }
                throw error;
            }
        };
    }

    window.DeviceReviewLogin = {open, consumeSuccessfulLogin, createRequest};
})();
