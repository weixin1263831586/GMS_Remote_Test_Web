"""Redmine attachment security, text integrity, certification rules, and OCR environment tests."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

from features.redmine.analysis.attachments import AttachmentAnalysis
from features.redmine.cert_rules import detect_certification_errors
from features.redmine.client import RedmineClient
from foundation.documents import tesseract_finder as finder


class _UploadResponse:
    status = 201

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def json(self):
        return {"upload": {"token": "redmine-secret-upload-token-value"}}


class _UploadSession:
    def post(self, *args, **kwargs):
        return _UploadResponse()


class _AttachmentClient(RedmineClient):
    base_url = "https://redmine.example.test"
    username = "operator"
    password = "credential"

    def __init__(self):
        pass

    def _get_session(self):
        return _UploadSession()


class RedmineAttachmentSecurityTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_log_never_contains_upload_token_or_filename(self):
        filename = "customer-confidential-report.zip"
        token = "redmine-secret-upload-token-value"

        with self.assertLogs("features.redmine.client", level="INFO") as logs:
            returned = await _AttachmentClient().upload_file(b"report", filename)

        output = "\n".join(logs.output)
        self.assertEqual(returned, token)
        self.assertNotIn(token, output)
        self.assertNotIn(token[:16], output)
        self.assertNotIn(filename, output)


class _DownloadResponse:
    def __init__(self, status=200, location="", chunks=(), body=""):
        self.status = status
        self.headers = {"Location": location} if location else {}
        self._chunks = list(chunks)
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def text(self, errors="ignore"):
        return self._body

    class _Stream:
        def __init__(self, chunks):
            self._chunks = chunks

        async def iter_chunked(self, _size):
            for chunk in self._chunks:
                yield chunk

    @property
    def content(self):
        return self._Stream(self._chunks)


class _DownloadSession:
    """按 URL 顺序返回预设响应；记录每次请求的 URL 与参数。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[tuple[str, dict]] = []

    def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        return self.responses.pop(0)


class _DownloadClient(RedmineClient):
    base_url = "https://redmine.example.test"
    username = "operator"
    password = "credential"

    def __init__(self, responses):
        self._session = _DownloadSession(responses)

    def _get_session(self):
        return self._session


class DownloadAttachmentGuardTests(unittest.IsolatedAsyncioTestCase):
    async def _download(self, responses, content_url=""):
        with tempfile.TemporaryDirectory() as tmp:
            client = _DownloadClient(responses)
            destination = Path(tmp) / "attachment.bin"
            total = await client.download_attachment("42", str(destination), content_url=content_url)
            return client, total, destination.read_bytes() if destination.exists() else None

    async def test_rejects_cross_origin_content_url(self):
        with self.assertRaises(RuntimeError) as ctx:
            await self._download([], content_url="https://evil.example.test/attachments/download/42")
        self.assertIn("escapes configured origin", str(ctx.exception))

    async def test_rejects_non_attachment_path(self):
        with self.assertRaises(RuntimeError) as ctx:
            await self._download(
                [], content_url="https://redmine.example.test/admin/settings?attachments=download"
            )
        self.assertIn("not an attachment download", str(ctx.exception))

    async def test_rejects_non_http_scheme(self):
        with self.assertRaises(RuntimeError) as ctx:
            await self._download([], content_url="file:///etc/passwd")
        self.assertIn("protocol not allowed", str(ctx.exception))

    async def test_follows_at_most_three_same_origin_redirects(self):
        redirect = _DownloadResponse(
            status=302, location="https://redmine.example.test/attachments/download/43"
        )
        with self.assertRaises(RuntimeError) as ctx:
            await self._download([redirect] * 5)
        self.assertIn("redirect limit exceeded", str(ctx.exception))

    async def test_redirect_to_other_origin_is_rejected(self):
        redirect = _DownloadResponse(status=302, location="https://evil.example.test/attachments/download/42")
        with self.assertRaises(RuntimeError) as ctx:
            await self._download([redirect])
        self.assertIn("escapes configured origin", str(ctx.exception))

    async def test_stream_retains_complete_download(self):
        ok = _DownloadResponse(status=200, chunks=[b"a" * 16, b"b" * 16])
        _client, total, content = await self._download([ok])
        self.assertEqual(total, 32)
        self.assertEqual(content, b"a" * 16 + b"b" * 16)

    async def test_happy_path_follows_one_redirect_and_writes_file(self):
        redirect = _DownloadResponse(
            status=302, location="/attachments/download/42/report.zip"
        )
        ok = _DownloadResponse(status=200, chunks=[b"AB", b"CD"])
        client, total, content = await self._download([redirect, ok])
        self.assertEqual(total, 4)
        self.assertEqual(content, b"ABCD")
        requested = [url for url, _kwargs in client._session.requests]
        self.assertEqual(
            requested,
            [
                "https://redmine.example.test/attachments/download/42/",
                "https://redmine.example.test/attachments/download/42/report.zip",
            ],
        )
        for _url, kwargs in client._session.requests:
            self.assertFalse(kwargs.get("allow_redirects", True))


