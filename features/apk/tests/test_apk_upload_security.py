import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.apk import api as apk_api
from features.apk import runtime
from features.auth import CurrentUser
from foundation.transfer import TransferStore


class ApkUploadSecurityTests(unittest.TestCase):
    def setUp(self):
        self.runtime_directory = TemporaryDirectory()
        root = Path(self.runtime_directory.name)
        self.transfer_store = TransferStore(root / '_transfers')
        self.transfer_patcher = patch.object(
            apk_api, 'get_active_transfer_store', return_value=self.transfer_store
        )
        self.transfer_patcher.start()
        runtime.configure_runtime(
            global_state=SimpleNamespace(
                apk_analysis_tasks={},
                apk_analysis_tasks_lock=threading.RLock(),
                apk_upload_locks={},
                apk_upload_locks_lock=threading.RLock(),
                background_tasks=set(),
            ),
            get_client_id_from_request=lambda _request: 'owner',
            apk_max_tasks=20,
            apk_max_file_size=500 * 1024 * 1024,
            apk_max_source_file_size=2 * 1024 * 1024,
            apk_upload_dir=str(root),
        )
        app = FastAPI()

        @app.middleware('http')
        async def authenticate_test_request(request, call_next):
            owner_id = request.headers.get('x-test-owner', 'owner')
            actor_id = request.headers.get('x-test-actor', owner_id)
            username = request.headers.get('x-test-username', owner_id)
            role = request.headers.get('x-test-role', 'user')
            perms = frozenset(
                p.strip() for p in request.headers.get('x-test-perms', '').split(',') if p.strip()
            )
            request.state.current_user = CurrentUser(
                id=actor_id,
                username=username,
                role=role,
                extra_permissions=perms,
                resource_owner_id=owner_id,
            )
            return await call_next(request)

        app.include_router(apk_api.router)
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.transfer_patcher.stop()
        self.runtime_directory.cleanup()

    def _ingest(self, owner: str = 'owner', filename: str = 'app.apk', payload: bytes = b'apk') -> str:
        session = self.transfer_store.ingest_bytes_stream(
            iter([payload]),
            owner_id=f'owner:{owner}',
            filename=filename,
            size_bytes=len(payload),
        )
        return session.transfer_id

    def test_same_named_agent_tokens_across_accounts_cannot_collide_on_transfer(self):
        tid = self._ingest('alice', 'app.apk', b'alice')
        # Bob has an Agent Token with the exact same display name ('agent:ci')
        takeover = self.client.post(
            '/api/apk/upload',
            headers={
                'x-test-owner': 'bob',
                'x-test-actor': 'agent:tok-bob',
                'x-test-username': 'agent:ci',
                'x-test-role': 'agent',
                'x-test-perms': 'apk.analyze_own',
            },
            data={'transfer_id': tid, 'file_name': 'app.apk'},
        )
        self.assertEqual(takeover.status_code, 409)

        # Alice's own Agent Token (same username 'agent:ci', owner='alice') shares Alice's transfer partition
        with TemporaryDirectory() as tmp, patch.object(runtime, 'apk_upload_dir', tmp):
            allowed = self.client.post(
                '/api/apk/upload',
                headers={
                    'x-test-owner': 'alice',
                    'x-test-actor': 'agent:tok-alice',
                    'x-test-username': 'agent:ci',
                    'x-test-role': 'agent',
                    'x-test-perms': 'apk.analyze_own',
                },
                data={'transfer_id': tid, 'file_name': 'app.apk'},
            )
        self.assertEqual(allowed.status_code, 200, allowed.text)

    def test_rejects_invalid_transfer_id(self):
        response = self.client.post('/api/apk/upload', data={
            'transfer_id': 'not-a-valid-transfer-id',
            'file_name': 'app.apk',
        })
        self.assertEqual(response.status_code, 400)

    def test_transfer_session_cannot_be_taken_over_by_another_owner(self):
        tid = self._ingest('alice', 'app.apk', b'alice')
        takeover = self.client.post('/api/apk/upload', headers={'x-test-owner': 'bob'}, data={
            'transfer_id': tid,
            'file_name': 'app.apk',
        })
        self.assertEqual(takeover.status_code, 409)

    def test_enforces_max_file_size_before_materialize(self):
        tid = self._ingest('owner', 'app.apk', b'123456')
        with TemporaryDirectory() as tmp, patch.object(runtime, 'apk_upload_dir', tmp), patch.object(
            runtime, 'apk_max_file_size', 5
        ):
            oversized = self.client.post('/api/apk/upload', data={
                'transfer_id': tid,
                'upload_id': '00000000-0000-0000-0000-000000000003',
                'file_name': 'app.apk',
            })
            self.assertEqual(oversized.status_code, 413)
            self.assertEqual(list(Path(tmp).rglob('*.apk')), [])

    def test_enforces_owner_quota_including_incoming_session_size_bytes(self):
        from features.apk import api as apk_api

        tid = self._ingest('owner', 'app.apk', b'123456')
        with (
            TemporaryDirectory() as tmp,
            patch.object(runtime, 'apk_upload_dir', tmp),
            patch.object(apk_api, '_apk_owner_quota_bytes', return_value=10),
            patch.object(apk_api, '_owner_apk_disk_usage_bytes', return_value=6),
        ):
            over_quota = self.client.post('/api/apk/upload', data={
                'transfer_id': tid,
                'upload_id': '00000000-0000-0000-0000-000000000013',
                'file_name': 'app.apk',
            })
            self.assertEqual(over_quota.status_code, 413)
            self.assertEqual(list(Path(tmp).rglob('*.apk')), [])

    def test_capacity_never_evicts_analyzing_task(self):
        existing_id = '00000000-0000-0000-0000-000000000004'
        runtime.global_state.apk_analysis_tasks[existing_id] = {
            'status': 'analyzing', 'timestamp': 1, 'owner_id': 'owner',
        }
        tid = self._ingest('owner', 'new.apk', b'apk')
        with TemporaryDirectory() as tmp, patch.object(runtime, 'apk_upload_dir', tmp), patch.object(
            runtime, 'apk_max_tasks', 1
        ):
            response = self.client.post('/api/apk/upload', data={
                'transfer_id': tid,
                'upload_id': '00000000-0000-0000-0000-000000000005',
                'file_name': 'new.apk',
            })
        self.assertEqual(response.status_code, 429)
        self.assertIn(existing_id, runtime.global_state.apk_analysis_tasks)

    def test_admin_and_user_can_upload_when_other_accounts_fill_the_pool(self):
        foreign_ids = ['00000000-0000-0000-0000-000000000011', '00000000-0000-0000-0000-000000000012']
        for task_id, status in zip(foreign_ids, ['analyzing', 'completed']):
            runtime.global_state.apk_analysis_tasks[task_id] = {
                'status': status, 'timestamp': 1, 'owner_id': 'other-account',
            }
        with patch.object(runtime, 'apk_max_tasks', 1):
            for role, owner_id in [('admin', 'admin-account'), ('user', 'user-account')]:
                with self.subTest(role=role):
                    tid = self._ingest(owner_id, 'new.apk', b'apk')
                    response = self.client.post('/api/apk/upload', headers={
                        'x-test-owner': owner_id, 'x-test-role': role,
                    }, data={'transfer_id': tid, 'file_name': 'new.apk'})
                    self.assertEqual(response.status_code, 200, response.text)
                    task_id = response.json()['data']['task_id']
                    self.assertEqual(runtime.global_state.apk_analysis_tasks[task_id]['owner_id'], owner_id)
        self.assertTrue(all(task_id in runtime.global_state.apk_analysis_tasks for task_id in foreign_ids))

    def test_capacity_cleanup_never_evicts_another_owners_completed_task(self):
        existing_id = '00000000-0000-0000-0000-000000000009'
        runtime.global_state.apk_analysis_tasks[existing_id] = {
            'status': 'completed', 'timestamp': 1, 'owner_id': 'bob',
        }
        tid = self._ingest('alice', 'new.apk', b'apk')
        with TemporaryDirectory() as tmp, patch.object(runtime, 'apk_upload_dir', tmp), patch.object(
            runtime, 'apk_max_tasks', 1
        ):
            response = self.client.post('/api/apk/upload', headers={'x-test-owner': 'alice'}, data={
                'transfer_id': tid,
                'upload_id': '00000000-0000-0000-0000-000000000010',
                'file_name': 'new.apk',
            })

        self.assertEqual(response.status_code, 200)
        self.assertIn(existing_id, runtime.global_state.apk_analysis_tasks)
        self.assertEqual(runtime.global_state.apk_analysis_tasks[
            '00000000-0000-0000-0000-000000000010'
        ]['owner_id'], 'alice')

    def test_tasks_are_isolated_by_owner(self):
        task_id = '00000000-0000-0000-0000-000000000006'
        tid = self._ingest('alice', 'app.apk', b'apk')
        with TemporaryDirectory() as tmp, patch.object(runtime, 'apk_upload_dir', tmp), patch.object(
            runtime, 'get_client_id_from_request',
            side_effect=lambda request: request.headers.get('x-test-owner'),
        ):
            uploaded = self.client.post('/api/apk/upload', headers={'x-test-owner': 'alice'}, data={
                'transfer_id': tid, 'upload_id': task_id, 'file_name': 'app.apk',
            })
            alice = self.client.get(f'/api/apk/status/{task_id}', headers={'x-test-owner': 'alice'})
            bob = self.client.get(f'/api/apk/status/{task_id}', headers={'x-test-owner': 'bob'})
            bob_delete = self.client.delete(f'/api/apk/task/{task_id}', headers={'x-test-owner': 'bob'})
        self.assertEqual(uploaded.status_code, 200)
        self.assertEqual(alice.status_code, 200)
        self.assertEqual(bob.status_code, 404)
        self.assertEqual(bob_delete.status_code, 404)

    def test_running_task_cannot_be_deleted_or_reused(self):
        task_id = '00000000-0000-0000-0000-000000000007'
        runtime.global_state.apk_analysis_tasks[task_id] = {
            'status': 'analyzing', 'timestamp': 1, 'owner_id': 'owner',
        }
        tid = self._ingest('owner', 'replacement.apk', b'apk')
        with TemporaryDirectory() as tmp, patch.object(runtime, 'apk_upload_dir', tmp):
            reused = self.client.post('/api/apk/upload', data={
                'transfer_id': tid, 'upload_id': task_id, 'file_name': 'replacement.apk',
            })
            deleted = self.client.delete(f'/api/apk/task/{task_id}')

        self.assertEqual(reused.status_code, 409)
        self.assertEqual(deleted.status_code, 409)
        self.assertIn(task_id, runtime.global_state.apk_analysis_tasks)


