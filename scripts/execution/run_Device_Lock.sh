#!/bin/bash
set -euo pipefail

# 用法:
#   run_Device_Lock.sh <serial> <oem-command|lock|unlock|->
# 说明:
#   - 传入 "-" 时跳过 oem（由 Python 侧执行），仅完成 fastbootd 衔接与重启；
#   - 传入 "lock"/"unlock" 时自动区分 board:<action>（纯 A17/rk3572）与 at-<action>-vboot（旧 vendor）；
#   - 也可直接传入具体 oem 子命令（如 board:lock / at-lock-vboot）。

_current_fastboot="$(command -v fastboot 2>/dev/null || true)"
if [[ -z "$_current_fastboot" || "$_current_fastboot" == "/usr/bin/fastboot" || "$_current_fastboot" == "/bin/fastboot" ]]; then
    for _pt_dir in "${HOME}/Software/platform-tools" "${HOME}/android-sdk/platform-tools"; do
        if [[ -x "${_pt_dir}/fastboot" ]]; then
            export PATH="${_pt_dir}:${PATH}"
            break
        fi
    done
fi

if [[ $# -ne 2 ]]; then
    echo "Usage: $0 <serial> <oem-command|lock|unlock|->" >&2
    exit 1
fi

SERIAL="$1"
ACTION="$2"
. "$(dirname -- "${BASH_SOURCE[0]}")/fastboot_common.sh"

resolve_oem_command() {
    local action="$1" board="" vendor_api="0" product=""
    if ! fastboot devices 2>/dev/null | awk '{print $1}' | grep -Fxq "$SERIAL"; then
        board="$(adb -s "$SERIAL" shell getprop ro.board.platform 2>/dev/null | tr -d '\r[]' || true)"
        vendor_api="$(adb -s "$SERIAL" shell getprop ro.vendor.api_level 2>/dev/null | tr -d '\r[] ' || true)"
        [[ "$vendor_api" =~ ^[0-9]+$ ]] || vendor_api="0"
        adb -s "$SERIAL" reboot bootloader
        local deadline=$((SECONDS + ${BOOTLOADER_WAIT_SECONDS:-120}))
        while ((SECONDS < deadline)) && ! fastboot devices 2>/dev/null | awk '{print $1}' | grep -Fxq "$SERIAL"; do
            sleep 1
        done
    fi
    product="$(fastboot -s "$SERIAL" getvar product 2>&1 || true)"
    local identity="${SERIAL,,} ${board,,} ${product,,}"
    if [[ "$identity" == *"rk3572"* || "$vendor_api" -ge 202604 ]]; then
        echo "board:${action}"
    else
        echo "at-${action}-vboot"
    fi
}

case "$ACTION" in
    -)
        ;;
    lock|unlock)
        OEM_COMMAND="$(resolve_oem_command "$ACTION")"
        fastboot -s "$SERIAL" oem "$OEM_COMMAND"
        ;;
    *)
        fastboot -s "$SERIAL" oem "$ACTION"
        ;;
esac

fastboot -s "$SERIAL" reboot fastboot
wait_for_fastbootd "$SERIAL"
fastboot -s "$SERIAL" reboot
