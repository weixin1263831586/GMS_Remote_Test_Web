// Shared page-level browser utilities.

// Scope selection shared by manual tests and ATS; callers own report identity, async reads, preflight.
function clearOpposingTestScope(mode, {moduleField, caseField, reportField}) {
    const fields = mode === 'retry' ? [moduleField, caseField]
        : mode === 'module_case' ? [reportField] : [];
    for (const field of fields) if (field) field.value = '';
}

function normalizeTimestampInput(value) {
    return String(value ?? '').trim().replace(/^(\d{4}-\d{2}-\d{2}) /, '$1T')
        .replace(/(\.\d{3})\d+/, '$1');
}

function parseTimestampMillis(value) {
    if (value == null || value === '') return NaN;
    if (value instanceof Date) return value.getTime();
    const normalized = normalizeTimestampInput(value);
    // Wall times without an offset are not absolute instants.
    if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.test(normalized)) return NaN;
    return Date.parse(normalized);
}

// Offset-aware instants use browser time unless a schedule zone is given; offset-free wall text is display-only, never instant math.
function formatLocalTimestamp(value, {precision = 'second', timeZone, fallback} = {}) {
    if (value == null || value === '') return fallback ?? '';
    const raw = String(value).trim();
    const invalid = () => fallback ?? raw;
    if (/^\d{4}-\d{2}-\d{2}$/.test(raw)) return precision === 'time' ? invalid() : raw;
    const normalized = normalizeTimestampInput(raw);
    const naive = /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})(?::(\d{2})(?:\.\d+)?)?$/.exec(normalized);
    if (naive) {
        const clock = naive[2] + (precision === 'minute' ? '' : ':' + (naive[3] || '00'));
        if (precision === 'date') return naive[1];
        return precision === 'time' ? clock : naive[1] + ' ' + clock;
    }
    const date = new Date(parseTimestampMillis(value));
    if (!Number.isFinite(date.getTime())) return invalid();
    const options = {year: 'numeric', month: '2-digit', day: '2-digit',
        hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23'};
    if (timeZone) options.timeZone = timeZone;
    let parts;
    try {
        parts = Object.fromEntries(new Intl.DateTimeFormat('en-CA', options)
            .formatToParts(date).map(part => [part.type, part.value]));
    } catch (_) { return invalid(); }
    const day = parts.year + '-' + parts.month + '-' + parts.day;
    const clock = parts.hour + ':' + parts.minute + (precision === 'minute' ? '' : ':' + parts.second);
    if (precision === 'date') return day;
    return precision === 'time' ? clock : day + ' ' + clock;
}

function debounce(func, wait) {
    let timer = null;
    return function(...args) {
        clearTimeout(timer);
        timer = setTimeout(() => func.apply(this, args), wait);
    };
}

function normalizeApiTextError(text) {
    const message = String(text || '').trim();
    const lower = message.toLowerCase();
    if (lower.startsWith('<!doctype html') || lower.startsWith('<html')) {
        return '服务器返回了 HTML 错误页，请稍后重试或查看服务端日志';
    }
    return message;
}

const HTML_ENTITIES = Object.freeze({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#039;'
});

// Only presentation is normalized; report/suite execution types stay intact.
function suiteTypeColorKey(value) {
    const type = String(value ?? '').trim().toLowerCase();
    if (type === 'cts-verifier') return 'cts-v';
    if (type === 'cts-on-gsi' || type === 'gsi') return 'cts';
    if (type === 'gts-root' || type === 'gts-interactive') return 'gts';
    return /^[a-z0-9-]+$/.test(type) ? type : '';
}

