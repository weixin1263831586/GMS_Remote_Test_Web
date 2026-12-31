// ==================== SDK 配置（用户管理页第三个页签） ====================
// 管理 Agent 只读源码检索的数据源绑定。逻辑自 agent-access.js 拆出
// （2026-11-14 三页签整理）：Agent 接入页签管接入凭据，本页签管 SDK 源。
// 列表 = GET /api/sdk/sources（registry 全量，sdk.read）叠加
// GET /api/sdk/manage/sources（用户注册源 + 每次刷新的远端路径校验，
// human-only）。管理面（probe/添加/删除）走 /api/sdk/manage/*：
// 读需登录人类；local_git、无口令托管源及非 build_servers.json 白名单主机需管理员提权，
// 已登记编译机的个人显式口令 ssh_git 源按账号隔离管理。
// repo_root 永不出现在只读列表里；SSH 口令任何响应都不回传。

let agentSdkSourcesLoaded = false;
let agentSdkSourcesLoading = false;
let agentSdkSourcesSequence = 0;
let agentSdkSourcesCache = [];
let agentSdkUserLiveCache = {};
let agentSdkEditingRecord = null;

const AGENT_SDK_PROVIDER_LABELS = {
    local_git: '本机 Git 仓库',
    ssh_git: '编译服务器（SSH 只读）',
    codesearch: 'OpenGrok 代码索引',
};

function sdkConfigPanelIsOpen() {
    const panel = document.getElementById('sdk-config-panel');
    if (!panel) return false;
    if (panel.style.display === 'flex') return true;
    return getComputedStyle(panel).display !== 'none';
}

async function sdkConfigToggle(show) {
    const target = (show === undefined ? !sdkConfigPanelIsOpen() : Boolean(show)) ? 'sdk' : 'list';
    return usersViewSwitch(target);
}

async function sdkConfigLoadSources(button, force = false, options = {}) {
    const tbody = document.getElementById('agent-sdk-sources-tbody');
    if (!tbody || (button && button.disabled)) return;
    if ((agentSdkSourcesLoaded || agentSdkSourcesLoading) && !button && !force) return; // 自动加载不重复请求
    const signal = options.signal || window.GmsPageLifecycle?.viewSignalFor('users', 'sdk') || window.GmsPageLifecycle?.signalFor('users');
    const sequence = ++agentSdkSourcesSequence;
    agentSdkSourcesLoading = true;
    const refresh = button || document.getElementById('agent-sdk-sources-refresh');
    const stats = document.getElementById('agent-sdk-stat-row');
    stats?.setAttribute('aria-busy', 'true');
    tbody.setAttribute('aria-busy', 'true');
    if (refresh) setActionButtonBusy(refresh, true, '刷新中');
    try {
        // 「刷新」按钮（button 非空）走 sync 强校验；页签自动加载走
        // auto（fresh 缓存直接显示，stale/pending 转后台校验不阻塞）。
        const verifyMode = button ? 'sync' : 'auto';
        const [registryResp, manageResp] = await Promise.allSettled([
            apiCall('/api/sdk/sources', 'GET', null, {silentToast: true, signal}),
            apiCall(`/api/sdk/manage/sources?verify=${verifyMode}`, 'GET', null, {silentToast: true, signal}),
        ]);
        if (sequence !== agentSdkSourcesSequence) return;
        if (registryResp.status === 'rejected') throw registryResp.reason;
        const sources = Array.isArray(registryResp?.value?.data?.sources)
            ? registryResp.value.data.sources : [];
        agentSdkUserLiveCache = {};
        if (manageResp.status === 'fulfilled') {
            (manageResp.value?.data?.sources || []).forEach(source => {
                agentSdkUserLiveCache[source.source_id] = source;
            });
        }
        // manage 面不可用（如权限不足）时只降级为无校验列，不阻塞展示。
        agentSdkSourcesCache = sources;
        sdkConfigRenderSources(tbody, sources);
        agentSdkSourcesLoaded = true;
    } catch (error) {
        if (sequence !== agentSdkSourcesSequence) return;
        if (agentSdkSourcesLoaded && Number(error.status) !== 401 && Number(error.status) !== 403) {
            showToast('SDK 配置刷新失败：' + error.message, 'error');
        } else {
            agentSdkSourcesLoaded = false;
            agentSdkSourcesCache = [];
            agentSdkUserLiveCache = {};
            sdkConfigRenderStats(null);
            tbody.innerHTML = `<tr><td colspan="8" class="agent-access-empty">加载失败：${agentAccessEscape(error.message || '需要 sdk.read 权限')}</td></tr>`;
        }
    } finally {
        if (sequence === agentSdkSourcesSequence) {
            agentSdkSourcesLoading = false;
            stats?.setAttribute('aria-busy', 'false');
            tbody.setAttribute('aria-busy', 'false');
            if (refresh) setActionButtonBusy(refresh, false);
        }
    }
}

