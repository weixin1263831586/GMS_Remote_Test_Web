from __future__ import annotations

import hashlib
import re
from pathlib import Path

from foundation.web.error_model import ApiError


def owner_storage_key(owner_id: str) -> str:
    """Return a stable, filesystem-safe owner directory name.

    An account-private path must always name a principal: a blank owner is a
    caller bug, and silently mapping it to a shared directory would let
    unrelated requests read each other's private preferences.
    """
    raw = str(owner_id or '').strip()
    if not raw:
        raise ApiError.forbidden('Owner 身份缺失，无法定位账户私有存储')
    readable = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._") or "anonymous"
    if readable != raw or len(readable) > 160:
        suffix = f"_{hashlib.sha256(raw.encode()).hexdigest()[:12]}"
        return readable[:160 - len(suffix)] + suffix
    return readable


def owner_preferences_dir(data_root: Path | str, owner_id: str) -> Path:
    """Return the canonical owner preferences directory."""
    directory = Path(data_root) / 'user_prefs' / owner_storage_key(owner_id)
    directory.mkdir(parents=True, exist_ok=True)
    return directory
