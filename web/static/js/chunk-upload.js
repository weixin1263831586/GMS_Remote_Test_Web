(function () {
    const loadTransfer = async () => {
        try {
            return await import(window.gmsDeploymentAssetUrl('/static/js/uploads/chunk-transfer.js'));
        } catch (error) {
            window.GmsService?.suspect();
            throw error;
        }
    };
    window.getFirmwareUploadFingerprint = async (file) => {
        const transfer = await loadTransfer();
        return transfer.getFirmwareUploadFingerprint(file);
    };
    for (const name of ['uploadFileWithProgress', 'uploadViaUnifiedTransfer']) {
        window[name] = async (...args) => {
            const opts = args[args.length - 1];
            window.GmsApi.requireActiveRequest(opts?.signal);
            const transfer = await loadTransfer();
            window.GmsApi.requireActiveRequest(opts?.signal);
            return transfer[name](...args);
        };
    }
})();