// ---------- 顶部统计栏（模板与用户列表/Agent 接入一致） ----------

// 版本卡排序：Android<数字> 按数字升序；其余（含"未识别"）排最后。
function sdkConfigVersionSortKey(version) {
    const match = /^(?:Android|android)[-_. ]?(\d+)$/.exec(version);
    if (match) return [0, Number(match[1])];
    if (/^\d+$/.test(version)) return [0, Number(version)]; // 兼容纯数字写法
    return [1, version]; // "未识别" 等排最后
}

function sdkConfigRenderStats(sources) {
    const row = document.getElementById('agent-sdk-stat-row');
    if (!row) return;
    const total = sources === null ? '—' : sources.length;
    // 按 android_version 分组计数；空值归「未识别」。
    const counts = new Map();
    (sources || []).forEach(source => {
        const version = (source.android_version || '').trim() || '未识别';
        counts.set(version, (counts.get(version) || 0) + 1);
    });
    const versions = Array.from(counts.entries())
        .sort((a, b) => {
            const [ga, va] = sdkConfigVersionSortKey(a[0]);
            const [gb, vb] = sdkConfigVersionSortKey(b[0]);
            return ga !== gb ? ga - gb : (ga === 0 ? va - vb : String(va).localeCompare(String(vb)));
        });
    const card = (icon, tone, value, label) => `
        <div class="page-stat-card workbench-stat">
            <span class="workbench-stat-icon" aria-hidden="true"><svg class="ui-icon" focusable="false"><use href="/static/icons/ui.svg#${icon}"></use></svg></span><span class="workbench-stat-copy">
            <span class="page-stat-value ${tone}">${value}</span>
            <span class="page-stat-label">${agentAccessEscape(label)}</span>
        </span></div>`;
    row.innerHTML = card('users', 'tone-primary', total, '全部 SDK 源')
        + versions.map(([version, count]) =>
            card('test', version === '未识别' ? 'tone-warning' : 'tone-success', count, version === '未识别' ? '未识别版本' : version)
        ).join('');
}

