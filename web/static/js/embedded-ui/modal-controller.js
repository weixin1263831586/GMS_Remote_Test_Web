// Shared modal stack controller for standalone/iframe pages (Redmine, Gerrit, ...).
// 适用范围：standalone/iframe 独立页面——与 web/shell 的 modal.js（ModalManager，
// shell 文档内唯一 owner）分属不同文档、互斥使用；本文件仅读取 display 判断
// 栈状态，不得移植进 shell（AGENTS.md UI/Modal 政策）。
// Owns standalone modal behavior:
// modal stack + z-index, inert/aria attributes, Escape, backdrop click,
// focus trap + initial focus + focus restore, background inert, scroll lock.
// 语义契约由 tests/runtime_ui/ 中的模态框回归测试覆盖：
//   - 打开/关闭用 .show 类；非栈顶 modal 置 inert；
//   - Escape / 点击遮罩只关栈顶；
//   - 全局 window.showModal / window.hideModal 别名由各页面提供。
(function () {
    'use strict';

    // 与 web/static/js/modal.js (Shell ModalManager) 相同的可聚焦契约。
    var FOCUSABLE_SELECTOR = [
        '[autofocus]',
        'input:not([disabled]):not([type="hidden"])',
        'select:not([disabled])',
        'textarea:not([disabled])',
        'button:not([disabled])',
        '[href]',
        '[tabindex]:not([tabindex="-1"])'
    ].join(', ');

    var EmbeddedModalController = {
        _stack: [],
        _dynamicModals: new Map(),
        _dismissHandlers: new Map(),
        _escListener: null,
        _trapListener: null,
        _clickListener: null,
        _focusOrigins: new Map(),
        _inertedRoots: new Set(),
        _baseZIndex: 10000,
        _stackStep: 20,

        open: function (modalId, {restore = false} = {}) {
            var modal = document.getElementById(modalId);
            if (!modal) return;
            var origin = document.activeElement;
            var existing = this._stack.indexOf(modalId);
            if (existing !== -1) this._stack.splice(existing, 1);
            this._stack.push(modalId);
            modal.classList.add('show');
            var restoring = ModalLifecycle.prepareWindowOpen(modalId, restore);
            if (!this._focusOrigins.has(modalId)) {
                this._focusOrigins.set(modalId, (restoring && ModalLifecycle.minimizedOrigin(modalId)) || origin);
            }
            this._ensureListeners();
            this.sync();
            var self = this;
            var focused = restoring && ModalLifecycle.finishMinimizedRestore(modalId);
            if (!focused) window.requestAnimationFrame(function () { self._focusModal(modalId); });
        },

        registerDynamic: function (modal, options = {}) {
            var self = this;
            ModalLifecycle.mount(modal, {
                group: options.group,
                close: function (id) { self.remove(id); }
            });
            this._dynamicModals.set(modal.id, options.onClose);
            this.open(modal.id);
            return modal;
        },

        close: function (modalId, {minimizing = false} = {}) {
            var minimized = !minimizing && ModalLifecycle.clearMinimized(modalId);
            if (minimized?.origin && !this._focusOrigins.has(modalId)) {
                this._focusOrigins.set(modalId, minimized.origin);
            }
            if (this._dynamicModals.has(modalId)) {
                this.remove(modalId);
                return;
            }
            var modal = document.getElementById(modalId);
            if (modal) {
                if (!minimizing) ModalLifecycle.invalidateRequests(modal);
                modal.classList.remove('show');
                modal.inert = false;
                modal.setAttribute('aria-hidden', 'true');
                modal.removeAttribute('aria-modal');
                modal.style.removeProperty('z-index');
            }
            var index = this._stack.indexOf(modalId);
            if (index !== -1) this._stack.splice(index, 1);
            // 先释放自己的 background inert（sync），再恢复焦点：origin 若
            // 仍处于 inert，浏览器会直接拒绝 .focus()。
            this.sync();
            if (ModalLifecycle.shouldRestoreClosedWindowFocus(minimized)) this._restoreFocus(modalId);
            else this._focusOrigins.delete(modalId);
        },

        // 动态创建后随取消/关闭从 DOM 移除的 modal（Redmine 弹框模式）。
        remove: function (modalId) {
            var minimized = ModalLifecycle.clearMinimized(modalId);
            if (minimized?.origin && !this._focusOrigins.has(modalId)) {
                this._focusOrigins.set(modalId, minimized.origin);
            }
            var onClose = this._dynamicModals.get(modalId);
            this._dynamicModals.delete(modalId);
            var modal = document.getElementById(modalId);
            if (modal) {
                ModalLifecycle.invalidateRequests(modal);
                modal.remove();
            }
            var index = this._stack.indexOf(modalId);
            if (index !== -1) this._stack.splice(index, 1);
            this.sync();
            if (ModalLifecycle.shouldRestoreClosedWindowFocus(minimized)) this._restoreFocus(modalId);
            else this._focusOrigins.delete(modalId);
            if (typeof onClose === 'function') onClose();
        },

        setMinimizedTitle: function (modalId, message) {
            ModalLifecycle.setMinimizedTitle(modalId, message);
        },

        minimize: function (modalId, message) {
            if (!this.isOpen(modalId) || this._dynamicModals.has(modalId)) return;
            return ModalLifecycle.minimizeWindow(modalId, {
                message, origin: this._focusOrigins.get(modalId),
                hide: () => this.close(modalId, {minimizing: true}),
            });
        },

        restore: function (modalId) {
            this.open(modalId, {restore: true});
        },

        isMinimized: function (modalId) {
            return ModalLifecycle.isMinimized(modalId);
        },

        onDismiss: function (modalId, handler) {
            if (typeof handler === 'function') this._dismissHandlers.set(modalId, handler);
            else this._dismissHandlers.delete(modalId);
        },

        _requestClose: function (modalId) {
            var handler = this._dismissHandlers.get(modalId);
            if (typeof handler === 'function') {
                handler(modalId);
                return;
            }
            this.close(modalId);
        },

        closeAll: function () {
            [...this._stack].reverse().forEach(id => this.close(id));
            ModalLifecycle.minimizedIds().forEach(id => this.close(id));
        },

        closeTopmost: function () {
            if (this._stack.length) this.close(this._stack[this._stack.length - 1]);
        },

        isOpen: function (modalId) {
            var modal = document.getElementById(modalId);
            return Boolean(modal && modal.classList.contains('show'));
        },

        sync: function () {
            this._stack = this._stack.filter(function (modalId) {
                var modal = document.getElementById(modalId);
                return Boolean(modal && modal.classList.contains('show'));
            });
            this._syncBackgroundInert();
            ModalLifecycle.applyStack(
                this._stack.map(function (id) { return document.getElementById(id); }),
                this._baseZIndex, this._stackStep
            );
            document.documentElement.classList.toggle('modal-open', this._stack.length > 0);
            document.body.classList.toggle('modal-open', this._stack.length > 0);
            this._maybeCleanupListeners();
        },

        _ensureListeners: function () {
            var self = this;
            var reg = window.GmsResources;
            var bind = function (type, handler) {
                return reg ? reg.listen(document, type, handler)
                    : (document.addEventListener(type, handler), function () { document.removeEventListener(type, handler); });
            };
            if (!this._escListener) {
                this._escListener = bind('keydown', function (event) {
                    if (event.defaultPrevented || document.querySelector('.password-backdrop, dialog[open]')) return;
                    if (event.key === 'Escape' && self._stack.length) {
                        event.preventDefault();
                        event.stopPropagation();
                        self._requestClose(self._stack[self._stack.length - 1]);
                    }
                });
            }
            if (!this._clickListener) {
                // 点击遮罩（.modal 本体）只关闭栈顶，避免误关下层。
                this._clickListener = bind('click', function (event) {
                    if (document.querySelector('.password-backdrop, dialog[open]')) return;
                    if (event.target && event.target.classList
                        && event.target.classList.contains('modal')
                        && self._stack[self._stack.length - 1] === event.target.id) {
                        self._requestClose(event.target.id);
                    }
                });
            }
            if (!this._trapListener) {
                // Focus trap：Tab/Shift+Tab 只在栈顶 modal 内循环，焦点不得
                // 落到被 inert 的背景（删除/回复/设置等 modal 同契约）。
                this._trapListener = bind('keydown', function (event) {
                    if (event.defaultPrevented || document.querySelector('.password-backdrop, dialog[open]')) return;
                    var modal = document.getElementById(self._stack[self._stack.length - 1]);
                    ModalLifecycle.trapFocus(event, modal, FOCUSABLE_SELECTOR);
                });
            }
        },

        _maybeCleanupListeners: function () {
            var self = this;
            if (this._stack.length) return;
            ['_escListener', '_trapListener', '_clickListener'].forEach(function (key) {
                if (self[key]) {
                    self[key]();
                    self[key] = null;
                }
            });
        },

        _syncBackgroundInert: function () {
            ModalLifecycle.syncBackgroundInert(
                this._stack.map(id => document.getElementById(id)), this._inertedRoots
            );
        },

        _initialFocusTarget: function (modal) {
            return ModalLifecycle.initialFocusTarget(modal, FOCUSABLE_SELECTOR);
        },

        _focusModal: function (modalId) {
            var modal = document.getElementById(modalId);
            if (!modal || this._stack[this._stack.length - 1] !== modalId) return;
            var content = modal.querySelector('.modal-content') || modal;
            var focusTarget = this._initialFocusTarget(modal) || content;
            if (!focusTarget) return;
            if (focusTarget === content && !content.hasAttribute('tabindex')) {
                content.setAttribute('tabindex', '-1');
            }
            focusTarget.focus({ preventScroll: true });
        },

        _restoreFocus: function (modalId) {
            var origin = this._focusOrigins.get(modalId);
            this._focusOrigins.delete(modalId);
            if (this._stack.length) {
                // 嵌套 modal 关闭：焦点回到剩余栈顶 modal，而不是跳回背景
                //（背景此刻仍在 inert，直接 focus(origin) 会被拒绝）。
                this._focusModal(this._stack[this._stack.length - 1]);
            } else if (ModalLifecycle.isVisibleFocusTarget(origin)) {
                origin.focus({ preventScroll: true });
            }
        }
    };

    window.EmbeddedModalController = EmbeddedModalController;
})();
