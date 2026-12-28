// Shell 模块：常用工具（从 shell.html 内联脚本尾部提取）。
// ==================== 常用工具 (Utility Tools) ====================
const UT_STORAGE_KEY = 'gms_utility_tools_categories';
const UT_CATEGORY_META_KEY = 'gms_utility_tools_category_meta';
const UT_DEFAULT_CATEGORIES = {
    'Gerrit工具': { icon: '📦', color: 'var(--success-color)' },
    '设备工具': { icon: '📱', color: 'var(--info-color)' },
    '烧写工具': { icon: '🔥', color: 'var(--danger-color)' },
    '测试工具': { icon: '✅', color: 'var(--primary-color)' },
    '报告工具': { icon: '📅', color: 'var(--ui-icon-cyan)' },
    '其他工具': { icon: '🔧', color: 'var(--text-muted)' },
};

// 网址与工具卡片按分类位置共用强调色，分类图标保留各自颜色。
const TOOLS_CATEGORY_PALETTE = [
    'var(--info-color)',
    'var(--success-color)',
    'var(--danger-color)',
    'var(--primary-color)',
    'var(--ui-icon-cyan)',
    'var(--warning-color)',
    'var(--text-muted)',
];
function toolsCategoryColor(catIndex) {
    const i = Number.isInteger(catIndex) && catIndex >= 0 ? catIndex : 0;
    return TOOLS_CATEGORY_PALETTE[i % TOOLS_CATEGORY_PALETTE.length];
}
const UT_BUILTIN_TOOLS = {
    '常用工具': [
        {
            icon: '🌐',
            title: 'vpn-proxy',
            description: '管理本机 VPN HTTP/HTTPS 代理服务、查看接入客户端与复制客户端部署命令',
            action: 'openVpnProxyPanel',
            builtin_id: 'builtin-vpn-proxy'
        }
    ],
    '报告工具': [
        {
            icon: '📅',
            title: '周报总结',
            description: '基于 Redmine/Gerrit 个人看板数据生成上周周报（可自定义起止日期）',
            action: 'openWeeklyReport',
            builtin_id: 'builtin-weekly-report'
        }
    ],
    '烧写工具': [
        {
            icon: '📦',
            title: '共享固件',
            description: '登记编译服务器上的固件路径，其他客户端可直接从远端主机流式下载',
            action: 'shareFirmware',
            builtin_id: 'builtin-share-firmware'
        }
    ],
    '测试工具': [
        window.GmsUpdateRadarSettings.builtinTool,
        {
            icon: '📦',
            title: 'Mainline包豁免项',
            description: '查看Mainline包豁免项，支持按模块、用例和豁免ID搜索',
            url: '/gms-update-center?tab=exemptions',
            action: 'mainline-sync',
            scan_task: 'exemptions',
            builtin_id: 'mainline-known-issues'
        },
        {
            icon: '🩹',
            title: 'Critical_Patch',
            description: '查看GMS关键修复补充公告（Critical Fix Supplementary Bulletins），扫描入口在GMS 更新中心',
            url: '/gms-update-center?tab=critical',
            action: 'gms-update-sync',
            builtin_id: 'gms-bulletins-monitor',
            scan_task: 'bulletins',
            sync_title: 'Critical_Patch'
        },
        {
            icon: '✅',
            title: '测试套件更新',
            description: '扫描Android 14+ CTS/VTS/GTS套件更新，默认全量扫描',
            url: '/gms-update-center?tab=artifacts',
            action: 'gms-update-sync',
            builtin_id: 'gms-update-suite-monitor',
            scan_task: 'artifacts',
            sync_title: '测试套件更新'
        },
        {
            icon: '📦',
            title: 'GMS包更新',
            description: '扫描并查看Android 14+ GMS包更新表格，默认全量扫描',
            url: '/gms-update-center?tab=packages',
            action: 'gms-update-sync',
            builtin_id: 'gms-package-monitor',
            scan_task: 'packages',
            sync_title: 'GMS包更新'
        },
        {
            icon: '🚆',
            title: 'Mainline包更新',
            description: '扫描Mainline发布说明，共享更新PRELOAD包、豁免与CVE',
            url: '/gms-update-center?tab=mainline',
            action: 'gms-update-sync',
            builtin_id: 'gms-mainline-monitor',
            scan_task: 'mainline',
            sync_title: 'Mainline包更新'
        },
        {
            icon: '📋',
            title: 'GMS要求',
            description: '扫描GMS认证要求章节和表格更新，默认展示顶层主章节',
            url: '/gms-update-center?tab=requirements',
            action: 'gms-update-sync',
            builtin_id: 'gms-requirements-monitor',
            scan_task: 'requirements',
            sync_title: 'GMS要求'
        }
    ]
};
let ut_categorizedTools = {};
let ut_categoryMeta = {};
let ut_editingCategory = null;
let ut_editingTool = null;
let ut_mainlineSelection = null;
const ut_scanController = GmsScanController.create({
    onChange: ut_renderScanButtons,
    post: url => apiCall(url, 'POST', null, {silentToast: true}),
    onError: (error, title) => showToast(title + '启动扫描失败: ' + error.message, 'error'),
    onFinish: (run, task) => {
        if (!task.initiated) return;
        const success = run.state === 'completed';
        const title = task.title + (success ? '扫描完成' : '扫描未完整完成');
        const detail = success ? '扫描完成' : run.error || '请查看扫描记录';
        showToast(title + (success ? '' : ': ' + detail), success ? 'success' : 'error');
        if (typeof notifyOperationResult === 'function') {
            notifyOperationResult(title, detail, success ? 'success' : 'error', 'system',
                 {gms_scan_run_id: run.run_id, gms_scan_started_at: run.started_at});
        }
        if (success && task.task === 'artifacts') ut_promptNewSuiteDownloads(task.keys, run.run_id);
    },
});

