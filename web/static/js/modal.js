// Shared modal helpers and Escape-key modal lifecycle management.
//
// 适用范围：web/shell 主应用文档——本文件是 shell 内 modal 可见性的唯一
// owner（AGENTS.md UI/Modal 政策）。standalone/iframe 独立页面使用
// web/static/js/embedded-ui/modal-controller.js（不同文档、互斥使用），
// 不要把那套实现复制进 shell，否则违反唯一 owner 规则。

// 可聚焦元素选择器：focus trap 与初始聚焦共用同一契约。
const MODAL_FOCUSABLE_SELECTOR = [
    '[autofocus]',
    'input:not([disabled]):not([type="hidden"])',
    'select:not([disabled])',
    'textarea:not([disabled])',
    'button:not([disabled])',
    '[href]',
    '[tabindex]:not([tabindex="-1"])'
].join(', ');

function showModalError(modal, message) {
    modal.querySelector('.modal-title').textContent = '❌ 分析失败';
    const body = modal.querySelector('.modal-body');
    body.textContent = message;
    body.classList.add('modal-analysis-error');
}

function buildAnalysisModal(modalId, title, loadingMessage) {
    const modal = document.createElement('div');
    modal.id = modalId;
    modal.className = 'modal';
    modal.innerHTML = `
        <div class="modal-content modal-m tech-dialog tech-dialog--dynamic-analysis modal-pin modal-pin-standard">${window.DialogFrameMarkup.perimeter}
            <div class="modal-header tech-dialog-header">${window.DialogFrameMarkup.headerRule}
                <div class="tech-title-group">
                    <span class="tech-title-glyph" aria-hidden="true"><svg class="ui-icon" focusable="false" aria-hidden="true"><use href="/static/icons/ui.svg#search"></use></svg></span>
                    <span class="tech-title-divider" aria-hidden="true"></span>
                    <span class="modal-title"></span>
                </div>
                <span class="tech-header-ticks" aria-hidden="true"></span>
                <button type="button" class="modal-close" aria-label="关闭">&times;</button>
            </div>
            <div class="modal-body">
                <div class="tech-analysis-state">
                    <svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#search"></use></svg>
                    <div class="modal-loading-message"></div>
                </div>
            </div>
        </div>
    `;

    modal.querySelector('.modal-title').textContent = String(title ?? '');
    modal.querySelector('.modal-loading-message').textContent = String(loadingMessage ?? '');
    const closeButton = modal.querySelector('.modal-close');
    closeButton.addEventListener('click', () => ModalManager.close(modalId));
    closeButton.addEventListener('keydown', event => {
        if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault();
            ModalManager.close(modalId);
        }
    });

    return modal;
}

function createAnalysisModal(type, title, loadingMessage) {
    const modalId = ModalLifecycle.nextId(`${type}-modal`);
    const modal = buildAnalysisModal(modalId, title, loadingMessage);
    ModalManager.registerDynamic(modal, {group: `analysis:${type}`});
    return { modal, modalId };
}

