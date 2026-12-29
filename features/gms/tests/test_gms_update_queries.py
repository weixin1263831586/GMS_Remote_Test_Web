"""GMS update query contracts, LIKE escape, artifact metadata, and DB schema init tests."""

from __future__ import annotations

import sqlite3
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

from features.gms import init_gms_update_db, mainline_queries, queries, repository
from features.gms import mainline_queries as api
from features.gms.mainline_records import escape_like, init_db
from features.gms.queries import (
    _artifact_api_level,
    _artifact_release_number,
    _artifact_section_url,
)
from foundation.storage import database as storage_database


async def test_security_patch_keyword_does_not_correlate_every_cve(tmp_path, monkeypatch):
    database = tmp_path / "mainline.sqlite3"
    with sqlite3.connect(database) as conn:
        init_gms_update_db(conn)
        conn.execute(
            "INSERT INTO mainline_known_issues (source_url,source_title,release_year,release_label,"
            "product_section,issue_type,android_versions,category,test_module,test_case,exemption_id,"
            "issue_text,first_seen_at,last_seen_at) VALUES ('https://example.com/exemption','Notes',2026,"
            "'October','Android','CTS','17','test','CtsBluetoothTestCases','pkg.Test#testFoo',"
            "'568181732','Unrelated exemption','2026-11-14','2026-11-14')"
        )
        conn.execute(
            "INSERT INTO mainline_security_patches (source_url,source_title,release_year,release_label,"
            "product_section,cve_id,mainline_module,version_note,first_seen_at,last_seen_at) "
            "VALUES ('https://example.com/patch','Notes',2026,'October','Android',"
            "'CVE-2026-58835','Bluetooth','Fix ag/40830952','2026-11-14','2026-11-14')"
        )
    monkeypatch.setattr(api, "DB_PATH", database)
    assert (await api.list_mainline_security_patches(q="568181732", release_year=None, mainline_module="", limit=100, offset=0))["total"] == 0
    assert (await api.list_mainline_security_patches(q="CVE-2026-58835", release_year=None, mainline_module="", limit=100, offset=0))["total"] == 1
    assert (await api.list_mainline_security_patches(
        q="", release_year=2026, mainline_module="bluetooth", limit=100, offset=0
    ))["total"] == 1
    assert (await api.list_mainline_security_patches(
        q="", release_year=2025, mainline_module="Bluetooth", limit=100, offset=0
    ))["total"] == 0
    assert (await api.list_mainline_security_patches(
        q="", release_year=2026, mainline_module="NFC", limit=100, offset=0
    ))["total"] == 0

async def test_update_change_keyword_escapes_literal_wildcards(tmp_path, monkeypatch):
    database = tmp_path / "updates.sqlite3"
    with sqlite3.connect(database) as conn:
        init_gms_update_db(conn)
        for key in ("Cts%_literal", "CtsXXliteral"):
            conn.execute(
                "INSERT INTO gms_update_change_events "
                "(run_id,source_key,entity_type,entity_key,change_type,before_json,after_json,detected_at) "
                "VALUES (1,'cts_downloads','artifact',?,'new','null','null','2026-11-25')",
                (key,),
            )
    monkeypatch.setattr(queries, "DB_PATH", database)
    result = await queries.list_gms_update_changes(
        run_id=None, source_key="", entity_type="", change_type="",
        q="%_", limit=100, offset=0,
    )
    assert result["meta"]["total"] == 1
    assert result["data"]["items"][0]["entity_key"] == "Cts%_literal"


@pytest.mark.parametrize("fail", [False, True])
async def test_summary_closes_database_on_success_and_failure(tmp_path, monkeypatch, fail):
    database = tmp_path / "updates.sqlite3"
    conn = queries.connect(database)
    if fail:
        conn.execute("DROP TABLE gms_update_scan_runs")
        conn.commit()
    monkeypatch.setattr(queries, "_get_db", lambda: conn)
    if fail:
        with pytest.raises(sqlite3.OperationalError):
            await queries.gms_update_summary()
    else:
        assert (await queries.gms_update_summary())["success"]
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        conn.execute("SELECT 1")


async def test_mainline_summary_closes_database(tmp_path, monkeypatch):
    conn = api.connect(tmp_path / "mainline.sqlite3")
    monkeypatch.setattr(api, "_connect_db", lambda: conn)
    await api.mainline_known_issues_summary()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        conn.execute("SELECT 1")