// ==================== 常用工具 UI 逻辑 ====================
// 原内联于 weekly-report.js 尾部的常用工具网格/编辑/同步逻辑，
// 与周报功能无关，移回本模块（file-size budget 拆分）。
// 依赖：本文件头部的 UT_* 常量与状态，以及全局 showToast/state。
function ut_getCategoryInfo(category) {
    return ut_categoryMeta[category] || UT_DEFAULT_CATEGORIES[category] || { icon: '📁', color: 'var(--text-muted)' };
}

let ut_syncInProgress = false;
let ut_syncPending = false;

function ut_syncDefaultsButtonVisibility() {
    const container = document.getElementById('ut-save-defaults-group')
        || document.getElementById('ut-save-defaults-btn');
    if (!container) return;
    const allowed = typeof canManageEnvShortcutDefaults === 'function'
        ? canManageEnvShortcutDefaults()
        : (typeof state !== 'undefined' && state && (!state.authRequired || (state.currentUser || state.lastConfirmedUser || {}).role === 'admin'));
    container.hidden = !allowed;
}

function ut_buildStatePayload() {
    return {
        schema_version: 1,
        categories: ut_categorizedTools || {},
        category_meta: ut_categoryMeta || {},
        hidden_builtins: [...ut_getHiddenBuiltins()],
        hidden_categories: [...ut_getHiddenCategories()],
    };
}

async function ut_syncToServer() {
    if (!window.gmsPrivateStorageKey(UT_STORAGE_KEY)) return;
    if (ut_syncInProgress) {
        ut_syncPending = true;
        return;
    }
    ut_syncInProgress = true;
    try {
        do {
            ut_syncPending = false;
            await window.GmsApi.requestJson('/api/utility-tools/save', {
                requireSuccess: true,
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ state: ut_buildStatePayload() }),
            });
            debugLog('[UtilityToolsSync] State synced to server');
        } while (ut_syncPending);
    } catch (error) {
        console.error('[UtilityToolsSync] Error syncing state to server:', error);
    } finally {
        ut_syncInProgress = false;
    }
}

function ut_applyServerState(serverState) {
    if (!serverState || typeof serverState !== 'object') return;
    ut_categorizedTools = (serverState.categories && typeof serverState.categories === 'object')
        ? serverState.categories
        : {};
    ut_categoryMeta = (serverState.category_meta && typeof serverState.category_meta === 'object')
        ? serverState.category_meta
        : {};
    const hiddenBuiltins = Array.isArray(serverState.hidden_builtins)
        ? serverState.hidden_builtins.filter(v => typeof v === 'string')
        : [];
    const hiddenCategories = Array.isArray(serverState.hidden_categories)
        ? serverState.hidden_categories.filter(v => typeof v === 'string')
        : [];
    window.gmsWritePrivateStorage(UT_HIDDEN_BUILTINS_KEY, JSON.stringify(hiddenBuiltins));
    window.gmsWritePrivateStorage(UT_HIDDEN_CATEGORIES_KEY, JSON.stringify(hiddenCategories));
    ut_ensureBuiltInTools({ sync: false });
    ut_saveCategories({ sync: false });
    ut_renderToolsGrid();
}

async function ut_loadFromServer(hasLegacyLocal, signal = window.GmsPageLifecycle.signalFor('tools')) {
    try {
        const result = await window.GmsApi.requestJson('/api/utility-tools/load', { signal });
        signal?.throwIfAborted();
        if (!result || !result.success) return;

        if (result.has_user_data && result.state) {
            debugLog('[UtilityToolsSync] Loaded user state from server:', result.last_updated);
            ut_applyServerState(result.state);
            return;
        }
        if (hasLegacyLocal) {
            debugLog('[UtilityToolsSync] Migrating legacy browser localStorage state to server');
            void ut_syncToServer();
            return;
        }
        if (result.state) {
            debugLog('[UtilityToolsSync] Loaded environment default state:', result.source);
            ut_applyServerState(result.state);
        }
    } catch (error) {
        if (typeof isApiRequestCancelled === 'function' && isApiRequestCancelled(error, signal)) throw error;
        console.error('[UtilityToolsSync] Error loading state from server:', error);
    }
}