const ModalManager = {
    _escListener: null,
    _trapListener: null,
    _activeModals: [],
    _dynamicModals: new Set(),
    _closeHandlers: new Map(),
    _originalZIndexes: new Map(),
    _focusOrigins: new Map(),
    _inertedRoots: new Set(),
    _baseZIndex: 12000,
    _stackStep: 20,

    open(modalId, {restore = false} = {}) {
        const modal = document.getElementById(modalId);
        if (!modal) {
            return;
        }
        if (document.body.classList.contains('auth-gate-open')) {
            // Resolve registered cancellation callbacks instead of stacking
            // business prompts beneath the authentication gate.
            this.close(modalId);
            return;
        }

        const origin = document.activeElement;
        if (!this._originalZIndexes.has(modalId)) {
            this._originalZIndexes.set(modalId, modal.style.zIndex || '');
        }
        if (modal.classList.contains('modal')) {
            modal.style.display = 'flex';
        }
        modal.classList.add('show');
        const restoring = ModalLifecycle.prepareWindowOpen(modalId, restore);
        if (!this._focusOrigins.has(modalId)) {
            this._focusOrigins.set(modalId, (restoring && ModalLifecycle.minimizedOrigin(modalId)) || origin);
        }
        modal.setAttribute('role', modal.getAttribute('role') || 'dialog');
        modal.setAttribute('aria-modal', modal.getAttribute('aria-modal') || 'true');
        modal.setAttribute('aria-hidden', 'false');
        this._addActiveModal(modalId);
        this._syncModalStack();
        this._ensureEscListener();
        const focused = restoring && ModalLifecycle.finishMinimizedRestore(modalId);
        if (!focused) window.requestAnimationFrame(() => this._focusModal(modalId));
    },

    close(modalId, {minimizing = false} = {}) {
        const minimized = !minimizing && ModalLifecycle.clearMinimized(modalId);
        if (minimized?.origin && !this._focusOrigins.has(modalId)) {
            this._focusOrigins.set(modalId, minimized.origin);
        }
        if (this._dynamicModals.has(modalId)) {
            this.unregisterDynamic(modalId);
            return;
        }
        const modal = document.getElementById(modalId);
        if (modal) {
            if (!minimizing) ModalLifecycle.invalidateRequests(modal);
            modal.classList.remove('show');
            if (modal.classList.contains('modal')) {
                modal.style.display = 'none';
            }
            if (document.activeElement && modal.contains(document.activeElement)) {
                document.activeElement.blur?.();
            }
            modal.setAttribute('aria-hidden', 'true');
            modal.removeAttribute('aria-modal');
            modal.inert = false;
            this._removeActiveModal(modalId);
            this._restoreZIndex(modalId, modal);
            if (!minimizing) this._emitClose(modalId);
            this._syncModalStack();
            if (ModalLifecycle.shouldRestoreClosedWindowFocus(minimized)) this._restoreFocus(modalId);
            else this._focusOrigins.delete(modalId);
            this._cleanupEscListener();
        }
    },

    setMinimizedTitle(modalId, message) {
        ModalLifecycle.setMinimizedTitle(modalId, message);
    },

    isMinimized(modalId) {
        return ModalLifecycle.isMinimized(modalId);
    },

    minimize(modalId, message) {
        if (!this.isOpen(modalId) || this._dynamicModals.has(modalId)) return;
        return ModalLifecycle.minimizeWindow(modalId, {
            message, origin: this._focusOrigins.get(modalId),
            hide: () => this.close(modalId, {minimizing: true}),
        });
    },

    restore(modalId) {
        this.open(modalId, {restore: true});
    },

    closeAll() {
        [...this._activeModals].reverse().forEach(modalId => this.close(modalId));
        ModalLifecycle.minimizedIds().forEach(modalId => this.close(modalId));
        ModalLifecycle.dismissHostMinimizedProxies();
        document.querySelectorAll('.modal.show').forEach(modal => {
            modal.classList.remove('show');
            modal.style.display = 'none';
            if (document.activeElement && modal.contains(document.activeElement)) {
                document.activeElement.blur?.();
            }
            modal.setAttribute('aria-hidden', 'true');
            modal.removeAttribute('aria-modal');
            modal.inert = false;
        });
        this._activeModals = [];
        this._syncModalStack();
        this._cleanupEscListener();
    },

    closeTopmost() {
        this._syncModalStack();
        const modalId = this._activeModals[this._activeModals.length - 1];
        if (modalId) {
            this.close(modalId);
        }
    },

    toggle(modalId) {
        this.isOpen(modalId) ? this.close(modalId) : this.open(modalId);
    },

    isOpen(modalId) {
        const modal = document.getElementById(modalId);
        return modal ? modal.classList.contains('show') : false;
    },

    registerDynamic(modalElement, {group, onClose} = {}) {
        const id = modalElement.id;
        if (!id) throw new Error('Dynamic modal must have an id');
        const existing = document.getElementById(id);
        if (existing && existing !== modalElement) {
            if (!this._dynamicModals.has(id)) throw new Error('Duplicate modal id: ' + id);
            this.unregisterDynamic(id);
        }
        ModalLifecycle.mount(modalElement, {group, close: previous => this.close(previous)});
        this._dynamicModals.add(id);
        if (typeof onClose === 'function') this.onClose(id, onClose);
        this.open(id);
        return modalElement;
    },

    unregisterDynamic(modalId) {
        const modal = document.getElementById(modalId);
        if (modal) {
            ModalLifecycle.invalidateRequests(modal);
            this._restoreZIndex(modalId, modal);
            modal.remove();
        }
        this._dynamicModals.delete(modalId);
        this._removeActiveModal(modalId);
        this._emitClose(modalId);
        this._syncModalStack();
        this._restoreFocus(modalId);
        this._cleanupEscListener();
    },

    onClose(modalId, handler) {
        if (typeof handler === 'function') {
            this._closeHandlers.set(modalId, handler);
        }
    },

    _addActiveModal(modalId) {
        const existingIndex = this._activeModals.indexOf(modalId);
        if (existingIndex !== -1) {
            this._activeModals.splice(existingIndex, 1);
        }
        this._activeModals.push(modalId);
    },

    _removeActiveModal(modalId) {
        const idx = this._activeModals.indexOf(modalId);
        if (idx !== -1) {
            this._activeModals.splice(idx, 1);
        }
        if (this._activeModals.length === 0) {
            this._cleanupEscListener();
        }
    },

    _ensureEscListener() {
        const listen = (type, fn) => window.GmsResources
            ? window.GmsResources.listen(document, type, fn)
            : (document.addEventListener(type, fn), () => document.removeEventListener(type, fn));
        if (!this._escListener) {
            this._escListener = listen('keydown', event => {
                if (event.key === 'Escape' && this._activeModals.length > 0) {
                    const topModalId = this._activeModals[this._activeModals.length - 1];
                    event.preventDefault();
                    event.stopPropagation();
                    this.close(topModalId);
                }
            });
        }
        if (!this._trapListener) {
            this._trapListener = listen('keydown', event => {
                const modal = document.getElementById(this._activeModals[this._activeModals.length - 1]);
                ModalLifecycle.trapFocus(event, modal, MODAL_FOCUSABLE_SELECTOR);
            });
        }
    },

    _cleanupEscListener() {
        if (this._activeModals.length > 0) return;
        for (const key of ['_escListener', '_trapListener']) {
            if (this[key]) { this[key](); this[key] = null; }
        }
    },

    _emitClose(modalId) {
        const handler = this._closeHandlers.get(modalId);
        if (handler) {
            this._closeHandlers.delete(modalId);
            handler();
        }
    },

    _syncModalStack() {
        this._activeModals = this._activeModals.filter(modalId => {
            const modal = document.getElementById(modalId);
            return Boolean(modal && modal.classList.contains('show'));
        });

        this._syncBackgroundInert();
        ModalLifecycle.applyStack(
            this._activeModals.map(id => document.getElementById(id)),
            this._baseZIndex, this._stackStep
        );
        document.body.classList.toggle('modal-open', this._activeModals.length > 0);
    },

    _syncBackgroundInert() {
        ModalLifecycle.syncBackgroundInert(
            this._activeModals.map(id => document.getElementById(id)),
            this._inertedRoots,
            child => child.id === 'toast'
                || child.id === 'snackbar-container'
                || child.hasAttribute('aria-live')
                || child.classList?.contains('ui-multi-select-panel')
        );
    },

    _restoreZIndex(modalId, modal) {
        if (!this._originalZIndexes.has(modalId)) {
            return;
        }
        const original = this._originalZIndexes.get(modalId);
        if (original) {
            modal.style.zIndex = original;
        } else {
            modal.style.removeProperty('z-index');
        }
        this._originalZIndexes.delete(modalId);
    },

    _initialFocusTarget(modal) {
        return ModalLifecycle.initialFocusTarget(modal, MODAL_FOCUSABLE_SELECTOR);
    },

    _focusModal(modalId) {
        const modal = document.getElementById(modalId);
        if (!modal || this._activeModals[this._activeModals.length - 1] !== modalId) {
            return;
        }
        const content = modal.querySelector('.modal-content') || modal;
        const focusTarget = this._initialFocusTarget(modal) || content;
        if (focusTarget) {
            if (focusTarget === content && !content.hasAttribute('tabindex')) {
                content.setAttribute('tabindex', '-1');
            }
            focusTarget.focus({ preventScroll: true });
        }
    },

    _restoreFocus(modalId) {
        const origin = this._focusOrigins.get(modalId);
        this._focusOrigins.delete(modalId);
        if (this._activeModals.length > 0) {
            this._focusModal(this._activeModals[this._activeModals.length - 1]);
        } else if (ModalLifecycle.isVisibleFocusTarget(origin)) {
            origin.focus({ preventScroll: true });
        }
    }
};

window.showModalError = showModalError;
window.createAnalysisModal = createAnalysisModal;
window.ModalManager = ModalManager;
