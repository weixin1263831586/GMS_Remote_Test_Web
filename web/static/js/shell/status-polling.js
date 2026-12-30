function startStatusPolling() {
    stopTestStatusPolling();
    let shownPyudevWarning = false;
    let pollInterval = 2000;
    const maxPollInterval = 30000;
    let pollRequested = false;
    let stopped = false;
    const eventPageSize = 250;
    let terminalObservedJob = '';

    const pollStatus = async documentSignal => {
        if (stopped || documentSignal.aborted) return;
        try {
            if (state.clusterJobId) {
                const jobId = encodeURIComponent(state.clusterJobId);
                // Snapshot the polled job id; responses that arrive after
                // the user switched to another job/worker must not write the
                // stale context back.
                const polledJobId = String(state.clusterJobId);
                // per-job 游标：切 A→B→A 时旧 job 的日志不会
                // 重复追加（每个 job 记住自己的 sequence）。
                state.clusterEventSequenceByJob = state.clusterEventSequenceByJob || {};
                const jobCursor = state.clusterEventSequenceByJob[state.clusterJobId] ?? -1;
                const [jobResponse, eventResponse] = await Promise.all([
                    apiCall(`/api/cluster/jobs/${jobId}`, 'GET', null, {background: true, signal: documentSignal, timeoutMs: 10000, silentToast: true}),
                    apiCall(`/api/cluster/jobs/${jobId}/events?after=${encodeURIComponent(String(jobCursor))}&limit=${eventPageSize}`, 'GET', null, {background: true, signal: documentSignal, timeoutMs: 10000, silentToast: true})
                ]);
                // Stale-response guard: if the user switched jobs (or stopped
                // polling) while these requests were in flight, drop them.
                if (stopped || documentSignal.aborted) return;
                if (String(state.clusterJobId || '') !== polledJobId) {
                    debugLog('[StatusPolling] Discarding stale poll response for', polledJobId);
                    return;
                }
                const job = jobResponse.job;
                const terminalAlreadyObserved = terminalObservedJob === polledJobId;
                // 轮询只更新 job/attempt 元数据，不覆盖用户手动选择的 worker。
                // 否则正在运行的旧任务会反复把 worker_id 刷回它分配的主机，
                // 导致用户切换主机后立刻被还原。
                window.GmsWorkspace?.update({
                    cluster_job_id: job.id || state.clusterJobId,
                    attempt_id: job.current_attempt_id || ''
                }, {source: 'test-poll'});
                const currentSequence = jobCursor;
                const receivedEvents = eventResponse.events || [];
                const events = receivedEvents.filter(
                    event => Number(event.sequence) > currentSequence
                );
                const eventWorkerId = job.assigned_worker_id || workspaceWorkerId();
                events.forEach(event => addNormalizedLogEntry({
                    message: event.message,
                    created_at: event.created_at,
                    type: event.level === 'error' ? 'error' : 'info',
                    source: ['stdout', 'stderr'].includes(event.source) ? 'module' : undefined,
                    worker_id: eventWorkerId,
                    job_id: String(event.job_id || state.clusterJobId || '')
                }));
                if (events.length) {
                    const maxSequence = Math.max(...events.map(event => Number(event.sequence)));
                    state.clusterEventSequenceByJob[state.clusterJobId] = maxSequence;
                    state.clusterEventSequence = maxSequence;
                }
                const active = ['created', 'queued', 'leasing', 'assigned', 'dispatching', 'running', 'stopping', 'collecting', 'worker_lost'].includes(job.status);

                // 只在 job 属于当前选中主机时才更新测试状态。
                // 用户可能已切换到另一台主机：旧 job 继续在后端跑，但 UI
                // 不应把当前主机显示为"测试中"。
                const jobBelongsToCurrentWorker = !job.assigned_worker_id
                    || job.assigned_worker_id === workspaceWorkerId();
                if (jobBelongsToCurrentWorker) {
                    state.testStopping = job.status === 'stopping';
                    state.testing = active;
                    updateTestToggleButton(active);
                }
                if (active) terminalObservedJob = '';
                // Drain full pages before detaching the job. The first terminal
                // observation also requires a subsequent event read: the parallel
                // event response may have preceded the terminal state commit.
                if (!active) terminalObservedJob = polledJobId;
                if (receivedEvents.length >= eventPageSize || (!active && !terminalAlreadyObserved)) {
                    pollRequested = true;
                    return;
                }
                if (!active) {
                    terminalObservedJob = '';
                    const level = job.status === 'completed' ? 'success' : 'error';
                    addWorkerLog(
                        eventWorkerId || job.assigned_worker_id || workspaceWorkerId(),
                        `分布式测试 ${job.status}${job.error ? `: ${job.error}` : ''}`,
                        level
                    );
                    showToast(`分布式测试${job.status === 'completed' ? '完成' : '结束'}: ${job.status}`, level);
                    state.clusterJobId = '';
                    state.testStopping = false;
                    resetClusterEventCursor();
                    window.gmsRemovePrivateStorage('active_cluster_job', true);
                    window.GmsWorkspace?.update({
                        cluster_job_id: '',
                        attempt_id: '',
                        report_id: `cluster-${job.id}`,
                        report_timestamp: `cluster-${job.id}`,
                        origin_page: 'test'
                    }, {source: 'test-complete'});
                    loadDevices(true).catch(() => {});
                }
                pollInterval = active ? 1000 : 3000;
                return;
            }
            terminalObservedJob = '';
            const workerAtPoll = workspaceWorkerId();
            const status = await apiCall('/api/test/status?logs=false', 'GET', null, {
                background: true, signal: documentSignal, timeoutMs: 10000, silentToast: true
            });
            if (stopped || documentSignal.aborted || state.clusterJobId || state.testStarting ||
                state.testStopping || workerAtPoll !== workspaceWorkerId()) return;

            // Durable jobs survive a Controller restart and do not depend on
            // sessionStorage.  Recover the newest active job for the selected
            // Worker when a tab or workspace has lost its current job id.
            const activeJobs = Array.isArray(status.active_jobs) ? status.active_jobs : [];
            if (!state.clusterJobId && activeJobs.length) {
                // 只恢复属于当前选中主机的活跃任务，不把用户切到别的 worker。
                const recoveredJob = activeJobs.find(job => job.worker_id === workspaceWorkerId() && !job.automation_run_id);
                if (recoveredJob) {
                    state.clusterJobId = recoveredJob.id;
                    resetClusterEventCursor();
                    state.testStopping = recoveredJob.status === 'stopping';
                    window.gmsWritePrivateStorage('active_cluster_job', recoveredJob.id, true);
                    window.GmsWorkspace?.update({
                        cluster_job_id: recoveredJob.id,
                        attempt_id: recoveredJob.attempt_id || ''
                    }, {source: 'test-durable-recovery', persist: false});
                    pollRequested = true;
                    return;
                }
            }

            // 检查 USB 监控器状态并提示（仅显示一次）
            if (!shownPyudevWarning && status.usb_monitor) {
                const { mode, running, pyudev_available } = status.usb_monitor;
                if (running && mode === 'polling' && !pyudev_available) {
                    shownPyudevWarning = true;
                    const message = '💡 提示：安装 pyudev 可获得更好的USB监控性能（实时响应，低CPU占用）\n' +
                                   '安装方式：重新运行一键安装脚本即可自动安装\n' +
                                   '或手动执行：cd /opt/gms-remote-test/web_app && .venv/bin/pip install pyudev\n' +
                                   '安装后需重启服务：sudo systemctl restart gms-web-app';
                    addLogEntry(message, 'warning');

                    // 也可以在页面显示一次提示
                    if (!window.gmsReadPrivateStorage('pyudev_warning_shown')) {
                        showToast('建议安装 pyudev 以提升性能', 'info');
                        window.gmsWritePrivateStorage('pyudev_warning_shown', 'true');
                    }
                }
            }

            // 更新测试状态按钮
            // status.running 和 active_jobs 是所有主机的全局状态。
            // 只根据当前选中主机的活跃 job 来决定测试状态，避免 A 主机的
            // 测试导致切换到 B 主机后仍显示"测试中"。
            const currentWorkerActiveJobs = activeJobs.filter(j =>
                j.worker_id === workspaceWorkerId() && !j.automation_run_id);
            const currentWorkerRunning = currentWorkerActiveJobs.length > 0;
            const stateChanged = (currentWorkerRunning !== state.testing) ||
                (status.vpn_connected !== undefined && status.vpn_connected !== state.vpnConnected);
            if (currentWorkerRunning && !state.testing) {
                state.testing = true;
                updateTestToggleButton(true);
            } else if (!currentWorkerRunning && state.testing) {
                state.testing = false;
                updateTestToggleButton(false);
            }

            if (status.vpn_connected !== undefined) {
                updateVpnStatus(status.vpn_connected);
            }

            // 动态调整轮询间隔：测试运行中或 WS 未连接时保持快轮询补偿；
            // WS 已连接且空闲时退化为低频兜底心跳，减少双轨重复请求。
            const wsConnected = Boolean(
                typeof WebSocket !== 'undefined'
                && state?.websocket
                && state.websocket.readyState === WebSocket.OPEN
            );
            if (currentWorkerRunning) {
                pollInterval = 2000;
            } else if (stateChanged) {
                pollInterval = wsConnected ? 5000 : 2000;
            } else if (wsConnected) {
                pollInterval = Math.min(Math.max(pollInterval * 2, 10000), maxPollInterval);
            } else {
                pollInterval = Math.min(pollInterval * 1.5, maxPollInterval);
            }

        } catch (error) {
            if (stopped || isApiRequestCancelled(error, documentSignal)) return;
            // Controller reachability is owned by the shared HTTP runtime.
            // A dependency timeout only slows this poll; it does not suspend
            // unrelated business modules.
            if (window.GmsApi.isTemporarilyUnavailable(error)) {
                pollInterval = Math.min(Math.max(pollInterval, 2000) * 1.5, maxPollInterval);
                return;
            }
            console.error('Status polling error:', error);
            // 失败也要退避：会话失效（401）时轮询曾以 2 秒频率无限重试，
            // 单个后台标签页一天可产生数万次请求，持续占用本机连接。
            const authLost = error?.status === 401 || error?.status === 403;
            pollInterval = Math.min(
                Math.max(pollInterval, 2000) * (authLost ? 5 : 1.5),
                maxPollInterval
            );
        }
    };
    const polling = window.gmsStartPolling(pollStatus, {
        interval: () => {
            const delay = pollRequested ? 0 : pollInterval;
            pollRequested = false;
            return delay;
        },
        signal: window.GmsDocumentAbort?.signal,
        scope: window.GmsResources?.document,
        immediate: false,
    });

    stopTestStatusPolling = () => {
        stopped = true;
        polling.stop();
    };
    wakeTestStatusPolling = () => {
        if (stopped) return;
        pollInterval = 250;
        pollRequested = true;
        polling.wake();
    };

    wakeTestStatusPolling();
}

