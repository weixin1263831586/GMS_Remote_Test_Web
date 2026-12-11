// Shell 模块：常用网址管理（从 shell.html 内联脚本尾部提取）。
// ==================== 常用网址管理（支持分类）====================
let categorizedTools = {};
let currentCategory = 'all';
const CATEGORIES_STORAGE_KEY = 'gms_tools_categories';

// 默认分类
const DEFAULT_CATEGORIES = {
    [COMPANY_CATEGORY]: { icon: COMPANY_ICON, color: 'var(--danger-color)' },
    'Google': { icon: '🔍', color: 'var(--info-color)' },
    '开发工具': { icon: '🛠️', color: 'var(--success-color)' },
    '社交媒体': { icon: '💬', color: 'var(--warning-color)' }
};

// 常用 Emoji 列表
const commonEmojis = [
    '🌐', '📚', '🎵', '🎮', '📊', '📈', '🔧', '⚙️',
    '💻', '🖥️', '📱', '⌨️', '🖱️', '🔌', '💾', '💿',
    '🎨', '🎬', '📷', '🎥', '📺', '📻', '🎧', '🎙️',
    '⚡', '🔥', '💡', '🌟', '✨', '🎯', '🏆', '🎪',
    '🌍', '🌎', '🌏', '🗺️', '🧭', '📍', '🔱', '⛰️',
    '🚀', '✈️', '🛸', '🚁', '🚂', '🚗', '🏠', '🏢',
    '📧', '📨', '📩', '📤', '📥', '📦', '📫', '📪',
    '🔒', '🔓', '🔑', '🗝️', '🔐', '🔎', '🔍', '🔬'
];

async function loadToolsList(signal = window.GmsPageLifecycle.signalFor('websites')) {
    if (!window.gmsPrivateStorageKey(CATEGORIES_STORAGE_KEY)) return;
    initToolsPageBody('websites');
    continueLoadingLocalData();
    await loadToolsFromServer(signal);
    signal?.throwIfAborted();
}

function continueLoadingLocalData() {
    // 检查本地是否有数据
    const categorizedStored = window.gmsReadPrivateStorage(CATEGORIES_STORAGE_KEY);
    if (categorizedStored) {
        try {
            categorizedTools = JSON.parse(categorizedStored);
            if (Array.isArray(categorizedTools['其他']) && COMPANY_CATEGORY !== '其他') {
                categorizedTools[COMPANY_CATEGORY] = [
                    ...(categorizedTools[COMPANY_CATEGORY] || []),
                    ...categorizedTools['其他'],
                ];
                delete categorizedTools['其他'];
                saveCategories({ sync: false });
            }
            renderToolsGrid();
            return;
        } catch (e) {
            console.error('加载分类数据失败:', e);
        }
    }

    // 使用默认数据
    categorizedTools = {
        [COMPANY_CATEGORY]: COMPANY_HOME_URL
            ? [{ icon: COMPANY_ICON, title: `${COMPANY_CATEGORY} 官网`, url: COMPANY_HOME_URL }]
            : [],
        'Google': [
            { icon: '🔍', title: 'Google', url: 'https://www.google.com' },
            { icon: '📧', title: 'Gmail', url: 'https://gmail.com' }
        ],
        '开发工具': [
            { icon: '📦', title: 'GitHub', url: 'https://github.com' },
            ...(EXTERNAL_SERVICES.grafana_url
                ? [{ icon: '📊', title: 'Grafana', url: EXTERNAL_SERVICES.grafana_url }]
                : [])
        ]
    };

    saveCategories({ sync: false });
    renderToolsGrid();
}

function saveCategories({ sync = true } = {}) {
    // Persist locally; synchronize only explicit user changes.
    window.gmsWritePrivateStorage(CATEGORIES_STORAGE_KEY, JSON.stringify(categorizedTools));

    if (sync) {
        void syncToolsToServer();
    }
}
