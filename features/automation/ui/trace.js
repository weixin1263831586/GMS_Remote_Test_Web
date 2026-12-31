// Automation page trace chunk; loaded by page.html in dependency order.

function isMonospaceTraceValue(text) {
    if (!text) return false;
    return (
        text.includes('/')
        || text.includes('=')
        || text.includes('--')
        || text.includes('::')
        || /^(?:ats_|build_|res_|cmd_|stage_|rep_|[0-9a-f]{12,})/i.test(text)
        || /^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+$/.test(text)
    );
}

function traceField(label, value, title = '') {
    if (value === undefined || value === null || value === '') return '';
    const text = String(value);
    const full = text.length > 34 || text.includes('/');
    const mono = isMonospaceTraceValue(text);
    const titleAttr = title && title !== value ? ` title="${esc(title)}"` : '';
    return `<div class="ui-detail-pair${full ? ' ui-detail-pair--full' : ''}"><span class="ui-meta">${esc(label)}</span><span class="ui-name${mono ? ' ats-val-mono' : ' ats-val-label'}"${titleAttr}>${esc(value)}</span></div>`;
}

function renderDispatchOverview(run, data) {
    const overview = data?.dispatch_overview || null;
    const stateEl = qs('trace-dispatch-state');
    const execEl = qs('trace-dispatch-execution');
    const testEl = qs('trace-dispatch-test');
    const cmdsEl = qs('trace-dispatch-commands');
    if (!execEl || !testEl || !cmdsEl) return;
    if (!overview) {
        const cfg = data?.test_configuration || {};
        if (stateEl) stateEl.textContent = '';
        execEl.innerHTML = [
            traceField('Worker', run.worker_id || data?.worker_id),
            traceField('目标设备', formatDevices(run.devices_json, run.worker_id)),
        ].join('') || '<div class="ui-empty-state ui-empty-state--compact">暂无执行配置记录。</div>';
        testEl.innerHTML = [
            traceField('测试类型', run.test_type || cfg.test_type),
            traceField('测试套件', run.test_suite || cfg.test_suite),
            traceField('测试模块', run.test_module || cfg.test_module),
            traceField('Retry 目录', cfg.retry_dir),
        ].join('') || '<div class="ui-empty-state ui-empty-state--compact">暂无测试配置记录。</div>';
        cmdsEl.innerHTML = '<div class="ui-empty-state ui-empty-state--compact">历史或简化记录未提供指令详情。</div>';
        return;
    }

    const execution = overview.execution || {};
    const test = overview.test || {};
    const commands = Array.isArray(overview.commands) ? overview.commands : [];
    const dispatchedCount = commands.filter(item => item.status === 'dispatched').length;
    if (stateEl) {
        stateEl.textContent = dispatchedCount
            ? `已下发 ${dispatchedCount} 项指令`
            : '任务未到下发阶段，当前显示预估配置指令';
    }

    const firmwareSourceLabels = {
        auto_build: '自动编译',
        firmware_share: '公共共享固件',
        artifact_path: '服务器固件路径',
        artifact_url: '外部固件 URL',
        device_current: '设备当前固件',
    };
    const bootloaderLabels = {lock: '锁定', unlock: '解锁'};
    const selector = execution.device_selector || {};
    const selectorText = Object.entries(selector).map(([k, v]) => `${k}=${v}`).join(' · ');
    const devicesDisplay = (execution.devices || []).length
        ? execution.devices.join(', ')
        : (selectorText ? `按条件自动选择（${selectorText}）` : '按 Profile 自动选择');
    const preps = (execution.preparations || []).map(item => item.label || item.action).join('、');
    const stageRetriesText = Object.entries(execution.stage_retries || {})
        .map(([stage, policy]) => `${statusLabel(stage)}(${policy.max_attempts || '-'}次/${policy.delay_seconds || '-'}s)`)
        .join('；');
    const gsi = execution.gsi;
    const aoa = execution.aoa || {};

    const aoaProfileDisplay = aoa.profile_name || aoa.profile || '默认';
    const gsiHasVendorBoot = Boolean(gsi && (gsi.vendor_from_build || gsi.vendor_path));
    const gsiRecoveryDisplay = gsi ? (gsi.recovery_profile_name || gsi.recovery_profile || '') : '';

    execEl.innerHTML = [
        traceField('Worker', execution.worker_id || '—'),
        traceField('目标设备', devicesDisplay),
        traceField('固件来源', firmwareSourceLabels[execution.firmware_source] || execution.firmware_source || '—'),
        traceField('固件定位', execution.firmware_detail),
        traceField('烧写策略', execution.flash_mode === 'skip' ? '跳过固件烧写' : (execution.flash_wipe ? '烧写并擦除数据 (wipe)' : '烧写并校验')),
        traceField('AOA 恢复', aoa.mode === 'user_build_recovery'
            ? `启用恢复（${aoaProfileDisplay} · 等待 ${aoa.wait_adb_seconds || 60}s${aoa.run_when_adb_online ? ' · 刷机后必跑' : ''}）`
            : '关闭', aoa.profile && aoa.profile !== aoaProfileDisplay ? `Profile ID: ${aoa.profile}` : ''),
        traceField('Wi-Fi 网络', execution.wifi_ssid || '不连接指定网络'),
        traceField('设备准备', preps),
        ...(gsi ? [
            traceField('GSI System', gsi.system_path || '随同源构建产出'),
            traceField('GSI Vendor', gsi.vendor_from_build ? '同源构建产物' : (gsi.vendor_path || '保持原状')),
            ...(gsiHasVendorBoot ? [traceField('GKI 模式', gsi.gki === false ? '关闭（烧写 boot 分区）' : '开启（烧写 vendor_boot 分区）')] : []),
            traceField('System 指纹', gsi.system_fingerprint),
            traceField('GSI 后 AOA', gsiRecoveryDisplay, gsi.recovery_profile && gsi.recovery_profile !== gsiRecoveryDisplay ? `Profile ID: ${gsi.recovery_profile}` : ''),
        ] : []),
        ...(execution.bootloader && execution.bootloader !== 'keep'
            ? [traceField('Bootloader', bootloaderLabels[execution.bootloader] || execution.bootloader)] : []),
        traceField('阶段重试覆盖', stageRetriesText),
    ].join('') || '<div class="ui-empty-state ui-empty-state--compact">无执行与固件配置。</div>';

    const build = execution.build || null;
    const buildEnv = build && build.environment
        ? Object.entries(build.environment).map(([k, v]) => `${k}=${v}`).join(' ')
        : '';
    const buildPatches = build && Array.isArray(build.patches)
        ? build.patches.map(p => `${p.change_id}/${p.patchset}${p.repo_path ? ` (${p.repo_path})` : ''}`).join('；')
        : '';
    const testModeLabels = {skip: '跳过测试（仅固件准备）', retry: '历史报告 Retry', normal: '正常测试'};
    const timeoutParts = [];
    if (test.queue_timeout_seconds) timeoutParts.push(`排队 ${test.queue_timeout_seconds}s`);
    if (test.execution_timeout_seconds) timeoutParts.push(`执行 ${test.execution_timeout_seconds}s`);
    if (test.output_idle_timeout_seconds) timeoutParts.push(`无输出 ${test.output_idle_timeout_seconds}s`);
    const retryPolicy = test.retry_policy || {};

    testEl.innerHTML = [
        ...(build ? [
            traceField('构建服务器', build.server_id),
            traceField('构建模板', build.template_id),
            traceField('工作目录', build.workspace),
            traceField('Lunch 目标', build.lunch_target),
            traceField('SDK 绑定', build.sdk_source_id ? `${build.sdk_source_id}${build.sdk_revision ? '@' + build.sdk_revision : ''}` : ''),
            traceField('编译参数指令', build.build_command),
            traceField('编译环境变量', buildEnv),
            traceField('Gerrit 补丁', buildPatches),
            ...(buildPatches || typeof build.gerrit_keep_patch === 'boolean'
                ? [traceField('补丁策略', build.gerrit_keep_patch === false ? '编译完成后自动移除' : '编译完成后保留在 SDK')]
                : []),
        ] : []),
        traceField('测试类型', test.test_type || '—'),
        traceField('测试方式', testModeLabels[test.test_mode] || '正常测试'),
        traceField('测试套件', test.test_suite || '自动套件'),
        traceField('测试模块', test.test_module),
        traceField('测试用例', test.test_case),
        traceField('Retry 目录', test.retry_dir),
        traceField('分片数量', test.shard_count ? String(test.shard_count) : ''),
        traceField('超时限制', timeoutParts.join(' · ')),
        traceField('失败自动重试', retryPolicy.max_retries ? `${retryPolicy.max_retries} 次（间隔 ${retryPolicy.delay_seconds || 60}s，不重跑构建/烧写）` : '不自动重试'),
    ].join('') || '<div class="ui-empty-state ui-empty-state--compact">无构建与测试配置。</div>';

    const statusBadge = status => {
        const sem = window.GmsStatusSemantics;
        if (status === 'dispatched') return `<span class="ui-status ${sem ? sem.verificationToneClass('dispatched') : 'is-success'}">已下发</span>`;
        if (status === 'skipped') return `<span class="ui-status ${sem ? sem.verificationToneClass('skipped') : ''}">已跳过</span>`;
        return `<span class="ui-status ${sem ? sem.verificationToneClass('planned') : 'is-info'}">待下发（预估）</span>`;
    };
    const copyIconSvg = '<svg class="ui-icon" aria-hidden="true" focusable="false"><use href="/static/icons/ui.svg#copy"></use></svg>';
    cmdsEl.innerHTML = commands.length ? commands.map(item => {
        const cmd = String(item.command || '');
        const lineCount = cmd ? cmd.split('\n').length : 0;
        const singleLine = Boolean(cmd) && lineCount === 1;
        const isLongCmd = cmd.length > 220 || lineCount > 2;
        const hasDetailBar = Boolean(item.detail) || isLongCmd;
        const expandBtn = isLongCmd
            ? '<button type="button" class="ats-command-expand" data-click="toggleDispatchCommandExpand" data-r0="el">展开 ▾</button>'
            : '';
        const copyIconBtn = `<button type="button" class="ats-command-copy-icon" data-click="copyDispatchCommand" data-r0="el" title="复制指令" aria-label="复制指令">${copyIconSvg}</button>`;
        const detailBarHtml = hasDetailBar
            ? `<div class="ats-command-detail-bar">` +
                `${item.detail ? `<div class="ui-meta ats-command-detail" title="${esc(item.detail)}">${esc(item.detail)}</div>` : '<span></span>'}` +
                `${expandBtn}` +
              `</div>`
            : '';
        const codeHtml = cmd
            ? `<div class="ats-command-code-wrap">` +
                `<pre class="ui-log-content ats-command-code${isLongCmd ? ' is-clamped' : ''}"><code>${esc(cmd)}</code></pre>` +
                `<div class="ats-command-code-tools">${copyIconBtn}</div>` +
              `</div>`
            : '';
        return `
        <div class="ats-command-item${singleLine ? ' ats-command-item--single' : ''}${hasDetailBar ? ' has-detail' : ''}">
            <div class="ats-command-head">
                <div class="ats-command-meta">
                    <strong>${esc(item.label || item.stage)}</strong>
                    ${statusBadge(item.status)}
                </div>
            </div>
            <div class="ats-command-body">
                ${detailBarHtml}
                ${codeHtml}
            </div>
        </div>
    `;
    }).join('') : '<div class="ui-empty-state ui-empty-state--compact">暂无可展示的下发指令。</div>';
}

