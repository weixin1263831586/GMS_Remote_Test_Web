#!/bin/bash
set -euo pipefail

if [[ $# -ne 4 && $# -ne 6 ]]; then
    echo "Usage: $0 <serial> <unlock-command> <system.img> <misc.img> [partition image]" >&2
    exit 1
fi

SERIAL="$1"
UNLOCK_COMMAND="$2"
SYSTEM_IMG="$3"
MISC_IMG="$4"
VENDOR_PARTITION="${5:-}"
VENDOR_IMG="${6:-}"

# Reject invalid partition/image combinations before any device operation.
if [[ $# -eq 6 && ( -z "$VENDOR_IMG" || ( "$VENDOR_PARTITION" != "boot" && "$VENDOR_PARTITION" != "vendor_boot" ) ) ]]; then
    echo "Invalid GSI boot image or partition (expected boot or vendor_boot)" >&2
    exit 1
fi

. "$(dirname -- "${BASH_SOURCE[0]}")/fastboot_common.sh"

# Controller/Worker code normally performs this transition so USB/IP can
# re-bind the new gadget identity.  Keep the fallback for direct script use.
if ! is_fastbootd "$SERIAL"; then
    fastboot -s "$SERIAL" oem "$UNLOCK_COMMAND"
    fastboot -s "$SERIAL" reboot fastboot
    wait_for_fastbootd "$SERIAL"
fi

if [[ -n "$SYSTEM_IMG" ]]; then
    fastboot -s "$SERIAL" delete-logical-partition product || true
    fastboot -s "$SERIAL" delete-logical-partition product_a || true
    fastboot -s "$SERIAL" delete-logical-partition product_b || true
    fastboot -s "$SERIAL" flash system "$SYSTEM_IMG"
    fastboot -s "$SERIAL" flash misc "$MISC_IMG"
fi

if [[ -n "$VENDOR_IMG" ]]; then
    fastboot -s "$SERIAL" flash "$VENDOR_PARTITION" "$VENDOR_IMG"
fi

if [[ "${GMS_GSI_DEFER_REBOOT:-0}" != "1" ]]; then
    fastboot -s "$SERIAL" reboot
fi