async function ut_saveAsEnvDefault() {
    const btn = document.getElementById('ut-save-defaults-btn');
    if (btn) btn.disabled = true;
    try {
        await window.GmsApi.requestJson('/api/utility-tools/save-defaults', {
            requireSuccess: true,
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ state: ut_buildStatePayload() }),
        });
        showToast('已保存常用工具为环境默认配置（configs/local/utility_tools.json）', 'success');
    } catch (error) {
        showToast('保存环境默认工具失败: ' + (error?.message || '未知错误'), 'error');
    } finally {
        if (btn) btn.disabled = false;
    }
}
window.ut_saveAsEnvDefault = ut_saveAsEnvDefault;

function ut_loadToolsList(signal = window.GmsPageLifecycle.signalFor('tools')) {
    if (!window.gmsPrivateStorageKey(UT_STORAGE_KEY)) return;
    initToolsPageBody('tools');
    ut_syncDefaultsButtonVisibility();
    try {
        ut_categoryMeta = JSON.parse(window.gmsReadPrivateStorage(UT_CATEGORY_META_KEY) || '{}') || {};
    } catch (e) {
        console.error('加载常用工具分类信息失败:', e);
        ut_categoryMeta = {};
    }

    const stored = window.gmsReadPrivateStorage(UT_STORAGE_KEY);
    let hasLegacyLocal = false;
    if (stored) {
        try {
            ut_categorizedTools = JSON.parse(stored);
            hasLegacyLocal = true;
            ut_ensureBuiltInTools({ sync: false });
            ut_renderToolsGrid();
        } catch (e) {
            console.error('加载常用工具数据失败:', e);
        }
    }
    if (!hasLegacyLocal) {
        // 默认数据（服务端返回前先展示基础入口，避免首屏闪烁）
        ut_categorizedTools = {
            '常用工具': [
                {
                    icon: '📦',
                    title: '共享固件',
                    description: '登记编译服务器上的固件路径，其他客户端可直接从远端主机流式下载',
                    action: 'shareFirmware',
                    builtin_id: 'builtin-share-firmware'
                },
                {
                    icon: '📦',
                    title: 'Gerrit Patch导出与导入',
                    description: '从Gerrit导出patch并应用到本地Android源码，支持批量导出Change的patch文件到指定目录，也支持将patch应用到本地代码',
                    tool_id: 'gerrit-patch'
                }
            ],
            '测试工具': []
        };
        ut_ensureBuiltInTools({ sync: false });
        ut_renderToolsGrid();
    }
    return ut_loadFromServer(hasLegacyLocal, signal);
}

const UT_HIDDEN_BUILTINS_KEY = 'gms_utility_tools_hidden_builtins';
const UT_HIDDEN_CATEGORIES_KEY = 'gms_utility_tools_hidden_categories';

// Deleting a built-in category is a persistent user preference, not a reason
// to re-create the category during built-in tool reconciliation.
function ut_getHiddenCategories() {
    try {
        const values = JSON.parse(window.gmsReadPrivateStorage(UT_HIDDEN_CATEGORIES_KEY) || '[]');
        return new Set(Array.isArray(values) ? values.filter(name => typeof name === 'string') : []);
    } catch (_error) {
        return new Set();
    }
}

function ut_setCategoryHidden(category, hidden) {
    const categories = ut_getHiddenCategories();
    if (hidden) categories.add(category);
    else categories.delete(category);
    window.gmsWritePrivateStorage(UT_HIDDEN_CATEGORIES_KEY, JSON.stringify([...categories]));
    void ut_syncToServer();
}

function ut_getHiddenBuiltins() {
    try {
        return new Set(JSON.parse(window.gmsReadPrivateStorage(UT_HIDDEN_BUILTINS_KEY) || '[]'));
    } catch (e) {
        return new Set();
    }
}

function ut_hideBuiltin(builtinId) {
    const hidden = ut_getHiddenBuiltins();
    hidden.add(builtinId);
    window.gmsWritePrivateStorage(UT_HIDDEN_BUILTINS_KEY, JSON.stringify([...hidden]));
}

