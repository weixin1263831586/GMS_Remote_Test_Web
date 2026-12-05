// ==================== 分块上传优化 ====================

const CHUNK_UPLOAD_DEBUG = false;

function chunkDebugLog(...args) {
    if (CHUNK_UPLOAD_DEBUG) {
        console.log(...args);
    }
}

// 把后端错误响应转成带 HTTP 状态的 Error。detail 可能是结构化对象
// （如 {"message": "Elevation required", "elevation_required": true}），
// 直接塞给 Error 会显示成 "[object Object]"；这里提取可读文案，并暴露
// elevationRequired 供调用方触发管理员提权后续传。
function chunkUploadHttpError(status, result) {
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

// 暂存状态查询是纯元数据读取，正常瞬间返回；响应迟迟不到说明连接或
// 服务端已卡住，中止后由调用方重试，不再无限等待。
const STATUS_RESPONSE_TIMEOUT_MS = 60 * 1000;

/**
 * 分块上传大文件
 * @param {File} file - 要上传的文件
 * @param {string} url - 上传URL
 * @param {Object} options - 配置选项
 * @returns {Promise} 上传结果
 */
async function uploadFileInChunks(file, url, options = {}) {
    const {
        chunkSize = 32 * 1024 * 1024, // 32MB per chunk (优化：更大块减少开销)
        maxRetries = 3,
        onProgress = null,
        onChunkProgress = null,
        concurrent = 8, // 并发上传数 (增加并发)
        resume = false, // 是否支持断点续传
        uploadId: providedUploadId = '',
        contentFingerprint = '',
        extraFormData = null,
        headers = null,
        checkExisting = false,
        signal: callerSignal
    } = options;

    const group = new AbortController();
    const signals = [group.signal, window.GmsDocumentAbort.signal];
    if (callerSignal) signals.push(callerSignal);
    const signal = AbortSignal.any(signals);
    signal.throwIfAborted();

    function waitForRetry(delay) {
        signal.throwIfAborted();
        return new Promise((resolve, reject) => {
            const aborted = () => {
                clearTimeout(timer);
                reject(signal.reason);
            };
            const timer = setTimeout(() => {
                signal.removeEventListener('abort', aborted);
                resolve();
            }, delay);
            signal.addEventListener('abort', aborted, {once: true});
        });
    }

    const fileSize = file.size;
    const totalChunks = Math.ceil(fileSize / chunkSize);
    const uploadId = providedUploadId || (window.crypto && window.crypto.randomUUID
        ? window.crypto.randomUUID()
        : 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, c => {
            const r = Math.random() * 16 | 0;
            const v = c === 'x' ? r : (r & 0x3 | 0x8);
            return v.toString(16);
        }));

    const formatBytes = window.formatBytes;
    chunkDebugLog(`[ChunkUpload] Starting: ${file.name} (${formatBytes(fileSize)})`);
    chunkDebugLog(`[ChunkUpload] Chunk size: ${formatBytes(chunkSize)}, Total chunks: ${totalChunks}`);
    chunkDebugLog(`[ChunkUpload] Concurrent uploads: ${concurrent}`);

    // 已上传的块
    let uploadedChunks = new Set();
    let failedChunks = [];
    let completionResult = null;

    function appendExtraFields(formData) {
        if (!extraFormData) return;
        if (extraFormData instanceof FormData) {
            for (const [key, value] of extraFormData.entries()) {
                formData.append(key, value);
            }
            return;
        }
        Object.entries(extraFormData).forEach(([key, value]) => {
            if (Array.isArray(value)) {
                value.forEach(item => formData.append(key, item));
            } else if (value !== undefined && value !== null) {
                formData.append(key, value);
            }
        });
    }

    async function checkUploadedChunks() {
        const formData = new FormData();
        formData.append('check_chunks', '1');
        formData.append('total_chunks', totalChunks);
        formData.append('upload_id', uploadId);
        formData.append('file_name', file.name);
        formData.append('file_size', fileSize);
        formData.append('chunk_size', chunkSize);
        if (contentFingerprint) formData.append('content_fingerprint', contentFingerprint);
        appendExtraFields(formData);

        const xhr = window.gmsCreateXhr();
        await window.gmsSendXhr(xhr, 'POST', url, formData, {headers, signal, responseTimeoutMs: STATUS_RESPONSE_TIMEOUT_MS});
        signal.throwIfAborted();
        let result = {};
        try {
            result = JSON.parse(xhr.responseText);
        } catch (_e) {
            result = {};
        }
        if (xhr.status < 200 || xhr.status >= 300 || result.success === false) {
            throw chunkUploadHttpError(xhr.status, result);
        }
        return {
            ...result,
            uploaded_chunks: Array.isArray(result.uploaded_chunks) ? result.uploaded_chunks : [],
            chunks_uploaded: result.chunks_uploaded || 0,
            total_chunks: result.total_chunks || totalChunks,
            progress: result.progress || 0,
            uploaded_size: result.uploaded_size || 0,
            total_size: result.total_size || fileSize,
        };
    }

    // 上传单个块
    async function uploadChunk(chunkIndex, retry = 0) {
        signal.throwIfAborted();
        if (uploadedChunks.has(chunkIndex)) {
            return {success: true, skipped: true, chunk_index: chunkIndex};
        }
        const start = chunkIndex * chunkSize;
        const end = Math.min(start + chunkSize, fileSize);
        const chunk = file.slice(start, end);

        const formData = new FormData();
        formData.append('file', chunk, file.name);
        formData.append('chunk_index', chunkIndex);
        formData.append('total_chunks', totalChunks);
        formData.append('upload_id', uploadId);
        formData.append('file_name', file.name);
        formData.append('file_size', fileSize);
        formData.append('chunk_size', chunkSize);
        if (contentFingerprint) formData.append('content_fingerprint', contentFingerprint);
        formData.append('resume', resume ? '1' : '0');
        appendExtraFields(formData);

        try {
            const xhr = window.gmsCreateXhr();
            await window.gmsSendXhr(xhr, 'POST', url, formData, {
                headers,
                signal,
                onUploadProgress: onChunkProgress ? e => {
                    if (e.lengthComputable) {
                        onChunkProgress(chunkIndex, (e.loaded / e.total) * 100, e.loaded, e.total);
                    }
                } : null,
            });
            signal.throwIfAborted();
            let errorResult = {};
            let parsed = true;
            try {
                errorResult = JSON.parse(xhr.responseText || '{}');
            } catch (_error) {
                parsed = false;
            }
            if (xhr.status === 200 && parsed && errorResult.success !== false) {
                const result = errorResult;
                if (result.upload_complete || result.message || (result.data && result.data.uploaded)) {
                    completionResult = result;
                }
                uploadedChunks.add(chunkIndex);
                if (onProgress) {
                    const progress = (uploadedChunks.size / totalChunks) * 100;
                    onProgress(progress, uploadedChunks.size, totalChunks);
                }
                return result;
            }
            if (!parsed && xhr.status < 400) throw new Error('Invalid response');
            throw chunkUploadHttpError(xhr.status, errorResult);
        } catch (error) {
            // 文档/调用方取消（账号切换、页面销毁）不是分片失败：不重试、不告警。
            if (signal.aborted || error?.name === 'AbortError') {
                failedChunks.push(chunkIndex);
                throw error;
            }
            console.warn(`[ChunkUpload] Chunk ${chunkIndex} failed (attempt ${retry + 1}):`, error);

            // 401/403 是会话/权限问题（如管理员提权过期），重试只会白白
            // 重传 32MB 分片并刷爆服务端审计日志；立即抛出，由调用方
            // （固件烧录页）弹出提权框后断点续传。
            if (error && (error.status === 401 || error.status === 403)) {
                failedChunks.push(chunkIndex);
                throw error;
            }
            if (retry < maxRetries) {
                await waitForRetry(1000 * (retry + 1));
                return uploadChunk(chunkIndex, retry + 1);
            } else {
                failedChunks.push(chunkIndex);
                throw error;
            }
        }
    }

    // 并发上传所有块
    try {
        if (resume && checkExisting) {
            const existingStatus = await checkUploadedChunks();
            if (existingStatus.upload_complete && existingStatus.staged) {
                if (onProgress) onProgress(100, totalChunks, totalChunks);
                if (options.onResume) options.onResume(existingStatus);
                return existingStatus;
            }
            const existing = existingStatus.uploaded_chunks || [];
            uploadedChunks = new Set(existing.map(Number).filter(idx => idx >= 0 && idx < totalChunks));
            if (uploadedChunks.size === totalChunks && totalChunks > 0) {
                uploadedChunks.delete(totalChunks - 1);
            }
            if (uploadedChunks.size && onProgress) {
                onProgress((uploadedChunks.size / totalChunks) * 100, uploadedChunks.size, totalChunks);
            }
            if (uploadedChunks.size && options.onResume) {
                options.onResume({
                    ...existingStatus,
                    uploaded_chunks: Array.from(uploadedChunks),
                    chunks_uploaded: uploadedChunks.size,
                    total_chunks: totalChunks,
                    progress: (uploadedChunks.size / totalChunks) * 100,
                });
            }
            chunkDebugLog(`[ChunkUpload] Resume found: ${uploadedChunks.size}/${totalChunks}`);
        }
        const chunks = Array.from({length: totalChunks}, (_, i) => i);

        chunkDebugLog(`[ChunkUpload] Chunks to upload: ${chunks.length}/${totalChunks}`);

        // 分批并发上传
        for (let i = 0; i < chunks.length; i += concurrent) {
            signal.throwIfAborted();
            const batch = chunks.slice(i, i + concurrent).map(index => uploadChunk(index));
            try {
                await Promise.all(batch);
            } catch (error) {
                // Retire every in-flight sibling before returning the original
                // failure (especially before elevation/authorization recovery).
                group.abort();
                await Promise.allSettled(batch);
                throw error;
            }
        }

        signal.throwIfAborted();
        chunkDebugLog(`[ChunkUpload] Completed: ${uploadedChunks.size}/${totalChunks} chunks`);

        if (completionResult) {
            return completionResult;
        }

        return {
            success: true,
            upload_id: uploadId,
            chunks_uploaded: uploadedChunks.size,
            total_chunks: totalChunks,
            file_name: file.name,
            file_size: fileSize
        };
    } catch (error) {
        if (error?.name !== 'AbortError') console.error('[ChunkUpload] Failed:', error);
        const uploadError = error instanceof Error ? error : new Error(error?.error || String(error));
        uploadError.upload_id = uploadId;
        uploadError.uploaded_chunks = Array.from(uploadedChunks);
        uploadError.failed_chunks = failedChunks;
        throw uploadError;
    }
}

