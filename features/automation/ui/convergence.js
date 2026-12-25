// Automation convergence workbench chunk; loaded by page.html in dependency order.
let convergenceSessions = [];
let selectedConvergenceSessionId = '';
let selectedConvergenceDetail = null;
let selectedConvergenceEvidence = null;

const CONVERGENCE_STATUS_LABELS = {
    running_baseline: '基线运行中',
    awaiting_triage: '待诊断/提议补丁',
    awaiting_approval: '待人工审批',
    verifying: '定向验证中',
    ready_full_regression: '待全量回归',
    full_regression: '全量回归中',
    converged: '已收敛 PASS',
    halted: '已熔断停止',
    cancelled: '已取消',
};

function convergenceStatusLabel(status) {
    return CONVERGENCE_STATUS_LABELS[String(status || '')] || String(status || 'unknown');
}

function convergenceStatusTone(status) {
    const value = String(status || '');
    if (value === 'converged') return 'is-success';
    if (value === 'halted' || value === 'cancelled') return 'is-danger';
    if (value === 'awaiting_approval' || value === 'ready_full_regression') return 'is-warning';
    return 'is-info';
}

async function convergenceApiRequest(url, options = {}) {
    const reqOptions = {...options};
    if (reqOptions.body !== undefined) {
        reqOptions.headers = {'Content-Type': 'application/json', ...(reqOptions.headers || {})};
    }
    return api(url, reqOptions);
}

function renderConvergenceStats() {
    const host = qs('convergence-stats');
    if (!host) return;
    const total = convergenceSessions.length;
    const active = convergenceSessions.filter(item => !['converged', 'halted', 'cancelled'].includes(item.status)).length;
    const converged = convergenceSessions.filter(item => item.status === 'converged').length;
    const awaitingApproval = convergenceSessions.filter(item => item.status === 'awaiting_approval').length;
    host.innerHTML = [
        ['收敛会话总数', total, ''],
        ['进行中', active, 'is-info'],
        ['待审批补丁', awaitingApproval, awaitingApproval ? 'is-warning' : ''],
        ['已收敛 PASS', converged, converged ? 'is-success' : ''],
    ].map(([label, value, tone]) => (
        `<div class="stat-card ui-panel-frame ${tone}"><div class="stat-label">${esc(label)}</div><div class="stat-value">${esc(String(value))}</div></div>`
    )).join('');
}

function renderConvergenceList() {
    const tbody = qs('convergence-session-list');
    const empty = qs('convergence-list-empty');
    const emptyMsg = qs('convergence-list-empty-message');
    const emptyBtn = qs('convergence-empty-create');
    if (!tbody) return;
    renderConvergenceStats();

    const query = String(qs('convergence-search-filter')?.value || '').trim().toLowerCase();
    const statusFilter = String(qs('convergence-status-filter')?.value || '').trim();
    const items = convergenceSessions.filter(item => {
        if (statusFilter && item.status !== statusFilter) return false;
        if (query) {
            const hay = `${item.id} ${item.name} ${item.base_run_id} ${item.status}`.toLowerCase();
            if (!hay.includes(query)) return false;
        }
        return true;
    });

    if (!items.length) {
        tbody.innerHTML = '';
        if (empty) {
            empty.hidden = false;
            const orbit = empty.querySelector('[data-list-loading]');
            if (orbit) orbit.hidden = true;
        }
        if (emptyMsg) {
            emptyMsg.hidden = false;
            emptyMsg.textContent = convergenceSessions.length ? '无匹配的收敛会话' : '暂无智能收敛会话，可基于已完成的自动化任务创建';
        }
        if (emptyBtn) emptyBtn.hidden = false;
        return;
    }

    if (empty) empty.hidden = true;
    tbody.innerHTML = items.map(item => {
        const tone = convergenceStatusTone(item.status);
        const failDelta = `${item.baseline_failure_count ?? 0} → ${item.current_failure_count ?? 0}`;
        const canCancel = !['converged', 'halted', 'cancelled'].includes(item.status);
        return `<tr>
            <td><strong>${esc(item.name || item.id)}</strong><div class="ui-meta">${esc(item.id)}</div></td>
            <td><span class="ui-meta">${esc(item.base_run_id || '-')}</span></td>
            <td><span class="ui-status ${tone}">${esc(convergenceStatusLabel(item.status))}</span></td>
            <td>${esc(failDelta)}</td>
            <td>${esc(String(item.active_patch_count ?? 0))} 个补丁 / 第 ${esc(String(item.iteration_count ?? 0))} 轮</td>
            <td>${esc(String(item.flaky_quarantined_count ?? 0))}</td>
            <td>${esc(String(item.updated_at || '').replace('T', ' ').slice(0, 19))}</td>
            <td>
                <div class="ui-table-actions">
                    <button type="button" class="btn-xs primary" data-click="openConvergenceDetail" data-a0="${esc(item.id)}">工作台</button>
                    ${canCancel ? `<button type="button" class="btn-xs" data-click="cancelConvergenceSession" data-a0="${esc(item.id)}">取消</button>` : ''}
                </div>
            </td>
        </tr>`;
    }).join('');
}

