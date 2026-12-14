"""Bootloader lock/unlock batch reporting and exit-code contract.

Both commands must share one per-device report: the Controller answers a fully
settled batch with its success envelope and a partly settled batch with an
error envelope that still carries every per-device record. The tests drive the
real dispatcher with a stubbed ``api_call`` so the JSON envelope, the process
exit status and the human output are all the production ones.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "agent" / "gms-remote-test" / "runtime" / "gms-remote-test.sh"
SCRIPT_ARG = SCRIPT.as_posix()
BASH = os.environ.get("SHELL", "")
if Path(BASH).name.lower() not in {"bash", "bash.exe"} or not Path(BASH).is_file():
    BASH = "bash"

EXIT_OPERATION = 7
EXIT_PARTIAL = 7
EXIT_NETWORK = 6
EXIT_USAGE = 2

LOCK = "gms-rt-devices-bootloader-lock"
UNLOCK = "gms-rt-devices-bootloader-unlock"

# HTTP 502 UPSTREAM_FAILURE envelope: one device settled, one applied its
# command without reaching Android. The per-device records live in details.
PARTIAL_RESPONSE = json.dumps({
    "success": False,
    "error": "Device unlock failed: DEV-B: did not reach Android",
    "code": "UPSTREAM_FAILURE",
    "details": {
        "service": "fastboot",
        "results": [
            {"device": "DEV-A", "success": True, "output": "OKAY [0.123s]"},
            {
                "device": "DEV-B",
                "success": False,
                "applied_pending_boot": True,
                "error": "adb 状态: fastboot",
            },
        ],
        "summary": {"total": 2, "success": 1, "failed": 1},
    },
    "next_actions": [{"action": "确认设备当前所处模式"}],
})

SETTLED_RESPONSE = json.dumps({
    "success": True,
    "message": "Device lock operation completed",
    "data": {
        "results": [
            {"device": "DEV-A", "success": True, "output": "OKAY [0.123s]"},
            {"device": "DEV-B", "success": True, "output": "OKAY [0.456s]"},
        ],
        "summary": {"total": 2, "success": 2, "failed": 0},
    },
})


class BootloaderBatchTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        for name in ("config", "state", "home"):
            (self.root / name).mkdir()
        self.endpoint_log = self.root / "endpoints.log"
        self.env = {
            **os.environ,
            "GMS_REMOTE_TEST_SERVER": "https://127.0.0.1:5001",
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_STATE_HOME": str(self.root / "state"),
            "HOME": str(self.root / "home"),
        }

    def run_batch(
        self,
        command: str,
        *args: str,
        response: str,
        status: int = 0,
        json_mode: bool = True,
    ) -> subprocess.CompletedProcess:
        """Dispatch one bootloader command against a canned Controller reply."""
        flags = " --json --non-interactive" if json_mode else ""
        snippet = f'''
_is_test_host() {{ return 1; }}
_resolve_devices() {{ printf '%s\\n' "$1"; }}
GMS_RT_TYPED_READONLY=1
api_call() {{
    printf '%s\\n' "$1" >> {shlex.quote(str(self.endpoint_log))}
    _record_api_exit_code {status}
    printf '%s\\n' {shlex.quote(response)}
    return {status}
}}
_gms_rt_dispatch {command} {' '.join(args)}{flags}
'''
        return subprocess.run(
            [BASH, "-c", f'source "$1"\n{snippet}\n', "bash", SCRIPT_ARG],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.env,
        )

    def envelope(self, result: subprocess.CompletedProcess) -> dict:
        payload = json.loads(result.stdout)  # exactly one document on stdout
        self.assertEqual(result.stdout.count("\n"), 1, result.stdout)
        return payload

    def test_partial_batch_reports_every_device_identically_for_lock_and_unlock(self):
        for command, expected_endpoint, action in (
            (LOCK, "/devices/bootloader-lock", "Bootloader锁定"),
            (UNLOCK, "/devices/bootloader-unlock", "Bootloader解锁"),
        ):
            with self.subTest(command=command):
                self.endpoint_log.write_text("", encoding="utf-8")
                result = self.run_batch(
                    command, "DEV-A", "DEV-B",
                    response=PARTIAL_RESPONSE, status=EXIT_NETWORK,
                )
                self.assertEqual(result.returncode, EXIT_PARTIAL, result.stderr)
                payload = self.envelope(result)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["exit_code"], EXIT_PARTIAL)
                self.assertEqual(payload["command"], command)
                data = payload["data"]
                self.assertEqual(data["action"], action)
                self.assertEqual(data["outcome"], "partial")
                self.assertEqual(data["code"], "UPSTREAM_FAILURE")
                self.assertIn("DEV-B", data["error"])
                self.assertEqual(data["next_actions"], [{"action": "确认设备当前所处模式"}])
                self.assertEqual(
                    data["summary"],
                    {
                        "total": 2,
                        "success": 1,
                        "applied_pending_boot": 1,
                        "unconfirmed": 0,
                        "failed": 0,
                    },
                )
                self.assertEqual(
                    data["results"],
                    [
                        {"device": "DEV-A", "outcome": "ok", "detail": "OKAY [0.123s]"},
                        {
                            "device": "DEV-B",
                            "outcome": "pending",
                            "detail": "adb 状态: fastboot",
                        },
                    ],
                )
                self.assertEqual(
                    self.endpoint_log.read_text(encoding="utf-8").split(),
                    [expected_endpoint],
                )

    def test_applied_batch_without_boot_keeps_the_non_zero_transport_status(self):
        pending_only = json.dumps({
            "success": False,
            "error": "Device lock applied but the device did not reach Android",
            "code": "UPSTREAM_FAILURE",
            "details": {
                "results": [{
                    "device": "DEV-A",
                    "success": False,
                    "applied_pending_boot": True,
                    "error": "设备操作命令已生效，但设备未在 60 秒内启动到 Android",
                }],
                "summary": {"total": 1, "success": 0, "failed": 1},
            },
        })
        for command in (LOCK, UNLOCK):
            for status, expected in ((EXIT_NETWORK, EXIT_NETWORK), (0, EXIT_OPERATION)):
                with self.subTest(command=command, status=status):
                    result = self.run_batch(
                        command, "DEV-A", response=pending_only, status=status,
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)
                    payload = self.envelope(result)
                    self.assertEqual(payload["exit_code"], expected)
                    data = payload["data"]
                    self.assertEqual(data["outcome"], "failed")
                    self.assertEqual(data["summary"]["applied_pending_boot"], 1)
                    self.assertEqual(data["summary"]["failed"], 0)
                    self.assertEqual(data["results"][0]["outcome"], "pending")

    def test_unconfirmed_exit_keeps_the_device_claim_visible(self):
        unconfirmed = json.dumps({
            "success": False,
            "error": "Device unlock: remote command exit could not be confirmed",
            "code": "UPSTREAM_FAILURE",
            "details": {
                "results": [{
                    "device": "DEV-A",
                    "success": False,
                    "retain_lock": True,
                    "error": "Bootloader command exit could not be confirmed",
                }],
                "summary": {"total": 1, "success": 0, "failed": 1},
            },
        })
        result = self.run_batch(UNLOCK, "DEV-A", response=unconfirmed, status=EXIT_NETWORK)
        self.assertEqual(result.returncode, EXIT_NETWORK, result.stderr)
        data = self.envelope(result)["data"]
        self.assertEqual(data["summary"]["unconfirmed"], 1)
        self.assertEqual(data["results"][0]["outcome"], "unconfirmed")
        # A 2xx carrying the same records must not soften the verdict.
        settled_status = self.run_batch(UNLOCK, "DEV-A", response=unconfirmed)
        self.assertEqual(settled_status.returncode, EXIT_OPERATION, settled_status.stderr)

    def test_settled_batch_exits_zero_with_one_envelope(self):
        for command, action in ((LOCK, "Bootloader锁定"), (UNLOCK, "Bootloader解锁")):
            with self.subTest(command=command):
                result = self.run_batch(command, "DEV-A", "DEV-B", response=SETTLED_RESPONSE)
                self.assertEqual(result.returncode, 0, result.stderr)
                payload = self.envelope(result)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["exit_code"], 0)
                self.assertEqual(payload["data"]["outcome"], "completed")
                self.assertEqual(payload["data"]["action"], action)
                self.assertEqual(payload["data"]["summary"]["success"], 2)
                self.assertEqual(
                    [row["outcome"] for row in payload["data"]["results"]],
                    ["ok", "ok"],
                )

    def test_transport_status_survives_a_body_that_is_not_json(self):
        result = self.run_batch(
            LOCK, "DEV-A", response="<html>502 Bad Gateway</html>", status=EXIT_NETWORK,
        )
        self.assertEqual(result.returncode, EXIT_NETWORK, result.stderr)
        payload = self.envelope(result)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["exit_code"], EXIT_NETWORK)
        self.assertIn("502 Bad Gateway", payload["output"])

    def test_empty_body_keeps_the_transport_status(self):
        result = self.run_batch(UNLOCK, "DEV-A", response="", status=EXIT_NETWORK)
        self.assertEqual(result.returncode, EXIT_NETWORK, result.stderr)
        payload = self.envelope(result)
        self.assertEqual(payload["exit_code"], EXIT_NETWORK)
        self.assertFalse(payload["ok"])

    def test_batch_without_per_device_records_keeps_the_transport_status(self):
        for command in (LOCK, UNLOCK):
            with self.subTest(command=command):
                # A 403 scope denial carries no per-device evidence: the CLI must
                # keep the permission status instead of inventing a batch verdict.
                denied = json.dumps({
                    "success": False,
                    "error": "Insufficient permission",
                    "code": "FORBIDDEN",
                    "detail": {"scope_required": "devices.lock"},
                })
                result = self.run_batch(command, "DEV-A", response=denied, status=4)
                self.assertEqual(result.returncode, 4, result.stderr)
                payload = self.envelope(result)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["exit_code"], 4)

    def test_settled_envelope_without_records_still_fails(self):
        empty = json.dumps({
            "success": True,
            "message": "completed",
            "data": {"results": [], "summary": {"total": 0, "success": 0, "failed": 0}},
        })
        for status, expected in ((0, EXIT_OPERATION), (EXIT_NETWORK, EXIT_NETWORK)):
            with self.subTest(status=status):
                result = self.run_batch(LOCK, "DEV-A", response=empty, status=status)
                self.assertEqual(result.returncode, expected, result.stderr)
                payload = self.envelope(result)
                self.assertFalse(payload["ok"], "an empty batch is never success")
                self.assertEqual(payload["exit_code"], expected)

    def test_success_envelope_without_results_key_is_not_success(self):
        # A 2xx body that omits device records entirely must not read as success.
        result = self.run_batch(
            UNLOCK, "DEV-A", response=json.dumps({"success": True, "message": "ok"}),
        )
        self.assertEqual(result.returncode, EXIT_OPERATION, result.stderr)
        payload = self.envelope(result)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["exit_code"], EXIT_OPERATION)

    def test_failure_envelope_with_only_success_records_keeps_a_non_zero_status(self):
        # Contradictory evidence: the Controller says the batch failed while
        # every per-device row claims success. The failure must survive.
        contradictory = json.dumps({
            "success": False,
            "error": "Device lock failed: summary mismatch",
            "code": "UPSTREAM_FAILURE",
            "details": {
                "results": [{"device": "DEV-A", "success": True, "output": "OKAY"}],
                "summary": {"total": 1, "success": 1, "failed": 0},
            },
        })
        for command in (LOCK, UNLOCK):
            for status, expected in ((EXIT_NETWORK, EXIT_NETWORK), (0, EXIT_OPERATION)):
                with self.subTest(command=command, status=status):
                    result = self.run_batch(
                        command, "DEV-A", response=contradictory, status=status,
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)
                    payload = self.envelope(result)
                    self.assertFalse(payload["ok"], "a failure envelope is never success")
                    self.assertEqual(payload["exit_code"], expected)
                    self.assertEqual(payload["data"]["outcome"], "failed")
                    self.assertEqual(payload["data"]["summary"]["success"], 1)
                    self.assertIn("summary mismatch", payload["data"]["error"])

    def test_human_mode_prints_each_device_and_keeps_the_partial_status(self):
        result = self.run_batch(
            UNLOCK, "DEV-A", "DEV-B",
            response=PARTIAL_RESPONSE, status=EXIT_NETWORK, json_mode=False,
        )
        self.assertEqual(result.returncode, EXIT_PARTIAL, result.stderr)
        self.assertIn("✅ DEV-A: OKAY [0.123s]", result.stdout)
        self.assertIn("⏳ DEV-B: 命令已生效", result.stdout)
        self.assertIn("成功 1 台", result.stdout)
        self.assertIn("已生效待开机 1 台", result.stdout)
        self.assertNotIn("Error:", result.stdout)

    def test_missing_device_ids_are_a_usage_error(self):
        for command in (LOCK, UNLOCK):
            with self.subTest(command=command):
                result = self.run_batch(command, response=SETTLED_RESPONSE)
                self.assertEqual(result.returncode, EXIT_USAGE, result.stderr)
                payload = self.envelope(result)
                self.assertEqual(payload["exit_code"], EXIT_USAGE)
                self.assertIn(f"用法: {command}", payload["diagnostics"])


if __name__ == "__main__":
    unittest.main()
