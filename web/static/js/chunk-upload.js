(function () {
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