function ut_ensureBuiltInTools({ sync = true } = {}) {
    let changed = false;
    const hidden = ut_getHiddenBuiltins();
    const hiddenCategories = ut_getHiddenCategories();
    Object.entries(UT_BUILTIN_TOOLS).forEach(([category, tools]) => {
        if (hiddenCategories.has(category)) return;
        if (!ut_categorizedTools[category]) {
            ut_categorizedTools[category] = [];
            changed = true;
        }
        tools.forEach((builtinTool) => {
            // Skip builtins the user has explicitly hidden/deleted.
            if (hidden.has(builtinTool.builtin_id)) return;
            const existingIndex = ut_categorizedTools[category].findIndex(tool => tool.builtin_id === builtinTool.builtin_id);
            if (existingIndex >= 0) {
                ut_categorizedTools[category][existingIndex] = {
                    ...ut_categorizedTools[category][existingIndex],
                    ...builtinTool
                };
            } else {
                ut_categorizedTools[category].unshift(builtinTool);
                changed = true;
            }
        });
    });
    if (changed) ut_saveCategories({ sync });
}

function ut_saveCategories({ sync = true } = {}) {
    window.gmsWritePrivateStorage(UT_STORAGE_KEY, JSON.stringify(ut_categorizedTools));
    window.gmsWritePrivateStorage(UT_CATEGORY_META_KEY, JSON.stringify(ut_categoryMeta));
    if (sync) {
        void ut_syncToServer();
    }
}

function ut_renderToolsGrid() {
    const grid = document.getElementById('ut-grid');
    if (!grid) return;
    ut_renderAllCategories(grid);
    // 动作按钮委托分发（与常用网址页同一套 data-tools-action 模型）。
    toolsBindGridActions(grid, {
        'open-tool': el => openToolLink(el.dataset.url || ''),
        'builtin-open': el => { const fn = window[el.dataset.builtinAction]; if (typeof fn === 'function') fn(); },
        'download-tool': el => ut_downloadTool(el.dataset.toolId, el.dataset.toolTitle),
        'edit-category': el => ut_editCategory(el.dataset.category),
        'add-tool': el => ut_addNewToolToCategory(el.dataset.category),
        'delete-category': el => ut_deleteCategory(el.dataset.category),
        'edit-tool': el => { const index = Number.parseInt(el.dataset.index || '', 10); if (Number.isInteger(index)) ut_editTool(el.dataset.category, index); },
        'delete-tool': el => { const index = Number.parseInt(el.dataset.index || '', 10); if (Number.isInteger(index)) ut_deleteTool(el.dataset.category, index); },
        'trigger-sync': el => {
            const index = Number.parseInt(el.dataset.index || '', 10);
            const tool = ut_categorizedTools[el.dataset.category]?.[index];
            if (!tool) return;
            ut_startToolScan(tool);
        },
        'radar-edit': el => {
            el.disabled = true;
            window.GmsUpdateRadarSettings.open()
                .catch(error => window.showToast?.(error.message, 'error'))
                .finally(() => { el.disabled = false; });
        },
        'hide-builtin': el => {
            const category = el.dataset.category;
            const index = Number.parseInt(el.dataset.index || '', 10);
            const tool = ut_categorizedTools[category]?.[index];
            if (!tool) return;
            ut_hideBuiltin(el.dataset.builtinId);
            ut_categorizedTools[category].splice(index, 1);
            ut_saveCategories();
            ut_renderToolsGrid();
            showToast(`已隐藏「${tool.title}」`, 'info');
        },
    });
    ut_renderScanButtons();
    ut_scanController.refresh();
}

function ut_renderScanButtons() {
    document.querySelectorAll('#ut-grid [data-tools-action="trigger-sync"]').forEach(button => {
        const tool = ut_categorizedTools[button.dataset.category]?.[Number(button.dataset.index)];
        if (!tool) return;
        const busy = ut_scanController.isBusy(tool.scan_task);
        button.disabled = !ut_scanController.canStart(tool.scan_task);
        button.textContent = busy ? '扫描中' : ut_scanController.unavailable ? '确认中' : '触发扫描';
        button.setAttribute('aria-busy', String(busy));
        button.setAttribute('aria-label', button.textContent);
        button.title = busy ? '对应数据源正在扫描' : ut_scanController.unavailable ? '扫描状态暂不可用，正在重试' : '触发当前数据源扫描';
    });
}

function ut_renderAllCategories(grid) {
    const categories = Object.keys(ut_categorizedTools);
    if (categories.length === 0) {
        grid.innerHTML = toolsRenderEmptyGrid({
            icon: '🧰', title: '还没有工具', hint: '点击下方按钮添加分类和工具',
        });
        return;
    }

    grid.innerHTML = categories.map((category, catIndex) => toolsRenderCategorySection({
        category,
        catIndex,
        icon: ut_getCategoryInfo(category).icon,
        count: ut_categorizedTools[category].length,
        cardsHtml: ut_categorizedTools[category]
            .map((tool, index) => ut_createToolCard(tool, category, index, toolsCategoryColor(catIndex)))
            .join('\n'),
    })).join('');

    // 分类节拖拽本页直绑；dnd-sort.js 的 initDragAndDrop 还会按
    // .category-section 全局叠加绑定（历史现状，见文件尾隐患标注）。
    grid.querySelectorAll('.category-section').forEach(section => {
        if (section.dataset.utDragBound === 'true') return;
        section.dataset.utDragBound = 'true';
        section.addEventListener('dragstart', handleCategoryDragStart);
        section.addEventListener('dragend', handleCategoryDragEnd);
        section.addEventListener('dragover', handleCategoryDragOver);
        section.addEventListener('drop', ut_handleCategoryDrop);
    });

}

