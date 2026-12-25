        // ==================== 知识空间 ====================
        const kbState = {
            initialized: false,
            initPromise: null,
            initSignal: null,
            policyImport: false,
            uploadDropBound: false,
            spaces: [],
            nodes: [],
            collapsedFolders: new Set(),
            treeSort: 'name-asc',
            treeBusy: false,
            currentSpace: '',
            currentParent: '',
            currentDocId: '',
            currentNodeId: '',
            treeFocus: 'doc',
            currentDoc: null,
            historyVersion: null,
            docGeneration: 0,
            pendingDoc: null,
            treeSpace: '',
            treeRequestGeneration: 0,
            spacesRequestGeneration: 0,
            renderedDocuments: new Map(),
            versionUploadId: '',
            uploadBusy: false,
            dirty: false,
            editing: false,
            draftPreview: false,
            draftImages: new Map(),
            saving: false,
            docsLoaded: false,
            docsRequestGeneration: 0,
        };

        async function kbFetch(url, {promptElevation = true, ...options} = {}, transport) {
            const needsElevation = url.startsWith('/api/knowledge/external/')
                || ((url === '/api/knowledge/upload' || url.endsWith('/versions/upload')) && kbState.policyImport);
            try {
                const result = await window.GmsApi.requestJson(url, {
                    credentials: 'same-origin', ...options, transport,
                    elevation: needsElevation && promptElevation ? '管理外部知识源' : undefined,
                });
                return result?.data !== undefined ? result.data : result;
            } catch (error) {
                if (error.elevationDeclined) error.message = '已取消管理员验证';
                else if (error.status === 403 && url.startsWith('/api/knowledge/external/')) {
                    error.message = '外部知识源管理需要管理员授权';
                }
                throw error;
            }
        }

        let kbSearchTimer = null;
        const kbDocsScope = window.gmsCreateRequestScope();

        function kbCancelSearch() {
            kbSearchTimer?.();
            kbSearchTimer = null;
            kbDocsScope.cancel('search');
        }

        async function initNotesPage() {
            window.GmsPageLifecycle.onDispose('notes', kbCancelPendingDocument);
            window.GmsPageLifecycle.onDispose('notes', kbCancelSearch);
            if (kbState.initialized) return kbInitializeData();
            kbState.initialized = true;
            const content = document.getElementById('kb-doc-content');
            const title = document.getElementById('kb-doc-title');
            const tags = document.getElementById('kb-doc-tags');
            content?.addEventListener('paste', kbPasteImages);
            [content, title, tags].forEach(el => { if (el) el.addEventListener('input', () => { if (kbState.editing) kbState.dirty = true; }); });
            window.GmsResources.listen(window, 'beforeunload', event => {
                if (kbState.editing && kbState.dirty) { event.preventDefault(); event.returnValue = ''; }
            });
            const more = document.querySelector('[data-kb-more-menu]');
            document.querySelector('[data-kb-info-toggle]')?.addEventListener('click', () => {
                const info = document.getElementById('kb-side-info');
                if (info) kbSetDetailsExpanded(info.hidden);
            });
            more?.addEventListener('click', event => {
                if (event.target.closest('button, a')) more.open = false;
            });
            window.GmsResources.listen(document, 'click', event => {
                if (more?.open && !more.contains(event.target)) more.open = false;
            });
            more?.addEventListener('keydown', event => {
                if (event.key === 'Escape' && more.open) {
                    event.preventDefault();
                    event.stopPropagation();
                    more.open = false;
                    more.querySelector('summary')?.focus();
                }
            });
            kbBindTreeActions();
            kbInitExternalSources();
            return kbInitializeData();
        }

        function kbInitializeData() {
            const signal = window.GmsPageLifecycle.signalFor('notes');
            if (kbState.initPromise && !kbState.initSignal?.aborted) return kbState.initPromise;
            kbState.initSignal = signal;
            const pending = kbRefreshAll(signal);
            kbState.initPromise = pending;
            pending.catch(() => {
                if (kbState.initPromise === pending) kbState.initPromise = null;
            });
            return pending;
        }


        async function kbRefreshAll(signal = window.GmsPageLifecycle.signalFor('notes')) {
            await kbLoadSpaces(signal);
            signal?.throwIfAborted();
            await Promise.all([kbLoadTree(signal), kbLoadDocs(signal)]);
            signal?.throwIfAborted();
        }

        function kbCanManageSpace() {
            const space = kbState.spaces.find(space => space.space_id === kbState.currentSpace);
            return Boolean(space && (space.visibility === 'public' || space.space_id === 'public_knowledge'
                ? space.can_manage === true : space.can_manage !== false));
        }

        function kbCanManageDocument(doc = kbState.currentDoc) {
            if (!doc) return false;
            return doc.visibility === 'public' || doc.space_id === 'public_knowledge'
                ? doc.can_manage === true : doc.can_manage !== false;
        }

        function kbSyncNavSelection() {
            const canManage = kbCanManageSpace();
            for (const action of ['kbNewFolder', 'kbNewDoc', 'kbOpenUpload']) {
                const button = document.querySelector('#page-notes .kb-layout [data-click="' + action + '"]');
                if (button) button.hidden = !canManage;
            }
            const notice = document.querySelector('#page-notes [data-kb-space-readonly]');
            if (notice) {
                const space = kbState.spaces.find(item => item.space_id === kbState.currentSpace);
                notice.hidden = canManage || !space;
            }
            const pending = kbState.pendingDoc;
            const selectedDoc = pending?.docId || kbState.currentDocId;
            const folderFocused = !selectedDoc || kbState.treeFocus === 'folder';
            for (const button of document.querySelectorAll('#page-notes .kb-nav-button[data-click]')) {
                const action = button.dataset.click;
                const id = button.dataset.a0 || '';
                const isDoc = action === 'kbOpenDoc';
                const selected = isDoc ? !folderFocused && id === selectedDoc
                    : action === 'kbSelectSpace' ? id === kbState.currentSpace
                    : folderFocused && id === kbState.currentParent;
                button.classList.toggle('is-selected', selected);
                if (isDoc) {
                    const loading = Boolean(pending && id === pending.docId);
                    button.classList.toggle('is-loading', loading);
                    if (loading) button.setAttribute('aria-busy', 'true');
                    else button.removeAttribute('aria-busy');
                    if (selected && !loading) button.setAttribute('aria-current', 'true');
                    else button.removeAttribute('aria-current');
                }
            }
            const panel = document.getElementById('kb-editor')?.closest('.ui-workspace-panel');
            if (panel) {
                panel.inert = Boolean(pending || kbState.saving);
                if (pending || kbState.saving) panel.setAttribute('aria-busy', 'true');
                else panel.removeAttribute('aria-busy');
            }
        }

        function kbCancelPendingDocument() {
            const pending = kbState.pendingDoc;
            if (!pending) return;
            kbState.pendingDoc = null;
            pending.controller.abort();
            kbSyncNavSelection();
        }

        async function kbLoadSpaces(signal = window.GmsPageLifecycle.signalFor('notes')) {
            const generation = ++kbState.spacesRequestGeneration;
            const data = await kbFetch('/api/knowledge/spaces', {signal});
            signal?.throwIfAborted();
            if (generation !== kbState.spacesRequestGeneration) return;
            kbState.spaces = data.spaces || [];
            if (!kbState.spaces.some(s => s.space_id === kbState.currentSpace)) {
                kbState.currentSpace = kbState.spaces.find(s => s.space_id === data.default_space_id)?.space_id || '';
            }
            const box = document.getElementById('kb-space-list');
            if (!box) return;
            box.innerHTML = kbState.spaces.map(sp => `
                <div class="kb-space-row ui-sidebar-row">
                    <button class="btn-xs kb-nav-button ui-sidebar-entry${sp.space_id === kbState.currentSpace ? ' is-selected' : ''}" data-click="kbSelectSpace" data-a0="${escapeHtml(sp.space_id)}">
                        <span class="kb-nav-label ui-sidebar-label" title="${escapeHtml(sp.name)}">${escapeHtml(sp.name)}</span><span class="kb-nav-count">(${Number(sp.doc_count) || 0})</span>
                    </button>
                    <button type="button" class="btn-xs ui-icon-button ui-icon-button--dense btn-danger-quiet kb-folder-delete" data-click="kbDeleteSpace" data-a0="${escapeHtml(sp.space_id)}" aria-label="${kbIsPublicSpace(sp) ? '清空公共知识库' : '删除知识库：' + escapeHtml(sp.name)}" title="${kbCanDeleteSpace(sp) ? (kbIsPublicSpace(sp) ? '清空公共知识库' : '删除知识库') : '无删除权限：公共知识库仅管理员可修改'}"${kbCanDeleteSpace(sp) ? '' : ' disabled'}><svg class="ui-icon" aria-hidden="true" focusable="false"><use href="/static/icons/ui.svg#trash"></use></svg></button>
                </div>
            `).join('');
            kbSyncNavSelection();
        }

        async function kbLoadTree(signal = window.GmsPageLifecycle.signalFor('notes')) {
            const space = kbState.currentSpace;
            const requestGeneration = ++kbState.treeRequestGeneration;
            const data = space ? await kbFetch('/api/knowledge/tree?space_id=' + encodeURIComponent(space), {signal}) : {nodes: []};
            signal?.throwIfAborted();
            if (requestGeneration !== kbState.treeRequestGeneration || space !== kbState.currentSpace) return;
            kbState.treeSpace = space;
            kbState.nodes = data.nodes || [];
            kbRenderTree();
        }

        function kbDocumentName(doc) {
            return doc.source_file || doc.title || '无标题';
        }

        function kbDocumentNameMarkup(doc) {
            const name = kbDocumentName(doc);
            const suffix = doc.source_file && name.match(/\.[^./\\\s]+$/u);
            if (!suffix || suffix.index === 0) return escapeHtml(name);
            return '<span class="kb-file-name"><span class="kb-file-stem">'
                + escapeHtml(name.slice(0, suffix.index)) + '</span><span class="kb-file-suffix">'
                + escapeHtml(suffix[0]) + '</span></span>';
        }

        function kbRenderTree() {
            const tree = document.getElementById('kb-tree');
            if (!tree) return;
            const scroll = tree.scrollTop;
            const canManage = kbCanManageSpace();
            const children = Object.create(null);
            kbState.nodes.forEach(n => {
                const pid = n.parent_id || '';
                (children[pid] = children[pid] || []).push(n);
            });
            // Count authorized document nodes from the complete tree, not visible rows
            // or immediate child counts. Cache subtree totals for this render only.
            const docCounts = new Map();
            function countDocs(pid) {
                if (docCounts.has(pid)) return docCounts.get(pid);
                const count = (children[pid] || []).reduce((total, node) =>
                    total + (node.type === 'folder' ? countDocs(node.node_id)
                        : node.type === 'doc' && node.doc_id ? 1 : 0), 0);
                docCounts.set(pid, count);
                return count;
            }
            const [field, direction] = kbState.treeSort.split('-');
            const collator = new Intl.Collator('zh-CN', {numeric:true, sensitivity:'base'});
            const compare = (a, b) => {
                if (a.type !== b.type) return a.type === 'folder' ? -1 : 1;
                const nameOrder = collator.compare(kbDocumentName(a), kbDocumentName(b));
                const delta = field === 'name' ? nameOrder
                    : (parseTimestampMillis(a[field + '_at']) || 0) - (parseTimestampMillis(b[field + '_at']) || 0);
                return (direction === 'desc' ? -delta : delta) || nameOrder || a.node_id.localeCompare(b.node_id);
            };
            const selectedDoc = kbState.pendingDoc?.docId || kbState.currentDocId;
            const folderFocused = !selectedDoc || kbState.treeFocus === 'folder';
            function render(pid, depth) {
                const siblings = children[pid] || [];
                if (field !== 'manual') siblings.sort(compare);
                return siblings.map(n => {
                    const isDoc = n.type === 'doc';
                    const active = isDoc
                        ? (!folderFocused && n.doc_id === selectedDoc)
                        : (folderFocused && n.node_id === kbState.currentParent);
                    const click = isDoc ? 'kbOpenDoc' : 'kbSelectFolder';
                    const clickArg = isDoc ? escapeHtml(n.doc_id) : escapeHtml(n.node_id);
                    const id = escapeHtml(n.node_id);
                    const expanded = !kbState.collapsedFolders.has(n.node_id);
                    return `
                        <div class="kb-tree-node">
                            <div class="kb-tree-row ui-sidebar-row" data-kb-node="${id}" style="--kb-indent:${Math.min(depth * 14, 56)}px">
                                ${isDoc ? '' : `<button type="button" class="btn-xs ui-icon-button ui-icon-button--dense kb-folder-toggle" data-kb-toggle="${id}" aria-expanded="${expanded}" aria-controls="kb-children-${id}" aria-label="${expanded ? '折叠' : '展开'}目录：${escapeHtml(n.title)}"><svg class="ui-icon" aria-hidden="true" focusable="false"><use href="/static/icons/ui.svg#play"></use></svg></button>`}
                                <button type="button" class="btn-xs kb-nav-button ui-sidebar-entry kb-nav-node${active ? ' is-selected' : ''}" draggable="${canManage && field === 'manual'}" data-click="${click}" data-a0="${clickArg}">
                                    <span aria-hidden="true">${isDoc ? '📄' : '📁'}</span><span class="kb-nav-label ui-sidebar-label" title="${escapeHtml(kbDocumentName(n))}">${kbDocumentNameMarkup(n)}</span>
                                    ${isDoc ? '' : `<span class="kb-nav-count" title="含子目录的文档总数">(${countDocs(n.node_id)})</span>`}
                                </button>
                                ${isDoc || !canManage ? '' : `<button type="button" class="btn-xs ui-icon-button ui-icon-button--dense btn-danger-quiet kb-folder-delete" data-kb-delete="${id}" aria-label="删除目录：${escapeHtml(n.title)}" title="删除目录"><svg class="ui-icon" aria-hidden="true" focusable="false"><use href="/static/icons/ui.svg#trash"></use></svg></button>`}
                            </div>
                            ${isDoc ? '' : `<div id="kb-children-${id}" class="kb-tree-children"${expanded ? '' : ' hidden'}>${render(n.node_id, depth + 1)}</div>`}
                        </div>
                    `;
                }).join('');
            }
            tree.innerHTML = `<button class="btn-xs kb-nav-button ui-sidebar-entry${folderFocused && !kbState.currentParent ? ' is-selected' : ''}" data-click="kbSelectFolder" data-a0="">全部文档</button>` + (render('', 0) || '<div class="ui-empty-state ui-sidebar-empty" data-ui-type-size="body">暂无目录</div>');
            tree.scrollTop = scroll;
            kbSyncNavSelection();
        }

        function kbToggleFolder(nodeId, expanded = kbState.collapsedFolders.has(nodeId)) {
            const node = kbState.nodes.find(n => n.node_id === nodeId && n.type === 'folder');
            if (!node) return;
            if (expanded) kbState.collapsedFolders.delete(nodeId);
            else kbState.collapsedFolders.add(nodeId);
            const toggle = document.querySelector('#kb-tree [data-kb-toggle="' + CSS.escape(nodeId) + '"]');
            const children = document.getElementById('kb-children-' + nodeId);
            if (children) children.hidden = !expanded;
            if (toggle) {
                toggle.setAttribute('aria-expanded', String(expanded));
                toggle.setAttribute('aria-label', (expanded ? '折叠' : '展开') + '目录：' + node.title);
            }
        }

        async function kbDeleteFolder(nodeId) {
            if (!kbCanManageSpace() || kbState.treeBusy || kbState.saving || kbState.uploadBusy || kbState.pendingDoc) return;
            const folder = kbState.nodes.find(n => n.node_id === nodeId && n.type === 'folder');
            if (!folder) return;
            const descendants = new Set([nodeId]);
            const queue = [nodeId];
            for (let i = 0; i < queue.length; i++) {
                for (const node of kbState.nodes) {
                    if (node.parent_id === queue[i] && !descendants.has(node.node_id)) {
                        descendants.add(node.node_id);
                        queue.push(node.node_id);
                    }
                }
            }
            const docs = kbState.nodes.filter(n => descendants.has(n.node_id) && n.doc_id);
            const space = kbState.currentSpace;
            kbState.treeBusy = true;
            try {
                if (descendants.has(kbState.currentNodeId) && !await kbConfirmDiscard()) return;
                if (!await showConfirmDialog('删除目录', {
                    confirmLabel: '删除目录',
                    sections: [{fields: [
                        {label: '目录', value: folder.title, fullWidth: true},
                        {label: '已加载文档', value: docs.length + ' 篇'},
                    ]}],
                    risks: ['同时删除其全部子目录、文档、附件及历史版本。', '此操作不可恢复。'],
                })) return;
                if (space !== kbState.currentSpace || kbState.saving || kbState.uploadBusy || kbState.pendingDoc) return;
                await kbFetch('/api/knowledge/nodes/' + encodeURIComponent(nodeId), {method:'DELETE'});
                for (const id of descendants) kbState.collapsedFolders.delete(id);
                for (const doc of docs) kbState.renderedDocuments.delete(doc.doc_id);
                if (descendants.has(kbState.currentParent)) kbState.currentParent = folder.parent_id || '';
                if (descendants.has(kbState.currentNodeId)) kbClearEditor();
                await kbRefreshAll();
                showToast('目录已删除', 'success');
            } catch (error) { showToast('删除目录失败：' + error.message, 'error'); }
            finally { kbState.treeBusy = false; }
        }

        function kbBindTreeActions() {
            const tree = document.getElementById('kb-tree');
            const sort = document.getElementById('kb-tree-sort');
            if (!tree || !sort) return;
            let source = '', marked = null;
            const clear = () => {
                marked?.classList.remove('kb-drop-before', 'kb-drop-after');
                marked = null;
            };
            const stop = () => { source = ''; clear(); };
            const rowOf = event => event.target.closest?.('.kb-tree-row');
            const canDrop = row => {
                const node = kbState.nodes.find(n => n.node_id === source);
                const target = kbState.nodes.find(n => n.node_id === row?.dataset.kbNode);
                return kbCanManageSpace() && kbState.treeSort === 'manual' && !kbState.treeBusy && node && target &&
                    node !== target && (node.parent_id || '') === (target.parent_id || '');
            };
            const positionOf = (event, row) => event.clientY < row.getBoundingClientRect().top + row.offsetHeight / 2 ? 'before' : 'after';
            sort.addEventListener('change', () => {
                stop();
                kbState.treeSort = sort.value;
                const title = '目录排序：' + sort.selectedOptions[0].textContent;
                sort.title = title;
                sort.parentElement.title = title;
                if (kbState.treeSpace === kbState.currentSpace) kbRenderTree();
            });
            tree.addEventListener('click', event => {
                const toggle = event.target.closest?.('[data-kb-toggle]');
                const remove = event.target.closest?.('[data-kb-delete]');
                if (toggle) kbToggleFolder(toggle.dataset.kbToggle);
                if (remove) void kbDeleteFolder(remove.dataset.kbDelete);
            });
            tree.addEventListener('dragstart', event => {
                const row = rowOf(event);
                if (!kbCanManageSpace() || !row || kbState.treeBusy || kbState.treeSort !== 'manual' || !event.target.matches('[draggable="true"]')) {
                    event.preventDefault(); return;
                }
                source = row.dataset.kbNode;
                event.dataTransfer.setData('text/plain', source);
                event.dataTransfer.effectAllowed = 'move';
            });
            tree.addEventListener('dragover', event => {
                const row = rowOf(event);
                clear();
                if (!canDrop(row)) return;
                event.preventDefault();
                event.dataTransfer.dropEffect = 'move';
                marked = row;
                row.classList.add('kb-drop-' + positionOf(event, row));
            });
            tree.addEventListener('dragleave', event => { if (!tree.contains(event.relatedTarget)) clear(); });
            tree.addEventListener('dragend', stop);
            tree.addEventListener('drop', async event => {
                const row = rowOf(event);
                if (!canDrop(row)) { stop(); return; }
                event.preventDefault();
                const node = kbState.nodes.find(n => n.node_id === source);
                const target = row.dataset.kbNode;
                const position = positionOf(event, row);
                stop();
                kbState.treeBusy = true;
                try {
                    await kbFetch('/api/knowledge/nodes/' + encodeURIComponent(node.node_id) + '/move', {
                        method: 'POST', headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({parent_id: node.parent_id || '', relative_to: target, position})
                    });
                    await kbLoadTree();
                } catch (error) { showToast('排序失败：' + error.message, 'error'); }
                finally { kbState.treeBusy = false; }
            });
        }

        async function kbLoadDocs(parentSignal = window.GmsPageLifecycle.signalFor('notes')) {
            kbSearchTimer?.();
            kbSearchTimer = null;
            const signal = kbDocsScope.begin('search', parentSignal);
            try { return await kbLoadDocsRequest(signal); }
            finally { kbDocsScope.finish('search', signal); }
        }

        async function kbLoadDocsRequest(signal) {
            signal.throwIfAborted();
            const box = document.getElementById('kb-doc-list');
            const requestGeneration = ++kbState.docsRequestGeneration;
            const tree = document.getElementById('kb-tree');
            const q = (document.getElementById('kb-search-input')?.value || '').trim();
            if (box) box.hidden = !q;
            if (tree) tree.hidden = !!q;
            if (!q) {
                kbState.docsLoaded = false;
                box?.replaceChildren();
                box?.removeAttribute('aria-busy');
                return;
            }
            const hadRenderedDocs = kbState.docsLoaded;
            if (box) {
                box.setAttribute('aria-busy', 'true');
                if (!hadRenderedDocs) {
                    box.innerHTML = '<div class="ui-empty-state">加载中...</div>';
                }
            }
            const params = new URLSearchParams({q});
            const url = '/api/knowledge/search?' + params.toString();
            try {
                const data = await kbFetch(url, {signal});
                signal?.throwIfAborted();
                if (requestGeneration !== kbState.docsRequestGeneration) return;
                const docs = data.docs || data.items || [];
                if (!box) return;
                if (!docs.length) {
                    box.innerHTML = '<div class="ui-empty-state ui-sidebar-empty">暂无文档</div>';
                    kbState.docsLoaded = true;
                    return;
                }
                box.innerHTML = docs.map(doc => `
                    <button type="button" class="btn-xs kb-nav-button ui-sidebar-entry kb-nav-node${doc.doc_id === kbState.currentDocId ? ' is-selected' : ''}" data-doc-id="${escapeHtml(doc.doc_id)}" data-click="kbOpenDoc" data-a0="${escapeHtml(doc.doc_id)}">
                        <span aria-hidden="true">📄</span><span class="kb-nav-label ui-sidebar-label" title="${escapeHtml(kbDocumentName(doc))}">${kbDocumentNameMarkup(doc)}</span>
                    </button>
                `).join('');
                kbState.docsLoaded = true;
                kbSyncNavSelection();
            } catch (error) {
                if (isApiRequestCancelled(error, signal)) throw error;
                if (requestGeneration !== kbState.docsRequestGeneration) return;
                if (hadRenderedDocs) showToast('文档列表刷新失败: ' + error.message, 'error');
                else if (box) box.innerHTML = `<div class="ui-empty-state is-error">加载失败: ${escapeHtml(error.message)}</div>`;
            } finally {
                if (requestGeneration === kbState.docsRequestGeneration) {
                    box?.setAttribute('aria-busy', 'false');
                }
            }
        }

        function kbIsPublicSpace(space) {
            return space?.space_id === 'public_knowledge' || space?.visibility === 'public';
        }

        function kbCanDeleteSpace(space) {
            return Boolean(space && (kbIsPublicSpace(space)
                ? space.can_manage === true : space.can_manage !== false));
        }

        async function kbDeleteSpace(spaceId) {
            const space = kbState.spaces.find(item => item.space_id === spaceId);
            if (!kbCanDeleteSpace(space) || kbState.treeBusy || kbState.saving || kbState.uploadBusy || kbState.pendingDoc) return;
            const selected = kbState.currentSpace === spaceId;
            const shared = kbIsPublicSpace(space);
            kbState.treeBusy = true;
            try {
                if (selected && !await kbConfirmDiscard()) return;
                const action = shared ? '清空公共知识库' : '删除知识库';
                if (!await showConfirmDialog(action, {
                    confirmLabel: shared ? '清空知识库' : '删除知识库',
                    sections: [{fields: [
                        {label: '知识库', value: space.name || action, fullWidth: true},
                        {label: '当前文档', value: (Number(space.doc_count) || 0) + ' 篇'},
                    ]}],
                    message: shared ? '系统公共知识库入口会保留。' : '',
                    risks: [
                        ...(shared ? ['所有用户将无法再访问其中的内容。'] : []),
                        '将同时删除其中的所有目录、文档、附件和历史版本。',
                        '此操作不可恢复。',
                    ],
                })) return;
                if (!kbCanDeleteSpace(kbState.spaces.find(item => item.space_id === spaceId)) ||
                    kbState.saving || kbState.uploadBusy || kbState.pendingDoc) return;
                await kbFetch('/api/knowledge/spaces/' + encodeURIComponent(spaceId), {method:'DELETE'});
                if (shared) space.doc_count = 0;
                else kbState.spaces = kbState.spaces.filter(item => item.space_id !== spaceId);
                kbState.renderedDocuments.clear();
                if (selected) {
                    kbState.currentSpace = shared ? spaceId : '';
                    kbState.currentParent = '';
                    kbState.treeSpace = '';
                    kbState.treeRequestGeneration++;
                    kbState.docsRequestGeneration++;
                    kbState.collapsedFolders.clear();
                    kbState.nodes = [];
                    document.getElementById('kb-tree')?.replaceChildren();
                    document.getElementById('kb-doc-list')?.replaceChildren();
                    document.getElementById('kb-search-input').value = '';
                    kbClearEditor();
                }
                await kbRefreshAll();
                showToast(shared ? '公共知识库已清空' : '知识库已删除', 'success');
            } catch (error) {
                showToast('删除或刷新知识库失败：' + error.message, 'error');
            } finally {
                kbState.treeBusy = false;
            }
        }

        async function kbSelectSpace(spaceId) {
            if (kbState.saving || kbState.treeBusy || !await kbConfirmDiscard()) return;
            const next = spaceId || '';
            if (next !== kbState.currentSpace) {
                kbState.treeRequestGeneration++;
                kbState.treeSpace = '';
                document.getElementById('kb-tree').replaceChildren();
            }
            kbState.currentSpace = next;
            document.getElementById('kb-search-input').value = '';
            kbState.currentParent = '';
            kbState.currentDocId = '';
            kbClearEditor();
            await kbRefreshAll();
        }

        function kbSelectFolder(nodeId) {
            if (kbState.treeBusy) return;
            kbState.currentParent = nodeId || '';
            kbState.treeFocus = 'folder';
            if (nodeId) kbToggleFolder(nodeId, true);
            kbSyncNavSelection();
            if (kbState.treeSpace !== kbState.currentSpace) kbLoadTree();
            if (document.getElementById('kb-search-input')?.value.trim()) kbSearch();
        }

        const KB_IMAGE_TYPES = {'image/png':'png', 'image/jpeg':'jpg', 'image/gif':'gif', 'image/webp':'webp'};
        const KB_IMAGE_LIMIT = 8 * 1024 * 1024;
        function kbClearDraftImages() {
            for (const item of kbState.draftImages.values()) URL.revokeObjectURL(item.url);
            kbState.draftImages.clear();
        }
        function kbPasteImages(event) {
            if (!kbState.editing || kbState.saving || kbState.draftPreview || kbState.currentDoc?.read_only) return;
            const files = Array.from(event.clipboardData?.items || [])
                .filter(item => item.kind === 'file' && item.type.startsWith('image/'))
                .map(item => item.getAsFile()).filter(Boolean);
            if (!files.length) return;
            event.preventDefault();
            const editor = event.currentTarget;
            let total = Array.from(kbState.draftImages.values()).reduce((sum, item) => sum + item.file.size, 0);
            if (files.some(file => !KB_IMAGE_TYPES[file.type] || file.size > KB_IMAGE_LIMIT) ||
                total + files.reduce((sum, file) => sum + file.size, 0) > KB_IMAGE_LIMIT * 2 ||
                files.length + kbState.draftImages.size > 32) {
                showToast('仅支持 PNG/JPEG/GIF/WebP，单张不超过 8 MB，本次合计不超过 16 MB', 'warning');
                return;
            }
            const snippets = files.map(file => {
                const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
                const name = 'paste-' + id + '.' + KB_IMAGE_TYPES[file.type];
                kbState.draftImages.set(name, {file, url: URL.createObjectURL(file)});
                return '![图片](' + name + ')';
            });
            editor.setRangeText(snippets.join('\n'), editor.selectionStart, editor.selectionEnd, 'end');
            editor.dispatchEvent(new Event('input', {bubbles: true}));
        }
        function kbImagePayload(name, file) {
            return new Promise((resolve, reject) => {
                const reader = new FileReader();
                reader.onload = () => resolve({name, data: String(reader.result).split(',', 2)[1]});
                reader.onerror = () => reject(new Error('读取粘贴图片失败'));
                reader.readAsDataURL(file);
            });
        }

        function kbApplyDocumentMode(doc, version = null, edit = false) {
            kbClearDraftImages();
            // Preserve the read-only boundary even when a stale API payload
            // predates the explicit read_only field.
            if (doc && (doc.source_file || doc.original_attachment_id ||
                (doc.tags || []).includes('external-policy-ai-approved'))) {
                doc = {...doc, read_only: true};
            }
            kbState.currentDoc = doc;
            kbState.historyVersion = version;
            const canManage = kbCanManageDocument(doc);
            const readonly = Boolean(doc && (doc.read_only || version || !canManage));
            const imported = Boolean(doc?.read_only);
            const editing = !readonly && Boolean(doc && edit);
            const reading = Boolean(doc) && !editing;
            kbState.editing = editing;
            kbState.draftPreview = false;
            const root = document.getElementById('kb-editor');
            const editor = document.getElementById('kb-doc-content');
            const preview = document.getElementById('kb-doc-preview');
            const title = document.getElementById('kb-doc-title');
            const tags = document.getElementById('kb-doc-tags');
            const shown = version || doc || {};
            title.value = shown.title || '';
            title.readOnly = !editing;
            title.hidden = !editing;
            const titleText = root.querySelector('[data-kb-title-text]');
            titleText.hidden = editing;
            titleText.innerHTML = doc ? kbDocumentNameMarkup(shown) : '';
            titleText.title = doc ? kbDocumentName(shown) : '';
            tags.readOnly = !editing;
            tags.value = (doc?.tags || []).join(', ');
            editor.readOnly = !editing;
            editor.hidden = !editing;
            editor.value = editing ? String(shown.content_md || shown.raw_content || '') : '';
            preview.hidden = editing;
            preview.replaceChildren();
            if (reading) {
                const text = String(shown.content_md || shown.raw_content || '');
                kbMountReadonlyDocument(preview, doc, version, text);
                preview.scrollTop = 0;
            } else if (!doc) {
                const empty = document.createElement('div');
                empty.className = 'ui-empty-state';
                empty.textContent = '选择或新建一篇文档。';
                preview.append(empty);
            }
            kbRenderOutline(preview, reading, shown.title, shown.pdf_bookmarks);
            root.querySelector('[data-click="kbSaveDoc"]').hidden = !editing;
            root.querySelector('[data-click="kbStartEdit"]').hidden = !reading || readonly;
            root.querySelector('[data-click="kbCancelEdit"]').hidden = !editing;
            const draft = root.querySelector('[data-click="kbToggleDraftPreview"]');
            draft.hidden = !editing;
            draft.textContent = '预览';
            root.querySelector('[data-click="kbCopyMarkdown"]').hidden = !reading;
            root.querySelector('[data-click="kbDownloadMarkdown"]').hidden = !reading;
            root.querySelector('[data-click="kbEditMetadata"]').hidden = !canManage || !imported || Boolean(version);
            root.querySelector('[data-click="kbOpenVersionUpload"]').hidden = !canManage || !imported || Boolean(version);
            root.querySelector('[data-click="kbReturnCurrent"]').hidden = !version;
            root.querySelector('[data-click="kbDeleteCurrent"]').hidden = !canManage || !doc || Boolean(version) || editing;
            const original = root.querySelector('[data-kb-original]');
            const attachment = shown.original_attachment_id;
            original.hidden = !attachment;
            original.removeAttribute('href');
            const originalPreview = root.querySelector('[data-kb-original-preview]');
            originalPreview.hidden = true;
            originalPreview.removeAttribute('href');
            if (attachment && doc?.doc_id) {
                original.href = kbOriginalUrl(doc.doc_id, attachment);
                if (/\.pdf$/i.test(shown.source_file || '')) {
                    originalPreview.href = original.href + '?preview=true';
                    originalPreview.hidden = false;
                }
            }
            kbUpdateDocumentStatus();
        }

        function kbUpdateDocumentStatus() {
            const status = document.querySelector('[data-kb-doc-status]');
            if (!status) return;
            const doc = kbState.currentDoc;
            status.hidden = !doc;
            if (!doc) {
                status.textContent = '';
                status.removeAttribute('title');
                return;
            }
            const version = kbState.historyVersion;
            const publicDoc = doc.visibility === 'public' || doc.space_id === 'public_knowledge';
            const readOnly = !kbCanManageDocument(doc) || doc.read_only;
            const detail = version ? '历史版本 v' + version.version_no + ' · 正文只读'
                : !kbCanManageDocument(doc) ? (publicDoc ? '公共知识库 · 只读' : '文档 · 只读')
                : doc.read_only ? (doc.original_sha256 ? '导入文档 · 正文只读' : '导入文档 · 正文只读 · 原件版本待核验')
                : '自建文档 · ' + (kbState.editing ? (kbState.draftPreview ? '编辑预览' : '编辑模式') : '阅读模式');
            status.textContent = version ? 'v' + version.version_no + ' · 只读'
                : readOnly ? (publicDoc ? '公共 · 只读' : '只读')
                : kbState.editing ? (kbState.draftPreview ? '预览' : '编辑中') : '阅读';
            status.title = detail;
            status.setAttribute('aria-label', detail);
        }

        function kbConfirmDiscard() {
            return kbState.editing && kbState.dirty
                ? showConfirmDialog('未保存的修改', '当前文档存在未保存的修改，是否放弃？')
                : Promise.resolve(true);
        }

        function kbStartEdit() {
            if (kbState.editing || kbState.saving || kbState.pendingDoc || !kbState.currentDoc || !kbCanManageDocument() || kbState.currentDoc.read_only || kbState.historyVersion) return;
            kbApplyDocumentMode(kbState.currentDoc, null, true);
            kbState.dirty = false;
            document.getElementById('kb-doc-content').focus();
        }

        async function kbCancelEdit() {
            if (!kbState.editing || kbState.saving || !await kbConfirmDiscard()) return;
            kbApplyDocumentMode(kbState.currentDoc);
            kbState.dirty = false;
        }

        function kbToggleDraftPreview() {
            if (!kbState.editing || kbState.saving) return;
            const editor = document.getElementById('kb-doc-content');
            const preview = document.getElementById('kb-doc-preview');
            const title = document.getElementById('kb-doc-title').value;
            kbState.draftPreview = !kbState.draftPreview;
            editor.hidden = kbState.draftPreview;
            preview.hidden = !kbState.draftPreview;
            if (kbState.draftPreview) {
                GmsMarkdown.mount(preview, editor.value, 'document', {
                    resolveResource: kbDocumentResourceResolver(kbState.currentDoc, null)
                });
                kbRenderOutline(preview, true, title);
                preview.scrollTop = 0;
            } else {
                preview.replaceChildren();
                kbRenderOutline(preview, false, title);
                editor.focus();
            }
            document.querySelector('#kb-editor [data-click="kbToggleDraftPreview"]').textContent = kbState.draftPreview ? '继续编辑' : '预览';
            kbUpdateDocumentStatus();
        }

        function kbReadableMarkdown(shown) {
            const text = String(shown.content_md || shown.raw_content || '');
            if (!/\.pdf$/i.test(shown.source_file || '')) return text;
            let fence = null;
            return text.split('\n').filter(line => {
                const marker = line.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
                if (marker) {
                    if (!fence) fence = marker[1];
                    else if (marker[1][0] === fence[0] && marker[1].length >= fence.length && !marker[2].trim()) fence = null;
                    return true;
                }
                return fence || !/^## PDF 第 \d+ 页\s*$/.test(line);
            }).join('\n').trim();
        }

        async function kbCopyMarkdown() {
            const shown = kbState.historyVersion || kbState.currentDoc;
            if (!shown || kbState.editing) return;
            await copyTextToClipboard(kbReadableMarkdown(shown));
            showToast('Markdown 已复制', 'success');
        }

        function kbDownloadMarkdown() {
            const shown = kbState.historyVersion || kbState.currentDoc;
            if (!shown || kbState.editing) return;
            const blob = new Blob([kbReadableMarkdown(shown)], {type: 'text/markdown;charset=utf-8'});
            const url = URL.createObjectURL(blob);
            const link = document.createElement('a');
            link.href = url;
            link.download = String(shown.title || '文档').replace(/[\\/:*?"<>|\x00-\x1f]/g, '_').slice(0, 120) + '.md';
            document.body.append(link);
            link.click();
            link.remove();
            window.GmsResources.timeout(() => URL.revokeObjectURL(url), 1000);
        }

        function kbMountReadonlyDocument(preview, doc, version, text) {
            // Only reuse a rendered tree after a fresh, authorized GET confirms
            // the exact revision, content and resource mapping. Keep memory bounded.
            const key = !version && doc?.doc_id && doc.current_revision && GmsMarkdown.available()
                ? doc.doc_id : '';
            const signature = key ? JSON.stringify([
                doc.current_revision, doc.title, doc.original_attachment_id,
                (doc.attachments || []).map(a => [a.attachment_id, a.original_name]),
                (doc.bundle_assets || []).map(a => [a.path, a.image, a.pdf])
            ]) : '';
            const cache = kbState.renderedDocuments;
            const cached = key ? cache.get(key) : null;
            if (cached && cached.signature === signature && cached.text === text) {
                cache.delete(key);
                cache.set(key, cached);
                preview.replaceChildren(cached.root);
                return;
            }
            GmsMarkdown.mount(preview, text, 'document', {
                resolveResource: kbDocumentResourceResolver(doc, version)
            });
            if (/\.pdf$/i.test((version || doc)?.source_file || '')) {
                preview.firstElementChild?.classList.add('kb-pdf-document');
                // Physical page boundaries remain in stored Markdown and evidence
                // offsets, but must not interrupt reading or become outline chapters.
                for (const node of preview.querySelectorAll('h2')) {
                    if (/^PDF 第 \d+ 页$/.test(node.textContent.trim())) {
                        node.classList.add('kb-pdf-page-marker');
                        node.setAttribute('aria-hidden', 'true');
                    }
                }
            }
            if (!key) return;
            cache.delete(key);
            const limit = 350000;
            if (text.length > limit || !preview.firstElementChild) return;
            cache.set(key, {signature, text, root: preview.firstElementChild});
            let size = Array.from(cache.values()).reduce((sum, entry) => sum + entry.text.length, 0);
            while (cache.size > 3 || size > limit) {
                const oldest = cache.keys().next().value;
                size -= cache.get(oldest).text.length;
                cache.delete(oldest);
            }
        }

        function kbDocumentResourceResolver(doc, version) {
            // Package resources are bound to the original archive of each version.
            // Legacy historical documents must not resolve current attachments.
            const shown = version || doc || {};
            const bundleAssets = new Map((shown.bundle_assets || []).map(asset => [asset.path, asset]));
            const attachments = shown.attachments || [];
            const drafts = !version && kbState.editing ? kbState.draftImages : new Map();
            const names = new Map();
            for (const attachment of attachments) {
                const name = attachment.original_name;
                if (name) names.set(name, names.has(name) ? null : attachment);
            }
            return reference => {
                let name;
                try { name = decodeURIComponent(reference.replace(/^\.\//, '')); }
                catch (_) { return null; }
                if (!name || /[\\:\x00-\x1f\x7f?#]/.test(name)
                    || name.split('/').some(part => !part || part === '.' || part === '..')) return null;
                const draft = drafts.get(name);
                if (draft) return {image: draft.url};
                const asset = bundleAssets.get(name);
                if (asset && shown.original_attachment_id && doc?.doc_id) {
                    const href = kbOriginalUrl(doc.doc_id, shown.original_attachment_id)
                        + '?resource=' + encodeURIComponent(name)
                        + (asset.pdf && shown.version_id ? '&pdf_version=' + encodeURIComponent(shown.version_id) : '');
                    return {href, image: asset.image ? href + '&preview=true' : ''};
                }
                const attachment = names.get(name);
                if (!attachment?.attachment_id || !doc?.doc_id) return null;
                const href = kbOriginalUrl(doc.doc_id, attachment.attachment_id);
                return {href, image: /\.(?:png|jpe?g|gif|webp)$/i.test(name) ? href + '?preview=true' : ''};
            };
        }

        function kbOriginalUrl(docId, attachmentId) {
            return '/api/knowledge/docs/' + encodeURIComponent(docId) + '/attachments/' + encodeURIComponent(attachmentId) + '/download';
        }

        function kbClearEditor() {
            kbState.docGeneration++;
            kbCancelPendingDocument();
            kbApplyDocumentMode(null);
            const title = document.getElementById('kb-doc-title');
            const tags = document.getElementById('kb-doc-tags');
            const content = document.getElementById('kb-doc-content');
            if (title) title.value = '';
            if (tags) tags.value = '';
            if (content) content.value = '';
            kbState.currentDocId = '';
            kbState.currentNodeId = '';
            kbState.dirty = false;
            kbSyncNavSelection();
            kbSetInfoAvailable(false);
            document.querySelector('[data-kb-doc-info]')?.replaceChildren();
            const history = document.querySelector('[data-kb-doc-history]');
            if (history) {
                history.hidden = true;
                history.replaceChildren();
            }
        }

        function kbFindHeading(text, heading) {
            const normalize = value => value.trim().replace(/\s+/g, ' ');
            const target = normalize(heading);
            const stack = [];
            const paths = [];
            const titles = [];
            let fence = '';
            for (const line of text.matchAll(/^.*$/gm)) {
                const marker = /^[ \t]{0,3}(`{3,}|~{3,})(.*)$/.exec(line[0]);
                if (marker) {
                    if (!fence) {
                        fence = marker[1];
                    } else if (marker[1][0] === fence[0] && marker[1].length >= fence.length && !marker[2].trim()) {
                        fence = '';
                    }
                    continue;
                }
                if (fence) continue;
                const match = /^[ \t]{0,3}(#{1,6})[ \t]+(.+?)\s*$/.exec(line[0]);
                if (!match) continue;
                const level = match[1].length;
                const title = normalize(match[2]);
                while (stack.at(-1)?.level >= level) stack.pop();
                stack.push({level, title});
                const range = {start: line.index, end: line.index + line[0].length};
                if (stack.map(item => item.title).join(' / ') === target) paths.push(range);
                if (title === target) titles.push(range);
            }
            const matches = paths.length ? paths : titles;
            return matches.length === 1 ? matches[0] : null;
        }

        function kbScrollToHeading(editor, range) {
            // Measure the wrapped prefix with the same text layout as the editor.
            const style = getComputedStyle(editor);
            const measure = document.createElement('textarea');
            measure.wrap = editor.wrap;
            measure.setAttribute('aria-hidden', 'true');
            measure.tabIndex = -1;
            Object.assign(measure.style, {
                position: 'fixed', visibility: 'hidden', top: '0', left: '0',
                boxSizing: 'border-box', width: editor.clientWidth + 'px',
                height: '0', minHeight: '0', overflow: 'hidden', border: '0',
                padding: style.padding, font: style.font, letterSpacing: style.letterSpacing,
                whiteSpace: style.whiteSpace, overflowWrap: style.overflowWrap,
                wordBreak: style.wordBreak, tabSize: style.tabSize,
            });
            document.body.append(measure);
            const firstLine = measure.scrollHeight;
            measure.value = editor.value.slice(0, range.start);
            const top = measure.scrollHeight - firstLine;
            measure.remove();
            editor.focus({preventScroll: true});
            editor.setSelectionRange(range.start, range.end);
            editor.scrollTop = top;
        }

        // Read-only imports render the body into the preview; heading levels
        // keep their relative nesting there, so the same path rule applies.
        function kbFindPreviewHeading(preview, heading) {
            const normalize = value => value.trim().replace(/\s+/g, ' ');
            const target = normalize(heading);
            const stack = [];
            const paths = [];
            const titles = [];
            for (const element of preview.querySelectorAll('h1,h2,h3,h4,h5,h6')) {
                const level = Number(element.tagName[1]);
                const title = normalize(element.textContent);
                while (stack.at(-1)?.level >= level) stack.pop();
                stack.push({level, title});
                if (stack.map(item => item.title).join(' / ') === target) paths.push(element);
                if (title === target) titles.push(element);
            }
            const matches = paths.length ? paths : titles;
            return matches.length === 1 ? matches[0] : null;
        }

        function kbLocateHeading(heading) {
            const editor = document.getElementById('kb-doc-content');
            const preview = document.getElementById('kb-doc-preview');
            if (!editor.hidden && editor.clientWidth) {
                editor.scrollTop = 0;
                const range = kbFindHeading(editor.value, heading);
                if (range) kbScrollToHeading(editor, range);
                else showToast('无法在当前文档中准确定位引用章节。', 'warning');
                return;
            }
            const element = kbFindPreviewHeading(preview, heading);
            if (element) {
                kbScrollPreviewHeading(preview, element);
                const outline = document.getElementById('kb-doc-outline');
                const index = Array.from(preview.querySelectorAll('h1,h2,h3,h4,h5,h6')).indexOf(element);
                if (index >= 0) outline.value = String(index);
            } else {
                showToast('无法在当前文档中准确定位引用章节。', 'warning');
            }
        }

        function kbOpenDoc(docId, revision = '', heading = '', confirmed = false) {
            if (kbState.saving || kbState.treeBusy) return Promise.resolve();
            if (!confirmed && kbState.editing && kbState.dirty) {
                return kbConfirmDiscard().then(allow => allow ? kbOpenDoc(docId, revision, heading, true) : undefined);
            }
            const key = JSON.stringify([docId, revision, heading]);
            const previous = kbState.pendingDoc;
            if (previous?.key === key) return previous.promise;
            const generation = ++kbState.docGeneration;
            previous?.controller.abort();
            const pending = {docId, key, controller: new AbortController(), promise: null};
            kbState.pendingDoc = pending;
            kbState.treeFocus = 'doc';
            kbSyncNavSelection();
            pending.promise = (async () => {
                try {
                    const url = '/api/knowledge/docs/' + encodeURIComponent(docId)
                        + (revision ? '?revision=' + encodeURIComponent(revision) : '');
                    const pageSignal = window.GmsPageLifecycle.signalFor('notes');
                    const signal = pageSignal ? AbortSignal.any([pageSignal, pending.controller.signal]) : pending.controller.signal;
                    const doc = await kbFetch(url, {signal});
                    if (signal.aborted || generation !== kbState.docGeneration) return;
                    kbState.currentDocId = doc.doc_id;
                    kbState.currentSpace = doc.space_id || kbState.currentSpace;
                    kbState.currentNodeId = doc.node_id;
                    kbState.currentParent = doc.parent_id || '';
                    kbApplyDocumentMode(doc, doc.cited_version || null);
                    kbState.dirty = false;
                    kbRenderInfo(kbState.currentDoc);
                    if (typeof heading === 'string' && heading.trim()) kbLocateHeading(heading);
                    // Selecting another document is not a directory mutation.
                    // Keep the existing sidebar and its scroll/search state intact.
                    if (kbState.treeSpace !== kbState.currentSpace) {
                        kbLoadTree().catch(error => showToast('目录加载失败: ' + error.message, 'error'));
                    }
                } catch (error) {
                    if (generation === kbState.docGeneration && !pending.controller.signal.aborted && !isApiRequestCancelled(error)) throw error;
                } finally {
                    if (kbState.pendingDoc === pending) {
                        kbState.pendingDoc = null;
                        kbSyncNavSelection();
                    }
                }
            })();
            return pending.promise;
        }

        async function kbOpenCitedDocument(docId, revision = '', heading = '') {
            if (kbState.saving || !await kbConfirmDiscard()) return;
            await initNotesPage();
            document.querySelector('#page-notes [data-kb-view="personal"]')?.click();
            await kbOpenDoc(docId, revision, heading, true);
        }

        function kbSetDetailsExpanded(expanded) {
            const info = document.getElementById('kb-side-info');
            const toggle = document.querySelector('[data-kb-info-toggle]');
            if (info) info.hidden = !expanded;
            if (toggle) {
                toggle.setAttribute('aria-expanded', String(expanded));
                toggle.textContent = expanded ? '收起详情' : '文档详情';
            }
        }

        function kbSetInfoAvailable(available = true) {
            kbUpdateDocumentStatus();
            const more = document.querySelector('[data-kb-more-menu]');
            if (more) {
                more.open = false;
                more.hidden = !available;
            }
            for (const control of document.querySelectorAll('#page-notes [data-kb-info-toggle], #page-notes [data-click="kbShowHistory"]')) {
                control.hidden = !available;
            }
            kbSetDetailsExpanded(false);
        }

        function kbRenderInfo(doc) {
            const version = kbState.historyVersion;
            const shown = version || doc;
            kbSetInfoAvailable();
            const info = document.querySelector('[data-kb-doc-info]');
            const history = document.querySelector('[data-kb-doc-history]');
            if (history && !version) {
                history.hidden = true;
                history.replaceChildren();
            }
            if (!info) return;
            const links = version ? [] : (doc.links || []);
            const attachments = shown.attachments || [];
            info.innerHTML = `
                <div><b>更新：</b>${escapeHtml(formatLocalTimestamp(version?.created_at || doc.updated_at))}</div>
                <div><b>来源：</b>${escapeHtml(doc.source || 'manual')}</div>
                ${shown.source_file ? `<div><b>原始文件：</b>${escapeHtml(shown.source_file)}</div>` : ''}
                ${shown.original_sha256 ? `<div><b>SHA-256：</b><code>${escapeHtml(shown.original_sha256)}</code></div>` : ''}
                ${shown.summary ? `<div style="margin-top:6px;"><b>摘要：</b>${escapeHtml(shown.summary)}</div>` : ''}
                ${links.length ? `<div style="margin-top:6px;"><b>关联：</b><div class="ui-action-group" style="margin-top:4px;">${links.map(l => `<button type="button" class="btn-xs" data-link-type="${escapeHtml(l.target_type)}" data-link-id="${escapeHtml(l.target_id)}" data-click="kbOpenKnowledgeLink" data-r0="dataset.linkType" data-r1="dataset.linkId">${escapeHtml(kbKnowledgeLinkLabel(l))}</button>`).join('')}</div></div>` : ''}
                ${attachments.length ? `<div style="margin-top:6px;"><b>附件：</b><div class="ui-action-group" style="margin-top:4px;">${attachments.map(a => `<a class="btn-xs" href="/api/knowledge/docs/${encodeURIComponent(doc.doc_id)}/attachments/${encodeURIComponent(a.attachment_id)}/download">${escapeHtml(a.original_name)}</a>`).join('')}</div></div>` : ''}
            `;
        }

        function kbKnowledgeLinkLabel(link) {
            const labels = {test_report:'测试报告', redmine_issue:'Redmine', gerrit_change:'Gerrit', test_case:'测试用例'};
            return `${labels[link.target_type] || link.target_type}: ${link.title || link.target_id}`;
        }

        function kbOpenKnowledgeLink(type, id) {
            const value = String(id || '').trim();
            if (!value) return;
            if (type === 'test_report') {
                if (typeof analyzeReport === 'function') analyzeReport(value);
                else window.GmsWorkspace?.navigate('reports', {report_timestamp:value, origin_page:'notes'});
                return;
            }
            if (type === 'redmine_issue') {
                window.GmsWorkspace?.navigate('redmine-agent', {redmine_issue_id:value, origin_page:'notes'});
                return;
            }
            if (type === 'gerrit_change') {
                window.GmsWorkspace?.navigate('gerrit-dashboard', {gerrit_change_id:value, origin_page:'notes'});
                return;
            }
            if (type === 'test_case') {
                window.GmsWorkspace?.navigate('test', {origin_page:'notes'});
            }
        }

        async function kbNewSpace() {
            if (kbState.saving || kbState.treeBusy || !await kbConfirmDiscard()) return;
            const result = await GmsDialogs.form('知识库名称', [{name: 'value', label: '知识库名称', required: true}]);
            const name = result?.value;
            if (!name || !name.trim()) return;
            const sp = await kbFetch('/api/knowledge/spaces', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({name:name.trim()})});
            kbState.currentSpace = sp.space_id;
            kbState.currentParent = '';
            kbClearEditor();
            await kbRefreshAll();
        }

        async function kbNewFolder() {
            if (!kbCanManageSpace() || kbState.treeBusy) return;
            const result = await GmsDialogs.form('目录名称', [{name: 'value', label: '目录名称', required: true}]);
            const title = result?.value;
            if (!title || !title.trim() || !kbCanManageSpace()) return;
            await kbFetch('/api/knowledge/folders', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({space_id:kbState.currentSpace, parent_id:kbState.currentParent, title:title.trim()})});
            await kbLoadTree();
        }

        async function kbNewDoc() {
            if (!kbCanManageSpace() || kbState.saving || kbState.treeBusy || !await kbConfirmDiscard()) return;
            const doc = await kbFetch('/api/knowledge/docs', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({space_id:kbState.currentSpace, parent_id:kbState.currentParent, title:'新文档', content_md:'# 新文档\n\n'})});
            await kbRefreshAll();
            await kbOpenDoc(doc.doc_id, '', '', true);
            if (kbState.currentDocId === doc.doc_id) kbStartEdit();
        }

        async function kbEditMetadata() {
            const doc = kbState.currentDoc;
            if (!doc?.read_only || !kbCanManageDocument(doc) || kbState.historyVersion) return;
            const result = await GmsDialogs.form('文档信息', [
                {name: 'title', label: '文档标题', value: doc.title || '', required: true},
                {name: 'tags', label: '标签（逗号分隔）', value: (doc.tags || []).join(', ')},
            ]);
            if (!result || kbState.currentDocId !== doc.doc_id) return;
            await kbFetch('/api/knowledge/docs/' + encodeURIComponent(doc.doc_id), {
                method: 'PUT', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({title: result.title, tags: result.tags || ''}),
            });
            showToast('文档信息已更新', 'success');
            if (kbState.currentDocId === doc.doc_id) await kbOpenDoc(doc.doc_id);
            await Promise.all([kbLoadTree(), kbLoadDocs()]);
        }

        async function kbSaveDoc() {
            if (!kbState.editing || kbState.saving || kbState.treeBusy || !kbCanManageDocument() || kbState.currentDoc?.read_only || kbState.historyVersion) return;
            const title = (document.getElementById('kb-doc-title') || {}).value || '';
            const tags = (document.getElementById('kb-doc-tags') || {}).value || '';
            const content = (document.getElementById('kb-doc-content') || {}).value || '';
            if (!content.trim()) { showToast('文档内容不能为空', 'warning'); return; }
            const docId = kbState.currentDocId || kbState.currentDoc?.doc_id;
            if (!docId) return;
            kbState.saving = true;
            const save = document.querySelector('#kb-editor [data-click="kbSaveDoc"]');
            setActionButtonBusy(save, true, '保存中');
            kbSyncNavSelection();
            const editor = document.getElementById('kb-doc-content');
            const fields = [editor, document.getElementById('kb-doc-title'), document.getElementById('kb-doc-tags')];
            fields.forEach(field => { field.readOnly = true; });
            try {
                const inline_images = await Promise.all(Array.from(kbState.draftImages.entries())
                    .filter(([name]) => content.includes(name))
                    .map(([name, item]) => kbImagePayload(name, item.file)));
                const doc = await kbFetch('/api/knowledge/docs/' + encodeURIComponent(docId), {
                    method: 'PUT', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({title, tags, content_md: content, raw_content: content,
                        ...(inline_images.length ? {inline_images} : {})})
                });
                kbState.renderedDocuments.delete(docId);
                const saved = {...kbState.currentDoc, title, content_md: content, raw_content: content,
                    tags: tags.split(',').map(value => value.trim()).filter(Boolean), ...doc,
                    current_revision: doc.current_revision || ''};
                kbState.currentDocId = docId;
                kbState.currentNodeId = saved.node_id || kbState.currentNodeId;
                kbState.dirty = false;
                kbApplyDocumentMode(saved);
                kbRenderInfo(kbState.currentDoc);
                showToast('已保存', 'success');
            } finally {
                kbState.saving = false;
                fields.forEach(field => { field.readOnly = !kbState.editing; });
                setActionButtonBusy(save, false);
                kbSyncNavSelection();
            }
            await Promise.all([kbLoadTree(), kbLoadDocs()]);
        }

        async function kbShowHistory() {
            const docId = kbState.currentDocId;
            if (!docId) { showToast('请先选择文档', 'warning'); return; }
            const data = await kbFetch('/api/knowledge/docs/' + encodeURIComponent(docId) + '/versions');
            if (kbState.currentDocId !== docId) return;
            const versions = data.versions || [];
            const info = document.querySelector('[data-kb-doc-history]');
            if (!info) return;
            info.hidden = false;
            kbSetDetailsExpanded(true);
            info.innerHTML = `<div data-ui-type-weight="semibold" class="kb-history-heading">版本历史</div>` + (versions.length
                ? versions.map(version => `<div class="kb-history-row">
                    <span style="flex:1;">v${version.version_no} · ${escapeHtml(formatLocalTimestamp(version.created_at))}<br>${escapeHtml(version.title)}</span>
                    <button class="btn-xs" data-version-id="${escapeHtml(version.version_id)}" data-click="kbViewVersion" data-r0="dataset.versionId">查看</button>
                    ${version.original_attachment_id ? `<a class="btn-xs" download href="${escapeHtml(kbOriginalUrl(docId, version.original_attachment_id))}">原文</a>` : ''}
                    ${kbState.currentDoc?.read_only || !kbCanManageDocument() ? '' : `<button class="btn-xs" data-version-id="${escapeHtml(version.version_id)}" data-click="kbRestoreVersion" data-r0="dataset.versionId">恢复</button>`}
                  </div>`).join('')
                : '<div>暂无历史版本</div>');
        }

        async function kbViewVersion(versionId) {
            const doc = kbState.currentDoc;
            if (!doc || !versionId || kbState.saving || !await kbConfirmDiscard()) return;
            const generation = ++kbState.docGeneration;
            kbCancelPendingDocument();
            const version = await kbFetch('/api/knowledge/docs/' + encodeURIComponent(doc.doc_id) + '/versions/' + encodeURIComponent(versionId));
            if (generation !== kbState.docGeneration || kbState.currentDocId !== doc.doc_id) return;
            kbApplyDocumentMode(doc, version);
            kbRenderInfo(doc);
            kbState.dirty = false;
        }

        async function kbReturnCurrent() {
            if (kbState.currentDocId) await kbOpenDoc(kbState.currentDocId);
        }

        async function kbRestoreVersion(versionId) {
            if (!kbState.currentDocId || !versionId || !kbCanManageDocument() || kbState.currentDoc?.read_only || kbState.saving || !await kbConfirmDiscard()) return;
            if (!await showConfirmDialog(
                '恢复历史版本',
                '恢复这个历史版本？\n当前内容也会保留为新版本。'
            )) return;
            const doc = await kbFetch('/api/knowledge/docs/' + encodeURIComponent(kbState.currentDocId) + '/versions/' + encodeURIComponent(versionId) + '/restore', {method:'POST'});
            kbState.dirty = false;
            await kbOpenDoc(doc.doc_id, '', '', true);
            await Promise.all([kbLoadTree(), kbLoadDocs()]);
            showToast('历史版本已恢复', 'success');
        }

        async function kbDeleteCurrent() {
            if (!kbState.currentNodeId || !kbCanManageDocument() || kbState.historyVersion) return;
            if (!await showConfirmDialog(
                '删除知识库文档',
                '确定删除当前文档？此操作不可恢复。'
            )) return;
            await kbFetch('/api/knowledge/nodes/' + encodeURIComponent(kbState.currentNodeId), {method:'DELETE'});
            kbState.renderedDocuments.delete(kbState.currentDocId);
            kbClearEditor();
            await kbRefreshAll();
        }

        function kbSearch(event) {
            if (event?.isComposing) return;
            return kbLoadDocs().catch(error => {
                if (!isApiRequestCancelled(error)) throw error;
            });
        }

        function kbScheduleSearch(event) {
            kbCancelSearch();
            if (event?.isComposing) return;
            if (!document.getElementById('kb-search-input')?.value.trim()) return kbSearch();
            kbSearchTimer = window.GmsPageLifecycle.scopeFor('notes').timeout(() => {
                kbSearchTimer = null;
                kbSearch().catch(error => showToast('搜索失败: ' + error.message, 'error'));
            }, 300);
        }

        Object.assign(window, {initNotesPage, kbStartEdit, kbCancelEdit, kbToggleDraftPreview, kbCopyMarkdown, kbDownloadMarkdown, kbOpenCitedDocument, kbNewSpace, kbDeleteSpace, kbSelectSpace, kbSelectFolder, kbNewFolder, kbNewDoc, kbOpenDoc, kbSaveDoc, kbEditMetadata, kbShowHistory, kbViewVersion, kbReturnCurrent, kbRestoreVersion, kbOpenVersionUpload, kbDeleteCurrent, kbSearch, kbScheduleSearch, kbOpenUpload, kbMinimizeUpload, kbRestoreUpload, kbCloseUpload, kbHandleFileSelect, kbOpenKnowledgeLink});

        async function saveToWiki(payload) {
            const notebookSpaces = {
                '测试问题库': 'issues', 'Redmine问题沉淀': 'issues',
                'Gerrit补丁说明': 'issues', '设备接入文档': 'devices',
                '固件烧录文档': 'devices', 'FAQ': 'gms'
            };
            const tags = payload.tags || (payload.notebook ? [payload.notebook] : '');
            const body = {
                space_id: payload.space_id || notebookSpaces[payload.notebook] || 'issues',
                title: payload.title || '',
                content_md: payload.content || payload.content_md || '',
                tags,
                source: payload.source || 'diagnosis',
                links: Array.isArray(payload.links) ? payload.links : [],
            };
            return kbFetch('/api/knowledge/docs', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
        }
        Object.assign(window, {saveToWiki});
