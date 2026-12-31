// Model questions share one renderer across project tools and commands.
const agentQuestionValues = new Map();

function clearAgentQuestions() {
    agentQuestionValues.clear();
}

function renderAgentQuestion(message, session) {
    const fields = message.data?.question?.fields || [];
    const active = session.agent_question?.id === message.id && session.status !== 'thinking';
    const values = agentQuestionValues.get(message.id) || {};
    const controls = fields.map(field => {
        const name = String(field.name || '');
        const value = values[name] || '';
        const attributes = `data-agent-choice="${escapeHtml(name)}" data-change="updateAgentQuestionValue"
            data-a0="${escapeHtml(message.id)}" data-a1="${escapeHtml(name)}" data-r2="value" ${active ? '' : 'disabled'}`;
        const options = field.options || [];
        const control = options.length
            ? `<select ${attributes}><option value="">请选择${escapeHtml(field.label)}</option>${options.map(option =>
                `<option value="${escapeHtml(option.value)}" ${option.value === value ? 'selected' : ''}>${escapeHtml(option.label)}</option>`
            ).join('')}</select>`
            : `<input type="text" maxlength="2048" value="${escapeHtml(value)}" ${attributes}
                data-input="updateAgentQuestionValue" placeholder="请输入${escapeHtml(field.label)}">`;
        return `<label class="agent-question-field">${escapeHtml(field.label)}${field.required ? ' *' : ''}${control}</label>`;
    }).join('');
    return `<div class="agent-question" id="agent-question-${escapeHtml(message.id)}">${controls}
        <div class="agent-actions"><button class="btn-xs" data-click="submitAgentQuestion" data-a0="${escapeHtml(message.id)}"
            ${active ? '' : 'disabled'} data-busy-size="long">提交选择，继续规划</button></div></div>`;
}

function updateAgentQuestionValue(messageId, name, value) {
    const values = agentQuestionValues.get(messageId) || {};
    values[name] = value;
    agentQuestionValues.set(messageId, values);
}

async function submitAgentQuestion(messageId) {
    const form = document.getElementById(`agent-question-${messageId}`);
    if (!form) return;
    const values = {};
    form.querySelectorAll('[data-agent-choice]').forEach(control => {
        values[control.dataset.agentChoice] = control.value;
    });
    await sendAgentAction('agent_choices', JSON.stringify({question_id: messageId, values}), '提交资源选择');
}

let agentSessionId = '';
let agentPollTimer = null;
let agentRequestEpoch = 0;
let agentMutationPending = null;
let agentCancelPending = false;
let agentPollFlight = null;

const AGENT_CANCELLABLE_STATUSES = new Set([
    'thinking', 'planning', 'running', 'monitoring', 'analyzing', 'awaiting_authorization',
]);
const AGENT_TERMINAL_STATUSES = new Set([
    'idle', 'done', 'completed', 'error', 'failed', 'cancelled',
]);

function isAgentSessionCancellable(session = agentCurrentSession) {
    if (agentCancelPending || !agentSessionId) return false;
    if (agentMutationPending) return true;
    if (!session) return false;
    const status = String(session.status || '').trim().toLowerCase();
    if (AGENT_TERMINAL_STATUSES.has(status)) return false;
    if (AGENT_CANCELLABLE_STATUSES.has(status)) return true;
    return Boolean(session.agent_thinking || session.agent_image_busy || session.active_run);
}

function syncAgentCancelButton(session = agentCurrentSession) {
    const btn = $('agent-cancel-btn');
    if (!btn) return;
    const cancellable = isAgentSessionCancellable(session);
    btn.disabled = !cancellable;
    btn.setAttribute('aria-disabled', cancellable ? 'false' : 'true');
    btn.classList.toggle('btn-danger-quiet', cancellable);
    btn.title = cancellable
        ? '取消当前正在执行或等待处理的任务'
        : '当前无可取消的活动任务';
}

function invalidateAgentRequests() {
    agentPollFlight?.controller.abort();
    agentRequestEpoch += 1;
    agentMutationPending = null;
    agentPollFlight = null;
    syncAgentCancelButton();
}

function beginAgentMutation() {
    invalidateAgentRequests();
    const token = {epoch: agentRequestEpoch, sessionId: agentSessionId};
    agentMutationPending = token;
    syncAgentCancelButton();
    return token;
}

function isCurrentAgentRequest(token) {
    return token.epoch === agentRequestEpoch && token.sessionId === agentSessionId;
}

function finishAgentMutation(token) {
    if (agentMutationPending === token) agentMutationPending = null;
    syncAgentCancelButton();
}
let agentInitialized = false;
let agentInputHistory = [];
let agentHistoryIndex = -1;  // -1 = not browsing history
let agentModelStatusLoaded = false;
let agentModelStatusFlight = null;
let agentElevationFlight = null;
let agentImageDrafts = [];
let agentImagePasteFlight = false;
let agentImageSendFlight = false;
let agentImageDraftGeneration = 0;
const AGENT_IMAGE_MAX_BYTES = 4 * 1024 * 1024;

function renderAgentImageDrafts() {
    const panel = $('agent-image-previews');
    if (!panel) return;
    panel.replaceChildren();
    panel.hidden = agentImageDrafts.length === 0;
    agentImageDrafts.forEach((item, index) => {
        const card = document.createElement('div');
        card.className = 'agent-image-preview';
        const image = document.createElement('img');
        image.src = item.data;
        image.alt = '待发送图片 ' + (index + 1);
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'agent-image-remove';
        remove.textContent = '×';
        remove.title = '移除图片';
        remove.setAttribute('aria-label', '移除图片 ' + (index + 1));
        remove.disabled = agentImageSendFlight;
        remove.addEventListener('click', () => {
            if (agentImageSendFlight) return;
            agentImageDrafts = agentImageDrafts.filter(value => value !== item);
            renderAgentImageDrafts();
        });
        card.append(image, remove);
        panel.append(card);
    });
    const execute = document.querySelector('.agent-composer .agent-execute-action');
    if (execute) execute.disabled = agentImageDrafts.length > 0 || agentImagePasteFlight || agentImageSendFlight;
}

function clearAgentImageDrafts() {
    agentImageDraftGeneration++;
    agentImageDrafts = [];
    renderAgentImageDrafts();
}

async function pasteAgentImages(event) {
    const items = Array.from(event.clipboardData?.items || []);
    const files = items.filter(item => item.kind === 'file' && item.type.startsWith('image/'))
        .map(item => item.getAsFile()).filter(Boolean);
    if (!files.length) return;
    event.preventDefault();
    if (agentImagePasteFlight || agentImageSendFlight) return;
    if (files.some(file => !['image/png', 'image/jpeg', 'image/webp'].includes(file.type))) {
        showToast('仅支持 PNG、JPEG、WebP 图片', 'warning');
        return;
    }
    if (agentImageDrafts.length + files.length > 3 ||
        agentImageDrafts.reduce((total, item) => total + item.size, 0) +
        files.reduce((total, file) => total + file.size, 0) > AGENT_IMAGE_MAX_BYTES) {
        showToast('每次最多 3 张图片，总大小不超过 4 MB', 'warning');
        return;
    }
    const generation = agentImageDraftGeneration;
    agentImagePasteFlight = true;
    renderAgentImageDrafts();
    try {
        const images = await Promise.all(files.map(file => new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = () => resolve({data: String(reader.result), size: file.size});
            reader.onerror = reader.onabort = reject;
            reader.readAsDataURL(file);
        })));
        if (generation === agentImageDraftGeneration) agentImageDrafts.push(...images);
    } catch (_) {
        showToast('无法读取剪贴板图片，请重新粘贴', 'warning');
    } finally {
        agentImagePasteFlight = false;
        renderAgentImageDrafts();
    }
}
let agentRetryId = '';
let agentCurrentSession = null;
let agentSessionDirectory = [];
let agentDirectoryFlight = null;
let agentDirectoryStateKey = '';
const agentHandledAutoOpenMessageIds = new Set();

function agentModelStatusText(status) {
    const providers = status?.providers || [];
    const providerName = status?.local_provider || status?.primary_provider || '';
    const provider = providers.find(item => item.provider === providerName) || providers[0];
    if (!provider) return {text: '分析模型：未配置', state: 'unavailable', title: '未配置可用的 AI 分析模型'};
    const label = provider.local ? '本地模型' : '分析模型';
    if (provider.available === true) {
        const latency = Number.isFinite(provider.latency_ms) ? ` · ${formatLatencyMs(provider.latency_ms)}` : '';
        return {text: `${label}：可用${latency}`, state: 'available', title: `${provider.name} / ${provider.model}`};
    }
    if (provider.state === 'credential_missing') {
        return {text: `${label}：缺少密钥`, state: 'credential_missing', title: provider.error || '请配置对应 API key 环境变量'};
    }
    if (provider.available === false || ['disabled', 'incomplete', 'unavailable'].includes(provider.state)) {
        return {text: `${label}：不可用`, state: 'unavailable', title: provider.error || '模型配置不完整或探测失败'};
    }
    return {text: `${label}：待检测`, state: 'ready_to_probe', title: `${provider.name} / ${provider.model}；点击“检测”执行一次最小推理`};
}