# ==== Attachment Text Integrity Tests ====


def test_invalid_utf8_is_not_silently_deleted(tmp_path):
    path = tmp_path / "customer.log"
    path.write_bytes(b"CTS FAILURE\nactual: false\ninvalid:\xff")
    result = AttachmentAnalysis._analyze_text_attachment(str(path))
    assert result["parsed"] is True
    assert result["details"]["encoding_warning"] is True
    assert result["details"]["utf8_replacement_count"] == 1
    assert "\ufffd" in result["text_excerpt"]


def test_unreadable_file_is_not_reported_as_success(tmp_path):
    result = AttachmentAnalysis._analyze_text_attachment(str(tmp_path / "missing.log"))
    assert result["parsed"] is False
    assert result["details"]["read_error_kind"] == "FileNotFoundError"
    assert result["text_excerpt"] == ""


def test_large_log_scans_late_failures_without_read_text(tmp_path, monkeypatch):
    path = tmp_path / "large.log"
    # The decisive stack trace may arrive after hundreds of thousands of lines.
    path.write_bytes(
        b"INFO: normal event\n" * 80000
        + b"Caused by: java.lang.IllegalStateException\n"
    )

    def reject_whole_file_read(*_args, **_kwargs):
        raise AssertionError("log parser must stream rather than read all text")

    monkeypatch.setattr(Path, "read_text", reject_whole_file_read)
    result = AttachmentAnalysis._analyze_text_attachment(str(path))
    assert result["parsed"] is True
    assert result["summary"]["interesting_lines"] == 1
    assert result["summary"]["error_blocks"] == 1
    assert "IllegalStateException" in result["failures"][0]["reason"]
    assert result["text_excerpt"].startswith("INFO: normal event")
    assert len(result["text_excerpt"]) < 3100


def test_large_contiguous_error_block_does_not_fill_report(tmp_path):
    path = tmp_path / "repeated-errors.log"
    path.write_text(
        "Caused by: java.lang.IllegalStateException\n" * 20000,
        encoding="utf-8",
    )
    result = AttachmentAnalysis._analyze_text_attachment(str(path))
    assert result["summary"]["interesting_lines"] == 30
    assert result["summary"]["error_blocks"] == 1
    assert len(result["failures"][0]["reason"]) < 1300


# ==== Certification Error Rule Tests ====


class CertRulesTests(unittest.TestCase):
    def test_vbmeta_test_key_detected(self):
        text = "The partition 'system' is signed with a publicly known VBMeta test key '22de39...'"
        r = detect_certification_errors(text)
        self.assertIn("VBMeta test key", r["errors"])
        self.assertIn("system", r["partitions"])
        self.assertEqual(r["certification_type"], "")
        self.assertTrue(r["failures"])
        self.assertEqual(r["failures"][0]["module"], "AVB/VBMeta")

    def test_bts_certification_type(self):
        text = "BTS scan: vbmeta signed with VBMeta test key"
        r = detect_certification_errors(text)
        self.assertEqual(r["certification_type"], "BTS")
        self.assertIn("vbmeta", r["partitions"])

    def test_apex_signature(self):
        text = "APEX 包签名 hash mismatch on system"
        r = detect_certification_errors(text)
        self.assertIn("APEX signature", r["errors"])

    def test_multiple_partitions(self):
        text = "boot, system, vendor and vbmeta all flagged"
        r = detect_certification_errors(text)
        for p in ("boot", "system", "vendor", "vbmeta"):
            self.assertIn(p, r["partitions"])

    def test_empty_and_no_match_safe(self):
        self.assertEqual(
            detect_certification_errors(""),
            {"errors": [], "partitions": [], "certification_type": "", "failures": []},
        )
        r = detect_certification_errors("普通文本无报错")
        self.assertEqual(r["errors"], [])
        self.assertEqual(r["failures"], [])

    def test_failure_reason_carries_context(self):
        text = "前导文字 The partition 'system' is signed with a publicly known VBMeta test key 后续说明"
        r = detect_certification_errors(text)
        reason = r["failures"][0]["reason"]
        self.assertIn("VBMeta test key", reason)


