"""Unified bottom-layer file transfer kernel (Store + HTTP Protocol + Native SSH Stream + Uploads)."""

from foundation.transfer import artifact_commit, uploads
from foundation.transfer.http_protocol import (
    configure_transfer_protocol,
    get_active_transfer_store,
)
from foundation.transfer.http_protocol import router as transfer_router
from foundation.transfer.ssh_stream import (
    NATIVE_SSH_MIN_STREAM_BYTES,
    NativeSshUnavailableError,
    SshEndpoint,
    push_ssh_file_native,
    stream_ssh_file_native,
    upload_via_sftp_pipelined,
    upload_via_ssh,
)
from foundation.transfer.staging import (
    STAGE_META_SUFFIX,
    RangeCallableSource,
    StagedBinaryResult,
    publish_staged_file,
    remove_stage_artifacts,
    stage_resumable_binary,
    sweep_stale_stage_partials,
)
from foundation.transfer.store import (
    MAX_TRANSFER_BYTES,
    MAX_TRANSFER_PART_BYTES,
    TransferSession,
    TransferStore,
    get_transfer_store,
)


__all__ = [
    "MAX_TRANSFER_BYTES",
    "MAX_TRANSFER_PART_BYTES",
    "NATIVE_SSH_MIN_STREAM_BYTES",
    "STAGE_META_SUFFIX",
    "NativeSshUnavailableError",
    "RangeCallableSource",
    "SshEndpoint",
    "StagedBinaryResult",
    "TransferSession",
    "TransferStore",
    "artifact_commit",
    "configure_transfer_protocol",
    "get_active_transfer_store",
    "get_transfer_store",
    "publish_staged_file",
    "push_ssh_file_native",
    "remove_stage_artifacts",
    "stage_resumable_binary",
    "stream_ssh_file_native",
    "sweep_stale_stage_partials",
    "transfer_router",
    "upload_via_sftp_pipelined",
    "upload_via_ssh",
    "uploads",
]