function loadAgentModelStatus(probe = false, quiet = false) {
    if (agentModelStatusFlight) return agentModelStatusFlight;
    agentModelStatusFlight = fetchAgentModelStatus(probe, quiet).finally(() => {
        agentModelStatusFlight = null;
    });
    return agentModelStatusFlight;
}

async function fetchAgentModelStatus(probe, quiet) {
    const label = $('agent-model-status');
    const button = $('agent-model-check');
    if (!label || !button) return;
    if (probe) {
        setActionButtonBusy(button, true, '检测中');
        label.textContent = '分析模型：检测中…';
        label.dataset.state = 'loading';
    }
    try {
        const result = await window.GmsApi.requestJson(`/api/config/ai${probe ? '?probe=true' : ''}`, {requireSuccess: true});
        const view = agentModelStatusText(result.data?.status);
        label.textContent = view.text;
        label.dataset.state = view.state;
        label.title = `${view.title}。该模型用于报告/知识分析；对话引擎状态单独显示。`;
        if (probe && !quiet) showToast(view.state === 'available' ? 'AI 分析模型可用' : view.text, view.state === 'available' ? 'success' : 'warning');
    } catch (error) {
        label.textContent = '分析模型：不可用';
        label.dataset.state = 'unavailable';
        label.title = error.message;
        if (probe && !quiet) showToast(`模型检测失败: ${error.message}`, 'warning');
    } finally {
        agentModelStatusLoaded = true;
        setActionButtonBusy(button, false);
    }
}

function getAgentWorkspaceContext() {
    const context = window.GmsWorkspace?.get?.() || {};
    return {
        scope_mode: context.scope_mode || 'single',
        worker_id: context.worker_id || workspaceLocalWorkerId(),
        device_ids: Array.isArray(context.device_ids) ? context.device_ids : [],
        suite_key: context.suite_key || '',
        suite_path: context.suite_path || '',
        cluster_job_id: context.cluster_job_id || '',
        attempt_id: context.attempt_id || '',
        automation_run_id: context.automation_run_id || '',
        report_id: context.report_id || '',
        report_timestamp: context.report_timestamp || '',
        artifact_id: context.artifact_id || '',
        gerrit_change_id: context.gerrit_change_id || '',
        gerrit_patchset: context.gerrit_patchset || '',
        redmine_issue_id: context.redmine_issue_id || '',
        origin_page: 'agent'
    };
}

function applyAgentSessionWorkspace(session) {
    const context = session?.workspace_context;
    if (!context || typeof context !== 'object') return;
    const current = getAgentWorkspaceContext();
    // 空闲会话仅供展示，不覆盖当前工作区选择。
    const authoritative = ['planning', 'running', 'monitoring', 'analyzing'].includes(session?.status)
        || Boolean(context.cluster_job_id || context.automation_run_id);
    if (authoritative) {
        const changed = Object.keys(context).some(key => JSON.stringify(current[key]) !== JSON.stringify(context[key]));
        if (changed) window.GmsWorkspace?.update(context, {source: 'agent'});
    }
}

function getAgentStatusLabel(status) {
    const labels = {
        idle: '空闲',
        planning: '待确认',
        running: '测试中',
        monitoring: '监控中',
        analyzing: '分析中',
        done: '完成',
        error: '异常',
        cancelled: '已取消',
        awaiting_authorization: '等待授权',
        thinking: '思考中'
    };
    return labels[status] || status || '空闲';
}

function getCurrentPageName() {
    const active = document.querySelector('.page-content.active');
    return active?.id?.replace(/^page-/, '') || '';
}

function formatAgentTime(value) {
    return formatLocalTimestamp(value, {precision: 'time', fallback: ''});
}

// Format displayed timestamps without changing stored evidence or guessing missing offsets.
function formatAgentProseTimestamps(value) {
    let anchor = null;
    let fence = '';
    const full = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2}(?:\.\d+)?)(Z|[+-]\d{2}:\d{2})$/;
    const clock = /^(\d{2}:\d{2}:\d{2}(?:\.\d+)?)(Z|[+-]\d{2}:\d{2})$/;
    const wallTime = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?$/;
    const tokens = /https?:\/\/[^\s]+|`[^`\n]+`|(?<![\w./:+-])(?:(?:\d{4}-\d{2}-\d{2}[T ])?\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})|\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?)(?![\w./:+-])/g;
    function localize(token) {
        if (wallTime.test(token)) {
            // Offset-free wall times retain their original clock value.
            anchor = null;
            return formatLocalTimestamp(token, {fallback: token});
        }
        const match = full.exec(token);
        if (match) {
            const local = formatLocalTimestamp(token, {fallback: ''});
            if (!local) return token;
            anchor = {date: match[1], offset: match[3], localDate: local.slice(0, 10)};
            return local;
        }
        const short = clock.exec(token);
        // A clock without a date is not an independent instant. Only use a
        // preceding explicitly dated timestamp in the same paragraph/offset.
        if (!short || !anchor || short[2] !== anchor.offset) return token;
        const local = formatLocalTimestamp(anchor.date + 'T' + token, {fallback: ''});
        if (!local) return token;
        return local.slice(0, 10) === anchor.localDate ? local.slice(11) : local;
    }
    return String(value ?? '').split(/(\r\n|\r|\n)/).map((line, index) => {
        if (index % 2) return line;
        const marker = line.trim().match(/^(`{3,}|~{3,})/);
        if (marker) {
            if (!fence) fence = marker[1];
            else if (marker[1][0] === fence[0] && marker[1].length >= fence.length
                     && line.trim() === marker[1]) fence = '';
            anchor = null;
            return line;
        }
        if (fence) return line;
        if (!line.trim()) anchor = null;
        return line.replace(tokens, token => {
            if (token.startsWith('http')) return token;
            if (token.startsWith('`')) return '`' + localize(token.slice(1, -1)) + '`';
            return localize(token);
        });
    }).join('');
}

function formatAgentMessageContent(message) {
    const content = String(message.content ?? '');
    return message.role === 'user' ? content : formatAgentProseTimestamps(content);
}

function formatAgentStepDetail(step) {
    const detail = String(step.detail || '');
    if (!step.data?.redmine_run_id && step.data?.kind !== 'redmine_status_query') {
        // Structured tool summaries are prose; raw execution logs must remain unchanged.
        const summary = step.data?.kind === 'timestamped_summary'
            || /^(?:Redmine 统计结果（|安全审计日志 \d+ 条：)/.test(detail);
        return summary ? formatAgentProseTimestamps(detail) : detail;
    }
    return formatAgentProseTimestamps(detail.replace(/^最近活动：([^\n]+)$/m, (line, stamp) => {
        const local = formatLocalTimestamp(stamp, {precision: 'time', fallback: ''});
        return local ? '最近活动：' + local : line;
    }));
}

function getAgentMessageTone(message) {
    const content = message?.content || '';
    if (message?.kind === 'plan' || /生成执行计划|需要确认|确认后开始/.test(content)) return 'plan';
    if (/失败|异常|没有可用|不能执行|error/i.test(content)) return 'error';
    if (/完成|已启动|已取消|成功/.test(content)) return 'success';
    return '';
}

function renderAgentPlanContent(content) {
    const lines = String(content || '').split('\n').map(line => line.trim()).filter(Boolean);
    const intro = [];
    const fields = [];
    const notes = [];

    lines.forEach(line => {
        const item = line.replace(/^\s*- /, '');
        const idx = item.indexOf(':');
        if (/^\s*- /.test(line) && idx > 0) {
            fields.push([item.slice(0, idx).trim(), item.slice(idx + 1).trim()]);
        } else if (/输入|当前没有|不能执行|存在阻塞|解决后|重新规划/.test(line)) {
            notes.push(line.replace(/^\s+/, ''));
        } else {
            intro.push(line);
        }
    });

    const introHtml = intro.length ? `<div style="margin-bottom: 10px;">${escapeHtml(intro.join('\n'))}</div>` : '';
    const gridHtml = fields.length ? `
        <div class="agent-plan-grid">
            ${fields.map(([key, value]) => `
                <div class="agent-plan-key">${escapeHtml(key)}</div>
                <div class="agent-plan-value">${escapeHtml(value || '-')}</div>
            `).join('')}
        </div>
    ` : '';
    const noteHtml = notes.length ? `<div class="agent-plan-note">${escapeHtml(notes.join('\n'))}</div>` : '';
    return introHtml + gridHtml + noteHtml;
}