function findConvergenceSessionForRun(runId) {
    const id = String(runId || '').trim();
    if (!id || !Array.isArray(convergenceSessions) || !convergenceSessions.length) return null;
    const matches = convergenceSessions.filter(item =>
        item && (
            item.base_run_id === id
            || item.latest_run_id === id
            || (Array.isArray(item.iterations) && item.iterations.some(it => it && it.run_id === id))
        )
    );
    if (!matches.length) return null;
    return matches.find(item => item.status !== 'cancelled') || matches[0];
}

async function openConvergenceForRun(runId) {
    const id = String(runId || '').trim();
    if (!id) return;
    const existing = findConvergenceSessionForRun(id);
    if (existing?.id) {
        await openConvergenceDetail(existing.id);
        return;
    }
    await openConvergenceCreateModal(id);
}

async function loadConvergenceSessions(options = {}) {
    return withAtsRead('convergence-sessions', options.signal, async signal => {
        const data = await convergenceApiRequest('/api/automation/convergence/sessions?limit=100', {signal});
        convergenceSessions = Array.isArray(data?.items) ? data.items : [];
        renderConvergenceList();
        if (typeof refreshRunConvergenceButtons === 'function') refreshRunConvergenceButtons();
        return true;
    });
}

function applyConvergenceFilters() {
    renderConvergenceList();
}

function resetConvergenceFilters() {
    if (qs('convergence-search-filter')) qs('convergence-search-filter').value = '';
    if (qs('convergence-status-filter')) qs('convergence-status-filter').value = '';
    renderConvergenceList();
}

async function openConvergenceCreateModal(preferredRunId = '') {
    const targetRunId = String(preferredRunId || '').trim();
    const select = qs('convergence-base-run');
    let selectedRun = null;
    if (select) {
        let runs = Array.isArray(atsRuns) ? atsRuns : [];
        if (!runs.length) {
            try {
                const data = await convergenceApiRequest('/api/automation/runs?limit=50');
                runs = Array.isArray(data?.items) ? data.items : (Array.isArray(data) ? data : []);
            } catch (_) { runs = []; }
        }
        selectedRun = targetRunId ? runs.find(run => run.id === targetRunId) || null : null;
        if (runs.length) {
            select.innerHTML = runs.map(run => {
                const label = `${run.id} (${statusLabel(run.status)}${run.project ? ` · ${run.project}` : ''})`;
                return `<option value="${esc(run.id)}">${esc(label)}</option>`;
            }).join('');
            if (targetRunId && !selectedRun) {
                select.insertAdjacentHTML('afterbegin', `<option value="${esc(targetRunId)}">${esc(targetRunId)}</option>`);
            }
            if (targetRunId) select.value = targetRunId;
        } else if (targetRunId) {
            select.innerHTML = `<option value="${esc(targetRunId)}">${esc(targetRunId)}</option>`;
            select.value = targetRunId;
        } else {
            select.innerHTML = '<option value="">暂无可用自动化运行记录</option>';
        }
    }
    const nameInput = qs('convergence-name');
    if (nameInput) {
        if (targetRunId) {
            const scope = [selectedRun?.test_type, selectedRun?.test_summary?.suite_version].filter(Boolean).join(' ');
            nameInput.value = scope ? `${scope} 收敛 (${targetRunId})` : `收敛会话 (${targetRunId})`;
        } else {
            nameInput.value = '';
        }
    }
    if (qs('convergence-auto-wake')) qs('convergence-auto-wake').checked = false;
    if (qs('convergence-wake-webhook-url')) qs('convergence-wake-webhook-url').value = '';
    if (qs('convergence-wake-cooldown')) qs('convergence-wake-cooldown').value = '120';
    setAtsDialog('convergence-create');
}

