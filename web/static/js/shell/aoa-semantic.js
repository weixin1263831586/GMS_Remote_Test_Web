// Execute imported or saved semantic profiles; authoring and certification remain server-side.
'use strict';

async function aoaExecuteSemanticStep(index, worker, device, command, onProgress) {
    const metadata = aoaHidMetadata();
    const step = metadata.semantic_template?.steps[index];
    if (!step) throw new Error('语义步骤与当前命令不匹配，请更新模板');
    if (aoaDebugState.id) throw new Error('语义断言需在 USB 恢复后执行，请先结束 HID 调试');
    const payload = await aoaApi('/api/devices/aoa/recover', {method: 'POST', body: {
        worker_id: worker, device, commands: [command], wait_adb_seconds: 0,
        metadata: {...metadata, semantic_template: {...metadata.semantic_template, steps: [step]}}}});
    return aoaAwaitCommand(payload, {trackPlayback: false, onProgress});
}