function sdkConfigRenderSources(tbody, sources) {
    sdkConfigRenderStats(sources);
    const count = document.getElementById('agent-sdk-sources-count');
    if (count) {
        count.textContent = sources.length
            ? `当前账号的只读源码取证来源，共 ${sources.length} 个（按账号隔离，repo_root 不对外暴露）。`
            : 'SDK 配置已按登录账号隔离；当前账号尚未配置 SDK 源，请点击「添加SDK」绑定本人编译服务器目录。';
    }
    if (!sources.length) {
        tbody.innerHTML = '<tr><td colspan="8" class="agent-access-empty">当前账号未配置 SDK 源（SDK 配置按账号独立保存，不共享旧全局配置）。点击右上角「＋ 添加SDK」绑定本人源码目录。</td></tr>';
        return;
    }
    const sortedSources = [...sources].sort((a, b) => {
        const idA = String(a?.source_id || '');
        const idB = String(b?.source_id || '');
        const cmp = idA.localeCompare(idB, undefined, {numeric: true, sensitivity: 'base'});
        return cmp !== 0 ? cmp : idA.localeCompare(idB);
    });
    tbody.innerHTML = sortedSources.map(source => {
        const providerLabel = AGENT_SDK_PROVIDER_LABELS[source.provider] || agentAccessEscape(source.provider);
        let location = '—';
        if (source.provider === 'ssh_git') {
            location = `${agentAccessEscape(source.ssh_username || '')}@${agentAccessEscape(source.ssh_host || '')}:${source.ssh_port ?? 22}`;
        } else if (source.provider === 'codesearch') {
            location = 'OpenGrok 服务（管理员配置）';
        } else {
            location = '本机仓库（路径不对外暴露）';
        }
        let mode = '—';
        if (source.provider === 'ssh_git') {
            mode = source.discover_repos
                ? '全量自动发现（TTL 缓存）'
                : (source.multi_repo ? '多仓清单' : '单仓');
        } else if (source.provider === 'codesearch') {
            mode = '动态索引';
        } else {
            mode = 'commit 绑定';
        }
        const revision = source.default_revision
            ? agentAccessEscape(source.default_revision)
            : '<span class="agent-access-empty">未设置</span>';
        const androidVersion = source.android_version
            ? agentAccessEscape(source.android_version)
            : '<span class="agent-access-empty">—</span>';
        // 全部条目现在都是用户注册源（静态配置已迁移）：显示实时校验
        // 结果 + 删除操作。manage 面不可用时不渲染删除（避免误报）。
        const userRecord = agentSdkUserLiveCache[source.source_id];
        let live = '<span class="agent-access-empty">—</span>';
        let action = '<span class="agent-access-empty">—</span>';
        if (userRecord) {
            const state = userRecord.verify_state || 'stale';
            const ok = userRecord.live ? Boolean(userRecord.live.verified) : null;
            const reason = agentAccessEscape(userRecord.live?.reason || '');
            const verifiedAt = userRecord.last_verified_at
                ? agentAccessEscape(userRecord.last_verified_at) : '';
            let badge;
            if (ok === null) {
                // 后台校验进行中（pending=从未校验 / stale=上次结果已过期）。
                const tip = state === 'pending'
                    ? '尚未校验，后台校验进行中；稍后刷新查看结果'
                    : `上次校验（${verifiedAt || '时间未知'}）已过期，后台校验进行中`;
                badge = `<span class="agent-access-status-badge ui-status ${window.GmsStatusSemantics ? window.GmsStatusSemantics.verificationToneClass('pending') : 'is-warning'} pending" title="${tip}">… 校验中</span>`;
            } else {
                const title = ok
                    ? ' title="最近一次刷新时路径存在且含 git 仓库"'
                    : ` title="${reason}"`;
                const badgeText = ok ? '✓ 存在' : `✗ ${reason || '不可用'}`;
                const verifyTone = window.GmsStatusSemantics ? window.GmsStatusSemantics.verificationToneClass(ok ? 'ok' : 'bad') : (ok ? 'is-success' : 'is-danger');
                badge = `<span class="agent-access-status-badge ui-status ${ok ? 'ok' : 'bad'} ${verifyTone}"${title}${verifiedAt ? ` data-verified="${verifiedAt}"` : ''}>${badgeText}</span>`;
            }
            live = badge;
            action = `<div class="ui-table-actions"><button class="btn-xxs" data-busy-size="short" type="button" data-click="sdkConfigOpenEditSource" data-a0="${agentAccessEscape(source.source_id)}">编辑</button><button class="btn-xxs btn-danger" data-busy-size="short" type="button" data-click="sdkConfigDeleteSource" data-a0="${agentAccessEscape(source.source_id)}">删除</button></div>`;
        }
        return `<tr>
            <td title="${agentAccessEscape(source.source_id)}">${agentAccessEscape(source.source_id)}</td>
            <td title="${providerLabel}">${providerLabel}</td>
            <td title="${location}">${location}</td>
            <td title="${mode}">${mode}</td>
            <td>${androidVersion}</td>
            <td title="${agentAccessEscape(source.default_revision || '未设置')}">${revision}</td>
            <td>${live}</td>
            <td>${action}</td>
        </tr>`;
    }).join('');
}

// ---------- 「编辑 SDK」弹框：独立于批量添加，不需要删除重建源 ----------
function sdkConfigOpenEditSource(sourceId) {
    const record = agentSdkUserLiveCache[sourceId];
    if (!record) {
        showToast('此源来自部署配置或管理数据尚未加载，无法在此编辑', 'warning');
        return;
    }
    // 从有权限的 manage 接口取原始配置，不能从隐藏 repo_root 的只读列表猜测。
    agentSdkEditingRecord = record;
    const set = (id, value) => {
        const el = document.getElementById(id);
        if (el) el.value = String(value ?? '');
    };
    set('agent-sdk-edit-id', record.source_id);
    set('agent-sdk-edit-provider', AGENT_SDK_PROVIDER_LABELS[record.provider] || record.provider);
    set('agent-sdk-edit-path', record.repo_root);
    set('agent-sdk-edit-version', record.android_version);
    set('agent-sdk-edit-revision', record.default_revision);
    set('agent-sdk-edit-label', record.label);
    set('agent-sdk-edit-ttl', record.discover_ttl_hours || 24);
    set('agent-sdk-edit-mode', record.discover_repos === false ? 'false' : 'true');
    set('agent-sdk-edit-target',
        record.provider === 'ssh_git'
            ? `${record.ssh_username}@${record.ssh_host}:${record.ssh_port || 22}`
            : '');
    set('agent-sdk-edit-password', ''); // 永远不回填/展示 SSH 口令
    document.querySelectorAll('.agent-sdk-edit-ssh-only').forEach(el => {
        el.hidden = record.provider !== 'ssh_git';
    });
    ModalManager.open('agent-sdk-edit-modal');
}

function sdkConfigCloseEditSource() {
    ModalManager.close('agent-sdk-edit-modal');
    agentSdkEditingRecord = null;
    const password = document.getElementById('agent-sdk-edit-password');
    if (password) password.value = '';
}

