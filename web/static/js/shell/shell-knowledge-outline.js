// Knowledge reader outline, source-bookmark matching and navigation.
function kbHeadingSlug(text) {
    return text.trim().normalize('NFC').toLowerCase()
        .replace(/[^\p{L}\p{N}\p{M}\s_-]/gu, '').replace(/\s+/g, '-');
}

function kbNumberHeadings(headings, documentTitle) {
    // Presentation-only numbers: never rewrite imported text or citation paths.
    const normalize = value => String(value || '').normalize('NFKC').replace(/\s+/g, '');
    const title = normalize(documentTitle).replace(/\.(?:md|markdown|docx|pdf)$/i, '');
    let sections = headings;
    const hasDocumentTitle = title && headings[0]?.tagName === 'H1'
        && normalize(headings[0].textContent) === title;
    if (hasDocumentTitle) sections = headings.slice(1);
    const appendix = sections.findIndex(node => /^(?:附录|Appendix\b)/i.test(node.textContent.trim()));
    if (appendix >= 0) sections = sections.slice(0, appendix);
    const explicit = /^(?:\d+(?:[.．]\d+)*(?:\s|[.．、)）])|第[一二三四五六七八九十百零〇\d]+[章节篇部分]|[（(][一二三四五六七八九十\d]+[)）]|[一二三四五六七八九十]+[、.．])/;
    if (sections.length < 2 || sections.some(node => explicit.test(node.textContent.trim()))) return;
    const root = {level: 0, count: 0, path: ''};
    const stack = [root];
    // A guide with a separate title and H1 chapter labels numbers sections
    // within each chapter (e.g. 3.1), not the chapter label itself.
    const chapterGroups = hasDocumentTitle && sections.some(node => node.tagName === 'H1');
    for (const node of sections) {
        const level = Number(node.tagName[1]);
        if (chapterGroups && level === 1) {
            stack.length = 1;
            root.count = 0;
            continue;
        }
        while (stack.at(-1).level >= level) stack.pop();
        const parent = stack.at(-1);
        const path = parent.path ? parent.path + '.' + ++parent.count : String(++parent.count);
        node.dataset.kbSectionNumber = path;
        stack.push({level, count: 0, path});
    }
}

function kbPdfBookmarkHeadings(preview, bookmarks) {
    if (!Array.isArray(bookmarks) || !bookmarks.length) return null;
    const normalize = text => String(text || '').normalize('NFKC')
        .replace(/^\s*\d+(?:[.．]\d+)*(?:[.．、]\s*|\s+)/u, '')
        .replace(/[\s\p{P}]+/gu, '').toLowerCase();
    const byPage = new Map();
    const markers = new Map();
    let page = 0;
    for (const node of preview.querySelectorAll('h1,h2,h3,h4,h5,h6,p')) {
        if (node.classList.contains('kb-pdf-page-marker')) {
            page = Number(node.textContent.match(/\d+/)?.[0] || 0);
            markers.set(page, node);
            continue;
        }
        if (!byPage.has(page)) byPage.set(page, []);
        byPage.get(page).push(node);
    }
    const entries = [];
    const used = new Set();
    for (const mark of bookmarks) {
        const key = normalize(mark.title);
        if (!key) continue;
        const candidates = (byPage.get(mark.page) || []).filter(node =>
            !used.has(node) && normalize(node.textContent) === key);
        const headingMatches = candidates.filter(node => /^H[1-6]$/.test(node.tagName));
        const matches = headingMatches.length ? headingMatches : candidates;
        const exact = matches.length === 1;
        const node = exact ? matches[0] : markers.get(mark.page);
        if (exact) used.add(node);
        // Do not fabricate a heading location. Unmatched author entries
        // can still navigate to their real physical page, if retained.
        entries.push({node, exact, page: mark.page, title: mark.title,
            level: Math.min(32, Math.max(1, Number(mark.level) || 1))});
    }
    if (!entries.length) return null;
    const levels = new Map(entries.filter(entry => entry.exact)
        .map(entry => [entry.node, entry.level]));
    const headings = Array.from(preview.querySelectorAll('h1,h2,h3,h4,h5,h6,p'))
        .filter(node => levels.has(node));
    return {headings, levels, entries};
}