# ==== Tesseract OCR Environment Finder Tests ====


@pytest.fixture
def bundled_env(tmp_path, monkeypatch):
    root = tmp_path / "tesseract"
    monkeypatch.setattr(finder, "_tesseract_dir", lambda: root)
    monkeypatch.setattr(finder, "bundled_tesseract_cmd", lambda: str(root / "tesseract"))
    monkeypatch.setattr(finder, "_configured", None)
    monkeypatch.setenv("LD_LIBRARY_PATH", str(root))
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.delenv("TESSDATA_PREFIX", raising=False)
    return root


def test_library_path_alone_is_not_a_complete_ocr_environment(bundled_env):
    assert finder.configure_bundled_tesseract()
    assert os.environ["TESSDATA_PREFIX"] == str(bundled_env / "tessdata")
    assert os.environ["PATH"].split(os.pathsep)[0] == str(bundled_env)


@pytest.mark.parametrize("key", ["LD_LIBRARY_PATH", "PATH", "TESSDATA_PREFIX"])
def test_independently_removed_values_are_restored_after_configuration(bundled_env, monkeypatch, key):
    assert finder.configure_bundled_tesseract()
    monkeypatch.delenv(key)
    assert finder.configure_bundled_tesseract()
    expected = str(bundled_env / "tessdata") if key == "TESSDATA_PREFIX" else str(bundled_env)
    assert os.environ[key].split(os.pathsep)[0] == expected


def test_wrong_tessdata_directory_is_corrected_and_paths_remain_idempotent(bundled_env, monkeypatch):
    monkeypatch.setenv("LD_LIBRARY_PATH", "/other/lib" + os.pathsep + str(bundled_env))
    monkeypatch.setenv("TESSDATA_PREFIX", "/wrong/tessdata")
    for _ in range(3):
        assert finder.configure_bundled_tesseract()
    assert os.environ["TESSDATA_PREFIX"] == str(bundled_env / "tessdata")
    for key in ("LD_LIBRARY_PATH", "PATH"):
        assert os.environ[key].split(os.pathsep).count(str(bundled_env)) == 1
    assert "/other/lib" in os.environ["LD_LIBRARY_PATH"]
    assert "/usr/bin" in os.environ["PATH"]


def test_real_bundled_engine_can_load_languages_after_partial_environment_repair(monkeypatch):
    finder.usable_tesseract_cmd.cache_clear()
    command = finder.usable_tesseract_cmd()
    if command is None:
        pytest.skip("No usable Tesseract engine installed")
    root = finder._tesseract_dir()
    monkeypatch.setattr(finder, "_configured", None)
    with patch.dict(os.environ, {"LD_LIBRARY_PATH": str(root), "PATH": "/usr/bin"}, clear=True):
        assert finder.configure_usable_tesseract() == command
        result = subprocess.run([command, "--list-langs"], capture_output=True, text=True, timeout=5)
    finder.usable_tesseract_cmd.cache_clear()
    assert result.returncode == 0, result.stderr
    languages = result.stdout.splitlines()
    assert "eng" in languages and "chi_sim" in languages


def test_falls_back_to_system_when_bundled_runtime_cannot_load(monkeypatch):
    finder.usable_tesseract_cmd.cache_clear()
    monkeypatch.setattr(finder, "bundled_tesseract_cmd", lambda: "/missing/legacy-engine")
    monkeypatch.setattr(finder, "bundled_tesseract_env", lambda: dict(os.environ))
    monkeypatch.setattr(finder.shutil, "which", lambda name: "/usr/bin/tesseract")
    assert finder.usable_tesseract_cmd() == "/usr/bin/tesseract"
    finder.usable_tesseract_cmd.cache_clear()


def test_system_fallback_does_not_inherit_bundled_library_paths(monkeypatch):
    finder.usable_tesseract_cmd.cache_clear()
    root = finder._tesseract_dir()
    monkeypatch.setattr(finder, "usable_tesseract_cmd", lambda: "/usr/bin/tesseract")
    monkeypatch.setenv("LD_LIBRARY_PATH", str(root) + ":/usr/lib")
    monkeypatch.setenv("TESSDATA_PREFIX", str(root / "tessdata"))
    assert finder.configure_usable_tesseract() == "/usr/bin/tesseract"
    assert os.environ["LD_LIBRARY_PATH"] == "/usr/lib"
    assert "TESSDATA_PREFIX" not in os.environ


if __name__ == "__main__":
    unittest.main()
