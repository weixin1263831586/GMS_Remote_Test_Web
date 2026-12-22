// ==================== 统一传输客户端 (`/api/transfers`) ====================

function transferHttpError(status, result) {
    const detail = result && result.detail;
    let message = `HTTP ${status}`;
    if (typeof detail === 'string' && detail) {
        message = detail;
    } else if (detail && typeof detail === 'object') {
        message = detail.message || JSON.stringify(detail);
    } else if (result && result.error) {
        message = result.error;
    }
    const error = new Error(message);
    error.status = status;
    error.elevationRequired = Boolean(
        detail && typeof detail === 'object' && detail.elevation_required
    );
    return error;
}

async function parseErrorResponse(resp) {
    let payload = null;
    try {
        payload = await resp.json();
    } catch {
        payload = null;
    }
    return transferHttpError(resp.status, payload);
}

// 与后端 foundation/uploads.py 保持一致的统一分片策略（32 MiB / 4 并发）。
export const DEFAULT_CHUNK_SIZE_BYTES = 32 * 1024 * 1024;
export const DEFAULT_CHUNK_CONCURRENCY = 4;

/**
 * 单请求带进度上传（用于小文件，如 APK 分析上传 `/api/apk/upload`）。
 */
export async function uploadFileWithProgress(file, url, options = {}) {
    const { onProgress = null, onStart = null, onComplete = null, onError = null, signal } = options;
    signal?.throwIfAborted();

    if (onStart) onStart();

    const formData = new FormData();
    formData.append('file', file);
    const xhr = window.gmsCreateXhr();
    try {
        await window.gmsSendXhr(xhr, 'POST', url, formData, {
            signal,
            onUploadProgress: (e) => {
                if (e.lengthComputable && onProgress) {
                    onProgress((e.loaded / e.total) * 100, e.loaded, e.total);
                }
            },
        });
        if (xhr.status !== 200) throw new Error(`HTTP ${xhr.status}`);
        let result;
        try {
            result = JSON.parse(xhr.responseText);
        } catch {
            throw new Error('Invalid response');
        }
        if (onComplete) onComplete(result);
        return result;
    } catch (error) {
        if (onError && error?.name !== 'AbortError') onError(error);
        throw error;
    }
}

/**
 * 统一底层协议 `/api/transfers` 浏览器上传客户端（并发 pwrite 分片 + 秒传 + 断点续传 + 提权恢复）。
 */
export async function uploadViaUnifiedTransfer(file, options = {}) {
    const {
        chunkSize = DEFAULT_CHUNK_SIZE_BYTES,
        concurrent = DEFAULT_CHUNK_CONCURRENCY,
        maxRetries = 3,
        sha256 = '',
        fingerprint = '',
        transferId = null,
        onProgress = null,
        onResume = null,
        onReElevate = null,
        signal: callerSignal = null,
    } = options;

    const signals = [];
    if (window.GmsDocumentAbort?.signal) signals.push(window.GmsDocumentAbort.signal);
    if (callerSignal) signals.push(callerSignal);
    const signal = signals.length > 1
        ? AbortSignal.any(signals)
        : (signals[0] || undefined);
    signal?.throwIfAborted();

    const runOnce = async (resumeTransferId) => {
        const initResp = await fetch('/api/transfers', {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                filename: file.name,
                size_bytes: file.size,
                chunk_size: chunkSize,
                sha256,
                fingerprint,
                transfer_id: resumeTransferId,
            }),
            signal,
        });
        if (!initResp.ok) {
            throw await parseErrorResponse(initResp);
        }
        const session = await initResp.json();
        if (session.status === 'completed') {
            if (onProgress) onProgress(100, file.size, file.size);
            return session;
        }
        const tid = session.transfer_id;
        const completedRanges = Array.isArray(session.completed_ranges) ? session.completed_ranges : [];
        let uploadedBytes = Number(session.uploaded_bytes || 0);
        if (uploadedBytes > 0 && typeof onResume === 'function') {
            onResume(session);
        }
        const isCovered = (start, end) => completedRanges.some(([s, e]) => s <= start && e >= end);
        const offsets = [];
        for (let offset = 0; offset < file.size; offset += chunkSize) {
            const end = Math.min(offset + chunkSize, file.size);
            if (!isCovered(offset, end)) offsets.push([offset, end]);
        }

        const uploadPart = async (start, end) => {
            let lastErr = null;
            for (let attempt = 1; attempt <= maxRetries; attempt++) {
                signal?.throwIfAborted();
                const slice = file.slice(start, end);
                const putResp = await fetch(`/api/transfers/${encodeURIComponent(tid)}/parts/${start}`, {
                    method: 'PUT',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/octet-stream' },
                    body: slice,
                    signal,
                });
                if (putResp.ok) {
                    uploadedBytes = Math.min(file.size, uploadedBytes + (end - start));
                    if (onProgress) {
                        const pct = file.size > 0
                            ? Math.round((uploadedBytes / file.size) * 10000) / 100
                            : 100;
                        onProgress(pct, uploadedBytes, file.size);
                    }
                    return;
                }
                lastErr = await parseErrorResponse(putResp);
                if (lastErr.elevationRequired || putResp.status === 401 || putResp.status === 403) {
                    lastErr.transferId = tid;
                    throw lastErr;
                }
                if (attempt < maxRetries) {
                    await new Promise((r) => setTimeout(r, 1000 * attempt));
                }
            }
            if (lastErr) lastErr.transferId = tid;
            throw lastErr || new Error(`Part upload failed at ${start}`);
        };

        for (let i = 0; i < offsets.length; i += concurrent) {
            const batch = offsets.slice(i, i + concurrent).map(([start, end]) => uploadPart(start, end));
            await Promise.all(batch);
        }

        const completeResp = await fetch(`/api/transfers/${encodeURIComponent(tid)}/complete`, {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ sha256 }),
            signal,
        });
        if (!completeResp.ok) {
            const err = await parseErrorResponse(completeResp);
            err.transferId = tid;
            throw err;
        }
        return completeResp.json();
    };

    try {
        return await runOnce(transferId);
    } catch (uploadError) {
        if (!uploadError?.elevationRequired || typeof onReElevate !== 'function') {
            throw uploadError;
        }
        window.GmsApi?.requireActiveRequest?.(callerSignal);
        const granted = await onReElevate();
        window.GmsApi?.requireActiveRequest?.(callerSignal);
        if (!granted) {
            throw uploadError;
        }
        return runOnce(uploadError.transferId || transferId);
    }
}
