// Retry references are suite-relative directory names, not local browser uploads.
function syncRetryReportFields() {
    const mode = qs('automation-test-mode').value;
    const retry = mode === 'retry' || (!mode && Boolean(selectedProfile().test_plan?.retry_dir));
    qs('automation-retry-fields').hidden = !retry;
    qs('automation-test-module').closest('label').hidden = retry || mode === 'skip';
    renderRetrySummary();
    if (!retry) {
        atsReads.cancel('retry-reports');
        qs('automation-retry-report-options').hidden = true;
    }
}

// 历史报告 Retry 上下文：报告属于「当前 Worker + 当前套件 + 相对目录」，
// 选择后随任务透传；这里同步说明，避免被当成完整重跑或本地路径。
function renderRetrySummary() {
    const target = qs('automation-retry-summary');
    if (!target) return;
    const dir = qs('automation-retry-dir').value.trim();
    const worker = qs('automation-worker').selectedOptions[0]?.textContent.trim() || '-';
    const suite = qs('automation-test-suite').value;
    target.textContent = dir
        ? `将按测试主机 ${worker} 的套件 ${suite || '-'} 读取目录 ${dir} 中的失败用例重跑；不重新构建或烧写。`
        : '选择历史报告后，使用当前测试主机与套件重跑其中的失败用例；不重新构建或烧写。';
}

function onAutomationTestModeChange() {
    syncRetryReportFields();
    invalidateRunPreflight();
}

function clearRetryReportSelection() {
    atsReads.cancel('retry-reports');
    qs('automation-retry-dir').value = '';
    qs('automation-retry-source').value = '';
    const options = qs('automation-retry-report-options');
    options.replaceChildren();
    options.hidden = true;
    invalidateRunPreflight();
}

function selectRetryReport() {
    const options = qs('automation-retry-report-options');
    if (!options.value || options.hidden) return;
    const worker = selectedWorkerId();
    const suite = qs('automation-test-suite').value;
    if (!worker || !suite) return toast('请先选择测试主机和原始测试套件');
    qs('automation-retry-dir').value = options.value;
    // 查询快照里的 Worker 与套件随目录一起固化，后续换选择不影响该报告。
    qs('automation-retry-source').value = JSON.stringify({worker_id: worker, suite_path: suite});
    qs('automation-test-mode').value = 'retry';
    qs('automation-test-module').value = '';
    options.hidden = true;
    syncRetryReportFields();
    invalidateRunPreflight();
}

async function browseRetryReports() {
    if (this?.matches?.('button[data-busy-size]')) {
        return withActionButtonBusy(this, '加载中', () => browseRetryReports());
    }
    const worker = selectedWorkerId();
    const suite = qs('automation-test-suite').value;
    if (!worker || !suite) return toast('请先选择测试主机和原始测试套件');
    // 列表是按当前 Worker+套件查询的快照；换主机或换套件后旧目录会指向
    // 另一台机器上的 results 树，必须让已选目录随之失效，防止串主机重跑。
    const scopeMatches = () => activeWorkflowPane === 'create' && atsWizardStep === 3
        && qs('workflow-pane-create').classList.contains('show')
        && !qs('automation-retry-fields').hidden
        && selectedWorkerId() === worker && qs('automation-test-suite').value === suite;
    try {
        await withAtsRead('retry-reports', undefined, async signal => {
            const params = new URLSearchParams({suite_path: suite, path: 'results'});
            const local = isLocalAutomationWorker(worker);
            if (!local) params.set('worker_id', worker);
            const endpoint = local ? '/api/test/suites/files' : '/api/cluster/suites/files';
            const data = await api(endpoint + '?' + params, {signal, cache: 'no-store'});
            if (signal.aborted || !scopeMatches()) return;
            const folders = [...new Set((data.items || [])
                .filter(item => item.type === 'directory'
                    && typeof item.name === 'string'
                    && /^\d{4}\.\d{2}\.\d{2}_\d{2}\.\d{2}\.\d{2}(?:\.\d+)?(?:_\d+)?$/.test(item.name))
                .map(item => item.name))].sort((a, b) => b.localeCompare(a));
            const options = qs('automation-retry-report-options');
            options.replaceChildren(new Option('请选择原始报告文件夹', ''), ...folders.map(name => new Option('📁 ' + name, name)));
            options.hidden = !folders.length;
            if (!folders.length) return toast('当前主机的所选套件 results 目录暂无可 Retry 的报告');
            options.focus();
        });
    } catch (error) {
        toast('加载测试报告失败：' + error.message);
    }
}