function toggleDispatchCommandExpand(button) {
    const item = button?.closest('.ats-command-item');
    const code = item?.querySelector('.ats-command-code');
    if (!code) return;
    const expanded = !code.classList.toggle('is-clamped');
    item.querySelector('.ats-command-code-wrap')?.classList.toggle('is-expanded', expanded);
    button.textContent = expanded ? '收起 ▴' : '展开 ▾';
}

function copyDispatchCommand(button) {
    const code = button?.closest('.ats-command-item')?.querySelector('.ats-command-code code');
    const text = code?.textContent || '';
    if (!text) return;
    copyText(text, '指令已复制').catch(error => toast('复制指令失败：' + error.message));
}

async function loadDashboard({signal} = {}) {
    return withAtsRead('dashboard', signal, readDashboard);
}

async function readDashboard(signal) {
    const data = await api('/api/automation/dashboard', {signal});
    if (signal.aborted) return;
    const stats = qs('dashboard-stats');
    if (!stats) return;
    const byStatus = data.run_by_status || {};
    let inProgress = 0, failedTotal = 0;
    for (const [s, c] of Object.entries(byStatus)) {
        if (!TERMINAL_STATUSES.has(s)) inProgress += c;
        if (FAILURE_STATUSES.has(s)) failedTotal += c;
    }
    const card = (value, label, cls = '') => `<div class="stat-card ui-kpi-card--icon ${cls}"><span class="ui-kpi-icon"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#${({primary:'play',ok:'check',danger:'warning'})[cls] || 'chart'}"></use></svg></span><span class="ui-kpi-copy"><span class="stat-label">${esc(label)}</span><strong class="stat-value">${esc(value)}</strong></span></div>`;
    stats.innerHTML = [
        card(data.run_total || 0, '运行总数'),
        card(inProgress, '进行中', 'primary'),
        card(byStatus.completed || 0, '执行完成', 'ok'),
        card(failedTotal, '执行失败', failedTotal ? 'danger' : ''),
    ].join('');

}

