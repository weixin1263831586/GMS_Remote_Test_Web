// Shared staged-task presentation. All stages, percentages and elapsed times
// come from the task owner; this component never simulates progress.
(() => {
    const labels = {
        waiting: '等待', running: '检查中',
        passed: '通过', skipped: '跳过',
        failed: '失败', stopping: '正在停止',
        cancelled: '已取消',
    };
    function stageTone(state) {
        if (window.GmsStatusSemantics) {
            return window.GmsStatusSemantics.taskToneClass(state);
        }
        return ({running: 'is-info', passed: 'is-success', failed: 'is-danger', stopping: 'is-warning'})[state] || '';
    }
    function node(tag, className, text) {
        const el = document.createElement(tag);
        if (className) el.className = className;
        if (text !== undefined) el.textContent = text;
        return el;
    }
    function elapsed(value) {
        if (!Number.isFinite(value) || value < 0) return '—';
        if (typeof formatDuration === 'function') {
            return formatDuration(value, {unit: 's', style: 'clock', fallback: '—'});
        }
        return window.GmsLiveClock ? window.GmsLiveClock.format(value) : '—';
    }
    window.GmsTaskProgress = Object.freeze({
        elapsed,
        render(container, task) {
            if (!container) return;
            const stages = Array.isArray(task?.stages) ? task.stages : [];
            container.hidden = !stages.length;
            if (!stages.length) { container.replaceChildren(); return; }
            const progress = Number.isFinite(task.progress)
                ? Math.max(0, Math.min(100, task.progress)) : null;
            const signature = JSON.stringify([progress, stages.map(stage =>
                [stage.id, stage.label, stage.state, stage.elapsed_seconds])]);
            if (container.dataset.snapshot === signature) return;
            container.dataset.snapshot = signature;
            const track = node('div', 'modal-progress-track');
            track.setAttribute('role', 'progressbar');
            track.setAttribute('aria-label', '任务阶段完成度');
            track.setAttribute('aria-valuemin', '0');
            track.setAttribute('aria-valuemax', '100');
            if (progress !== null) track.setAttribute('aria-valuenow', String(progress));
            const fill = node('div', 'modal-progress-fill');
            fill.style.width = (progress ?? 0) + '%';
            track.append(fill);
            const list = node('div', 'ui-form-grid ui-task-stage-grid');
            for (const stage of stages) {
                const label = labels[stage.state] || '未知';
                const tone = stageTone(stage.state);
                const row = node('div', 'ui-task-stage-row');
                row.dataset.taskStage = stage.id;
                row.dataset.stageState = stage.state;
                row.append(node('span', 'ui-task-stage-name', stage.label));
                const duration = node('span', 'ui-meta', elapsed(stage.elapsed_seconds));
                if (stage.state === 'running' && window.GmsLiveClock) {
                    const parsedStart = stage.started_at
                        ? (typeof parseTimestampMillis === 'function'
                            ? parseTimestampMillis(String(stage.started_at))
                            : new Date(String(stage.started_at)).getTime())
                        : NaN;
                    const startMs = Number.isFinite(parsedStart)
                        ? parsedStart
                        : window.GmsLiveClock.startMsFromElapsed(stage.elapsed_seconds);
                    if (Number.isFinite(startMs)) {
                        duration.dataset.liveElapsedStart = String(startMs);
                        duration.dataset.liveElapsedFormat = 'clock';
                    }
                }
                row.append(duration, node('span', 'ui-status' + (tone ? ' ' + tone : ''), label));
                list.append(row);
            }
            container.replaceChildren(track, list);
            window.GmsLiveClock?.sync();
        },
        reset(container) {
            if (!container) return;
            delete container.dataset.snapshot;
            container.hidden = true;
            container.replaceChildren();
            window.GmsLiveClock?.sync();
        },
    });
})();