// 历史报告 Retry 固定携带查询时的 Worker 与套件（旧数据缺省时回退到当前
// 选择），保证目录始终按「同一主机 + 同一套件」的相对路径解释。
function retryReportScope() {
    const raw = qs('automation-retry-source');
    if (raw?.value) {
        try {
            const stored = JSON.parse(raw.value);
            const worker = String(stored.worker_id || '').trim();
            const suite = String(stored.suite_path || '').trim();
            if (worker && suite) return {worker_id: worker, suite_path: suite};
        } catch (_) { /* legacy plain value falls through */ }
    }
    return {worker_id: selectedWorkerId(), suite_path: qs('automation-test-suite').value};
}

// 测试范围按模式序列化：向导中隐藏的模块/用例输入、以及 extra JSON 里
// 的同类值（test_module / test_case / modules / retry_dir）都可能残留
// 模板或上一模式的旧值，必须先统一裁剪，再写入当前模式的范围，避免
// 历史 Retry 目录把旧模块范围一起带进新任务。
const PLAN_SCOPE_KEYS = ['test_module', 'test_case', 'modules'];
const RETRY_DIR_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,255}$/;

function serializeTestPlanByMode(plan) {
    const mode = qs('automation-test-mode').value;
    if (mode === 'normal') {
        // 正常测试：范围只来自模块输入和 extra；历史 Retry 目录不生效。
        delete plan.test_mode;
        delete plan.retry_dir;
        return;
    }
    if (mode === 'skip') {
        // 跳过测试（仅固件准备）：不携带任何测试范围或 Retry 目录。
        plan.test_mode = 'skip';
        for (const key of [...PLAN_SCOPE_KEYS, 'retry_dir']) delete plan[key];
        return;
    }
    if (mode === 'retry') {
        // 历史报告 Retry：只保留套件内相对目录，模块/用例范围一律裁剪；
        // 报告归属的 Worker 与套件一起透传，避免目录被别处解释。
        delete plan.test_mode;
        for (const key of PLAN_SCOPE_KEYS) delete plan[key];
        const folder = qs('automation-retry-dir').value.trim();
        if (!RETRY_DIR_PATTERN.test(folder)) throw new Error('请选择有效的历史报告原始结果目录');
        const scope = retryReportScope();
        if (!scope.suite_path) throw new Error('Retry 必须指定原始测试套件');
        plan.test_suite = scope.suite_path;
        plan.worker_id = scope.worker_id;
        plan.retry_dir = folder;
        return;
    }
    // 沿用模板：模板 / extra 携带的历史 retry_dir 优先生效；此时模块输入
    // 在向导中同样被隐藏，一并裁剪（兼容同时存在两类字段的旧模板）。
    if (plan.retry_dir) {
        for (const key of PLAN_SCOPE_KEYS) delete plan[key];
        delete plan.test_mode;
        const scope = retryReportScope();
        if (scope.suite_path) {
            plan.test_suite = scope.suite_path;
            plan.worker_id = scope.worker_id;
        }
    }
}

function collectTestPlan() {
    let extra = {};
    const raw = qs('automation-test-plan').value.trim();
    if (raw) extra = JSON.parse(raw);
    const profile = selectedProfile();
    const profilePlan = profile.test_plan || {};
    const plan = {
        ...profilePlan,
        device_selector: profile.device_selector || profilePlan.device_selector || {},
        reporting: profile.reporting || profilePlan.reporting || {},
        ...extra,
        flash: {...(profile.flash || profilePlan.flash || {}), ...(extra.flash || {}), mode: currentFlashMode()},
        test_type: qs('automation-test-type').value.trim(),
        test_suite: qs('automation-test-suite').value,
        test_module: qs('automation-test-module').value.trim(),
        worker_id: selectedWorkerId(),
        shard_count: Number(qs('automation-shard-count').value),
        queue_timeout_seconds: Number(qs('automation-queue-timeout').value),
        execution_timeout_seconds: Number(qs('automation-execution-timeout').value),
        output_idle_timeout_seconds: Number(qs('automation-idle-timeout').value),
        preparations: [...atsPreparationOrder],
        retry_policy: {
            max_retries: Number(qs('automation-max-retries').value),
            delay_seconds: Number(qs('automation-retry-delay').value),
        },
    };
    const aoa = qs('automation-aoa-profile').value;
    const wait = Number(qs('automation-aoa-wait').value);
    if (aoa === 'off') plan.aoa = {mode: 'off'};
    else if (aoa) {
        plan.aoa = {mode: 'user_build_recovery', profile: aoa};
        if (wait) plan.aoa.wait_adb_seconds = wait;
        if (qs('automation-aoa-replay').checked && currentFlashMode() !== 'skip') {
            plan.aoa.run_when_adb_online = true;
        }
    } else if (wait && plan.aoa?.mode === 'user_build_recovery') {
        plan.aoa = {...plan.aoa, wait_adb_seconds: wait};
    }
    const wifiSsid = qs('automation-wifi-ssid').value;
    if (wifiSsid) {
        plan.wifi = {ssid: wifiSsid};
        plan.preparations = plan.preparations.filter(action => action !== 'wifi_on');
    } else if (!Object.hasOwn(extra, 'wifi')) delete plan.wifi;
    serializeTestPlanByMode(plan);
    if (plan.test_mode === 'skip' && currentFlashMode() === 'skip' && plan.aoa?.mode !== 'user_build_recovery' && !plan.wifi) {
        throw new Error('没有启用任何固件、AOA 或 Wi-Fi 操作，不能跳过测试');
    }
    const build = currentFlashMode() === 'skip' ? null : collectBuildPlan();
    plan.device_selector = {...plan.device_selector, min_count: Number(qs('automation-selector-count').value)};
    for (const key of ['product', 'variant', 'build_id', 'android_version', 'board', 'serial_prefix']) {
        plan.device_selector[key] = qs(`automation-selector-${key}`).value.trim();
    }
    if (build) plan.build = build;
    else delete plan.build;
    return plan;
}