function openAgentImagePreview(button) {
    if (document.querySelector('.agent-image-viewer-modal.show')) return;
    const thumbnail = button.querySelector('img');
    if (!thumbnail) return;
    const chat = $('agent-chat-messages');
    const sessionId = agentSessionId;
    const scrollTop = chat?.scrollTop || 0;
    const modal = document.createElement('div');
    modal.id = 'agent-image-viewer-modal';
    modal.className = 'modal agent-image-viewer-modal';
    modal.setAttribute('aria-label', '图片预览');
    modal.tabIndex = -1;
    const image = document.createElement('img');
    image.alt = thumbnail.alt;
    image.hidden = true;
    const status = document.createElement('div');
    status.className = 'agent-image-viewer-status';
    status.setAttribute('role', 'status');
    status.textContent = '正在加载图片…';
    image.addEventListener('load', () => {
        if (!image.naturalWidth || !image.naturalHeight) return;
        image.style.setProperty('--agent-image-ratio', String(image.naturalWidth / image.naturalHeight));
        image.hidden = false;
        status.hidden = true;
    });
    image.addEventListener('error', () => {
        image.hidden = true;
        status.hidden = false;
        status.textContent = '图片不存在或无法读取。';
    });
    const frame = document.createElement('div');
    frame.className = 'agent-image-viewer-frame';
    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'modal-close agent-image-viewer-close';
    close.setAttribute('aria-label', '关闭');
    close.title = '关闭';
    close.textContent = '×';
    close.addEventListener('click', () => ModalManager.close(modal.id));
    frame.append(image, status, close);
    modal.append(frame);
    ModalManager.onClose(modal.id, () => {
        if (chat && sessionId === agentSessionId) {
            chat.scrollTop = scrollTop;
            requestAnimationFrame(() => {
                if (agentSessionId !== sessionId || document.querySelector('.modal.show')) return;
                const current = [...chat.querySelectorAll('.agent-message-images button')]
                    .find(item => item.querySelector('img')?.src === thumbnail.src);
                current?.focus({preventScroll: true});
            });
        }
    });
    modal.addEventListener('click', event => {
        if (event.target === modal) ModalManager.close(modal.id);
    });
    ModalManager.registerDynamic(modal);
    image.src = thumbnail.getAttribute('src');
}

function renderAgentAnswer(content) {
    return GmsMarkdown.render(content, 'agent');
}

const AGENT_FEEDBACK_REASONS = Object.freeze({
    wrong_source: '来源选错',
    missing_evidence: '漏查或缺少原文',
    wrong_scope: '版本或适用条件错误',
    wrong_value: '数值、日期或命令错误',
    wrong_diagnosis: '诊断结论错误',
});

function renderAgentAnswerFeedback(message) {
    const data = message.data || {};
    if (!message.id || message.role !== 'assistant'
        || !(data.knowledge_route || data.gms_policy_lookup || data.redmine_analysis_final)) return '';
    const saved = AGENT_FEEDBACK_REASONS[data.answer_feedback?.reason];
    return `<details class="agent-knowledge-sources">
        <summary>${saved ? `已标记 · ${escapeHtml(saved)}` : '标记回答有误'}</summary>
        <form class="ui-toolbar agent-feedback-controls" data-agent-feedback-id="${escapeHtml(message.id)}">
            <select class="combo-box ui-control ui-control--dense" aria-label="问题类型" required><option value="">请选择问题类型</option>
            ${Object.entries(AGENT_FEEDBACK_REASONS).map(([value, label]) =>
                `<option value="${value}" ${data.answer_feedback?.reason === value ? 'selected' : ''}>${label}</option>`).join('')}
            </select><button type="submit" class="btn-xs ui-control ui-control--dense" data-busy-size="plain">保存标记</button>
        </form>
    </details>`;
}

async function saveAgentAnswerFeedback(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const sessionId = agentSessionId;
    const messageId = form.dataset.agentFeedbackId;
    const reason = form.querySelector('select')?.value;
    const button = form.querySelector('button');
    if (!sessionId || !messageId || !Object.hasOwn(AGENT_FEEDBACK_REASONS, reason) || button.disabled) return;
    button.disabled = true;
    try {
        const response = await apiCall(`/api/agent/sessions/${encodeURIComponent(sessionId)}/messages/${encodeURIComponent(messageId)}/feedback`,
            'PUT', {reason}, {silentToast: true});
        if (!response.success) throw new Error('feedback response failed');
        if (agentCurrentSession?.session_id !== sessionId) return;
        const message = agentCurrentSession.messages?.find(item => item.id === messageId);
        if (message) message.data.answer_feedback = response.data.feedback;
        const label = form.parentElement?.querySelector('summary');
        if (label) label.textContent = `已标记 · ${AGENT_FEEDBACK_REASONS[reason]}`;
    } catch (_) {
        if (agentSessionId === sessionId) showToast('标记未保存，请重试', 'error');
    } finally {
        button.disabled = false;
    }
}

