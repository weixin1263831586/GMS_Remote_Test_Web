// Shared browser utilities used by page-level scripts.

function normalizeTimestampInput(value) {
    return String(value ?? '').trim().replace(/^(\d{4}-\d{2}-\d{2}) /, '$1T')
        .replace(/(\.\d{3})\d+/, '$1');
}

function parseTimestampMillis(value) {
    if (value == null || value === '') return NaN;
    if (value instanceof Date) return value.getTime();
    const normalized = normalizeTimestampInput(value);
    // Unqualified wall times are not absolute instants.
    if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.test(normalized)) return NaN;
    return Date.parse(normalized);
}

// Offset-aware instants use browser time unless a schedule zone is specified.
// Offset-free wall text can be displayed, but is not used for instant arithmetic.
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

function throttle(func, limit) {
    let inThrottle = false;
    return function(...args) {
        if (!inThrottle) {
            func.apply(this, args);
            inThrottle = true;
            setTimeout(() => {
                inThrottle = false;
            }, limit);
        }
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

// Only presentation is normalized; report and suite execution types stay intact.
function suiteTypeColorKey(value) {
    const type = String(value ?? '').trim().toLowerCase();
    if (type === 'cts-verifier') return 'cts-v';
    if (type === 'gts-root' || type === 'gts-interactive') return 'gts';
    return /^[a-z0-9-]+$/.test(type) ? type : '';
}

function escapeHtml(text) {
    if (text === null || text === undefined) return '';
    return String(text).replace(/[&<>"']/g, char => HTML_ENTITIES[char]);
}

// 数据区加载占位：超新星动画（.loading-orbit 舞台，样式见 loading-orbit.css）
// + 说明文字。redmine/gerrit 看板等慢接口的首屏占位复用同一实现。
// stage=true 启用视口锚定舞台（.loading-orbit--stage，fixed 居中），
// 用于整页 Tab 主内容区：页头/工具栏行显隐增高不再牵动动画位置。
function loadingOrbitHtml(text, stage) {
    return '<div class="loading-orbit' + (stage ? ' loading-orbit--stage' : '') + '" role="status" aria-label="' + escapeHtml(text) + '">'
        + '<div class="loading-orbit-bar" aria-hidden="true"></div>'
        + '<div class="loading-orbit-cards" aria-hidden="true">'
        + '<div class="loading-orbit-card"></div><div class="loading-orbit-card"></div>'
        + '<div class="loading-orbit-card"></div><div class="loading-orbit-card"></div></div>'
        + '<div class="loading-orbit-panels" aria-hidden="true">'
        + '<div class="loading-orbit-panel"></div><div class="loading-orbit-panel"></div></div>'
        + '<span class="loading-orbit-text">' + escapeHtml(text) + '</span></div>';
}

// 幂等写入：容器已渲染动画时只改文案、不重建 DOM——重复加载（如 tab
// 初始化 + force 刷新）不会让动画从头重播或移位；返回是否新注入。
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

function safeHeaderPercentEncode(value) {
    const text = String(value ?? '');
    try {
        return encodeURIComponent(text);
    } catch (error) {
        // 编码前移除无效代理字符，确保 Header 为 ASCII。
        return encodeURIComponent(text.replace(/[\uD800-\uDFFF]/g, ''));
    }
}

function formatBytes(bytes, hideIfZero = false) {
    if (hideIfZero && (!bytes || bytes === '0')) return '';
    const numBytes = parseInt(bytes) || 0;
    if (numBytes === 0) return '0 B';

    const k = 1024;
    const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
    const i = Math.floor(Math.log(numBytes) / Math.log(k));
    return parseFloat((numBytes / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i];
}

function triggerDownload(url, filename, isBlobUrl = false) {
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    link.style.display = 'none';
    document.body.appendChild(link);
    link.click();

    if (isBlobUrl) {
        setTimeout(() => {
            document.body.removeChild(link);
            window.URL.revokeObjectURL(url);
        }, 100);
    } else {
        document.body.removeChild(link);
    }
}

// 剪贴板写入统一入口：优先异步 Clipboard API（仅安全上下文可用），
// 失败或缺失时回退到隐藏 textarea + execCommand。返回 Promise：
// 成功 resolve，失败（含 execCommand 返回 false）reject。
// api-docs / automation / redmine 各有同名不同签名的页面级 copyText，
// 共享助手必须用独立命名，避免无条件导出 window.copyText 造成覆盖。
function copyTextToClipboard(text) {
    const value = String(text ?? '');
    if (navigator.clipboard && navigator.clipboard.writeText) {
        return navigator.clipboard.writeText(value).catch(() => copyTextViaExecCommand(value));
    }
    return Promise.resolve().then(() => copyTextViaExecCommand(value));
}

function copyTextViaExecCommand(value) {
    const textArea = document.createElement('textarea');
    textArea.value = value;
    textArea.style.position = 'fixed';
    textArea.style.left = '0';
    textArea.style.top = '0';
    textArea.style.width = '1px';
    textArea.style.height = '1px';
    textArea.style.opacity = '0';
    textArea.style.pointerEvents = 'none';
    document.body.appendChild(textArea);
    textArea.focus();
    textArea.select();
    let copied = false;
    try {
        copied = document.execCommand('copy');
    } finally {
        document.body.removeChild(textArea);
    }
    if (!copied) throw new Error('浏览器未允许复制，请手动复制');
    return value;
}

window.debounce = debounce;
window.throttle = throttle;
window.normalizeApiTextError = normalizeApiTextError;
window.escapeHtml = escapeHtml;
window.safeHeaderPercentEncode = safeHeaderPercentEncode;
window.formatBytes = formatBytes;
window.triggerDownload = triggerDownload;
window.copyTextToClipboard = copyTextToClipboard;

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
            node.matches('svg.ui-icon, .test-action-icon'));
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
