// Shell 模块：方向键导航（从 shell.html 内联脚本尾部提取）。
// ==================== 方向键导航支持 ====================
function navigateSidebarByArrow(key, target = document.activeElement) {
    if (key !== 'ArrowUp' && key !== 'ArrowDown') return false;
    target = target || document.body;

    // 在输入框、文本域等元素中不拦截
    if (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' ||
        target.tagName === 'SELECT' || target.isContentEditable) {
        return false;
    }

    // 在终端页面，检查终端是否获得焦点
    if (currentPage === 'terminal') {
        const terminalElement = document.getElementById('terminal');
        // 如果点击的是终端区域或者终端内有焦点，则不拦截方向键
        if (terminalElement && (target === terminalElement || terminalElement.contains(target))) {
            return false;
        }
    }

    // 从 DOM 获取当前导航栏的顺序（支持拖拽排序后）。
    // 只在「可见」的导航项之间跳转：被侧边栏可见性设置隐藏的项
    // （style.display === 'none'）会被跳过，否则 switchPage 会经
    // resolveVisiblePage 把隐藏页重定向到第一个可见页（test），
    // 导致方向键在隐藏页位置上「直接跳到测试界面」。
    const navItems = Array.from(document.querySelectorAll('.sidebar-item')).filter(
        item => item.style.display !== 'none'
    );
    const pages = navItems.map(item => item.dataset.page);
    const currentIndex = pages.indexOf(currentPage);

    if (currentIndex === -1 || pages.length === 0) return false;

    let newIndex;
    if (key === 'ArrowUp') {
        // 向上：前一个可见页面
        newIndex = (currentIndex - 1 + pages.length) % pages.length;
    } else {
        // 向下：下一个可见页面
        newIndex = (currentIndex + 1) % pages.length;
    }

    // 切换页面
    const targetPage = pages[newIndex];
    switchPage(targetPage, null);
    // 切换后必须由 Shell 重新声明焦点归属：Tab iframe 进入当前 Tab，
    // 普通页面留在外层容器。否则焦点会残留在刚被隐藏的 iframe，后续
    // 上下键只能落入旧页面而无法继续导航。
    window.focusSidebarNavigationTarget?.(targetPage);
    return true;
}
window.navigateSidebarByArrow = navigateSidebarByArrow;

// iframe 内的键盘事件不能冒泡到此 document。仅接收来自当前活动页面
// iframe 的同源转发，避免隐藏页面或其他嵌入内容改变侧栏导航。
window.GmsResources.listen(window, 'message', function(event) {
    if (event.origin !== window.location.origin
            || event.data?.type !== 'embedded-sidebar-arrow') return;
    const root = document.getElementById(`page-${currentPage}`);
    const activeFrame = root?.querySelector('.embedded-frame-shell > iframe');
    if (!root?.classList.contains('active') || !activeFrame?.getClientRects().length
            || getComputedStyle(activeFrame).visibility !== 'visible'
            || activeFrame.contentWindow !== event.source || window.GmsWorkspaceTabs?.hasModal()) return;
    navigateSidebarByArrow(event.data.key);
});

// ==================== 页头开关的 ←/→ 循环切换 ====================
// 作用于内联 Shell 页头、公共内容 Tab、布局按钮组和测试日志分段控件。
// iframe 页在子文档中处理 Tab 切换。焦点落在 Shell 的中性导航区域时，
// 同一公共入口将真实方向键交给当前可见的同源工作区。
function headerToggleButtonsForPage(page) {
    const root = document.getElementById(`page-${page}`);
    if (!root) return [];
    // 仅选择明确的公共分段组；隐藏或禁用的选项不可参与导航。
    const tabSelector = page === 'test'
        ? '.log-frame-header .ui-segmented [role="tab"]'
        : '.page-header-row [role="tab"]';
    const visibleTabs = selector => Array.from(root.querySelectorAll(selector))
        .filter(btn => btn.getClientRects().length && !btn.disabled && btn.getAttribute('aria-disabled') !== 'true');
    const headerTabs = visibleTabs(tabSelector);
    if (headerTabs.length > 1) return headerTabs;
    // Content-level primary tabs share the Shell fallback when focus is still
    // on the page container. File tabs keep their own focused-row navigation.
    const contentTabs = visibleTabs('.workspace-tabs--content > [role="tab"]');
    if (contentTabs.length > 1) return contentTabs;
    const layoutGroup = root.querySelector('.host-workspace-layouts');
    if (layoutGroup && layoutGroup.offsetParent !== null) {
        const buttons = Array.from(layoutGroup.querySelectorAll('button'))
            .filter(btn => btn.offsetParent !== null);
        if (buttons.length > 1) return buttons;
    }
    return [];
}