function changePreparation(input) {
    atsPreparationOrder = atsPreparationOrder.filter(action => action !== input.value);
    if (input.checked) atsPreparationOrder.push(input.value);
    renderPreparationOrder();
    invalidateRunPreflight();
}

function movePreparation(index, delta) {
    const next = index + delta;
    if (next < 0 || next >= atsPreparationOrder.length) return;
    [atsPreparationOrder[index], atsPreparationOrder[next]] = [atsPreparationOrder[next], atsPreparationOrder[index]];
    renderPreparationOrder();
    invalidateRunPreflight();
}

function renderPreparationOrder() {
    const labels = {stay_awake: '充电时常亮', animations_off: '关闭系统动画', wifi_on: '启用 Wi-Fi'};
    qs('automation-preparation-order').innerHTML = atsPreparationOrder.map((action, index) => `<div>${index + 1}. ${esc(labels[action] || action)} <button type="button" data-click="movePreparation" data-a0="${index}" data-a1="-1" ${index ? '' : 'disabled'}>上移</button><button type="button" data-click="movePreparation" data-a0="${index}" data-a1="1" ${index === atsPreparationOrder.length - 1 ? 'disabled' : ''}>下移</button></div>`).join('');
}

async function collectRunPayload() {
    const kind = qs('automation-flash-mode').value;
    const artifact = kind === 'firmware' ? qs('automation-artifact').value.trim() : '';
    if (kind === 'firmware' && !artifact) throw new Error('请填写已有固件路径或 URL');
    const checkedDevices = Array.from(qs('automation-device-list').querySelectorAll('input[type="checkbox"]:checked'))
        .map(opt => opt.value)
        .filter(Boolean);
    const devices = [...new Set(checkedDevices)];
    if (currentFlashMode() !== 'skip' && devices.length > 1) {
        throw new Error('固件烧写只允许选择 1 台设备');
    }
    const testPlan = collectTestPlan();
    if (atsWorkspaceContext.redmine_issue_id) {
        testPlan.redmine_issue_id = atsWorkspaceContext.redmine_issue_id;
    }
    const buildServerPassword = testPlan.build
        ? await getBuildPassword(testPlan.build.server_id) : '';
    return {
        payload: {
            profile_id: qs('automation-profile').value,
            source_type: 'manual',
            artifact_path: artifact.startsWith('http') ? '' : artifact,
            artifact_url: artifact.startsWith('http') ? artifact : '',
            devices,
            test_plan: testPlan,
            build_server_password: buildServerPassword,
            gerrit_change_id: atsWorkspaceContext.gerrit_change_id || '',
            gerrit_patchset: atsWorkspaceContext.gerrit_patchset || '',
        },
        devices,
    };
}

