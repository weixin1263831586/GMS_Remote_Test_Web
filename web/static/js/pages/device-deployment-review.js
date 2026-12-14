'use strict';

(() => {
    const endpoint = location.pathname.replace(/\/review$/, '');
    const details = document.getElementById('details');
    const status = document.getElementById('status');
    const approve = document.getElementById('approve');
    const labels = {pending: '等待批准（上传后 5 分钟内有效）', queued: '已批准，等待执行…', running: '正在传输并安装…', interrupted: '执行中断，请核实设备安装状态后重新提交',
        completed: '安装完成', failed: '安装失败', expired: '请求已过期，请重新上传 APK'};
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
                const reason = '登录已失效或权限不足，请重新登录发起申请的 Agent 所属平台账号。';
                window.DeviceReviewLogin.open(reason);
                throw new Error(reason);
            }
            if (error.status === 404) {
                poll.stop();
                details.replaceChildren();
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
            const {deployment: d} = await request('GET', endpoint);
            // A read that raced a user action is stale: the action's
            // follow-up read decides the rendered state.
            if (signal.aborted || epoch !== actionEpoch) return;
            const precheck = d.result?.installed_identity_precheck;
            const installed = d.installed_identity || precheck?.installed_identity;
            const entries = [['APK', d.filename], ['包名', d.package || '未知'],
                ['版本', `${d.version_name || ''} (${d.version_code || ''})`],
                ['签名证书 SHA256', (d.signers || []).join(', ')],
                ['设备已安装签名', installed?.signers?.join(', ') || (precheck?.status === 'verified' ? '未安装' : '审批时核验')],
                ['签名匹配', precheck ? precheck.signers_match === null ? '未安装' : precheck.signers_match ? '一致' : '不一致'
                    : d.installed_signers_match === null ? '审批时核验' : d.installed_signers_match ? '一致' : '不一致'],
                ['设备身份核验', precheck?.status === 'verified' ? '审批时已核验' : '将在批准时锁定设备并核验'],
                ['SHA256', d.sha256], ['Worker', d.worker_id],
                ['设备', d.serial], ['安装方式', d.replace_existing ? '覆盖安装，保留应用数据（-r）' : '首次安装'],
                ['有效至', formatLocalTimestamp(new Date(d.expires_at * 1000), {fallback: '-'})]];
            window.GmsDetailList.render(details, entries);
            status.textContent = labels[d.status] || d.status;
            if (d.result?.error) status.textContent += '：' + d.result.error;
            if (actionMessage) {
                status.textContent = actionMessage;
                actionMessage = '';
            }
            approve.disabled = busy || d.status !== 'pending';
            failures = 0;
            pollAgain = ['running', 'queued', 'pending'].includes(d.status);
        } catch (error) {
            if (error?.name === 'AbortError' || epoch !== actionEpoch) return;
            status.textContent = error.message;
            approve.disabled = true;
            failures += 1;
        } finally {
            if (!pollAgain) poll.stop();
        }
    }

    approve.addEventListener('click', async () => {
        if (busy) return;
        busy = true;
        actionEpoch += 1;
        approve.disabled = true;
        try {
            await request('POST', endpoint + '/approve');
        } catch (error) {
            actionMessage = error.message;
            status.textContent = error.message;
        } finally {
            busy = false;
            poll.wake();
        }
    });
})();
