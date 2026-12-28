/**
 * Shared control-plane primitives for remote device access modals
 * (USB/IP and ADB Proxy).
 *
 * Centralizes:
 * - Multi-select option snapshot capture (preserving user selections across polls)
 * - Unified transport status labels across USB/IP and ADB Proxy vocabularies
 * - Modal-scoped polling controller with optional backoff and close cleanup
 * - Consistent aria-busy loading state transitions for assignment containers
 */
(function attachRemoteDeviceAccessModal(global) {
    'use strict';

    const TRANSPORT_STATUS_LABELS = Object.freeze({
        // Canonical transport lifecycle phases (mirrors features/devices/transport/state.py)
        connecting: '正在接入',
        connected: '已接入',
        disconnecting: '正在断开',
        disconnected: '已断开',
        degraded: '状态待确认',
        failed: '接入失败',
        // USB/IP states
        attaching: '正在接入',
        attached: '已接入',
        unknown: '状态待确认',
        cleanup_required: '需断开清理',
        detaching: '正在断开',
        detached: '已断开',
        // ADB Proxy states
        connect_failed: '接入失败',
        disconnect_failed: '断开失败',
        host_offline: '主机离线',
        recovering: '恢复中',
        degraded_source: '来源端异常',
        degraded_target: '目标端异常',
        device_missing: '设备缺失',
    });

    const SOURCE_CAPABILITY_LABELS = Object.freeze({
        usbip_win: 'USB/IP·Windows',
        usbip_linux: 'USB/IP·Ubuntu',
        usbip_ssh: 'USB/IP',
        adb_proxy_worker: 'ADB Proxy',
        adb_proxy_source_only: '仅来源',
    });

    const SOURCE_INVENTORY_CACHE_TTL_MS = 5000;
    let sourceInventoryCache = null;

    function formatTransportStatusLabel(rawStatus, fallback = '') {
        if (rawStatus && typeof rawStatus === 'object') {
            const serverLabel = String(rawStatus.status_label || '').trim();
            if (serverLabel) return serverLabel;
            const nested = rawStatus.status || rawStatus.canonical_status || '';
            const nestedKey = String(nested).trim().toLowerCase();
            return TRANSPORT_STATUS_LABELS[nestedKey] || fallback || String(nested);
        }
        const key = String(rawStatus || '').trim().toLowerCase();
        return TRANSPORT_STATUS_LABELS[key] || fallback || String(rawStatus || '');
    }

    function normalizeHostKey(identifier) {
        const raw = String(identifier || '').trim();
        if (!raw) return '';
        const hostPart = raw.includes('@') ? raw.split('@').pop() : raw;
        const withoutPort = hostPart.startsWith('[') ? hostPart : hostPart.split(':')[0];
        return withoutPort.trim().toLowerCase();
    }

    function formatSourceCapabilityTags(capabilities) {
        const list = Array.isArray(capabilities) ? capabilities : [];
        const labels = [];
        list.forEach(cap => {
            const mapped = SOURCE_CAPABILITY_LABELS[String(cap || '').trim()];
            if (mapped && !labels.includes(mapped)) {
                labels.push(mapped);
            }
        });
        return labels.join(' · ');
    }

    function formatSourceHostLabel(baseLabel, entry) {
        const base = String(baseLabel || '').trim();
        if (!base || !entry) return base;
        const tags = formatSourceCapabilityTags(entry.capabilities);
        return tags ? `${base} [${tags}]` : base;
    }

    function indexSourceHostInventory(sources) {
        const byExact = new Map();
        const byAddress = new Map();
        (Array.isArray(sources) ? sources : []).forEach(entry => {
            if (!entry || typeof entry !== 'object') return;
            [entry.source_id, entry.worker_id, entry.ssh_host]
                .map(value => String(value || '').trim())
                .filter(Boolean)
                .forEach(key => byExact.set(key, entry));
            const addr = String(entry.address || '').trim().toLowerCase();
            if (addr && !byAddress.has(addr)) {
                byAddress.set(addr, entry);
            }
        });
        return {byExact, byAddress, sources: Array.isArray(sources) ? sources : []};
    }

    function lookupSourceHostEntry(index, identifier) {
        if (!index) return null;
        const key = String(identifier || '').trim();
        if (!key) return null;
        if (index.byExact?.has(key)) return index.byExact.get(key);
        const normalized = normalizeHostKey(key);
        if (normalized && index.byAddress?.has(normalized)) {
            return index.byAddress.get(normalized);
        }
        return null;
    }

    async function fetchSourceHostInventory(extraHosts = [], options = {}) {
        const targets = Array.from(new Set(
            (Array.isArray(extraHosts) ? extraHosts : [])
                .map(value => String(value || '').trim())
                .filter(Boolean)
        )).sort();
        const cacheKey = targets.join(',');
        if (
            !options.force
            && sourceInventoryCache
            && sourceInventoryCache.key === cacheKey
            && Date.now() - sourceInventoryCache.timestamp < SOURCE_INVENTORY_CACHE_TTL_MS
        ) {
            return sourceInventoryCache.index;
        }
        if (typeof global.apiCall !== 'function') {
            return indexSourceHostInventory([]);
        }
        const query = targets.length
            ? '?hosts=' + encodeURIComponent(targets.join(','))
            : '';
        const payload = await global.apiCall(
            '/api/devices/transport/sources' + query,
            'GET',
            null,
            {background: true, silentToast: true, signal: options.signal}
        );
        const index = indexSourceHostInventory(payload?.sources || []);
        sourceInventoryCache = {key: cacheKey, timestamp: Date.now(), index};
        return index;
    }

    function applySourceCapabilityLabels(selectElement, inventoryIndex) {
        if (!selectElement || !inventoryIndex) return;
        Array.from(selectElement.options || []).forEach(option => {
            const value = String(option.value || '').trim();
            if (!value) return;
            const entry = lookupSourceHostEntry(inventoryIndex, value);
            if (!entry) return;
            if (!option.dataset.baseLabel) {
                option.dataset.baseLabel = String(option.textContent || value)
                    .replace(/\s*·\s*(Windows|Ubuntu)$/, '')
                    .replace(/\s*\[[^\]]+\]$/, '');
            }
            option.textContent = formatSourceHostLabel(option.dataset.baseLabel, entry);
        });
    }

    function captureSelectSnapshot(selectElement) {
        const options = Array.from(selectElement?.options || []);
        const selectedOptions = Array.from(selectElement?.selectedOptions || []);
        return {
            known: new Set(options.map(option => option.value).filter(Boolean)),
            selected: new Set(selectedOptions.map(option => option.value).filter(Boolean)),
        };
    }

    function setAssignmentsBusy(container, busy, loadingText = '正在读取接入状态...') {
        if (!container) return false;
        const hadRendered = container.dataset.loaded === 'true';
        container.setAttribute('aria-busy', busy ? 'true' : 'false');
        if (busy && !hadRendered) {
            container.textContent = loadingText;
        }
        return hadRendered;
    }

    /**
     * Create a modal-scoped polling controller with optional failure backoff.
     * Supports both `gmsStartPolling` (signal-based) and `GmsResources.timeout`
     * adaptive backoff loops.
     */
    function createModalPoller(config) {
        const {
            modalId,
            intervalMs,
            backoffMs = 30000,
            backoffStreak = 3,
            adaptiveBackoff = false,
            isPaused = () => false,
            onTick,
            onError,
            onStop,
        } = config || {};

        let handle = null;
        let running = false;
        let failureStreak = 0;

        function stop() {
            if (typeof handle === 'function') {
                handle();
            } else if (handle && typeof handle.stop === 'function') {
                handle.stop();
            }
            handle = null;
            running = false;
            failureStreak = 0;
            if (typeof onStop === 'function') onStop();
        }

        function recordFailure() {
            failureStreak += 1;
        }

        function resetFailures() {
            failureStreak = 0;
        }

        function start() {
            stop();
            const resolvedInterval = typeof intervalMs === 'function' ? intervalMs() : intervalMs;
            if (adaptiveBackoff && global.GmsResources?.timeout) {
                const scheduleNext = () => {
                    if (global.ModalManager && !global.ModalManager.isOpen(modalId)) return;
                    const delay = failureStreak >= backoffStreak ? backoffMs : resolvedInterval;
                    handle = global.GmsResources.timeout(async () => {
                        if (
                            (global.ModalManager && !global.ModalManager.isOpen(modalId))
                            || running
                            || isPaused()
                        ) {
                            scheduleNext();
                            return;
                        }
                        running = true;
                        try {
                            await onTick();
                        } catch (error) {
                            if (typeof onError === 'function') onError(error);
                        } finally {
                            running = false;
                            scheduleNext();
                        }
                    }, delay);
                };
                scheduleNext();
                global.ModalManager?.onClose(modalId, stop);
                return {stop};
            }

            if (typeof global.gmsStartPolling === 'function') {
                handle = global.gmsStartPolling(async signal => {
                    if (isPaused()) return;
                    try {
                        await onTick(signal);
                    } catch (error) {
                        if (!signal?.aborted && typeof onError === 'function') onError(error);
                    }
                }, {
                    interval: resolvedInterval,
                    signal: global.GmsDocumentAbort?.signal,
                });
                global.ModalManager?.onClose(modalId, stop);
                return handle;
            }

            return {stop};
        }

        return {
            start,
            stop,
            recordFailure,
            resetFailures,
            getFailureStreak: () => failureStreak,
        };
    }

    global.RemoteDeviceAccessModal = Object.freeze({
        TRANSPORT_STATUS_LABELS,
        SOURCE_CAPABILITY_LABELS,
        formatTransportStatusLabel,
        formatSourceCapabilityTags,
        formatSourceHostLabel,
        indexSourceHostInventory,
        lookupSourceHostEntry,
        fetchSourceHostInventory,
        applySourceCapabilityLabels,
        captureSelectSnapshot,
        setAssignmentsBusy,
        createModalPoller,
    });
})(typeof window !== 'undefined' ? window : globalThis);
