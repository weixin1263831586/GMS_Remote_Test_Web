"""Shared recent-activity timestamp helper for auth sessions and agent tokens."""

from __future__ import annotations

from datetime import datetime, timedelta

from foundation.observability.timestamps import parse_utc


RECENT_ACTIVITY_WINDOW = timedelta(seconds=60)


def seen_recently(last_seen_at: str | None, now: datetime) -> bool:
    """Return True if *last_seen_at* falls within the recent-activity write throttle window."""
    if not last_seen_at:
        return False
    try:
        return now - parse_utc(last_seen_at) < RECENT_ACTIVITY_WINDOW
    except ValueError:
        return False