async function sdkConfigSubmitEdit(event) {
    event?.preventDefault?.();
    const record = agentSdkEditingRecord;
    const sourceId = record?.source_id;
    const submit = document.getElementById('agent-sdk-edit-submit');
    if (!record || submit?.disabled || !ModalManager.isOpen('agent-sdk-edit-modal')) return;
    const get = id => document.getElementById(id)?.value?.trim() || '';
    const repoRoot = get('agent-sdk-edit-path');
    const revision = get('agent-sdk-edit-revision');
    if (!repoRoot.startsWith('/')) {
        showToast('SDK 根目录必须是绝对路径', 'warning'); return;
    }
    if (!revision) {
        showToast('默认 revision 不能为空', 'warning'); return;
    }
    const payload = {
        repo_root: repoRoot,
        android_version: get('agent-sdk-edit-version'),
        default_revision: revision,
        label: get('agent-sdk-edit-label'),
        expected_config_fingerprint: record.config_fingerprint || '',
    };
    if (record.provider === 'ssh_git') {
        const target = get('agent-sdk-edit-target');
        if (!target) { showToast('请填写编译服务器地址', 'warning'); return; }
        payload.target = target;
        payload.discover_repos = get('agent-sdk-edit-mode') === 'true';
        payload.discover_ttl_hours = Number(get('agent-sdk-edit-ttl'));
        const password = document.getElementById('agent-sdk-edit-password')?.value || '';
        if (password) payload.password = password;
    }
    setActionButtonBusy(submit, true, '保存中…');
    try {
        if (agentSdkEditingRecord !== record || !ModalManager.isOpen('agent-sdk-edit-modal')) return;
        const saved = await apiCall(`/api/sdk/manage/sources/${encodeURIComponent(sourceId)}`,
            'PUT', payload, {silentToast: true});
        if (agentSdkEditingRecord === record) sdkConfigCloseEditSource();
        if (saved?.data?.runtime_reload_ok === false) {
            showToast(
                saved.warning || `SDK 源「${sourceId}」已保存，但运行时热重载失败，请检查服务日志`,
                'warning'
            );
        } else {
            showToast(`已更新 SDK 源「${sourceId}」`, 'success');
        }
        // 更新后的 Android 版本立即反映在版本统计卡和表格中。
        agentSdkSourcesLoaded = false;
        await sdkConfigLoadSources(null, true);
    } catch (error) {
        showToast(`保存失败：${error.message || '未知错误'}`, 'error');
    } finally {
        setActionButtonBusy(submit, false);
    }
}

// ---------- 「添加SDK」弹框 ----------

function sdkConfigOnTypeChange() {
    const type = document.getElementById('agent-sdk-add-type')?.value || 'ssh_git';
    const sshOnly = document.querySelectorAll('.agent-sdk-ssh-only');
    sshOnly.forEach(el => { el.hidden = type === 'local_git'; });
    sdkConfigResetPathOptions();
}

function sdkConfigNormalizePath(path) {
    const text = String(path || '').trim();
    if (!text) return '';
    return text.replace(/\/+$/, '') || '/';
}

