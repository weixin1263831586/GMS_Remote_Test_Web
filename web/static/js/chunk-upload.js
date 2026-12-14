(function () {
    const loadTransfer = () => import('/static/js/uploads/chunk-transfer.js');
    for (const name of ['uploadFileInChunks', 'uploadFileWithProgress', 'uploadChunksWithElevationRecovery']) {
        window[name] = async (file, url, options) => {
            window.GmsApi.requireActiveRequest(options?.signal);
            const transfer = await loadTransfer();
            return transfer[name](file, url, options);
        };
    }
})();
