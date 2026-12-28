"""Dashboard cache lifecycle, email permission, and workload lazy JSON decode tests."""

from __future__ import annotations

import asyncio
import json
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from features.redmine import client as client_module
from features.redmine.api import (
    _TTL_CACHE_MAX_ENTRIES,
    _load_stats,
    send_department_reminder_email,
    update_email_config,
)
from features.redmine.dashboard import MAX_CACHE_TTL_SECONDS
from features.redmine.repository import RedmineAgentDB
from foundation.storage.cache import TTLCache


@pytest.fixture(autouse=True)
def clear_assignee_caches():
    client_module._ASSIGNEE_COUNT_CACHE.clear()
    client_module.clear_historical_trend_cache()
    yield
    client_module._ASSIGNEE_COUNT_CACHE.clear()
    client_module.clear_historical_trend_cache()


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("foundation.storage.cache.time.monotonic", lambda: now[0])
    return now


def test_each_owner_retains_its_own_ttl_and_returned_values_are_isolated(clock):
    cache = TTLCache(MAX_CACHE_TTL_SECONDS, max_entries=_TTL_CACHE_MAX_ENTRIES)

    async def load():
        return {"success": True, "data": {"rows": [{"count": 1}]}}

    async def scenario():
        result = await _load_stats(cache, "long", 3600, False, load)
        result["data"]["rows"][0]["count"] = 99
        clock[0] = 1002
        await _load_stats(cache, "short", 1, False, load)
        clock[0] = 1003
        assert "short" not in cache
        hit = await _load_stats(cache, "long", 3600, False, load)
        assert hit["data"] == {"rows": [{"count": 1}], "cache_hit": True}
        assert cache.get("long", max_age_seconds=1) is None
        assert "cache_hit" not in (await _load_stats(cache, "long", 3600, True, load))["data"]

    asyncio.run(scenario())


def fake_client(owner="review"):
    client = object.__new__(client_module.RedmineClient)
    client._cache_owner_key = owner
    return client


def test_daily_cutoff_rollover_keeps_boundary_issue(monkeypatch):
    current = datetime(2026, 10, 16, 12).astimezone()
    monkeypatch.setattr(client_module, "local_clock", lambda zone=None: current)
    client = fake_client()
    boundary = current - timedelta(days=180)
    client.fetch_issues_by_assignee = AsyncMock(return_value=[SimpleNamespace(closed_on=boundary)])

    async def scenario():
        nonlocal current
        before = await client.resolved_trends_by_assignee(123)
        current += timedelta(days=1)
        # The recent TTL expires while the seven-day history remains live.
        client_module._ASSIGNEE_TREND_CACHE.clear()
        after = await client.resolved_trends_by_assignee(123)
        assert before["resolved_daily"] == after["resolved_daily"] == [
            {"date": boundary.date().isoformat(), "count": 1},
        ]

    asyncio.run(scenario())


@pytest.mark.parametrize("closed_on", ["2026-04-18T17:30:00Z", "invalid"])
def test_trend_buckets_local_day_once_and_falls_back_to_updated_on(monkeypatch, closed_on):
    client = fake_client()
    client.fetch_issues_by_assignee = AsyncMock(
        return_value=[
            SimpleNamespace(closed_on=closed_on, updated_on="2026-04-18T17:30:00Z"),
        ]
    )
    try:
        with monkeypatch.context() as settings:
            settings.setenv("TZ", "Asia/Shanghai")
            time.tzset()
            trends = asyncio.run(client.resolved_trends_by_assignee(123))
    finally:
        time.tzset()
    assert trends["resolved_daily"] == [{"date": "2026-04-19", "count": 1}]


def test_trend_limit_freshness_and_owner_are_separate_cache_keys():
    first = fake_client("first")
    second = fake_client("second")

    async def fetch(**kwargs):
        return [SimpleNamespace(closed_on=datetime.now() - timedelta(days=20))] * kwargs["limit"]

    first.fetch_issues_by_assignee = AsyncMock(side_effect=fetch)
    second.fetch_issues_by_assignee = AsyncMock(return_value=[])

    async def scenario():
        small = await first.resolved_trends_by_assignee(1, limit=1)
        large = await first.resolved_trends_by_assignee(1, limit=2)
        assert small["resolved_daily"][0]["count"] == 1
        assert large["resolved_daily"][0]["count"] == 2
        changed = await first.resolved_trends_by_assignee(1, freshness_days=1, limit=2)
        assert changed["resolved_daily"][0]["count"] == 2
        assert first.fetch_issues_by_assignee.await_count == 6
        assert (await second.resolved_trends_by_assignee(1, limit=1))["resolved_daily"] == []
        large["resolved_daily"][0]["count"] = 999
        repeated = await first.resolved_trends_by_assignee(1, limit=2)
        assert repeated["resolved_daily"][0]["count"] == 2

    asyncio.run(scenario())


