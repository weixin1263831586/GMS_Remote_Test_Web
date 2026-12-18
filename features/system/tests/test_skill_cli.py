from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from features.system.tests.skill_cli_mock_server import ApiHandler as _ApiHandler


ROOT = Path(__file__).resolve().parents[3]
HELPER = ROOT / "agent" / "gms-remote-test" / "runtime" / "gms-remote-test.sh"


class SkillCliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _ApiHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def _run(
        self,
        *arguments: str,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as temporary:
            env = os.environ.copy()
            # 沙箱密闭性：剔除宿主机的 profile/凭据环境变量，否则 CLI 按
            # 显式 profile fail-closed（与 test_skill_cli_profile_routing
            # 的隔离模式一致），测试结果随宿主环境漂移。
            for key in ("GMS_RT_PROFILE", "GMS_CURL_CA_CERT", "GMS_AUTH_TOKEN_FILE"):
                env.pop(key, None)
            env.update(
                {
                    "HOME": temporary,
                    "GMS_REMOTE_TEST_SERVER": (
                        f"http://127.0.0.1:{self.server.server_port}"
                    ),
                    # profile/token 按 XDG 优先解析；runner 预置的 XDG_* 指向
                    # 真实 HOME，必须一并钉进临时沙箱。
                    "XDG_CONFIG_HOME": str(Path(temporary) / ".config"),
                    "XDG_DATA_HOME": str(Path(temporary) / ".local" / "share"),
                    "XDG_STATE_HOME": str(Path(temporary) / ".local" / "state"),
                    "GMS_AUTH_COOKIE_JAR": str(Path(temporary) / "session.cookies"),
                    "NO_COLOR": "1",
                }
            )
            return subprocess.run(
                ["bash", str(HELPER), *arguments],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                input=input_text,
                check=False,
                timeout=10,
            )

    def test_capabilities_are_machine_discoverable(self):
        result = self._run("gms-rt-system-capabilities", "--json")
        inventory_result = self._run("gms-rt-system-commands", "--json")

        self.assertEqual(result.returncode, 0, result.stderr)
        envelope = json.loads(result.stdout)
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["data"]["schema_version"], 3)
        self.assertGreater(envelope["data"]["command_count"], 50)
        self.assertNotIn("commands", envelope["data"])
        self.assertEqual(
            envelope["data"]["command_inventory"]["list_command"],
            "gms-rt-system-commands",
        )
        self.assertEqual(inventory_result.returncode, 0, inventory_result.stderr)
        inventory = json.loads(inventory_result.stdout)["data"]
        commands = {
            item["name"]: item for item in inventory["commands"]
        }
        self.assertEqual(envelope["data"]["command_count"], len(commands))
        for name in (
            "gms-rt-system-capabilities",
            "gms-rt-system-command-describe",
            "gms-rt-system-commands",
            "gms-rt-system-update",
            "gms-rt-system-version",
        ):
            self.assertEqual(commands[name]["category"], "system", name)
        for name in (
            "gms-rt-capabilities",
            "gms-rt-command-describe",
            "gms-rt-commands",
            "gms-rt-update",
            "gms-rt-version",
        ):
            self.assertNotIn(name, commands)
        self.assertEqual(commands["gms-rt-system-update"]["mode"], "mutating")
        self.assertEqual(commands["gms-rt-devices-list"]["mode"], "read_only")
        self.assertEqual(commands["gms-rt-devices-console"]["mode"], "read_only")
        self.assertEqual(
            commands["gms-rt-devices-console"]["required_scope"],
            "devices.read",
        )
        self.assertEqual(
            commands["gms-rt-devices-logcat"]["mode"], "interactive"
        )
        self.assertFalse(
            commands["gms-rt-devices-logcat"]["agent_safe_unattended"]
        )
        self.assertEqual(commands["gms-rt-approval-create"]["mode"], "mutating")
        self.assertFalse(
            commands["gms-rt-approval-create"]["agent_safe_unattended"]
        )
        self.assertFalse(commands["gms-rt-agent-enroll"]["requires_auth"])
        self.assertFalse(commands["gms-rt-agent-enroll"]["agent_safe_unattended"])
        self.assertFalse(commands["gms-rt-auth-credential-mode"]["requires_auth"])
        self.assertEqual(
            commands["gms-rt-jobs-cancel"]["required_scope"], "tests.cancel"
        )
        self.assertEqual(
            commands["gms-rt-jobs-list"]["required_scope"], "jobs.read"
        )
        self.assertEqual(
            commands["gms-rt-reports-list"]["required_scope"], "reports.read"
        )
        self.assertTrue(
            all(
                not item["usage"].endswith("[arguments]")
                for item in commands.values()
            )
        )
        self.assertTrue(
            all(
                item["summary"] != "GMS Remote Test CLI operation"
                for item in commands.values()
            )
        )
        self.assertEqual(commands["gms-rt-burn-firmware"]["mode"], "mutating")
        self.assertEqual(commands["gms-rt-terminal-open"]["mode"], "interactive")
        self.assertEqual(
            commands["gms-rt-adb-forward-status"]["mode"],
            "read_only",
        )
        self.assertIn("<job_id>", commands["gms-rt-jobs-wait"]["usage"])
        self.assertTrue(
            commands["gms-rt-jobs-cancel"]["requires_explicit_authorization"]
        )
        self.assertTrue(commands["gms-rt-burn-firmware"]["requires_elevation"])
        for name in (
            "gms-rt-adb-forward-status",
            "gms-rt-desktop-vnc-status",
            "gms-rt-terminal-open",
            "gms-rt-terminal-push",
            "gms-rt-test-suites-result",
            "gms-rt-usbip-connect",
            "gms-rt-usbip-disconnect",
            "gms-rt-usbip-install",
            "gms-rt-users-list",
        ):
            self.assertTrue(commands[name]["requires_elevation"], name)

    def test_human_help_and_api_catalog_cover_every_command(self):
        source = HELPER.read_text(encoding="utf-8") + "\n" + "\n".join(
            path.read_text(encoding="utf-8") for path in sorted((HELPER.parent / "cli").glob("*.sh"))
        )
        implemented = set(re.findall(r"^(gms-rt-[a-z0-9-]+)\(\)", source, re.M))
        helped = self._run("gms-rt-system-help")
        self.assertEqual(helped.returncode, 0, helped.stderr)
        help_names = set(re.findall(r"^\s*(gms-rt-[a-z0-9-]+)", helped.stdout, re.M))
        catalog_path = (
            ROOT
            / "agent"
            / "gms-remote-test"
            / "skill"
            / "references"
            / "api-catalog.md"
        )
        documented = set(
            re.findall(
                r"`(gms-rt-[a-z0-9-]+)(?:\s[^`]*)?`",
                catalog_path.read_text(encoding="utf-8"),
            )
        )

        self.assertEqual(help_names, implemented)
        self.assertEqual(documented, implemented)

    def test_command_description_and_per_invocation_server_override(self):
        described = self._run(
            "gms-rt-system-command-describe",
            "gms-rt-burn-firmware",
            "--json",
        )
        override_url = f"http://127.0.0.1:{self.server.server_port}"
        capabilities = self._run(
            "gms-rt-system-capabilities",
            "--server",
            override_url,
            "--json",
        )

        self.assertEqual(described.returncode, 0, described.stdout)
        command = json.loads(described.stdout)["data"]
        self.assertEqual(command["name"], "gms-rt-burn-firmware")
        self.assertIn("firmware_path", command["usage"])
        self.assertEqual(capabilities.returncode, 0, capabilities.stdout)
        self.assertEqual(
            json.loads(capabilities.stdout)["data"]["server"],
            override_url,
        )

    def test_removed_top_level_system_commands_are_unknown(self):
        for command in (
            "gms-rt-capabilities",
            "gms-rt-command-describe",
            "gms-rt-commands",
            "gms-rt-update",
            "gms-rt-version",
        ):
            result = self._run(command, "--json")
            self.assertEqual(result.returncode, 2, command)
            envelope = json.loads(result.stdout)
            self.assertFalse(envelope["ok"], command)
            self.assertIn("Unknown command", envelope["error"], command)

    def test_json_mode_returns_structured_success(self):
        result = self._run("gms-rt-system-health", "--json", "--non-interactive")

        self.assertEqual(result.returncode, 0, result.stderr)
        envelope = json.loads(result.stdout)
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["exit_code"], 0)
        self.assertEqual(envelope["data"]["status"], "healthy")

    def test_devices_console_lists_ports_and_reads_retained_log(self):
        listed = self._run(
            "gms-rt-devices-console", "--json", "--non-interactive"
        )
        logged = self._run(
            "gms-rt-devices-console",
            "usb-FTDI_TEST-if00-port0",
            "--tail",
            "200",
            "--date",
            "20260910",
            "--json",
            "--non-interactive",
        )

        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(json.loads(listed.stdout)["data"]["data"]["count"], 1)
        self.assertEqual(logged.returncode, 0, logged.stderr)
        self.assertEqual(
            json.loads(logged.stdout)["data"]["data"]["content"],
            "U-Boot ready\n",
        )

    def test_devices_console_assesses_bound_device(self):
        result = self._run(
            "gms-rt-devices-console",
            "--device",
            "DEVICE-1",
            "--worker",
            "worker-a",
            "--json",
            "--non-interactive",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)["data"]["data"]
        self.assertTrue(data["available"])
        self.assertEqual(data["confidence"], "output_verified")

    def test_permission_error_has_stable_exit_code_and_json(self):
        result = self._run("gms-rt-devices-list", "--json", "--non-interactive")

        self.assertEqual(result.returncode, 4, result.stdout)
        envelope = json.loads(result.stdout)
        self.assertFalse(envelope["ok"])
        self.assertEqual(envelope["exit_code"], 4)
        self.assertTrue(envelope["data"]["detail"]["elevation_required"])
        self.assertIn("gms-rt-auth-elevate", envelope["diagnostics"])

    def test_unknown_command_is_a_json_usage_error(self):
        result = self._run("gms-rt-does-not-exist", "--json")

        self.assertEqual(result.returncode, 2)
        envelope = json.loads(result.stdout)
        self.assertFalse(envelope["ok"])
        self.assertEqual(envelope["exit_code"], 2)

    def test_invalid_global_option_value_honors_json_contract(self):
        result = self._run(
            "gms-rt-system-health",
            "--timeout",
            "invalid",
            "--json",
        )

        self.assertEqual(result.returncode, 2)
        envelope = json.loads(result.stdout)
        self.assertFalse(envelope["ok"])
        self.assertEqual(envelope["exit_code"], 2)
        self.assertIn("--timeout", envelope["error"])

    def test_conflict_and_business_failure_exit_codes(self):
        conflict = self._run(
            "gms-rt-config-update",
            "example",
            "value",
            "--json",
            "--non-interactive",
        )
        failed_operation = self._run(
            "gms-rt-vpn-connect",
            "--json",
            "--non-interactive",
        )

        self.assertEqual(conflict.returncode, 5)
        self.assertEqual(json.loads(conflict.stdout)["exit_code"], 5)
        self.assertEqual(failed_operation.returncode, 7)
        self.assertEqual(json.loads(failed_operation.stdout)["exit_code"], 7)

    def test_delete_requests_keep_their_http_method(self):
        result = self._run(
            "gms-rt-reports-delete",
            "2026.07.28_12.00.00",
            "--json",
            "--non-interactive",
        )

        self.assertEqual(result.returncode, 0, result.stdout)
        envelope = json.loads(result.stdout)
        self.assertTrue(envelope["data"]["deleted"])

    def test_non_interactive_login_does_not_prompt(self):
        result = self._run(
            "gms-rt-auth-login",
            "admin",
            "--non-interactive",
            "--json",
        )

        self.assertEqual(result.returncode, 2)
        envelope = json.loads(result.stdout)
        self.assertFalse(envelope["ok"])
        self.assertIn("--password-stdin", envelope["diagnostics"])

    def test_elevation_reads_password_from_stdin_without_echoing_it(self):
        secret = "Admin-secret-2026!"
        result = self._run(
            "gms-rt-auth-elevate",
            "admin",
            "--password-stdin",
            "--non-interactive",
            "--json",
            input_text=f"{secret}\n",
        )

        self.assertEqual(result.returncode, 0, result.stdout)
        envelope = json.loads(result.stdout)
        self.assertTrue(envelope["data"]["elevated"])
        self.assertNotIn(secret, result.stdout)
        self.assertNotIn(secret, result.stderr)

    def test_adb_proxy_cli_uses_worker_aware_payloads(self):
        _ApiHandler.requests.clear()

        started = self._run(
            "gms-rt-adb-forward-start",
            "worker-source",
            "worker-target",
            "SERIAL-1",
            "SERIAL-2",
        )
        stopped = self._run(
            "gms-rt-adb-forward-stop",
            "worker-source",
            "worker-target",
        )

        self.assertEqual(started.returncode, 0, started.stderr)
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertIn(
            (
                "/api/adb-forward/start",
                {
                    "source_worker_id": "worker-source",
                    "target_worker_id": "worker-target",
                    "devices": ["SERIAL-1", "SERIAL-2"],
                },
            ),
            _ApiHandler.requests,
        )
        self.assertIn(
            (
                "/api/adb-forward/stop",
                {
                    "source_worker_id": "worker-source",
                    "target_worker_id": "worker-target",
                },
            ),
            _ApiHandler.requests,
        )

    def test_factory_reset_requires_confirmation_and_preserves_devices(self):
        command = "gms-rt-devices-factory-reset"
        _ApiHandler.requests.clear()
        denied = self._run(command, "SERIAL-1", "--json", "--non-interactive")
        self.assertEqual(denied.returncode, 2, denied.stdout + denied.stderr)
        self.assertFalse(any(path == "/api/devices/factory-reset"
                             for path, _ in _ApiHandler.requests))
        result = self._run(command, "SERIAL-1", "SERIAL-2", "--yes",
                           "--json", "--non-interactive")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(("/api/devices/factory-reset", {"devices": ["SERIAL-1", "SERIAL-2"]}),
                      _ApiHandler.requests)
        catalog = json.loads(self._run("gms-rt-system-commands", "--json").stdout)
        entry = next(item for item in catalog["data"]["commands"] if item["name"] == command)
        self.assertEqual(entry["mode"], "mutating")
        self.assertTrue(entry["requires_elevation"])
        self.assertTrue(entry["requires_explicit_authorization"])
        self.assertFalse(entry["agent_safe_unattended"])

    def test_reboot_modes_share_one_command_and_guarded_worker_route(self):
        for mode, action in (("system", "reboot"), ("bootloader", "reboot_bootloader"),
                             ("recovery", "reboot_recovery"), ("fastbootd", "reboot_fastbootd")):
            with self.subTest(mode=mode):
                _ApiHandler.requests.clear()
                result = self._run("gms-rt-devices-reboot", "SERIAL-1", "SERIAL-2",
                                   "--mode", mode, "--worker", "worker-a", "--json")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(("/api/cluster/devices/actions", {
                    "devices": ["SERIAL-1", "SERIAL-2"], "worker_id": "worker-a",
                    "action": action,
                }), _ApiHandler.requests)
        _ApiHandler.requests.clear()
        result = self._run("gms-rt-devices-reboot", "SERIAL-1", "--mode", "invalid", "--json")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(_ApiHandler.requests)
        result = self._run("gms-rt-devices-wake", "SERIAL-1", "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(("/api/devices/wake-screen", {"devices": ["SERIAL-1"]}), _ApiHandler.requests)

    def test_new_read_commands_and_removed_serial_burn(self):
        for args in (("gms-rt-cluster-command-status", "cmd-1"),
                     ("gms-rt-cluster-command-events", "cmd-1"),
                     ("gms-rt-test-logs-list",)):
            result = self._run(*args, "--json")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = self._run("gms-rt-burn-serial", "--json")
        self.assertEqual(result.returncode, 2)
        inventory = json.loads(self._run("gms-rt-system-commands", "--json").stdout)["data"]["commands"]
        entries = {entry["name"]: entry for entry in inventory}
        self.assertNotIn("gms-rt-burn-serial", entries)
        self.assertFalse(any(name.startswith("gms-rt-devices-reboot-") for name in entries))
        for name in ("redmine-issue-fetch", "apk-analyze-attachment", "system-skills",
                     "apk-download", "redmine-attachment-download"):
            self.assertFalse(entries["gms-rt-" + name]["agent_safe_unattended"])

    def test_domain_queries_and_human_only_contract(self):
        for args in (
            ("gms-rt-aoa-profiles",), ("gms-rt-aoa-profile-show", "profile-1"),
            ("gms-rt-aoa-certifications",), ("gms-rt-knowledge-spaces",),
            ("gms-rt-knowledge-documents",), ("gms-rt-knowledge-read", "doc-1"),
            ("gms-rt-knowledge-versions", "doc-1"), ("gms-rt-firmware-shares",),
            ("gms-rt-reports-diagnosis-show", "diag-1"),
            ("gms-rt-suites-files", "worker-a", "suite"),
            ("gms-rt-suites-search", "worker-a", "suite", "apk"),
            ("gms-rt-gerrit-search", "status:open"), ("gms-rt-gerrit-review-queue",),
        ):
            with self.subTest(command=args[0]):
                result = self._run(*args, "--json")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = self._run("gms-rt-aoa-recover", "worker-a", "SERIAL-1", "profile-1", "--json")
        self.assertEqual(result.returncode, 2)
        inventory = json.loads(self._run("gms-rt-system-commands", "--json").stdout)["data"]["commands"]
        entries = {entry["name"]: entry for entry in inventory}
        for name in ("aoa-profiles", "knowledge-spaces", "firmware-shares", "gerrit-search"):
            self.assertTrue(entries["gms-rt-" + name]["human_session_required"])
            self.assertFalse(entries["gms-rt-" + name]["agent_safe_unattended"])
        self.assertTrue(all(entry["mode"] != "unclassified" for entry in inventory))

    def test_exact_installed_package_detail(self):
        result = self._run("gms-rt-devices-packages", "SERIAL-1", "detail", "com.example", "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["data"]["data"]["version_code"], 42)
        invalid = self._run("gms-rt-devices-packages", "SERIAL-1", "detail", "com.example;id", "--json")
        self.assertEqual(invalid.returncode, 2, invalid.stdout)

    def test_resource_mutations_require_confirmation_before_network(self):
        for args in (
            ("gms-rt-suites-download", "worker-a", "https://example.invalid/a.zip", "a" * 64, "a.zip"),
            ("gms-rt-suites-extract", "worker-a", "/suites/a.zip", "a"),
            ("gms-rt-knowledge-sync", "source-1"),
            ("gms-rt-knowledge-ask", "question"),
            ("gms-rt-devices-review-release", "SERIAL-1", "claim-1", "1",
             "verified remote exit", '[{"id":"claim-1","generation":1}]'),
        ):
            with self.subTest(command=args[0]):
                _ApiHandler.requests.clear()
                result = self._run(*args, "--json", "--non-interactive")
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertFalse(_ApiHandler.requests)

    def test_review_release_requires_current_fences_even_in_dry_run(self):
        _ApiHandler.requests.clear()
        for args in (
            ("SERIAL-1", "claim-1", "1"),
            ("SERIAL-1", "claim-1", "1", "verified exit", '[{"id":"claim-1","generation":1}]'),
        ):
            preview = self._run("gms-rt-devices-review-release", *args, "--dry-run", "--json")
            self.assertEqual(preview.returncode, 0, preview.stdout + preview.stderr)
            self.assertFalse(json.loads(preview.stdout)["data"]["request_sent"])
        legacy = self._run("gms-rt-devices-review-release", "SERIAL-1", "old reason", "--dry-run", "--json")
        self.assertEqual(legacy.returncode, 2, legacy.stdout + legacy.stderr)
        self.assertFalse(_ApiHandler.requests)

    def test_worker_receipt_wait_and_digest_verification(self):
        result = self._run("gms-rt-cluster-command-status", "cmd-1", "--wait", "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = self._run("gms-rt-cluster-command-status", "cmd-partial", "--wait", "--json")
        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        for digest, expected in (("a" * 64, 0), ("b" * 64, 7)):
            result = self._run("gms-rt-suites-verify", "a.zip", digest, "--json")
            self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)["data"]["verified"], expected == 0)

    def test_typed_resource_preview_and_accepted_submission(self):
        args = ("gms-rt-suites-download", "worker-a", "https://example.invalid/a.zip", "a" * 64, "a.zip")
        _ApiHandler.requests.clear()
        preview = self._run(*args, "--dry-run", "--json")
        self.assertEqual(preview.returncode, 0, preview.stdout + preview.stderr)
        self.assertFalse(json.loads(preview.stdout)["data"]["request_sent"])
        self.assertFalse(_ApiHandler.requests)
        submitted = self._run(*args, "--yes", "--json")
        self.assertEqual(submitted.returncode, 5, submitted.stdout + submitted.stderr)
        self.assertEqual(json.loads(submitted.stdout)["data"]["command_id"], "cmd-1")
        self.assertEqual(_ApiHandler.requests, [
            ("/api/cluster/suites/download", {
                "worker_id": "worker-a", "url": "https://example.invalid/a.zip",
                "sha256": "a" * 64, "filename": "a.zip",
            }),
        ])

    def test_registry_has_unique_explicit_risk_metadata(self):
        result = self._run("gms-rt-system-commands", "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        commands = json.loads(result.stdout)["data"]["commands"]
        self.assertEqual(len(commands), len({entry["name"] for entry in commands}))
        for entry in commands:
            self.assertIn(entry["mode"], {"read_only", "interactive", "mutating"})
            if entry["agent_safe_unattended"]:
                self.assertFalse(entry["external_side_effects"])
                self.assertFalse(entry["human_session_required"])
                self.assertFalse(entry["requires_elevation"])

    def test_multi_device_commands_do_not_drop_positional_devices(self):
        commands = (
            "gms-rt-devices-bootloader-lock",
            "gms-rt-devices-bootloader-unlock",
            "gms-rt-devices-bootloader-status",
            "gms-rt-devices-info",
            "gms-rt-devices-remount",
            "gms-rt-devices-scrcpy",
        )
        for command in commands:
            with self.subTest(command=command):
                _ApiHandler.requests.clear()
                result = self._run(
                    command,
                    "SERIAL-1",
                    "SERIAL-2",
                    "--json",
                    "--non-interactive",
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                expected_path = "/api/devices/" + command.removeprefix(
                    "gms-rt-devices-"
                )
                request_payloads = [
                    payload
                    for path, payload in _ApiHandler.requests
                    if path == expected_path
                ]
                self.assertTrue(request_payloads, _ApiHandler.requests)
                self.assertEqual(
                    request_payloads[-1]["devices"],
                    ["SERIAL-1", "SERIAL-2"],
                )

    def test_doctor_devices_wait_and_durable_job_commands(self):
        doctor = self._run(
            "gms-rt-system-doctor",
            "test",
            "--json",
            "--non-interactive",
        )
        devices = self._run(
            "gms-rt-devices-wait",
            "SERIAL-1",
            "--max-wait",
            "1",
            "--json",
            "--non-interactive",
        )
        jobs = self._run("gms-rt-jobs-list", "--json", "--non-interactive")
        status = self._run(
            "gms-rt-jobs-status",
            "job-complete",
            "--json",
            "--non-interactive",
        )
        events = self._run(
            "gms-rt-jobs-events",
            "job-complete",
            "--json",
            "--non-interactive",
        )
        waited = self._run(
            "gms-rt-jobs-wait",
            "job-complete",
            "--json",
            "--non-interactive",
        )

        self.assertEqual(doctor.returncode, 0, doctor.stdout)
        self.assertTrue(json.loads(doctor.stdout)["data"]["ready"])
        self.assertEqual(devices.returncode, 0, devices.stdout)
        self.assertTrue(json.loads(devices.stdout)["data"]["ready"])
        self.assertEqual(jobs.returncode, 0, jobs.stdout)
        self.assertEqual(
            json.loads(jobs.stdout)["data"]["jobs"][0]["id"],
            "job-complete",
        )
        self.assertEqual(status.returncode, 0, status.stdout)
        self.assertEqual(
            json.loads(status.stdout)["data"]["job"]["status"],
            "completed",
        )
        self.assertEqual(events.returncode, 0, events.stdout)
        self.assertEqual(
            json.loads(events.stdout)["data"]["events"][0]["sequence"],
            0,
        )
        self.assertEqual(waited.returncode, 0, waited.stdout)

    def test_job_follow_preserves_event_and_report_contracts(self):
        result = self._run("gms-rt-jobs-follow", "job-follow", "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = json.loads(result.stdout)["data"]
        self.assertEqual(data["cursor"], {"before": -1, "after": 3})
        self.assertEqual(data["failure_summary"]["failed"], 1)
        denied = self._run("gms-rt-jobs-follow", "job-follow-denied", "--json")
        self.assertEqual(denied.returncode, 4, denied.stdout + denied.stderr)
        self.assertFalse(json.loads(denied.stdout)["ok"])
        invalid = self._run("gms-rt-jobs-follow", "job-follow", "--limit=2001", "--json")
        self.assertEqual(invalid.returncode, 2, invalid.stdout)

    def test_job_wait_reports_terminal_failure(self):
        result = self._run(
            "gms-rt-jobs-wait",
            "job-failed",
            "--json",
            "--non-interactive",
        )

        self.assertEqual(result.returncode, 7, result.stdout)
        envelope = json.loads(result.stdout)
        self.assertFalse(envelope["ok"])
        self.assertEqual(envelope["data"]["job"]["status"], "failed")
        self.assertIn("finished with status: failed", envelope["diagnostics"])

    def test_test_start_validates_wait_budget_before_submission(self):
        for option in ("--max-wait=604801", "--wait=99999999999999999999",
                       "--wait=", "--max-wait="):
            with self.subTest(option=option):
                _ApiHandler.requests.clear()
                result = self._run(
                    "gms-rt-test-start", "SERIAL-1", "CTS", "CtsExample",
                    "/tmp/suite/tools", option, "--json", "--non-interactive",
                )
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertFalse(json.loads(result.stdout)["ok"])
                self.assertFalse(_ApiHandler.requests)

    def test_test_start_wait_requires_trackable_submission(self):
        for module, expected in (("missing-job-id", 5), ("CtsExample", 0)):
            with self.subTest(module=module):
                _ApiHandler.requests.clear()
                result = self._run(
                    "gms-rt-test-start", "SERIAL-1", "CTS", module,
                    "/tmp/suite/tools", "--wait", "--max-wait=5",
                    "--json", "--non-interactive", "--yes",
                )
                self.assertEqual(result.returncode, expected, result.stdout)
                envelope = json.loads(result.stdout)
                self.assertEqual(envelope["ok"], expected == 0)
                submissions = [
                    payload for path, payload in _ApiHandler.requests
                    if path == "/api/test/start"
                ]
                self.assertEqual(len(submissions), 1)
                if expected:
                    self.assertIn("without a durable job identifier", envelope["diagnostics"])
                else:
                    self.assertEqual(envelope["data"]["job"]["status"], "completed")

    def test_job_event_windows_reject_invalid_arguments_before_api(self):
        for args in (
            ("gms-rt-jobs-list", "999999999999999999999"),
            ("gms-rt-jobs-events", "job-complete", "-2"),
            ("gms-rt-jobs-events", "job-complete", "-1", "999999999999999999999"),
            ("gms-rt-jobs-follow", "job-complete", "--after=-2"),
        ):
            with self.subTest(args=args):
                _ApiHandler.requests.clear()
                result = self._run(*args, "--json", "--non-interactive")
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertFalse(_ApiHandler.requests)

    def test_test_start_requires_trackable_receipt_without_wait(self):
        _ApiHandler.requests.clear()
        result = self._run(
            "gms-rt-test-start", "SERIAL-1", "CTS", "missing-job-id",
            "/tmp/suite/tools", "--json", "--non-interactive", "--yes",
        )
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertFalse(json.loads(result.stdout)["ok"])
        self.assertEqual(sum(path == "/api/test/start" for path, _ in _ApiHandler.requests), 1)

    def test_test_start_propagates_parse_permission_denial(self):
        _ApiHandler.requests.clear()
        result = self._run(
            "gms-rt-test-start", "SERIAL-1", "CTS", "parse-denied",
            "/tmp/suite/tools", "--json", "--non-interactive", "--yes",
        )
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertFalse(json.loads(result.stdout)["ok"])
        self.assertFalse(any(path == "/api/test/start" for path, _ in _ApiHandler.requests))

    def test_job_cancel_is_the_only_cli_cancellation_entry(self):
        cancelled = self._run(
            "gms-rt-jobs-cancel", "job-complete", "--json", "--non-interactive"
        )
        self.assertEqual(cancelled.returncode, 0, cancelled.stdout)
        self.assertTrue(json.loads(cancelled.stdout)["data"]["already_terminal"])
        for command in ("gms-rt-test-status", "gms-rt-test-stop",
                        "gms-rt-users-detect", "gms-rt-users-set-username"):
            _ApiHandler.requests.clear()
            removed = self._run(command, "job-complete", "--json", "--non-interactive")
            self.assertEqual(removed.returncode, 2)
            self.assertFalse(_ApiHandler.requests)
            self.assertIn("Unknown command", json.loads(removed.stdout)["error"])

    def test_gsi_burn_uses_controller_managed_runner_and_returns_json(self):
        _ApiHandler.requests.clear()
        with tempfile.NamedTemporaryFile(suffix=".img") as image:
            image.write(b"test-gsi")
            image.flush()
            result = self._run(
                "gms-rt-burn-gsi",
                image.name,
                "SERIAL",
                "--json",
                "--non-interactive",
            )

        self.assertEqual(result.returncode, 0, result.stdout)
        envelope = json.loads(result.stdout)
        self.assertTrue(envelope["data"]["success"])
        request = next(
            payload
            for path, payload in _ApiHandler.requests
            if path == "/api/burn/gsi"
        )
        self.assertEqual(request["system_img"], image.name)
        self.assertEqual(request["script_path"], "controller-managed")
        self.assertEqual(request["devices"], ["SERIAL-1"])


if __name__ == "__main__":
    unittest.main()