function renderAgentMessages(session) {
    const container = $('agent-chat-messages');
    if (!container) return;

    const previousTop = container.scrollTop;
    const sessionKey = String(session?.session_id || '');
    const followLatest = container.dataset.renderedSession !== sessionKey
        || container.scrollHeight - container.clientHeight - previousTop <= 24;
    container.dataset.renderedSession = sessionKey;
    const messages = session?.messages || [];
    if (!messages.length) {
        container.innerHTML = '<div class="agent-chat-empty ui-empty-state">可以问：每个页面功能、rk3572设备、最近报告、测试套件、VPN状态；也可以说：跑 CtsWifiTestCases，失败 retry 2 次并分析报告</div>';
        container.scrollTop = 0;
        return;
    }

    container.innerHTML = messages.map(message => {
        const isUser = message.role === 'user';
        const data = message.data || {};
        const plan = data.plan || null;
        const kind = message.kind || 'text';
        const reportTimestamp = data.report_timestamp || '';
        const apkTaskId = data.analysis?.apk_source_analysis?.task_id || '';
        const targetPage = data.page || '';
        const quickActions = data.quick_actions || [];
        const tone = getAgentMessageTone(message);
        const roleLabel = isUser ? '你' : '助理';
        const isPlanLike = kind === 'plan' || plan;
        let actions = '';

        if (plan && plan.type === 'workflow_draft') {
            const planReady = plan.preflight?.ready && session.status !== 'thinking';
            const planBlocks = plan.preflight?.blocks || [];
            const needsElevation = !planReady && planBlocks.some(item => item.stage === 'permission' && item.elevation_required);
            const blockers = planBlocks.map(item => item.reason || item.stage).join('；')
                || '资源预检未通过，请点击重新规划刷新';
            // 多阶段工作流：重新规划走显式 plan 操作（保留实体并升版本）。
            actions += `
                <div class="agent-actions">
                    ${needsElevation ? '<button class="btn-xs" data-click="sendAgentAction" data-a0="workflow_elevate_replan" data-a1="{}" data-a2="管理员授权并刷新" data-busy-size="long">管理员授权并刷新</button>' : ''}
                    <button class="btn-xs" data-click="sendAgentMessage" data-a0="false" data-a1="重新规划" data-busy-size="plain">重新规划</button>
                    <button class="btn-xs" data-click="sendAgentMessage" data-a0="false" data-a1="取消计划" data-busy-size="plain">取消计划</button>
                    <button class="btn-xs" data-click="confirmAgentPlan" ${planReady ? '' : 'disabled'}
                        title="${escapeHtml(session.status === 'thinking' ? 'Agent 正在规划，请稍候' : planReady ? '确认后执行当前计划' : blockers)}" data-busy-size="plain">确认执行</button>
                </div>
                ${plan.preflight?.ready ? '' : `<div class="agent-plan-note">暂不可执行：${escapeHtml(blockers)}。解决后点击“重新规划”刷新。</div>`}
            `;
        } else if (plan && session.status === 'planning') {
            actions += `
                <div class="agent-actions">
                    <button class="btn-xs" data-click="confirmAgentPlan" data-busy-size="plain">确认执行</button>
                    <button class="btn-xs" data-click="sendAgentMessage" data-a0="false" data-a1="重新规划" data-busy-size="plain">重新规划</button>
                </div>
            `;
        }

        if (reportTimestamp) {
            actions += `
                <div class="agent-actions">
                    <button class="btn-xs" data-click="openAgentReportAnalysis" data-a0="${escapeJsAttr(reportTimestamp)}" data-busy-size="long">打开报告分析</button>
                    <button class="btn-xs" data-click="switchPage" data-a0="reports" data-a1="null">报告管理</button>
                    ${apkTaskId ? `<button class="btn-xs" data-click="openAgentApkAnalysis" data-a0="${escapeJsAttr(apkTaskId)}" data-busy-size="long">打开APK分析</button>` : ''}
                </div>
            `;
        }

        // Quick actions from response generator
        if (quickActions.length > 0) {
            const actionBtns = quickActions.map(a => {
                if (a.page) {
                    return `<button class="btn-xs" data-click="openAgentPageAction" data-a0="${escapeJsAttr(a.page)}" data-a1="${escapeJsAttr(JSON.stringify(a.params || {}))}">${escapeHtml(a.label)}</button>`;
                } else if (a.action) {
                    const retryDisabled = ['agent_retry', 'agent_elevate_retry'].includes(a.action) && (session.status === 'thinking'
                        || session.status === 'cancelled' || a.params?.retry_id !== session.agent_retry?.id);
                    return `<button class="btn-xs" data-click="sendAgentAction" data-a0="${escapeJsAttr(a.action)}" data-a1="${escapeJsAttr(JSON.stringify(a.params || {}))}" data-a2="${escapeJsAttr(a.label || a.action)}" ${retryDisabled ? 'disabled' : ''}>${escapeHtml(a.label)}</button>`;
                }
                return '';
            }).filter(Boolean).join('');
            if (actionBtns) {
                actions += `<div class="agent-actions">${actionBtns}</div>`;
            }
        }

        // Page navigation button (fallback when no other actions)
        if (!data.auto_open && !reportTimestamp && !quickActions.length && targetPage && targetPage !== 'agent') {
            actions += `
                <div class="agent-actions">
                    <button class="btn-xs" data-click="switchPage" data-a0="${escapeJsAttr(targetPage)}" data-a1="null">打开页面</button>
                </div>
            `;
        }

        if (data.gms_policy_lookup && !isUser) {
            const query = encodeURIComponent(data.gms_policy_lookup);
            actions += `<div class="agent-actions"><button type="button" class="btn-xs"
                data-gms-policy-query="${escapeHtml(query)}" data-policy-message-id="${escapeHtml(message.id || '')}"
                ${data.gms_policy_with_cdd ? 'data-policy-with-cdd' : ''} data-busy-size="long">读取 GMS 政策原文</button>
                </div>
                <div class="agent-policy-evidence" aria-live="polite"></div>`;
        }
        actions += renderAgentAnswerFeedback(message);

        const attachments = isUser && Array.isArray(data.image_attachments)
            ? data.image_attachments.slice(0, 3).filter(image => /^[a-f0-9]{32}$/.test(image?.id || '')) : [];
        const imageCount = isUser && Number.isInteger(data.image_count) && data.image_count > 0
            ? '<div class="ui-meta">图片 ' + data.image_count + ' 张（' + (attachments.length ? '点击查看' : '未保留原图') + '）</div>' : '';
        const imageHtml = attachments.length ? '<div class="agent-message-images">' + attachments.map((image, index) => {
            const url = '/api/agent/sessions/' + encodeURIComponent(session.session_id)
                + '/images/' + encodeURIComponent(image.id);
            return '<button type="button" class="agent-image-preview" aria-label="查看图片 ' + (index + 1) + '" title="查看图片 ' + (index + 1) + '">'
                + '<img src="' + url + '" loading="lazy" alt="查看图片 ' + (index + 1) + '"></button>';
        }).join('') + '</div>' : '';
        const content = formatAgentMessageContent(message);
        // Structured source details replace the duplicate generated footer
        // in the visual transcript; exported text retains its original citations.
        const answerContent = !isUser && data.knowledge_route && data.knowledge_sources?.length
            ? content.replace(/\n\n\*\*来源\*\*\n(?:- \[\d+\][^\n]*(?:\n|$))+$/, '') : content;
        const messageHtml = isPlanLike ? renderAgentPlanContent(content)
            : isUser ? escapeHtml(content) : renderAgentAnswer(answerContent);
        const sourceDetails = !isUser && Array.isArray(data.knowledge_sources) && data.knowledge_sources.length
            ? '<details class="agent-knowledge-sources"><summary>查看原文来源（'
                + data.knowledge_sources.length + '）</summary>'
                + data.knowledge_sources.map((source, index) => '<div class="agent-source-row">'
                    + '<span>[' + (index + 1) + '] ' + escapeHtml(source.title || '知识文档') + ' · '
                    + escapeHtml(String(source.heading || '').replace(
                        String(source.title || '') + ' / ', ''))
                    + (source.background_only ? ' · 机制背景 · ' + escapeHtml(source.license || '') : '') + '</span>'
                    + (source.doc_id ? '<button type="button" class="btn-xs" data-click="openAgentPageAction" data-a0="notes" data-a1="'
                        + escapeJsAttr(JSON.stringify({doc_id: source.doc_id, revision: source.revision || '',
                            heading: source.heading})) + '" data-busy-size="long">打开引用文档</button>' : '')
                    + (typeof source.source_url === 'string' && source.source_url.startsWith('https://source.android.com/docs/')
                        ? '<a target="_blank" rel="noopener noreferrer" href="' + escapeHtml(source.source_url) + '">打开原文</a>' : '')
                    + '</div>').join('') + '</details>' : '';
        const contentHtml = messageHtml + sourceDetails
            + imageCount + imageHtml + (data.question ? renderAgentQuestion(message, session) : '');
        const toneClass = tone ? ` ${tone}` : '';
        const bodyClass = isPlanLike ? 'agent-message-body plan-body' : 'agent-message-body';

        return `
            <div class="agent-message-row ${isUser ? 'user' : 'assistant'}">
                <span class="agent-avatar" aria-hidden="true">${GmsUi.icon(isUser ? 'user' : 'bot')}</span>
                <div class="agent-message ${isUser ? 'user' : 'assistant'}${toneClass}">
                    <div class="agent-message-header">
                        <span class="agent-role">${roleLabel}</span>
                        <span class="agent-time">${escapeHtml(formatAgentTime(message.created_at))}</span>
                    </div>
                    <div class="${bodyClass}">${contentHtml}${actions}</div>
                </div>
            </div>
        `;
    }).join('');
    container.querySelectorAll('.agent-message-images button').forEach(button => {
        button.addEventListener('click', () => openAgentImagePreview(button));
    });
    bindAgentPolicyLookup(container, () => agentSessionId);
    container.querySelectorAll('[data-agent-feedback-id]').forEach(form =>
        form.addEventListener('submit', saveAgentAnswerFeedback));
    container.scrollTop = followLatest && !document.querySelector('.agent-image-viewer-modal.show')
        ? container.scrollHeight : previousTop;

    const lastAutoOpen = [...messages].reverse().find(message =>
        message.role !== 'user'
        && message.data?.auto_open
        && message.data?.page
        && !agentHandledAutoOpenMessageIds.has(message.id)
    );
    if (lastAutoOpen) {
        agentHandledAutoOpenMessageIds.add(lastAutoOpen.id);
        if (lastAutoOpen.data.page !== getCurrentPageName()) {
            window.GmsResources.timeout(() => switchPage(lastAutoOpen.data.page, null), 0);
        }
    }
}

// 直接复用共享真源 window.GmsStatusSemantics 的流水线阶段与中文标签，避免与自动工坊双轨漂移。
const AGENT_PIPELINE_STAGES = window.GmsStatusSemantics?.PIPELINE_STAGES || [
    'queued', 'jenkins_queued', 'jenkins_building', 'artifact_ready', 'artifact_fetching',
    'waiting_device', 'device_locked', 'flashing', 'flash_completed',
    'aoa_recovering', 'post_flash_verifying', 'flash_verified',
    'gsi_flashing', 'gsi_verifying', 'bootloader_preparing', 'bootloader_verifying',
    'wifi_connecting',
    'testing', 'test_running', 'report_collecting', 'analyzing', 'reporting', 'completed',
];
const AGENT_STAGE_LABELS_ZH = window.GmsStatusSemantics?.STAGE_LABELS_ZH || {};
const AGENT_FAILURE_STATUSES = new Set(window.GmsStatusSemantics?.FAILURE_STATUSES || [
    'failed', 'jenkins_failed', 'artifact_missing', 'flash_failed', 'aoa_failed', 'wifi_failed',
    'test_failed', 'analysis_failed', 'reporting_failed',
]);
const AGENT_FAILURE_STAGE_INDEX = window.GmsStatusSemantics?.FAILURE_STAGE_INDEX || {};
const AGENT_RUN_STATUS_LABELS_ZH = window.GmsStatusSemantics?.TASK_LABELS_ZH || {};

function agentRunProgressHtml(runId, progress) {
    const status = String(progress?.status || '');
    if (!status) {
        return `<div class="agent-run-progress agent-run-progress-empty">Run ${escapeHtml(runId)} 已提交，等待状态上报…</div>`;
    }
    const currentStage = String(progress?.current_stage || status);
    const isCompleted = status === 'completed';
    const isCancelled = status === 'cancelled';
    const isFailed = AGENT_FAILURE_STATUSES.has(status);
    // cursor 模型与 ATS 页 renderStageBar 一致：cursor 之前全部 done，
    // cursor 落在当前/失败段，completed 时越界表示全 done。
    let cursor = Math.max(0, AGENT_PIPELINE_STAGES.indexOf(currentStage || status));
    if (isCompleted) cursor = AGENT_PIPELINE_STAGES.length;
    else if (isFailed) cursor = AGENT_FAILURE_STAGE_INDEX[status] ?? cursor;
    const cells = AGENT_PIPELINE_STAGES.map((stage, idx) => {
        let cls = '';
        if (idx < cursor) cls = 'done';
        else if (idx === cursor) cls = isFailed ? 'failed' : (isCompleted ? '' : 'current');
        const label = AGENT_STAGE_LABELS_ZH[stage] || stage;
        return `<span class="stage-cell ${cls}" title="${escapeHtml(label)}（${stage}）"></span>`;
    }).join('');
    const statusLabel = isCompleted ? '已完成'
        : isCancelled ? '已取消'
        : isFailed ? (AGENT_RUN_STATUS_LABELS_ZH[status] || status)
        : `当前阶段：${AGENT_RUN_STATUS_LABELS_ZH[status] || AGENT_RUN_STATUS_LABELS_ZH[currentStage] || status}`;
    return `
        <div class="agent-run-progress" data-run="${escapeHtml(runId)}">
            <div class="agent-run-progress-head">
                <span class="agent-run-stage-label">${escapeHtml(statusLabel)}</span>
                <span class="agent-run-stage-time">${escapeHtml(formatAgentTime(progress?.updated_at))}</span>
            </div>
            <div class="agent-run-stage-bar">${cells}</div>
            ${status === 'artifact_fetching' ? agentArtifactDownloadHtml(progress?.artifact_download) : ''}
        </div>`;
}

