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
        (window.GmsResources?.timeout || setTimeout)(() => {
            link.remove();
            window.URL.revokeObjectURL(url);
        }, 100);
    } else {
        link.remove();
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


/*
 * Single shared fixed-header table lifecycle. Business tables retain their
 * native markup, colgroup, column widths, rows, sort actions and pagination.
 * Only this adapter owns header/body scrolling and scrollbar alignment.
 *
 * Converting an ordinary table to CSS grid requires a column template. Read
 * existing <col> widths when present; otherwise measure the native header
 * before enabling the shared ui-table--scroll-rows role. Never guess business
 * column widths or maintain per-page sticky-header handlers.
 */
(function installFixedHeaderTables() {
    'use strict';
    const selector = [
        'table.ui-table--scroll-rows',
        '.ui-table--scroll-rows[role="table"]:not(table)',
        ':is(.ui-workspace-panel--scroll, .list-table-wrap, .audit-table-wrap, .agent-access-table-wrap, .table-wrap) > table:is(.list-table, .users-table, .agent-access-table, .ui-table)'
    ].join(', ');
    const managed = new WeakMap();

    function columnTemplate(table) {
        const header = table.tHead?.rows?.[0];
        if (!header || !header.cells.length) return '';
        const columns = [...(table.querySelector(':scope > colgroup')?.children || [])];
        if (columns.length === header.cells.length) {
            return columns.map(col => col.style.width || col.getAttribute('width') || 'minmax(0, 1fr)').join(' ');
        }
        const widths = [...header.cells].map(cell => cell.getBoundingClientRect().width);
        if (widths.some(width => width <= 0)) return '';
        return widths.map(width => 'minmax(0, ' + Math.max(1, width).toFixed(3) + 'fr)').join(' ');
    }

    function refresh(table, recalculate = false) {
        const record = managed.get(table);
        if (!record || !table.isConnected) return;
        if (record.measured && recalculate && record.host.clientWidth) {
            // Measure in native table layout so the original colgroup and CSS
            // remain authoritative under responsive resizes.
            const top = record.body.scrollTop;
            table.classList.remove('ui-table--scroll-rows');
            record.host.classList.remove('ui-table-scroll-host');
            table.style.removeProperty('--ui-scroll-table-columns');
            table.style.minWidth = record.nativeMinWidth;
            const columns = columnTemplate(table);
            if (columns) table.style.setProperty('--ui-scroll-table-columns', columns);
            table.classList.add('ui-table--scroll-rows');
            record.host.classList.add('ui-table-scroll-host');
            table.style.minWidth = record.nativeMinWidth;
            if (table.scrollWidth > table.clientWidth + 1) {
                table.style.minWidth = Math.ceil(table.scrollWidth) + 'px';
            }
            record.body.scrollTop = top;
        }
        const gutter = Math.max(0, record.body.offsetWidth - record.body.clientWidth);
        const next = gutter ? gutter + 'px' : '';
        if (record.head.style.paddingInlineEnd !== next) record.head.style.paddingInlineEnd = next;
    }

    function detach(table) {
        const record = managed.get(table);
        if (!record) return;
        record.resize?.disconnect();
        record.mutations?.disconnect();
        managed.delete(table);
    }

    function attach(table) {
        if (managed.has(table) || !table.parentElement) return;
        // These workspaces have a separate load-more/footer element. They
        // must be moved outside the scroll surface before migration.
        if (table.parentElement.children.length !== 1) return;
        const head = table.tHead, body = table.tBodies[0];
        // Do not rewrite multilevel headings or tables outside a scroll workspace.
        if (!head || head.rows.length !== 1 || !body || table.tBodies.length !== 1) return;
        const header = head.rows[0];
        if (!header.cells.length || [...header.cells].some(cell => cell.colSpan !== 1)) return;
        const host = table.parentElement;
        const nativeMinWidth = table.style.minWidth;
        const hasColgroup = table.querySelector(':scope > colgroup')?.children.length === header.cells.length;
        const alreadyShared = table.classList.contains('ui-table--scroll-rows');
        if (!alreadyShared) {
            const columns = columnTemplate(table);
            if (!columns) return; // hidden initial tab: retry after it is shown
            table.style.setProperty('--ui-scroll-table-columns', columns);
            table.classList.add('ui-table--scroll-rows');
        }
        host.classList.add('ui-table-scroll-host');
        // The shared host rule also wins over legacy page-ID overflow rules.
        host.style.overflowY = 'hidden';
        host.style.overflowX = 'auto';
        if (table.scrollWidth > table.clientWidth + 1) {
            table.style.minWidth = Math.ceil(table.scrollWidth) + 'px';
        }
        const record = {
            host, head, body, nativeMinWidth, measured: !alreadyShared && !hasColgroup,
            queued: false, lastWidth: host.clientWidth
        };
        managed.set(table, record);
        const queue = (recalculate = false) => {
            if (record.queued) {
                record.recalculate ||= recalculate;
                return;
            }
            record.queued = true;
            record.recalculate = recalculate;
            requestAnimationFrame(() => {
                record.queued = false;
                const resize = record.recalculate;
                record.recalculate = false;
                refresh(table, resize);
            });
        };
        record.resize = new ResizeObserver(() => {
            const width = host.clientWidth;
            const changed = width !== record.lastWidth;
            record.lastWidth = width;
            queue(record.measured && changed);
        });
        record.resize.observe(host);
        record.mutations = new MutationObserver(() => queue(false));
        record.mutations.observe(body, {childList: true});
        queue(false);
    }

    function attachRoleTable(surface) {
        if (managed.has(surface)) return;
        const head = surface.querySelector(':scope > .ui-table-fixed-head');
        const body = surface.querySelector(':scope > .ui-table-scroll-body');
        if (!head || !body) return;
        const record = {head, body, host: surface, measured: false, queued: false};
        managed.set(surface, record);
        const align = () => requestAnimationFrame(() => refresh(surface, false));
        record.resize = new ResizeObserver(align);
        record.resize.observe(body);
        record.mutations = new MutationObserver(align);
        record.mutations.observe(body, {childList: true});
        align();
    }

    function mountSurface(node) {
        if (node.tagName === 'TABLE') attach(node);
        else attachRoleTable(node);
    }

    function findTables(root) {
        if (root.nodeType !== Node.ELEMENT_NODE) return;
        if (root.matches?.(selector)) mountSurface(root);
        root.querySelectorAll?.(selector).forEach(mountSurface);
    }

    function init() {
        findTables(document.body);
        const observer = new MutationObserver(mutations => {
            for (const mutation of mutations) {
                if (mutation.type === 'attributes') {
                    // Tabs and workspaces can become visible long after initial
                    // paint. Retry native column measurement on reveal.
                    const target = mutation.target;
                    if (!target.matches?.('table.ui-table--scroll-rows')) findTables(target);
                    continue;
                }
                for (const node of mutation.removedNodes) {
                    if (node.nodeType !== Node.ELEMENT_NODE) continue;
                    if (node.matches?.(selector)) detach(node);
                    node.querySelectorAll?.(selector).forEach(detach);
                }
                for (const node of mutation.addedNodes) findTables(node);
            }
        });
        observer.observe(document.body, {
            subtree: true, childList: true, attributes: true,
            attributeFilter: ['hidden', 'aria-hidden', 'class', 'style']
        });
        window.addEventListener('pagehide', () => observer.disconnect(), {once: true});
    }
    window.GmsFixedHeaderTables = {mount: findTables};
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, {once: true});
    else init();
})();