function renderPreflightResult(data, state = 'ready', error = '') {
    const target = qs('automation-preflight');
    if (!target) return;
    target.className = `preflight-result ${state}`;
    if (state === 'loading') {
        target.innerHTML = '<strong>正在预检</strong><span>正在查询真实 Worker、设备库存、套件与构建配置…</span>';
        return;
    }
    if (state === 'error') {
        target.innerHTML = `<strong>预检未通过</strong><span>${esc(error || '资源或参数未就绪')}</span>`;
        return;
    }
    const buildText = data.artifact_configured
        ? '已有固件' : data.build_configured ? '自动编译' : '跳过固件';
    const devices = (data.devices || []).length
        ? (data.devices || []).map(item => typeof item === 'string' ? item : item.serial).join(', ')
        : `自动选择（当前可用 ${data.available_device_count ?? '-'} 台）`;
    target.innerHTML = `<strong>预检通过</strong><span>${esc([
        `Worker ${data.worker_id || '-'}`,
        buildText,
        data.flash_mode === 'skip' ? '不烧写' : '烧写并校验',
        `${data.test_type || '-'} / ${data.test_suite || '自动套件'}`,
        `设备 ${devices}`,
    ].join(' · '))}</span>`;
}

async function runPreflight() {
    renderPreflightResult(null, 'loading');
    try {
        const request = await collectRunPayload();
        const data = await api('/api/automation/runs/preflight', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(request.payload),
        });
        lastPreflightSignature = runFormSignature();
        lastPreflightData = data;
        renderPreflightResult(data);
        updateStepIndicators();
        return {...request, preflight: data};
    } catch (error) {
        lastPreflightSignature = '';
        lastPreflightData = null;
        renderPreflightResult(null, 'error', error.message);
        updateStepIndicators();
        throw error;
    }
}

async function preflightRunOnly() {
    const button = qs('automation-preflight-run');
    if (button) button.disabled = true;
    try {
        const {preflight} = await runPreflight();
        toast(`预检通过：${preflight.worker_id} / ${preflight.test_type}`);
    } catch (error) {
        toast(error.message);
    } finally {
        if (button) button.disabled = false;
    }
}

async function createRun() {
    if (atsReturnToPlanEditor) return;
    const button = qs('automation-create-run');
    if (button?.dataset.busy === 'true') return;
    if (button) {
        button.dataset.busy = 'true';
        button.disabled = true;
        button.textContent = '正在预检…';
    }
    try {
        const {payload, devices, preflight} = await runPreflight();
        const flashText = preflight.flash_mode === 'skip'
            ? '跳过固件烧写' : '将锁定单台设备并执行固件烧写；刷机阶段不可取消';
        const message = [
            `Worker：${preflight.worker_id || '-'}`,
            `测试：${preflight.test_type || '-'} / ${preflight.test_suite || '自动套件'}`,
            `设备：${formatDevices(preflight.devices || devices) === '-' ? '按 Profile 自动选择' : formatDevices(preflight.devices || devices)}`,
            `固件：${preflight.artifact_configured ? '使用已有固件' : preflight.build_configured ? '自动编译' : '不使用固件'}`,
            flashText,
            `Wi-Fi：${payload.test_plan.wifi?.ssid || '不连接指定网络'}`,
            `AOA：${payload.test_plan.aoa?.mode === 'user_build_recovery' ? '启用恢复' : '关闭'}`,
            `测试方式：${payload.test_plan.test_mode === 'skip' ? '跳过测试（仅固件准备）' : payload.test_plan.retry_dir ? '历史报告 Retry · ' + payload.test_plan.retry_dir : '正常测试'}`,
            `失败用例自动重试上限：${payload.test_plan.retry_policy?.max_retries || 0} 次（不重复构建或烧写）`,
            '',
            '确认创建持久化 ATS Run 并启动一条龙流程？',
        ].join('\n');
        const confirmed = typeof window.parent?.showConfirmDialog === 'function'
            ? await window.parent.showConfirmDialog('启动 GMS ATS 流水线', message)
            : await GmsDialogs.confirm('启动 GMS ATS 流水线', message);
        if (!confirmed) {
            toast('已取消启动，预检结果仍然有效');
            return;
        }
        if (button) button.textContent = '正在创建运行…';
        const run = await api('/api/automation/runs', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(payload),
        });
        toast(`流水线已启动：${run.id} / ${preflight.worker_id} / ${preflight.test_type}`);
        syncAutomationWorkspaceSelection({
            automation_run_id: run.id,
            worker_id: preflight.worker_id,
            suite_path: preflight.test_suite,
            device_ids: preflight.devices || devices,
        });
        await loadRuns();
        await loadEvents(run.id);
    } catch (err) {
        toast(err.message);
    } finally {
        if (button) {
            button.dataset.busy = 'false';
            button.disabled = false;
            button.textContent = '预检并启动';
        }
    }
}
