"""增量附件刷新（条件请求复用）的行为契约。

全部使用本地假 Redmine（不访问真实站点），覆盖：

- 同一 bytes 的第二次快照只做条件请求，服务器未发响应体；
- ETag 变化 / query 变化 / 配置 origin 变化 / 跨 owner 一律重新下载；
- 304 必须回执同一个强校验器，否则无条件重试一次；
- 弱校验器、缺失校验器、损坏 sidecar 都不产生复用；
- 304 之后保留字节缺失/损坏 → 无条件重试一次，绝不回退旧字节；
- 401/403/404/5xx 不会用旧字节顶替；
- 快照各自独立持有原件，保留策略回收旧快照后新快照不受影响；
- sidecar 位于成员文件命名空间之外且不含 URL/查询串/凭据。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

import pytest

from features.redmine.evidence import refresh as evidence_refresh
from features.redmine.tests.evidence.test_evidence_pipeline import EvidencePipelineFixture


ISSUE_ID = 700100
LOG_ATTACHMENT = 880001
NOTE_ATTACHMENT = 880002


class _IncrementalRedmineHandler(BaseHTTPRequestHandler):
    """按服务器状态应答的假 Redmine：支持强/弱 ETag 与条件 GET。"""

    protocol_version = "HTTP/1.1"
    server_version = "FakeIncrementalRedmine/1"

    def log_message(self, *args):
        pass

    def _send(self, status, body=b"", content_type="application/octet-stream", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if status != 304:
            self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if body and status != 304:
            self.wfile.write(body)

    def do_GET(self):
        server = self.server.owner
        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith("/issues/") and path.endswith(".json"):
            if not self.headers.get("X-Redmine-API-Key") and not self.headers.get("Authorization"):
                self._send(401, b'{"errors":["unauthorized"]}', "application/json")
                return
            self._send(
                200,
                json.dumps(server.issue_document(), ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8",
            )
            return
        if path.startswith("/attachments/download/"):
            parts = path.split("/")
            attachment_id = parts[parts.index("download") + 1]
            server.record(attachment_id, self.path, self.headers.get("If-None-Match"))
            state = server.attachments.get(attachment_id)
            if state is None:
                self._send(404, b"missing", "text/plain")
                return
            if state["deny_status"]:
                self._send(state["deny_status"], b"denied", "text/plain")
                return
            if state["redirect_target"] and "redirected=1" not in self.path:
                self._send(
                    303,
                    headers={
                        "Location": f"/attachments/download/{attachment_id}/"
                        f"{state['filename']}?redirected=1",
                    },
                )
                return
            if state["partial_status"]:
                payload = state["payload"]
                half = payload[: max(1, len(payload) // 2)]
                server.bodies_served[attachment_id] = server.bodies_served.get(attachment_id, 0) + 1
                if state["partial_status"] == 200:
                    # 畸形但"成功"的应答：状态 200 却带 Content-Range。
                    served, extra = payload, {"Content-Range": f"bytes 0-{len(payload) - 1}/{len(payload)}"}
                else:
                    served, extra = half, {"Content-Range": f"bytes 0-{len(half) - 1}/{len(payload)}"}
                self._send(
                    state["partial_status"], served, state["content_type"], headers=extra,
                )
                return
            if_none_match = self.headers.get("If-None-Match") or ""
            if if_none_match and state["etag"] and if_none_match == state["etag"]:
                server.not_modified += 1
                headers = {}
                mode = server.not_modified_etag
                if mode == "echo":
                    headers["ETag"] = state["etag"]
                elif mode == "other":
                    headers["ETag"] = '"another-representation"'
                elif mode == "weak":
                    headers["ETag"] = f'W/{state["etag"]}'
                self._send(304, headers=headers)
                return
            server.bodies_served[attachment_id] = server.bodies_served.get(attachment_id, 0) + 1
            headers = {"ETag": state["etag"]} if state["etag"] else {}
            self._send(
                200, state["payload"], state["content_type"], headers=headers,
            )
            return
        self._send(404, b"unknown", "text/plain")


class FakeIncrementalRedmine:
    """可变的假站点状态：附件内容/校验器/应答模式都由测试直接改写。"""

    def __init__(self):
        self.attachments: dict[str, dict] = {
            str(LOG_ATTACHMENT): {
                "filename": "logcat.log",
                "content_type": "text/plain",
                "payload": b"AssertionError first body\n" * 32,
                "etag": '"log-v1"',
                "query": "",
                "deny_status": 0,
                "redirect_target": False,
                "partial_status": 0,
            },
            str(NOTE_ATTACHMENT): {
                "filename": "note.txt",
                "content_type": "text/plain",
                "payload": b"note body\n",
                "etag": '"note-v1"',
                "query": "",
                "deny_status": 0,
                "redirect_target": False,
                "partial_status": 0,
            },
        }
        self.not_modified_etag = "echo"
        self.requests: list[dict] = []
        self.bodies_served: dict[str, int] = {}
        self.not_modified = 0
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _IncrementalRedmineHandler)
        self._server.owner = self
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    # ------------------------------------------------------------- server state

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def issue_document(self) -> dict:
        attachments = []
        for attachment_id, state in self.attachments.items():
            query = state["query"]
            attachments.append({
                "id": int(attachment_id),
                "filename": state["filename"],
                "filesize": len(state["payload"]),
                "content_type": state["content_type"],
                "content_url": (
                    f"{self.base_url}/attachments/download/{attachment_id}/"
                    f"{state['filename']}{query}"
                ),
                "created_on": "2026-08-02T08:00:00Z",
                "author": {"id": 8, "name": "tester"},
            })
        return {
            "issue": {
                "id": ISSUE_ID,
                "subject": "incremental refresh",
                "description": "description",
                "project": {"id": 1, "name": "p"},
                "tracker": {"id": 2, "name": "t"},
                "status": {"id": 1, "name": "New"},
                "priority": {"id": 4, "name": "High"},
                "created_on": "2026-08-01T08:00:00Z",
                "updated_on": "2026-09-01T08:00:00Z",
                "journals": [],
                "attachments": attachments,
            }
        }

    def record(self, attachment_id: str, path: str, if_none_match: str | None) -> None:
        self.requests.append({
            "attachment_id": attachment_id,
            "path": path,
            "if_none_match": if_none_match,
        })

    def requests_for(self, attachment_id: int | str) -> list[dict]:
        return [item for item in self.requests if item["attachment_id"] == str(attachment_id)]

    def set_payload(self, attachment_id: int, payload: bytes, etag: str) -> None:
        state = self.attachments[str(attachment_id)]
        state["payload"] = payload
        state["etag"] = etag

    def set_query(self, attachment_id: int, query: str) -> None:
        self.attachments[str(attachment_id)]["query"] = query

    # ------------------------------------------------------------------ context

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *args):
        self._server.shutdown()
        self._server.server_close()


def _stored_path(store, artifact_id: str) -> str:
    with store._lock, store._connect() as conn:
        row = conn.execute(
            "SELECT stored_path FROM redmine_evidence_artifacts WHERE artifact_id = ?",
            (artifact_id,),
        ).fetchone()
    return str(row["stored_path"]) if row is not None else ""


def _artifact(store, snapshot_id: str, attachment_id: int) -> dict:
    artifacts = {
        str(item["attachment_id"]): item for item in store.list_artifacts(snapshot_id)
    }
    return artifacts[str(attachment_id)]


async def _cancel_during_copy(retained: dict, target: Path) -> None:
    """取消一次正在复制保留原件的复用，验证收尾语义。"""
    from features.redmine.evidence import fetch as evidence_fetch
    from features.redmine.evidence.fetch import EvidenceFetcher

    fetcher = EvidenceFetcher.__new__(EvidenceFetcher)
    started = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()
    loop = asyncio.get_running_loop()
    real_copy = evidence_fetch._refresh.copy_verified

    def slow_copy(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        try:
            assert release.wait(10), "test did not release the copy worker"
            return real_copy(*args, **kwargs)
        finally:
            finished.set()

    with patch.object(evidence_fetch._refresh, "copy_verified", slow_copy):
        task = asyncio.ensure_future(fetcher._materialize_retained(retained, target))
        await asyncio.wait_for(started.wait(), timeout=10)
        task.cancel()
        # 复制线程仍被阻塞：取消不得提前结束。
        await asyncio.sleep(0.05)
        assert not task.done(), "cancellation returned before the copy worker settled"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
    assert finished.is_set(), "copy worker did not settle before cancellation completed"


class IncrementalRefreshTests(EvidencePipelineFixture, unittest.TestCase):

    def _fetch(self, *, owner: str = "owner-a") -> dict:
        from features.redmine.evidence.fetch import EvidenceFetcher

        fetcher = EvidenceFetcher(owner)
        snapshot = fetcher.create_snapshot(ISSUE_ID, download="all")
        return asyncio.run(fetcher.run(snapshot))

    def _store(self, owner: str = "owner-a"):
        from features.redmine.evidence.store import owner_evidence_store

        return owner_evidence_store(owner)

    # ------------------------------------------------- same bytes, no new body

    def test_second_snapshot_skips_body_and_keeps_independent_copy(self):
        with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
            first = self._fetch()
            second = self._fetch()
        store = self._store()

        self.assertEqual(first["status"], "ready")
        self.assertEqual(second["status"], "ready")
        # 第二次只做条件请求：服务器没有发响应体。
        self.assertEqual(server.bodies_served, {str(LOG_ATTACHMENT): 1, str(NOTE_ATTACHMENT): 1})
        self.assertEqual(server.not_modified, 2)
        conditional = server.requests_for(LOG_ATTACHMENT)[1]
        self.assertEqual(conditional["if_none_match"], '"log-v1"')

        # 每个快照各自持有原件文件，内容一致、路径互不相同。
        first_artifact = _artifact(store, first["snapshot_id"], LOG_ATTACHMENT)
        second_artifact = _artifact(store, second["snapshot_id"], LOG_ATTACHMENT)
        self.assertEqual(first_artifact["status"], "ready")
        self.assertEqual(second_artifact["status"], "ready")
        self.assertEqual(first_artifact["sha256"], second_artifact["sha256"])
        first_path = store.resolve_internal(_stored_path(store, first_artifact["artifact_id"]))
        second_path = store.resolve_internal(_stored_path(store, second_artifact["artifact_id"]))
        self.assertNotEqual(first_path, second_path)
        self.assertEqual(first_path.read_bytes(), second_path.read_bytes())

    def test_sidecar_lives_outside_member_namespace_and_stores_no_secrets(self):
        with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
            server.set_query(LOG_ATTACHMENT, "?private_token=do-not-persist")
            result = self._fetch()
        store = self._store()
        artifact = _artifact(store, result["snapshot_id"], LOG_ATTACHMENT)
        snapshot = store.get_snapshot(result["snapshot_id"])
        sidecar = (
            store.snapshot_dir(snapshot)
            / evidence_refresh.VALIDATOR_DIRNAME
            / f"{artifact['artifact_id']}.json"
        )
        stored = store.resolve_internal(_stored_path(store, artifact["artifact_id"]))

        self.assertTrue(sidecar.is_file())
        self.assertEqual(stored.parent, store.snapshot_dir(snapshot) / "attachments" / artifact["artifact_id"])
        self.assertNotEqual(sidecar.parent, stored.parent)
        raw = sidecar.read_text(encoding="utf-8")
        record = json.loads(raw)
        self.assertEqual(
            set(record), {"url_fingerprint", "etag", "sha256", "size_bytes"},
        )
        self.assertNotIn("do-not-persist", raw)
        self.assertNotIn("private_token", raw)
        self.assertNotIn("http", raw)
        self.assertEqual(record["etag"], '"log-v1"')
        self.assertEqual(record["sha256"], artifact["sha256"])

    def test_attachment_api_payload_does_not_expose_validator(self):
        from features.redmine.evidence.api import EvidenceError, _get_artifact

        with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
            result = self._fetch()
        store = self._store()
        artifact = _artifact(store, result["snapshot_id"], LOG_ATTACHMENT)
        exposed = _get_artifact("owner-a", artifact["artifact_id"])
        self.assertNotIn("url_fingerprint", exposed)
        self.assertNotIn("etag", exposed)
        self.assertNotIn("validators", json.dumps(exposed, ensure_ascii=False))
        with self.assertRaises(EvidenceError):
            _get_artifact("owner-a", artifact["artifact_id"] + "x")

    # ---------------------------------------------- changed representation

    def test_changed_etag_downloads_new_bytes(self):
        with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
            first = self._fetch()
            changed = b"AssertionError second body\n" * 16
            server.set_payload(LOG_ATTACHMENT, changed, '"log-v2"')
            second = self._fetch()
        store = self._store()

        self.assertEqual(server.bodies_served[str(LOG_ATTACHMENT)], 2)
        self.assertEqual(server.not_modified, 1)  # 只有未变化的 note.txt 得到 304
        artifact = _artifact(store, second["snapshot_id"], LOG_ATTACHMENT)
        self.assertEqual(artifact["sha256"], hashlib.sha256(changed).hexdigest())
        self.assertNotEqual(
            artifact["sha256"], _artifact(store, first["snapshot_id"], LOG_ATTACHMENT)["sha256"],
        )

    def test_changed_query_string_defeats_reuse(self):
        with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
            self._fetch()
            server.set_query(LOG_ATTACHMENT, "?v=2")
            self._fetch()
        second_request = server.requests_for(LOG_ATTACHMENT)[1]
        self.assertIsNone(second_request["if_none_match"])
        self.assertEqual(server.bodies_served[str(LOG_ATTACHMENT)], 2)

    def test_changed_configured_origin_defeats_reuse(self):
        with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
            self._fetch()
            store = self._store()
            # 同一份保留字节，但记录的 Redmine 源与当前配置不再一致。
            latest = store.latest_snapshot_for_issue(ISSUE_ID)
            manifest = dict(latest["manifest"])
            manifest["redmine_source"] = "0" * 64
            store.update_snapshot(latest["snapshot_id"], manifest_json=manifest)
            self._fetch()
        self.assertIsNone(server.requests_for(LOG_ATTACHMENT)[1]["if_none_match"])
        self.assertEqual(server.bodies_served[str(LOG_ATTACHMENT)], 2)

    def test_no_cross_owner_reuse(self):
        with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
            self._fetch(owner="owner-a")
            other = self._fetch(owner="owner-b")
        self.assertIsNone(server.requests_for(LOG_ATTACHMENT)[1]["if_none_match"])
        self.assertEqual(server.bodies_served[str(LOG_ATTACHMENT)], 2)
        self.assertEqual(other["status"], "ready")

    def test_redirect_target_drops_conditional_validator(self):
        with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
            self._fetch()
            server.attachments[str(LOG_ATTACHMENT)]["redirect_target"] = True
            result = self._fetch()
        requests = server.requests_for(LOG_ATTACHMENT)[1:]
        # 条件头只会发向记录绑定的那个 URI；重定向目标改写了 URI，第二个
        # 请求因此不带 If-None-Match，按全量响应处理。
        self.assertEqual(requests[0]["if_none_match"], '"log-v1"')
        self.assertNotIn("redirected=1", requests[0]["path"])
        self.assertIsNone(requests[1]["if_none_match"])
        self.assertIn("redirected=1", requests[1]["path"])
        self.assertEqual(server.not_modified, 1)  # 只有未变化的 note.txt 得到 304
        store = self._store()
        self.assertEqual(_artifact(store, result["snapshot_id"], LOG_ATTACHMENT)["status"], "ready")

    # ------------------------------------------------- validator must be usable

    def test_weak_validator_never_enables_reuse(self):
        with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
            server.attachments[str(LOG_ATTACHMENT)]["etag"] = 'W/"log-v1"'
            self._fetch()
            self._fetch()
        self.assertIsNone(server.requests_for(LOG_ATTACHMENT)[1]["if_none_match"])
        self.assertEqual(server.bodies_served[str(LOG_ATTACHMENT)], 2)
        store = self._store()
        latest = store.latest_snapshot_for_issue(ISSUE_ID)
        artifact = _artifact(store, latest["snapshot_id"], LOG_ATTACHMENT)
        sidecar = (
            store.snapshot_dir(latest)
            / evidence_refresh.VALIDATOR_DIRNAME
            / f"{artifact['artifact_id']}.json"
        )
        self.assertFalse(sidecar.exists())

    def test_missing_validator_never_enables_reuse(self):
        with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
            server.attachments[str(LOG_ATTACHMENT)]["etag"] = ""
            self._fetch()
            self._fetch()
        self.assertIsNone(server.requests_for(LOG_ATTACHMENT)[1]["if_none_match"])
        self.assertEqual(server.bodies_served[str(LOG_ATTACHMENT)], 2)

    def test_304_without_matching_strong_validator_retries_once(self):
        for mode in ("absent", "other", "weak"):
            with self.subTest(mode=mode):
                owner = f"owner-{mode}"
                with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
                    server.not_modified_etag = mode
                    self._fetch(owner=owner)
                    result = self._fetch(owner=owner)
                requests = server.requests_for(LOG_ATTACHMENT)
                self.assertGreaterEqual(len(requests), 3)
                self.assertEqual(requests[1]["if_none_match"], '"log-v1"')
                self.assertIsNone(requests[2]["if_none_match"])
                self.assertEqual(server.bodies_served[str(LOG_ATTACHMENT)], 2)
                store = self._store(owner)
                artifact = _artifact(store, result["snapshot_id"], LOG_ATTACHMENT)
                self.assertEqual(artifact["status"], "ready")

    def test_malformed_sidecar_triggers_full_download(self):
        with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
            first = self._fetch()
            store = self._store()
            artifact = _artifact(store, first["snapshot_id"], LOG_ATTACHMENT)
            sidecar = (
                store.snapshot_dir(store.get_snapshot(first["snapshot_id"]))
                / evidence_refresh.VALIDATOR_DIRNAME
                / f"{artifact['artifact_id']}.json"
            )
            sidecar.write_bytes(b'{"url_fingerprint": ')

            second = self._fetch()
        self.assertIsNone(server.requests_for(LOG_ATTACHMENT)[1]["if_none_match"])
        self.assertEqual(server.bodies_served[str(LOG_ATTACHMENT)], 2)
        store = self._store()
        self.assertEqual(
            _artifact(store, second["snapshot_id"], LOG_ATTACHMENT)["status"], "ready",
        )

    # ------------------------------------------- retained bytes unusable/absent

    def test_retained_file_missing_after_304_retries_unconditionally(self):
        from features.redmine.evidence.fetch import EvidenceFetcher

        absent = str(Path(self.root) / "gone.bin")
        with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
            first = self._fetch()
            store = self._store()
            artifact = _artifact(store, first["snapshot_id"], LOG_ATTACHMENT)
            original_selector = EvidenceFetcher._retained_original

            def select_missing(self, **kwargs):
                retained = original_selector(self, **kwargs)
                if kwargs["attachment"]["id"] != LOG_ATTACHMENT or retained is None:
                    return retained
                # 条件请求发出后保留字节被回收：本地已无可核验副本。
                return {**retained, "path": Path(absent)}

            with patch.object(EvidenceFetcher, "_retained_original", select_missing):
                second = self._fetch()

        requests = server.requests_for(LOG_ATTACHMENT)
        self.assertEqual(requests[1]["if_none_match"], '"log-v1"')
        self.assertIsNone(requests[2]["if_none_match"])
        self.assertEqual(server.bodies_served[str(LOG_ATTACHMENT)], 2)
        refreshed = _artifact(store, second["snapshot_id"], LOG_ATTACHMENT)
        self.assertEqual(refreshed["status"], "ready")
        self.assertEqual(refreshed["sha256"], artifact["sha256"])

    def test_retained_file_deleted_before_refresh_downloads_body(self):
        with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
            first = self._fetch()
            store = self._store()
            artifact = _artifact(store, first["snapshot_id"], LOG_ATTACHMENT)
            store.resolve_internal(_stored_path(store, artifact["artifact_id"])).unlink()
            second = self._fetch()
        # 资格判断是元数据级的：条件请求照发，304 之后复制失败触发一次
        # 无条件重试，最终仍是完整下载。
        requests = server.requests_for(LOG_ATTACHMENT)
        self.assertEqual(requests[1]["if_none_match"], '"log-v1"')
        self.assertIsNone(requests[2]["if_none_match"])
        self.assertEqual(server.bodies_served[str(LOG_ATTACHMENT)], 2)
        store = self._store()
        self.assertEqual(_artifact(store, second["snapshot_id"], LOG_ATTACHMENT)["status"], "ready")

    def test_cancelled_reuse_copy_settles_worker_and_removes_part(self):
        """取消复用复制时等待工作线程收尾，且不发布、不遗留 .part。"""
        with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
            first = self._fetch()
            store = self._store()
            payload = server.attachments[str(LOG_ATTACHMENT)]["payload"]
            retained = {
                "path": store.resolve_internal(
                    _stored_path(store, _artifact(store, first["snapshot_id"], LOG_ATTACHMENT)["artifact_id"])
                ),
                "etag": '"log-v1"',
                "sha256": hashlib.sha256(payload).hexdigest(),
                "size_bytes": len(payload),
            }
            target = (
                store.snapshot_dir(store.get_snapshot(first["snapshot_id"]))
                / "attachments" / "art_cancel" / "logcat.log"
            )
            asyncio.run(_cancel_during_copy(retained, target))

        self.assertFalse(target.exists())
        self.assertEqual(list(target.parent.glob("*.part")), [])

    def test_corrupt_retained_file_downloads_body(self):
        with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
            first = self._fetch()
            store = self._store()
            artifact = _artifact(store, first["snapshot_id"], LOG_ATTACHMENT)
            source = store.resolve_internal(_stored_path(store, artifact["artifact_id"]))
            source.write_bytes(b"corrupted" * 64)
            second = self._fetch()
        # 摘要必须在复制时核验：损坏的保留字节不会发布成本次原件。
        requests = server.requests_for(LOG_ATTACHMENT)
        self.assertEqual(requests[1]["if_none_match"], '"log-v1"')
        self.assertIsNone(requests[2]["if_none_match"])
        self.assertEqual(server.bodies_served[str(LOG_ATTACHMENT)], 2)
        store = self._store()
        refreshed = _artifact(store, second["snapshot_id"], LOG_ATTACHMENT)
        self.assertEqual(refreshed["status"], "ready")
        self.assertEqual(
            refreshed["sha256"],
            hashlib.sha256(server.attachments[str(LOG_ATTACHMENT)]["payload"]).hexdigest(),
        )

    def test_retention_of_previous_snapshot_keeps_new_copy_readable(self):
        with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
            first = self._fetch()
            second = self._fetch()
            store = self._store()
            shutil.rmtree(store.snapshot_dir(store.get_snapshot(first["snapshot_id"])))
            with store._lock, store._connect() as conn:
                conn.execute(
                    "DELETE FROM redmine_evidence_artifacts WHERE snapshot_id = ?",
                    (first["snapshot_id"],),
                )
                conn.execute(
                    "DELETE FROM redmine_evidence_snapshots WHERE snapshot_id = ?",
                    (first["snapshot_id"],),
                )
            third = self._fetch()

        store = self._store()
        artifact = _artifact(store, second["snapshot_id"], LOG_ATTACHMENT)
        self.assertEqual(artifact["status"], "ready")
        copied = store.resolve_internal(_stored_path(store, artifact["artifact_id"]))
        self.assertTrue(copied.is_file())
        self.assertEqual(copied.read_bytes(), server.attachments[str(LOG_ATTACHMENT)]["payload"])
        self.assertEqual(_artifact(store, third["snapshot_id"], LOG_ATTACHMENT)["status"], "ready")

    # ------------------------------------------------- no fallback to old bytes

    def test_unsolicited_partial_content_is_rejected(self):
        for status in (206, 200):
            with self.subTest(status=status):
                owner = f"owner-partial-{status}"
                with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
                    server.attachments[str(LOG_ATTACHMENT)]["partial_status"] = status
                    result = self._fetch(owner=owner)
                store = self._store(owner)
                artifact = _artifact(store, result["snapshot_id"], LOG_ATTACHMENT)
                # 下载链路从不发送 Range：206/Content-Range 携带的是部分字节，
                # 绝不能登记成 ready 原件。
                self.assertEqual(artifact["status"], "failed")
                self.assertIn("不完整", artifact["error"])
                self.assertEqual(artifact["size_bytes"], 0)
                self.assertEqual(artifact["sha256"], "")
                self.assertEqual(_stored_path(store, artifact["artifact_id"]), "")
                self.assertEqual(result["status"], "partial")
                # 未变化的另一附件仍可用：拒绝只作用于这个应答。
                self.assertEqual(
                    _artifact(store, result["snapshot_id"], NOTE_ATTACHMENT)["status"], "ready",
                )
                self.assertEqual(
                    [item["if_none_match"] for item in server.requests_for(LOG_ATTACHMENT)],
                    [None],
                )

    def test_authorization_denial_never_falls_back_to_old_bytes(self):
        for status in (401, 403, 404, 500):
            with self.subTest(status=status):
                owner = f"owner-deny-{status}"
                with FakeIncrementalRedmine() as server, self._patched_config(server.base_url):
                    first = self._fetch(owner=owner)
                    server.attachments[str(LOG_ATTACHMENT)]["deny_status"] = status
                    second = self._fetch(owner=owner)
                store = self._store(owner)
                refreshed = _artifact(store, second["snapshot_id"], LOG_ATTACHMENT)
                self.assertEqual(refreshed["status"], "failed")
                self.assertEqual(_stored_path(store, refreshed["artifact_id"]), "")
                self.assertEqual(second["status"], "partial")
                # 旧快照的证据不被改写，也不被当作本次结果。
                original = _artifact(store, first["snapshot_id"], LOG_ATTACHMENT)
                self.assertEqual(original["status"], "ready")
                self.assertEqual(server.bodies_served.get(str(LOG_ATTACHMENT), 0), 1)


class UrlFingerprintTests(unittest.TestCase):
    def test_query_selects_a_different_representation(self):
        base = "https://redmine.example.test/attachments/download/42/a.log"
        self.assertEqual(
            evidence_refresh.url_fingerprint(base),
            evidence_refresh.url_fingerprint(base + "#fragment"),
        )
        self.assertNotEqual(
            evidence_refresh.url_fingerprint(base),
            evidence_refresh.url_fingerprint(base + "?v=2"),
        )

    def test_userinfo_and_default_port_do_not_change_fingerprint(self):
        self.assertEqual(
            evidence_refresh.url_fingerprint("https://redmine.example.test/attachments/download/42/a"),
            evidence_refresh.url_fingerprint(
                "https://user:secret@redmine.example.test:443/attachments/download/42/a"
            ),
        )

    def test_strong_entity_tag_detection(self):
        self.assertTrue(evidence_refresh.is_strong_entity_tag('"abc"'))
        self.assertFalse(evidence_refresh.is_strong_entity_tag('W/"abc"'))
        self.assertFalse(evidence_refresh.is_strong_entity_tag("abc"))
        self.assertFalse(evidence_refresh.is_strong_entity_tag(""))

    def test_not_modified_requires_echo_of_the_sent_validator(self):
        self.assertTrue(evidence_refresh.confirms_not_modified('"abc"', '"abc"'))
        self.assertFalse(evidence_refresh.confirms_not_modified('"abc"', ""))
        self.assertFalse(evidence_refresh.confirms_not_modified('"abc"', 'W/"abc"'))
        self.assertFalse(evidence_refresh.confirms_not_modified('"abc"', '"other"'))


if __name__ == "__main__":
    unittest.main()