function agentArtifactDownloadHtml(download) {
    const total = Number(download?.total_bytes);
    const done = Number(download?.downloaded_bytes);
    const speed = Number(download?.bytes_per_second);
    if (!Number.isFinite(total) || total <= 0 || !Number.isFinite(done) || done < 0 || done > total) return '';
    const percent = (done * 100 / total).toFixed(1);
    const rate = Number.isFinite(speed) && speed > 0 ? ` · ${formatBytes(speed)}/s` : '';
    return `<div class="agent-artifact-download">固件下载 ${percent}% · ${formatBytes(done)} / ${formatBytes(total)}${rate}<br><progress max="100" value="${percent}" aria-label="固件下载进度"></progress></div>`;
}

function formatAgentDuration(seconds) {
    return formatDuration(seconds, {unit: 's', style: 'clock', fallback: ''});
}

// The running analysis owns the latest execution state, not later read-only queries.
function agentExecutionSteps(session) {
    // One presentation rule for every producer. Never mutate the transcript.
    // Terminal events belong at completion, active work follows history.
    // Sequence resolves same-second events; timestamps cover older records.
    let lastTime = 0;
    const entries = (session?.steps || []).filter(step => step.data?.kind !== 'agent_recovery_monitor'
        && step.title !== '任务监控恢复' && step.title !== '会话已恢复')
        .map((step, index) => {
            const created = parseTimestampMillis(step.created_at);
            if (Number.isFinite(created)) lastTime = created;
            const eventTime = parseTimestampMillis(step.status === 'running'
                ? step.updated_at || step.created_at : step.finished_at || step.created_at);
            return {step, index, time: Number.isFinite(eventTime) ? eventTime : lastTime,
                seq: Number(step.activity_seq) || 0};
        });
    // Sequenced events were created or updated after legacy history. Keep
    // sequence order even when older cards have no sequence or clocks shift.
    entries.sort((a, b) => {
        const activeOrder = Number(a.step.status === 'running') - Number(b.step.status === 'running');
        if (activeOrder) return activeOrder;
        const generationOrder = Number(a.seq > 0) - Number(b.seq > 0);
        if (generationOrder) return generationOrder;
        if (a.seq && b.seq) return a.seq - b.seq || a.index - b.index;
        return a.time - b.time || a.index - b.index;
    });
    return entries.map(item => item.step);
}

const agentStepExpandState = new Map();

function agentStepCollapseKey(sessionKey, step, index) {
    const stable = step?.id || `${index}:${step?.created_at || ''}:${String(step?.title || '').slice(0, 32)}`;
    return `${sessionKey}::${stable}`;
}

function isAgentStepCollapsible(detailText, titleText) {
    if (!detailText && !titleText) return false;
    if (titleText.length > 48) return true;
    return detailText.length > 120 || detailText.split('\n').length > 3;
}

function bindAgentStepToggles(stepsEl) {
    if (!stepsEl || stepsEl.dataset.toggleBound === 'true') return;
    stepsEl.dataset.toggleBound = 'true';
    stepsEl.addEventListener('click', (event) => {
        const btn = event.target.closest?.('.agent-step-toggle');
        if (!btn || !stepsEl.contains(btn)) return;
        event.preventDefault();
        event.stopPropagation();
        const key = btn.dataset.stepToggleKey || '';
        const card = btn.closest('.agent-step-card');
        if (!key || !card) return;
        const nextExpanded = card.dataset.expanded !== 'true';
        agentStepExpandState.set(key, nextExpanded);
        card.dataset.expanded = nextExpanded ? 'true' : 'false';
        btn.setAttribute('aria-expanded', nextExpanded ? 'true' : 'false');
        btn.textContent = nextExpanded ? '收起 ▴' : '展开详情 ▾';
    });
}

