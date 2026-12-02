"""UTC instant contract and legacy snapshot compatibility."""

import sqlite3
from datetime import datetime, timedelta, timezone

from features.redmine.daily_brief.models import derive_data_quality
from foundation.timestamps import elapsed_seconds, parse_utc, register_sqlite_time_functions, utc_iso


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
    legacy = datetime(2026, 11, 30, 8, tzinfo=timezone.utc).astimezone().replace(tzinfo=None).isoformat()
    with sqlite3.connect(":memory:") as conn:
        register_sqlite_time_functions(conn)
        conn.execute("CREATE TABLE stamps (stamp TEXT)")
        conn.executemany("INSERT INTO stamps VALUES (?)", [(legacy,), ("2026-11-30T09:00:00Z",)])
        assert conn.execute("SELECT stamp FROM stamps ORDER BY instant_key(stamp) DESC").fetchall() == [
            ("2026-11-30T09:00:00Z",), (legacy,),
        ]


def test_zulu_parser_accepts_python310_iso_format():
    assert parse_utc("2026-11-30T08:21:11Z") == datetime(2026, 11, 30, 8, 21, 11, tzinfo=timezone.utc)
    assert parse_utc("2026-11-30T08:21:11.123456Z").microsecond == 123456


def test_legacy_host_time_key_and_explicit_seconds_offset():
    from foundation.timestamps import legacy_host_time_key, utc_iso_seconds_offset

    assert legacy_host_time_key("2026-11-30T16:21:11+08:00") == legacy_host_time_key("2026-11-30T08:21:11Z")
    assert legacy_host_time_key("invalid") is None
    assert utc_iso_seconds_offset().endswith("+00:00")
