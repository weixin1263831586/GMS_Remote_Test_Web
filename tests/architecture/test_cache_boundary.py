"""Architecture rule: TTL caches come only from foundation.cache.TTLCache.

A module-level dict that stores ``(monotonic_timestamp, value)`` tuples, a
``dict[...]`` annotated with a timestamp-prefixed tuple, or a dict literal that
carries a timestamp marker key (``cached_at_ts``/``expires_at``/``cached_at``/
``ts``) next to its payload, is a hand-rolled TTL cache. Those drift (no
capacity bound, no lock, stale-over-fresh writes) and bypass the shared
contract, so new ones fail this test.

The shared cache covers the former reasons for staying hand-rolled: a per
entry TTL (``set(ttl_seconds=)``) and a per-reader TTL (``get(max_age_seconds=)``).

Exceptions are registered per file with the reason that makes the shared
model a poor fit and the test that pins the behaviour.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCAN_DIRS = ("features", "foundation", "worker")
# The authoritative implementation stores its own (created_at, value) tuples.
SKIP_FILES = {"foundation/cache.py"}

# file -> (reason, safety constraint, regression test)
ALLOWED_HANDROLLED_TTL: dict[str, tuple[str, str, str]] = {
    "worker/device_actions.py": (
        "device detail cache doubles as a staggered refresh schedule "
        "(_details_refresh_at / _details_last_seen_at) with its own eviction",
        "background enrichment thread is the only writer; readers never block on ADB",
        "worker/tests/test_native_executors.py",
    ),
}

# Timestamp markers that distinguish a TTL cache from a plain lookup table.
_TTL_KEY_MARKERS = ("cached_at_ts", "expires_at", "cached_at", "ts")
# A cache entry carries the stored payload next to its timestamp. Business
# records such as {"id": ..., "expires_at": ...} keep their own expiry field and
# carry no payload key, so they are not flagged.
_TTL_PAYLOAD_KEYS = ("data", "value", "payload", "items", "rows", "result", "entry", "entries", "observation")


def _is_float(value: ast.AST) -> bool:
    return isinstance(value, ast.Name) and value.id == "float"


def _annotation_is_ttl_tuple(annotation: ast.AST | None) -> bool:
    """Match ``dict[K, tuple[float, ...]]`` (a timestamp-prefixed entry)."""
    if not isinstance(annotation, ast.Subscript):
        return False
    slice_ = annotation.slice
    if not (isinstance(slice_, ast.Tuple) and len(slice_.elts) == 2):
        return False
    value_type = slice_.elts[1]
    return isinstance(value_type, ast.Subscript) and _is_float_or_tuple(value_type)


def _is_float_or_tuple(node: ast.AST) -> bool:
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "tuple":
        elts = node.slice.elts if isinstance(node.slice, ast.Tuple) else []
        return bool(elts) and _is_float(elts[0])
    return _is_float(node)


def _handrolled_ttl_assignments(tree: ast.AST) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and _annotation_is_ttl_tuple(node.annotation):
            lines.append(node.lineno)
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict):
            # A dict literal that carries a timestamp marker next to its
            # payload (e.g. {"ts": 0.0, "value": None}) is a TTL entry.
            keys = [key.value for key in node.value.keys if isinstance(key, ast.Constant)]
            if any(key in _TTL_KEY_MARKERS for key in keys) and any(key in _TTL_PAYLOAD_KEYS for key in keys):
                lines.append(node.lineno)
    return sorted(set(lines))


class CacheBoundaryTests(unittest.TestCase):
    def test_whitelist_entries_exist(self):
        stale = sorted(path for path in ALLOWED_HANDROLLED_TTL if not (ROOT / path).exists())
        self.assertEqual(stale, [], "stale hand-rolled TTL whitelist entries; remove them")

    def test_detector_flags_handrolled_caches_and_spares_plain_tables(self):
        flagged = {
            "mixed": '_CACHE: dict[str, Any] = {}\n_CACHE["k"] = {"cached_at": 1.0, "data": []}\n',
            "annotated": '_CACHE: dict[str, tuple[float, dict]] = {}\n',
            "marker_only": '_CACHE = {"ts": 0.0, "value": None}\n',
            "expires": '_CACHE = {"expires_at": 0, "rows": []}\n',
        }
        for name, source in flagged.items():
            self.assertTrue(_handrolled_ttl_assignments(ast.parse(source)), name)
        plain = {
            "lookup": '_LOOKUP: dict[str, dict[str, Any]] = {}\n',
            "config": '_DEFAULTS = {"timeout": None}\n_CACHE = {"data": []}\n',
            "row": '_ROW: dict[str, tuple[str, ...]] = {}\n',
            # Business records keep their own expiry field and no payload key.
            "record": '_RECORD = {"id": "1", "expires_at": 0, "name": "share"}\n',
            "detail": '_DETAIL = {"reason": "expired", "expires_at": ""}\n',
        }
        for name, source in plain.items():
            self.assertEqual(_handrolled_ttl_assignments(ast.parse(source)), [], name)

    def test_no_handrolled_ttl_caches_outside_whitelist(self):
        violations: list[str] = []
        for scan_dir in SCAN_DIRS:
            for path in sorted((ROOT / scan_dir).rglob("*.py")):
                relative = path.relative_to(ROOT).as_posix()
                if "tests" in path.relative_to(ROOT).parts or relative in SKIP_FILES or relative in ALLOWED_HANDROLLED_TTL:
                    continue
                try:
                    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                except (OSError, SyntaxError) as exc:
                    violations.append(f"{relative}: unparseable ({exc})")
                    continue
                for lineno in _handrolled_ttl_assignments(tree):
                    violations.append(
                        f"{relative}:{lineno} hand-rolled TTL cache; use foundation.cache.TTLCache"
                    )
        self.assertEqual(violations, [], "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