// Native suite selects keep full path values, keyboard nav + grouped ordering; presentation keys use the suite-badge palette.
function renderGroupedSuiteOptions(select, suites, {compare, emptyLabel = '', includeEmpty = false} = {}) {
    const groups = new Map();
    for (const suite of suites) {
        const rawType = String(suite.test_type || suite.suite_type || '').trim().toUpperCase();
        const type = rawType === 'GTS-ROOT' ? 'GTS' : rawType;
        const path = suite.tools_path || suite.full_path || '';
        if (!type || !path) continue;
        if (!groups.has(type)) groups.set(type, []);
        groups.get(type).push(suite);
    }
    const nodes = [];
    if (includeEmpty || !groups.size) {
        const empty = new Option(emptyLabel, '');
        empty.disabled = true;
        empty.selected = true;
        nodes.push(empty);
    }
    for (const type of [...groups.keys()].sort()) {
        const group = document.createElement('optgroup');
        group.label = type === 'CTS-VERIFIER' ? 'CTS-V' : type;
        group.className = 'suite-type-option';
        group.dataset.type = suiteTypeColorKey(type);
        const entries = groups.get(type);
        if (compare) entries.sort(compare);
        for (const suite of entries) {
            const path = suite.tools_path || suite.full_path;
            const option = new Option(path, path);
            option.className = 'suite-type-option';
            option.dataset.type = group.dataset.type;
            group.append(option);
        }
        nodes.push(group);
    }
    select.replaceChildren(...nodes);
}