function sdkConfigParseTargetKey(target) {
    const text = String(target || '').trim().replace(/^ssh:\/\//, '');
    const at = text.lastIndexOf('@');
    if (at <= 0) return '';
    const username = text.slice(0, at).trim();
    const hostport = text.slice(at + 1).trim();
    let host = hostport;
    let port = 22;
    const colon = hostport.lastIndexOf(':');
    if (colon > 0) {
        host = hostport.slice(0, colon).trim();
        const parsed = Number(hostport.slice(colon + 1).trim());
        if (Number.isInteger(parsed) && parsed > 0) port = parsed;
    }
    return username && host ? `${username}@${host}:${port}` : '';
}

function sdkConfigConfiguredSourceId(type, target, candidate) {
    if (candidate?.already_configured) return String(candidate.source_id || '已配置');
    const normPath = sdkConfigNormalizePath(candidate?.path);
    if (!normPath) return '';
    const targetKey = type === 'ssh_git' ? sdkConfigParseTargetKey(target) : '';
    for (const record of Object.values(agentSdkUserLiveCache || {})) {
        if (!record || record.provider !== type) continue;
        if (sdkConfigNormalizePath(record.repo_root) !== normPath) continue;
        if (type === 'ssh_git') {
            const recKey = `${record.ssh_username || ''}@${record.ssh_host || ''}:${Number(record.ssh_port) || 22}`;
            if (!targetKey || recKey !== targetKey) continue;
        }
        return String(record.source_id || '已配置');
    }
    return '';
}

function sdkConfigResetPathOptions() {
    const list = document.getElementById('agent-sdk-add-path-list');
    if (list) {
        list.innerHTML = '<div class="agent-sdk-path-empty ui-empty-state ui-empty-state--compact">请先填写服务器并按回车或点击「发现目录」</div>';
        list.dataset.count = '0';
        list.dataset.configured = '0';
    }
    const actions = document.getElementById('agent-sdk-add-path-actions');
    if (actions) actions.hidden = true;
    const hint = document.getElementById('agent-sdk-add-path-hint');
    if (hint) hint.textContent = '仅发现 repo 工作区与 Android 源码树';
}

function sdkConfigSelectAllPaths(all) {
    const list = document.getElementById('agent-sdk-add-path-list');
    if (!list) return;
    const checked = all === true || all === 'true';
    list.querySelectorAll('input[type="checkbox"]:not(:disabled)').forEach(box => { box.checked = checked; });
    sdkConfigRefreshPathHint();
}

function sdkConfigSelectedPaths() {
    const list = document.getElementById('agent-sdk-add-path-list');
    if (!list) return [];
    return Array.from(list.querySelectorAll('input[type="checkbox"]:checked:not(:disabled)'))
        .map(box => box.value);
}

function sdkConfigRefreshPathHint() {
    const hint = document.getElementById('agent-sdk-add-path-hint');
    if (!hint) return;
    const list = document.getElementById('agent-sdk-add-path-list');
    const selected = sdkConfigSelectedPaths().length;
    const available = Number(list?.dataset.count || 0);
    const configured = Number(list?.dataset.configured || 0);
    if (available === 0 && configured > 0) {
        hint.textContent = `发现的 ${configured} 条目录均已配置`;
        return;
    }
    const suffix = configured > 0 ? `（另有 ${configured} 条已配置）` : '';
    hint.textContent = selected
        ? `已选 ${selected} / ${available} 条${suffix}`
        : `请勾选要添加的目录${suffix}`;
}

function sdkConfigOnTargetChange() {
    // 目标变化后旧候选目录失效
    sdkConfigResetPathOptions();
}

function sdkConfigOnTargetKeydown() {
    // 编译服务器输入框回车 = 自动发现目录（data-key=Enter 已过滤）。
    // data-prevent 已阻止表单默认提交；发现进行中由按钮 disabled 防抖。
    return sdkConfigDiscoverRoots();
}

function sdkConfigToggleAddSdk(force) {
    const modalId = 'agent-sdk-add-modal';
    const toggle = document.getElementById('agent-sdk-sources-add');
    const shouldOpen = force === undefined ? !ModalManager.isOpen(modalId) : Boolean(force);
    if (shouldOpen) {
        const result = document.getElementById('agent-sdk-add-probe-result');
        if (result) result.hidden = true;
        sdkConfigOnTypeChange(); // 按当前类型显隐字段并重置目录下拉
        ModalManager.onClose(modalId, () => {
            toggle?.setAttribute('aria-expanded', 'false');
        });
        toggle?.setAttribute('aria-expanded', 'true');
        ModalManager.open(modalId);
    } else {
        ModalManager.close(modalId);
    }
}

function sdkConfigTarget() {
    return document.getElementById('agent-sdk-add-target')?.value?.trim() || '';
}

function sdkConfigResolvedPath() {
    // 手动兜底优先于勾选列表（probe / 单条注册语义）
    const manual = document.getElementById('agent-sdk-add-path-manual')?.value?.trim() || '';
    if (manual) return manual;
    return sdkConfigSelectedPaths()[0] || '';
}

// 选中目录/手动路径变化后预填 Android 版本：仅当输入框为空时填入后端
// 识别结果（用户手动填过的值不覆盖）。走 probe 接口顺带返回，不发新请求。
async function sdkConfigPrefillAndroidVersion() {
    const input = document.getElementById('agent-sdk-add-android-version');
    if (!input || input.value.trim()) return;
    const repoRoot = sdkConfigResolvedPath();
    if (!repoRoot) return;
    try {
        const resp = await apiCall('/api/sdk/manage/probe', 'POST', {
            provider: document.getElementById('agent-sdk-add-type')?.value || 'ssh_git',
            target: sdkConfigTarget(),
            repo_root: repoRoot,
            password: document.getElementById('agent-sdk-add-password')?.value || '',
        }, {silentToast: true});
        const guessed = resp?.data?.probe?.android_version || '';
        if (guessed && !input.value.trim()) input.value = guessed;
    } catch (_error) {
        // 预填失败静默：识别只是便利功能，不阻塞添加流程。
    }
}

function sdkConfigDiscoverRoots() {
    // 回车触发点：act-bridge 对 async handler 已兜底上报，这里保持同步
    // 调用避免表单默认提交；防抖由 discover 进行中的按钮 disabled 承担。
    return sdkConfigDiscoverRootsInner();
}

async function sdkConfigDiscoverRootsInner() {
    const type = document.getElementById('agent-sdk-add-type')?.value || 'ssh_git';
    const target = sdkConfigTarget();
    const button = document.getElementById('agent-sdk-add-discover-btn');
    const list = document.getElementById('agent-sdk-add-path-list');
    const actions = document.getElementById('agent-sdk-add-path-actions');
    const hint = document.getElementById('agent-sdk-add-path-hint');
    const password = document.getElementById('agent-sdk-add-password')?.value || '';
    if (type !== 'local_git' && !target) {
        showToast('请先填写编译服务器地址（user@host）', 'warning');
        return;
    }
    setActionButtonBusy(button, true, '发现中…');
    if (list) {
        list.innerHTML = '<div class="agent-sdk-path-empty ui-empty-state ui-empty-state--compact">发现中…</div>';
        list.dataset.count = '0';
    }
    if (actions) actions.hidden = true;
    try {
        let candidates;
        if (type === 'local_git') {
            // 本机：扫 home 一级目录 + 当前项目根的同级（有界，本地无 SSH）
            candidates = await sdkConfigDiscoverLocalRoots();
        } else {
            const resp = await apiCall('/api/sdk/manage/discover', 'POST', {target, password}, {silentToast: true});
            candidates = Array.isArray(resp?.data?.candidates) ? resp.data.candidates : [];
        }
        if (!candidates.length) {
            if (list) list.innerHTML = '<div class="agent-sdk-path-empty ui-empty-state ui-empty-state--compact">未发现候选目录；可改用下方手动路径</div>';
            if (hint) hint.textContent = '列表为空，可在下方「手动路径」输入绝对路径';
            return;
        }
        if (list) {
            // 默认全选未配置目录；已配置目录禁用并标注，避免重复添加。
            let availableCount = 0;
            let configuredCount = 0;
            list.innerHTML = candidates.map(c => {
                const configuredId = sdkConfigConfiguredSourceId(type, target, c);
                if (configuredId) {
                    configuredCount += 1;
                    const tip = configuredId === '已配置' ? '该目录已配置' : `已配置为源「${configuredId}」`;
                    return `
                <label class="agent-sdk-path-item is-configured" title="${agentAccessEscape(tip)}">
                    <input type="checkbox" value="${agentAccessEscape(c.path)}" disabled>
                    <span class="agent-sdk-path-kind">${agentAccessEscape(c.kind_label || c.kind)}</span>
                    <span class="agent-sdk-path-value mono">${agentAccessEscape(c.path)}</span>
                    <span class="agent-sdk-path-status">已配置</span>
                </label>`;
                }
                availableCount += 1;
                return `
                <label class="agent-sdk-path-item">
                    <input type="checkbox" value="${agentAccessEscape(c.path)}" checked data-change="sdkConfigRefreshPathHint">
                    <span class="agent-sdk-path-kind">${agentAccessEscape(c.kind_label || c.kind)}</span>
                    <span class="agent-sdk-path-value mono">${agentAccessEscape(c.path)}</span>
                </label>`;
            }).join('');
            list.dataset.count = String(availableCount);
            list.dataset.configured = String(configuredCount);
            if (actions) actions.hidden = availableCount === 0;
            if (hint) sdkConfigRefreshPathHint();
        }
    } catch (error) {
        if (list) list.innerHTML = `<div class="agent-sdk-path-empty ui-empty-state ui-empty-state--compact is-error">发现失败：${agentAccessEscape(error.message || '')}</div>`;
        if (hint) hint.textContent = '发现失败，可在下方「手动路径」输入绝对路径';
    } finally {
        setActionButtonBusy(button, false);
    }
}

async function sdkConfigDiscoverLocalRoots() {
    // 本机候选：复用 discover 语义但走本地 API（provider=local_git 时
    // 由后端 _probe_local_path 校验；这里只列 home 一级 + 项目根同级）。
    try {
        const resp = await apiCall('/api/sdk/manage/discover-local', 'POST', {}, {silentToast: true});
        return Array.isArray(resp?.data?.candidates) ? resp.data.candidates : [];
    } catch (error) {
        return [];
    }
}

function sdkConfigProbeIsValid(probe) {
    return Boolean(
        probe?.path_exists && (
            probe.git_repo_count || probe.is_git_repo || probe.is_repo_workspace || probe.is_android_tree
        )
    );
}

function sdkConfigFormatProbeDetail(probe) {
    if (!probe?.path_exists) return '路径不存在';
    const summary = probe.summary || '目录存在';
    const extras = [];
    if (probe.is_git_repo && !summary.includes('git')) extras.push('单 git 仓');
    if (probe.is_repo_workspace && !summary.includes('repo 工作区')) extras.push('repo 工作区');
    return [summary, ...extras].join('；');
}

async function sdkConfigProbePath() {
    const type = document.getElementById('agent-sdk-add-type')?.value || 'ssh_git';
    const manual = document.getElementById('agent-sdk-add-path-manual')?.value?.trim() || '';
    const paths = manual ? [manual] : sdkConfigSelectedPaths();
    const target = sdkConfigTarget();
    const button = document.getElementById('agent-sdk-add-probe-btn');
    const box = document.getElementById('agent-sdk-add-probe-result');
    const text = document.getElementById('agent-sdk-add-probe-text');
    if (type === 'ssh_git' && !target) {
        showToast('请先填写编译服务器地址（user@host）', 'warning');
        return;
    }
    if (!paths.length) {
        showToast('请先选择或填写 SDK 路径', 'warning');
        return;
    }
    setActionButtonBusy(button, true, '校验中…');
    if (box) box.hidden = true;
    try {
        const body = {
            provider: type,
            target,
            password: document.getElementById('agent-sdk-add-password')?.value || '',
        };
        if (paths.length === 1) {
            body.repo_root = paths[0];
        } else {
            body.repo_roots = paths;
        }
        const resp = await apiCall('/api/sdk/manage/probe', 'POST', body, {silentToast: true});
        let ok = false;
        if (paths.length === 1) {
            const probe = resp?.data?.probe || {};
            ok = sdkConfigProbeIsValid(probe);
            if (text) {
                text.textContent = `${paths[0]}：${sdkConfigFormatProbeDetail(probe)}`;
                text.style.color = '';
            }
        } else {
            const probes = Array.isArray(resp?.data?.probes) ? resp.data.probes : [];
            const failed = [];
            probes.forEach((probe, idx) => {
                if (!sdkConfigProbeIsValid(probe)) {
                    const p = probe?.repo_root || paths[idx] || '';
                    failed.push(`${p}（${sdkConfigFormatProbeDetail(probe)}）`);
                }
            });
            const okCount = probes.length - failed.length;
            ok = probes.length === paths.length && failed.length === 0;
            if (text) {
                text.textContent = ok
                    ? `已校验 ${okCount} / ${paths.length} 条目录，全部有效`
                    : `已校验 ${paths.length} 条：${okCount} 条通过，${failed.length} 条失败（${failed[0] || '请检查路径'}）`;
                text.style.color = '';
            }
        }
        if (box) {
            box.classList.toggle('is-success', ok);
            box.classList.toggle('is-danger', !ok);
            box.hidden = false;
        }
    } catch (error) {
        if (text) {
            text.textContent = `校验失败：${error.message || '未知错误'}`;
            text.style.color = '';
        }
        if (box) {
            box.classList.remove('is-success');
            box.classList.add('is-danger');
            box.hidden = false;
        }
    } finally {
        setActionButtonBusy(button, false);
    }
}

async function sdkConfigSubmitAdd(event) {
    event?.preventDefault?.();
    const submit = document.getElementById('agent-sdk-add-submit');
    if (submit?.disabled || !ModalManager.isOpen('agent-sdk-add-modal')) return;
    const type = document.getElementById('agent-sdk-add-type')?.value || 'ssh_git';
    const target = sdkConfigTarget();
    const manual = document.getElementById('agent-sdk-add-path-manual')?.value?.trim() || '';
    const selected = sdkConfigSelectedPaths();
    // 手动兜底路径只作为单条添加；勾选列表（含 1 条）都走批量端点。
    const paths = manual ? [manual] : selected;
    const password = document.getElementById('agent-sdk-add-password')?.value || '';
    const revision = document.getElementById('agent-sdk-add-revision')?.value?.trim() || '';
    if (type === 'ssh_git' && !target) { showToast('请填写编译服务器地址（user@host）', 'warning'); return; }
    if (!paths.length) { showToast('请先「发现目录」并勾选，或在「手动路径」中填写', 'warning'); return; }
    setActionButtonBusy(submit, true, '添加中…');
    if (submit && paths.length > 1) submit.title = `正在添加 ${paths.length} 条 SDK 源`;
    try {
        if (!ModalManager.isOpen('agent-sdk-add-modal')) return;
        const payload = {
            provider: type,
            target,
            password,
            default_revision: revision,
            android_version: document.getElementById('agent-sdk-add-android-version')?.value?.trim() || '',
        };
        let summary;
        if (paths.length === 1) {
            const resp = await apiCall('/api/sdk/manage/sources', 'POST', {
                ...payload,
                repo_root: paths[0],
                source_id: document.getElementById('agent-sdk-add-id')?.value?.trim() || '',
            }, {silentToast: true});
            const created = resp?.data?.source || {};
            summary = {
                ok: 1, bad: 0, first: created.source_id || paths[0],
                reloadOk: resp?.data?.runtime_reload_ok !== false,
                warning: resp?.warning || '',
            };
        } else {
            // 批量：一次 SSH 连接探测全部路径；source_id 一律按目录名生成。
            const resp = await apiCall('/api/sdk/manage/sources/batch', 'POST', {
                ...payload,
                repo_roots: paths,
            }, {silentToast: true});
            const created = Array.isArray(resp?.data?.created) ? resp.data.created : [];
            const failed = Array.isArray(resp?.data?.failed) ? resp.data.failed : [];
            summary = {
                ok: created.length, bad: failed.length, first: created[0]?.source_id || '',
                firstError: failed[0]?.error || '',
                reloadOk: resp?.data?.runtime_reload_ok !== false,
                warning: resp?.warning || '',
            };
        }
        if (!summary.reloadOk) {
            showToast(summary.warning ||
                `已保存 ${summary.ok} 条 SDK 源，但热重载失败，请检查服务日志`, 'warning');
        } else if (summary.bad && !summary.ok) {
            const reason = summary.firstError ? `：${summary.firstError}` : '';
            showToast(`添加失败（${summary.bad} 条未通过）${reason}`, 'error');
            const probeBox = document.getElementById('agent-sdk-add-probe-result');
            const probeText = document.getElementById('agent-sdk-add-probe-text');
            if (probeText) probeText.textContent = `添加失败（${summary.bad} 条）${reason}`;
            if (probeBox) {
                probeBox.classList.remove('is-success');
                probeBox.classList.add('is-danger');
                probeBox.hidden = false;
            }
            return;
        } else if (summary.bad) {
            const reason = summary.firstError ? `（如：${summary.firstError}）` : '';
            showToast(`已添加 ${summary.ok} 条，${summary.bad} 条失败${reason}`, 'warning');
        } else if (summary.ok > 1) {
            showToast(`已批量添加 ${summary.ok} 个 SDK 源（如「${summary.first}」等），Agent 检索立即可用`, 'success');
        } else {
            showToast(`已添加 SDK 源「${summary.first}」，Agent 检索立即可用`, 'success');
        }
        ModalManager.close('agent-sdk-add-modal');
        document.getElementById('agent-sdk-add-path-manual').value = '';
        document.getElementById('agent-sdk-add-id').value = '';
        document.getElementById('agent-sdk-add-password').value = '';
        const androidInput = document.getElementById('agent-sdk-add-android-version');
        if (androidInput) androidInput.value = '';
        const probeBox = document.getElementById('agent-sdk-add-probe-result');
        if (probeBox) probeBox.hidden = true;
        agentSdkSourcesLoaded = false;
        sdkConfigLoadSources(null, true);
    } catch (error) {
        showToast(`添加失败：${error.message || '未知错误'}`, 'error');
    } finally {
        setActionButtonBusy(submit, false);
        if (submit) submit.removeAttribute('title');
    }
}

async function sdkConfigDeleteSource(sourceId) {
    const record = agentSdkUserLiveCache[sourceId];
    if (!record) return;
    const isLocal = record.provider === 'local_git';
    const target = isLocal
        ? `本机路径 ${record.repo_root || ''}`
        : `${record.ssh_username}@${record.ssh_host}:${record.ssh_port ?? 22} 上的 ${record.repo_root || ''}`;
    const confirmed = await showConfirmDialog(
        '删除 SDK 源码源',
        {confirmLabel: '删除绑定',
            sections: [{fields: [
                {label: '源码源', value: sourceId, fullWidth: true},
                {label: '源码路径', value: target, fullWidth: true},
            ]}],
            message: '不删除、不修改任何代码文件。',
            risks: ['将解除本平台与该源码目录的检索绑定。'],
        },
    );
    if (!confirmed) return;
    try {
        const deleted = await apiCall(`/api/sdk/manage/sources/${encodeURIComponent(sourceId)}`,
            'DELETE', null, {silentToast: true});
        if (deleted?.data?.runtime_reload_ok === false) {
            showToast(deleted.warning ||
                `SDK 源「${sourceId}」已删除，但热重载失败，请检查服务日志`, 'warning');
        } else {
            showToast(`已删除 SDK 源「${sourceId}」`, 'success');
        }
        delete agentSdkUserLiveCache[sourceId];
        agentSdkSourcesLoaded = false;
        sdkConfigLoadSources(null, true);
    } catch (error) {
        showToast(`删除失败：${error.message || '未知错误'}`, 'error');
    }
}