async function checkInitialTestStatus(signal) {
    try {
        const workspace = await (window.GmsWorkspace?.ready || Promise.resolve({}));
        signal?.throwIfAborted();
        const savedClusterJob = window.gmsReadPrivateStorage('active_cluster_job', true)
            || (workspace.origin_page === 'test' && !workspace.automation_run_id ? workspace.cluster_job_id : '') || '';
        const requestOptions = {background: true, signal, timeoutMs: 10000, silentToast: true};
        if (savedClusterJob) {
            const activeJobAtStart = state.clusterJobId;
            let response;
            try {
                response = await apiCall(`/api/cluster/jobs/${encodeURIComponent(savedClusterJob)}`, 'GET', null, requestOptions);
            } catch (fetchError) {
                if (fetchError?.status !== 404) throw fetchError;
            }
            signal?.throwIfAborted();
            if (state.clusterJobId !== activeJobAtStart) return;
            const associatedRun = String(response?.job?.request?.automation_run_id || '');
            const jobStatus = associatedRun && !associatedRun.startsWith('agent-op:')
                ? '' : response?.job?.status;
            if (!jobStatus) {
                window.gmsRemovePrivateStorage('active_cluster_job', true);
                state.clusterJobId = '';
                state.testing = false;
                state.testStarting = false;
                state.testStopping = false;
                updateTestToggleButton(false);
                window.GmsWorkspace?.update(
                    {cluster_job_id: '', attempt_id: ''},
                    {source: 'test-recovery-missing', persist: false}
                );
                return;
            }
            const active = ['created', 'queued', 'leasing', 'assigned', 'dispatching', 'running', 'stopping', 'collecting', 'worker_lost'].includes(jobStatus);
            // 只在 job 属于当前选中主机时才显示测试中状态。
            const jobWorkerId = response?.job?.assigned_worker_id || '';
            const jobBelongsToCurrentWorker = !jobWorkerId
                || jobWorkerId === workspaceWorkerId();
            state.testStopping = jobStatus === 'stopping' && jobBelongsToCurrentWorker;
            state.testing = active && jobBelongsToCurrentWorker;
            updateTestToggleButton(state.testing);
            if (active) {
                // job 属于其他 Worker：只解绑当前 UI，后端任务继续跑。
                // 不清 sessionStorage/workspace，保留 report 跳转溯源。
                if (!jobBelongsToCurrentWorker) {
                    state.clusterJobId = '';
                    resetClusterEventCursor();
                    window.gmsRemovePrivateStorage('active_cluster_job', true);
                } else if (state.clusterJobId !== savedClusterJob) {
                    state.clusterJobId = savedClusterJob;
                    resetClusterEventCursor();
                }
                wakeTestStatusPolling();
                return;
            }
            window.gmsRemovePrivateStorage('active_cluster_job', true);
            state.clusterJobId = '';
            window.GmsWorkspace?.update(
                {cluster_job_id: '', attempt_id: ''},
                {source: 'test-recovery-terminal', persist: false}
            );
        }
        if (state.clusterJobId || state.testStarting || state.testStopping) return;
        const workerAtStart = workspaceWorkerId();
        const status = await apiCall('/api/test/status?logs=false', 'GET', null, requestOptions);
        signal?.throwIfAborted();
        if (workerAtStart !== workspaceWorkerId() || state.clusterJobId || state.testStarting || state.testStopping) return;
        const activeJobs = Array.isArray(status.active_jobs) ? status.active_jobs : [];
        const recoveredJob = activeJobs.find(job => job.worker_id === workerAtStart && !job.automation_run_id);
        state.testing = Boolean(recoveredJob);
        state.testStopping = recoveredJob?.status === 'stopping';
        if (recoveredJob) {
            state.clusterJobId = recoveredJob.id;
            resetClusterEventCursor();
            window.gmsWritePrivateStorage('active_cluster_job', recoveredJob.id, true);
            window.GmsWorkspace?.update({
                cluster_job_id: recoveredJob.id,
                attempt_id: recoveredJob.attempt_id || ''
            }, {source: 'test-initial-durable-recovery', persist: false});
            wakeTestStatusPolling();
        }
        updateTestToggleButton(state.testing);
    } catch (error) {
        if (isApiRequestCancelled(error, signal)) return;
        if (window.GmsApi.isTemporarilyUnavailable(error)) {
            debugLog('[StatusPolling] Initial status unavailable; periodic polling will recover:', error);
            return;
        }
        console.error('Failed to check initial test status:', error);
    }
}