def test_concurrent_trend_loads_coalesce_and_failed_segments_are_not_cached():
    client = fake_client()
    client.fetch_issues_by_assignee = AsyncMock(side_effect=RuntimeError("upstream unavailable"))

    async def scenario():
        assert (await client.resolved_trends_by_assignee(1))["resolved_daily"] == []
        assert (await client.resolved_trends_by_assignee(1))["resolved_daily"] == []
        assert client.fetch_issues_by_assignee.await_count == 4
        client.fetch_issues_by_assignee = AsyncMock(
            return_value=[SimpleNamespace(closed_on=datetime.now())]
        )
        results = await asyncio.gather(*(client.resolved_trends_by_assignee(1) for _ in range(8)))
        assert all(result["resolved_daily"][0]["count"] == 1 for result in results)
        assert client.fetch_issues_by_assignee.await_count == 2

    asyncio.run(scenario())


def test_concurrent_counts_share_the_upstream_queries_and_isolate_results():
    class Result(list):
        total_count = 3

    client = fake_client()
    client._redmine = SimpleNamespace(issue=SimpleNamespace(filter=Mock(return_value=Result())))

    async def scenario():
        results = await asyncio.gather(*(client.count_issues_by_assignee(1) for _ in range(8)))
        assert client._redmine.issue.filter.call_count == 2
        results[0]["total_owned"] = 999
        assert (await client.count_issues_by_assignee(1))["total_owned"] == 3

    asyncio.run(scenario())


def test_same_assignee_count_is_cached_per_owner():
    class Result(list):
        total_count = 3

    first = fake_client("owner-a")
    second = fake_client("owner-b")
    first._redmine = SimpleNamespace(issue=SimpleNamespace(filter=Mock(return_value=Result())))
    second._redmine = SimpleNamespace(issue=SimpleNamespace(filter=Mock(return_value=Result())))

    async def scenario():
        assert (await first.count_issues_by_assignee(7))["total_owned"] == 3
        # 不同 owner（不同 Redmine 端点/凭据）同 assignee_id 不得复用缓存。
        assert second._redmine.issue.filter.call_count == 0
        assert (await second.count_issues_by_assignee(7))["total_owned"] == 3
        assert second._redmine.issue.filter.call_count == 2
        assert first._redmine.issue.filter.call_count == 2

    asyncio.run(scenario())


# ==== Email Permission Tests ====


def test_reminder_email_requires_email_send_permission():
    principal = SimpleNamespace(has_permission=lambda _permission: False)
    with patch(
        "features.redmine.api.require_authenticated_user", return_value=principal
    ):
        response = asyncio.run(send_department_reminder_email(SimpleNamespace()))

    assert response.status_code == 403
    assert "email.send" in response.body.decode("utf-8")


def test_reminder_email_passes_channel_owner_and_ref():
    from features.email import api as email_api

    email_api._rate_events.clear()
    principal = SimpleNamespace(
        username="hcq",
        resource_owner_id="owner-1",
        has_permission=lambda _permission: True,
    )

    class _FakeRequest:
        async def json(self):
            return {"user_id": "42", "issue_ids": ["1001", "1002"]}

    fake_mgr = object()
    with patch(
        "features.redmine.api.require_authenticated_user", return_value=principal
    ), patch(
        "features.redmine.api._load_user_map_for_request",
        return_value=[{"id": "42", "name": "Alice", "email": "alice@example.com"}],
    ), patch(
        "features.redmine.api._effective_stale_days", return_value=3
    ), patch(
        "features.redmine.api._get_redmine_base_url", return_value="https://redmine.example.com"
    ), patch(
        "features.redmine.api.get_redmine_config_for_request", return_value=fake_mgr
    ), patch(
        "features.redmine.api.send_email",
        return_value={"sent": True, "mode": "smtp", "error": None},
    ) as send_mock:
        result = asyncio.run(send_department_reminder_email(_FakeRequest()))

    assert result["success"] is True
    send_mock.assert_called_once()
    kwargs = send_mock.call_args.kwargs
    assert kwargs["channel"] == "redmine_reminder"
    assert kwargs["owner_id"] == "owner-1"
    assert kwargs["username"] == "hcq"
    assert kwargs["ref_type"] == "redmine_issue"
    assert kwargs["ref_id"] == "1001,1002"
    email_api._rate_events.clear()


def test_reminder_email_enforces_shared_rate_limit():
    from features.email import api as email_api
    from foundation.web.error_model import ApiError

    email_api._rate_events.clear()
    principal = SimpleNamespace(
        username="rate-test-user",
        resource_owner_id="owner-1",
        has_permission=lambda _permission: True,
    )
    for _ in range(email_api.RATE_LIMIT_MAX_SENDS):
        email_api.enforce_send_rate_limit("rate-test-user")

    with patch(
        "features.redmine.api.require_authenticated_user", return_value=principal
    ), pytest.raises(ApiError) as exc_info:
        asyncio.run(send_department_reminder_email(SimpleNamespace()))

    assert exc_info.value.status_code == 429
    email_api._rate_events.clear()


def test_update_email_config_validates_port_range():
    class _FakeRequest:
        async def json(self):
            return {"smtp_host": "smtp.example.com", "smtp_port": 99999}

    fake_mgr = SimpleNamespace(load_config=lambda: {}, get_runtime_config=lambda: {})
    with patch(
        "features.redmine.api.require_human_principal_when_auth_required"
    ), patch(
        "features.redmine.api.get_redmine_config_for_request", return_value=fake_mgr
    ):
        response = asyncio.run(update_email_config(_FakeRequest()))

    assert response.status_code == 400
    assert "65535" in response.body.decode("utf-8")


