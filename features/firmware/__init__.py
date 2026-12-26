"""Firmware flashing and sharing feature."""

from .browser_uploads import assert_uploaded_firmware_owner
from .firmware_api import (
    burn_firmware as burn_firmware,
)
from .firmware_api import (
    get_firmware_upload_progress as get_firmware_upload_progress,
)
from .gsi_burn import GSIBurnRequest
from .shares_api import firmware_share_record_snapshot, list_firmware_shares, resolve_firmware_share_record


def register_firmware_ports() -> None:
    """Wire unified transfer store reclamation into the ops sweeper (ADR 0030)."""
    from foundation.ports.ops import configure_upload_staging_janitor
    from foundation.transfer import get_active_transfer_store

    def _janitor(*, dry_run: bool = False, max_age: int = 24 * 60 * 60) -> dict[str, int]:
        store = get_active_transfer_store()
        if hasattr(store, "sweep_stale_detailed"):
            stats = store.sweep_stale_detailed(max_age, dry_run=dry_run)
            return {
                "removed_sessions": int(stats.get("removed", 0)),
                "freed_bytes": int(stats.get("freed_bytes", 0)),
            }
        if dry_run:
            return {"removed_sessions": 0, "freed_bytes": 0}
        removed = int(store.sweep_stale(max_age) or 0)
        return {"removed_sessions": removed, "freed_bytes": 0}

    configure_upload_staging_janitor(_janitor)


__all__ = [
    "GSIBurnRequest",
    "assert_uploaded_firmware_owner",
    "burn_firmware",
    "firmware_share_record_snapshot",
    "get_firmware_upload_progress",
    "list_firmware_shares",
    "register_firmware_ports",
    "resolve_firmware_share_record",
]
