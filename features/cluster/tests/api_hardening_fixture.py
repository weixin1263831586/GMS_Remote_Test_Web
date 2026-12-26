from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from features.auth import CurrentUser
from features.cluster import api as cluster_api
from features.cluster.repository import ClusterRepository
from features.cluster.service import ClusterService
from foundation.net.remote_execution import bind_remote_execution_journal
from foundation.transfer import TransferStore


class ClusterApiHardeningFixture:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        bind_remote_execution_journal(Path(self.temp.name) / "remote_executions.sqlite3")
        self.repo = ClusterRepository(Path(self.temp.name) / "cluster.sqlite3")
        self.repo.register_worker({
            "worker_id": "worker-246",
            "name": "remote",
            "hostname": "ats-246",
            "address": "172.16.14.246",
            "agent_version": "1",
            "max_jobs": 1,
            "capabilities": {"adb": True, "aoa_identity_fencing_v1": True, "aoa_hid_modes_v1": True},
        })
        self.repo.heartbeat("worker-246", {
            "agent_version": "1",
            "running_jobs": [],
            "devices": [{"serial": "ABC", "state": "available"}],
            "suites": [],
        })
        self.previous_service = cluster_api.cluster_service
        cluster_api.cluster_service = ClusterService(self.repo)
        app = FastAPI()
        from foundation.web.error_model import register_api_error_handler
        register_api_error_handler(app)

        @app.middleware("http")
        async def admin_identity(request: Request, call_next):
            username = request.headers.get("X-Test-User", "admin")
            request.state.current_user = CurrentUser(
                id=f"{username}-id",
                username=username,
                role=request.headers.get("X-Test-Role", "admin"),
            )
            request.state.auth_method = "session"
            if request.headers.get("X-Test-Elevated"):
                request.state.is_elevated = True
            return await call_next(request)

        app.include_router(cluster_api.router)
        self.client = TestClient(app)
        self.tokens_path = Path(self.temp.name) / "cluster.json"
        self.tokens_path.write_text(
            json.dumps({"worker_tokens": {"worker-246": "token"}}),
            encoding="utf-8",
        )
        self.env = patch.dict(
            "os.environ", {"GMS_WORKER_TOKENS_FILE": str(self.tokens_path)}
        )
        self.env.start()
        self.transfer_store = TransferStore(Path(self.temp.name) / "unified_transfers")
        self.transfer_store_patch = patch(
            "features.cluster.transfers.ingest.get_active_transfer_store",
            return_value=self.transfer_store,
        )
        self.transfer_store_patch.start()

    def tearDown(self):
        self.transfer_store_patch.stop()
        self.env.stop()
        self.client.close()
        bind_remote_execution_journal(None)
        cluster_api.cluster_service = self.previous_service
        self.temp.cleanup()

    def ingest_unified_transfer(
        self,
        content: bytes,
        *,
        worker_id: str = "worker-246",
        filename: str = "report.zip",
    ):
        return self.transfer_store.ingest_bytes_stream(
            iter([content]),
            owner_id=f"worker:{worker_id}",
            filename=filename,
            size_bytes=len(content),
        )

    def worker_headers(self):
        return {
            "Authorization": "Bearer token",
            "X-GMS-Worker-ID": "worker-246",
        }