@pytest.mark.parametrize("version,api_level", [
    ("Android 13", "33"), ("Android 14", "34"), ("Android 15", "35"),
    ("Android 16", "36"), ("Android 17", "37"), ("Android 14.1", "34"),
])
def test_suite_release_is_not_fractional_platform_api_level(version, api_level):
    item = {"release_name": version, "source_key": "cts_downloads"}
    release = _artifact_release_number(item)
    assert _artifact_api_level(item, release) == api_level
    assert _artifact_section_url(item, release).endswith("#android-" + str(int(api_level) - 20))


def test_gts_api_range_uses_android_major_versions():
    assert _artifact_api_level({
        "suite_type": "GTS", "target_platform": "Android 13 - 17",
    }) == "33-37"


class GmsUpdateInitOnceTests(unittest.TestCase):
    def test_both_query_domains_share_one_schema_initialization(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'gms_update.sqlite3'
            real_init = repository.init_db
            calls = []
            errors = []

            def counting_init(conn):
                calls.append(1)
                real_init(conn)

            def read(module):
                try:
                    conn = module._connect_db()
                    try:
                        conn.execute('SELECT 1').fetchall()
                    finally:
                        conn.close()
                except Exception as exc:
                    errors.append(exc)

            with patch.object(repository, 'init_db', side_effect=counting_init), \
                 patch.object(queries, 'DB_PATH', path), \
                 patch.object(mainline_queries, 'DB_PATH', path):
                try:
                    threads = [threading.Thread(target=read, args=(module,))
                               for module in (queries, mainline_queries) for _ in range(4)]
                    for thread in threads:
                        thread.start()
                    for thread in threads:
                        thread.join()
                    self.assertFalse(errors)
                    self.assertEqual(len(calls), 1)
                finally:
                    storage_database.invalidate_schema(path)

    def test_failed_migration_rolls_back_all_domain_schema_changes(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'gms_update.sqlite3'
            with (patch.object(repository, 'init_mainline', side_effect=RuntimeError('migration failed')),
                  self.assertRaisesRegex(RuntimeError, 'migration failed')):
                repository.connect(path)
            conn = sqlite3.connect(path)
            try:
                self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 0)
                self.assertIsNone(conn.execute(
                    "SELECT name FROM sqlite_master WHERE name='gms_update_scan_runs'"
                ).fetchone())
            finally:
                conn.close()
            conn = repository.connect(path)
            try:
                self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0],
                                 repository.SCHEMA_VERSION)
            finally:
                conn.close()
                storage_database.invalidate_schema(path)


class LikeEscapeClauseTests(unittest.TestCase):
    def _rows(self, conn: sqlite3.Connection, q: str) -> list[str]:
        like = f"%{escape_like(q)}%"
        rows = conn.execute(
            "SELECT test_module FROM mainline_known_issues "
            "WHERE test_module LIKE ? ESCAPE '\\'",
            (like,),
        ).fetchall()
        return [row[0] for row in rows]

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        init_db(self.conn)
        for module in ("Cts%Wildcard_Module", "CtsXWildcardXModule"):
            self.conn.execute(
                """
                INSERT INTO mainline_known_issues (
                    source_url, source_title, release_year, release_label,
                    product_section, issue_type, android_versions, category,
                    test_module, test_case, exemption_id, issue_text,
                    first_seen_at, last_seen_at
                ) VALUES (
                    'https://example.com/x', 't', 2026, 'Android 16 QPR1',
                    'Android', 'CTS', '16', 'stress',
                    ?, 'pkg.Cls#method', 'b/123', 'text',
                    '2026-01-01', '2026-01-01'
                )
                """,
                (module,),
            )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_literal_percent_is_matched_literally(self):
        self.assertEqual(self._rows(self.conn, "Cts%Wildcard"), ["Cts%Wildcard_Module"])

    def test_literal_underscore_is_matched_literally(self):
        self.assertEqual(self._rows(self.conn, "Wildcard_Module"), ["Cts%Wildcard_Module"])

    def test_plain_substring_still_matches(self):
        result = self._rows(self.conn, "Wildcard")
        self.assertEqual(len(result), 2)


class ListEndpointSqlUsesEscape(unittest.TestCase):
    """list 端点生成的 SQL 必须携带 ESCAPE 子句(源码级回归)。"""

    def test_api_source_contains_escape_clause(self):
        source = (
            Path(__file__).resolve().parents[3]
            / "features/gms/mainline_queries.py"
        ).read_text(encoding="utf-8")
        self.assertIn("ESCAPE", source)
        # 10 列 LIKE 全部都要有 ESCAPE;粗算配对数不少于 LIKE 数。
        self.assertLessEqual(source.count("LIKE ?"), source.count("ESCAPE"))
