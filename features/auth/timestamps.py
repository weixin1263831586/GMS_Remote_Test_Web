"""UTC timestamps used by authentication persistence."""

from __future__ import annotations

from datetime import datetime, timedelta

from foundation.timestamps import parse_utc as from_utc_iso
from foundation.timestamps import utc_iso
from foundation.timestamps import utc_now as utc_now


def to_utc_iso(value: datetime) -> str:
    return utc_iso(value, timespec="auto", zulu=False, naive_timezone=None)


def seen_recently(last_seen_at: str | None, now: datetime) -> bool:
    if not last_seen_at:
        return False
    try:
        return now - from_utc_iso(last_seen_at) < timedelta(seconds=60)
    except ValueError:
        return False