def _download_cleanup_principal():
    return SimpleNamespace(
        id="u1",
        username="user",
        role="user",
        resource_owner_id="u1",
        has_permission=lambda _scope: True,
    )


class ApkDownloadCleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.upload_dir = Path(self.tmp.name) / "uploads"
        self.output_dir = Path(self.tmp.name) / "output" / "sources"
        self.output_dir.mkdir(parents=True)
        (self.output_dir / "Example.java").write_text(
            "class Example {}\n", encoding="utf-8"
        )
        self.task_id = "1b2b3c4d-1111-2222-3333-444455556666"
        runtime.configure_runtime(
            apk_upload_dir=str(self.upload_dir),
            global_state=SimpleNamespace(
                apk_analysis_tasks={},
                apk_analysis_tasks_lock=threading.RLock(),
            ),
            project_root=".",
        )
        # configure_runtime 会用持久化 store 重放任务表，种子任务必须在
        # 其后注入内存表。
        with runtime.global_state.apk_analysis_tasks_lock:
            runtime.global_state.apk_analysis_tasks[self.task_id] = {
                "task_id": self.task_id,
                "filename": "app.apk",
                "status": "completed",
                "progress": 100,
                "timestamp": 1,
                "owner_id": "u1",
                "output_dir": str(self.output_dir.parent),
            }
        app = FastAPI()
        app.include_router(apk_api.router)
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        runtime.configure_runtime(
            apk_upload_dir=None,
            apk_task_store=None,
            global_state=None,
        )
        self.tmp.cleanup()

    def _expected_zip(self) -> Path:
        return self.upload_dir / self.task_id / "app_decompiled.zip"

    def test_aborted_download_still_removes_temp_zip(self):
        with patch.object(
            apk_api, "require_authenticated_user", return_value=_download_cleanup_principal()
        ), patch(
            "features.auth.access.require_authenticated_user",
            return_value=_download_cleanup_principal(),
        ), self.client.stream(
            "GET", f"/api/apk/download/{self.task_id}"
        ) as response:
            self.assertEqual(response.status_code, 200)
            for chunk in response.iter_bytes():
                if chunk:
                    break  # 中途断开
        self.assertFalse(
            self._expected_zip().exists(),
            "客户端中断后临时 ZIP 必须被清理",
        )

    def test_completed_download_removes_temp_zip(self):
        with patch.object(
            apk_api, "require_authenticated_user", return_value=_download_cleanup_principal()
        ), patch(
            "features.auth.access.require_authenticated_user",
            return_value=_download_cleanup_principal(),
        ):
            response = self.client.get(f"/api/apk/download/{self.task_id}")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content)
        self.assertFalse(
            self._expected_zip().exists(),
            "完整下载后临时 ZIP 必须被清理",
        )


if __name__ == '__main__':
    unittest.main()
