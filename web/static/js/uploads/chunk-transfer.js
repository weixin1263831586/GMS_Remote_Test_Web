// ==================== 分块上传优化 ====================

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
// 与后端 foundation/uploads.py 保持一致的统一分片策略（32 MiB / 4 并发）。
export const DEFAULT_CHUNK_SIZE_BYTES = 32 * 1024 * 1024;
export const DEFAULT_CHUNK_CONCURRENCY = 4;

/**
 * 分块上传大文件
 * @param {File} file - 要上传的文件
 * @param {string} url - 上传URL
 * @param {Object} options - 配置选项
 * @returns {Promise} 上传结果
 */
export async function uploadFileInChunks(file, url, options = {}) {
    const {
        chunkSize = DEFAULT_CHUNK_SIZE_BYTES,
        maxRetries = 3,
        onProgress = null,
        onChunkProgress = null,
        concurrent = DEFAULT_CHUNK_CONCURRENCY,
        resume = false, // 是否支持断点续传
        uploadId: providedUploadId = '',
        contentFingerprint = '',
        fingerprintScheme = 'sampled-sha256-v1',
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

    async function waitForRetry(delay) {
        signal.throwIfAborted();
        if (!await window.GmsResources.sleep(delay, {signal})) throw signal.reason;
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

    function appendFingerprintFields(formData) {
        if (!contentFingerprint) return;
        formData.append('content_fingerprint', contentFingerprint);
        // 声明的摘要只覆盖首/中/尾三段抽样加文件身份，服务端必须知道用哪套
        // 公式回算；file_last_modified 参与摘要计算，缺了就无从核对。
        if (fingerprintScheme) {
            formData.append('fingerprint_scheme', fingerprintScheme);
            formData.append('file_last_modified', String(file.lastModified || 0));
        }
    }

    async function checkUploadedChunks() {
        const formData = new FormData();
        formData.append('check_chunks', '1');
        formData.append('total_chunks', totalChunks);
        formData.append('upload_id', uploadId);
        formData.append('file_name', file.name);
        formData.append('file_size', fileSize);
        formData.append('chunk_size', chunkSize);
        appendFingerprintFields(formData);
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
        appendFingerprintFields(formData);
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
        }
        const chunks = Array.from({length: totalChunks}, (_, i) => i);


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
export async function uploadFileWithProgress(file, url, options = {}) {
    const {
        onProgress = null,
        onStart = null,
        onComplete = null,
        onError = null,
        useChunkUpload = true, // 是否使用分块上传
        chunkSize = DEFAULT_CHUNK_SIZE_BYTES,
        concurrent = DEFAULT_CHUNK_CONCURRENCY,
        signal
    } = options;

    // 小文件（< 100MB）使用普通上传
    if (!useChunkUpload || file.size < 100 * 1024 * 1024) {
        return uploadFileRegular(file, url, { onProgress, onStart, onComplete, onError, signal });
    }

    // 大文件使用分块上传

    if (onStart) onStart();

    try {
        const result = await uploadFileInChunks(file, url, {
            chunkSize,
            onProgress,
            signal,
            concurrent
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
        if (xhr.status !== 200) throw new Error(`HTTP ${xhr.status}`);
        let result;
        try {
            result = JSON.parse(xhr.responseText);
        } catch (e) {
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
 * 带管理员提权恢复的分片上传（从 firmware-burn.js 抽出为独立模块，
 * 该页因此超出了前端尺寸预算）。大文件分片上传可能超过 30 分钟的管理员
 * 提权 TTL：过期后分片请求返回 403 elevation_required，此处弹框（由调用
 * 方通过 onReElevate 提供）重新提权后按断点续传重试一次，已上传分片不
 * 会浪费。非提权类错误、或调用方取消提权时，原错误原样抛出。
 */
export async function uploadChunksWithElevationRecovery(file, url, options = {}) {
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