function buildArtifactRows(artifacts, data) {
    const items = Array.isArray(artifacts) ? artifacts.filter(item => item && item.path) : [];
    if (!items.length) return [];
    const basename = path => String(path || '').split('/').pop().toLowerCase();
    const dirname = path => {
        const text = String(path || '');
        const idx = text.lastIndexOf('/');
        return idx > 0 ? text.slice(0, idx) : '';
    };
    const updateItem = items.find(item => basename(item.path) === 'update.img');
    const updateDir = updateItem ? dirname(updateItem.path) : '';
    const explicitVendor = data?.result_summary?.build_receipt?.vendor_artifact?.path || '';
    const isOutImg = item => /\/out\/.*\.img$/i.test(String(item.path || '').replace(/\\/g, '/'));
    const isSameDirVendor = item => (
        basename(item.path) === 'vendor_boot-debug.img'
        && ((explicitVendor && item.path === explicitVendor) || (updateDir && dirname(item.path) === updateDir))
    );
    let primary = items.filter(item => basename(item.path) === 'update.img' || isSameDirVendor(item));
    const primarySet = new Set(primary.map(item => item.path));
    let rest = items.filter(item => !primarySet.has(item.path) && !isOutImg(item));
    if (!primary.length) {
        const pool = rest.length ? rest : items;
        primary = pool.slice(0, 3);
        rest = pool.slice(3);
    }
    const labelFor = item => {
        const name = basename(item.path);
        if (name === 'update.img') return '主构建固件';
        if (isSameDirVendor(item)) return '同源 Vendor Boot';
        return '构建候选产物';
    };
    const rows = primary.map(item => traceField(labelFor(item), item.path));
    if (rest.length) {
        rows.push(
            `<details class="ats-artifact-details"><summary>查看其余 ${rest.length} 个构建候选产物</summary>` +
            `<div class="ats-trace-fields">${rest.map(item => traceField('构建候选产物', item.path)).join('')}</div>` +
            `</details>`
        );
    }
    return rows;
}

