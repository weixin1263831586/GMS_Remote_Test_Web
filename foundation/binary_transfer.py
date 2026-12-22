"""Compatibility shim re-exporting unified staging primitives from `foundation.transfer`."""

from foundation.transfer.staging import (
    STAGE_META_SUFFIX,
    RangeCallableSource,
    StagedBinaryResult,
    publish_staged_file,
    remove_stage_artifacts,
    stage_resumable_binary,
    sweep_stale_stage_partials,
)


__all__ = [
    "STAGE_META_SUFFIX",
    "RangeCallableSource",
    "StagedBinaryResult",
    "publish_staged_file",
    "remove_stage_artifacts",
    "stage_resumable_binary",
    "sweep_stale_stage_partials",
]
