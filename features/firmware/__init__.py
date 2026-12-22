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
    from foundation.ops_port import configure_upload_staging_janitor
    from foundation.transfer import get_active_transfer_store

    configure_upload_staging_janitor(
        lambda max_age=24 * 60 * 60: get_active_transfer_store().sweep_stale(max_age)
    )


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
