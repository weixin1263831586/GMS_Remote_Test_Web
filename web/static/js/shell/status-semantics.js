/* Single source of truth for cross-page device, task, and review status semantics. */
(() => {
    const TONE_CLASS = Object.freeze({
        success: 'is-success',
        info: 'is-info',
        warning: 'is-warning',
        danger: 'is-danger',
        accent: 'is-accent',
        neutral: '',
    });

    const TONE_COLOR = Object.freeze({
        success: 'var(--success-color)',
        info: 'var(--info-color)',
        warning: 'var(--warning-color)',
        danger: 'var(--danger-color)',
        accent: 'var(--primary-color)',
        neutral: 'var(--text-muted)',
    });

    const DEVICE_STATE_META = Object.freeze({
        online: Object.freeze({tone: 'success', icon: 'check', label: '在线', detailLabel: 'ADB 在线'}),
        available: Object.freeze({tone: 'success', icon: 'check', label: '可用', detailLabel: 'ADB 在线'}),
        fastboot: Object.freeze({tone: 'info', icon: 'bolt', label: 'Fastboot', detailLabel: 'Fastboot'}),
        loader: Object.freeze({tone: 'info', icon: 'chip', label: 'Loader', detailLabel: 'Loader'}),
        maskrom: Object.freeze({tone: 'warning', icon: 'chip', label: 'MaskROM', detailLabel: 'MaskROM'}),
        usb_only: Object.freeze({tone: 'warning', icon: 'plug', label: 'ADB 未连接', detailLabel: 'ADB 未连接'}),
        unauthorized: Object.freeze({tone: 'warning', icon: 'lock', label: '未授权', detailLabel: 'ADB 未授权'}),
        unresponsive: Object.freeze({tone: 'danger', icon: 'error', label: 'ADB 无响应', detailLabel: 'ADB 无响应'}),
        offline: Object.freeze({tone: 'neutral', icon: 'close', label: '离线', detailLabel: '离线'}),
        unknown: Object.freeze({tone: 'neutral', icon: 'info', label: '未知', detailLabel: '连接未知'}),
        allocated: Object.freeze({tone: 'warning', icon: 'lock', label: '已分配', detailLabel: '已占用'}),
        occupied: Object.freeze({tone: 'warning', icon: 'lock', label: '已占用', detailLabel: '已占用'}),
        busy: Object.freeze({tone: 'warning', icon: 'lock', label: '忙碌', detailLabel: '忙碌'}),
        draining: Object.freeze({tone: 'warning', icon: 'lock', label: '停止派发', detailLabel: '停止派发'}),
        reserved: Object.freeze({tone: 'accent', icon: 'clock', label: '已预留', detailLabel: '已预留'}),
        external_busy: Object.freeze({tone: 'danger', icon: 'lock', label: '外部占用', detailLabel: '外部占用'}),
        external: Object.freeze({tone: 'danger', icon: 'lock', label: '外部占用', detailLabel: '外部占用'}),
        free: Object.freeze({tone: 'neutral', icon: 'unlock', label: '未占用', detailLabel: '未占用'}),
    });

    const DEVICE_ALIASES = Object.freeze({
        'rockusb-loader': 'loader',
        rockusb: 'loader',
        'rockusb-maskrom': 'maskrom',
        absent: 'offline',
    });

    const TASK_TONE = Object.freeze({
        // Terminal success
        completed: 'success',
        succeeded: 'success',
        passed: 'success',
        ready: 'success',
        converged: 'success',
        artifact_ready: 'success',
        flash_completed: 'success',
        flash_verified: 'success',
        done: 'success',
        dispatched: 'success',
        connected: 'success',
        enabled: 'success',
        // Active / in-progress
        running: 'info',
        running_baseline: 'info',
        verifying: 'info',
        full_regression: 'info',
        loading: 'info',
        analyzing: 'info',
        snapshotting: 'info',
        collecting: 'info',
        report_collecting: 'info',
        reporting: 'info',
        created: 'info',
        assigned: 'info',
        dispatching: 'info',
        jenkins_building: 'info',
        artifact_fetching: 'info',
        flashing: 'info',
        aoa_recovering: 'info',
        gsi_flashing: 'info',
        gsi_verifying: 'info',
        bootloader_preparing: 'info',
        bootloader_verifying: 'info',
        post_flash_verifying: 'info',
        wifi_connecting: 'info',
        testing: 'info',
        test_running: 'info',
        // Waiting / attention / pausing
        queued: 'warning',
        pending: 'warning',
        leasing: 'warning',
        stopping: 'warning',
        stale: 'warning',
        timeout: 'warning',
        partial: 'warning',
        awaiting_triage: 'warning',
        awaiting_approval: 'warning',
        ready_full_regression: 'warning',
        jenkins_queued: 'warning',
        waiting_device: 'warning',
        device_locked: 'warning',
        // Failure / fault
        failed: 'danger',
        error: 'danger',
        halted: 'danger',
        worker_lost: 'danger',
        unavailable: 'danger',
        artifact_missing: 'danger',
        // Neutral / stopped / skipped
        cancelled: 'neutral',
        idle: 'neutral',
        waiting: 'neutral',
        skipped: 'neutral',
        disconnected: 'neutral',
        paused: 'neutral',
        manual: 'neutral',
        unknown: 'neutral',
    });

    const SEVERITY_TONE = Object.freeze({
        critical: 'danger',
        high: 'danger',
        error: 'danger',
        bad: 'danger',
        warning: 'warning',
        warn: 'warning',
        medium: 'warning',
        info: 'info',
        ok: 'success',
        success: 'success',
        low: 'neutral',
        unknown: 'neutral',
    });

    const CHANGE_TONE = Object.freeze({
        added: 'success',
        modified: 'warning',
        removed: 'danger',
    });

    const VERIFICATION_TONE = Object.freeze({
        active: 'success',
        approved: 'success',
        verified: 'success',
        ok: 'success',
        fact: 'success',
        enabled: 'success',
        dispatched: 'success',
        pending: 'warning',
        stale: 'warning',
        expired: 'warning',
        draft: 'warning',
        unverified: 'warning',
        inference: 'info',
        planned: 'info',
        bad: 'danger',
        failed: 'danger',
        error: 'danger',
        unstable: 'danger',
        revoked: 'neutral',
        disabled: 'neutral',
        paused: 'neutral',
        manual: 'neutral',
        skipped: 'neutral',
    });

    const PIPELINE_STAGES = Object.freeze([
        'queued', 'jenkins_queued', 'jenkins_building', 'artifact_ready', 'artifact_fetching',
        'waiting_device', 'device_locked', 'flashing', 'flash_completed',
        'aoa_recovering', 'post_flash_verifying', 'flash_verified',
        'gsi_flashing', 'gsi_verifying', 'bootloader_preparing', 'bootloader_verifying',
        'wifi_connecting',
        'testing', 'test_running', 'report_collecting', 'analyzing', 'reporting', 'completed',
    ]);

    const STAGE_LABELS_ZH = Object.freeze({
        queued: '排队',
        jenkins_queued: '构建排队',
        jenkins_building: '编译中',
        artifact_fetching: '固件下载中',
        artifact_ready: '固件就绪',
        waiting_device: '等待设备',
        device_locked: '设备已锁',
        flashing: '刷机中',
        flash_completed: '刷机完成',
        aoa_recovering: '恢复 USB 调试',
        gsi_flashing: 'GSI 镜像烧写中',
        gsi_verifying: 'GSI 版本校验中',
        bootloader_preparing: 'Bootloader 准备中',
        bootloader_verifying: 'Bootloader 校验中',
        post_flash_verifying: '固件校验中',
        flash_verified: '固件已校验',
        wifi_connecting: '连接并验证 Wi-Fi',
        testing: '启动测试',
        test_running: '测试中',
        report_collecting: '收集报告',
        analyzing: '分析中',
        reporting: '上报中',
        completed: '完成',
    });

    const FAILURE_STATUSES = Object.freeze([
        'failed', 'jenkins_failed', 'artifact_missing', 'flash_failed', 'aoa_failed',
        'wifi_failed', 'test_failed', 'analysis_failed', 'reporting_failed',
    ]);

    const FAILURE_STAGE_INDEX = Object.freeze({
        jenkins_failed: PIPELINE_STAGES.indexOf('jenkins_building'),
        artifact_missing: PIPELINE_STAGES.indexOf('artifact_ready'),
        flash_failed: PIPELINE_STAGES.indexOf('post_flash_verifying'),
        aoa_failed: PIPELINE_STAGES.indexOf('aoa_recovering'),
        wifi_failed: PIPELINE_STAGES.indexOf('wifi_connecting'),
        test_failed: PIPELINE_STAGES.indexOf('test_running'),
        analysis_failed: PIPELINE_STAGES.indexOf('analyzing'),
        reporting_failed: PIPELINE_STAGES.indexOf('reporting'),
    });

    const TASK_LABELS_ZH = Object.freeze({
        online: '在线', offline: '离线', busy: '忙碌', draining: '停止派发',
        available: '可用', allocated: '已分配', reserved: '已预留',
        external_busy: '外部占用', unauthorized: '未授权', unknown: '未知',
        fastboot: 'Fastboot', loader: 'Loader', maskrom: 'MaskROM',
        usb_only: 'ADB 未连接', unresponsive: 'ADB 无响应',
        created: '已创建', leasing: '分配设备', assigned: '已分配',
        dispatching: '派发中', running: '运行中', stopping: '停止中',
        collecting: '收集报告', worker_lost: '主机失联',
        ...STAGE_LABELS_ZH,
        cancelled: '已取消',
        failed: '失败',
        jenkins_failed: '构建失败',
        artifact_missing: '固件缺失',
        flash_failed: '刷机失败',
        aoa_failed: 'USB 调试恢复失败',
        wifi_failed: 'Wi-Fi 验证失败',
        test_failed: '测试失败',
        analysis_failed: '分析失败',
        reporting_failed: '上报失败',
    });

    const GERRIT_TONE = Object.freeze({
        merged: 'success',
        new: 'warning',
        open: 'warning',
        partial: 'warning',
        draft: 'info',
        submitted: 'info',
        missing: 'danger',
        abandoned: 'neutral',
        unknown: 'neutral',
    });

    const CLUSTER_DASH_STATES = Object.freeze([
        'available',
        'allocated',
        'reserved',
        'external_busy',
        'fastboot',
        'loader',
        'maskrom',
        'usb_only',
        'unauthorized',
        'unresponsive',
        'unknown',
    ]);

    function normalizeKey(value) {
        return String(value || '').trim().toLowerCase();
    }

    function canonicalDeviceState(value) {
        const key = normalizeKey(value);
        if (!key) return 'unknown';
        return DEVICE_ALIASES[key] || (Object.prototype.hasOwnProperty.call(DEVICE_STATE_META, key) ? key : 'unknown');
    }

    function toneClass(tone) {
        return Object.prototype.hasOwnProperty.call(TONE_CLASS, tone) ? TONE_CLASS[tone] : '';
    }

    function toneColor(tone) {
        return Object.prototype.hasOwnProperty.call(TONE_COLOR, tone) ? TONE_COLOR[tone] : TONE_COLOR.neutral;
    }

    function deviceMeta(value) {
        return DEVICE_STATE_META[canonicalDeviceState(value)] || DEVICE_STATE_META.unknown;
    }

    function deviceTone(value) {
        return deviceMeta(value).tone;
    }

    function deviceToneClass(value) {
        return toneClass(deviceTone(value));
    }

    function deviceColor(value) {
        return toneColor(deviceTone(value));
    }

    function deviceLabel(value, {detail = false} = {}) {
        const meta = deviceMeta(value);
        return detail ? meta.detailLabel : meta.label;
    }

    function taskTone(value) {
        const key = normalizeKey(value);
        if (!key) return 'neutral';
        if (Object.prototype.hasOwnProperty.call(TASK_TONE, key)) return TASK_TONE[key];
        if (key.endsWith('_failed')) return 'danger';
        return 'neutral';
    }

    function taskToneClass(value) {
        return toneClass(taskTone(value));
    }

    function statusTone(value) {
        const key = normalizeKey(value);
        if (!key) return 'neutral';
        const aliased = DEVICE_ALIASES[key] || key;
        if (Object.prototype.hasOwnProperty.call(DEVICE_STATE_META, aliased)) {
            return DEVICE_STATE_META[aliased].tone;
        }
        return taskTone(key);
    }

    function statusToneClass(value) {
        return toneClass(statusTone(value));
    }

    function gerritTone(value) {
        const key = normalizeKey(value);
        return Object.prototype.hasOwnProperty.call(GERRIT_TONE, key) ? GERRIT_TONE[key] : 'neutral';
    }

    function gerritToneClass(value) {
        return toneClass(gerritTone(value));
    }

    function isDeviceSelectable(value) {
        const canonical = canonicalDeviceState(value);
        return canonical === 'available' || canonical === 'online';
    }

    function severityTone(value) {
        const key = normalizeKey(value);
        return Object.prototype.hasOwnProperty.call(SEVERITY_TONE, key) ? SEVERITY_TONE[key] : 'neutral';
    }

    function severityToneClass(value) {
        return toneClass(severityTone(value));
    }

    function changeTone(value) {
        const key = normalizeKey(value);
        return Object.prototype.hasOwnProperty.call(CHANGE_TONE, key) ? CHANGE_TONE[key] : 'neutral';
    }

    function changeToneClass(value) {
        return toneClass(changeTone(value));
    }

    function verificationTone(value) {
        const key = normalizeKey(value);
        return Object.prototype.hasOwnProperty.call(VERIFICATION_TONE, key) ? VERIFICATION_TONE[key] : 'neutral';
    }

    function verificationToneClass(value) {
        return toneClass(verificationTone(value));
    }

    function statusLabel(value) {
        const key = normalizeKey(value);
        if (!key) return '';
        const aliased = DEVICE_ALIASES[key] || key;
        return TASK_LABELS_ZH[key] || TASK_LABELS_ZH[aliased] || (DEVICE_STATE_META[aliased] ? DEVICE_STATE_META[aliased].label : String(value || ''));
    }

    window.GmsStatusSemantics = Object.freeze({
        TONE_CLASS,
        TONE_COLOR,
        DEVICE_STATE_META,
        CLUSTER_DASH_STATES,
        PIPELINE_STAGES,
        STAGE_LABELS_ZH,
        FAILURE_STATUSES,
        FAILURE_STAGE_INDEX,
        TASK_LABELS_ZH,
        normalizeKey,
        canonicalDeviceState,
        isDeviceSelectable,
        toneClass,
        toneColor,
        deviceMeta,
        deviceTone,
        deviceToneClass,
        deviceColor,
        deviceLabel,
        taskTone,
        taskToneClass,
        statusTone,
        statusToneClass,
        statusLabel,
        gerritTone,
        gerritToneClass,
        severityTone,
        severityToneClass,
        changeTone,
        changeToneClass,
        verificationTone,
        verificationToneClass,
    });
})();
