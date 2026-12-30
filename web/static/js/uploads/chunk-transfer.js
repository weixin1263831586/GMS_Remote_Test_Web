// ==================== 统一传输客户端 (`/api/transfers`) ====================

function sha256Fallback(data) {
    const K = [
        0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
        0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
        0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
        0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
        0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
        0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
        0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
        0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
    ];
    const H = new Uint32Array([
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19
    ]);
    const len = data.length;
    const paddedLen = Math.ceil((len + 9) / 64) * 64;
    const buf = new Uint8Array(paddedLen);
    buf.set(data, 0);
    buf[len] = 0x80;
    const view = new DataView(buf.buffer);
    const bitLen = len * 8;
    view.setUint32(paddedLen - 8, Math.floor(bitLen / 0x100000000), false);
    view.setUint32(paddedLen - 4, bitLen >>> 0, false);
    const W = new Uint32Array(64);
    const rotr = (x, n) => (x >>> n) | (x << (32 - n));
    for (let offset = 0; offset < paddedLen; offset += 64) {
        for (let i = 0; i < 16; i++) W[i] = view.getUint32(offset + i * 4, false);
        for (let i = 16; i < 64; i++) {
            const s0 = rotr(W[i - 15], 7) ^ rotr(W[i - 15], 18) ^ (W[i - 15] >>> 3);
            const s1 = rotr(W[i - 2], 17) ^ rotr(W[i - 2], 19) ^ (W[i - 2] >>> 10);
            W[i] = (W[i - 16] + s0 + W[i - 7] + s1) >>> 0;
        }
        let [a, b, c, d, e, f, g, h] = H;
        for (let i = 0; i < 64; i++) {
            const S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
            const ch = (e & f) ^ (~e & g);
            const t1 = (h + S1 + ch + K[i] + W[i]) >>> 0;
            const S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
            const maj = (a & b) ^ (a & c) ^ (b & c);
            const t2 = (S0 + maj) >>> 0;
            h = g; g = f; f = e; e = (d + t1) >>> 0;
            d = c; c = b; b = a; a = (t1 + t2) >>> 0;
        }
        H[0] = (H[0] + a) >>> 0; H[1] = (H[1] + b) >>> 0;
        H[2] = (H[2] + c) >>> 0; H[3] = (H[3] + d) >>> 0;
        H[4] = (H[4] + e) >>> 0; H[5] = (H[5] + f) >>> 0;
        H[6] = (H[6] + g) >>> 0; H[7] = (H[7] + h) >>> 0;
    }
    return Array.from(H, v => v.toString(16).padStart(8, '0')).join('');
}

export async function getFirmwareUploadFingerprint(file) {
    const sampleSize = 64 * 1024;
    const offsets = [
        0,
        Math.max(0, Math.floor((file.size - sampleSize) / 2)),
        Math.max(0, file.size - sampleSize),
    ];
    const samples = await Promise.all(
        offsets.map(offset => file.slice(offset, Math.min(file.size, offset + sampleSize)).arrayBuffer())
    );
    const metadata = new TextEncoder().encode(
        `${file.name}\0${file.size}\0${file.lastModified || 0}\0`
    );
    const totalLength = metadata.byteLength + samples.reduce((sum, sample) => sum + sample.byteLength, 0);
    const input = new Uint8Array(totalLength);
    input.set(metadata, 0);
    let cursor = metadata.byteLength;
    for (const sample of samples) {
        input.set(new Uint8Array(sample), cursor);
        cursor += sample.byteLength;
    }
    if (globalThis.crypto?.subtle?.digest) {
        const digest = await globalThis.crypto.subtle.digest('SHA-256', input);
        return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
    }
    return sha256Fallback(input);
}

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
    const details = result && result.details;
    error.elevationRequired = Boolean(
        (detail && typeof detail === 'object' && detail.elevation_required)
        || (details && typeof details === 'object' && details.elevation_required)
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

// 与后端 foundation/transfer/uploads.py 保持一致的统一分片策略（32 MiB / 4 并发）。
export const DEFAULT_CHUNK_SIZE_BYTES = 32 * 1024 * 1024;
export const DEFAULT_CHUNK_CONCURRENCY = 4;

/**
 * 单请求带进度上传（用于兼容少量小文件表单接口）。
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
        const initResp = await window.GmsApi.requestRaw('/api/transfers', {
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
                const putResp = await window.GmsApi.requestRaw(`/api/transfers/${encodeURIComponent(tid)}/parts/${start}`, {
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

        const completeResp = await window.GmsApi.requestRaw(`/api/transfers/${encodeURIComponent(tid)}/complete`, {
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
