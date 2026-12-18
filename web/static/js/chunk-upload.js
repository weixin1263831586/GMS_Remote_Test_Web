(function () {
    window.getFirmwareUploadFingerprint = async function(file) {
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
        const digest = await crypto.subtle.digest('SHA-256', input);
        return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
    };
    const loadTransfer = async () => {
        try {
            return await import(window.gmsDeploymentAssetUrl('/static/js/uploads/chunk-transfer.js'));
        } catch (error) {
            window.GmsService?.suspect();
            throw error;
        }
    };
    for (const name of ['uploadFileInChunks', 'uploadFileWithProgress', 'uploadChunksWithElevationRecovery']) {
        window[name] = async (file, url, options) => {
            window.GmsApi.requireActiveRequest(options?.signal);
            const transfer = await loadTransfer();
            window.GmsApi.requireActiveRequest(options?.signal);
            return transfer[name](file, url, options);
        };
    }
})();