/**
 * 使用分块上传替换原有的上传函数
 */
async function uploadFileWithProgress(file, url, options = {}) {
    const {
        onProgress = null,
        onStart = null,
        onComplete = null,
        onError = null,
        useChunkUpload = true, // 是否使用分块上传
        chunkSize = 8 * 1024 * 1024, // 8MB
        signal
    } = options;

    // 小文件（< 100MB）使用普通上传
    if (!useChunkUpload || file.size < 100 * 1024 * 1024) {
        chunkDebugLog('[Upload] Using regular upload for small file');
        return uploadFileRegular(file, url, { onProgress, onStart, onComplete, onError, signal });
    }

    // 大文件使用分块上传
    chunkDebugLog('[Upload] Using chunked upload for large file');

    if (onStart) onStart();

    try {
        const result = await uploadFileInChunks(file, url, {
            chunkSize,
            onProgress,
            signal,
            concurrent: 8
        });

        if (onComplete) onComplete(result);
        return result;
    } catch (error) {
        if (onError && error?.name !== 'AbortError') onError(error);
        throw error;
    }
}

/**
 * 普通上传（用于小文件）
 */
async function uploadFileRegular(file, url, options = {}) {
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
    } catch (error) {
        if (onError && error?.name !== 'AbortError') onError(error);
        throw error;
    }
    if (xhr.status !== 200) throw new Error(`HTTP ${xhr.status}`);
    let result;
    try {
        result = JSON.parse(xhr.responseText);
    } catch (e) {
        throw new Error('Invalid response');
    }
    if (onComplete) onComplete(result);
    return result;
}

