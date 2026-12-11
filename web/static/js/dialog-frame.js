// Decorative geometry uses actual CSS pixels so cuts and accents always meet.
(function () {
    'use strict';
    // Static decoration fragments for dynamic dialog templates; no business data.
    window.DialogFrameMarkup = Object.freeze({
        perimeter: '<svg class="tech-frame" viewBox="0 0 1000 600" preserveAspectRatio="none" aria-hidden="true" focusable="false"><path d="M16 1H986L999 14V584L984 599H16L1 584V16Z" vector-effect="non-scaling-stroke"/></svg><span class="tech-corner-mark tech-corner-mark--tl" aria-hidden="true"></span><span class="tech-corner-mark tech-corner-mark--br" aria-hidden="true"></span>',
        headerRule: '<svg class="tech-header-rule" viewBox="0 0 1000 16" preserveAspectRatio="none" aria-hidden="true" focusable="false"><path d="M0 15H490L506 1H916" vector-effect="non-scaling-stroke"/></svg>'
    });
    const namespace = 'http://www.w3.org/2000/svg';
    const sizes = new WeakMap();
    function path(svg, className) {
        let element = svg.querySelector('path.' + className);
        if (!element) {
            element = document.createElementNS(namespace, 'path');
            element.setAttribute('class', className);
            element.setAttribute('vector-effect', 'non-scaling-stroke');
            svg.append(element);
        }
        return element;
    }
    function draw(svg) {
        const {width, height} = svg.getBoundingClientRect();
        if (!svg.isConnected || width < 32 || height < 12) return;
        const isHeader = svg.classList.contains('tech-header-rule');
        const header = isHeader ? svg.parentElement : null;
        const left = isHeader ? svg.getBoundingClientRect().left : 0;
        const actionLeft = header ? Math.min(width, ...[...header.querySelectorAll('button,[role="button"],a[href],input,select')]
            .filter(el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden')
            .map(el => el.getBoundingClientRect().left - left)) : width;
        const key = `${width}:${height}:${actionLeft}`;
        if (sizes.get(svg) === key) return;
        sizes.set(svg, key);
        svg.setAttribute('data-frame-ready', 'true');
        svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
        if (svg.classList.contains('tech-frame')) {
            const edge = svg.querySelector('path');
            edge.setAttribute('d', `M16 2H${width - 16}L${width - 2} 16V${height - 16}L${width - 16} ${height - 2}H16L2 ${height - 16}V16Z`);
            path(svg, 'tech-frame-accent').setAttribute('d',
                `M2 28V16L16 2H28M${width - 28} ${height - 2}H${width - 16}L${width - 2} ${height - 16}V${height - 28}`);

        } else {
            // Reserve space for actual action controls. On tight headers use a straight rail.
            const limit = Math.max(0, Math.min(width - 8, actionLeft - 12));
            const baseline = 15;
            const decorated = limit >= 100 && width >= 150;
            const end = decorated ? Math.min(width - 104, limit - 42) : limit;
            const step = decorated ? Math.min(Math.round(width * .49), end - 16) : end;
            svg.querySelector('path').setAttribute('d', decorated
                ? `M0 ${baseline}H${step}L${step + 14} 1H${end}`
                : `M0 ${baseline}H${end}`);
            // The active underline is exactly coincident with the first segment
            // of the path, not a separate CSS border with a different Y origin.
            path(svg, 'tech-rule-highlight').setAttribute('d',
                `M${Math.min(18, step / 2)} ${baseline}H${Math.min(102, step)}`);
            path(svg, 'tech-rule-ticks').setAttribute('d',
                decorated ? [0, 8, 16, 24].map(offset => `M${end + 10 + offset} 10l7 -7`).join('') : '');
        }
    }
    const resize = new ResizeObserver(entries => entries.forEach(entry => draw(entry.target)));
    window.GmsResources.observe(resize);
    function frames(root) {
        if (!(root instanceof Element || root instanceof Document)) return [];
        const found = [...root.querySelectorAll('.tech-frame,.tech-header-rule')];
        if (root.matches?.('.tech-frame,.tech-header-rule')) found.unshift(root);
        return found;
    }
    const changes = new MutationObserver(records => {
        records.forEach(record => {
            const target = record.target instanceof Element ? record.target : record.target.parentElement;
            const header = target?.closest('.modal-header,.modal-head,.section-head');
            if (header && !target.closest('.tech-header-rule')) {
                const rail = header.querySelector(':scope > .tech-header-rule');
                if (rail) draw(rail);
            }
            record.removedNodes.forEach(node => frames(node).forEach(svg => resize.unobserve(svg)));
            record.addedNodes.forEach(node => frames(node).forEach(svg => { resize.observe(svg); draw(svg); }));
        });
    });
    frames(document).forEach(svg => { resize.observe(svg); draw(svg); });
    changes.observe(document.documentElement, {childList: true, characterData: true, subtree: true});
    window.GmsResources.observe(changes);
})();