function ut_createToolCard(tool, category, index, cardColor) {
    const isSyncTool = tool.action === 'mainline-sync' || tool.action === 'gms-update-sync';
    const isShareFirmwareTool = tool.action === 'shareFirmware';
    // 有 tool_id 且无 url 的下载型工具不显示下载按钮（点击卡片即下载）
    const isDownloadOnlyTool = !isSyncTool && tool.tool_id && !tool.url;

    const actions = [];
    if (tool.builtin_id === 'gms-update-radar') {
        actions.push(`
                <button type="button" class="btn-act act-edit" aria-label="修改" title="修改雷达执行时间、收件人、发送策略和监听任务" data-tools-action="radar-edit">
                    ✏️
                </button>`);
    }
    // sync 工具显示触发按钮
    if (isSyncTool) {
        actions.push(`
                <button type="button" class="btn-act act-primary" aria-label="触发扫描" title="${tool.action === 'gms-update-sync' ? '扫描 GMS/CTS 更新' : '扫描 Mainline release notes'}" data-tools-action="trigger-sync" data-sync-kind="${tool.action}" data-category="${escapeIconAttr(category)}" data-index="${index}" disabled>
                    确认中
                </button>`);
    }
    // 只有有 url 的非内置工具才显示下载按钮
    if (!tool.builtin_id && !isSyncTool && !isShareFirmwareTool && !isDownloadOnlyTool) {
        actions.push(`
                <button type="button" class="btn-act act-primary" aria-label="下载文件" title="下载文件" data-tools-action="download-tool" data-tool-id="${escapeIconAttr(tool.tool_id)}" data-tool-title="${escapeIconAttr(tool.title)}">
                    下载
                </button>`);
    }
    if (!tool.builtin_id) {
        actions.push(toolsRenderEditDeleteActions(category, index));
    }
    // Built-in tools get a hide button so users can remove them.
    if (tool.builtin_id) {
        actions.push(`
                <button type="button" class="btn-act act-danger" aria-label="隐藏此内置工具" title="隐藏此内置工具" data-tools-action="hide-builtin" data-builtin-id="${escapeIconAttr(tool.builtin_id)}" data-category="${escapeIconAttr(category)}" data-index="${index}">
                    🗑️
                </button>`);
    }

    // 卡片点击语义与原逐节点绑定一致：内置动作 > url 打开 > tool_id 下载。
    let clickAttrs = '';
    if (['openWeeklyReport', 'shareFirmware', 'openVpnProxyPanel'].includes(tool.action)) {
        clickAttrs = `data-tools-action="builtin-open" data-builtin-action="${tool.action}"`;
    } else if (tool.url) {
        clickAttrs = `data-tools-action="open-tool" data-url="${escapeIconAttr(tool.url)}"`;
    } else if (tool.tool_id && !isSyncTool) {
        clickAttrs = `data-tools-action="download-tool" data-tool-id="${escapeIconAttr(tool.tool_id)}" data-tool-title="${escapeIconAttr(tool.title)}"`;
    }

    return toolsRenderToolCard({
        tool,
        category,
        index,
        cardColor,
        actionsHtml: actions.join(''),
        clickAttrs,
        dragAttrs: 'data-dragstart="handleToolDragStart" data-r0="event"'
            + ' data-dragend="handleToolDragEnd" data-r1="event"'
            + ' data-dragover="handleToolDragOver" data-r2="event"'
            + ' data-drop="ut_handleToolDrop" data-r3="event"',
    });
}

// 常用工具拖拽排序。
// 隐患标注（暂不改架构）：本页复用 dnd-sort.js 的共享拖拽状态
// （draggedTool/draggedCategory/draggedCategoryIndex）与
// dragstart/dragover 处理器，仅 drop 换成下面的 ut_* 版本操作
// ut_categorizedTools。dnd-sort.js 的 initDragAndDrop 用全局
// .category-section 选择器绑事件，不排除本页节点；两页网格又都
// 常驻 DOM，跨页拖拽或叠加绑定会把对方页面的索引/数据集混进
// 本页的 moveTool/moveCategory。改动任一侧需同步核对另一侧。