function kbRenderOutline(preview, readonly, documentTitle, bookmarks) {
    const outline = document.getElementById('kb-doc-outline');
    const allHeadings = readonly ? Array.from(preview.querySelectorAll('h1,h2,h3,h4,h5,h6'))
        .filter(node => !node.classList.contains('kb-pdf-page-marker')) : [];
    const author = readonly ? kbPdfBookmarkHeadings(preview, bookmarks) : null;
    const headings = author ? author.headings : allHeadings;
    const levelOf = node => author ? author.levels.get(node) : Number(node.tagName[1]);
    // Use the shared selectedcontent layout for long chapter names. Keep the
    // native select and full option text, including on browsers without base-select.
    const placeholder = new Option('文档大纲', '');
    if (CSS.supports('appearance', 'base-select') && CSS.supports('selector(::picker(select))')) {
        const trigger = document.createElement('button');
        trigger.type = 'button';
        trigger.append(document.createElement('selectedcontent'));
        outline.replaceChildren(trigger, placeholder);
    } else {
        outline.replaceChildren(placeholder);
    }
    const entries = author ? author.entries : headings.map(node => ({
        node, exact: true, level: levelOf(node), title: node.textContent.trim().replace(/\s+/g, ' ')
    }));
    outline.hidden = !entries.length;
    if (!author) kbNumberHeadings(headings, documentTitle);
    const base = entries.reduce((level, entry) => Math.min(level, entry.level), 32);
    const explicit = new Map();
    for (const node of preview.querySelectorAll('[data-markdown-anchor-target]')) {
        const key = node.dataset.markdownAnchorTarget.normalize('NFC').toLowerCase();
        if (key) explicit.set(key, explicit.has(key) ? null : node);
    }
    const options = document.createDocumentFragment();
    entries.forEach((entry, index) => {
        const indent = '　'.repeat(Math.max(0, entry.level - base));
        const title = author && entry.exact ? entry.node.textContent.trim().replace(/\s+/g, ' ') : entry.title;
        const number = author ? '' : entry.node.dataset.kbSectionNumber;
        const suffix = author && !entry.exact ? '（第 ' + entry.page + ' 页）' : '';
        const option = new Option(indent + (number ? number + '  ' : '') + title + suffix, String(index));
        option.disabled = !entry.node;
        options.append(option);
    });
    outline.append(options);
    // Explicit Markdown anchors must still work for local subsections
    // that the PDF author did not include in the bookmark tree.
    const localAnchors = new Map();
    const localCounts = new Map();
    for (const node of allHeadings) {
        const slug = kbHeadingSlug(node.textContent);
        if (!slug) continue;
        let occurrence = localCounts.get(slug) || 0;
        let key = occurrence ? slug + '-' + occurrence : slug;
        while (localAnchors.has(key)) key = slug + '-' + ++occurrence;
        localCounts.set(slug, occurrence + 1);
        localAnchors.set(key, node);
    }
    function navigate(index) {
        const target = entries[index]?.node;
        if (!target || !preview.contains(target)) return;
        kbScrollPreviewHeading(preview, target);
        outline.value = String(index);
    }
    outline.onchange = () => {
        if (outline.value !== '') navigate(Number(outline.value));
    };
    preview.onclick = event => {
        const link = event.target.closest?.('a[data-markdown-anchor]');
        if (!link || !preview.contains(link)) return;
        event.preventDefault();
        let anchor;
        try { anchor = decodeURIComponent(link.dataset.markdownAnchor).normalize('NFC').toLowerCase(); }
        catch (_) { return; }
        if (explicit.has(anchor)) {
            const target = explicit.get(anchor);
            if (target && preview.contains(target)) kbScrollPreviewHeading(preview, target);
            else showToast('文档锚点重复，无法准确定位。', 'warning');
        } else if (localAnchors.has(anchor)) {
            const target = localAnchors.get(anchor);
            const index = entries.findIndex(entry => entry.exact && entry.node === target);
            if (index >= 0) navigate(index);
            else kbScrollPreviewHeading(preview, target);
        } else showToast('当前文档中未找到该章节。', 'warning');
    };
    // Read at most log2(N) heading rectangles per frame, even for long documents.
    let frame = 0;
    if (preview._kbOutlineFrame) cancelAnimationFrame(preview._kbOutlineFrame);
    preview._kbOutlineFrame = 0;
    preview.onscroll = () => {
        if (!headings.length || frame) return;
        frame = requestAnimationFrame(() => {
            frame = 0;
            preview._kbOutlineFrame = 0;
            if (preview.hidden || !preview.contains(headings[0])) return;
            const top = preview.getBoundingClientRect().top
                + (parseFloat(getComputedStyle(preview).paddingTop) || 0) + 2;
            let low = 0, high = headings.length;
            while (low < high) {
                const middle = (low + high) >>> 1;
                if (headings[middle].getBoundingClientRect().top <= top) low = middle + 1;
                else high = middle;
            }
            const active = low ? headings[low - 1] : null;
            const index = active ? entries.findIndex(entry => entry.exact && entry.node === active) : -1;
            const value = index >= 0 ? String(index) : '';
            if (outline.value !== value) outline.value = value;
        });
        preview._kbOutlineFrame = frame;
    };
}

function kbScrollPreviewHeading(preview, heading) {
    const inset = parseFloat(getComputedStyle(preview).paddingTop) || 0;
    preview.scrollTop += heading.getBoundingClientRect().top - preview.getBoundingClientRect().top - inset;
}
