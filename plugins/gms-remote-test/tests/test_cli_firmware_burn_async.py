"""gms-rt-burn-firmware argument contract at the real shell entry point.

``--async`` submits one accepted burn and returns before the flash finishes, so
it cannot also block on ``--wait-online``. The rejection must happen after
argument parsing and before any firmware transfer, approval or submission, and
must keep the usage exit code.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
# The generated plugin payload ships the runtime tree as scripts/.
RUNTIME = PACKAGE_ROOT / ("runtime" if (PACKAGE_ROOT / "runtime").is_dir() else "scripts")
FIRMWARE_SH = RUNTIME / "cli" / "firmware.sh"

# Stubs replace the audited transport helpers only, so the assertions can see
# whether the burn reached a transfer/submission step at all.
HARNESS = """\
set -o pipefail
GMS_RT_EXIT_USAGE=2
GMS_RT_EXIT_NETWORK=6
GMS_RT_EXIT_OPERATION=7
GMS_RT_EXIT_PERMISSION=4
SENTINEL="$1"
STUB_RESPONSE="$2"
error() { printf '%s\\n' "$*" >&2; }
warning() { printf '%s\\n' "$*" >&2; }
success() { printf '%s\\n' "$*" >&2; }
touch_call() { printf '%s\\n' "$1" >> "$SENTINEL"; }
check_jq() { return 0; }
_resolve_devices() { printf '%s\\n' "$1"; }
_resolve_ssh_host() { printf '%s\\n' 10.0.0.5 tester 22; }
_copy_firmware_to_test_host() { touch_call copy_firmware_to_test_host; printf '%s\\n' /remote/update.img; }
_post_firmware_burn_async() { touch_call post_firmware_burn_async; printf '%s\\n' "$STUB_RESPONSE"; }
_post_firmware_burn_path() { touch_call post_firmware_burn_path; printf '%s\\n' "$STUB_RESPONSE"; }
_post_firmware_burn_upload() { touch_call post_firmware_burn_upload; printf '%s\\n' "$STUB_RESPONSE"; }
api_call() { touch_call "api_call $*"; printf '%s\\n' "$STUB_RESPONSE"; }
_status_from_http_response() { printf '%s\\n' 200; }
check_http_response() { printf '%s\\n' "$1" | grep -v '^HTTP_STATUS:' | jq -c '.'; return 0; }
source "@FIRMWARE@"
gms-rt-burn-firmware "$@"
"""


@pytest.fixture(name="burn")
def fixture_burn(tmp_path: Path):
    """Run the sourced canonical ``gms-rt-burn-firmware`` with stubbed transport."""
    harness = tmp_path / "harness.sh"
    harness.write_text(HARNESS.replace("@FIRMWARE@", str(FIRMWARE_SH)), encoding="utf-8")
    sentinel = tmp_path / "calls.log"
    image = tmp_path / "update.img"
    image.write_bytes(b"fixture")

    def run(*args: str, response: str = "") -> tuple[subprocess.CompletedProcess, list[str]]:
        sentinel.write_text("", encoding="utf-8")
        completed = subprocess.run(
            ["bash", str(harness), str(sentinel), response, str(image), *args],
            capture_output=True, text=True, check=False,
        )
        calls = [line for line in sentinel.read_text(encoding="utf-8").splitlines() if line]
        return completed, calls

    return run


def test_async_with_wait_online_is_rejected_before_any_transfer(burn):
    completed, calls = burn("--async", "--wait-online")
    assert completed.returncode == 2, completed.stderr
    assert "--wait-online" in completed.stderr and "--async" in completed.stderr
    # 参数冲突在传输/审批/提交之前判定：没有拷贝、没有受理请求。
    assert calls == []


def test_async_with_wait_online_seconds_is_rejected_before_any_transfer(burn):
    completed, calls = burn("--wait-online=900", "--async")
    assert completed.returncode == 2, completed.stderr
    assert calls == []


def test_async_alone_still_submits_the_accepted_burn(burn):
    response = "\n".join([
        json.dumps({"success": True, "data": {"operation_id": "a" * 32, "status": "requested"}}),
        "HTTP_STATUS:200",
    ])
    completed, calls = burn("--async", response=response)
    assert completed.returncode == 0, completed.stderr
    assert "copy_firmware_to_test_host" in calls
    assert "post_firmware_burn_async" in calls
    assert "post_firmware_burn_path" not in calls
    assert "post_firmware_burn_upload" not in calls


def test_wait_online_alone_keeps_the_synchronous_path(burn):
    response = "\n".join([json.dumps({"success": True}), "HTTP_STATUS:200"])
    _completed, calls = burn("--wait-online=1", response=response)
    assert "post_firmware_burn_path" in calls
    assert "post_firmware_burn_async" not in calls
