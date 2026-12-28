"""Redmine 回复端点输入校验、错误映射与 ReplyDrafter 回归。

锁定契约：issue_id 必须是数字（不得拼进 Redmine 路径）、远端失败
不映射 500、附件有大小上限、文件名不写入日志，以及成熟案例回复草拟契约。
"""

from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from starlette.datastructures import Headers, UploadFile

from features.redmine.cases.case_extractor import RedmineCaseExtractor
from features.redmine.cases.mature_cases import MatureCaseBuilder
from features.redmine.knowledge.repository import RedmineKnowledgeDB
from features.redmine.reply import api as reply_api
from features.redmine.reply.drafter import ReplyDrafter


class _FakeForm(dict):
    def getlist(self, key):
        return self.get(key, [])


class _FakeRequest:
    def __init__(self, content_type="application/json", payload=None, form=None):
        self.headers = {"content-type": content_type}
        self._payload = payload if payload is not None else {}
        self._form = form

    async def json(self):
        return self._payload

    async def form(self):
        return self._form


class _Upload(UploadFile):
    """绕开 starlette 的 anyio 线程池读取（与 unittest 事件循环共存）。"""

    async def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            return self.file.read()
        return self.file.read(size)


def _upload(content: bytes, filename: str) -> _Upload:
    return _Upload(
        io.BytesIO(content),
        filename=filename,
        headers=Headers({"content-type": "text/plain"}),
    )


def _manager(with_credentials=True):
    creds = {"username": "user", "password": "pass"} if with_credentials else {}

    def _load_creds():
        return creds

    def _load_key():
        return ""

    def _get_config():
        return {"base_url": "https://redmine.example.test"}

    return SimpleNamespace(
        load_redmine_credentials=_load_creds,
        load_redmine_api_key=_load_key,
        get_redmine_config=_get_config,
    )


def _ok_client():
    def _ctor(*args, **kwargs):
        async def _reply_issue(issue_id, notes, files=None):
            return {
                "issue_url": f"https://redmine.example.test/issues/{issue_id}",
                "attachments": len(files or []),
            }

        return SimpleNamespace(reply_issue=_reply_issue, close=_noop_close)

    return _ctor


async def _noop_close():
    return None


class RedmineReplyValidationTests(unittest.IsolatedAsyncioTestCase):
    async def _call(self, request):
        with patch.object(reply_api, "get_redmine_config_for_request", return_value=_manager()):
            return await reply_api.redmine_reply(request, _user=None)

    async def test_non_numeric_issue_id_is_rejected(self):
        for bad in ("../../admin/settings", "12abc", "-5", "0", ""):
            response = await self._call(
                _FakeRequest(payload={"issue_id": bad, "reply_text": "hello"})
            )
            self.assertEqual(response.status_code, 400, bad)

    async def test_remote_failure_maps_to_502_upstream_failure(self):
        def _failing_client(*args, **kwargs):
            async def _reply_issue(issue_id, notes, files=None):
                raise RuntimeError("connection reset by peer")

            return SimpleNamespace(reply_issue=_reply_issue, close=_noop_close)

        with patch.object(reply_api, "get_redmine_config_for_request", return_value=_manager()), \
                patch.object(reply_api, "RedmineClient", _failing_client):
            response = await reply_api.redmine_reply(
                _FakeRequest(payload={"issue_id": "12345", "reply_text": "hello"}), _user=None
            )
        self.assertEqual(response.status_code, 502)
        import json as json_module
        payload = json_module.loads(response.body)
        self.assertEqual(payload["code"], "UPSTREAM_FAILURE")
        self.assertFalse(payload["success"])

    async def test_oversize_attachment_is_rejected_before_upload(self):
        upload = _upload(b"abcdef", "huge.log")
        form = _FakeForm({"issue_id": "12345", "reply_text": "hello", "files": [upload]})
        with patch.object(reply_api, "get_redmine_config_for_request", return_value=_manager()), \
                patch.object(reply_api, "_MAX_REPLY_ATTACHMENT_BYTES", 4):
            response = await reply_api.redmine_reply(
                _FakeRequest("multipart/form-data", form=form), _user=None
            )
        self.assertEqual(response.status_code, 400)

    async def test_filename_never_reaches_logs_and_success_envelope_kept(self):
        upload = _upload(b"abcdef", "customer\r\ninjected-name.log")
        form = _FakeForm({"issue_id": "42", "reply_text": "hello", "files": [upload]})
        with patch.object(reply_api, "get_redmine_config_for_request", return_value=_manager()), \
                patch.object(reply_api, "RedmineClient", _ok_client()), \
                self.assertLogs("features.redmine.reply.api", level="INFO") as logs:
            response = await reply_api.redmine_reply(
                _FakeRequest("multipart/form-data", form=form), _user=None
            )
        output = "\n".join(logs.output)
        self.assertNotIn("customer\r\ninjected-name.log", output)
        self.assertNotIn("injected-name", output)
        self.assertEqual(response.status_code, 200)
        import json as json_module
        payload = json_module.loads(response.body)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["data"]["attachments"], 1)


