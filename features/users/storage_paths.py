from __future__ import annotations

from pathlib import Path

from foundation.config.paths import ensure_owner_dir, require_owner_id
from foundation.web.error_model import ApiError


def owner_storage_key(owner_id: str) -> str:
    """Return a stable, collision-resistant, filesystem-safe owner directory name.

    Delegates to :func:`foundation.config.paths.require_owner_id` so every
    account-private storage root shares a single canonical key primitive.
    """
    try:
        return require_owner_id(owner_id)
    except ValueError as exc:
        raise ApiError.forbidden('Owner 身份缺失，无法定位账户私有存储') from exc


def owner_preferences_dir(data_root: Path | str, owner_id: str) -> Path:
    """Return the canonical owner preferences directory (0700)."""
    directory = Path(data_root) / 'user_prefs' / owner_storage_key(owner_id)
    return ensure_owner_dir(directory)
