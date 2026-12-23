"""A failed stage must not release a claim source a later operation reused."""

from __future__ import annotations

import hashlib
import unittest
from pathlib import Path
from unittest.mock import patch

from .api_hardening_fixture import ClusterApiHardeningFixture


WORKER = "worker-246"
DEVICE = f"{WORKER}:ABC"


class StagingClaimReleaseTests(ClusterApiHardeningFixture, unittest.TestCase):
    def _steal_source(self, body: dict) -> None:
        source = str((body.get("payload") or {}).get("claim_source_id") or "")
        self.repo.claims.release(source)
        self.repo.acquire_device_operation_claim(
            WORKER, [DEVICE], owner_id="bob", username="bob",
            source_type="cluster-firmware", source_id=source, ttl_seconds=3600,
        )
        self.successor = dict(self.repo.claims.active_claim(DEVICE))
        raise RuntimeError("dispatch failed")

    def _post_reuses_source(self, post) -> None:
        with patch.object(self.repo, "create_command", side_effect=self._steal_source), self.assertRaises(RuntimeError):
            post()
        active = self.repo.claims.active_claim(DEVICE)
        self.assertIsNotNone(active)
        self.assertEqual(active["id"], self.successor["id"])
        self.assertEqual(int(active["generation"]), int(self.successor["generation"]))
        self.assertEqual(active["owner_id"], "bob")

    def _post_releases_current_claim(self, post) -> None:
        def fail(_body):
            raise RuntimeError("dispatch failed")

        with patch.object(self.repo, "create_command", side_effect=fail), self.assertRaises(RuntimeError):
            post()
        self.assertIsNone(self.repo.claims.active_claim(DEVICE))

    def _firmware(self):
        return self.client.post(
            "/api/cluster/firmware/stage",
            data={"worker_id": WORKER, "devices": "ABC"},
            files={"firmware_file": ("update.img", b"firmware")},
        )

    def _gsi_upload(self):
        return self.client.post(
            "/api/cluster/gsi/stage",
            data={"worker_id": WORKER, "devices": "ABC"},
            files={"system_file": ("system.img", b"system")},
        )

    def _gsi_local_source(self):
        return self.client.post(
            "/api/cluster/gsi/stage-from-source",
            data={
                "worker_id": WORKER, "devices": "ABC",
                "source_worker_id": WORKER,
                "system_path": "/srv/gsi/system.img",
            },
        )

    def _gsi_controller_file(self):
        image = Path(self.temp.name) / "system.img"
        image.write_bytes(b"controller-gsi")
        return self.client.post(
            "/api/cluster/gsi/stage-from-source",
            data={
                "worker_id": WORKER, "devices": "ABC",
                "source_worker_id": "ats-worker-controller",
                "system_path": str(image),
            },
        )

    def _completed_transfer(self) -> str:
        payload = b"pulled-gsi"
        transfer = self.repo.create_transfer(
            "worker-src", transfer_type="gsi_pull", owner_id="admin-id",
            metadata={"target_worker_id": WORKER, "device_id": DEVICE, "kind": "system"},
        )
        relative = f"{transfer['id']}/system.img"
        target = self.repo.db_path.parent / "transfers" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        self.repo.update_transfer(
            transfer["id"], status="completed", filename="system.img",
            relative_path=relative, size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
        )
        return transfer["id"]

    def _gsi_from_transfer(self):
        return self.client.post(
            "/api/cluster/gsi/stage-from-transfer",
            data={
                "worker_id": WORKER, "devices": "ABC",
                "transfer_ids": self._completed_transfer(),
            },
        )

    def test_failed_firmware_stage_keeps_a_reused_source(self):
        self._post_reuses_source(self._firmware)

    def test_failed_gsi_upload_keeps_a_reused_source(self):
        self._post_reuses_source(self._gsi_upload)

    def test_failed_local_gsi_source_keeps_a_reused_source(self):
        self._post_reuses_source(self._gsi_local_source)

    def test_failed_controller_gsi_file_keeps_a_reused_source(self):
        self._post_reuses_source(self._gsi_controller_file)

    def _device_export(self):
        return self.client.post(
            "/api/cluster/devices/export",
            params={
                "worker_id": WORKER,
                "device_id": "ABC",
                "path": "/system/app/Settings/Settings.apk",
            },
        )

    def test_failed_transfer_finalize_keeps_a_reused_source(self):
        self._post_reuses_source(self._gsi_from_transfer)

    def test_failed_device_export_keeps_a_reused_source(self):
        self._post_reuses_source(self._device_export)

    def test_failed_device_export_still_releases_the_claim_it_holds(self):
        self._post_releases_current_claim(self._device_export)

    def test_failed_stage_still_releases_the_claim_it_still_holds(self):
        for post in (
            self._firmware, self._gsi_upload, self._gsi_local_source,
            self._gsi_controller_file, self._gsi_from_transfer,
        ):
            with self.subTest(post=post.__name__):
                self._post_releases_current_claim(post)

    def test_manual_gsi_recovery_allows_profile_without_gsi_compatibility(self):
        from features.cluster.transfers import staging

        snapshot = {
            "profile_id": "prof-1",
            "profile_revision": 2,
            "boot_wait_seconds": 60,
            "usb_port_path": "1-13",
            "gsi_compatibility": None,
        }
        intent = staging._gsi_recovery_intent(snapshot)
        self.assertEqual(intent["profile_id"], "prof-1")
        self.assertIsNone(intent["base_command_id"])

        with patch.object(staging, "freeze_manual_gsi_recovery", return_value=snapshot):
            payload = staging._manual_gsi_recovery_payload(
                object(), WORKER, DEVICE, "prof-1", 60, True,
                files=[], local_sources=[{"kind": "system", "path": "/srv/gsi/system.img"}],
            )
        self.assertEqual(payload["aoa_recovery"], snapshot)
        self.assertEqual(payload["usb_port_path"], "1-13")
