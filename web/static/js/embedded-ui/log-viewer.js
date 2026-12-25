/* Shared virtualized ring-buffer log viewer.
 * Provides O(visible_rows) DOM rendering, bounded scrollback eviction,
 * incremental chunk normalization, structured entry support, scope filtering,
 * and line severity classification for build logs, test logs, and burn logs. */
(() => {
    const DEFAULT_MAX_LINES = 8000;
    const DEFAULT_COMPACT_SLACK = 512;
    const DEFAULT_OVERSCAN = 20;
    const DEFAULT_ROW_HEIGHT = 19;

    function normalizeChunk(text) {
        if (!text || !text.includes('\r')) return text;
        return text.replace(/\r\n/g, '\n').split('\n').map(line => {
            if (!line.includes('\r')) return line;
            const parts = line.split('\r');
            for (let i = parts.length - 1; i >= 0; i -= 1) {
                if (parts[i]) return parts[i];
            }
            return '';
        }).join('\n');
    }

    function classifyLine(line) {
        if (!line) return 'normal';
        if (/^[=\-]{10,}$/.test(line.trim())) return 'divider';
        if (/^(?:[A-Za-z0-9._-]+@[A-Za-z0-9._-]+:[^$#]*[$#]\s|\+\s|\[build\]\s)/.test(line)) return 'command';
        if (/(?:\berror:|\bFAILED\b|\bFATAL\b|Traceback \(most recent|AssertionError|Segmentation fault|exit code [1-9])/i.test(line)) return 'error';
        if (/(?:\bwarning:|\bWARN(?:ING)?:|\bdeprecated\b)/i.test(line)) return 'warning';
        if (/(?:build completed successfully|#### build completed|\bSUCCESS\b|\bPASSED\b)/i.test(line)) return 'success';
        return 'normal';
    }

    function create(options = {}) {
        const getMaxLines = typeof options.getMaxLines === 'function'
            ? () => {
                const n = Number(options.getMaxLines());
                return Number.isFinite(n) && n > 0 ? Math.floor(n) : DEFAULT_MAX_LINES;
            }
            : () => (Number.isFinite(options.maxLines) && options.maxLines > 0
                ? Math.floor(options.maxLines) : DEFAULT_MAX_LINES);
        const compactSlack = Number.isFinite(options.compactSlack) && options.compactSlack >= 0
            ? Math.floor(options.compactSlack) : DEFAULT_COMPACT_SLACK;
        const overscan = Number.isFinite(options.overscan) && options.overscan >= 0
            ? Math.floor(options.overscan) : DEFAULT_OVERSCAN;
        const lineClassPrefix = String(options.lineClassPrefix || 'build-log-line');
        const kindClassPrefix = options.kindClassPrefix !== undefined
            ? String(options.kindClassPrefix)
            : `${lineClassPrefix}--`;
        const classifier = typeof options.classify === 'function' ? options.classify : classifyLine;
        const renderLine = typeof options.renderLine === 'function' ? options.renderLine : null;
        const showEvictionNotice = options.showEvictionNotice !== false;
        const formatEvictionNotice = typeof options.formatEvictionNotice === 'function'
            ? options.formatEvictionNotice
            : (count) => `已自动省略最早的 ${count} 条日志以保持流畅（可在系统设置调大实时日志上限，或点击「保存日志」导出完整日志）`;

        // Each entry is either a plain string or { text, kind?, meta? }.
        let entries = [];
        let partialLine = '';
        let version = 0;
        let evictedLines = 0;
        let cachedLines = null;
        let cachedVersion = -1;
        let cachedQuery = null;
        let cachedFilter = null;

        let banner = null;
        let spacer = null;
        let slice = null;
        let rowHeight = DEFAULT_ROW_HEIGHT;
        let renderedStart = -1;
        let renderedEnd = -1;
        let renderedTotal = -1;
        let renderedEvicted = -1;
        let rafId = 0;
        let lastQuery = '';
        let lastFilter = null;
        let hasPlaceholder = false;

        function entryText(item) {
            return typeof item === 'string' ? item : String(item?.text ?? '');
        }

        function entryKind(item, text) {
            if (item && typeof item === 'object' && item.kind) return item.kind;
            return classifier(text);
        }

        function trimRing() {
            const limit = getMaxLines();
            if (entries.length > limit + compactSlack) {
                const dropCount = entries.length - limit;
                entries.splice(0, dropCount);
                evictedLines += dropCount;
                cachedLines = null;
                cachedVersion = -1;
            }
        }

        function resetDom() {
            banner = null;
            spacer = null;
            slice = null;
            renderedStart = -1;
            renderedEnd = -1;
            renderedTotal = -1;
            renderedEvicted = -1;
        }

        function reset() {
            if (rafId) {
                cancelAnimationFrame(rafId);
                rafId = 0;
            }
            entries = [];
            partialLine = '';
            version = 0;
            evictedLines = 0;
            cachedLines = null;
            cachedVersion = -1;
            cachedQuery = null;
            cachedFilter = null;
            hasPlaceholder = false;
            resetDom();
        }

        function appendChunk(rawChunk, {flush = false} = {}) {
            if (rawChunk) {
                const normalized = normalizeChunk(rawChunk);
                const parts = (partialLine + normalized).split('\n');
                partialLine = parts.pop() ?? '';
                for (let i = 0; i < parts.length; i += 1) {
                    entries.push(parts[i]);
                }
                version += 1;
            }
            if (flush && partialLine) {
                entries.push(partialLine);
                partialLine = '';
                version += 1;
            }
            trimRing();
        }

        function appendEntries(items) {
            if (!Array.isArray(items) || !items.length) return;
            for (let i = 0; i < items.length; i += 1) {
                const item = items[i];
                if (typeof item === 'string') {
                    // 虚拟滚动按单行固定行高定位，多行条目必须拆行，否则跨行文本会纵向重叠。
                    const lines = normalizeChunk(item).split('\n');
                    for (let j = 0; j < lines.length; j += 1) {
                        entries.push(lines[j]);
                    }
                } else if (item && typeof item === 'object') {
                    const kind = item.kind || '';
                    const meta = item.meta || null;
                    const lines = normalizeChunk(String(item.text ?? '')).split('\n');
                    for (let j = 0; j < lines.length; j += 1) {
                        entries.push({
                            text: lines[j],
                            kind,
                            meta,
                        });
                    }
                }
            }
            version += 1;
            trimRing();
        }

        function clearWhere(predicate) {
            if (typeof predicate !== 'function') {
                reset();
                return;
            }
            const next = [];
            for (let i = 0; i < entries.length; i += 1) {
                if (!predicate(entries[i])) next.push(entries[i]);
            }
            if (next.length !== entries.length) {
                entries = next;
                if (!entries.length) evictedLines = 0;
                version += 1;
                cachedLines = null;
                cachedVersion = -1;
            }
        }

        function getActiveItems(query = '', filter = null) {
            const q = String(query || '').trim().toLowerCase();
            if (!q && typeof filter !== 'function') {
                return partialLine ? entries.concat([partialLine]) : entries;
            }
            if (cachedLines
                && cachedVersion === version
                && cachedQuery === q
                && cachedFilter === filter) {
                return cachedLines;
            }
            const matched = [];
            const useFilter = typeof filter === 'function';
            for (let i = 0; i < entries.length; i += 1) {
                const item = entries[i];
                if (useFilter && !filter(item)) continue;
                if (q && !entryText(item).toLowerCase().includes(q)) continue;
                matched.push(item);
            }
            if (partialLine) {
                if ((!useFilter || filter(partialLine)) && (!q || partialLine.toLowerCase().includes(q))) {
                    matched.push(partialLine);
                }
            }
            cachedLines = matched;
            cachedVersion = version;
            cachedQuery = q;
            cachedFilter = filter;
            return matched;
        }

        function measureRowHeight(el) {
            if (!el) return DEFAULT_ROW_HEIGHT;
            const style = window.getComputedStyle(el);
            const parsed = parseFloat(style.lineHeight);
            if (Number.isFinite(parsed) && parsed > 10 && parsed < 60) {
                rowHeight = Math.round(parsed);
            } else {
                const fontSize = parseFloat(style.fontSize);
                rowHeight = Number.isFinite(fontSize) && fontSize > 0
                    ? Math.round(fontSize * 1.65)
                    : DEFAULT_ROW_HEIGHT;
            }
            return rowHeight;
        }

        function ensureDom(el) {
            if (spacer && slice && el.contains(spacer)) return;
            banner = document.createElement('div');
            banner.className = 'build-log-eviction-banner';
            banner.hidden = true;
            spacer = document.createElement('div');
            spacer.className = 'build-log-virtual-spacer';
            slice = document.createElement('div');
            slice.className = 'build-log-virtual-slice';
            spacer.appendChild(slice);
            el.replaceChildren(banner, spacer);
            renderedStart = -1;
            renderedEnd = -1;
            renderedTotal = -1;
            renderedEvicted = -1;
        }

        function paint(el, activeItems, {force = false} = {}) {
            ensureDom(el);
            if (force || renderedEvicted !== evictedLines) {
                renderedEvicted = evictedLines;
                if (showEvictionNotice && evictedLines > 0) {
                    banner.textContent = formatEvictionNotice(evictedLines);
                    banner.hidden = false;
                } else {
                    banner.hidden = true;
                }
            }
            const total = activeItems.length;
            const h = measureRowHeight(el);
            if (force || renderedTotal !== total) {
                spacer.style.height = `${Math.ceil(total * h)}px`;
                renderedTotal = total;
            }
            const viewHeight = el.clientHeight || 480;
            const bannerHeight = (banner && !banner.hidden) ? banner.offsetHeight : 0;
            const scrollTop = Math.max(0, el.scrollTop - bannerHeight);
            const start = Math.max(0, Math.floor(scrollTop / h) - overscan);
            const visibleCount = Math.ceil(viewHeight / h) + overscan * 2;
            const end = Math.min(total, start + visibleCount);
            if (!force && start === renderedStart && end === renderedEnd) return;
            renderedStart = start;
            renderedEnd = end;
            slice.style.top = `${start * h}px`;
            const frag = document.createDocumentFragment();
            for (let i = start; i < end; i += 1) {
                const item = activeItems[i];
                const text = entryText(item);
                const kind = entryKind(item, text);
                const span = document.createElement('span');
                span.className = kind ? `${lineClassPrefix} ${kindClassPrefix}${kind}` : lineClassPrefix;
                span.style.height = `${h}px`;
                span.style.lineHeight = `${h}px`;
                if (renderLine) {
                    renderLine(span, text, kind, item);
                } else {
                    span.textContent = text;
                }
                frag.appendChild(span);
            }
            slice.replaceChildren(frag);
        }

        function bindScroll(el, getQuery, getFilter) {
            if (!el || el.dataset.gmsLogScrollBound === '1') return;
            el.dataset.gmsLogScrollBound = '1';
            el.addEventListener('scroll', () => {
                if (hasPlaceholder || el.dataset.loaded !== '1') return;
                if (rafId) return;
                rafId = requestAnimationFrame(() => {
                    rafId = 0;
                    const q = typeof getQuery === 'function' ? getQuery() : lastQuery;
                    const f = typeof getFilter === 'function' ? getFilter() : lastFilter;
                    const active = getActiveItems(q, f);
                    if (active.length) paint(el, active);
                });
            }, {passive: true});
        }

        function render(el, {
            query = '',
            filter = null,
            force = false,
            emptyText = '暂无日志。',
            noMatchText = '没有匹配的日志。',
        } = {}) {
            if (!el) return {count: 0, hasRaw: false};
            lastQuery = query;
            lastFilter = filter;
            const active = getActiveItems(query, filter);
            const hasRaw = entries.length > 0 || Boolean(partialLine);
            hasPlaceholder = !active.length;
            if (active.length) {
                paint(el, active, {force});
            } else {
                resetDom();
                if (emptyText !== null) {
                    el.textContent = hasRaw ? noMatchText : emptyText;
                } else {
                    el.replaceChildren();
                }
            }
            return {count: active.length, hasRaw};
        }

        function scrollToEdge(el, edge, query = lastQuery, filter = lastFilter) {
            if (!el) return;
            const active = getActiveItems(query, filter);
            if (!active.length) return;
            if (edge === 'top') {
                el.scrollTop = 0;
                paint(el, active, {force: true});
            } else if (edge === 'bottom') {
                el.scrollTop = el.scrollHeight;
                paint(el, active, {force: true});
            }
        }

        return {
            appendChunk,
            appendEntries,
            bindScroll,
            clearWhere,
            getActiveLines: getActiveItems,
            getText(query = '', filter = null) {
                const active = getActiveItems(query, filter);
                return active.length ? active.map(entryText).join('\n') : '';
            },
            hasContent() {
                return entries.length > 0 || Boolean(partialLine);
            },
            getCount() {
                return entries.length + (partialLine ? 1 : 0);
            },
            getVersion() {
                return version;
            },
            getEvictedLines() {
                return evictedLines;
            },
            render,
            scrollToEdge,
            reset,
            resetDom,
        };
    }

    window.GmsLogViewer = Object.freeze({
        create,
        classifyLine,
        normalizeChunk,
        DEFAULT_MAX_LINES,
    });
})();
