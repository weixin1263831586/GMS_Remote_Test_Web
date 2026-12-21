        // ==================== 页面切换功能 ====================
        let currentPage = window.__targetPage || 'test';
        let terminalInitialized = false;
        let terminal = null;
        let terminalSocket = null;
        let isTerminalConnected = false;
        let terminalDomEventController = null;
        // 页面标题映射
        const PAGE_TITLES = {
            'test': '测试界面 - GMS远程测试',
            'desktop': '主机桌面 - GMS远程测试',
            'terminal': '主机终端 - GMS远程测试',
            'users': '用户管理 - GMS远程测试',
            'devices': '设备管理 - GMS远程测试',
            'devices-console': '设备串口 - GMS 远程测试',
            'reports': '报告管理 - GMS远程测试',
            'report-analysis': '报告分析 - GMS远程测试',
            'apk-analysis': 'APK分析 - GMS远程测试',
            'test-suites': '测试套件 - GMS远程测试',
            'api-docs': '系统接口 - GMS远程测试',
            'architecture': '系统架构 - GMS远程测试',
            'websites': '常用网址 - GMS远程测试',
            'tools': '常用工具 - GMS远程测试',
            'security-audit': '安全审计 - GMS 远程测试',
            'gms-assistant': 'GMS助手 - GMS 远程测试',
            'automation': '自动工坊 - GMS 远程测试',
            'cluster': '主机集群 - GMS 远程测试',
            'redmine-agent': 'Redmine - GMS 远程测试',
            'gerrit-dashboard': '代码评审 - GMS 远程测试',
            'notes': '知识空间 - GMS 远程测试',
            'agent': '私人助理 - GMS 远程测试'
        };

        const SIDEBAR_VISIBLE_STORAGE_KEY = 'gms_sidebar_visible_pages';
        const SIDEBAR_PAGE_DESCRIPTIONS = {
            test: '选择 CTS/GTS/VTS/STS 等套件，指定模块/用例和设备，启动/停止测试，查看实时日志和执行状态。',
            desktop: '启动或查看 noVNC/x11vnc 桌面，用于远程 GUI 操作、调试工具和桌面环境确认。',
            terminal: '打开服务器 SSH 终端，执行命令、上传文件、辅助定位环境问题。',
            users: '查看在线用户、客户端 IP、用户名、测试运行状态和设备占用情况。',
            devices: '查看 ADB 设备、型号、Android 版本、电量、来源、锁定状态；支持重启、remount、WiFi、投屏、bootloader 操作。',
            'devices-console': '枚举 Controller 本机 USB 转串口，绑定设备备注，查看实时控制台并管理开机早期日志。',
            reports: '列出历史测试报告，按用户/时间查看，下载、删除、进入分析。',
            'report-analysis': '上传报告或打开已有报告，解析失败项，做失败诊断、AI 分析和根因线索整理。',
            'apk-analysis': '上传 APK/JAR，反编译源码，查看 Manifest、权限、源码树和文件内容。',
            'test-suites': '浏览本地/远端套件目录，查看 tradefed 结果，下载/解压套件，触发套件内 APK/JAR 分析。',
            'api-docs': '查看 API 清单、参数、curl 示例和响应格式，适合调试接口或脚本调用。',
            architecture: '查看平台模块、数据流和核心组件关系。',
            websites: '按分类维护常用站点、图标和链接。',
            tools: '维护可下载工具条目，从服务器白名单工具目录下载脚本或二进制工具。',
            'security-audit': '查看安全审计日志、历史邮件及只读运行产物磁盘占用，辅助追踪操作和磁盘堆积风险。',
            'gms-assistant': '打开外部/内置 GMS 知识助手入口。',
            automation: '把 Gerrit 触发、构建产物、设备选择、烧写、测试执行和结果回写串成自动化测试站流程。',
            cluster: '查看 Controller/Worker、设备、套件、运行任务和部署状态，管理持久化 Cluster Job。',
            'redmine-agent': '查看个人/部门/项目 Redmine 统计、待回复、超阈值未回复、解决趋势和问题明细。',
            'gerrit-dashboard': '查看个人/部门 Gerrit 提交统计、查询变更、趋势明细和成员配置。',
            agent: '用自然语言查询设备/报告/套件，生成测试计划，打开项目页面，执行确认类操作并跟踪分析流程。',
            notes: '按知识空间和目录维护 Wiki，上传附件、全文检索、关联报告/Redmine/Gerrit 并进行知识问答。'
        };

        function getSidebarNav() {
            return document.getElementById('sidebar-nav');
        }

        function getSidebarItems() {
            const nav = getSidebarNav();
            return nav ? Array.from(nav.querySelectorAll('.sidebar-item')) : [];
        }

        function getAllSidebarPages() {
            return getSidebarItems().map(item => item.dataset.page).filter(Boolean);
        }

        function normalizeSidebarVisiblePages(pages) {
            const allPages = getAllSidebarPages();
            if (!Array.isArray(pages) || pages.length === 0) {
                return allPages;
            }
            const valid = [];
            const seen = new Set();
            pages.forEach(page => {
                if (allPages.includes(page) && !seen.has(page)) {
                    valid.push(page);
                    seen.add(page);
                }
            });
            for (const requiredPage of ['notes', 'cluster']) {
                if (allPages.includes(requiredPage) && !seen.has(requiredPage)) valid.push(requiredPage);
            }
            return valid.length > 0 ? valid : allPages;
        }

        function getSavedSidebarVisiblePages() {
            if (Array.isArray(window.__savedSidebarVisiblePages)) {
                return normalizeSidebarVisiblePages(window.__savedSidebarVisiblePages);
            }
            try {
                return normalizeSidebarVisiblePages(JSON.parse(window.gmsReadPrivateStorage(SIDEBAR_VISIBLE_STORAGE_KEY) || 'null'));
            } catch (e) {
                console.error('[Sidebar] Failed to parse visible pages:', e);
                return normalizeSidebarVisiblePages(null);
            }
        }

        function getCurrentVisibleSidebarPages() {
            return getSidebarItems()
                .filter(item => !item.hidden && item.style.display !== 'none')
                .map(item => item.dataset.page)
                .filter(Boolean);
        }

        function resolveVisiblePage(pageName) {
            const visiblePages = getCurrentVisibleSidebarPages();
            if (visiblePages.includes(pageName)) {
                return pageName;
            }
            if (visiblePages.includes('test')) {
                return 'test';
            }
            return visiblePages[0] || getAllSidebarPages()[0] || 'test';
        }

        function readCurrentPageCookie() {
            const match = document.cookie.match(/(?:^|;\s*)gms_current_page=([^;]+)/);
            if (!match) return '';
            try { return decodeURIComponent(match[1]); } catch (_) { return ''; }
        }

        function saveCurrentPageState(pageName, { updateHash = true } = {}) {
            localStorage.setItem('gms_current_page', pageName);
            document.cookie = 'gms_current_page=' + encodeURIComponent(pageName) + '; path=/; max-age=31536000; SameSite=Lax';
            if (!updateHash || !window.history || !window.location) {
                return;
            }
            const currentHash = window.location.hash.substring(1);
            if (currentHash.split('?')[0] === pageName) {
                return;
            }
            window.history.replaceState(null, '', '#' + encodeURIComponent(pageName));
        }

        function applySidebarVisibility(pages) {
            const visiblePages = normalizeSidebarVisiblePages(pages);
            const visibleSet = new Set(visiblePages);
            getSidebarItems().forEach(item => {
                item.style.display = visibleSet.has(item.dataset.page) ? '' : 'none';
            });
            return visiblePages;
        }

        function getSidebarItemLabel(item) {
            const icon = item.querySelector('.sidebar-icon')?.innerHTML || '';
            const text = item.querySelector('.sidebar-text')?.textContent?.trim() || item.dataset.page;
            return { icon, text };
        }

        function handleSidebarBrandKeydown(event) {
            if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                openSidebarVisibilityModal();
            }
        }

        function switchSidebarSettingsTab(tabName) {
            const target = ['guide', 'system'].includes(tabName) ? tabName : 'visibility';
            document.querySelectorAll('[data-sidebar-settings-tab]').forEach(button => {
                const active = button.dataset.sidebarSettingsTab === target;
                button.classList.toggle('active', active);
                button.setAttribute('aria-selected', active ? 'true' : 'false');
            });
            document.querySelectorAll('[data-sidebar-settings-panel]').forEach(panel => {
                panel.hidden = panel.dataset.sidebarSettingsPanel !== target;
            });
            // The navigation-settings action bar lives outside the scrollable
            // panel, so hide it when the read-only project guide is selected.
            const footer = document.querySelector('#sidebar-visibility-modal .sidebar-settings-footer');
            if (footer) footer.hidden = target !== 'visibility';
            if (target === 'system') void loadSystemSettings();
        }

        function setGuideImageZoom(actualSize) {
            const image = document.getElementById('guide-image-preview');
            const button = document.getElementById('guide-image-zoom-btn');
            const viewport = document.getElementById('guide-image-viewport');
            if (!image || !button || !viewport) return;
            image.classList.toggle('actual-size', actualSize);
            viewport.classList.toggle('actual-size', actualSize);
            button.textContent = actualSize ? '适合窗口' : '1:1 原图';
            viewport.scrollTop = 0;
            viewport.scrollLeft = 0;
        }

        function openGuideImageLightbox(trigger) {
            const sourceImage = trigger?.querySelector('img');
            if (!sourceImage) return;
            const preview = document.getElementById('guide-image-preview');
            const title = document.getElementById('guide-image-title');
            const caption = document.getElementById('guide-image-caption');
            if (!preview || !title || !caption) return;
            preview.src = sourceImage.currentSrc || sourceImage.src;
            preview.alt = sourceImage.alt || '';
            title.textContent = trigger.dataset.guideTitle || sourceImage.alt || '图片操作实例';
            caption.textContent = trigger.dataset.guideCaption || '';
            setGuideImageZoom(false);
            ModalManager.open('guide-image-modal');
        }

        function toggleGuideImageZoom() {
            const image = document.getElementById('guide-image-preview');
            if (!image) return;
            setGuideImageZoom(!image.classList.contains('actual-size'));
        }

        function closeGuideImageLightbox() {
            ModalManager.close('guide-image-modal');
        }

        function closeGuideImageLightboxFromBackdrop(event) {
            if (event.target?.id === 'guide-image-modal') closeGuideImageLightbox();
        }

        function openSidebarVisibilityModal(tabName = 'visibility', sectionName = '') {
            const modal = document.getElementById('sidebar-visibility-modal');
            const list = document.getElementById('sidebar-visibility-list');
            if (!modal || !list) return;

            const guideUrl = document.getElementById('project-guide-url');
            if (guideUrl) {
                const currentOrigin = `${window.location.origin}/`;
                guideUrl.href = currentOrigin;
                guideUrl.textContent = `${currentOrigin} ↗`;
            }

            const visibleSet = new Set(getCurrentVisibleSidebarPages());
            list.innerHTML = getSidebarItems().map(item => {
                const { icon, text } = getSidebarItemLabel(item);
                const page = item.dataset.page;
                const checked = visibleSet.has(page) ? 'checked' : '';
                const description = SIDEBAR_PAGE_DESCRIPTIONS[page] || '显示或隐藏此功能页面。';
                return `<label class="sidebar-visibility-option">
                    <input type="checkbox" value="${page}" ${checked}>
                    <span class="sidebar-icon">${icon}</span>
                    <span class="sidebar-text">${text}</span>
                    <span class="sidebar-description" title="${description}">${description}</span>
                </label>`;
            }).join('');

            switchSidebarSettingsTab(tabName);

            ModalManager.onClose('sidebar-visibility-modal', resetSystemSettings);
            ModalManager.open('sidebar-visibility-modal');
            if (tabName === 'system' && sectionName) void scrollSystemSettingsTo(sectionName);
        }

        function closeSidebarVisibilityModal() {
            ModalManager.close('sidebar-visibility-modal');
        }

        function selectAllSidebarVisibility() {
            document.querySelectorAll('#sidebar-visibility-list input[type="checkbox"]').forEach(input => {
                input.checked = true;
            });
        }

        function saveSidebarVisibilityFromModal() {
            const checkedPages = Array.from(document.querySelectorAll('#sidebar-visibility-list input[type="checkbox"]:checked'))
                .map(input => input.value)
                .filter(Boolean);
            if (checkedPages.length === 0) {
                if (typeof showToast === 'function') {
                    showToast('至少保留一个导航页面', 'warning');
                } else {
                    console.warn('至少保留一个导航页面');
                }
                return;
            }

            const visiblePages = applySidebarVisibility(checkedPages);
            window.gmsWritePrivateStorage(SIDEBAR_VISIBLE_STORAGE_KEY, JSON.stringify(visiblePages));
            window.__savedSidebarVisiblePages = visiblePages;
            saveSidebarVisibilityToBackend(visiblePages);
            closeSidebarVisibilityModal();

            const nextPage = resolveVisiblePage(currentPage);
            if (nextPage !== currentPage) {
                switchPage(nextPage);
            }
        }

        async function saveSidebarVisibilityToBackend(visiblePages) {
            const nav = getSidebarNav();
            const order = nav ? getSidebarPages(nav) : getAllSidebarPages();
            try {
                await window.GmsApi.requestJson('/api/sidebar-order', {
                    requireSuccess: true,
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ order, visible_pages: visiblePages })
                });
            } catch (e) {
                console.error('[Sidebar] Failed to save visibility:', e);
            }
        }

        async function loadSidebarConfigFromBackend() {
            try {
                const data = await window.GmsApi.requestJson('/api/sidebar-order', {requireSuccess: true});
                if (!data.data) return;

                const nav = getSidebarNav();
                if (nav && Array.isArray(data.data.order) && data.data.order.length > 0) {
                    applySidebarOrder(nav, data.data.order);
                    window.gmsWritePrivateStorage('gms_sidebar_order', JSON.stringify(getSidebarPages(nav)));
                }
                if (Array.isArray(data.data.visible_pages) && data.data.visible_pages.length > 0) {
                    const visiblePages = applySidebarVisibility(data.data.visible_pages);
                    window.gmsWritePrivateStorage(SIDEBAR_VISIBLE_STORAGE_KEY, JSON.stringify(visiblePages));
                    window.__savedSidebarVisiblePages = visiblePages;
                    const nextPage = resolveVisiblePage(currentPage);
                    if (currentPage && nextPage !== currentPage) {
                        switchPage(nextPage);
                    }
                }
            } catch (e) {
                console.error('[Sidebar] Failed to load config:', e);
            }
        }

        const LAZY_FRAME_PROGRESS_DELAY_MS = 650;

        function setLazyFrameStatus(frame, message) {
            const status = frame?.closest('.embedded-frame-shell')?.querySelector('.embedded-frame-loading');
            if (!status) return;
            const text = status.querySelector('.embedded-frame-loading-text');
            if (text) text.textContent = message;
            const orbitText = status.querySelector('.loading-orbit-text');
            if (orbitText) orbitText.textContent = message;
        }

        function revealLazyFrame(frame, deferUntilPaint = true, layoutState = 'ready') {
            const shell = frame?.closest('.embedded-frame-shell');
            if (!shell || shell.dataset.frameState !== 'loading') return;
            frame.__surfaceReadyFallbackTimer?.();
            frame.__surfaceReadyFallbackTimer = null;
            frame.__surfaceProgressTimer?.();
            frame.__surfaceProgressTimer = null;
            const reveal = () => {
                if (shell.dataset.frameState === 'loading') {
                    shell.dataset.frameHasContent = 'true';
                    shell.dataset.frameState = 'ready';
                    const page = frame.closest('.page-content');
                    if (page) page.dataset.layoutState = layoutState;
                    shell.dataset.frameProgress = 'hidden';
                }
            };
            if (deferUntilPaint) requestAnimationFrame(() => requestAnimationFrame(reveal));
            else reveal();
        }

        function markLazyFrameHeaderPainted(frame) {
            const shell = frame?.closest('.embedded-frame-shell');
            if (shell?.dataset.frameState !== 'loading' || !canLoadLazyFrame()
                    || (frame.__outgoingDocument && frame.contentDocument === frame.__outgoingDocument)
                    || frame.contentDocument?.documentElement?.dataset.layoutState !== 'painted') return;
            // Paint the real header before the rest of the iframe scripts settle.
            // Focus and final layout readiness still use embedded-surface-ready.
            shell.dataset.frameHasContent = 'true';
            const page = frame.closest('.page-content');
            if (page) page.dataset.layoutState = 'painted';
        }
        window.markLazyFrameHeaderPainted = markLazyFrameHeaderPainted;

        function markLazyFrameReady(frame) {
            if (!frame || (frame.__outgoingDocument && frame.contentDocument === frame.__outgoingDocument)) return;
            frame.dataset.surfaceReadyReceived = 'true';
            // 子页主动发出的 ready 表示它的稳定首帧已经完成布局，比 iframe
            // load（可能被图表/CDN/慢接口拖延）更可靠；收到后即可揭示。
            revealLazyFrame(frame, false);
            const page = frame.closest('.page-content');
            if (page) page.dataset.layoutState = 'ready';
            flushEmbeddedActiveTabFocus(frame);
        }
        window.markLazyFrameReady = markLazyFrameReady;

        const EMBEDDED_TAB_FOCUS_FRAMES = Object.freeze({
            automation: 'automation-frame',
            cluster: 'cluster-frame',
            'devices-console': 'devices-console-frame',
            'redmine-agent': 'redmine-agent-frame',
            'gerrit-dashboard': 'gerrit-dashboard-frame',
            architecture: 'architecture-iframe'
        });

        function pageForEmbeddedTabFrame(frame) {
            return Object.keys(EMBEDDED_TAB_FOCUS_FRAMES).find(
                page => document.getElementById(EMBEDDED_TAB_FOCUS_FRAMES[page]) === frame
            ) || '';
        }

        function flushEmbeddedActiveTabFocus(frame) {
            if (frame?.dataset.pendingActiveTabFocus !== 'true') return;
            const pageName = pageForEmbeddedTabFrame(frame);
            if (!pageName || currentPage !== pageName || !frame.contentWindow) {
                delete frame.dataset.pendingActiveTabFocus;
                return;
            }
            delete frame.dataset.pendingActiveTabFocus;
            requestAnimationFrame(() => {
                if (currentPage === pageName && frame.contentWindow) {
                    frame.contentWindow.postMessage(
                        {type: 'embedded-focus-active-tab'}, window.location.origin
                    );
                }
            });
        }

        function focusEmbeddedActiveTab(pageName) {
            const frameId = EMBEDDED_TAB_FOCUS_FRAMES[pageName];
            const frame = frameId && document.getElementById(frameId);
            if (!frame) return;
            frame.dataset.pendingActiveTabFocus = 'true';
            if (frame.dataset.surfaceReadyReceived === 'true'
                    || frame.dataset.documentLoaded === 'true') {
                flushEmbeddedActiveTabFocus(frame);
            }
        }
        window.focusEmbeddedActiveTab = focusEmbeddedActiveTab;

        function focusSidebarNavigationTarget(pageName) {
            // Explicit sidebar navigation first transfers focus out of the old
            // document, even while the new embedded tab handlers are loading.
            const page = document.getElementById(`page-${pageName}`);
            if (!page) return;
            page.tabIndex = -1;
            page.focus({preventScroll: true});
            if (EMBEDDED_TAB_FOCUS_FRAMES[pageName]) focusEmbeddedActiveTab(pageName);
        }
        window.focusSidebarNavigationTarget = focusSidebarNavigationTarget;

        // All lazy frame entry points share the authenticated document boundary.
        function canLoadLazyFrame() {
            return state.authReady === true && !window.GmsDocumentAbort?.signal.aborted;
        }

        function suspendLazyFrameForAuth(frame) {
            frame.__surfaceReadyFallbackTimer?.();
            frame.__surfaceProgressTimer?.();
            frame.__surfaceReadyFallbackTimer = null;
            frame.__surfaceProgressTimer = null;
            frame.__outgoingDocument = null;
            const shell = frame.closest('.embedded-frame-shell');
            if (shell) {
                shell.dataset.frameState = 'auth-required';
                shell.dataset.frameProgress = 'hidden';
                delete shell.dataset.frameHasContent;
            }
            frame.dataset.documentLoaded = 'false';
            frame.dataset.surfaceReadyReceived = 'false';
        }

        function bindLazyFrameState(frame) {
            if (!frame || frame.dataset.frameStateBound === 'true') return;
            frame.dataset.frameStateBound = 'true';
            frame.addEventListener('load', () => {
                const shell = frame.closest('.embedded-frame-shell');
                if (!shell || !frame.hasAttribute('src')) return;
                if (frame.__outgoingDocument && frame.contentDocument === frame.__outgoingDocument) return;
                if (!canLoadLazyFrame()) {
                    suspendLazyFrameForAuth(frame);
                    return;
                }
                // A 401 iframe document is a signal, not another login UI.
                if (frame.contentDocument?.documentElement?.hasAttribute('data-gms-auth-required')) {
                    suspendLazyFrameForAuth(frame);
                    const source = frame.getAttribute('src');
                    const isCurrent = () => !window.GmsDocumentAbort?.signal.aborted
                        && frame.getAttribute('src') === source
                        && shell.dataset.frameState === 'auth-required';
                    void fetchAuthStatus().then(status => {
                        if (!isCurrent()) return;
                        if (status.authenticated) {
                            shell.dataset.frameState = 'error';
                            shell.dataset.frameProgress = 'visible';
                            setLazyFrameStatus(frame, '页面认证失败，请重新打开页面');
                            return;
                        }
                        state.authReady = false;
                        state.authSetupRequired = Boolean(status.setup_required);
                        state.authBootstrapTokenRequired = status.bootstrap_token_required;
                        showAuthGate(state.authSetupRequired);
                    }).catch(() => {
                        if (!isCurrent()) return;
                        state.authReady = false;
                        showAuthGate(state.authSetupRequired);
                    });
                    return;
                }
                frame.dataset.documentLoaded = 'true';
                // The current same-origin document is the authoritative fallback
                // if a surface-ready message raced the parent listener.
                if (frame.contentDocument?.documentElement?.dataset.layoutState === 'ready') {
                    markLazyFrameReady(frame);
                }
                // 子文档已加载（defer 脚本先于 load 执行完毕），此时补发
                // 页签聚焦消息让 ←/→ 首次进入即可用；无挂起时为空操作。
                flushEmbeddedActiveTabFocus(frame);
                if (frame.dataset.waitForReady === 'true'
                        && frame.dataset.surfaceReadyReceived !== 'true') {
                    // 同源微前端在固定布局和交互入口就绪后主动通知，不等待业务接口。
                    // 超时只是容错，避免子页异常时永久遮挡诊断信息。
                    frame.__surfaceReadyFallbackTimer = window.GmsResources.timeout(
                        () => revealLazyFrame(frame, false, 'degraded'),
                        2500
                    );
                    return;
                }
                // load 事件早于 iframe 内容的首次合成；延后两帧再揭示，
                // 避免用户看到 about:blank 或子页样式尚未绘制的中间帧。
                revealLazyFrame(frame);
            });
            frame.addEventListener('error', () => {
                const shell = frame.closest('.embedded-frame-shell');
                if (!shell || !frame.hasAttribute('src')) return;
                if (!canLoadLazyFrame()) {
                    suspendLazyFrameForAuth(frame);
                    return;
                }
                frame.__surfaceReadyFallbackTimer?.();
                frame.__surfaceProgressTimer?.();
                shell.dataset.frameState = 'error';
                shell.dataset.frameProgress = 'visible';
                setLazyFrameStatus(frame, '页面加载失败，请稍后重试');
            });
        }

        function setLazyFrameSource(frame, source) {
            if (!frame || !source) return false;
            if (!canLoadLazyFrame()) {
                suspendLazyFrameForAuth(frame);
                return false;
            }
            bindLazyFrameState(frame);
            const shell = frame.closest('.embedded-frame-shell');
            if (shell) {
                const status = shell.querySelector('.embedded-frame-loading');
                setLazyFrameStatus(frame, status?.dataset.loadingText || '页面仍在准备中…');
                frame.__outgoingDocument = null;
                if (source === frame.getAttribute('src') && shell.dataset.frameState === 'ready'
                        && shell.dataset.frameHasContent === 'true' && frame.contentDocument) {
                    // Keep the existing surface during a same-page refresh.
                    const previousDocument = frame.contentDocument;
                    frame.__outgoingDocument = previousDocument;
                    frame.contentWindow.addEventListener('pagehide', () => {
                        if (frame.__outgoingDocument !== previousDocument) return;
                        frame.__outgoingDocument = null;
                        delete shell.dataset.frameHasContent;
                    }, {once: true, signal: window.GmsDocumentAbort?.signal});
                } else {
                    delete shell.dataset.frameHasContent;
                }
                shell.dataset.frameState = 'loading';
                shell.dataset.frameProgress = 'hidden';
            }
            frame.__surfaceReadyFallbackTimer?.();
            frame.__surfaceProgressTimer?.();
            frame.__surfaceProgressTimer = window.GmsResources.timeout(() => {
                if (shell?.dataset.frameState === 'loading') {
                    shell.dataset.frameProgress = 'visible';
                }
                frame.__surfaceProgressTimer = null;
            }, LAZY_FRAME_PROGRESS_DELAY_MS);
            frame.dataset.documentLoaded = 'false';
            frame.dataset.surfaceReadyReceived = 'false';
            const page = frame.closest('.page-content');
            if (page) page.dataset.layoutState = 'loading';
            frame.setAttribute('src', source);
            return true;
        }
        window.setLazyFrameSource = setLazyFrameSource;

        // 页面切换函数：iframe 微前端懒加载
        // 解决 F5 刷新后 iframe 内容丢失的问题
        function ensureLazyFrameLoaded(pageName) {
            const frameMap = {
                'gms-assistant': 'gms-assistant-frame',
                'automation': 'automation-frame',
                'cluster': 'cluster-frame',
                'devices-console': 'devices-console-frame',
                'redmine-agent': 'redmine-agent-frame',
                'gerrit-dashboard': 'gerrit-dashboard-frame',
                'architecture': 'architecture-iframe'
            };
            const frameId = frameMap[pageName];
            if (!frameId) return;
            const frame = document.getElementById(frameId);
            if (!frame) return;

            const dataSrc = frame.getAttribute('data-src');
            if (!dataSrc) return;
            if (!canLoadLazyFrame()) {
                suspendLazyFrameForAuth(frame);
                return;
            }

            const frameState = frame.closest('.embedded-frame-shell')?.dataset.frameState;
            if (!frame.hasAttribute('src') || ['auth-required', 'error'].includes(frameState)) {
                setLazyFrameSource(frame, frame.getAttribute('src') || dataSrc);
            }
        }

        let pageInitialization = null;

        window.GmsPageLifecycle = {
            refresh: window.GmsPageRefresh,
            get ready() { return pageInitialization?.promise || Promise.resolve(); },
            get status() { return pageInitialization?.status || 'idle'; },
            signalFor(pageName) {
                return pageInitialization?.page === pageName
                    ? pageInitialization.signal : window.GmsDocumentAbort?.signal;
            },
            cancel() {
                const context = pageInitialization;
                if (!context || context.controller.signal.aborted) return;
                context.controller.abort();
                context.scope.dispose();
                context.status = 'cancelled';
                const element = document.getElementById('page-' + context.page);
                if (element) element.dataset.initState = 'cancelled';
            },
            // Page scope: owns every timer/observer/socket/frame/listener the
            // page registers; disposed on the next page switch or pagehide.
            scopeFor(pageName) {
                const context = pageInitialization;
                return context?.page === pageName && !context.signal.aborted
                    ? context.scope : window.GmsResources.disposedScope();
            },
            // Sub-tab scope: disposed when another view of the page activates.
            viewScopeFor(pageName, view) {
                const context = pageInitialization;
                if (context?.page !== pageName || context.signal.aborted
                        || context.view !== view || !context.viewScope) {
                    return window.GmsResources.disposedScope();
                }
                return context.viewScope;
            },
            activateView(pageName, view) {
                const context = pageInitialization;
                if (context?.page !== pageName || context.signal.aborted) return;
                if (context.view === view) return;
                context.viewScope?.dispose();
                context.view = view;
                context.viewScope = context.scope.child('view:' + view);
            },
            viewSignalFor(pageName, view) {
                const context = pageInitialization;
                if (context?.page !== pageName || context.signal.aborted
                        || context.view !== view || !context.viewScope) {
                    return AbortSignal.abort();
                }
                return context.viewScope.signal;
            },
            onDispose(pageName, cleanup) {
                const context = pageInitialization;
                if (!context || context.page !== pageName || context.signal.aborted) {
                    cleanup();
                    return;
                }
                context.scope.onDispose(cleanup);
            }
        };
        window.addEventListener('pagehide', () => window.GmsPageLifecycle.cancel());

        function initializePageSafely(pageName) {
            if (pageInitialization?.page === pageName && pageInitialization.status === 'loading'
                    && !pageInitialization.signal.aborted) return pageInitialization.promise;
            window.GmsPageLifecycle.cancel();
            const context = {
                page: pageName, controller: new AbortController(), status: 'loading',
                scope: window.GmsResources.scope('page:' + pageName)
            };
            const documentSignal = window.GmsDocumentAbort?.signal;
            const signal = AbortSignal.any([
                context.controller.signal, context.scope.signal, ...(documentSignal ? [documentSignal] : [])
            ]);
            context.signal = signal;
            pageInitialization = context;
            const element = document.getElementById(`page-${pageName}`);
            if (element) element.dataset.initState = 'loading';
            context.promise = runPageInitializers(pageName, signal).then(() => {
                signal.throwIfAborted();
                context.status = 'ready';
            }).catch(error => {
                if (isApiRequestCancelled(error, signal)) {
                    context.status = 'cancelled';
                    return;
                }
                context.status = 'error';
                console.error(`[Navigation] Failed to initialize page ${pageName}:`, error);
                if (currentPage === pageName) {
                    showToast(`页面初始化失败：${error?.message || '未知错误'}`, 'error');
                }
            }).finally(() => {
                if (pageInitialization === context && element) {
                    element.dataset.initState = context.status;
                }
            });
            return context.promise;
        }

        async function runPageInitializers(pageName, signal) {
            const backgroundTasks = [];
            function startBackgroundTask(operation) {
                return Promise.resolve().then(() => {
                    signal.throwIfAborted();
                    return operation();
                }).catch(error => {
                    if (!isApiRequestCancelled(error, signal)) {
                        console.error(`[Navigation] Background task failed on ${pageName}:`, error);
                    }
                });
            }
            if (!state.authReady) {
                await new Promise((resolve, reject) => {
                    // Declare every handler before registering any of them: the
                    // registry attaches the listener immediately, so passing a
                    // handler that is still in its temporal dead zone throws.
                    let releaseReady = () => {};
                    const cleanup = () => {
                        releaseReady();
                        signal.removeEventListener('abort', cancelled);
                    };
                    const ready = () => { cleanup(); resolve(); };
                    const cancelled = () => { cleanup(); reject(new DOMException('Navigation cancelled', 'AbortError')); };
                    releaseReady = window.GmsResources.listen(window, 'gms:auth-ready', ready, {once: true});
                    signal.addEventListener('abort', cancelled, {once: true});
                    if (signal.aborted) cancelled();
                });
            }
            signal.throwIfAborted();
            if (!canLoadLazyFrame()) return;
            ensureLazyFrameLoaded(pageName);
            if ((pageName === 'desktop' || pageName === 'terminal')
                    && typeof initializeClusterMode === 'function') {
                // Resolve infrastructure + persisted workspace scope before
                // either host workspace is allowed to choose its layout.
                await initializeClusterMode();
                signal.throwIfAborted();
            }
            // 页面切换和刷新恢复使用相同初始化入口。
            if (pageName === 'test') {
                if (typeof loadClusterWorkers === 'function') {
                    backgroundTasks.push(loadClusterWorkers().catch(error => debugLog('[Cluster] Worker list unavailable:', error)));
                }
                // 等待 workspace 上下文就绪后再加载设备，避免先闪现本机设备。
                if (typeof loadDevices === 'function') {
                    backgroundTasks.push((window.GmsWorkspace?.ready || Promise.resolve())
                        .then(() => { signal.throwIfAborted(); return loadDevices(false, {signal}); })
                        .catch(() => {}));
                }
                if (typeof loadTestSuites === 'function') backgroundTasks.push(loadTestSuites(false, {signal}).catch(() => {}));
                if (typeof checkInitialTestStatus === 'function') backgroundTasks.push(checkInitialTestStatus(signal));
            }
            if (pageName === 'terminal') {
                if (!await ensureTerminalElevation()) return;
                signal.throwIfAborted();
                // Load local xterm assets while fetching the host directory so
                // the first terminal pane can open immediately afterwards. A
                // local target does not depend on the cluster round trip, so
                // let that directory refresh finish behind the visible mount.
                const terminalContext = window.GmsWorkspace?.get?.() || {};
                const needsRemoteHost = terminalContext.scope_mode === 'cluster'
                    && !isLocalWorkspaceWorker(
                        terminalContext.worker_id || workspaceLocalWorkerId()
                    );
                const terminalHostsReady = loadTerminalClusterHosts().catch(error =>
                    debugLog('[Terminal] Worker host directory unavailable:', error));
                const terminalAssetsReady = loadXTermScripts().catch(error => {
                    debugLog('[Terminal] xterm assets unavailable:', error);
                    throw error;
                });
                if (needsRemoteHost) {
                    await Promise.all([terminalHostsReady, terminalAssetsReady]);
                } else {
                    await terminalAssetsReady;
                    terminalHostsReady.catch(() => {});
                }
                signal.throwIfAborted();
                const pendingCommand = window.gmsReadPrivateStorage('pending_terminal_command', true);
                const commandSource = window.gmsReadPrivateStorage('command_source', true);

                // 设备 ADB shell 走 workspace pane 的 Worker + SN 身份路径，
                // 这里只剩 SSH 终端与路由命令两种入口。
                if (!pendingCommand) {
                    await ensureTerminalWorkspaceInitialized();
                } else {
                    if (terminalInitialized) {
                        debugLog('Forcing terminal re-initialization');
                        isReconnecting = true;
                        if (terminalSocket) {
                            terminalSocket.close();
                            terminalSocket = null;
                        }
                        if (terminal) {
                            terminal.dispose();
                            terminal = null;
                        }
                        terminalInitialized = false;
                        window.GmsResources.timeout(() => {
                            isReconnecting = false;
                        }, 100);
                    }

                    if (commandSource === 'route_check') {
                        updateSilentMode(false, 'route', pendingCommand);
                        window.gmsRemovePrivateStorage('pending_terminal_command', true);
                        window.gmsRemovePrivateStorage('command_source', true);
                        debugLog('Route command mode enabled, command:', pendingCommand);
                    }

                    initTerminal();
                }
            }

            if (pageName === 'users') {
                const savedUsersView = window.GmsPageRefresh.tabs.read('gms_users_view');
                if (window.agentAccessPanelIsOpen?.()) {
                    stopUsersAutoRefresh();
                    void startBackgroundTask(() => agentAccessReload());
                } else if (window.sdkConfigPanelIsOpen?.()) {
                    stopUsersAutoRefresh();
                    void startBackgroundTask(() => sdkConfigLoadSources());
                } else if ((savedUsersView === 'agent' || savedUsersView === 'sdk')
                        && typeof usersViewSwitch === 'function'
                        && (agentAccessIsAdmin() || state.elevated)) {
                    // F5 恢复「Agent 接入」/「SDK 配置」页签；非管理员不做
                    // 自动恢复，避免每次进入用户页都弹出交互式提权弹框。
                    await usersViewSwitch(savedUsersView);
                } else {
                    // 未提权时 loadUsersList 会等待交互式提权弹框，
                    // 不能阻塞页面初始化的完成语义：定时器立即启动，
                    // 加载（含提权流程）在后台继续，tick 内部有守卫。
                    window.GmsPageRefresh.tabs.commitMarkup(document.getElementById('users-view-tabs'), 'list');
                    void startBackgroundTask(() => loadUsersList(false, {signal}));
                    startUsersAutoRefresh();
                }
            } else {
                stopUsersAutoRefresh();
            }

            if (pageName === 'security-audit') {
                const savedAuditView = window.GmsPageRefresh.tabs.read('gms_audit_view');
                const view = ['outbox', 'disk'].includes(savedAuditView) && state.elevated
                    ? savedAuditView : 'logs';
                await switchSecurityAuditView(view);
            }
            if (pageName === 'devices') {
                if (!aoaViewIsOpen() && window.GmsPageRefresh.tabs.read('gms_devices_view') === 'aoa'
                        && typeof aoaViewToggle === 'function') {
                    await aoaViewToggle(true);
                } else {
                    window.GmsPageRefresh.tabs.commitMarkup(document.getElementById('devices-view-tabs'), aoaViewIsOpen() ? 'aoa' : 'list');
                    await loadDevicesManagement({signal});
                }
            } else {
                stopDevicesAutoRefresh();
            }
            if (pageName === 'reports') {
                await loadTestReports(typeof currentUserFilter !== 'undefined' ? currentUserFilter : false);
            } else if (typeof cleanupReportsPolling === 'function') {
                cleanupReportsPolling();
            }
            if (pageName === 'api-docs') {
                await loadApiDocs(false, signal);
            }
            if (pageName === 'test-suites') {
                await initTestSuiteBrowserPage(signal);
            }
            if (pageName === 'report-analysis') {
                initReportAnalysis();
                resumeReportAnalysisClock();
                window.GmsPageLifecycle.onDispose(pageName, pauseReportAnalysisClock);
            }
            if (pageName === 'apk-analysis') {
                if (typeof window.initApkAnalysisPage === 'function') await window.initApkAnalysisPage();
            }
            if (pageName === 'terminal' && terminalInitialized && terminal && window.gmsReadPrivateStorage('pending_terminal_command', true)) {
                window.GmsPageLifecycle.scopeFor(pageName).timeout(() => {
                    if (!signal.aborted && currentPage === 'terminal') terminal?.focus();
                }, 100);
            }
            if (pageName === 'desktop') {
                if (!await ensureTerminalElevation(false, '打开主机桌面', '主机桌面')) return;
                signal.throwIfAborted();
                await ensureDesktopInitialized();
            }
            if (pageName === 'websites') {
                await loadToolsList(signal);
            }
            if (pageName === 'tools') {
                await ut_loadToolsList();
            }
            if (pageName === 'agent' && typeof initAgentPage === 'function') {
                await initAgentPage();
            }
            if (pageName === 'notes' && typeof initNotesPage === 'function') {
                await initNotesPage();
            }
            await Promise.all(backgroundTasks);
        }

        function switchPage(pageName, event, options = {}) {
            if (event) {
                event.preventDefault();
            }
            pageName = resolveVisiblePage(pageName);
            // 页面切换时保留 VNC iframe 和终端 WebSocket，避免重复连接。
            const pageEl = document.getElementById(`page-${pageName}`);
            if (!pageEl) return;
            if (pageName !== 'agent' && typeof stopAgentPolling === 'function') stopAgentPolling();
            const initStyle = document.getElementById('page-init-style');
            if (initStyle) {
                initStyle.remove();
            }

            // 更新导航栏高亮
            document.querySelectorAll('.sidebar-item').forEach(item => {
                item.classList.remove('active');
            });
            const activeItem = document.querySelector(`[data-page="${pageName}"]`);
            if (activeItem) {
                activeItem.classList.add('active');
            }

            // 隐藏所有页面
            document.querySelectorAll('.page-content.active').forEach(el => el.classList.remove('active'));

            // 显示目标页面
            pageEl.classList.add('active');
            // Non-embedded pages already have their fixed layout in the shell.
            // data-init-state remains the independent business initialization status.
            if (!pageEl.querySelector('.embedded-frame-shell')) pageEl.dataset.layoutState = 'ready';
            ensureLazyFrameLoaded(pageName);
            window.GmsWorkspace?.setActivePage(pageName);
            window.GmsWorkspace?.update({origin_page: pageName}, {source: 'navigation', persist: !options.initial});
            window.GmsWorkspace?.postToFrame(pageName);
            if (document.readyState !== 'complete') {
                window.__shellPageSwitchedBeforeLoad = true;
            }

            // 清除DOM缓存，避免保留已隐藏页面的元素引用
            if (typeof clearDomCache === 'function') clearDomCache();

            currentPage = pageName;
            // 切离主机桌面时暂停后台 noVNC 帧更新，切回时立即恢复并刷新，保留会话免重连。
            if (typeof window.syncHostWorkspaceVisibility === 'function') {
                window.syncHostWorkspaceVisibility();
            }
            // 任何切页路径都要让 iframe 微前端页的 ←/→ 页签切换立即可用；
            // 首次加载未就绪时由 markLazyFrameReady 稍后补发。
            if (event?.target?.closest?.('.sidebar-item')) {
                focusSidebarNavigationTarget(pageName);
            } else {
                focusEmbeddedActiveTab(pageName);
            }

            // 保存当前页面。hash 参与刷新恢复，localStorage/cookie 用于首次无 hash 的回退。
            saveCurrentPageState(pageName, { updateHash: options.updateHash !== false });

            // 动态更新页面标题
            document.title = PAGE_TITLES[pageName] || 'GMS远程测试';
            if (options.initial) {
                runAfterAuthReady(() => {
                    if (currentPage === pageName && typeof recordSecurityPageView === 'function') recordSecurityPageView(pageName);
                });
            } else if (state.authReady && typeof recordSecurityPageView === 'function') {
                recordSecurityPageView(pageName);
            }

            // 刻意不返回初始化 Promise：完成/取消语义统一经
            // GmsPageLifecycle（ready/data-init-state）观察；部分页面的
            // 初始化包含交互式提权弹框，返回 Promise 会让
            // evaluate() 等调用方在用户完成提权前一直阻塞。
            initializePageSafely(pageName);
        }

        // 将 switchPage 导出到全局作用域，供外部脚本调用
        window.switchPage = switchPage;