function ut_handleToolDrop(e) {
    e.preventDefault();
    const card = e.target.closest('.tool-card');
    if (!card || !draggedTool) return;
    const targetCategory = card.dataset.toolCategory;
    const targetIndex = parseInt(card.dataset.toolIndex);
    if (targetCategory === draggedTool.category &&
        targetIndex === draggedTool.index) return;
    moveTool(ut_categorizedTools, draggedTool.category, draggedTool.index, targetCategory, targetIndex, ut_saveCategories);
    ut_renderToolsGrid();
}

function ut_handleCategoryDrop(e) {
    e.preventDefault();
    const section = e.target.closest('.category-section');
    if (!section || draggedCategoryIndex === null) return;
    const targetIndex = parseInt(section.dataset.categoryIndex);
    if (targetIndex === draggedCategoryIndex) return;
    moveCategory(ut_categorizedTools, draggedCategoryIndex, targetIndex, (newData) => { ut_categorizedTools = newData; ut_saveCategories(); });
    ut_renderToolsGrid();
}

async function ut_startToolScan(tool) {
    const status = await ut_scanController.refresh();
    if (!status) {
        showToast('扫描状态暂不可用，正在重试', 'warning');
        return;
    }
    if (!ut_scanController.canStart(tool.scan_task)) return;
    const title = tool.sync_title || tool.title;
    if (tool.action === 'mainline-sync' && status.db_exists) {
        ut_mainlineSelection = {task: tool.scan_task, title};
        ModalManager.open('mainline-sync-modal');
        return;
    }
    const confirmed = await showConfirmDialog(
        status.db_exists ? title + '扫描' : '首次扫描提示',
        status.db_exists ? '确定执行全量扫描吗？' :
            '首次使用将执行全量扫描。扫描读取本机 Firefox 登录 Cookie；登录失效时请重新登录后重试。'
    );
    if (confirmed) await ut_submitToolScan('full', {task: tool.scan_task, title});
}

function ut_closeMainlineSyncModal() {
    ut_mainlineSelection = null;
    ModalManager.close('mainline-sync-modal');
}

async function ut_confirmMainlineKnownIssuesSync(mode) {
    const selection = ut_mainlineSelection;
    ut_closeMainlineSyncModal();
    if (selection) await ut_submitToolScan(mode, selection);
}

async function ut_submitToolScan(mode, selection) {
    const run = await ut_scanController.start(selection.task, mode, selection.title);
    if (run?.running) showToast(selection.title + (run.joined ? '已关联正在运行的扫描' : '扫描已启动'), 'info');
}

async function ut_promptNewSuiteDownloads(sources, runId) {
    try {
        const params = new URLSearchParams({ limit: '20', run_id: String(runId) });
        (Array.isArray(sources) ? sources : []).forEach(source => params.append('source_key', source));
        const result = await apiCall('/api/gms-update-center/artifacts/new?' + params.toString(), 'GET', null,
            {silentToast: true});
        const items = result && result.data && Array.isArray(result.data.items) ? result.data.items : [];
        if (!items.length) return;
        const first = items[0];
        const confirmed = await showConfirmDialog(
            '发现新测试套件',
            `本次扫描发现 ${items.length} 个新测试套件。是否跳转到“测试套件”页面并填入下载地址？`
        );
        if (!confirmed) return;
        switchPage('test-suites');
        window.GmsResources.timeout(() => {
            const input = document.getElementById('suite-download-url');
            if (input) {
                input.value = first.download_url || '';
                input.focus();
                input.select();
            }
            showToast('已填入最新套件下载地址，可点击“⬇️ 下载套件”开始下载', 'info');
        }, 120);
    } catch (error) {
        console.warn('检查新增测试套件失败:', error);
    }
}

async function downloadTestSuite() {
    const input = document.getElementById('suite-download-url');
    const url = input ? input.value.trim() : '';
    if (!url) {
        showToast('请输入测试套件下载地址', 'warning');
        return;
    }
    const button = document.getElementById('btn-download-suite');
    const progressWrap = document.getElementById('suite-download-progress');
    const statusEl = document.getElementById('suite-progress-status');
    const barEl = document.getElementById('suite-progress-bar');
    const percentEl = document.getElementById('suite-progress-percent');
    if (button) button.disabled = true;
    if (progressWrap) progressWrap.style.display = 'block';
    if (statusEl) statusEl.textContent = '准备下载...';
    if (barEl) barEl.style.width = '0%';
    if (percentEl) percentEl.textContent = '0%';
    try {
        const result = await apiCall('/api/test/suites/download-url', 'POST', {url}, {silentToast: true});
        showToast(result.message || '下载任务已启动', 'success');
        if (result.task_id) {
            pollTestSuiteDownload(result.task_id, button);
        } else {
            if (statusEl) statusEl.textContent = result.message || '下载完成';
            if (barEl) barEl.style.width = '100%';
            if (percentEl) percentEl.textContent = '100%';
            if (button) button.disabled = false;
            if (typeof refreshTestSuiteBrowser === 'function') runSuiteBrowserAction(() => refreshTestSuiteBrowser());
        }
    } catch (error) {
        if (button) button.disabled = false;
        if (statusEl) statusEl.textContent = '下载失败';
        showToast('下载套件失败: ' + error.message, 'error');
    }
}