function navigateEmbeddedPrimaryTab(key, target) {
    const root = document.getElementById(`page-${currentPage}`);
    const frame = root?.querySelector('.embedded-frame-shell > iframe');
    if (!frame || !root.classList.contains('active') || !frame.getClientRects().length
            || getComputedStyle(frame).visibility !== 'visible'
            || window.GmsWorkspaceTabs?.hasModal()) return false;
    if (target !== document.body && target !== document.documentElement
            && target !== root && target !== frame
            && !target.closest?.('.sidebar-item.active')) return false;
    try {
        return frame.contentWindow?.GmsEmbeddedWorkspace?.navigatePrimaryTab(key, true) === true;
    } catch (_) {
        // Cross-origin or replaced documents are not navigation targets.
        return false;
    }
}

function navigateHeaderToggleByArrow(key, target = document.activeElement) {
    if (key !== 'ArrowLeft' && key !== 'ArrowRight') return false;
    target = target || document.body;

    // 在输入框、文本域等元素中不拦截
    if (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' ||
        target.tagName === 'SELECT' || target.isContentEditable) {
        return false;
    }

    if (target.closest?.('[role="separator"], .workspace-tabs--files, [contenteditable]:not([contenteditable="false"])')) return false;

    const buttons = headerToggleButtonsForPage(currentPage);
    if (buttons.length === 0) return navigateEmbeddedPrimaryTab(key, target);
    const focusedToggle = buttons.includes(target);
    if (currentPage === 'test' && !focusedToggle
            && target !== document.body && target.id !== 'page-test'
            && !target.closest?.('.sidebar-item')) return false;

    const index = buttons.findIndex(
        btn => btn.classList.contains('active') || btn.getAttribute('aria-selected') === 'true'
    );
    // 没有激活项（如会话页签尚未建立）时不劫持按键
    if (index === -1) return false;

    const delta = key === 'ArrowRight' ? 1 : -1;
    const next = buttons[(index + delta + buttons.length) % buttons.length];
    // 复用按钮自身的 data-click 动作路径，切态逻辑与鼠标点击完全一致
    next.click();
    if (focusedToggle) next.focus({preventScroll: true});
    return true;
}
window.navigateHeaderToggleByArrow = navigateHeaderToggleByArrow;

window.GmsResources.listen(document, 'keydown', function(e) {
    if (e.defaultPrevented || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey || e.isComposing
            || window.GmsWorkspaceTabs?.hasModal()) return;
    // 只处理方向键
    if (e.key !== 'ArrowUp' && e.key !== 'ArrowDown'
            && e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    if (navigateSidebarByArrow(e.key, e.target)) {
        e.preventDefault();
        return;
    }
    if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
        if (navigateHeaderToggleByArrow(e.key, e.target)) {
            e.preventDefault();
        }
    }
});

function updateCategorySelect() {
    const select = document.getElementById('tool-category');
    if (!select) return;

    const categories = Object.keys(categorizedTools);

    // 如果没有分类，使用默认分类
    if (categories.length === 0) {
        categories.push(...Object.keys(DEFAULT_CATEGORIES));
    }

    select.replaceChildren();
    categories.forEach(category => {
        const categoryInfo = DEFAULT_CATEGORIES[category] || { icon: '📁', color: 'var(--text-muted)' };
        const option = document.createElement('option');
        option.value = category;
        option.textContent = `${categoryInfo.icon} ${category}`;
        select.appendChild(option);
    });

    // 添加当前选中的分类（如果不在列表中）
    if (currentCategory !== 'all' && !categories.includes(currentCategory)) {
        const categoryInfo = DEFAULT_CATEGORIES[currentCategory] || { icon: '📁', color: 'var(--text-muted)' };
        const option = document.createElement('option');
        option.value = currentCategory;
        option.textContent = `${categoryInfo.icon} ${currentCategory}`;
        select.appendChild(option);
    }
}
