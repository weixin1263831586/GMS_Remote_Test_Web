"""update_doc 值类型校验回归(全局深度审核发现)。

存储层把 updates 直接绑定进 sqlite:任意 JSON 类型(list/dict)此前会
触发 sqlite3.InterfaceError 进入 500 异常路径。API 层现在必须以 422
拒绝错误类型(错误模型:500 只留给意外编程错误)。
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import app


def _client() -> TestClient:
    return TestClient(app)


class UpdateDocTypeValidationTests(unittest.TestCase):
    def setUp(self):
        self.client = _client()
        self.client.get("/api/auth/status")  # establish anon session if any

    def _create_doc(self) -> str:
        with patch("features.knowledge.api._user", return_value="u1"):
            resp = self.client.post(
                "/api/knowledge/docs",
                json={"title": "t", "content_md": "body"},
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["data"]["doc_id"]

    def _update(self, doc_id: str, payload: dict):
        with patch("features.knowledge.api._user", return_value="u1"):
            return self.client.put(f"/api/knowledge/docs/{doc_id}", json=payload)

    def test_non_string_content_md_rejected_with_422(self):
        doc_id = self._create_doc()
        resp = self._update(doc_id, {"content_md": {"a": 1}})
        self.assertEqual(resp.status_code, 422, resp.text)
        self.assertFalse(resp.json().get("success", True))

    def test_non_list_links_rejected_with_422(self):
        doc_id = self._create_doc()
        resp = self._update(doc_id, {"links": 5})
        self.assertEqual(resp.status_code, 422, resp.text)

    def test_non_dict_link_element_rejected_with_422(self):
        doc_id = self._create_doc()
        for bad_element in (5, "redmine_issue:123", None):
            resp = self._update(doc_id, {"links": [bad_element]})
            self.assertEqual(resp.status_code, 422, resp.text)
            self.assertIn("对象", resp.json()["error"])

    def test_create_doc_non_dict_link_element_rejected(self):
        with patch("features.knowledge.api._user", return_value="u1"):
            resp = self.client.post(
                "/api/knowledge/docs",
                json={"title": "t", "content_md": "b", "links": [7]},
            )
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertFalse(resp.json().get("success", True))

    def test_non_string_tags_rejected_with_422(self):
        doc_id = self._create_doc()
        resp = self._update(doc_id, {"tags": {"a": 1}})
        self.assertEqual(resp.status_code, 422, resp.text)

    def test_valid_string_update_still_succeeds(self):
        doc_id = self._create_doc()
        resp = self._update(doc_id, {"content_md": "updated body"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["success"])


class MalformedJsonBodyTests(unittest.TestCase):
    def setUp(self):
        self.client = _client()
        self.client.get("/api/auth/status")  # establish anon session if any

    def _post_raw(self, path: str, body: bytes, content_type: str):
        with patch("features.knowledge.api._user", return_value="u1"):
            return self.client.post(
                path, content=body, headers={"Content-Type": content_type}
            )

    def test_create_space_malformed_json_returns_422(self):
        resp = self._post_raw("/api/knowledge/spaces", b"{not json", "application/json")
        self.assertEqual(resp.status_code, 422, resp.text)
        self.assertFalse(resp.json().get("success", True))

    def test_create_doc_malformed_json_returns_422(self):
        resp = self._post_raw("/api/knowledge/docs", b"[1,2,3", "application/json")
        self.assertEqual(resp.status_code, 422, resp.text)

    def test_create_folder_array_body_returns_422(self):
        # 合法 JSON 但不是对象：同样必须 422，不能 AttributeError → 500。
        resp = self._post_raw("/api/knowledge/folders", b"[1,2]", "application/json")
        self.assertEqual(resp.status_code, 422, resp.text)

    def test_move_node_non_integer_sort_order_returns_422(self):
        with patch("features.knowledge.api._user", return_value="u1"):
            resp = self.client.post(
                "/api/knowledge/nodes/whatever/move", json={"sort_order": "abc"}
            )
        self.assertEqual(resp.status_code, 422, resp.text)

    def test_ask_non_integer_limit_returns_422(self):
        with patch("features.knowledge.api._user", return_value="u1"):
            resp = self.client.post(
                "/api/knowledge/ask", json={"question": "q", "limit": "x"}
            )
        self.assertEqual(resp.status_code, 422, resp.text)

    def test_ask_malformed_json_returns_422(self):
        resp = self._post_raw("/api/knowledge/ask", b"{{", "application/json")
        self.assertEqual(resp.status_code, 422, resp.text)


if __name__ == "__main__":
    unittest.main()