async function submitConvergenceCreate() {
    const name = String(qs('convergence-name')?.value || '').trim();
    const baseRunId = String(qs('convergence-base-run')?.value || '').trim();
    if (!name) { toast('请输入收敛会话名称'); return; }
    if (!baseRunId) { toast('请选择基线自动化任务'); return; }

    const rawPrefixes = String(qs('convergence-allowed-prefixes')?.value || '').trim();
    const allowedPathPrefixes = rawPrefixes
        ? rawPrefixes.split(/[\n,]+/).map(s => s.trim()).filter(Boolean)
        : [];
    const autoWakeEnabled = Boolean(qs('convergence-auto-wake')?.checked);
    const wakeWebhookUrl = String(qs('convergence-wake-webhook-url')?.value || '').trim();
    if (wakeWebhookUrl && !/^https?:\/\/\S+$/i.test(wakeWebhookUrl)) {
        toast('唤醒 Webhook URL 须以 http:// 或 https:// 开头');
        return;
    }
    const parsedCooldown = Number.parseInt(qs('convergence-wake-cooldown')?.value, 10);
    const wakeCooldownSeconds = Number.isFinite(parsedCooldown)
        ? Math.min(86400, Math.max(5, parsedCooldown))
        : 120;

    const body = {
        name,
        base_run_id: baseRunId,
        policy: {
            max_iterations: Math.max(1, Number.parseInt(qs('convergence-max-iterations')?.value, 10) || 8),
            max_stagnant_rounds: Math.max(1, Number.parseInt(qs('convergence-max-stagnant')?.value, 10) || 3),
            auto_approve_within_allowlist: Boolean(qs('convergence-auto-approve')?.checked),
            allowed_path_prefixes: allowedPathPrefixes,
            anti_cheat_enabled: Boolean(qs('convergence-anti-cheat')?.checked ?? true),
            enable_incremental_mapping: Boolean(qs('convergence-incremental-map')?.checked ?? true),
            auto_wake_enabled: autoWakeEnabled,
            wake_webhook_url: wakeWebhookUrl,
            wake_cooldown_seconds: wakeCooldownSeconds,
        },
    };
    try {
        const created = await convergenceApiRequest('/api/automation/convergence/sessions', {
            method: 'POST',
            body: JSON.stringify(body),
        });
        toast('已创建智能收敛会话');
        closeAtsDialog();
        await loadConvergenceSessions();
        if (created?.id) await openConvergenceDetail(created.id);
    } catch (error) {
        toast(error.message || '创建收敛会话失败');
    }
}