/**
 * 带管理员提权恢复的分片上传（从 firmware-burn.js 抽出为独立模块，
 * 该页因此超出了前端尺寸预算）。大文件分片上传可能超过 30 分钟的管理员
 * 提权 TTL：过期后分片请求返回 403 elevation_required，此处弹框（由调用
 * 方通过 onReElevate 提供）重新提权后按断点续传重试一次，已上传分片不
 * 会浪费。非提权类错误、或调用方取消提权时，原错误原样抛出。
 */
async function uploadChunksWithElevationRecovery(file, url, options = {}) {
    const { onReElevate = null, ...uploadOptions } = options;
    try {
        return await uploadFileInChunks(file, url, uploadOptions);
    } catch (uploadError) {
        if (!uploadError?.elevationRequired) {
            throw uploadError;
        }
        window.GmsApi.requireActiveRequest(uploadOptions.signal);
        const granted = typeof onReElevate === 'function' && await onReElevate();
        window.GmsApi.requireActiveRequest(uploadOptions.signal);
        if (!granted) {
            throw uploadError;
        }
        return uploadFileInChunks(file, url, {
            ...uploadOptions,
            resume: true,
            checkExisting: true
        });
    }
}

// 导出到全局
window.uploadFileInChunks = uploadFileInChunks;
window.uploadFileWithProgress = uploadFileWithProgress;
window.uploadChunksWithElevationRecovery = uploadChunksWithElevationRecovery;
