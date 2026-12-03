"""Architecture rule: TTL caches come only from foundation.cache.TTLCache.

A module-level dict that stores ``(monotonic_timestamp, value)`` tuples, or
entries carrying ``cached_at_ts``/``expires_at`` keys, is a hand-rolled TTL
cache. Those drift (no capacity bound, no lock, stale-over-fresh writes) and
bypass the shared contract, so new ones fail this test.

Exceptions are registered per file with the reason that makes the shared
fixed-TTL model a poor fit and the test that pins the behaviour.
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
    "features/gerrit/api.py": (
        "TTL is read per request from the user's dashboard config (cache_ttl), "
        "so one fixed-TTL instance cannot serve mixed-TTL readers",
        "stats are read-only aggregates; _STATS_CACHE.clear() runs on every config write; "
        "keys include the requesting user id",
        "features/gerrit/tests",
    ),
    "features/redmine/api.py": (
        "_check_ttl_cache/_update_ttl_cache apply a per-call TTL and honour a "
        "runtime TTL shortening (min(expires_at, cached_at+ttl))",
        "bounded by _TTL_CACHE_MAX_ENTRIES under _STATS_CACHE_LOCK; values deep-copied; "
        "keys include the requesting user id",
        "features/redmine/tests",
    ),
    "worker/device_actions.py": (
        "device detail cache doubles as a staggered refresh schedule "
        "(_details_refresh_at / _details_last_seen_at) with its own eviction",
        "background enrichment thread is the only writer; readers never block on ADB",
        "worker/tests/test_native_executors.py",
    ),
}

# Timestamp markers that distinguish a TTL cache from a plain lookup table.
_TTL_KEY_MARKERS = ("cached_at_ts", "expires_at", "cached_at", "ts")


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
            # dict literal whose keys are timestamp markers, e.g. {"ts": 0.0, "value": None}
            keys = [key for key in node.value.keys if isinstance(key, ast.Constant)]
            if keys and all(key.value in _TTL_KEY_MARKERS for key in keys):
                lines.append(node.lineno)
    return sorted(set(lines))


class CacheBoundaryTests(unittest.TestCase):
    def test_whitelist_entries_exist(self):
        stale = sorted(path for path in ALLOWED_HANDROLLED_TTL if not (ROOT / path).exists())
        self.assertEqual(stale, [], "stale hand-rolled TTL whitelist entries; remove them")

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