function renderRunTrace(run, data) {
    const runId = run.id;
    qs('ats-run-trace-sections').hidden = !data;
    qs('ats-run-trace-empty').hidden = Boolean(data);
    const reportActions = run.report_timestamp ? `<div class="ui-action-group"><button type="button" data-click="openRunReport" data-r0="event" data-a1="${esc(runId)}">报告详情</button><button type="button" class="primary" data-click="openRunAnalysis" data-r0="event" data-a1="${esc(runId)}">分析报告</button></div>` : '';
    renderDispatchOverview(run, data);
    if (!data) {
        qs('trace-evidence').replaceChildren();
        qs('trace-report').innerHTML = (run.report_timestamp ? '<div class="ui-empty-state ui-empty-state--compact">报告证据暂不可用，请刷新任务。</div>' : '<div class="ui-empty-state ui-empty-state--compact">尚未生成测试报告。</div>') + reportActions;
        return;
    }
    const setTraceCard = (id, rows) => {
        const el = qs(id);
        if (!el) return;
        const html = rows.filter(Boolean).join('');
        el.innerHTML = html;
        const panel = el.closest('.ui-workspace-panel');
        if (panel) panel.hidden = !html;
    };

    const commit = data.commit || {};
    const patch = commit.applied_patch || {};
    setTraceCard('trace-commit', [
        traceField('Change-Id', commit.gerrit_change_id),
        traceField('Patchset', commit.gerrit_patchset ? `PS${commit.gerrit_patchset}` : ''),
        traceField('分支', patch.branch || commit.branch),
        traceField('项目', patch.project || commit.project),
        traceField('已应用提交', patch.commit),
        traceField('构建源码树', patch.tree),
        traceField('主题', commit.gerrit_subject),
        ...(Array.isArray(commit.applied_patches) && commit.applied_patches.length > 1
            ? commit.applied_patches.flatMap((item, index) => [
                traceField('补丁 ' + (index + 1), item.project + ' · ' + item.branch + ' · ' + item.change_id + '/' + item.patchset),
                traceField('提交 SHA', item.commit),
                traceField('源码树', item.tree),
            ]) : []),
    ]);

    const build = data.build_job;
    setTraceCard('trace-build', build ? [
        `<div class="ui-detail-pair"><span class="ui-meta">状态</span><div class="ui-name"><span class="ui-status ${automationStatusTone(build.status)}" title="${esc(build.status)}">${esc(statusLabel(build.status))}</span></div></div>`,
        data.build_job_id ? `<div class="ui-detail-pair"><span class="ui-meta">构建任务</span><div class="ui-name"><a href="#" data-click="jumpToBuildLog" data-a0="${esc(data.build_job_id)}" data-prevent>${esc(data.build_job_id)}</a></div></div>` : '',
        ...buildArtifactRows(build.artifacts, data),
    ] : []);

    const artifactRows = [
        traceField('产物路径', data.artifact_path),
        traceField('产物 ID', data.build_artifact_id),
        traceField('固件 SHA-256', data.firmware_sha256),
        traceField('设备预约', data.device_reservation_id),
        traceField('烧写暂存', data.flash_stage_id),
        traceField('烧写命令', data.flash_command_id),
    ].filter(Boolean);
    setTraceCard('trace-artifact', artifactRows);

    // GSI / Bootloader 设备准备凭据：仅在 run.result 存在对应记录时展示。
    const prep = data.result_summary || {};
    const gsiReceipt = prep.gsi_receipt || {};
    const bootloaderReceipt = prep.bootloader_receipt || {};
    const postFlash = prep.post_flash || {};
    const vendorArtifact = (prep.build_receipt || {}).vendor_artifact || null;
    const vendorFromBuild = Boolean(Object.keys(gsiReceipt.sha256 || {}).includes('vendor'));
    const prepRows = [
        ...(Object.keys(postFlash).length ? [
            traceField('基准指纹 (post_flash)', postFlash.fingerprint),
            ...(postFlash.skipped ? [traceField('烧写校验', '已跳过')] : []),
        ] : []),
        ...(Object.keys(gsiReceipt).length ? [
            traceField('GSI 命令', gsiReceipt.command_id),
            ...Object.entries(gsiReceipt.sha256 || {}).map(([kind, hash]) => traceField(`GSI ${kind} SHA-256`, hash)),
            ...(typeof gsiReceipt.gki === 'boolean' && (vendorFromBuild || vendorArtifact)
                ? [traceField('GKI', gsiReceipt.gki ? '开启' : '关闭（烧写 boot 分区）')] : []),
            traceField('GSI 暂存', gsiReceipt.stage_id),
        ] : []),
        ...(vendorFromBuild && !vendorArtifact ? [traceField('Vendor Boot', '取同源构建产物')] : []),
        ...(vendorArtifact ? [
            traceField('Vendor Boot（同源构建）', vendorArtifact.path),
            traceField('Vendor Boot SHA-256', vendorArtifact.sha256),
        ] : []),
        ...(Object.keys(bootloaderReceipt).length ? [
            traceField('Bootloader 命令', bootloaderReceipt.command_id),
            ...(bootloaderReceipt.skipped ? [traceField('Bootloader', '已满足目标状态，跳过操作')] : []),
            ...(bootloaderReceipt.applied_pending_boot ? [traceField('Bootloader', '已应用 pending boot')] : []),
        ] : []),
    ].filter(Boolean);
    setTraceCard('trace-prep', prepRows);

    const prepStrip = qs('trace-prep-strip');
    if (prepStrip) {
        const onlyReservation = Boolean(
            data.device_reservation_id
            && !data.artifact_path
            && !data.build_artifact_id
            && !data.firmware_sha256
            && !data.flash_stage_id
            && !data.flash_command_id
        );
        const onlyFlashSkipped = Boolean(
            postFlash.skipped
            && !postFlash.fingerprint
            && !Object.keys(gsiReceipt).length
            && !Object.keys(bootloaderReceipt).length
            && !vendorArtifact
            && !vendorFromBuild
        );
        if (!build && onlyReservation && onlyFlashSkipped) {
            const artifactPanel = qs('trace-artifact')?.closest('.ui-workspace-panel');
            const prepPanel = qs('trace-prep')?.closest('.ui-workspace-panel');
            if (artifactPanel) artifactPanel.hidden = true;
            if (prepPanel) prepPanel.hidden = true;
            prepStrip.innerHTML = `<span class="ats-prep-strip-title">环境与准备</span><span class="ats-prep-strip-item"><span class="ui-meta">设备预约</span><span class="ats-val-mono">${esc(data.device_reservation_id)}</span></span><span class="ats-prep-strip-sep" aria-hidden="true"></span><span class="ats-prep-strip-item"><span class="ui-meta">烧写校验</span><span class="badge">已跳过</span></span>`;
            prepStrip.hidden = false;
        } else {
            prepStrip.hidden = true;
            prepStrip.innerHTML = '';
        }
    }

    setTraceCard('trace-test', [
        traceField('Cluster Job', data.cluster_job_id),
        traceField('Attempt', data.attempt_id),
        traceField('任务状态', data.cluster_job?.status),
        traceField('重跑来源', data.retry_of_run_id),
        ...(data.retry_limit || data.retry_index ? [traceField('自动重试轮次 / 上限', `${data.retry_index || 0} / ${data.retry_limit || 0}`)] : []),
        traceField('计划批次', data.plan_batch_id),
        traceField('Trace ID', data.trace_id),
        traceField('状态版本', data.state_version),
        traceField('恢复次数', data.recovery_count),
    ]);

    const summary = data.result_summary || {};
    const buildReceipt = summary.build_receipt || {};
    const failure = summary.failure_checkpoint || {};
    const extraEvidenceKeys = Object.keys(summary).filter(key => key !== 'stage_started_at');
    setTraceCard('trace-evidence', [
        traceField('阶段开始时间', summary.stage_started_at ? compactTime(summary.stage_started_at) : ''),
        traceField('构建任务 ID', buildReceipt.job_id),
        traceField('固件 SHA-256', buildReceipt.artifact_sha256),
        traceField('产物校验错误', buildReceipt.artifact_error),
        traceField('失败阶段', failure.stage ? statusLabel(failure.stage) : ''),
        traceField('失败原因', failure.error),
        traceField('需要恢复对账', typeof failure.reconcile_required === 'boolean' ? (failure.reconcile_required ? '是' : '否') : ''),
        extraEvidenceKeys.length
            ? `<details class="ats-raw-evidence"><summary>查看原始执行证据（${extraEvidenceKeys.length} 项）</summary><pre class="ui-log-content">${esc(JSON.stringify(summary, null, 2))}</pre></details>`
            : '',
    ]);
    const reportTimestamp = data.report_timestamp || run.report_timestamp;
    const reportGeneratedAt = data.report_generated_at || run.completed_at || run.finished_at || run.updated_at || '';
    const rawReportTs = String(reportTimestamp || '').trim();
    const isClusterJobToken = /^(cluster[:\-]|job\-)/i.test(rawReportTs);
    const reportDisplayTime = rawReportTs && !isClusterJobToken
        ? rawReportTs
        : reportGeneratedAt;
    const reportId = data.report_id || run.report_id;
    const reportSummary = data.test_summary || run.test_summary || {};
    const totalNum = Number(reportSummary.total);
    const passedNum = Number(reportSummary.passed);
    const failedNum = Number(reportSummary.failed);
    const hasCounts = Number.isFinite(totalNum) && totalNum >= 0;
    const passRateText = hasCounts && totalNum > 0 && Number.isFinite(passedNum)
        ? `${((passedNum / totalNum) * 100).toFixed(1)}%`
        : '-';
    const passPct = hasCounts && totalNum > 0 && Number.isFinite(passedNum)
        ? Math.max(0, Math.min(100, (passedNum / totalNum) * 100))
        : 0;
    const failPct = hasCounts && totalNum > 0 && Number.isFinite(failedNum)
        ? Math.max(0, Math.min(100 - passPct, (failedNum / totalNum) * 100))
        : 0;
    const terminal = TERMINAL_STATUSES.has(run.status);
    const stage = run.current_stage || run.status || '';
    const hasReport = Boolean(reportTimestamp || reportId);
    const headerActionsEl = qs('ats-run-report-actions');
    if (headerActionsEl) {
        if (hasReport && run.report_timestamp) {
            headerActionsEl.innerHTML = `<button type="button" class="btn-xs" data-click="openRunReport" data-r0="event" data-a1="${esc(runId)}">报告详情</button><button type="button" class="btn-xs primary" data-click="openRunAnalysis" data-r0="event" data-a1="${esc(runId)}">分析报告</button>`;
            headerActionsEl.hidden = false;
        } else {
            headerActionsEl.innerHTML = '';
            headerActionsEl.hidden = true;
        }
    }
    const reportCardHtml = hasReport
        ? `<div class="ats-report-head"><span class="ui-meta">用例结果</span>${renderTestOutcome(data)}</div>`
            + `<div class="ats-report-kpis">`
                + `<div class="ats-report-kpi"><span class="ats-report-kpi-label">用例总数</span><strong class="ats-report-kpi-val">${esc(reportSummary.total ?? '-')}</strong></div>`
                + `<div class="ats-report-kpi${Number.isFinite(passedNum) && passedNum > 0 ? ' is-ok' : ''}"><span class="ats-report-kpi-label">通过</span><strong class="ats-report-kpi-val">${esc(reportSummary.passed ?? '-')}</strong></div>`
                + `<div class="ats-report-kpi${Number.isFinite(failedNum) && failedNum > 0 ? ' is-danger' : ''}"><span class="ats-report-kpi-label">失败</span><strong class="ats-report-kpi-val">${esc(reportSummary.failed ?? '-')}</strong></div>`
                + `<div class="ats-report-kpi${Number.isFinite(failedNum) && failedNum > 0 ? ' is-warn' : ''}"><span class="ats-report-kpi-label">通过率</span><strong class="ats-report-kpi-val">${esc(passRateText)}</strong></div>`
            + `</div>`
            + (hasCounts && totalNum > 0
                ? `<div class="ats-report-ratio-bar" aria-hidden="true"><span class="ats-ratio-pass" style="width:${passPct.toFixed(2)}%"></span><span class="ats-ratio-fail" style="width:${failPct.toFixed(2)}%"></span></div>`
                : '')
            + `<div class="ats-report-meta-strip">`
                + `<div class="ats-report-meta-item"><span class="ui-meta">报告生成时间</span><span class="ats-val-mono">${esc(reportDisplayTime ? compactTime(reportDisplayTime) : '-')}</span></div>`
                + `<div class="ats-report-meta-item"><span class="ui-meta">归档报告 ID</span><span class="ats-val-mono ats-report-id" title="${esc(reportId || '')}">${esc(reportId || '-')}</span></div>`
            + `</div>`
            + (headerActionsEl ? '' : reportActions)
        : '';
    const emptyReportHtml = `<div class="ui-empty-state ui-empty-state--compact">${esc(terminal ? '本次任务已结束，未归档测试报告。' : `归档报告与分析将在测试完成后自动生成（当前处于 ${statusLabel(stage)} 阶段）。`)}</div>`;
    const reportEl = qs('trace-report');
    reportEl.dataset.empty = hasReport ? '0' : '1';
    reportEl.innerHTML = hasReport ? reportCardHtml : emptyReportHtml;
    if (typeof syncReportEmptyState === 'function') syncReportEmptyState(run, data);



}

function jumpToBuildLog(jobId) {
    if (activeWorkflowPane !== 'events' || !selectedRunId || jobId !== selectedRunTrace?.build_job_id) return;
    return selectRunView('build');
}
