(() => {
  const load = () => import(window.gmsDeploymentAssetUrl('/static/js/uploads/chunk-transfer.js')).catch((e) => { window.GmsService?.suspect(); throw e; });
  window.getFirmwareUploadFingerprint = async (file) => (await load()).getFirmwareUploadFingerprint(file);
  for (const name of ['uploadFileWithProgress', 'uploadViaUnifiedTransfer']) {
    window[name] = async (...args) => {
      const sig = args[args.length - 1]?.signal;
      window.GmsApi.requireActiveRequest(sig);
      const mod = await load();
      window.GmsApi.requireActiveRequest(sig);
      return mod[name](...args);
    };
  }
})();