def _seed(db, issue_id, subject, status="Confirmed"):
    fact = RedmineCaseExtractor.extract(
        {
            "issue_id": issue_id,
            "subject": subject,
            "description": "system signed with VBMeta test key",
            "status_name": status,
            "fixed_version": "RK3576_ANDROID16",
        }
    )
    db.upsert_case_fact(fact)


class ReplyDrafterTests(unittest.TestCase):
    def setUp(self):
        self.db = RedmineKnowledgeDB(Path(tempfile.mktemp(suffix=".sqlite3")))
        _seed(self.db, 633454, "[RK3576] BTS VBMeta test key")
        _seed(self.db, 635211, "RK3576 Android16 BTS VBMeta test key")
        case = MatureCaseBuilder(self.db).build_from_issues([633454, 635211])
        self.case_id = case["case_id"]

    def test_new_vbmeta_issue_matches_mature_case(self):
        drafter = ReplyDrafter(self.db)
        issue = {
            "issue_id": 637372,
            "subject": "RK3576 Android16 EDLA vbmeta signed with VBMeta test key",
            "description": "EDLA failed, vbmeta test key",
            "status_name": "New",
            "fixed_version": "ANDROID16",
        }
        result = drafter.draft_reply(issue)
        self.assertEqual(result["source"], "mature_case")
        self.assertEqual(result["mature_case_id"], self.case_id)
        self.assertIn("production", result["reply_draft"])
        # By default internal refs are hidden from the customer-facing body.
        self.assertIn("不对客户展示", result["reply_draft"])

    def test_no_mature_case_falls_back_to_similar(self):
        empty_db = RedmineKnowledgeDB(Path(tempfile.mktemp(suffix=".sqlite3")))
        _seed(empty_db, 633454, "RK3576 BTS VBMeta test key")
        drafter = ReplyDrafter(empty_db)
        issue = {
            "issue_id": 999,
            "subject": "RK3576 Android16 VBMeta test key again",
            "description": "vbmeta test key",
            "fixed_version": "ANDROID16",
        }
        result = drafter.draft_reply(issue)
        self.assertEqual(result["source"], "similar_issues")
        self.assertTrue(result["similar_issues"])

    def test_show_internal_refs_exposes_redmine_ids(self):
        drafter = ReplyDrafter(self.db, show_internal_refs=True)
        issue = {
            "issue_id": 637372,
            "subject": "RK3576 Android16 VBMeta test key",
            "description": "vbmeta test key",
            "fixed_version": "ANDROID16",
        }
        result = drafter.draft_reply(issue)
        self.assertIn("#633454", result["reply_draft"])

    def test_reply_does_not_depend_on_reference_outputs(self):
        # Seed a reference output; the reply must not use it.
        self.db.insert_reference_output(
            633454, "gms_assistant", {"markdown": "SECRET_REFERENCE_ANSWER_xyz"}
        )
        drafter = ReplyDrafter(self.db)
        issue = {
            "issue_id": 637372,
            "subject": "RK3576 Android16 VBMeta test key",
            "description": "vbmeta test key",
            "fixed_version": "ANDROID16",
        }
        result = drafter.draft_reply(issue)
        self.assertNotIn("SECRET_REFERENCE_ANSWER_xyz", result["reply_draft"])


if __name__ == "__main__":
    unittest.main()