function renderAgentSteps(session) {
    const stepsEl = $('agent-steps');
    const statusEl = $('agent-status');
    if (statusEl) statusEl.textContent = getAgentStatusLabel(session?.status);
    if (!stepsEl) return;
    bindAgentStepToggles(stepsEl);

    const steps = agentExecutionSteps(session);
    const sessionKey = String(session?.session_id || '');
    const previousTop = stepsEl.scrollTop;
    // Follow the tail unless the user is reading earlier steps.
    const followLatest = stepsEl.dataset.renderedSession !== sessionKey
        || stepsEl.scrollHeight - stepsEl.clientHeight - previousTop <= 24;
    stepsEl.dataset.renderedSession = sessionKey;
    if (!steps.length) {
        stepsEl.innerHTML = '<div class="suite-empty">等待任务</div>';
        stepsEl.scrollTop = 0;
        window.GmsLiveClock?.sync();
        return;
    }

    const sem = window.GmsStatusSemantics;
    const presentationByStatus = {
        done: [sem ? sem.taskTone('done') : 'success', 'check', '已完成'],
        running: [sem ? sem.taskTone('running') : 'info', 'clock', '进行中'],
        warning: [sem ? sem.severityTone('warning') : 'warning', 'warning', '需关注'],
        error: [sem ? sem.taskTone('error') : 'danger', 'error', '失败'],
    };

    stepsEl.innerHTML = steps.map((step, index) => {
        const recovering = step.status === 'running' && session.active_run?.monitor_recovering
            && step.id === session.active_run.monitor_step_id;
        const presentation = recovering ? [sem ? sem.taskTone('running') : 'info', 'clock', '恢复监控中']
            : step.status === 'done' && step.data?.kind === 'redmine_status_query'
                ? [sem ? sem.taskTone('done') : 'success', 'check', '已查询']
                : presentationByStatus[step.status] || ['neutral', 'clock', '待执行'];
        const waitStarted = parseTimestampMillis(step.data?.started_at);
        const waiting = step.status === 'running' && step.data?.kind === 'agent_model_wait' && Number.isFinite(waitStarted);
        const waitDetailHtml = waiting
            ? `<span data-live-elapsed-start="${waitStarted}" data-live-elapsed-format="clock" data-live-elapsed-prefix=" · 已等待 "> · 已等待 ${escapeHtml(formatAgentDuration((Date.now() - waitStarted) / 1000))}</span>`
            : '';
        // 耗时：终态用后端落盘的 duration_seconds；运行中挂接全局 GmsLiveClock 按秒递增。
        let durationText = '';
        let durationLiveAttr = '';
        const startMs = parseTimestampMillis(step.started_at || step.created_at);
        if (step.status === 'running' && Number.isFinite(startMs)) {
            durationText = `已进行 ${formatAgentDuration((Date.now() - startMs) / 1000)}`;
            durationLiveAttr = ` data-live-elapsed-start="${startMs}" data-live-elapsed-format="clock" data-live-elapsed-prefix="已进行 "`;
        } else if (step.duration_seconds !== undefined && step.duration_seconds !== null) {
            durationText = `耗时 ${formatAgentDuration(step.duration_seconds)}`;
        }
        // Run 卡片：内嵌实时阶段条（后端监控循环回写 data.progress），
        // 不再只是一个跳转按钮；跳转保留为次级操作。
        const runId = String(step.data?.automation_run_id || '');
        const runLink = runId ? `
                ${agentRunProgressHtml(runId, step.data?.progress || {
                    status: step.data?.status,
                    error: step.data?.error,
                    updated_at: step.created_at,
                })}
                <div style="margin-top: 6px;">
                    <button class="btn-xs" type="button" data-click="openAgentRunInAts" data-a0="${escapeHtml(runId)}">在自动工坊中查看 Run ${escapeHtml(runId)}</button>
                </div>` : '';
        const redmineRunId = String(step.data?.redmine_run_id || '');
        const redmineIssueId = Number(step.data?.redmine_issue_id
            || (session.active_run?.redmine_run_id === redmineRunId ? session.active_run.redmine_issue_id : 0)
            || /^Redmine #(\d+) 分析$/.exec(step.title || '')?.[1]);
        const redmineLink = redmineRunId && Number.isSafeInteger(redmineIssueId) && redmineIssueId > 0
            ? ` role="button" tabindex="0" title="查看 Redmine 分析" aria-label="查看 Redmine #${redmineIssueId} 分析"
                style="cursor:pointer" data-click="openAgentPageAction" data-keydown="openAgentPageAction"
                data-key="Enter,32" data-prevent data-a0="redmine-agent"
                data-a1="${escapeJsAttr(JSON.stringify({tab: 'daily-brief', analysis_run_id: redmineRunId, analysis_issue_id: redmineIssueId}))}"`
            : '';
        const titleText = String(step.title || '');
        const detailText = recovering ? '正在重新连接后台任务，确认实际执行进度…' : formatAgentStepDetail(step);
        const collapsible = isAgentStepCollapsible(detailText, titleText);
        const collapseKey = collapsible ? agentStepCollapseKey(sessionKey, step, index) : '';
        const defaultExpanded = ['error', 'warning'].includes(String(step.status || ''));
        const expanded = collapsible
            ? (agentStepExpandState.has(collapseKey) ? Boolean(agentStepExpandState.get(collapseKey)) : defaultExpanded)
            : true;
        const collapseAttrs = collapsible
            ? ` data-collapsible="true" data-expanded="${expanded ? 'true' : 'false'}"`
            : '';
        const toggleHtml = collapsible
            ? `<button type="button" class="agent-step-toggle" data-step-toggle-key="${escapeHtml(collapseKey)}" aria-expanded="${expanded ? 'true' : 'false'}">${expanded ? '收起 ▴' : '展开详情 ▾'}</button>`
            : '';
        return `
            <article class="agent-step" data-status="${escapeHtml(step.status || 'pending')}">
                <span class="agent-step-marker" aria-hidden="true">${GmsUi.icon(presentation[1])}</span>
                <div class="agent-step-card ui-card"${collapseAttrs}${redmineLink}>
                    <div class="agent-step-heading">
                        <span class="agent-step-title" title="${escapeHtml(titleText)}">${escapeHtml(titleText)}</span>
                        ${GmsUi.badge(...presentation)}
                    </div>
                    <div class="agent-step-detail">${escapeHtml(detailText)}${recovering ? '' : waitDetailHtml}</div>
                    ${toggleHtml}
                    <time class="agent-step-time"><span>${escapeHtml(formatAgentTime(step.created_at))}</span>${durationText ? `<span class="agent-step-duration"${durationLiveAttr}>${escapeHtml(durationText)}</span>` : ''}</time>
                    ${runLink}
                </div>
            </article>
        `;
    }).join('');
    stepsEl.scrollTop = followLatest ? stepsEl.scrollHeight : previousTop;
    window.GmsLiveClock?.sync();
}

function openAgentRunInAts(runId) {
    const target = String(runId || '').trim();
    if (!target) return;
    if (target.startsWith('agent-op:')) {
        showToast('该历史操作没有对应的 ATS 运行，请从集群任务查看', 'warning');
        return;
    }
    window.GmsWorkspace?.navigate('automation', {
        automation_run_id: target,
        origin_page: 'agent',
    });
}

function renderAgentSession(session) {
    if (!session) return;
    agentSessionId = session.session_id || agentSessionId;
    agentCurrentSession = session;
    agentRetryId = session.agent_retry?.id || '';
    if (agentSessionId) {
        window.gmsWritePrivateStorage('gms_agent_session_id', agentSessionId);
    }
    renderAgentMessages(session);
    renderAgentSteps(session);
    syncAgentCancelButton(session);
    const engine = $('agent-engine-status');
    if (engine) {
        const backend = session.agent_backend;
        const kkagentState = {ready: '已连接', thinking: '规划中', retrying: '重试中', timeout: '响应超时', failed: '连接异常', awaiting_authorization: '等待授权'};
        const kkagentSeverity = {ready: 'ready', thinking: 'thinking', retrying: 'retrying', timeout: 'timeout', failed: 'failed', awaiting_authorization: 'awaiting_authorization'};
        engine.textContent = backend?.mode === 'kkagent' ? `对话引擎：kkagent ${kkagentState[backend.state] || '连接中'}`
            : backend?.mode === 'rules' ? '对话引擎：规则兜底' : '对话引擎：待连接';
        engine.dataset.state = backend?.mode === 'kkagent' ? (kkagentSeverity[backend.state] || 'thinking')
            : backend?.mode === 'rules' ? 'rules' : 'idle';
        engine.title = backend?.detail || '由 kkagent 规划并选择项目工具，平台负责授权和执行。';
    }
    applyAgentSessionWorkspace(session);

    if (session.agent_thinking || session.agent_image_busy || ['running', 'monitoring', 'thinking', 'analyzing'].includes(session.status)) {
        startAgentPolling();
    } else if (agentPollTimer) {
        stopAgentPolling();
    }
    syncAgentSessionDirectory(session);
}

// ===== 会话目录（多会话管理） =====

function syncAgentSessionDirectory(session) {
    // 轮询回写只在会话/状态变化时刷新目录，避免 3s 轮询放大请求量。
    const key = `${session?.session_id || ''}:${session?.status || ''}`;
    if (key === agentDirectoryStateKey) return;
    agentDirectoryStateKey = key;
    refreshAgentSessionDirectory();
}

async function refreshAgentSessionDirectory() {
    if (agentDirectoryFlight) return agentDirectoryFlight;
    agentDirectoryFlight = (async () => {
        try {
            const result = await window.GmsApi.requestJson('/api/agent/sessions', {cache: 'no-store', requireSuccess: true});
            agentSessionDirectory = result.data?.sessions || [];
            renderAgentSessionDirectory();
        } catch (error) {
            debugLog('[Agent] session directory fetch failed:', error);
        } finally {
            agentDirectoryFlight = null;
        }
    })();
    return agentDirectoryFlight;
}

function renderAgentSessionDirectory() {
    const listEl = $('agent-session-list');
    if (!listEl) return;
    const keyword = ($('agent-session-search')?.value || '').trim().toLowerCase();
    const items = agentSessionDirectory.filter(item =>
        !keyword || String(item.title || '').toLowerCase().includes(keyword));
    if (!items.length) {
        listEl.innerHTML = `<div class="agent-session-empty ui-empty-state ui-sidebar-empty">${keyword ? '没有匹配的会话' : '暂无历史会话'}</div>`;
        return;
    }
    listEl.innerHTML = items.map(item => {
        const active = item.session_id === agentSessionId;
        const time = formatAgentTime(item.updated_at) || formatAgentTime(item.created_at);
        return `
            <div class="agent-session-item ui-compact-list-item${active ? ' active' : ''}${item.active ? ' live' : ''}">
                <button type="button" class="agent-session-main ui-compact-list-copy" data-click="switchAgentSession"
                    data-a0="${escapeJsAttr(item.session_id)}" title="${escapeHtml(item.title)}">
                    <span class="agent-session-title">${escapeHtml(item.title || '未命名会话')}</span>
                    <span class="agent-session-meta ui-compact-list-meta">
                        <span class="agent-session-status">${escapeHtml(item.active ? '运行中' : getAgentStatusLabel(item.status))}</span>
                        <span class="agent-session-time">${escapeHtml(time)}</span>
                    </span>
                </button>
                <button type="button" class="agent-session-delete ui-compact-list-action" data-click="deleteAgentSessionItem"
                    data-a0="${escapeJsAttr(item.session_id)}" title="删除会话" aria-label="删除会话">${GmsUi.icon('trash')}</button>
            </div>
        `;
    }).join('');
}

async function switchAgentSession(sessionId) {
    const target = String(sessionId || '');
    if (!target || target === agentSessionId) return;
    clearAgentImageDrafts();
    stopAgentPolling();
    invalidateAgentRequests();
    agentSessionId = target;
    window.gmsWritePrivateStorage('gms_agent_session_id', agentSessionId);
    clearAgentQuestions();
    agentDirectoryStateKey = '';
    renderAgentSessionDirectory();
    await fetchAgentSession();
    refreshAgentSessionDirectory();
}

async function deleteAgentSessionItem(sessionId) {
    const target = String(sessionId || '');
    if (!target) return;
    const entry = agentSessionDirectory.find(item => item.session_id === target);
    if (entry?.active) {
        showToast('会话有运行中的任务，请先取消 Agent 再删除', 'warning');
        return;
    }
    try {
        await window.GmsApi.requestJson(`/api/agent/sessions/${encodeURIComponent(target)}`, {method: 'DELETE'});
        if (target === agentSessionId) newAgentSession();
        showToast('会话已删除', 'success');
        refreshAgentSessionDirectory();
    } catch (error) {
        showToast(`删除失败: ${error.message}`, 'error');
    }
}

function exportAgentSessionTranscript() {
    const session = agentCurrentSession;
    const messages = session?.messages || [];
    const steps = session?.steps || [];
    if (!session || (!messages.length && !steps.length)) {
        showToast('当前会话没有可导出的记录', 'warning');
        return;
    }
    const lines = [
        '# GMS 私人助理 会话记录',
        `会话：${session.session_id}`,
        `导出时间：${formatLocalTimestamp(new Date())}`,
        '',
    ];
    if (steps.length) {
        lines.push('## 执行步骤', '');
        steps.forEach(step => {
            lines.push(`[${formatAgentTime(step.created_at)}] ${step.title}${step.detail ? ` — ${formatAgentStepDetail(step)}` : ''}`);
        });
        lines.push('');
    }
    if (messages.length) {
        lines.push('## 对话内容', '');
        messages.forEach(message => {
            lines.push(`[${formatAgentTime(message.created_at)}] ${message.role === 'user' ? '你' : 'Agent'}：`, formatAgentMessageContent(message), '');
            const reason = AGENT_FEEDBACK_REASONS[message.data?.answer_feedback?.reason];
            if (reason) lines.push(`回答复核标记：${reason}`, '');
        });
    }
    const blob = new Blob([lines.join('\n')], {type: 'text/plain;charset=utf-8'});
    triggerDownload(URL.createObjectURL(blob), `agent-session-${String(session.session_id || 'export').slice(0, 8)}.txt`, true);
    showToast('会话记录已导出', 'success');
}

async function fetchAgentSession(pageSignal = window.GmsPageLifecycle?.signalFor('agent')) {
    if (!agentSessionId || agentMutationPending || agentPollFlight) return;
    const token = {epoch: agentRequestEpoch, sessionId: agentSessionId, controller: new AbortController()};
    agentPollFlight = token;
    const signal = pageSignal ? AbortSignal.any([pageSignal, token.controller.signal]) : token.controller.signal;
    try {
        const result = await window.GmsApi.requestJson(`/api/agent/sessions/${encodeURIComponent(token.sessionId)}`, {
            signal, timeoutMs: 15000
        });
        if (!isCurrentAgentRequest(token)) return;
        if (result.data?.expired) {
            newAgentSession();
            return;
        }
        if (result.success && result.data?.session) {
            const session = result.data.session;
            const planningFinished = agentCurrentSession?.status === 'thinking' && session.status !== 'thinking';
            renderAgentSession(session);
            if (planningFinished) readLatestAgentPolicy(session);
        }
    } catch (error) {
        if (signal.aborted || !isCurrentAgentRequest(token)) return;
        if (error.status === 404) newAgentSession();
        else debugLog('[Agent] session fetch failed:', error);
    } finally {
        if (agentPollFlight === token) agentPollFlight = null;
    }
}

function readLatestAgentPolicy(session) {
    if (!session.messages?.at(-1)?.data?.gms_policy_lookup) return;
    const buttons = $('agent-chat-messages')?.querySelectorAll('[data-gms-policy-query]');
    buttons?.[buttons.length - 1]?.click();
}

function startAgentPolling() {
    if (agentPollTimer || currentPage !== 'agent') return;
    agentPollTimer = window.gmsStartPolling(fetchAgentSession, {
        interval: 3000, signal: window.GmsPageLifecycle?.signalFor('agent')
    });
}

function stopAgentPolling() {
    agentPollTimer?.stop();
    agentPollTimer = null;
    agentPollFlight?.controller.abort();
    agentPollFlight = null;
}

async function sendAgentMessage(execute = false, overrideMessage = '') {
    const input = $('agent-input');
    const message = (overrideMessage || input?.value || '').trim();
    if (agentImagePasteFlight || agentImageSendFlight || agentMutationPending) return;
    const images = overrideMessage ? [] : agentImageDrafts.map(item => item.data);
    if (images.length && execute) {
        showToast('图片请使用发送按钮进行分析', 'warning');
        return;
    }
    const sourceSession = agentSessionId;
    const generation = agentImageDraftGeneration;
    if (!message && !execute && !images.length) {
        showToast('请输入 Agent 指令', 'warning');
        return;
    }

    const token = beginAgentMutation();
    if (images.length) {
        agentImageSendFlight = true;
        if (input) input.disabled = true;
        renderAgentImageDrafts();
    }
    if (input && !overrideMessage && !images.length) {
        if (message && message !== agentInputHistory[0]) {
            agentInputHistory.unshift(message);
            if (agentInputHistory.length > 50) agentInputHistory.length = 50;
            window.gmsWritePrivateStorage('gms_agent_input_history', JSON.stringify(agentInputHistory));
        }
        input.value = '';
        agentHistoryIndex = -1;
    }

    try {
        const container = $('agent-chat-messages');
        const typingEl = document.createElement('div');
        typingEl.id = 'agent-typing';
        typingEl.className = 'agent-typing';
        typingEl.textContent = '思考中...';
        if (container) { container.appendChild(typingEl); container.scrollTop = container.scrollHeight; }

        const result = await window.GmsApi.requestJson('/api/agent/chat', {
            requireSuccess: true,
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                session_id: agentSessionId || null,
                message: message || (images.length ? '' : '确认执行'),
                ...(images.length ? {images} : {}),
                execute,
                workspace_context: getAgentWorkspaceContext()
            })
        });
        if (!isCurrentAgentRequest(token)) return;

        const indicator = document.getElementById('agent-typing');
        if (indicator) indicator.remove();

        if (!result.success) {
            showToast(result.error || 'Agent 请求失败', 'error');
            return;
        }
        if (images.length) {
            if (agentSessionId !== sourceSession || generation !== agentImageDraftGeneration) return;
            if (input) input.value = '';
            clearAgentImageDrafts();
        }
        renderAgentSession(result.data.session);
        if (!execute) readLatestAgentPolicy(result.data.session);
    } catch (error) {
        if (isCurrentAgentRequest(token)) {
            const indicator = document.getElementById('agent-typing');
            if (indicator) indicator.remove();
            showToast(`Agent 请求失败: ${error.message}`, 'error');
        }
    } finally {
        finishAgentMutation(token);
        if (images.length) {
            agentImageSendFlight = false;
            if (input) input.disabled = false;
            renderAgentImageDrafts();
        }
    }
}