async function pollTestSuiteDownload(taskId, button) {
    const statusEl = document.getElementById('suite-progress-status');
    const barEl = document.getElementById('suite-progress-bar');
    const percentEl = document.getElementById('suite-progress-percent');
    try {
        const result = await apiCall('/api/test/suites/download-status/' + encodeURIComponent(taskId), 'GET', null,
            {silentToast: true});
        const task = result.task || {};
        const progress = Math.max(0, Math.min(100, Number(task.progress || 0)));
        if (statusEl) statusEl.textContent = task.message || task.status || '下载中...';
        if (barEl) barEl.style.width = progress.toFixed(0) + '%';
        if (percentEl) percentEl.textContent = progress.toFixed(0) + '%';
        if (task.status === 'completed') {
            if (button) button.disabled = false;
            showToast('测试套件下载完成', 'success');
            if (typeof refreshTestSuiteBrowser === 'function') runSuiteBrowserAction(() => refreshTestSuiteBrowser());
            return;
        }
        if (task.status === 'error') {
            if (button) button.disabled = false;
            showToast('测试套件下载失败: ' + (task.error || '未知错误'), 'error');
            return;
        }
        window.GmsResources.timeout(() => pollTestSuiteDownload(taskId, button), 1500);
    } catch (error) {
        if (button) button.disabled = false;
        showToast('下载状态查询失败: ' + error.message, 'error');
    }
}

function ut_downloadTool(toolId, title) {
    if (!toolId) {
        showToast('该工具未配置下载文件', 'warning');
        return;
    }
    const encodedPath = encodeURIComponent(toolId);
    const a = document.createElement('a');
    a.href = `/api/tools/download/${encodedPath}`;
    a.download = '';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    showToast(`正在下载: ${title}`, 'info');
}

// --- Tool CRUD ---
function ut_addNewToolToCategory(category) {
    ut_editingTool = null;
    ut_updateCategorySelect();
    document.getElementById('ut-tool-modal-title').textContent = '添加工具到 ' + category;
    document.getElementById('ut-tool-category').value = category;
    document.getElementById('ut-tool-title').value = '';
    document.getElementById('ut-tool-icon').value = '';
    document.getElementById('ut-tool-desc').value = '';
    document.getElementById('ut-tool-filepath').value = '';
    ModalManager.open('ut-tool-modal');
}

function ut_editTool(category, index) {
    const tool = ut_categorizedTools[category][index];
    ut_editingTool = { category, index };
    ut_updateCategorySelect();
    document.getElementById('ut-tool-modal-title').textContent = '编辑工具';
    document.getElementById('ut-tool-category').value = category;
    document.getElementById('ut-tool-title').value = tool.title || '';
    document.getElementById('ut-tool-icon').value = tool.icon || '';
    document.getElementById('ut-tool-desc').value = tool.description || '';
    document.getElementById('ut-tool-filepath').value = tool.tool_id || '';
    ModalManager.open('ut-tool-modal');
}

function ut_saveTool() {
    const category = document.getElementById('ut-tool-category').value.trim();
    const title = document.getElementById('ut-tool-title').value.trim();
    const icon = document.getElementById('ut-tool-icon').value.trim() || '🔧';
    const description = document.getElementById('ut-tool-desc').value.trim();
    const filePath = document.getElementById('ut-tool-filepath').value.trim();

    if (!category) { showToast('请选择分类', 'warning'); return; }
    if (!title) { showToast('请输入工具名称', 'warning'); return; }

    if (!ut_categorizedTools[category]) {
        ut_categorizedTools[category] = [];
    }

    const toolData = { icon, title, description, tool_id: filePath };

    if (ut_editingTool) {
        // 编辑模式
        const oldCat = ut_editingTool.category;
        const oldIdx = ut_editingTool.index;
        if (oldCat === category) {
            ut_categorizedTools[category][oldIdx] = toolData;
        } else {
            ut_categorizedTools[oldCat].splice(oldIdx, 1);
            if (ut_categorizedTools[oldCat].length === 0) delete ut_categorizedTools[oldCat];
            ut_categorizedTools[category].push(toolData);
        }
    } else {
        ut_categorizedTools[category].push(toolData);
    }

    ut_saveCategories();
    ut_renderToolsGrid();
    const isEdit = !!ut_editingTool;
    ut_closeToolModal();
    showToast(isEdit ? '工具已更新' : '工具已添加', 'success');
}

