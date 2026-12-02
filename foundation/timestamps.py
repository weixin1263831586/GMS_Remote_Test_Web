"""Shared UTC instant generation, serialization and explicit legacy parsing."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone, tzinfo
from typing import Any, Literal


Precision = Literal["auto", "seconds", "milliseconds", "microseconds"]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime, *, naive_timezone: tzinfo | None = timezone.utc) -> datetime:
    """Resolve naive values using their documented source; None means host local."""
    if value.tzinfo is None and naive_timezone is not None:
        value = value.replace(tzinfo=naive_timezone)
    return value.astimezone(timezone.utc)


def parse_utc(value: str, *, naive_timezone: tzinfo | None = timezone.utc) -> datetime:
    if not isinstance(value, str):
        raise TypeError("timestamp must be a string")
    # Python 3.10 accepts an explicit offset, but not the equivalent Z suffix.
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return as_utc(datetime.fromisoformat(value), naive_timezone=naive_timezone)


def utc_iso(
    value: datetime | None = None, *,
    timespec: Precision = "seconds", zulu: bool = True,
    naive_timezone: tzinfo | None = timezone.utc,
) -> str:
    result = as_utc(
        value if value is not None else utc_now(), naive_timezone=naive_timezone,
    ).isoformat(timespec=timespec)
    return result.replace("+00:00", "Z") if zulu else result


def utc_iso_offset() -> str:
    """UTC with the full available precision and explicit +00:00 offset."""
    return utc_iso(timespec="auto", zulu=False)


def elapsed_seconds(value: str, *, now: datetime | None = None,
                    naive_timezone: tzinfo | None = timezone.utc) -> float | None:
    """Elapsed seconds from an instant; invalid or absent timestamps return None."""
    try:
        started = parse_utc(value, naive_timezone=naive_timezone)
    except (TypeError, ValueError, AttributeError):
        return None
    current = as_utc(now, naive_timezone=naive_timezone) if now is not None else utc_now()
    return (current - started).total_seconds()


def utc_iso_seconds_offset() -> str:
    """Seconds precision UTC with explicit +00:00 offset."""
    return utc_iso(zulu=False)


def utc_iso_precise() -> str:
    """Fixed microsecond precision for ATS ordering."""
    return utc_iso(timespec="microseconds")


def legacy_host_utc_text(value: str) -> str:
    """Interpret documented Controller wall timestamps without rewriting stored history."""
    if not value:
        return value
    try:
        return utc_iso(parse_utc(value, naive_timezone=None), timespec="auto")
    except (TypeError, ValueError, OverflowError):
        return value


def normalize_legacy_host_fields(record: dict[str, Any], *fields: str) -> dict[str, Any]:
    for field in fields:
        if isinstance(record.get(field), str):
            record[field] = legacy_host_utc_text(record[field])
    return record


def legacy_host_time_key(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return parse_utc(value, naive_timezone=None).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def register_sqlite_time_functions(conn: sqlite3.Connection) -> None:
    """Compare mixed legacy Controller wall times and offset-aware instants."""
    conn.create_function("instant_key", 1, legacy_host_time_key)
