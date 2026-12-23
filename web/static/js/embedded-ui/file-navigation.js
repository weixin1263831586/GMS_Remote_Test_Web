// Shared path presentation. Callers supply authorized navigation; this module never accesses files.
(function () {
    'use strict';
    const observers = new WeakMap();
    function button(label, action, title = label) {
        const node = document.createElement('button');
        node.type = 'button';
        node.className = 'btn-xs ui-control ui-control--dense';
        node.textContent = label;
        node.title = title;
        node.addEventListener('click', action);
        return node;
    }
    function copyButton(path) {
        const node = button('复制路径', async () => {
            try {
                await copyTextToClipboard(path);
                showToast('路径已复制', 'success');
            } catch (_) {
                showToast('复制路径失败', 'error');
            }
        }, '复制完整路径');
        node.classList.add('ui-icon-button', 'ui-icon-button--dense', 'ui-file-path-copy');
        node.setAttribute('aria-label', '复制完整路径');
        const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        svg.setAttribute('class', 'ui-icon');
        svg.setAttribute('aria-hidden', 'true');
        const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
        use.setAttribute('href', '/static/icons/ui.svg#copy');
        svg.append(use);
        node.replaceChildren(svg);
        return node;
    }
    function clear(container) {
        observers.get(container)?.();
        observers.delete(container);
        container.replaceChildren();
        container.title = '';
    }
    function renderPath(container, path) {
        clear(container);
        const value = String(path || '');
        container.classList.add('ui-file-path');
        container.title = value;
        if (!value) return;
        const text = document.createElement('span');
        text.className = 'ui-file-path-text';
        text.textContent = value;
        text.title = value;
        container.append(text, copyButton(value));
    }
    function renderBreadcrumb(container, {parts, rootLabel, rootPath, fullPath, navigate}) {
        clear(container);
        container.title = fullPath;
        const entries = [{label: rootLabel, target: '', title: rootPath}];
        let relative = '';
        for (const part of parts) {
            relative = relative ? relative + '/' + part : part;
            entries.push({label: part, target: relative, title: [rootPath.replace(/\/+$/, ''), relative].filter(Boolean).join('/')});
        }
        const items = entries.map((entry, index) => {
            const item = document.createElement('span');
            item.className = 'ui-breadcrumb-item';
            const control = button(entry.label, () => navigate(entry.target), entry.title);
            if (index === entries.length - 1) {
                item.classList.add('ui-breadcrumb-current');
                control.setAttribute('aria-current', 'location');
            }
            item.append(control);
            return item;
        });
        const menu = document.createElement('div');
        menu.className = 'ui-breadcrumb-menu';
        menu.setAttribute('popover', 'auto');
        menu.setAttribute('aria-label', '上级目录');
        const more = button('…', () => {
            if (menu.matches(':popover-open')) { menu.hidePopover(); return; }
            menu.showPopover();
            const rect = more.getBoundingClientRect();
            menu.style.left = Math.max(8, Math.min(rect.left, innerWidth - menu.offsetWidth - 8)) + 'px';
            menu.style.top = Math.max(8, Math.min(rect.bottom + 4, innerHeight - menu.offsetHeight - 8)) + 'px';
        }, '显示折叠的上级目录');
        more.classList.add('ui-breadcrumb-more');
        more.setAttribute('aria-label', '显示折叠的上级目录');
        more.hidden = true;
        container.append(items[0], more, ...items.slice(1), copyButton(fullPath), menu);
        const parent = container.parentElement;
        let lastFittedWidth = -1;
        let lastParentWidth = -1;
        function fit() {
            const currentWidth = container.clientWidth;
            const parentWidth = parent ? parent.clientWidth : 0;
            if (!currentWidth || (currentWidth === lastFittedWidth && parentWidth === lastParentWidth)) return;
            if (menu.matches(':popover-open')) menu.hidePopover();
            container.classList.remove('ui-breadcrumb--fit');
            items.forEach(item => { item.hidden = false; });
            more.hidden = true;
            const width = container.clientWidth;
            if (!width) return;
            const hidden = [];
            // Keep the root and current location; sacrifice oldest ancestors first.
            for (let index = 1; index < items.length - 1 && container.scrollWidth > width; index++) {
                items[index].hidden = true;
                hidden.push(entries[index]);
                more.hidden = false;
            }
            container.classList.add('ui-breadcrumb--fit');
            lastFittedWidth = container.clientWidth;
            lastParentWidth = parent ? parent.clientWidth : 0;
            menu.replaceChildren(...hidden.map(entry => button(entry.label, () => {
                menu.hidePopover();
                navigate(entry.target);
            }, entry.title)));
        }
        const observer = new ResizeObserver(fit);
        observers.set(container, window.GmsResources.observe(observer, container));
        if (parent) observer.observe(parent);
        fit();
    }
    window.GmsFileNavigation = {clear, renderPath, renderBreadcrumb};
})();
