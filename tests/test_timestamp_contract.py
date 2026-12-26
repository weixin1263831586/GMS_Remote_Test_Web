"""UTC instant contract and calendar and external source contracts."""

import sqlite3
from datetime import datetime, timedelta, timezone

from features.redmine.daily_brief.models import derive_data_quality
from foundation.observability.timestamps import elapsed_seconds, parse_utc, register_sqlite_time_functions, utc_iso


def test_equivalent_instants_and_precision():
    instant = parse_utc("2026-11-30T16:21:11.123456+08:00")
    assert utc_iso(instant, timespec="microseconds") == "2026-11-30T08:21:11.123456Z"
    assert utc_iso(instant, zulu=False) == "2026-11-30T08:21:11+00:00"
    assert parse_utc("2026-11-30T08:21:11Z") == parse_utc("2026-11-30T08:21:11")
    assert parse_utc("2026-11-30T16:21:11", naive_timezone=timezone(timedelta(hours=8))) == (
        parse_utc("2026-11-30T08:21:11Z")
    )


def test_snapshot_freshness_uses_absolute_instants():
    now = datetime(2026, 11, 30, 9, tzinfo=timezone.utc)
    assert derive_data_quality("synced", "2026-11-30T16:00:00+08:00", now) == "fresh"
    assert derive_data_quality("synced", "2026-11-29T08:00:00Z", now) == "stale"
    assert derive_data_quality("synced", "invalid", now) == "unknown"


def test_mixed_timestamp_order_and_elapsed():
    now = datetime(2026, 11, 30, 9, tzinfo=timezone.utc)
    assert elapsed_seconds("2026-11-30T16:00:00+08:00", now=now) == 3600
    assert elapsed_seconds("invalid", now=now) is None
    earlier = "2026-11-30T16:00:00+08:00"
    with sqlite3.connect(":memory:") as conn:
        register_sqlite_time_functions(conn)
        conn.execute("CREATE TABLE stamps (stamp TEXT)")
        conn.executemany("INSERT INTO stamps VALUES (?)", [(earlier,), ("2026-11-30T09:00:00Z",)])
        assert conn.execute("SELECT stamp FROM stamps ORDER BY instant_key(stamp) DESC").fetchall() == [
            ("2026-11-30T09:00:00Z",), (earlier,),
        ]


def test_zulu_parser_accepts_python310_iso_format():
    assert parse_utc("2026-11-30T08:21:11Z") == datetime(2026, 11, 30, 8, 21, 11, tzinfo=timezone.utc)
    assert parse_utc("2026-11-30T08:21:11.123456Z").microsecond == 123456


def test_instant_time_key_and_explicit_seconds_offset():
    from foundation.observability.timestamps import instant_time_key, utc_iso_seconds_offset

    assert instant_time_key("2026-11-30T16:21:11+08:00") == instant_time_key("2026-11-30T08:21:11Z")
    assert instant_time_key("invalid") is None
    assert utc_iso_seconds_offset().endswith("+00:00")


def test_redmine_explicit_instants_and_source_policy():
    from features.redmine.utils import parse_iso, to_iso8601
    from foundation.observability.timestamps import try_parse_utc

    assert parse_iso("2026-12-02T10:12:41+08:00") == parse_iso("2026-12-02T02:12:41Z")
    assert to_iso8601("2026-12-02T10:12:41+08:00") == "2026-12-02T02:12:41Z"
    assert to_iso8601("2026-12-02") == "2026-12-02"
    assert to_iso8601("2026-12-02 10:12:41") == "2026-12-02T10:12:41Z"
    legacy = datetime(2026, 12, 2, 10, 12, 41)
    assert parse_iso(legacy) == legacy.replace(tzinfo=timezone.utc)
    assert try_parse_utc(legacy, naive_timezone=timezone(timedelta(hours=8))) == parse_iso("2026-12-02T02:12:41Z")
    assert try_parse_utc("invalid") is None


def test_shared_schedule_preserves_gap_and_fold_policies():
    from datetime import time
    from zoneinfo import ZoneInfo

    from foundation.observability.timestamps import next_wall_occurrence

    zone = ZoneInfo("America/New_York")
    spring = parse_utc("2026-03-08T06:00:00Z")
    assert utc_iso(next_wall_occurrence(spring, zone=zone, clock=time(2, 30), gap_policy="forward")) == "2026-03-08T07:30:00Z"
    assert utc_iso(next_wall_occurrence(spring, zone=zone, clock=time(2, 30), gap_policy="skip")) == "2026-03-09T06:30:00Z"
    fall = parse_utc("2026-11-01T06:00:00Z")
    assert utc_iso(next_wall_occurrence(fall, zone=zone, clock=time(1, 30))) == "2026-11-02T06:30:00Z"
    assert utc_iso(next_wall_occurrence(fall, zone=zone, clock=time(1, 30), weekdays=[0])) == "2026-11-02T06:30:00Z"
    assert utc_iso(next_wall_occurrence(fall, zone=ZoneInfo("Asia/Kolkata"), clock=time(12))) == "2026-11-01T06:30:00Z"


def test_external_timestamp_precision_and_gerrit_utc_bucket():
    from features.gerrit.config import _parse_gerrit_datetime

    assert utc_iso(parse_utc("2026-12-02T10:12:41.123456789+08:00"), timespec="microseconds") == "2026-12-02T02:12:41.123456Z"
    assert utc_iso(parse_utc("2026-12-02T02:12:41.1Z"), timespec="microseconds") == "2026-12-02T02:12:41.100000Z"
    assert _parse_gerrit_datetime("2026-12-02 02:12:41.123456789") == datetime(2026, 12, 2, 2, 12, 41, 123456)
    assert _parse_gerrit_datetime("2026-12-02T10:12:41+08:00") == datetime(2026, 12, 2, 2, 12, 41)


def test_calendar_labels_and_explicit_instants():
    from zoneinfo import ZoneInfo

    from foundation.observability.timestamps import instant_time_key, local_calendar_date

    assert local_calendar_date("2026-12-02", zone=ZoneInfo("America/Los_Angeles")) == "2026-12-02"
    assert local_calendar_date("2026-12-01T23:59:58Z", zone=ZoneInfo("Asia/Shanghai")) == "2026-12-02"
    assert instant_time_key("2026-12-02T10:12:41+08:00") == instant_time_key("2026-12-02T02:12:41Z")
    assert instant_time_key("1970-01-01T00:00:00Z") == 0