function escapeHtml(text) {
    if (text === null || text === undefined) return '';
    return String(text).replace(/[&<>"']/g, char => HTML_ENTITIES[char]);
}

// 数据区加载占位（.loading-orbit，样式见 loading-orbit.css）；stage=true 时固定视口居中。
function loadingOrbitHtml(text, stage) {
    return `<div class="loading-orbit${stage ? ' loading-orbit--stage' : ''}" role="status" aria-label="${escapeHtml(text)}"><div class="loading-orbit-bar" aria-hidden="true"></div><div class="loading-orbit-cards" aria-hidden="true"><div class="loading-orbit-card"></div><div class="loading-orbit-card"></div><div class="loading-orbit-card"></div><div class="loading-orbit-card"></div></div><div class="loading-orbit-panels" aria-hidden="true"><div class="loading-orbit-panel"></div><div class="loading-orbit-panel"></div></div><span class="loading-orbit-text">${escapeHtml(text)}</span></div>`;
}

// 幂等更新已有动画容器文案，避免重复刷新重播；返回是否新注入。
function setLoadingOrbit(box, text, stage) {
    if (!box) return false;
    const existing = box.querySelector(':scope > .loading-orbit');
    if (existing) {
        existing.classList.toggle('loading-orbit--stage', Boolean(stage));
        existing.setAttribute('aria-label', text);
        const label = existing.querySelector('.loading-orbit-text');
        if (label) label.textContent = text;
        return false;
    }
    box.innerHTML = loadingOrbitHtml(text, stage);
    return true;
}

// Declarative first-paint hosts reuse the business-read renderer.
function mountDeclaredLoadingOrbits(root = document) {
    for (const host of root.querySelectorAll('[data-loading-orbit]')) {
        setLoadingOrbit(host, host.dataset.loadingOrbit, host.hasAttribute('data-loading-orbit-stage'));
    }
}
// Mount before business chunks so declared hosts never flash raw text.
mountDeclaredLoadingOrbits();

function formatBytes(bytes, hideIfZero = false) {
    if (hideIfZero && (!bytes || bytes === '0')) return '';
    const numBytes = parseInt(bytes, 10) || 0;
    if (numBytes <= 0) return '0 B';
    const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
    const i = Math.min(Math.floor(Math.log(numBytes) / Math.log(1024)), sizes.length - 1);
    return parseFloat((numBytes / Math.pow(1024, i)).toFixed(2)) + ' ' + sizes[i];
}

function formatBinaryBytes(value, {decimals = 1, fallback = '-', maxUnitIndex = 4} = {}) {
    if (value === null || value === undefined || value === '') return fallback;
    const count = Number(value);
    if (!Number.isFinite(count) || count < 0) return fallback;
    if (count === 0) return '0 B';
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
    const cap = Math.min(Math.max(0, maxUnitIndex), units.length - 1);
    const scale = Math.min(Math.floor(Math.log(count) / Math.log(1024)), cap);
    return (count / Math.pow(1024, scale)).toFixed(scale === 0 ? 0 : decimals) + ' ' + units[scale];
}

function formatDuration(v, {unit = 's', style = 'compact', fallback = ''} = {}) {
    const n = Number(unit === 'ms' ? v || 0 : v);
    if (style === 'ms' || unit === 'ms') {
        if (!Number.isFinite(n) || n < 0) return fallback || '—';
        if (n < 1000) return `${Math.round(n)} ms`;
        const s = Math.round(n / 1000), m = Math.floor(s / 60);
        return s < 60 ? `${s.toLocaleString('zh-CN')} 秒` : `${m.toLocaleString('zh-CN')} 分 ${s % 60} 秒`;
    }
    if (style === 'agent') {
        if (!Number.isFinite(n) || n < 0) return fallback;
        if (n > 0 && n < 1) return '不足 1 秒';
        if (n < 60) return `${Math.round(n)} 秒`;
        const total = Math.round(n);
        const m = Math.floor(total / 60), r = total % 60;
        return r ? `${m} 分 ${r} 秒` : `${m} 分钟`;
    }
    const s = Math.max(0, Math.floor(Number.isFinite(n) ? n : 0));
    const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
    return d ? `${d}天${h ? `${h}小时` : ''}` : h ? `${h}小时${m ? `${m}分钟` : ''}` : m ? `${m}分钟` : `${s}秒`;
}

function triggerDownload(url, filename, isBlobUrl = false) {
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    link.style.display = 'none';
    document.body.appendChild(link);
    link.click();
    if (isBlobUrl) {
        (window.GmsResources?.timeout || setTimeout)(() => {
            link.remove();
            window.URL.revokeObjectURL(url);
        }, 100);
    } else link.remove();
}

// Clipboard API 不可用或被拒时回退隐藏 textarea + execCommand；独立命名以免覆盖页面级 copyText。
function copyTextToClipboard(text) {
    const value = String(text ?? '');
    if (navigator.clipboard?.writeText) {
        return navigator.clipboard.writeText(value).catch(() => copyTextViaExecCommand(value));
    }
    return Promise.resolve().then(() => copyTextViaExecCommand(value));
}

function copyTextViaExecCommand(value) {
    const textArea = document.createElement('textarea');
    textArea.value = value;
    Object.assign(textArea.style, {
        position: 'fixed', left: '0', top: '0', width: '1px', height: '1px', opacity: '0', pointerEvents: 'none'
    });
    document.body.appendChild(textArea);
    textArea.focus();
    textArea.select();
    let copied = false;
    try { copied = document.execCommand('copy'); } finally { document.body.removeChild(textArea); }
    if (!copied) throw new Error('浏览器未允许复制，请手动复制');
    return value;
}

const themeColorCache = new Map();
let themeColorCtx = null;
let themeColorSig = '';

function readThemeToken(name) {
    if (typeof getComputedStyle !== 'function' || !document.documentElement) return '';
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

function invalidateThemeColorCache() {
    themeColorCache.clear();
    themeColorSig = '';
}

function syncThemeColorCache() {
    const sig = readThemeToken('--primary-color') + '|' + readThemeToken('--card-bg') + '|' + readThemeToken('--darker-bg');
    if (sig !== themeColorSig) {
        themeColorCache.clear();
        themeColorSig = sig;
    }
}

function resolveThemeColor(name) {
    syncThemeColorCache();
    if (themeColorCache.has(name)) return themeColorCache.get(name);
    const raw = readThemeToken(name);
    if (!raw) throw new Error('Missing CSS theme token: ' + name);
    const supportsColor = typeof CSS !== 'undefined' && typeof CSS.supports === 'function';
    if (supportsColor && !CSS.supports('color', raw)) {
        throw new Error('Invalid CSS theme expression: ' + name);
    }
    if (!raw.includes('(')) {
        themeColorCache.set(name, raw);
        return raw;
    }
    if (!document.body) throw new Error('Theme color resolution requires document.body: ' + name);
    const host = document.createElement('span');
    host.style.display = 'none';
    host.style.color = 'CanvasText';
    const probe = document.createElement('span');
    probe.style.color = raw;
    host.appendChild(probe);
    document.body.appendChild(host);
    let resolved = getComputedStyle(probe).color.trim();
    host.style.color = 'HighlightText';
    const fallbackCheck = getComputedStyle(probe).color.trim();
    host.remove();
    if (!resolved || resolved !== fallbackCheck) {
        throw new Error('Failed to resolve CSS theme token: ' + name);
    }
    themeColorCache.set(name, resolved);
    return resolved;
}

function colorWithAlpha(color, alpha) {
    const text = String(color || '').trim();
    if (!text) throw new Error('Theme color cannot be empty');
    const clamped = Math.max(0, Math.min(1, Number(alpha)));
    if (!Number.isFinite(clamped)) throw new Error('Invalid alpha value: ' + alpha);
    if (typeof CSS !== 'undefined' && typeof CSS.supports === 'function' && !CSS.supports('color', text)) {
        throw new Error('Unsupported CSS color: ' + text);
    }
    themeColorCtx = themeColorCtx || document.createElement('canvas').getContext('2d');
    if (!themeColorCtx) throw new Error('Canvas 2D context unavailable for color parsing');
    const fromExpr = 'rgb(from ' + text + ' r g b / 1)';
    const expr = (typeof CSS !== 'undefined' && CSS.supports?.('color', fromExpr)) ? fromExpr : text;
    themeColorCtx.clearRect(0, 0, 1, 1);
    themeColorCtx.fillStyle = expr;
    themeColorCtx.fillRect(0, 0, 1, 1);
    const d = themeColorCtx.getImageData(0, 0, 1, 1).data;
    return `rgba(${d[0]}, ${d[1]}, ${d[2]}, ${clamped})`;
}

window.debounce = debounce;
window.normalizeApiTextError = normalizeApiTextError;
window.escapeHtml = escapeHtml;
window.formatBytes = formatBytes;
window.triggerDownload = triggerDownload;
window.copyTextToClipboard = copyTextToClipboard;
window.GmsThemeColor = Object.freeze({
    read: readThemeToken,
    resolve: resolveThemeColor,
    withAlpha: colorWithAlpha,
    validate: (tokens = []) => tokens.forEach(resolveThemeColor),
    invalidate: invalidateThemeColorCache,
});

// Keep the operation icon and restore the idle markup after a request.
const actionButtonStates = new WeakMap();
function setActionButtonBusy(button, busy, label) {
    if (!button) return;
    let state = actionButtonStates.get(button);
    if (busy) {
        if (!state) {
            state = {nodes: [...button.childNodes], disabled: button.disabled,
                ariaBusy: button.getAttribute('aria-busy')};
            actionButtonStates.set(button, state);
        }
        const icons = state.nodes.filter(node => node.nodeType === 1 &&
            node.matches('.ui-icon, .test-action-icon'));
        button.replaceChildren(...icons, document.createTextNode((icons.length ? ' ' : '') + label));
        button.disabled = true;
        button.setAttribute('aria-busy', 'true');
    } else if (state) {
        button.replaceChildren(...state.nodes);
        button.disabled = state.disabled;
        if (state.ariaBusy === null) button.removeAttribute('aria-busy');
        else button.setAttribute('aria-busy', state.ariaBusy);
        actionButtonStates.delete(button);
    }
}
async function withActionButtonBusy(button, label, task) {
    setActionButtonBusy(button, true, label);
    const state = actionButtonStates.get(button);
    if (state) state.pending = (state.pending || 0) + 1;
    const started = performance.now();
    try {
        return await task();
    } finally {
        // Fast cached reads still need a visible acknowledgement of the click.
        if (state && label === '刷新中') {
            const remaining = 350 - (performance.now() - started);
            if (remaining > 0) await new Promise(resolve => setTimeout(resolve, remaining));
        }
        if (state && actionButtonStates.get(button) === state && --state.pending === 0) {
            setActionButtonBusy(button, false);
        }
    }
}

// Presentation only: offset and opaque-cursor pages retain their own data contracts.
function renderPagerControls({first, previous, next, label, canPrevious, canNext, text, busy = false}) {
    if (first) first.disabled = busy || !canPrevious;
    if (previous) previous.disabled = busy || !canPrevious;
    if (next) next.disabled = busy || !canNext;
    if (label && text !== undefined) label.textContent = text;
}
