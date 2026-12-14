'use strict';

(() => {
    const endpoint = location.pathname.replace(/\/review$/, '');
    const details = document.getElementById('details');
    const status = document.getElementById('status');
    const history = document.getElementById('operations');
    const approve = document.getElementById('approve');
    const revoke = document.getElementById('revoke');
    const labels = {pending: '等待批准（申请后 5 分钟内有效）', approving: '正在批准…',
        active: '调试授权有效', expired: '调试授权已到期，请重新申请', revoked: '调试授权已撤销'};
    const actions = {install: '覆盖安装同包名、同签名 APK', launch: '启动应用', stop: '停止应用',
        tap: '应用内点击', swipe: '应用内滑动', text: '应用内输入文本', keyevent: '应用内导航按键', database_read: '读取此应用数据库（敏感数据）'};
    let busy = false;
    let failures = 0;
    let actionMessage = '';
    let actionEpoch = 0;
    const reviewAccount = window.DeviceReviewLogin.consumeSuccessfulLogin();
    // Single scheduling owner: transport recovery wakes the poll, ticks are
    // serialized by the poller, and pagehide aborts the in-flight read.
    const poll = window.gmsStartPolling(refresh, {
        interval: () => Math.min(30000, 3000 * 2 ** failures), immediate: true});

    async function request(method, path) {
        try {
            return await window.GmsApi.requestJson(path, {method, credentials: 'same-origin',
                headers: {'Accept': 'application/json'}, signal: poll.signal});
        } catch (error) {
            if ([401, 403].includes(error.status)) {
                poll.stop();
                details.replaceChildren();
                history.replaceChildren();
                const reason = '登录已失效或权限不足，请重新登录发起申请的 Agent 所属平台账号。';
                window.DeviceReviewLogin.open(reason);
                throw new Error(reason);
            }
            if (error.status === 404) {
                poll.stop();
                details.replaceChildren();
                history.replaceChildren();
                const reason = reviewAccount
                    ? `账号 ${reviewAccount} 已登录成功，但无法读取此请求。请求不存在或属于其他账号，请切换为发起申请的 Agent 所属平台账号；仍不可用时请由原 Agent 重新申请。`
                    : '请求不存在或不属于当前登录账号。请登录发起申请的 Agent 所属平台账号；仍不可用时请由原 Agent 重新申请。';
                if (!reviewAccount) window.DeviceReviewLogin.open(reason);
                throw new Error(reason);
            }
            throw error;
        }
    }

    async function refresh(signal) {
        if (poll.signal.aborted || busy) return;
        const epoch = actionEpoch;
        let pollAgain = true;
        try {
            const {session: s, operations} = await request('GET', endpoint);
            // A read that raced a user action is stale: the action's
            // follow-up read decides the rendered state.
            if (signal.aborted || epoch !== actionEpoch) return;
            const entries = [['Agent', s.actor_id], ['Worker', s.worker_id], ['设备', s.serial], ['应用', s.package],
                ['签名 SHA256', s.signers.join(', ')],
                [s.baseline_source === 'installed' ? '已安装 APK SHA256' : '首次 APK SHA256', s.baseline_sha256],
                ['授权范围', s.operations.map(a => actions[a] || a).join('、')],
                ['调试时长', `${s.duration_minutes} 分钟（从批准时开始）`],
                [s.status === 'pending' ? '审批截止' : '有效至', formatLocalTimestamp(new Date(s.expires_at * 1000), {fallback: '-'})]];
            window.GmsDetailList.render(details, entries);
            status.textContent = labels[s.status] || s.status;
            if (s.blocked_reason) status.textContent += '，暂不可执行：' + s.blocked_reason;
            if (s.busy) status.textContent += '，正在执行操作';
            if (actionMessage) {
                status.textContent = actionMessage;
                actionMessage = '';
            }
            approve.disabled = busy || s.status !== 'pending';
            revoke.disabled = busy || !['pending', 'approving', 'active'].includes(s.status);
            history.replaceChildren();
            for (const operation of operations || []) {
                const item = document.createElement('li');
                item.textContent = `${formatLocalTimestamp(new Date(operation.started_at * 1000), {fallback: '-'})} ${actions[operation.action] || operation.action}：${operation.status}`;
                if (operation.result?.error) item.textContent += '，' + operation.result.error;
                history.append(item);
            }
            failures = 0;
            pollAgain = ['pending', 'approving', 'active'].includes(s.status);
        } catch (error) {
            if (error?.name === 'AbortError' || epoch !== actionEpoch) return;
            status.textContent = error.message;
            approve.disabled = true;
            revoke.disabled = true;
            failures += 1;
        } finally {
            if (!pollAgain) poll.stop();
        }
    }

    for (const [button, action] of [[approve, 'approve'], [revoke, 'revoke']]) {
        button.addEventListener('click', async () => {
            if (busy) return;
            busy = true;
            actionEpoch += 1;
            approve.disabled = true;
            revoke.disabled = true;
            try { await request('POST', endpoint + '/' + action); }
            catch (error) {
                actionMessage = error.message;
                status.textContent = error.message;
            }
            finally {
                busy = false;
                poll.wake();
            }
        });
    }
})();