function renderConvergenceDetail() {
    const session = selectedConvergenceDetail;
    const evidence = selectedConvergenceEvidence;
    if (!session) return;

    const title = qs('convergence-detail-title');
    if (title) title.textContent = `收敛工作台 · ${session.name || session.id}`;

    const summaryHost = qs('convergence-detail-summary');
    if (summaryHost) {
        const tone = convergenceStatusTone(session.status);
        const policy = session.policy || {};
        const wakeInfo = policy.auto_wake_enabled
            ? `<div class="ui-meta">自动唤醒：<strong>已开启</strong>（冷却 ${esc(String(policy.wake_cooldown_seconds ?? 120))}s${policy.wake_webhook_url ? ` · ${esc(policy.wake_webhook_url)}` : ''}）</div>`
            : '';
        summaryHost.innerHTML = `
            <div class="ui-meta">状态：<span class="ui-status ${tone}">${esc(convergenceStatusLabel(session.status))}</span></div>
            <div class="ui-meta">基线失败：<strong>${esc(String(session.baseline_failure_count ?? 0))}</strong> → 当前剩余：<strong>${esc(String(session.current_failure_count ?? 0))}</strong></div>
            <div class="ui-meta">活跃补丁：<strong>${esc(String(session.active_patch_count ?? 0))}</strong> · 轮次：<strong>${esc(String(session.iteration_count ?? 0))}</strong> · Flaky 隔离：<strong>${esc(String(session.flaky_quarantined_count ?? 0))}</strong></div>
            ${wakeInfo}
            ${session.halt_reason ? `<div class="ui-status is-danger">熔断/停止原因：${esc(session.halt_reason)}</div>` : ''}
        `;
    }

    const clustersHost = qs('convergence-clusters-body');
    const clusters = Array.isArray(evidence?.clusters) ? evidence.clusters : (session.latest_clusters || []);
    if (clustersHost) {
        if (!clusters.length) {
            clustersHost.innerHTML = '<tr><td colspan="4" class="table-placeholder">当前无待处理的失败聚类</td></tr>';
        } else {
            clustersHost.innerHTML = clusters.map(cluster => `<tr>
                <td><code>${esc(cluster.cluster_id || '')}</code></td>
                <td>${esc(cluster.module || '')}</td>
                <td class="ui-col-num"><strong>${esc(String(cluster.count ?? 0))}</strong></td>
                <td><div>${esc(cluster.signature || '')}</div><div class="ui-meta">${esc((cluster.class_hints || []).slice(0, 3).join(', '))}</div></td>
            </tr>`).join('');
        }
    }

    const itersHost = qs('convergence-iterations-body');
    const iterations = Array.isArray(session.iterations) ? session.iterations : [];
    if (itersHost) {
        if (!iterations.length) {
            itersHost.innerHTML = '<tr><td colspan="6" class="table-placeholder">暂无迭代记录</td></tr>';
        } else {
            itersHost.innerHTML = iterations.map(it => {
                const proposal = it.patch_proposal || {};
                const diff = it.diff || {};
                const diffText = diff.fixed_count !== undefined
                    ? `修好 ${diff.fixed_count} / 残留 ${diff.persisting_count ?? 0} / 回归 ${diff.regressed_count ?? 0}`
                    : '-';
                const actions = it.status === 'awaiting_approval'
                    ? `<div class="ui-table-actions">
                        <button type="button" class="btn-xs primary" data-click="approveConvergenceIteration" data-a0="${esc(session.id)}" data-a1="${esc(it.id)}">审批通过</button>
                        <button type="button" class="btn-xs" data-click="rejectConvergenceIteration" data-a0="${esc(session.id)}" data-a1="${esc(it.id)}">驳回</button>
                       </div>`
                    : `<span class="ui-meta">${esc(it.decision || '-')}</span>`;
                return `<tr>
                    <td>#${esc(String(it.iteration_index))}</td>
                    <td>${esc(it.phase || '')}</td>
                    <td>${esc(it.status || '')}</td>
                    <td>${esc(proposal.summary || '-')}</td>
                    <td>${esc(diffText)}</td>
                    <td>${actions}</td>
                </tr>`;
            }).join('');
        }
    }

    const fullRegBtn = qs('convergence-full-regression-btn');
    if (fullRegBtn) {
        fullRegBtn.disabled = !['ready_full_regression', 'awaiting_triage'].includes(session.status);
    }
    const proposalForm = qs('convergence-proposal-section');
    if (proposalForm) {
        proposalForm.hidden = !['awaiting_triage', 'ready_full_regression'].includes(session.status);
    }
}

async function openConvergenceDetail(sessionId) {
    selectedConvergenceSessionId = String(sessionId || '');
    if (!selectedConvergenceSessionId) return;
    try {
        const detail = await convergenceApiRequest(
            `/api/automation/convergence/sessions/${encodeURIComponent(selectedConvergenceSessionId)}?sync=true`,
        );
        const evidence = await convergenceApiRequest(
            `/api/automation/convergence/sessions/${encodeURIComponent(selectedConvergenceSessionId)}/evidence`,
        );
        selectedConvergenceDetail = detail;
        selectedConvergenceEvidence = evidence;
        if (qs('convergence-export-output')) {
            qs('convergence-export-output').hidden = true;
            qs('convergence-export-output').textContent = '';
        }
        renderConvergenceDetail();
        setAtsDialog('convergence-detail');
    } catch (error) {
        toast(error.message || '加载收敛会话详情失败');
    }
}

