"""Shared UTC instant generation, serialization and explicit source parsing."""

from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Collection
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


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
    # Gerrit and other sources may return fractional seconds beyond Python's
    # microsecond resolution; Python 3.10 also requires 3 or 6 fractional digits.
    value = re.sub(
        r"(\d{2}:\d{2}:\d{2})\.(\d+)(?=$|[+-])",
        lambda match: match[1] + "." + match[2][:6].ljust(6, "0"), value,
    )
    return as_utc(datetime.fromisoformat(value), naive_timezone=naive_timezone)


def try_parse_utc(value: Any, *, naive_timezone: tzinfo | None = timezone.utc) -> datetime | None:
    """Parse optional source values; keep the caller's source timezone policy."""
    if not value:
        return None
    try:
        if isinstance(value, datetime):
            return as_utc(value, naive_timezone=naive_timezone)
        return parse_utc(str(value).strip(), naive_timezone=naive_timezone)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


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


def utc_iso_stored(value: datetime | None = None) -> str:
    """Persisted UTC instant: full precision with an explicit offset.

    One format for every stored timestamp keeps string ordering meaningful
    across the feature databases and keeps a naive value from being silently
    interpreted as local time.
    """
    return utc_iso(value, timespec="auto", zulu=False, naive_timezone=None)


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


def normalize_iso_date(value: Any) -> str:
    """Return canonical ``YYYY-MM-DD`` when ``value`` is a valid ISO date, else ``""``."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return ""


def local_calendar_date(value: Any, *, zone: ZoneInfo | None = None) -> str:
    """Return a business calendar date, not the UTC date of an instant."""
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        # A calendar label is not an instant and must never move to another day.
        return value.strip() if try_parse_utc(value) is not None else ""
    instant = try_parse_utc(value)
    return instant.astimezone(zone).date().isoformat() if instant is not None else ""


def calendar_boundary_key(value: str) -> float | None:
    """A query's unqualified boundary is in the current business host calendar."""
    instant = try_parse_utc(value, naive_timezone=None)
    return instant.timestamp() if instant is not None else None


def instant_time_key(value: Any, *, naive_timezone: tzinfo | None = timezone.utc) -> float | None:
    instant = try_parse_utc(value, naive_timezone=naive_timezone)
    return instant.timestamp() if instant is not None else None


def instant_order_key(value: Any) -> float:
    """Sort missing instants before known ones, including epoch zero."""
    key = instant_time_key(value)
    return key if key is not None else float("-inf")


def local_clock(zone: ZoneInfo | None = None) -> datetime:
    """Aware local clock; None preserves the Controller's configured host timezone."""
    return utc_now().astimezone(zone)


@lru_cache(maxsize=1)
def local_zone() -> ZoneInfo:
    """The Controller's host timezone, for schedules expressed in wall-clock time.

    Resolved from ``TZ`` or the system zone configuration so the result carries
    DST rules; a host whose zone cannot be named falls back to its current
    fixed offset, which is exact between transitions.
    """
    candidates: list[str] = []
    if os.environ.get("TZ"):
        candidates.append(os.environ["TZ"].lstrip(":"))
    try:
        candidates.append(Path("/etc/timezone").read_text(encoding="utf-8").strip())
    except OSError:
        pass
    target = os.path.realpath("/etc/localtime")
    if "zoneinfo/" in target:
        candidates.append(target.split("zoneinfo/", 1)[1])
    for name in candidates:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            continue
    offset = datetime.now().astimezone().utcoffset() or timedelta(0)
    return timezone(offset)


def register_sqlite_time_functions(conn: sqlite3.Connection) -> None:
    """Compare stored absolute instants and business calendar boundaries."""
    conn.create_function("instant_key", 1, instant_time_key)
    conn.create_function("calendar_boundary_key", 1, calendar_boundary_key)


def next_wall_occurrence(
    now: datetime, *, zone: ZoneInfo, clock: time,
    weekdays: Collection[int] | None = None,
    gap_policy: Literal["skip", "forward"] = "skip", horizon_days: int = 9,
) -> datetime:
    """Find the next UTC instant for a local schedule; repeated hours fire once.

    Missing local times may be skipped or mapped forward by the DST gap.
    Business callers explicitly select their established policy.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Schedule requires a timezone-aware clock")
    if clock.tzinfo is not None or gap_policy not in {"skip", "forward"}:
        raise ValueError("Invalid local schedule policy")
    now_utc = as_utc(now)
    local_date = now_utc.astimezone(zone).date()
    for offset in range(horizon_days):
        day = local_date + timedelta(days=offset)
        if weekdays is not None and day.weekday() not in weekdays:
            continue
        wall = datetime.combine(day, clock)
        candidates = [as_utc(wall.replace(tzinfo=zone, fold=fold)) for fold in (0, 1)]
        valid = [instant for instant in candidates if instant.astimezone(zone).replace(tzinfo=None) == wall]
        if valid:
            scheduled = min(valid)
        elif gap_policy == "forward":
            future = [instant for instant in candidates if instant.astimezone(zone).replace(tzinfo=None) > wall]
            scheduled = min(future) if future else max(candidates)
        else:
            continue
        if scheduled > now_utc:
            return scheduled
    raise ValueError("No schedule occurrence found")
