/* Shared GMS source scan lifecycle for both shell cards and update center. */
(() => {
    'use strict';
    const endpoint = '/api/gms-update-center/scan';
    const aliases = {changes: 'all', critical: 'bulletins', patch: 'security_patches'};
    const taskForTab = tab => aliases[tab] || tab;

    const request = (url, method = 'GET', extra = {}) => window.GmsApi.requestJson(url, {
        method, cache: 'no-store', requireSuccess: true, ...extra
    });

    function postScan(url, elevationLabel) {
        // Embedded pages share the shell's authenticated API and unified 403 elevation flow.
        if (window.parent !== window && window.parent.location.origin === window.location.origin
            && typeof window.parent.apiCall === 'function') {
            return window.parent.apiCall(url, 'POST', null, {silentToast: true, elevationLabel});
        }
        return request(url, 'POST', {elevation: elevationLabel});
    }

    function create({onChange, onFinish, onError, post = postScan} = {}) {
        let status = null, unavailable = true, pending = null, timer = null;
        const starting = new Set(), watched = new Map(), notified = new Set();
        let failures = 0;
        let stopped = false;
        const keysFor = task => task === 'all'
            ? [...new Set(Object.values(status?.task_sources || {}).flat())]
            : status?.task_sources?.[task] || [];
        const isBusy = task => keysFor(task).some(key => starting.has(key) || status?.busy_sources.includes(key));
        const canStart = task => !unavailable && keysFor(task).length > 0 && !isBusy(task);
        const emit = () => onChange?.();
        function refresh() {
            if (pending) return pending;
            stopped = false;
            timer?.();
            timer = null;
            pending = (async () => {
                try {
                    const result = (await request(endpoint + '/status')).data?.status;
                    if (!result || !Array.isArray(result.busy_sources) || !result.task_sources
                        || !Array.isArray(result.active_runs) || !Array.isArray(result.runs)) {
                        throw new Error('扫描状态契约不完整');
                    }
                    status = result;
                    unavailable = false;
                    failures = 0;
                    emit();
                    const activeIds = new Set(status.active_runs.map(run => run.run_id));
                    for (const run of status.active_runs) {
                        if (!watched.has(run.run_id)) watched.set(run.run_id, {keys: run.source || [], initiated: false});
                    }
                    for (const [id, task] of watched) {
                        if (activeIds.has(id)) continue;
                        let run = status.runs.find(item => item.run_id === id);
                        if (!run) {
                            try { run = (await request(endpoint + '/runs/' + id + '?limit=1')).data?.run; }
                            catch (_) { continue; }
                        }
                        if (!run || run.running || run.state === 'running') continue;
                        run = {...run, run_id: id};
                        watched.delete(id);
                        if (task.initiated && notified.has(id)) continue;
                        if (task.initiated) {
                            notified.add(id);
                            if (notified.size > 200) notified.delete(notified.values().next().value);
                        }
                        try { onFinish?.(run, task); }
                        catch (error) { console.error('Scan result rendering failed', error); }
                    }
                } catch (_) {
                    // Preserve previously confirmed source ownership on transport errors.
                    unavailable = true;
                    failures += 1;
                } finally {
                    pending = null;
                    emit();
                    if (!stopped) timer = window.GmsResources.timeout(refresh, Math.min(30000, 3000 * 2 ** Math.min(failures, 4)));
                }
                return unavailable ? null : status;
            })();
            return pending;
        }

        async function start(task, mode, title) {
            if (!canStart(task)) return null;
            const keys = [...keysFor(task)];
            keys.forEach(key => starting.add(key));
            emit();
            try {
                const elevationLabel = title ? `执行「${title}」扫描` : '执行 GMS 更新扫描';
                const params = new URLSearchParams({mode});
                keys.forEach(key => params.append('source', key));
                const data = await post(endpoint + '?' + params, elevationLabel);
                const run = data.data?.status;
                if (!data.success || !run?.run_id) throw new Error(data.error || '扫描批次未返回');
                if (!notified.has(run.run_id)) {
                    const existing = watched.get(run.run_id);
                    if (!existing?.initiated) watched.set(run.run_id, {keys, task, title, initiated: !run.joined});
                }
                if (run.running && status) {
                    status.busy_sources = [...new Set([...status.busy_sources, ...(run.source || keys)])];
                }
                return run;
            } catch (error) {
                if (!error?.elevationDeclined && error.status !== 409) onError?.(error, title);
                return null;
            } finally {
                if (pending) await pending;
                await refresh();
                keys.forEach(key => starting.delete(key));
                emit();
            }
        }

        function stop() { stopped = true; timer?.(); timer = null; }
        window.GmsResources.listen(window, 'pagehide', stop);
        window.GmsResources.listen(window, 'pageshow', event => { if (event.persisted && status) refresh(); });
        return {refresh, start, stop, keysFor, isBusy, canStart,
            get status() { return status; }, get unavailable() { return unavailable; }};
    }
    window.GmsScanController = Object.freeze({create, taskForTab});
})();