# ==== Workload Lazy JSON Decode Tests ====


def _workload_issue(
    issue_id,
    assigned_to_name,
    status_name="新建",
    closed_on="",
    journals=None,
    attachments=None,
):
    return {
        "issue_id": issue_id,
        "subject": f"Issue {issue_id}",
        "status_name": status_name,
        "priority_name": "正常",
        "assigned_to_name": assigned_to_name,
        "created_on": "2026-05-01T00:00:00",
        "updated_on": "2026-06-10T00:00:00",
        "closed_on": closed_on,
        "journals_json": journals or [],
        "attachments_json": attachments or [],
        "failures_json": [],
        "is_resolved": 1 if status_name in ("已解决", "已关闭") else 0,
        "last_scanned_at": "2026-06-10T00:00:00",
    }


class WorkloadLazyJsonTests(unittest.TestCase):
    def test_json_columns_decoded_only_for_issues_that_use_them(self):
        with TemporaryDirectory() as tmp:
            db = RedmineAgentDB(db_path=Path(tmp) / "redmine.sqlite3", docs_dir=Path(tmp) / "docs")
            heavy = [{"user": "客户", "created_on": "2026-06-01T00:00:00", "notes": "note " * 2000}]
            # 已解决且带 closed_on：从不读 JSON 列。
            db.upsert_issue(
                _workload_issue(
                    101,
                    "张三",
                    status_name="已关闭",
                    closed_on="2026-06-01T00:00:00",
                    journals=heavy,
                )
            )
            # 已解决但缺 closed_on：journals 用于回溯关闭时间。
            db.upsert_issue(
                _workload_issue(
                    102,
                    "张三",
                    status_name="已关闭",
                    closed_on="",
                    journals=[
                        {
                            "user": "张三",
                            "created_on": "2026-06-05T00:00:00",
                            "notes": "",
                            "details": [{"name": "status", "new_value": "已关闭"}],
                        }
                    ],
                )
            )
            # 未解决：journals 参与等待归因。
            db.upsert_issue(
                _workload_issue(
                    103,
                    "张三",
                    journals=[
                        {
                            "user": "客户",
                            "created_on": "2026-06-12T00:00:00",
                            "notes": "请处理",
                        }
                    ],
                )
            )

            real_loads = json.loads
            calls = []

            def counting_loads(value):
                calls.append(value)
                return real_loads(value)

            with patch(
                "features.redmine.repository.queries.utc_now",
                return_value=datetime(2026, 6, 13, 12, 0, 0, tzinfo=timezone.utc),
            ), patch.object(json, "loads", side_effect=counting_loads):
                stats = db.get_workload_statistics(owner_names=["张三"], stale_days=3, list_limit=10)

            # 返回结构不变：计数与趋势桶和全量 decode 时代一致。
            self.assertEqual(stats["total_owned"], 3)
            self.assertEqual(stats["closed_count"], 2)
            self.assertEqual(stats["open_count"], 1)
            self.assertEqual(stats["waiting_my_reply"], 1)
            daily = {row["date"]: row["count"] for row in stats["resolved_daily"]}
            self.assertEqual(daily.get("2026-06-01"), 1)
            self.assertEqual(daily.get("2026-06-05"), 1)

            # 只有 102/103 需要补拉 JSON（各 3 列）；101 的重 journals 不 decode。
            self.assertEqual(len(calls), 2 * 3)

    def test_lazy_decode_keeps_missing_report_and_attachment_count(self):
        with TemporaryDirectory() as tmp:
            db = RedmineAgentDB(db_path=Path(tmp) / "redmine.sqlite3", docs_dir=Path(tmp) / "docs")
            # 未解决工单的 attachments_json 参与“缺测试报告”判定与 attachment_count。
            db.upsert_issue(
                _workload_issue(
                    201,
                    "张三",
                    journals=[
                        {
                            "user": "客户",
                            "created_on": "2026-06-12T00:00:00",
                            "notes": "请处理",
                        }
                    ],
                    attachments=[{"filename": "test_result.xml"}],
                )
            )
            db.upsert_issue(
                _workload_issue(
                    202,
                    "张三",
                    journals=[
                        {
                            "user": "客户",
                            "created_on": "2026-06-12T00:00:00",
                            "notes": "请处理",
                        }
                    ],
                )
            )
            with patch(
                "features.redmine.repository.queries.utc_now",
                return_value=datetime(2026, 6, 13, 12, 0, 0, tzinfo=timezone.utc),
            ):
                stats = db.get_workload_statistics(owner_names=["张三"], stale_days=3, list_limit=10)

            self.assertEqual(stats["missing_test_report"], 1)
            open_items = {item["issue_id"]: item for item in stats["lists"]["open_issues"]}
            self.assertEqual(open_items[201]["attachment_count"], 1)
            self.assertEqual(open_items[202]["attachment_count"], 0)
