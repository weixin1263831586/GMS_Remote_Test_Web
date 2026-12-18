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
    """Wire firmware staging reclamation into the ops sweeper (ADR 0030).

    Firmware chunk staging owns the reclamation policy for merged images
    (retry window, in-flight burn and merge locks); the unattended ops sweep
    must not walk another feature's staging layout, so it triggers this
    capability instead. Called once from the composition root.
    """
    from foundation.ops_port import configure_upload_staging_janitor

    from .chunk_uploads import sweep_staging_sessions

    configure_upload_staging_janitor(sweep_staging_sessions)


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