function ut_deleteTool(category, index) {
    _deleteTool(ut_categorizedTools, category, index, ut_saveCategories, ut_renderToolsGrid, { showName: true });
}

function ut_closeToolModal() {
    _closeModal('ut-tool-modal', () => { ut_editingTool = null; });
}

// --- Category CRUD ---
function ut_showAddCategoryModal() {
    _showAddCategoryModal('ut-category-modal', { name: 'ut-category-name', icon: 'ut-category-icon' }, () => { ut_editingCategory = null; });
}

// 共享按钮按页面打开各自的分类模态框。
function toolsPageAddCategory(kind) {
    if (kind === 'tools') {
        ut_showAddCategoryModal();
        return;
    }
    showAddCategoryModal();
}

// 为共享片段设置各页原有 ID 与按钮目标；重复切页不重复初始化。
function initToolsPageBody(kind) {
    const host = document.querySelector(`[data-tools-page="${kind}"]`);
    if (!host || host.dataset.toolsPageReady === 'true') return;
    host.dataset.toolsPageReady = 'true';
    const scroll = host.querySelector('[data-tools-scroll]');
    const grid = host.querySelector('[data-tools-grid]');
    const addBtn = host.querySelector('[data-tools-add]');
    if (scroll) {
        scroll.id = host.dataset.scrollId || '';
        delete scroll.dataset.toolsScroll;
    }
    if (grid) {
        grid.id = host.dataset.gridId || '';
        delete grid.dataset.toolsGrid;
    }
    if (addBtn) {
        addBtn.dataset.click = 'toolsPageAddCategory';
        addBtn.dataset.r0 = 'dataset.toolsKind';
        addBtn.dataset.toolsKind = host.dataset.addKind || kind;
        delete addBtn.dataset.toolsAdd;
    }
}

function ut_closeCategoryModal() {
    _closeModal('ut-category-modal', () => { ut_editingCategory = null; });
}

function ut_saveCategory() {
    const name = document.getElementById('ut-category-name').value.trim();
    const icon = document.getElementById('ut-category-icon').value.trim() || '📁';

    if (!name) { showToast('请输入分类名称', 'warning'); return; }
    if (ut_categorizedTools[name] && (!ut_editingCategory || ut_editingCategory !== name)) {
        showToast('分类已存在', 'warning'); return;
    }

    if (ut_editingCategory && ut_editingCategory !== name) {
        // 重命名
        ut_categorizedTools[name] = ut_categorizedTools[ut_editingCategory];
        ut_categoryMeta[name] = ut_categoryMeta[ut_editingCategory] || UT_DEFAULT_CATEGORIES[ut_editingCategory] || {};
        delete ut_categorizedTools[ut_editingCategory];
        delete ut_categoryMeta[ut_editingCategory];
        // Renaming away from a built-in category also suppresses the old name.
        ut_setCategoryHidden(ut_editingCategory, true);
    }
    if (!ut_categorizedTools[name]) {
        ut_categorizedTools[name] = [];
    }
    ut_categoryMeta[name] = {
        ...(ut_categoryMeta[name] || UT_DEFAULT_CATEGORIES[name] || {}),
        icon,
    };

    // Adding a deleted category re-enables its built-in tools.
    const wasHidden = ut_getHiddenCategories().has(name);
    ut_setCategoryHidden(name, false);
    if (wasHidden) ut_ensureBuiltInTools();
    ut_saveCategories();
    ut_renderToolsGrid();
    ut_closeCategoryModal();
    showToast(`分类"${name}"已保存`, 'success');
}

function ut_editCategory(oldName) {
    ut_editingCategory = oldName;
    document.getElementById('ut-category-name').value = oldName;
    const catInfo = ut_getCategoryInfo(oldName);
    document.getElementById('ut-category-icon').value = catInfo.icon;
    ModalManager.open('ut-category-modal');
}

function ut_deleteCategory(categoryName) {
    _deleteCategory(ut_categorizedTools, categoryName, [
        (cat) => {
            delete ut_categoryMeta[cat];
            ut_setCategoryHidden(cat, true);
        }
    ], ut_saveCategories, ut_renderToolsGrid);
}

function ut_updateCategorySelect() {
    const select = document.getElementById('ut-tool-category');
    if (!select) return;
    select.innerHTML = '';
    const empty = document.createElement('option');
    empty.value = '';
    empty.textContent = '-- 选择分类 --';
    select.appendChild(empty);
    Object.keys(ut_categorizedTools).forEach(cat => {
        const option = document.createElement('option');
        option.value = cat;
        option.textContent = cat;
        select.appendChild(option);
    });
}

// --- Utility Tool File Browser (reuses #file-browser-modal) ---
async function ut_browseFiles() {
    return openServerFileBrowser({mode: 'utility-tool', title: '选择可下载工具',
        targetInputId: 'ut-tool-filepath', rememberScope: 'utility-tool'});
}

