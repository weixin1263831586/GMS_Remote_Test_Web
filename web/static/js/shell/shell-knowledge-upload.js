// Knowledge workspace upload modal, drop-zone and XHR progress helpers; bundled via data-shell-runtime.
        function kbSetUploadStatus(message = '', percent = null, liveStartMs = NaN) {
            const status = document.getElementById('kb-upload-status');
            if (!status) return;
            ModalManager.setMinimizedTitle('kb-upload-modal', [message, percent === null ? '' : typeof percent === 'number' ? percent + '%' : percent].filter(Boolean).join(' · '));
            if (percent === null) {
                status.textContent = message;
                window.GmsLiveClock?.sync();
                return;
            }
            let label = status.querySelector('.kb-upload-label');
            let value = status.querySelector('.kb-upload-percent');
            if (!label || !value) {
                label = document.createElement('span');
                label.className = 'kb-upload-label';
                value = document.createElement('span');
                value.className = 'kb-upload-percent';
                status.replaceChildren(label, value);
            }
            label.textContent = message;
            label.title = message;
            value.textContent = typeof percent === 'number' ? `${percent}%` : percent;
            if (Number.isFinite(liveStartMs)) {
                value.dataset.liveElapsedStart = String(liveStartMs);
                value.dataset.liveElapsedFormat = 'clock';
                value.dataset.liveElapsedPrefix = '耗时 ';
            } else {
                delete value.dataset.liveElapsedStart;
            }
            window.GmsLiveClock?.sync();
        }

        function kbBindUploadDropZone() {
            if (kbState.uploadDropBound) return;
            const zone = document.getElementById('kb-upload-drop-zone');
            if (!zone) return;
            zone.addEventListener('dragover', event => {
                event.preventDefault();
                event.stopPropagation();
                if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy';
            });
            zone.addEventListener('drop', event => {
                event.preventDefault();
                event.stopPropagation();
                const files = Array.from(event.dataTransfer?.files || []);
                if (!files.length) return;
                if (kbState.policyImport && files.some(file => !/\.(pdf|html?)$/i.test(file.name))) {
                    kbSetUploadStatus('外部规范仅支持 PDF / HTML 文件。');
                    return;
                }
                void kbHandleFileSelect({files});
            });
            kbState.uploadDropBound = true;
        }

        function kbOpenVersionUpload() {
            const doc = kbState.currentDoc;
            if (!doc?.read_only || !kbCanManageDocument(doc) || kbState.historyVersion) return;
            kbOpenUpload(doc.source === 'authorized_policy_import' || (doc.tags || []).includes('external-policy-ai-approved'), doc.doc_id);
        }

        function kbOpenUpload(policy = false, versionDocId = '') {
            if (kbState.uploadBusy || ModalManager.isMinimized('kb-upload-modal')) { kbRestoreUpload(); return; }
            if (kbState.treeBusy) return;
            if (versionDocId ? !kbCanManageDocument() || kbState.currentDocId !== versionDocId
                : policy ? state.currentUser?.role !== 'admin' || !state.elevated : !kbCanManageSpace()) return;
            kbBindUploadDropZone();
            kbState.versionUploadId = typeof versionDocId === 'string' ? versionDocId : '';
            kbState.policyImport = policy === true;
            const input = document.getElementById('kb-upload-input');
            if (!input.dataset.defaultAccept) input.dataset.defaultAccept = input.accept || '*/*';
            input.accept = kbState.policyImport ? '.pdf,.html,.htm' : input.dataset.defaultAccept;
            input.multiple = !kbState.versionUploadId;
            document.querySelector('#kb-upload-modal .modal-title').textContent = kbState.versionUploadId ? '上传新版本' : '上传文件到知识库';
            document.querySelector('#kb-upload-modal .tech-intro').textContent = kbState.versionUploadId
                ? '上传新的原始文件，保留历史版本并更新知识索引。' : '将文件加入当前知识库目录，上传后解析为只读正文。';
            if (kbState.spaces.find(space => space.space_id === kbState.currentSpace)?.visibility === 'public') {
                document.querySelector('#kb-upload-modal .tech-intro').textContent += ' 当前为公共知识库，文件及历史版本将向所有登录用户开放，请确认有共享授权且不含私人凭据。';
            }
            input.value = '';
            kbSetUploadStatus();
            ModalManager.open('kb-upload-modal');
        }
        function kbMinimizeUpload() {
            const status = document.getElementById('kb-upload-status');
            const parts = [...status.children].map(node => node.textContent);
            ModalManager.minimize('kb-upload-modal', parts.join(' · ') || status.textContent || '等待选择文件');
        }
        function kbRestoreUpload() { ModalManager.restore('kb-upload-modal'); }
        function kbCloseUpload() {
            if (kbState.uploadBusy && ModalManager.isOpen('kb-upload-modal')) { kbMinimizeUpload(); return; }
            if (!kbState.uploadBusy) ModalManager.close('kb-upload-modal');
        }

        function kbUploadTransport(uploadId, onProgress) {
            return async (url, options) => {
                const xhr = window.gmsCreateXhr();
                await window.gmsSendXhr(xhr, options.method, url, options.body, {
                    headers: {'X-GMS-Upload-ID': uploadId},
                    signal: options.signal,
                    onUploadProgress: event => {
                        if (!event.lengthComputable || event.total <= 0) return;
                        const stagePercent = Math.floor(100 * event.loaded / event.total);
                        onProgress('uploading', Math.floor(20 * event.loaded / event.total), {stagePercent});
                        if (event.loaded >= event.total) onProgress('received', 20);
                    },
                });
                return {status: xhr.status, ok: xhr.status >= 200 && xhr.status < 300,
                    headers: {get: name => xhr.getResponseHeader(name)},
                    json: async () => JSON.parse(xhr.responseText)};
            };
        }

        async function kbUploadWithProgress(url, form, onProgress) {
            const uploadId = Array.from(crypto.getRandomValues(new Uint8Array(16)),
                byte => byte.toString(16).padStart(2, '0')).join('');
            let milestone = 0;
            let latest = {phase: 'uploading', percent: 0};
            const started = performance.now();
            const startedEpochMs = window.GmsLiveClock ? window.GmsLiveClock.now() : Date.now();
            const render = () => {
                const elapsed = Math.max(0, Math.floor((performance.now() - started) / 1000));
                onProgress(latest, elapsed, startedEpochMs);
            };
            const update = (phase, value, details = {}) => {
                if (Number.isFinite(value) && value >= milestone) {
                    milestone = Math.min(100, value);
                    latest = {...details, phase, percent: milestone};
                    render();
                }
            };
            update('uploading', 0);
            const polling = window.gmsStartPolling(async signal => {
                try {
                    const progress = await kbFetch('/api/knowledge/upload/progress/' + uploadId, {signal});
                    if (progress?.phase !== 'inactive') update(progress.phase, progress.percent, progress);
                } finally {
                    if (!signal.aborted) render();
                }
            }, {interval: 2500, immediate: true});
            try {
                const doc = await kbFetch(url, {method:'POST', body:form}, kbUploadTransport(uploadId, update));
                update('complete', 100);
                return doc;
            } finally {
                polling.stop();
            }
        }

        async function kbHandleFileSelect(input) {
            const files = Array.from(input?.files || []);
            if (input && typeof input.value === 'string') input.value = '';
            if (!files.length || kbState.uploadBusy || kbState.treeBusy) return;
            const target = kbState.versionUploadId;
            if (target ? !kbCanManageDocument() || kbState.currentDocId !== target
                : kbState.policyImport ? state.currentUser?.role !== 'admin' || !state.elevated : !kbCanManageSpace()) {
                kbSetUploadStatus('当前知识库只读，无法上传文件。');
                return;
            }
            if (target && files.length !== 1) { kbSetUploadStatus('更新版本时仅可上传一个文件。'); return; }
            const space = kbState.policyImport ? 'gms' : kbState.currentSpace;
            const parent = kbState.policyImport ? '' : kbState.currentParent;
            const generation = kbState.docGeneration;
            kbState.uploadBusy = true;
            const closeChip = document.querySelector('#kb-upload-minimized [data-click="kbCloseUpload"]');
            if (closeChip) closeChip.disabled = true;
            let lastDocId = '';
            let duplicates = 0, historical = 0;
            try {
                for (let i = 0; i < files.length; i++) {

                    const form = new FormData();
                    form.append('file', files[i]);
                    form.append('space_id', space);
                    form.append('parent_id', parent);
                    if (kbState.policyImport) form.append('tags', 'external-policy-ai-approved');
                    const url = target ? '/api/knowledge/docs/' + encodeURIComponent(target) + '/versions/upload' : '/api/knowledge/upload';
                    const labels = {uploading: '上传中', received: '等待解析', parsing: '准备解析',
                        preflight: '检查 PDF', waiting_decoder: '等待解析资源', converting: 'Docling / OCR 解析',
                        reconciling: '校对原文', exporting: '导出图文', ocr_retry: '补充 OCR',
                        serializing: '整理解析产物', extracting: '提取文档正文',
                        saving: '保存及索引', finalizing: '正在完成', complete: '已完成'};
                    const doc = await kbUploadWithProgress(url, form, (progress, elapsed, startedEpochMs) => {
                        const {phase, percent, completed, total} = progress;
                        const measured = Number.isInteger(completed) && Number.isInteger(total)
                            && total > 0 && completed >= 0 && completed <= total;
                        const pages = measured ? (phase === 'ocr_retry'
                            ? ` · 第 ${Math.min(completed + 1, total)}/${total} 页` : ` · ${completed}/${total} 页`)
                            : Number.isInteger(total) && total > 0 ? ` · 共 ${total} 页` : '';
                        const time = `${String(Math.floor(elapsed / 60)).padStart(2, '0')}:${String(elapsed % 60).padStart(2, '0')}`;
                        const showElapsed = phase !== 'uploading' && phase !== 'complete' && !(measured && phase !== 'ocr_retry');
                        const value = phase === 'uploading' ? (progress.stagePercent ?? 0) + '%'
                            : phase === 'complete' ? '100%'
                            : measured && phase !== 'ocr_retry' ? '阶段 ' + Math.floor(completed * 100 / total) + '%' : '耗时 ' + time;
                        kbSetUploadStatus(
                            `${labels[phase] || '处理中'}${pages} · ${i + 1}/${files.length}: ${files[i].name}`,
                            value,
                            showElapsed ? startedEpochMs : NaN,
                        );
                    });
                    lastDocId = doc.doc_id;
                    if (doc.import_status === 'duplicate') duplicates++;
                    if (doc.import_status === 'existing_version') historical++;
                }
                const background = !ModalManager.isOpen('kb-upload-modal');
                ModalManager.close('kb-upload-modal');
                if (background && !duplicates && !historical) showToast('知识库上传已完成', 'success');
                if (!target && (duplicates || historical)) {
                    showToast(`新增 ${files.length - duplicates - historical} 份，已存在 ${duplicates} 份，历史版本 ${historical} 份，未重复导入`, 'info');
                }
                await kbRefreshAll();
                if (!background && lastDocId && generation === kbState.docGeneration) await kbOpenDoc(lastDocId);
            } catch (e) {
                if (!window.GmsDocumentAbort.signal.aborted) {
                    kbSetUploadStatus(e.message || '上传失败');
                    if (!ModalManager.isOpen('kb-upload-modal')) showToast(e.message || '上传失败', 'error');
                }
            } finally {
                kbState.uploadBusy = false;
                if (closeChip) closeChip.disabled = false;
            }
        }
