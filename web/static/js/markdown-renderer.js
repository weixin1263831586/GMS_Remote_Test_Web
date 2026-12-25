/* Shared Markdown parser + untrusted-content boundary for Shell/embedded pages. */
(() => {
    'use strict';
    const profiles = Object.freeze({
        agent: 'gms-markdown agent-answer', document: 'gms-markdown kb-document',
        weekly: 'gms-markdown weekly-markdown', redmine: 'gms-markdown redmine-markdown'
    });
    const tags = ['p','br','hr','h1','h2','h3','h4','h5','h6','strong','em','s','del','b','i',
        'blockquote','ul','ol','li','pre','code','span','div','table','thead','tbody','tr','th','td','a','mark'];
    const engines = new Map();
    let reportedMissing = false;

    function safeHref(value, {allowLocal = false} = {}) {
        const text = String(value || '').trim();
        if (!text || /[\x00-\x20\x7f\\]/.test(text)) return '';
        if (allowLocal && /^\/(?!\/)/.test(text)) {
            try {
                const url = new URL(text, location.origin);
                return url.origin === location.origin ? url.href : '';
            } catch (_) { return ''; }
        }
        if (/^mailto:/i.test(text)) {
            return /^mailto:[^?#]+$/i.test(text) && !/%(?:0[0-9a-f]|1[0-9a-f]|7f)/i.test(text) ? text : '';
        }
        if (!/^https?:\/\//i.test(text)) return '';
        try {
            const url = new URL(text);
            return !url.username && !url.password ? url.href : '';
        } catch (_) { return ''; }
    }

    function preserveTableCitations(state) {
        // GFM truncates excess columns; assistant citations after the closing pipe belong to the last parsed cell, not a new column.
        if (!state.tokens.some(token => token.type === 'table_open')) return;
        const lines = state.src.split('\n');
        let rowLine = -1;
        let nextLine = -1;
        let lastCell = null;
        for (const token of state.tokens) {
            if (token.type === 'table_open') nextLine = token.map?.[0] ?? -1;
            else if (token.type === 'tbody_open' && nextLine >= 0) nextLine++;
            else if (token.type === 'tr_open') {
                rowLine = token.map?.[0] ?? nextLine;
                if (nextLine >= 0) nextLine++;
                lastCell = null;
            } else if (token.type === 'inline' && rowLine >= 0) lastCell = token;
            else if (token.type === 'tr_close') {
                const suffix = lines[rowLine]?.match(/(?<!\\)\|((?:\s*\[\d+\])+\s*)$/)?.[1]?.trim();
                if (suffix && lastCell && !lastCell.content.trim().endsWith(suffix)) {
                    const text = new state.Token('text', '', 0);
                    text.content = ' ' + suffix;
                    lastCell.children.push(text);
                }
                rowLine = -1;
            } else if (token.type === 'table_close') nextLine = -1;
        }
    }

    function documentReference(value) {
        const text = String(value || '').trim();
        return text && !/[\x00-\x20\x7f\\]/.test(text)
            && !/^(?:[a-z][a-z0-9+.-]*:|\/\/)/i.test(text) ? text : '';
    }

    // Extend markdown-it tokens, not raw Markdown or a second parser.
    function codeFenceTitle(info) {
        const meta = String(info || '').trim().replace(/^\S+\s*/, '');
        const match = /(?:^|\s)title\s*=\s*(?:"([^"\r\n]*)"|'([^'\r\n]*)'|([^\s]+))/.exec(meta);
        return (match?.[1] ?? match?.[2] ?? match?.[3] ?? '').trim().slice(0, 160);
    }

    function inlineHighlight(state, silent) {
        const start = state.pos;
        if (state.src.slice(start, start + 2) !== '==' || state.src[start + 2] === '=') return false;
        const end = state.src.indexOf('==', start + 2);
        if (end < 0 || end + 2 > state.posMax || end - start > 4096) return false;
        const content = state.src.slice(start + 2, end);
        if (!content.trim() || /[\r\n]/.test(content) || content.endsWith('\\') || state.src[end + 2] === '=') return false;
        if (!silent) {
            state.push('mark_open', 'mark', 1);
            state.push('text', '', 0).content = content;
            state.push('mark_close', 'mark', -1);
        }
        state.pos = end + 2;
        return true;
    }

    function inlineAnchor(state, silent) {
        if (state.src[state.pos] !== '<') return false;
        const source = state.src.slice(state.pos, Math.min(state.posMax, state.pos + 512));
        const linebreak = /^<br\s*\/?>/i.exec(source);
        if (linebreak) {
            if (!silent) state.push('hardbreak', 'br', 0);
            state.pos += linebreak[0].length;
            return true;
        }
        const match = /^<a\s+(?:name|id)\s*=\s*(?:"([\p{L}\p{N}_.:-]{1,128})"|'([\p{L}\p{N}_.:-]{1,128})')\s*>\s*<\/a>/iu
            .exec(source);
        if (!match) return false;
        if (!silent) state.push('gms_anchor', 'span', 0).content = match[1] || match[2];
        state.pos += match[0].length;
        return true;
    }

    function headingAnchors(state) {
        for (let i = 0; i + 1 < state.tokens.length; i++) {
            const token = state.tokens[i];
            const inline = state.tokens[i + 1];
            if (token.type !== 'heading_open' || inline.type !== 'inline') continue;
            const match = /\s+\{#([\p{L}\p{N}_.:-]{1,128})\}\s*$/u.exec(inline.content);
            if (!match) continue;
            token.attrSet('title', match[1]);
            token.attrJoin('class', 'markdown-heading-anchor');
            inline.content = inline.content.slice(0, match.index);
        }
    }

    function installExtensions(md) {
        const fence = md.renderer.rules.fence;
        md.renderer.rules.fence = (tokens, index, options, env, renderer) => {
            const token = tokens[index];
            const title = codeFenceTitle(token.info);
            if (title) token.attrSet('title', title);
            return fence(tokens, index, options, env, renderer);
        };
        md.inline.ruler.before('text', 'gms_highlight', inlineHighlight);
        md.inline.ruler.before('text', 'gms_anchor', inlineAnchor);
        md.renderer.rules.gms_anchor = (tokens, index) =>
            '<span class="markdown-explicit-anchor" title="' + md.utils.escapeHtml(tokens[index].content) + '"></span>';
        md.core.ruler.before('inline', 'gms_heading_anchors', headingAnchors);
    }

    function getEngine(profile = 'agent') {
        const mode = profile === 'document' ? 'document' : 'default';
        if (engines.has(mode)) return engines.get(mode);
        if (typeof window.markdownit !== 'function' || !window.DOMPurify?.isSupported || !window.hljs) return null;
        const md = window.markdownit({
            html: false, linkify: true, breaks: true, typographer: false, maxNesting: 32,
            highlight(code, language) {
                const lang = String(language || '').trim().toLowerCase();
                if (code.length > 20000 || !/^[a-z0-9_+-]{1,32}$/.test(lang) ||
                    !window.hljs.getLanguage(lang)) return '';
                try { return window.hljs.highlight(code, {language: lang, ignoreIllegals: true}).value; }
                catch (_) { return ''; }
            }
        });
        installExtensions(md);
        const validate = md.validateLink.bind(md);
        md.validateLink = url => validate(url) && Boolean(safeHref(url, {allowLocal: true})
            || (mode === 'document' && documentReference(url)));
        // Image URLs are inert until the document reader resolves an authorized attachment.
        md.renderer.rules.image = (tokens, index) => {
            const token = tokens[index];
            const label = md.utils.escapeHtml(token.content || '图片');
            if (mode === 'document') {
                return '<a class="markdown-image-reference" href="'
                    + md.utils.escapeHtml(token.attrGet('src') || '') + '">[图片：' + label + ']</a>';
            }
            return '<span class="markdown-image-placeholder">[图片：' + label + ']</span>';
        };
        md.core.ruler.after('inline', 'gms_table_citations', preserveTableCitations);
        engines.set(mode, md);
        return md;
    }

    function fragment(content, profile = 'agent', options = {}) {
        const raw = String(content ?? '');
        const md = getEngine(profile);
        if (!md) {
            if (!reportedMissing) {
                console.error('[Markdown] Local dependencies unavailable; using escaped text.');
                reportedMissing = true;
            }
            const fallback = document.createDocumentFragment();
            const pre = document.createElement('pre');
            pre.textContent = raw;
            fallback.append(pre);
            return fallback;
        }
        const result = window.DOMPurify.sanitize(md.render(raw), {
            RETURN_DOM_FRAGMENT: true, ALLOWED_TAGS: tags,
            ALLOWED_ATTR: ['class', 'href', 'title', 'start'],
            ALLOW_DATA_ATTR: false, ALLOW_ARIA_ATTR: false,
            FORBID_ATTR: ['style', 'id', 'name'], SANITIZE_DOM: true, SANITIZE_NAMED_PROPS: true
        });
        // Only application-generated nodes/attributes are added after sanitation.
        for (const node of result.querySelectorAll('.markdown-explicit-anchor,.markdown-heading-anchor')) {
            node.dataset.markdownAnchorTarget = node.getAttribute('title') || '';
            node.removeAttribute('title');
        }
        for (const link of result.querySelectorAll('a')) {
            const original = link.getAttribute('href') || '';
            const isImage = link.classList.contains('markdown-image-reference');
            if (profile === 'document' && !isImage && original.startsWith('#')) {
                link.setAttribute('href', original);
                link.dataset.markdownAnchor = original.slice(1);
                continue;
            }
            const resource = profile === 'document' && documentReference(original)
                ? options.resolveResource?.(original) : null;
            if (resource && isImage && resource.image) {
                const image = document.createElement('img');
                image.className = 'markdown-document-image';
                image.alt = link.textContent;
                image.loading = 'lazy';
                image.decoding = 'async';
                image.src = resource.image;
                link.replaceWith(image);
                continue;
            }
            const href = resource?.href || safeHref(original, {allowLocal: profile === 'redmine'});
            if (!href) {
                if (profile !== 'document') { link.replaceWith(...link.childNodes); continue; }
                const placeholder = document.createElement('span');
                placeholder.className = isImage ? 'markdown-image-placeholder' : 'markdown-unresolved-link';
                placeholder.textContent = link.textContent;
                if (profile === 'document') placeholder.title = '未找到可用的文档资源';
                link.replaceWith(placeholder);
                continue;
            }
            link.href = href;
            if (!href.toLowerCase().startsWith('mailto:')) {
                link.target = '_blank';
                link.rel = 'noopener noreferrer';
            }
        }
        for (const heading of result.querySelectorAll('h1,h2,h3,h4,h5,h6')) {
            const level = Number(heading.tagName.slice(1));
            const target = profile === 'agent' ? Math.min(level + 2, 6)
                : profile === 'redmine' && level === 1 ? 3 : level;
            let node = heading;
            if (target !== level) {
                node = document.createElement('h' + target);
                node.append(...heading.childNodes);
                heading.replaceWith(node);
            }
            if (profile === 'redmine') node.classList.add('md-h');
        }
        for (const table of result.querySelectorAll('table')) {
            table.classList.add(profile === 'redmine' ? 'md-table' : 'list-table');
            const wrapper = document.createElement('div');
            wrapper.className = 'markdown-table-wrap' + (profile === 'agent' || profile === 'document' ? ' agent-answer-table' : '');
            table.replaceWith(wrapper);
            wrapper.append(table);
        }
        for (const pre of result.querySelectorAll('pre')) {
            const code = pre.querySelector('code');
            if (!code) continue;
            if (code.querySelector('[class^="hljs-"],[class*=" hljs-"]')) code.classList.add('hljs');
            const wrapper = document.createElement('div');
            wrapper.className = 'markdown-code';
            const toolbar = document.createElement('div');
            toolbar.className = 'markdown-code-toolbar';
            const language = Array.from(code.classList).find(name => name.startsWith('language-'))?.slice(9) || 'text';
            const title = code.getAttribute('title') || '';
            code.removeAttribute('title');
            const fold = document.createElement('button');
            fold.type = 'button';
            fold.className = 'markdown-code-fold btn-xs';
            fold.dataset.markdownFold = '';
            fold.setAttribute('aria-expanded', 'true');
            fold.setAttribute('aria-label', '折叠代码');
            const label = document.createElement('span');
            label.className = 'markdown-code-title';
            label.textContent = title || language;
            label.title = title || language;
            const lang = document.createElement('span');
            lang.className = 'markdown-code-language';
            lang.textContent = language;
            lang.hidden = !title;
            const count = code.textContent.replace(/\n$/, '').split('\n').length;
            if (count <= 3000 && code.textContent.length <= 200000) {
                const gutter = document.createElement('span');
                gutter.className = 'markdown-code-gutter';
                gutter.setAttribute('aria-hidden', 'true');
                gutter.textContent = Array.from({length: count}, (_, i) => i + 1).join('\n');
                pre.prepend(gutter);
                pre.classList.add('markdown-code-numbered');
            }
            const copy = document.createElement('button');
            copy.type = 'button';
            copy.className = 'btn-xs';
            copy.dataset.busySize = 'short';
            copy.dataset.markdownCopy = '';
            copy.textContent = '复制';
            copy.setAttribute('aria-label', '复制代码');
            toolbar.append(fold, label, lang, copy);
            pre.replaceWith(wrapper);
            wrapper.append(toolbar, pre);
        }
        if (profile === 'redmine') {
            for (const p of result.querySelectorAll('p')) p.classList.add('md-p');
            for (const quote of result.querySelectorAll('blockquote')) quote.classList.add('md-blockquote');
            for (const rule of result.querySelectorAll('hr')) rule.classList.add('md-hr');
            for (const list of result.querySelectorAll('ul,ol')) list.classList.add(list.tagName === 'UL' ? 'md-ul' : 'md-ol');
        }
        return result;
    }

    function serialize(node) {
        const box = document.createElement('div');
        box.append(node);
        return box.innerHTML;
    }

    function createRoot(content, profile = 'agent', options = {}) {
        const root = document.createElement('div');
        root.className = profiles[profile] || profiles.agent;
        root.append(fragment(content, profile, options));
        return root;
    }

    function render(content, profile = 'agent') {
        return serialize(createRoot(content, profile));
    }

    function mount(container, content, profile = 'agent', options = {}) {
        container.replaceChildren(createRoot(content, profile, options));
    }

    window.GmsResources.listen(document, 'click', async event => {
        const fold = event.target.closest?.('button[data-markdown-fold]');
        if (fold && fold.closest('.markdown-code-toolbar')) {
            const block = fold.closest('.markdown-code');
            const pre = block?.querySelector('pre');
            if (!pre) return;
            pre.hidden = !pre.hidden;
            block.classList.toggle('is-collapsed', pre.hidden);
            fold.setAttribute('aria-expanded', String(!pre.hidden));
            fold.setAttribute('aria-label', pre.hidden ? '展开代码' : '折叠代码');
            return;
        }
        const button = event.target.closest?.('button[data-markdown-copy]');
        if (!button || !button.closest('.markdown-code-toolbar')) return;
        const code = button.closest('.markdown-code')?.querySelector('pre code');
        if (!code) return;
        try {
            await copyTextToClipboard(code.textContent);
            button.textContent = '已复制';
        } catch (_) { button.textContent = '复制失败'; }
        window.GmsResources.timeout(() => { if (button.isConnected) button.textContent = '复制'; }, 1500);
    });

    window.GmsMarkdown = Object.freeze({render, mount, fragment, serialize, safeHref, available: () => Boolean(getEngine())});
})();