async function sendAgentAction(action, paramsJson = '{}', label = '') {
    let params = {};
    try {
        params = JSON.parse(paramsJson || '{}');
    } catch (error) {
        showToast(`Agent 参数解析失败: ${error.message}`, 'error');
        return;
    }

    if (action === 'workflow_elevate_replan') {
        if (agentElevationFlight) return;
        const sessionId = agentSessionId;
        if (!sessionId) return;
        const workspace = JSON.stringify(getAgentWorkspaceContext());
        agentElevationFlight = Promise.resolve().then(() => window.GmsApi.requestElevation('完成工作流所需管理员提权'));
        try {
            const granted = await agentElevationFlight;
            if (!granted || agentSessionId !== sessionId
                || JSON.stringify(getAgentWorkspaceContext()) !== workspace) return;
            action = 'workflow_replan';
            label = '重新规划';
        } catch (error) {
            showToast(`管理员授权失败: ${error.message}`, 'error');
            return;
        } finally {
            agentElevationFlight = null;
        }
    }
    if (action === 'agent_elevate_retry') {
        if (agentElevationFlight) return;
        const sessionId = agentSessionId;
        const retryId = params.retry_id;
        if (!sessionId || retryId !== agentRetryId) return;
        const workspace = JSON.stringify(getAgentWorkspaceContext());
        agentElevationFlight = Promise.resolve().then(() => window.GmsApi.requestElevation('继续 Agent 资源查询'));
        try {
            const granted = await agentElevationFlight;
            if (!granted || agentSessionId !== sessionId || agentRetryId !== retryId
                || JSON.stringify(getAgentWorkspaceContext()) !== workspace) return;
            action = 'agent_retry';
            label = '授权完成，继续本轮规划';
        } catch (error) {
            showToast(`管理员授权失败: ${error.message}`, 'error');
            return;
        } finally {
            agentElevationFlight = null;
        }
    }
    if (agentMutationPending) return;
    const token = beginAgentMutation();
    const display = label || action;
    try {
        const container = $('agent-chat-messages');
        const typingEl = document.createElement('div');
        typingEl.id = 'agent-typing';
        typingEl.className = 'agent-typing';
        typingEl.textContent = '执行中...';
        if (container) { container.appendChild(typingEl); container.scrollTop = container.scrollHeight; }

        const result = await window.GmsApi.requestJson('/api/agent/chat', {
            requireSuccess: true,
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                session_id: agentSessionId || null,
                message: display,
                action,
                params,
                execute: false,
                workspace_context: getAgentWorkspaceContext()
            })
        });
        if (!isCurrentAgentRequest(token)) return;
        const indicator = document.getElementById('agent-typing');
        if (indicator) indicator.remove();
        if (!result.success) {
            showToast(result.error || 'Agent 操作失败', 'error');
            return;
        }
        renderAgentSession(result.data.session);
    } catch (error) {
        if (isCurrentAgentRequest(token)) {
            const indicator = document.getElementById('agent-typing');
            if (indicator) indicator.remove();
            showToast(`Agent 操作失败: ${error.message}`, 'error');
        }
    } finally {
        finishAgentMutation(token);
    }
}

function openAgentRedmineAnalysis(runId, issueId) {
    const target = String(runId || '').trim();
    const issue = Number(issueId);
    if (!target || !Number.isSafeInteger(issue) || issue <= 0) return;
    const modalId = 'agent-redmine-analysis-modal';
    const existing = document.getElementById(modalId);
    const key = JSON.stringify([target, issue]);
    if (existing && ModalManager.isOpen(modalId)) {
        if (existing.dataset.analysisKey === key) return;
        ModalManager.close(modalId);
    }
    const title = '查看 Redmine #' + issue + ' 分析';
    const modal = buildAnalysisModal(modalId, title, '正在加载分析…');
    modal.dataset.analysisKey = key;
    modal.setAttribute('aria-label', title);
    modal.setAttribute('aria-busy', 'true');
    const loading = modal.querySelector('.modal-content');
    loading.classList.replace('modal-m', 'modal-workspace');
    loading.classList.add('modal-embedded-loading');
    loading.querySelector('.modal-body').innerHTML = loadingOrbitHtml('正在加载分析…');
    const frame = document.createElement('iframe');
    frame.className = 'modal-embedded-frame modal-workspace';
    frame.id = 'agent-redmine-analysis-frame';
    frame.title = 'Redmine 分析详情';
    frame.tabIndex = -1;
    frame.inert = true;
    frame.setAttribute('aria-hidden', 'true');
    const query = new URLSearchParams({analysis_view: '1', analysis_run_id: target, analysis_issue_id: String(issue)});
    frame.src = '/redmine-agent?' + query.toString();
    const pageScope = window.GmsPageLifecycle?.scopeFor('agent');
    const modalScope = (pageScope && !pageScope.disposed ? pageScope : window.GmsResources.document).child('redmine-modal');
    modalScope.iframe(frame);
    modal.append(frame);
    const failLoading = () => {
        if (!modal.isConnected || !loading.isConnected) return;
        ModalManager.close(modalId);
        showToast('加载 Redmine 分析超时或失败，请重新打开。后台分析不受影响。', 'warning');
    };
    const cancelTimeout = modalScope.timeout(failLoading, 30000);
    modalScope.listen(frame, 'error', failLoading);
    const onMessage = event => {
        if (!modal.isConnected || event.origin !== location.origin || event.source !== frame.contentWindow) return;
        if (event.data?.type === 'redmine-analysis-view-ready' && loading.isConnected) {
            cancelTimeout();
            loading.remove();
            modal.removeAttribute('aria-busy');
            frame.removeAttribute('aria-hidden');
            frame.inert = false;
            frame.tabIndex = 0;
            frame.setAttribute('data-modal-initial-focus', '');
            if (!modal.inert) frame.focus();
        }
        if (event.data?.type === 'redmine-analysis-view-close') ModalManager.close(modalId);
        if (event.data?.type === 'redmine-agent-notification') {
            showToast([event.data.title, event.data.message].filter(Boolean).join('：'), event.data.level || 'info');
        }
    };
    modalScope.listen(window, 'message', onMessage);
    ModalManager.onClose(modalId, () => modalScope.dispose());
    modal.addEventListener('click', event => {
        if (event.target === modal) ModalManager.close(modalId);
    });
    ModalManager.registerDynamic(modal);
}

