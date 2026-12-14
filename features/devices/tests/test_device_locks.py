import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch


class DeviceLockManagerTests(unittest.TestCase):
    def test_separate_managers_compete_without_database_error(self):
        from features.devices.locks import DeviceLockManager

        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / 'locks.sqlite3'
            managers = [DeviceLockManager(db_path), DeviceLockManager(db_path)]
            barrier = threading.Barrier(2)
            results = []

            def acquire(index):
                barrier.wait()
                results.append(
                    managers[index].lock_device('SERIAL-1', f'client-{index}', f'user-{index}')
                )

            threads = [threading.Thread(target=acquire, args=(index,)) for index in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            self.assertEqual(sorted(success for success, _ in results), [False, True])

    def test_unlock_all_does_not_release_same_source_on_other_worker(self):
        from features.devices.locks import DeviceLockManager

        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / 'claims.sqlite3'
            local = DeviceLockManager(db_path, local_worker_id='worker-a')
            remote = DeviceLockManager(db_path, local_worker_id='worker-b')
            ok, _ = local.lock_device('LOCAL', 'alice', 'Alice')
            self.assertTrue(ok)
            ok, _ = remote.lock_device('REMOTE', 'alice', 'Alice')
            self.assertTrue(ok)
            self.assertEqual(local.unlock_all('alice'), 1)
            self.assertIsNone(local.get_lock_status('LOCAL'))
            self.assertIsNotNone(remote.get_lock_status('REMOTE'))

    def test_plain_unlock_cannot_release_cluster_job_of_same_owner(self):
        from features.devices.locks import DeviceLockManager

        with tempfile.TemporaryDirectory() as directory:
            locks = DeviceLockManager(Path(directory) / 'claims.sqlite3')
            ok, _ = locks.lock_devices(
                ['CLUSTER'], 'alice', 'Alice',
                source_id='job:123', source_type='cluster-job',
            )
            self.assertTrue(ok)
            unlocked, _ = locks.unlock_device('CLUSTER', 'alice')
            self.assertFalse(unlocked)
            self.assertIsNotNone(locks.get_lock_status('CLUSTER'))
            self.assertEqual(locks.unlock_all('alice'), 0)
            self.assertIsNotNone(locks.get_lock_status('CLUSTER'))

    def test_force_unlock_rejects_active_bootloader_but_allows_manual_lock(self):
        """活动 local-bootloader-{lock,unlock} 不可强制释放；手工被动占用仍可以。

        强制释放活动 Bootloader 操作会与未确认退出的远端命令重叠；
        退出未确认的占用必须等待 review_required 审核释放。
        """
        from features.devices.locks import DeviceLockManager

        with tempfile.TemporaryDirectory() as directory:
            locks = DeviceLockManager(Path(directory) / 'claims.sqlite3')
            ok, _ = locks.lock_device('MANUAL', 'alice', 'Alice')
            self.assertTrue(ok)
            released, _ = locks.force_unlock_device('MANUAL')
            self.assertTrue(released)

            for serial, source_type in (
                ('BOOT-LOCK', 'local-bootloader-lock'),
                ('BOOT-UNLOCK', 'local-bootloader-unlock'),
            ):
                with self.subTest(source_type=source_type):
                    ok, _ = locks.lock_device(
                        serial, 'alice', 'Alice', source_type=source_type,
                    )
                    self.assertTrue(ok)
                    released, message = locks.force_unlock_device(serial)
                    self.assertFalse(released)
                    self.assertIn('Bootloader', message)
                    self.assertIsNotNone(locks.get_lock_status(serial))

    def test_refresh_locks_only_renews_devices_owned_by_client(self):
        from features.devices.locks import DeviceLockManager

        locks = DeviceLockManager()
        locks.lock_device("SERIAL-1", "client-1", "alice")
        locks.lock_device("SERIAL-2", "client-2", "bob")

        renewed = locks.refresh_locks("client-1", ["SERIAL-1", "SERIAL-2", "missing"])

        self.assertEqual(renewed, 1)
        self.assertEqual(locks.get_lock_status("SERIAL-1")["client_id"], "client-1")
        self.assertEqual(locks.get_lock_status("SERIAL-2")["client_id"], "client-2")

    def test_force_unlock_releases_other_users_device_lock(self):
        from features.devices.locks import DeviceLockManager

        locks = DeviceLockManager()
        locks.lock_device("SERIAL-1", "client-id-1", "alice")

        status = locks.get_lock_status("SERIAL-1")
        self.assertEqual(status["locked_by"], "alice")
        self.assertEqual(status["client_id"], "client-id-1")

        success, _message = locks.unlock_device("SERIAL-1", "client-id-2")
        self.assertFalse(success)
        self.assertIsNotNone(locks.get_lock_status("SERIAL-1"))

        success, _message = locks.force_unlock_device("SERIAL-1")
        self.assertTrue(success)
        self.assertIsNone(locks.get_lock_status("SERIAL-1"))


    def test_stale_unlock_keeps_a_reused_local_source(self):
        from features.devices.locks import DeviceLockManager

        with tempfile.TemporaryDirectory() as directory:
            locks = DeviceLockManager(Path(directory) / "claims.sqlite3")
            self.assertTrue(locks.lock_device("SERIAL-1", "alice", "Alice")[0])
            device_key = f"{locks.local_worker_id}:SERIAL-1"
            observed = locks.registry.held_claim(device_key)
            self.assertIsNotNone(observed)
            source = observed["source_id"]
            locks.registry.release(source)
            acquired, rows = locks.registry.acquire(
                [{
                    "device_key": device_key,
                    "worker_id": locks.local_worker_id,
                    "serial": "SERIAL-1",
                }],
                owner_id="bob",
                username="Bob",
                source_type="local",
                source_id=source,
                ttl_seconds=600,
            )
            self.assertTrue(acquired)
            successor_id = rows[0]["id"]

            with patch.object(locks.registry, "held_claim", return_value=observed):
                locks.unlock_device("SERIAL-1", "alice")

            active = locks.registry.active_claim(device_key)
            self.assertIsNotNone(active)
            self.assertEqual(active["id"], successor_id)

    def test_unlock_releases_the_lease_it_still_holds(self):
        from features.devices.locks import DeviceLockManager

        with tempfile.TemporaryDirectory() as directory:
            locks = DeviceLockManager(Path(directory) / "claims.sqlite3")
            self.assertTrue(locks.lock_device("SERIAL-1", "alice", "Alice")[0])
            device_key = f"{locks.local_worker_id}:SERIAL-1"
            unlocked, message = locks.unlock_device("SERIAL-1", "alice")
            self.assertTrue(unlocked, message)
            self.assertIsNone(locks.registry.active_claim(device_key))

    def test_stale_unlock_all_keeps_a_reused_local_source(self):
        from features.devices.locks import DeviceLockManager

        with tempfile.TemporaryDirectory() as directory:
            locks = DeviceLockManager(Path(directory) / "claims.sqlite3")
            self.assertTrue(locks.lock_device("SERIAL-1", "alice", "Alice")[0])
            device_key = f"{locks.local_worker_id}:SERIAL-1"
            observed = locks.registry.list_active(
                worker_id=locks.local_worker_id, owner_id="alice",
            )
            source = observed[0]["source_id"]
            locks.registry.release(source)
            acquired, rows = locks.registry.acquire(
                [{
                    "device_key": device_key,
                    "worker_id": locks.local_worker_id,
                    "serial": "SERIAL-1",
                }],
                owner_id="bob",
                username="Bob",
                source_type="local",
                source_id=source,
                ttl_seconds=600,
            )
            self.assertTrue(acquired)
            successor_id = rows[0]["id"]

            with patch.object(locks.registry, "list_active", return_value=observed):
                locks.unlock_all("alice")

            active = locks.registry.active_claim(device_key)
            self.assertIsNotNone(active)
            self.assertEqual(active["id"], successor_id)

    def test_force_unlock_rejects_active_local_factory_reset(self):
        """活动 local-factory_reset 不可强制释放：与 bootloader 同一保护。"""
        from features.devices.locks import DeviceLockManager

        with tempfile.TemporaryDirectory() as directory:
            locks = DeviceLockManager(Path(directory) / 'claims.sqlite3')
            ok, _ = locks.lock_device(
                'RESET', 'alice', 'Alice', source_type='local-factory_reset',
            )
            self.assertTrue(ok)
            released, message = locks.force_unlock_device('RESET')
            self.assertFalse(released)
            self.assertIn('恢复出厂', message)
            self.assertEqual(
                locks.get_lock_status('RESET')['source_type'], 'local-factory_reset',
            )

    def test_force_unlock_cannot_release_successor_or_transferred_claim(self):
        from features.devices.locks import DeviceLockManager

        for transfer in (False, True):
            with self.subTest(transfer=transfer):
                locks = DeviceLockManager()
                self.assertTrue(locks.lock_device("SERIAL-1", "alice", "Alice")[0])
                original = locks.registry.force_release
                source = locks.get_lock_status("SERIAL-1")["source_id"]

                def change_claim(device_key, *, transfer=transfer, locks=locks,
                                 source=source, original=original, **kwargs):
                    if transfer:
                        self.assertEqual(locks.registry.transfer(
                            source, "job:next",
                            source_type="cluster-job", ttl_seconds=60,
                        ), 1)
                    else:
                        locks.registry.release(source)
                        self.assertTrue(locks.lock_devices(
                            ["SERIAL-1"], "bob", "Bob",
                            source_id="job:next", source_type="cluster-job",
                        )[0])
                    return original(device_key, **kwargs)

                with patch.object(locks.registry, "force_release", side_effect=change_claim):
                    self.assertFalse(locks.force_unlock_device("SERIAL-1")[0])
                self.assertEqual(locks.get_lock_status("SERIAL-1")["source_id"], "job:next")


if __name__ == "__main__":
    unittest.main()