async function refreshConvergenceDetail() {
    if (!selectedConvergenceSessionId) return;
    await openConvergenceDetail(selectedConvergenceSessionId);
    await loadConvergenceSessions();
}

async function submitConvergenceProposal() {
    if (!selectedConvergenceSessionId) return;
    const summary = String(qs('convergence-patch-summary')?.value || '').trim();
    const unifiedDiff = String(qs('convergence-patch-diff')?.value || '');
    const verificationPhase = String(qs('convergence-patch-phase')?.value || 'targeted');
    if (!summary) { toast('请输入补丁摘要'); return; }
    if (!unifiedDiff.trim()) { toast('请输入 Unified Diff 补丁内容'); return; }

    try {
        const res = await convergenceApiRequest(
            `/api/automation/convergence/sessions/${encodeURIComponent(selectedConvergenceSessionId)}/proposals`,
            {
                method: 'POST',
                body: JSON.stringify({
                    summary,
                    unified_diff: unifiedDiff,
                    verification_phase: verificationPhase,
                }),
            },
        );
        toast(res?.auto_approved ? '补丁已自动放行并派发定向验证' : '补丁提案已提交，等待人工审批');
        if (qs('convergence-patch-summary')) qs('convergence-patch-summary').value = '';
        if (qs('convergence-patch-diff')) qs('convergence-patch-diff').value = '';
        await refreshConvergenceDetail();
    } catch (error) {
        toast(error.message || '补丁提交被拒绝');
    }
}

async function approveConvergenceIteration(sessionId, iterationId) {
    try {
        await convergenceApiRequest(
            `/api/automation/convergence/sessions/${encodeURIComponent(sessionId)}/iterations/${encodeURIComponent(iterationId)}/approve`,
            {method: 'POST', body: '{}'},
        );
        toast('已审批通过并派发验证任务');
        await refreshConvergenceDetail();
    } catch (error) {
        toast(error.message || '审批失败');
    }
}

async function rejectConvergenceIteration(sessionId, iterationId) {
    try {
        await convergenceApiRequest(
            `/api/automation/convergence/sessions/${encodeURIComponent(sessionId)}/iterations/${encodeURIComponent(iterationId)}/reject`,
            {method: 'POST', body: JSON.stringify({reason: 'Rejected in UI'})},
        );
        toast('已驳回补丁提案');
        await refreshConvergenceDetail();
    } catch (error) {
        toast(error.message || '驳回失败');
    }
}

async function triggerConvergenceFullRegression() {
    if (!selectedConvergenceSessionId) return;
    try {
        await convergenceApiRequest(
            `/api/automation/convergence/sessions/${encodeURIComponent(selectedConvergenceSessionId)}/full-regression`,
            {method: 'POST', body: '{}'},
        );
        toast('已派发全量回归验证任务');
        await refreshConvergenceDetail();
    } catch (error) {
        toast(error.message || '触发全量回归失败');
    }
}

async function exportConvergencePatches() {
    if (!selectedConvergenceSessionId) return;
    try {
        const exported = await convergenceApiRequest(
            `/api/automation/convergence/sessions/${encodeURIComponent(selectedConvergenceSessionId)}/export-patches`,
        );
        const output = qs('convergence-export-output');
        if (output) {
            output.hidden = false;
            output.textContent = exported?.combined_unified_diff || JSON.stringify(exported, null, 2);
        }
        toast(`已导出 ${exported?.patch_series?.length || 0} 个验证通过补丁`);
    } catch (error) {
        toast(error.message || '导出补丁序列失败');
    }
}

async function cancelConvergenceSession(sessionId) {
    const targetId = String(sessionId || selectedConvergenceSessionId || '');
    if (!targetId) return;
    try {
        await convergenceApiRequest(
            `/api/automation/convergence/sessions/${encodeURIComponent(targetId)}/cancel`,
            {method: 'POST', body: JSON.stringify({reason: 'Cancelled from UI'})},
        );
        toast('收敛会话已取消');
        if (selectedConvergenceSessionId === targetId) closeAtsDialog();
        await loadConvergenceSessions();
    } catch (error) {
        toast(error.message || '取消会话失败');
    }
}
