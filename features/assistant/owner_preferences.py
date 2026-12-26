"""Lightweight, human-readable, owner-scoped preference files for the assistant.

Replaces heavy vector-based long-term memory with an auditable, editable,
0600-protected JSON file per ``owner_id`` storing strictly whitelisted benign
workflow preferences (devices, suites, workers, lunch targets, short note).
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from foundation.config.paths import sanitize_owner_id
from foundation.config.private import write_atomic_text
from foundation.observability.timestamps import utc_now
from foundation.security.redaction import redact_sensitive_text


_LOCK = threading.Lock()
_MAX_LIST_ITEMS = 10
_MAX_ITEM_CHARS = 128
_MAX_NOTE_CHARS = 300
_LIST_FIELDS = (
    "preferred_devices",
    "preferred_suites",
    "preferred_workers",
    "preferred_lunch_targets",
)


def _require_owner(owner_id: object) -> str:
    raw = str(owner_id or "").strip()
    if not raw:
        raise ValueError("owner_id is required for assistant preferences")
    safe = sanitize_owner_id(raw)
    if not safe or safe == "anonymous":
        raise ValueError("owner_id is required for assistant preferences")
    return safe


def default_preferences_dir() -> Path:
    from foundation.config import settings

    target = settings.data_root / "assistant" / "owner_preferences"
    target.mkdir(parents=True, exist_ok=True)
    return target


def preferences_path(owner_id: object, base_dir: Path | str | None = None) -> Path:
    safe_owner = _require_owner(owner_id)
    root = Path(base_dir) if base_dir is not None else default_preferences_dir()
    root.mkdir(parents=True, exist_ok=True)
    return root / f"{safe_owner}.json"


def _clean_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        text = redact_sensitive_text(str(item or "").strip())[:_MAX_ITEM_CHARS]
        if text and text not in seen:
            seen.add(text)
            out.append(text)
        if len(out) >= _MAX_LIST_ITEMS:
            break
    return out


def normalize_preferences(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    result: dict[str, Any] = {}
    for field in _LIST_FIELDS:
        cleaned = _clean_list(raw.get(field))
        if cleaned:
            result[field] = cleaned
    notes = redact_sensitive_text(str(raw.get("notes") or "").strip())[:_MAX_NOTE_CHARS]
    if notes:
        result["notes"] = notes
    if raw.get("updated_at"):
        result["updated_at"] = str(raw["updated_at"])[:64]
    return result


def load_owner_preferences(owner_id: object, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Load an owner's whitelisted preferences; returns ``{}`` when absent or invalid."""
    try:
        target = preferences_path(owner_id, base_dir=base_dir)
    except ValueError:
        return {}
    if not target.is_file():
        return {}
    with _LOCK:
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
    return normalize_preferences(raw)


def save_owner_preferences(
    owner_id: object,
    updates: dict[str, Any],
    *,
    merge: bool = True,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Atomically save whitelisted owner preferences (0600)."""
    target = preferences_path(owner_id, base_dir=base_dir)
    if not isinstance(updates, dict):
        raise ValueError("preferences payload must be a dict")
    with _LOCK:
        current = {}
        if merge and target.is_file():
            try:
                current = normalize_preferences(json.loads(target.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                current = {}
        merged = dict(current)
        for field in _LIST_FIELDS:
            if field in updates:
                cleaned = _clean_list(updates.get(field))
                if cleaned:
                    merged[field] = cleaned
                else:
                    merged.pop(field, None)
        if "notes" in updates:
            notes = redact_sensitive_text(str(updates.get("notes") or "").strip())[:_MAX_NOTE_CHARS]
            if notes:
                merged["notes"] = notes
            else:
                merged.pop("notes", None)
        merged["updated_at"] = utc_now().isoformat()
        normalized = normalize_preferences(merged)
        write_atomic_text(target, json.dumps(normalized, ensure_ascii=False, indent=2) + "\n")
    return normalized
