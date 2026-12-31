"""Firmware flashing and sharing feature."""

from .api import router
from .browser_uploads import assert_uploaded_firmware_owner
from .firmware_api import (
    burn_firmware as burn_firmware,
)
from .firmware_api import (
    burn_firmware_async as burn_firmware_async,
)
from .firmware_api import (
    burn_firmware_status as burn_firmware_status,
)
from .firmware_api import (
    get_firmware_upload_progress as get_firmware_upload_progress,
)
from .gsi_burn import GSIBurnRequest
from .shares_api import (
    check_firmware_share_download,
    firmware_share_record_snapshot,
    list_firmware_shares,
    resolve_firmware_share_record,
)


__all__ = [
    "GSIBurnRequest",
    "assert_uploaded_firmware_owner",
    "burn_firmware",
    "burn_firmware_async",
    "burn_firmware_status",
    "check_firmware_share_download",
    "firmware_share_record_snapshot",
    "get_firmware_upload_progress",
    "list_firmware_shares",
    "resolve_firmware_share_record",
    "router",
]
