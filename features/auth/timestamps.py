"""Authentication-specific recency classification.

Timestamp parsing and formatting live in :mod:`foundation.timestamps`; only the
"recently active" rule belongs to authentication.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from foundation.timestamps import parse_utc


RECENT_ACTIVITY_WINDOW = timedelta(seconds=60)


def seen_recently(last_seen_at: str | None, now: datetime) -> bool:
    if not last_seen_at:
        return False
    try:
        return now - parse_utc(last_seen_at) < RECENT_ACTIVITY_WINDOW
    except ValueError:
        return False