function openAgentPageAction(page, paramsJson = '{}') {
    let params = {};
    try {
        params = JSON.parse(paramsJson || '{}');
    } catch (_) {
        params = {};
    }
    if (page === 'notes' && typeof params.doc_id === 'string' && params.doc_id) {
        switchPage(page, null);
        const heading = typeof params.heading === 'string' ? params.heading : '';
        Promise.resolve(window.kbOpenCitedDocument?.(params.doc_id, params.revision || '', heading))
            .catch(error => showToast(error?.message || '无法打开知识文档，可能已删除或权限发生变化。', 'error'));
        return;
    }
    if (page === 'test-suites' && params.worker_id && params.suite_path) {
        const query = new URLSearchParams({worker_id: params.worker_id,
            suite_path: params.suite_path, path: params.path || ''});
        window.history.replaceState(null, '', '#test-suites?' + query.toString());
        switchPage(page, null);
        return;
    }
    if (page === 'redmine-agent') {
        const frame = document.getElementById('redmine-agent-frame');
        const query = new URLSearchParams();
        query.set('tab', params.tab || 'stats');
        if (params.name) query.set('name', params.name);
        if (params.analysis_run_id && params.analysis_issue_id) {
            openAgentRedmineAnalysis(params.analysis_run_id, params.analysis_issue_id);
            return;
        }
        if (frame) window.setLazyFrameSource?.(frame, '/redmine-agent?' + query.toString());
    }
    if (page === 'gerrit-dashboard') {
        const frame = document.getElementById('gerrit-dashboard-frame');
        if (frame) window.setLazyFrameSource?.(frame, '/gerrit-dashboard');
    }
    if (page === 'reports' && typeof params.report_timestamp === 'string' && params.report_timestamp) {
        openAgentReportAnalysis(params.report_timestamp);
        return;
    }
    const contextPatch = {};
    if (params.worker_id) Object.assign(contextPatch, {worker_id: params.worker_id});
    if (params.devices) contextPatch.device_ids = params.devices;
    if (params.automation_run_id) contextPatch.automation_run_id = String(params.automation_run_id);
    if (params.report_timestamp || params.timestamp) contextPatch.report_timestamp = params.report_timestamp || params.timestamp;
    if (params.issue_id) contextPatch.redmine_issue_id = String(params.issue_id);
    if (params.change_id) contextPatch.gerrit_change_id = String(params.change_id);
    if (Object.keys(contextPatch).length) window.GmsWorkspace?.update(contextPatch, {source: 'agent-navigation'});
    switchPage(page, null);
}

function confirmAgentPlan() {
    sendAgentMessage(true, '确认执行');
}

function newAgentSession() {
    invalidateAgentRequests();
    clearAgentImageDrafts();
    clearAgentQuestions();
    agentSessionId = '';
    agentCurrentSession = null;
    agentDirectoryStateKey = '';
    window.gmsRemovePrivateStorage('gms_agent_session_id');
    stopAgentPolling();
    renderAgentSession({ status: 'idle', messages: [], steps: [] });
    refreshAgentSessionDirectory();
}

async function cancelAgentSession() {
    if (!isAgentSessionCancellable()) return;

    agentCancelPending = true;
    syncAgentCancelButton();
    const token = beginAgentMutation();
    try {
        const result = await window.GmsApi.requestJson(`/api/agent/sessions/${encodeURIComponent(token.sessionId)}/cancel`, {
            method: 'POST', requireSuccess: true,
        });
        if (!isCurrentAgentRequest(token)) return;
        if (result.success && result.data?.session) {
            renderAgentSession(result.data.session);
            refreshAgentSessionDirectory();
        } else {
            showToast(result.error || '取消失败', 'error');
        }
    } catch (error) {
        if (isCurrentAgentRequest(token)) showToast(`取消失败: ${error.message}`, 'error');
    } finally {
        agentCancelPending = false;
        finishAgentMutation(token);
    }
}

function openAgentReportAnalysis(timestamp) {
    window.GmsWorkspace?.update({report_timestamp: timestamp || '', origin_page: 'agent'}, {source: 'agent-report'});
    switchPage('report-analysis', null);
    if (typeof analyzeReport === 'function' && timestamp) {
        analyzeReport(timestamp);
    }
}

function openAgentApkAnalysis(taskId) {
    if (!taskId) return;
    switchPage('apk-analysis', null);
    if (typeof initApkAnalysisPage === 'function') {
        initApkAnalysisPage();
    }
    if (typeof stopApkPolling === 'function') {
        stopApkPolling();
    }
    window.apkCurrentTaskId = taskId;
    window.apkNotifiedTaskId = taskId;
    setApkUploadEmpty(false);
    if ($('apk-analysis-status')) $('apk-analysis-status').style.display = 'block';
    if ($('apk-analysis-result')) $('apk-analysis-result').style.display = 'flex';
    if ($('apk-analysis-state')) $('apk-analysis-state').textContent = '正在加载 Agent 反编译任务...';
    pollApkStatus();
}

function initAgentPage() {
    if (!window.gmsPrivateStorageKey('gms_agent_session_id')) return;
    const stepsEl = $('agent-steps');
    if (stepsEl) delete stepsEl.dataset.renderedSession;
    if (!agentInitialized) {
        agentInitialized = true;
        // Only restore after the login identity has been established.
        agentSessionId = window.gmsReadPrivateStorage('gms_agent_session_id') || '';
        try {
            const history = JSON.parse(window.gmsReadPrivateStorage('gms_agent_input_history') || '[]');
            agentInputHistory = Array.isArray(history)
                ? history.filter(item => typeof item === 'string').slice(0, 50) : [];
        } catch (_) {
            agentInputHistory = [];
        }
        const input = $('agent-input');
        if (input) {
            // Track current draft when user starts browsing history
            let agentDraftInput = '';

            input.addEventListener('paste', pasteAgentImages);
            input.addEventListener('keydown', (event) => {
                if (event.isComposing) return;
                if (event.key === 'Enter' && !event.shiftKey) {
                    event.preventDefault();
                    sendAgentMessage(false);
                } else if (event.key === 'ArrowUp') {
                    // 历史命令非空时即可上翻浏览（未限制光标位置）。
                    if (agentInputHistory.length === 0) return;
                    // Save draft on first history navigation
                    if (agentHistoryIndex === -1) {
                        agentDraftInput = input.value;
                        agentHistoryIndex = 0;
                    } else if (agentHistoryIndex < agentInputHistory.length - 1) {
                        agentHistoryIndex++;
                    }
                    event.preventDefault();
                    input.value = agentInputHistory[agentHistoryIndex];
                    window.GmsResources.timeout(() => { if (input.isConnected) input.selectionStart = input.selectionEnd = input.value.length; }, 0);
                } else if (event.key === 'ArrowDown') {
                    if (agentHistoryIndex === -1) return;
                    event.preventDefault();
                    if (agentHistoryIndex > 0) {
                        agentHistoryIndex--;
                        input.value = agentInputHistory[agentHistoryIndex];
                    } else {
                        agentHistoryIndex = -1;
                        input.value = agentDraftInput;
                    }
                    window.GmsResources.timeout(() => { if (input.isConnected) input.selectionStart = input.selectionEnd = input.value.length; }, 0);
                }
            });

            input.addEventListener('input', () => {
                // Reset history browsing on manual input
                agentHistoryIndex = -1;
            });
        }
    }

    const tasks = [refreshAgentSessionDirectory()];
    if (!agentModelStatusLoaded) tasks.push(loadAgentModelStatus(true, true));
    if (agentSessionId) {
        tasks.push(fetchAgentSession());
    } else {
        renderAgentSession({ status: 'idle', messages: [], steps: [] });
    }
    return Promise.all(tasks);
}
