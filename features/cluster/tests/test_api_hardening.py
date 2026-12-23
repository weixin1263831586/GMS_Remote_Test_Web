from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from features.auth import CurrentUser
from features.cluster import api as cluster_api

from .api_hardening_fixture import ClusterApiHardeningFixture


class ClusterApiHardeningTests(ClusterApiHardeningFixture, unittest.TestCase):

    def test_ensure_vnc_requires_updated_worker_and_keeps_force_restart_separate(self):
        from features.cluster import worker_settings_api

        worker = {"id": "worker-246", "status": "online", "capabilities": {}}
        with patch.object(worker_settings_api.service().repository, "get_worker", return_value=worker), \
             patch.object(worker_settings_api, "_run_worker_command", new_callable=AsyncMock) as run:
            response = self.client.post("/api/cluster/workers/worker-246/ensure-vnc")
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["code"], "STATE_CONFLICT")
            run.assert_not_called()
            worker["capabilities"]["vnc_ensure_v2"] = True
            run.return_value = {"rfb_ok": True, "websockify_listening": True}
            response = self.client.post("/api/cluster/workers/worker-246/ensure-vnc")
            self.assertTrue(response.json()["success"])
            run.assert_awaited_once_with("worker-246", "ensure_vnc", {}, timeout=65)
            run.reset_mock()
            run.return_value = {"rfb_ok": True, "websockify_listening": False}
            response = self.client.post("/api/cluster/workers/worker-246/ensure-vnc")
            self.assertEqual(response.status_code, 502)
            self.assertEqual(response.json()["code"], "UPSTREAM_FAILURE")
            run.reset_mock()
            response = self.client.post("/api/cluster/workers/worker-246/restart-vnc")
            self.assertFalse(response.json()["success"])
            run.assert_awaited_once_with("worker-246", "restart_vnc", {}, timeout=65)

    def test_unconfigured_worker_cannot_register_without_token(self):
        response = self.client.post(
            "/api/cluster/workers/register",
            json={"worker_id": "unconfigured", "max_jobs": 1},
        )
        self.assertEqual(response.status_code, 401)
        self.assertIsNone(self.repo.get_worker("unconfigured"))

    def test_oversized_artifact_is_rejected_without_partial_file(self):
        job = self.repo.create_job_with_leases({
            "worker_id": "worker-246",
            "owner_id": "tester",
            "actor_id": "tester",
            "devices": ["worker-246:ABC"],
            "suite_key": "CTS:17_r1",
        })
        endpoint = (
            f"/api/cluster/jobs/{job['id']}/artifacts/stdout.log"
            f"?attempt_id={job['current_attempt_id']}"
        )
        with patch.dict("os.environ", {"GMS_CLUSTER_ARTIFACT_MAX_BYTES": "4"}):
            response = self.client.put(
                endpoint,
                headers=self.worker_headers(),
                content=b"12345",
            )

        self.assertEqual(response.status_code, 413)
        artifact_path = (
            self.repo.db_path.parent
            / "artifacts"
            / job["id"]
            / job["current_attempt_id"]
            / "stdout.log"
        )
        self.assertFalse(artifact_path.exists())

    def test_artifact_upload_rejects_parent_directory_filename(self):
        job = self.repo.create_job_with_leases({
            "worker_id": "worker-246",
            "owner_id": "tester",
            "actor_id": "tester",
            "devices": ["worker-246:ABC"],
            "suite_key": "CTS:17_r1",
        })
        response = self.client.post(
            f"/api/cluster/jobs/{job['id']}/artifacts/uploads",
            headers=self.worker_headers(),
            json={
                "attempt_id": job["current_attempt_id"],
                "filename": "..",
                "size_bytes": 0,
                "sha256": "0" * 64,
                "chunk_size": 64 * 1024,
                "chunk_count": 1,
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid filename")

    def test_transfer_completion_enforces_max_bytes_before_staging(self):
        transfer = self.repo.create_transfer("worker-246", owner_id="admin-id")
        endpoint = f"/api/cluster/transfers/{transfer['id']}/complete"
        session = self.ingest_unified_transfer(b"12345")
        with patch.dict("os.environ", {"GMS_CLUSTER_TRANSFER_MAX_BYTES": "4"}):
            declared_oversized = self.client.post(
                endpoint,
                headers=self.worker_headers(),
                json={
                    "filename": "report.zip",
                    "size_bytes": 5,
                    "sha256": session.sha256,
                    "unified_transfer_id": session.transfer_id,
                },
            )
            self.assertEqual(declared_oversized.status_code, 413)
            self.assertFalse(
                (self.repo.db_path.parent / "transfers" / transfer["id"]).exists()
            )
            spoofed_size = self.client.post(
                endpoint,
                headers=self.worker_headers(),
                json={
                    "filename": "report.zip",
                    "size_bytes": 4,
                    "sha256": session.sha256,
                    "unified_transfer_id": session.transfer_id,
                },
            )

        self.assertEqual(spoofed_size.status_code, 413)
        self.assertEqual(self.repo.get_transfer(transfer["id"])["status"], "created")
        self.assertFalse(
            (self.repo.db_path.parent / "transfers" / transfer["id"] / "report.zip").exists()
        )

    def test_transfer_completion_rejects_foreign_worker_unified_transfer(self):
        transfer = self.repo.create_transfer("worker-246", owner_id="admin-id")
        session = self.ingest_unified_transfer(b"secret", worker_id="worker-other")
        response = self.client.post(
            f"/api/cluster/transfers/{transfer['id']}/complete",
            headers=self.worker_headers(),
            json={
                "filename": "report.zip",
                "size_bytes": session.size_bytes,
                "sha256": session.sha256,
                "unified_transfer_id": session.transfer_id,
            },
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.repo.get_transfer(transfer["id"])["status"], "created")
        self.assertFalse(
            (self.repo.db_path.parent / "transfers" / transfer["id"] / "report.zip").exists()
        )

    def test_transfer_completion_rejects_checksum_or_size_mismatch(self):
        transfer = self.repo.create_transfer("worker-246", owner_id="admin-id")
        session = self.ingest_unified_transfer(b"one")
        completed = self.client.post(
            f"/api/cluster/transfers/{transfer['id']}/complete",
            headers=self.worker_headers(),
            json={
                "filename": "report.zip",
                "size_bytes": 3,
                "sha256": "0" * 64,
                "unified_transfer_id": session.transfer_id,
            },
        )

        self.assertEqual(completed.status_code, 409)
        self.assertEqual(self.repo.get_transfer(transfer["id"])["status"], "created")

    def test_transfer_completion_retry_is_idempotent(self):
        transfer = self.repo.create_transfer("worker-246", owner_id="admin-id")
        endpoint = f"/api/cluster/transfers/{transfer['id']}"
        session = self.ingest_unified_transfer(b"one")
        payload = {
            "filename": "report.zip",
            "size_bytes": session.size_bytes,
            "sha256": session.sha256,
            "unified_transfer_id": session.transfer_id,
        }
        completed = self.client.post(
            f"{endpoint}/complete", headers=self.worker_headers(), json=payload
        )
        retried = self.client.post(
            f"{endpoint}/complete", headers=self.worker_headers(), json=payload
        )

        self.assertEqual(completed.status_code, 200)
        self.assertEqual(retried.status_code, 200)
        self.assertEqual(retried.json()["transfer"]["status"], "completed")

    def test_transfer_completion_rejects_invalid_unified_transfer_id(self):
        transfer = self.repo.create_transfer("worker-246", owner_id="admin-id")
        response = self.client.post(
            f"/api/cluster/transfers/{transfer['id']}/complete",
            headers=self.worker_headers(),
            json={
                "filename": "report.zip",
                "size_bytes": 3,
                "sha256": "0" * 64,
                "unified_transfer_id": "invalid-transfer-id",
            },
        )

        self.assertEqual(response.status_code, 400)

    def test_transfer_completion_rejects_invalid_id_without_creating_storage(self):
        response = self.client.post(
            "/api/cluster/transfers/transfer-invalid/complete",
            headers=self.worker_headers(),
            json={
                "filename": "report.zip",
                "size_bytes": 3,
                "sha256": "0" * 64,
                "unified_transfer_id": "tr-" + "0" * 32,
            },
        )

        self.assertEqual(response.status_code, 404)
        self.assertFalse(
            (self.repo.db_path.parent / "transfers" / "transfer-invalid").exists()
        )

    def test_transfer_completion_rejects_wellformed_unknown_id_without_creating_storage(self):
        unknown_id = "transfer-" + "a" * 32
        response = self.client.post(
            f"/api/cluster/transfers/{unknown_id}/complete",
            headers=self.worker_headers(),
            json={
                "filename": "report.zip",
                "size_bytes": 3,
                "sha256": "0" * 64,
                "unified_transfer_id": "tr-" + "0" * 32,
            },
        )

        self.assertEqual(response.status_code, 404)
        self.assertFalse(
            (self.repo.db_path.parent / "transfers" / unknown_id).exists()
        )

    def test_oversized_gsi_is_rejected_and_staging_is_removed(self):
        with patch.dict("os.environ", {"GMS_CLUSTER_FIRMWARE_MAX_BYTES": "3"}):
            response = self.client.post(
                "/api/cluster/gsi/stage",
                data={"worker_id": "worker-246", "devices": "ABC"},
                files={"system_file": ("system.img", b"1234")},
            )

        self.assertEqual(response.status_code, 413)
        firmware_root = self.repo.db_path.parent / "firmware"
        self.assertEqual(list(firmware_root.iterdir()), [])

    def test_vendor_only_gsi_stages_without_a_system_image(self):
        response = self.client.post(
            "/api/cluster/gsi/stage",
            data={"worker_id": "worker-246", "devices": "ABC"},
            files={"vendor_file": ("vendor_boot.img", b"vendor")},
        )

        self.assertEqual(response.status_code, 200, response.text)
        command = self.repo.get_command(response.json()["command_id"])
        self.assertEqual(
            [item["kind"] for item in command["payload"]["files"]],
            ["vendor"],
        )
        self.assertIs(command["payload"]["gki"], True)

    def test_non_gki_vendor_only_stages_boot_partition_mode(self):
        response = self.client.post(
            "/api/cluster/gsi/stage",
            data={"worker_id": "worker-246", "devices": "ABC", "gki": "false"},
            files={"vendor_file": ("vendor_boot.img", b"boot")},
        )
        self.assertEqual(response.status_code, 200, response.text)
        command = self.repo.get_command(response.json()["command_id"])
        self.assertIs(command["payload"]["gki"], False)
        self.assertEqual([item["kind"] for item in command["payload"]["files"]], ["vendor"])

    def test_gsi_stage_accepts_hub_usb_port_path_and_rejects_malformed_port(self):
        self.repo.heartbeat("worker-246", {
            "agent_version": "1",
            "running_jobs": [],
            "devices": [
                {"serial": "ABC", "state": "available"},
                {"serial": "DEF", "state": "available"},
            ],
            "suites": [],
        })
        for port, serial in (("1-2.1", "ABC"), ("1-1.4.2", "DEF")):
            response = self.client.post(
                "/api/cluster/gsi/stage",
                data={"worker_id": "worker-246", "devices": serial, "usb_port_path": port},
                files={"vendor_file": ("vendor_boot.img", b"boot")},
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()["command_id"])

        invalid = self.client.post(
            "/api/cluster/gsi/stage",
            data={"worker_id": "worker-246", "devices": "ABC", "usb_port_path": "1-2..1"},
            files={"vendor_file": ("vendor_boot.img", b"boot")},
        )
        self.assertEqual(invalid.status_code, 422)

    def test_terminal_flash_ack_removes_controller_staging(self):
        stage_id = "fw-" + "a" * 32
        stage_dir = self.repo.db_path.parent / "firmware" / stage_id
        stage_dir.mkdir(parents=True)
        (stage_dir / "update.img").write_bytes(b"firmware")
        command = self.repo.create_command({
            "worker_id": "worker-246",
            "command_type": "flash_firmware",
            "actor_id": "tester-1",
            "payload": {"stage_id": stage_id, "owner_id": "tester-1"},
        })

        response = self.client.post(
            f"/api/cluster/workers/worker-246/commands/{command['id']}/ack",
            headers={"Authorization": "Bearer token"},
            json={"status": "completed", "result": {}, "error": ""},
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(stage_dir.exists())

    def test_flash_gsi_terminal_ack_queues_owner_notification(self):
        command = self.repo.create_command({
            "worker_id": "worker-246",
            "command_type": "flash_gsi",
            "actor_id": "tester-1",
            "payload": {
                "stage_id": "fw-" + "d" * 32,
                "files": [],
                "devices": ["worker-246:ABC"],
                "owner_id": "tester-1",
            },
        })

        with patch("features.system.queue_notification") as notify:
            response = self.client.post(
                f"/api/cluster/workers/worker-246/commands/{command['id']}/ack",
                headers={"Authorization": "Bearer token"},
                json={"status": "completed", "result": {"device": "ABC", "success": True},
                      "error": ""},
            )

        self.assertEqual(response.status_code, 200, response.text)
        notify.assert_called_once()
        owner_id, title, message, level = notify.call_args.args[:4]
        self.assertEqual(owner_id, "tester-1")
        self.assertIn("GSI烧写完成", title)
        self.assertIn("ABC", message)
        self.assertIn("worker-246", message)
        self.assertEqual(level, "success")

    def test_file_transfer_failure_ack_queues_owner_notification(self):
        command = self.repo.create_command({
            "worker_id": "worker-246",
            "command_type": "file_transfer",
            "actor_id": "tester-1",
            "payload": {
                "transfer_id": "transfer-" + "e" * 32,
                "source_path": "/srv/gsi/system.img",
                "owner_id": "tester-1",
            },
        })

        with patch("features.system.queue_notification") as notify:
            response = self.client.post(
                f"/api/cluster/workers/worker-246/commands/{command['id']}/ack",
                headers={"Authorization": "Bearer token"},
                json={"status": "failed", "result": {}, "error": "source file missing"},
            )

        self.assertEqual(response.status_code, 200, response.text)
        notify.assert_called_once()
        owner_id, title, message, level = notify.call_args.args[:4]
        self.assertEqual(owner_id, "tester-1")
        self.assertEqual(title, "Worker 镜像拉取失败")
        self.assertIn("/srv/gsi/system.img", message)
        self.assertIn("source file missing", message)
        self.assertEqual(level, "error")

    def test_file_transfer_success_ack_does_not_notify(self):
        command = self.repo.create_command({
            "worker_id": "worker-246",
            "command_type": "file_transfer",
            "actor_id": "tester-1",
            "payload": {
                "transfer_id": "transfer-" + "f" * 32,
                "source_path": "/srv/gsi/system.img",
                "owner_id": "tester-1",
            },
        })

        with patch("features.system.queue_notification") as notify:
            response = self.client.post(
                f"/api/cluster/workers/worker-246/commands/{command['id']}/ack",
                headers={"Authorization": "Bearer token"},
                json={"status": "completed", "result": {}, "error": ""},
            )

        self.assertEqual(response.status_code, 200, response.text)
        notify.assert_not_called()

    def test_manual_firmware_claim_is_released_by_terminal_ack(self):
        staged = self.client.post(
            "/api/cluster/firmware/stage",
            data={"worker_id": "worker-246", "devices": "ABC"},
            files={"firmware_file": ("update.img", b"firmware")},
        )
        self.assertEqual(staged.status_code, 200)
        command = self.repo.get_command(staged.json()["command_id"])
        claim_source = command["payload"]["claim_source_id"]
        self.assertIsNotNone(self.repo.claims.active_claim("worker-246:ABC"))

        acknowledged = self.client.post(
            f"/api/cluster/workers/worker-246/commands/{command['id']}/ack",
            headers={"Authorization": "Bearer token"},
            json={"status": "completed", "result": {}, "error": ""},
        )

        self.assertEqual(acknowledged.status_code, 200)
        self.assertEqual(self.repo.claims.renew(claim_source, 60), 0)

    def test_device_action_cannot_bypass_active_job_claim(self):
        self.repo.create_job_with_leases({
            "worker_id": "worker-246",
            "owner_id": "tester",
            "actor_id": "tester",
            "devices": ["ABC"],
            "suite_key": "CTS:17_r1",
        })

        response = self.client.post(
            "/api/cluster/devices/actions",
            json={
                "worker_id": "worker-246",
                "devices": ["ABC"],
                "action": "reboot",
            },
        )

        self.assertEqual(response.status_code, 409)
        body = response.json()
        # 结构化冲突原因才是稳定契约；文案会随语言/细节调整。
        self.assertEqual(body["details"]["reason"], "device_claim_active")
        self.assertIn("占用", body["error"])

    def test_plain_user_can_act_on_free_worker_device(self):
        """普通用户对空闲设备的常规操作放行，不再有 use_leased 403 门。

        权限门通过后走 worker 命令通道（异步 accepted 返回）；测试环境
        无 Worker 应答，命令保持 pending 直到同步等待窗口关闭。
        """
        response = self.client.post(
            "/api/cluster/devices/actions",
            json={
                "worker_id": "worker-246",
                "devices": ["ABC"],
                "action": "reboot",
            },
            headers={"X-Test-User": "alice", "X-Test-Role": "user"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["accepted"])
        self.assertNotIn("devices.use_leased", response.text)

    def test_aoa_recovery_accepts_adb_offline_but_recording_does_not(self):
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "offline", "transport": "local_usb"}],
        })
        with patch("features.cluster.device_operations.api.device_action_wait_steps", return_value=0):
            recovered = self.client.post("/api/cluster/devices/actions", json={
                "worker_id": "worker-246", "devices": ["ABC"],
                "action": "aoa_sequence", "aoa_commands": ["home"],
            })
        self.assertEqual(recovered.status_code, 200, recovered.text)
        command = self.repo.get_command(recovered.json()["command_id"])
        self.assertTrue(command["payload"]["lease_tokens"])
        recording = self.client.post("/api/cluster/devices/actions", json={
            "worker_id": "worker-246", "devices": ["ABC"], "action": "aoa_record_input",
            "aoa_record": {"action": "home"},
        })
        self.assertEqual(recording.status_code, 409)

    def test_unresponsive_ghost_adb_transport_allows_recovery_only(self):
        """adb 幽灵传输（device 态残留但 I/O 全死）只放行 AOA 恢复。

        烧写后设备重枚举进 loader，adb server 里的 device 条目变成幽灵：
        常规动作必须 409（否则 Worker 侧必然失败），AOA 恢复走物理 USB
        照常放行。实机 66df75a34ebde4a4 回归。
        """
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "unresponsive", "transport": "local_usb"}],
        })
        with patch("features.cluster.device_operations.api.device_action_wait_steps", return_value=0):
            reboot = self.client.post("/api/cluster/devices/actions", json={
                "worker_id": "worker-246", "devices": ["ABC"], "action": "reboot",
            })
            recovered = self.client.post("/api/cluster/devices/actions", json={
                "worker_id": "worker-246", "devices": ["ABC"],
                "action": "aoa_sequence", "aoa_commands": ["home"],
            })
        self.assertEqual(reboot.status_code, 409)
        self.assertIn("unresponsive", reboot.json()["error"])
        self.assertEqual(recovered.status_code, 200, recovered.text)

    def test_automation_replay_deduplicates_remote_command(self):
        """automation_run_id 重放：收敛到既有命令，不二次派发。"""
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "available", "transport": "local_usb"}],
        })
        payload = {
            "worker_id": "worker-246", "devices": ["ABC"],
            "action": "aoa_sequence", "aoa_commands": ["home"],
            "automation_run_id": "run-aoa-1",
        }
        self.repo.reserve_devices("worker-246", ["worker-246:ABC"], owner_id="admin-id", source_id="run-aoa-1")
        with patch("features.cluster.device_operations.api.device_action_wait_steps", return_value=0):
            first = self.client.post("/api/cluster/devices/actions", json=payload)
            second = self.client.post("/api/cluster/devices/actions", json=payload)

        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(first.json()["command_id"], second.json()["command_id"])
        self.assertTrue(second.json()["deduplicated"])
        command = self.repo.get_command(first.json()["command_id"])
        self.assertEqual(command["operation_id"], "automation:run-aoa-1:aoa_sequence")
        # 幂等键只用于 Controller 侧去重，不进入 Worker 执行 payload（避免干扰
        # bootloader device_action 的 automation_run_id 关联查询）；改为透传
        # automation_boot_wait 让 Worker 进入烧写后重启等待门。
        self.assertNotIn("automation_run_id", command["payload"])
        self.assertTrue(command["payload"].get("automation_boot_wait"))

    def test_manual_aoa_sequence_does_not_enable_automation_boot_wait(self):
        """手动 AOA 排查不带 automation_run_id，不得开启自动化启动等待门。"""
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "available", "transport": "local_usb"}],
        })
        with patch("features.cluster.device_operations.api.device_action_wait_steps", return_value=0):
            resp = self.client.post("/api/cluster/devices/actions", json={
                "worker_id": "worker-246", "devices": ["ABC"],
                "action": "aoa_sequence", "aoa_commands": ["home"],
            })
        self.assertEqual(resp.status_code, 200, resp.text)
        command = self.repo.get_command(resp.json()["command_id"])
        self.assertNotIn("automation_boot_wait", command["payload"])

    def test_adb_proxy_device_rejects_fastboot_and_flashing_actions(self):
        self.repo.heartbeat("worker-246", {
            "agent_version": "1",
            "running_jobs": [],
            "devices": [{
                "serial": "PROXY",
                "state": "available",
                "transport": "adb_proxy",
                "properties": {
                    "adb_proxy_source_worker_id": "worker-source",
                },
            }],
            "suites": [],
        })

        action = self.client.post(
            "/api/cluster/devices/actions",
            json={
                "worker_id": "worker-246",
                "devices": ["PROXY"],
                "action": "bootloader_unlock",
            },
        )
        gsi = self.client.post(
            "/api/cluster/gsi/stage",
            data={"worker_id": "worker-246", "devices": "PROXY"},
            files={"system_file": ("system.img", b"image")},
        )

        self.assertEqual(action.status_code, 409)
        self.assertIn("no local USB/Fastboot", action.json()["error"])
        self.assertEqual(gsi.status_code, 409)
        self.assertIn("local USB", gsi.json()["error"])

    def test_agent_backed_endpoints_reject_controller_local_worker(self):
        self.repo.register_worker({
            "worker_id": "ats-worker-controller",
            "name": "controller",
            "hostname": "controller",
            "address": "127.0.0.1",
            "agent_version": "controller-local",
            "max_jobs": 1,
            "capabilities": {},
        })

        job = self.client.post(
            "/api/cluster/jobs",
            json={"worker_id": "ats-worker-controller", "suite_key": "CTS:17_r1"},
        )
        export = self.client.post(
            "/api/cluster/suites/export",
            params={
                "worker_id": "ats-worker-controller",
                "suite_path": "/tmp/suite",
                "path": "results",
            },
        )

        self.assertEqual(job.status_code, 503)
        self.assertEqual(export.status_code, 409)

        self.repo.register_worker({
            "worker_id": "ats-worker-controller",
            "name": "local-agent",
            "hostname": "controller",
            "address": "127.0.0.1",
            "agent_version": "0.2.0",
            "max_jobs": 1,
            "capabilities": {},
        })
        accepted = self.client.post(
            "/api/cluster/suites/export",
            params={
                "worker_id": "ats-worker-controller",
                "suite_path": "/tmp/suite",
                "path": "results",
            },
        )
        self.assertEqual(accepted.status_code, 200)

    def test_worker_with_external_test_cannot_be_deleted(self):
        self.repo.heartbeat("worker-246", {
            "agent_version": "1",
            "running_jobs": [{
                "worker_job_id": "external-123",
                "source": "external",
                "status": "running",
                "devices": ["ABC"],
            }],
            "devices": [{"serial": "ABC", "state": "available"}],
            "suites": [],
        })

        response = self.client.delete("/api/cluster/workers/worker-246")

        self.assertEqual(response.status_code, 409)
        self.assertIsNotNone(self.repo.get_worker("worker-246"))

    def test_offline_worker_can_be_deleted_without_agent_ack(self):
        with self.repo.connect() as conn:
            conn.execute(
                """UPDATE cluster_workers
                   SET status='online', last_heartbeat_at='2000-01-01T00:00:00Z'
                   WHERE id='worker-246'"""
            )

        with patch(
            "features.cluster.api._run_worker_command",
            new_callable=AsyncMock,
        ) as run_command:
            response = self.client.delete("/api/cluster/workers/worker-246")

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.repo.get_worker("worker-246"))
        self.assertNotIn(
            "worker-246",
            json.loads(self.tokens_path.read_text(encoding="utf-8"))["worker_tokens"],
        )
        run_command.assert_not_awaited()

    def test_busy_worker_configuration_cannot_change(self):
        self.repo.heartbeat("worker-246", {
            "agent_version": "1",
            "running_jobs": [{
                "worker_job_id": "external-123",
                "source": "external",
                "status": "running",
                "devices": ["ABC"],
            }],
            "devices": [{"serial": "ABC", "state": "available"}],
            "suites": [],
        })

        response = self.client.post(
            "/api/cluster/workers/worker-246/config",
            json={"max_jobs": 4},
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn("tests are running", response.json()["error"])

    def test_regular_user_cannot_delete_worker(self):
        with patch("features.auth.access.authentication_required", return_value=True):
            response = self.client.delete(
                "/api/cluster/workers/worker-246",
                headers={"X-Test-User": "alice", "X-Test-Role": "user"},
            )

        self.assertEqual(response.status_code, 403)
        self.assertIsNotNone(self.repo.get_worker("worker-246"))

    def _register_online_worker(self, worker_id: str) -> None:
        self.repo.register_worker({
            "worker_id": worker_id,
            "name": worker_id,
            "hostname": worker_id,
            "address": "127.0.0.1",
            "agent_version": "1",
            "max_jobs": 1,
            "capabilities": {"adb": True},
        })
        self.repo.heartbeat(worker_id, {
            "agent_version": "1",
            "running_jobs": [],
            "devices": [],
            "suites": [],
        })

    def test_gsi_stage_from_same_worker_creates_local_source_flash_command(self):
        response = self.client.post(
            "/api/cluster/gsi/stage-from-source",
            data={
                "worker_id": "worker-246",
                "devices": "ABC",
                "source_worker_id": "worker-246",
                "system_path": "/home/user/images/system.img",
                "gki": "false",
            },
        )

        self.assertEqual(response.status_code, 200, response.text)
        command = self.repo.get_command(response.json()["command_id"])
        self.assertEqual(command["command_type"], "flash_gsi")
        self.assertIs(command["payload"]["gki"], False)
        self.assertEqual(
            command["payload"]["local_sources"],
            [{"kind": "system", "path": "/home/user/images/system.img"}],
        )
        self.assertIsNotNone(self.repo.claims.active_claim("worker-246:ABC"))

    def test_gsi_stage_from_unknown_source_worker_is_rejected(self):
        response = self.client.post(
            "/api/cluster/gsi/stage-from-source",
            data={
                "worker_id": "worker-246",
                "devices": "ABC",
                "source_worker_id": "worker-unknown",
                "system_path": "/srv/gsi/system.img",
            },
        )

        self.assertEqual(response.status_code, 409)

    def test_cross_worker_gsi_pull_transfers_then_creates_flash_command(self):
        self._register_online_worker("worker-src")
        self.tokens_path.write_text(
            json.dumps({"worker_tokens": {"worker-246": "token", "worker-src": "token"}}),
            encoding="utf-8",
        )
        payload = b"system-image"

        staged = self.client.post(
            "/api/cluster/gsi/stage-from-source",
            data={
                "worker_id": "worker-246",
                "devices": "ABC",
                "source_worker_id": "worker-src",
                "system_path": "/srv/gsi/system.img",
                "gki": "false",
            },
        )
        self.assertEqual(staged.status_code, 200, staged.text)
        pulls = staged.json()["pulls"]
        self.assertEqual(
            [(item["kind"], item["worker_id"]) for item in pulls],
            [("system", "worker-src")],
        )
        transfer_id = pulls[0]["transfer_id"]

        session = self.ingest_unified_transfer(
            payload, worker_id="worker-src", filename="system.img"
        )
        completed = self.client.post(
            f"/api/cluster/transfers/{transfer_id}/complete",
            headers={"Authorization": "Bearer token", "X-GMS-Worker-ID": "worker-src"},
            json={
                "filename": "system.img",
                "size_bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "unified_transfer_id": session.transfer_id,
            },
        )
        self.assertEqual(completed.status_code, 200, completed.text)

        mismatch = self.client.post(
            "/api/cluster/gsi/stage-from-transfer",
            data={"worker_id": "worker-246", "devices": "ABC", "transfer_ids": transfer_id, "gki": "true"},
        )
        self.assertEqual(mismatch.status_code, 409, mismatch.text)

        finalized = self.client.post(
            "/api/cluster/gsi/stage-from-transfer",
            data={
                "worker_id": "worker-246",
                "devices": "ABC",
                "transfer_ids": transfer_id,
                "gki": "false",
            },
        )

        self.assertEqual(finalized.status_code, 200, finalized.text)
        command = self.repo.get_command(finalized.json()["command_id"])
        self.assertEqual(command["command_type"], "flash_gsi")
        self.assertEqual(
            [item["kind"] for item in command["payload"]["files"]],
            ["system"],
        )
        self.assertIs(command["payload"]["gki"], False)
        stage_dir = self.repo.db_path.parent / "firmware" / finalized.json()["stage_id"]
        self.assertEqual((stage_dir / "system.img").read_bytes(), payload)
        self.assertIsNotNone(self.repo.claims.active_claim("worker-246:ABC"))
        self.assertFalse((self.repo.db_path.parent / "transfers" / transfer_id).exists())

    def test_file_browse_lists_controller_local_directory(self):
        browse_root = Path(self.temp.name).resolve() / "suite-root"
        browse_dir = browse_root / "browse-me"
        browse_dir.mkdir(parents=True)
        (browse_dir / "gsi.img").write_bytes(b"img")
        local_worker_id = cluster_api.service().config.local_worker_id
        self._register_online_worker(local_worker_id)

        # 本机桥与远端 Worker 的 file_browse 同一边界：浏览限制在
        # 套件根内，套件根外的任意主机目录一律拒绝。
        with patch(
            "features.cluster.local_bridge._suite_roots",
            return_value=[str(browse_root)],
        ):
            response = self.client.get(
                f"/api/cluster/files/browse?worker_id={local_worker_id}&path={browse_dir}"
            )
            outside = self.client.get(
                f"/api/cluster/files/browse?worker_id={local_worker_id}"
                f"&path={Path(self.temp.name).resolve()}"
            )

        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        self.assertEqual(data["path"], str(browse_dir))
        self.assertEqual([item["name"] for item in data["files"]], ["gsi.img"])
        self.assertTrue(400 <= outside.status_code < 500, outside.text)

    def test_get_command_redacts_wifi_password_for_owner(self):
        """wifi action 命令的 payload 返回给 owner 前必须打码密码。

        Controller 侧把全局配置的 wifi.password 填入 payload 并随
        cluster_commands 持久化；owner（普通用户）读回时不能看到明文。
        """
        command = self.repo.create_command({
            "worker_id": "worker-246",
            "command_type": "device_action",
            "actor_id": "user-1",
            "payload": {
                "action": "wifi",
                "ssid": "corp-net",
                "password": "SuperSecret-2026!",
                "owner_id": "user-1",
            },
        })
        with patch.object(cluster_api, "get_authenticated_user",
                          return_value=CurrentUser(
                              id="user-1", username="u1", role="user")), \
             patch.object(cluster_api, "authentication_required",
                          return_value=False):
            response = self.client.get(
                f"/api/cluster/commands/{command['id']}")
        self.assertEqual(response.status_code, 200)
        payload = response.json()["command"]["payload"]
        self.assertEqual(payload["password"], "***redacted***")
        self.assertEqual(payload["ssid"], "corp-net")

    def test_local_worker_firmware_stage_fast_path_links_and_enforces_boundaries(self):
        local_id = cluster_api.cluster_service.config.local_worker_id
        self.repo.register_worker({
            "worker_id": local_id,
            "name": "local",
            "hostname": "localhost",
            "address": "127.0.0.1",
            "agent_version": "1",
            "max_jobs": 1,
            "capabilities": {"adb": True},
        })
        self.repo.heartbeat(local_id, {
            "agent_version": "1",
            "running_jobs": [],
            "devices": [{"serial": "LOCAL1", "state": "available"}],
            "suites": [],
        })
        allowed_dir = Path(self.temp.name) / "allowed"
        allowed_dir.mkdir()
        outside_dir = Path(self.temp.name) / "outside"
        outside_dir.mkdir()
        image = allowed_dir / "update.img"
        image.write_bytes(b"same-host-firmware")
        outside = outside_dir / "escape.img"
        outside.write_bytes(b"outside")
        expected_sha = hashlib.sha256(b"same-host-firmware").hexdigest()

        with patch.object(cluster_api.cluster_service, "has_command_agent", return_value=True), \
             patch("foundation.config.config_manager.load_config",
                   return_value={"firmware_shares": {"allowed_prefixes": [str(allowed_dir)]}}):
            remote_refused = self.client.post(
                "/api/cluster/firmware/stage",
                data={
                    "worker_id": "worker-246",
                    "devices": "ABC",
                    "controller_source_path": str(image),
                },
            )
            self.assertEqual(remote_refused.status_code, 409)

            outside_refused = self.client.post(
                "/api/cluster/firmware/stage",
                data={
                    "worker_id": local_id,
                    "devices": "LOCAL1",
                    "controller_source_path": str(outside),
                },
            )
            self.assertEqual(outside_refused.status_code, 400)

            bad_hash = self.client.post(
                "/api/cluster/firmware/stage",
                data={
                    "worker_id": local_id,
                    "devices": "LOCAL1",
                    "expected_sha256": "0" * 64,
                    "controller_source_path": str(image),
                },
            )
            self.assertEqual(bad_hash.status_code, 409)

            staged = self.client.post(
                "/api/cluster/firmware/stage",
                data={
                    "worker_id": local_id,
                    "devices": "LOCAL1",
                    "expected_sha256": expected_sha,
                    "controller_source_path": str(image),
                },
            )
        self.assertEqual(staged.status_code, 200, staged.text)
        body = staged.json()
        self.assertEqual(body["sha256"], expected_sha)
        staged_file = self.repo.db_path.parent / "firmware" / body["stage_id"] / "update.img"
        self.assertTrue(staged_file.is_file())
        self.assertEqual(staged_file.stat().st_ino, image.stat().st_ino)
