(function () {
    const loadTransfer = () => import('/static/js/uploads/chunk-transfer.js?v=5b4739e15951');
    for (const name of ['uploadFileInChunks', 'uploadFileWithProgress', 'uploadChunksWithElevationRecovery']) {
        window[name] = async (file, url, options) => {
            window.GmsApi.requireActiveRequest(options?.signal);
            const transfer = await loadTransfer();
            return transfer[name](file, url, options);
        };
    }
})();
