"""Shared Android device inspection contracts in ``foundation.adb.inspection``.

Controller and Worker both validate device export paths against the exact
same allow-list so path security rules have a single authoritative owner.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath


EXPORT_PREFIXES: tuple[str, ...] = (
    "/system/",
    "/system_ext/",
    "/product/",
    "/vendor/",
    "/odm/",
    "/data/app/",
    "/apex/",
)
_SAFE_EXPORT_PATH_RE = re.compile(r"\A[A-Za-z0-9._/+-]+\Z")


def validate_export_path(path: str) -> str:
    """Validate that a remote Android path is an allow-listed APK/JAR export."""
    value = str(path or "").strip()
    pure = PurePosixPath(value)
    if (
        not value.startswith(EXPORT_PREFIXES)
        or pure.suffix.lower() not in {".apk", ".jar"}
        or ".." in pure.parts
        or len(value) > 1024
        # `adb exec-out cat <path>` joins its argv into one line that the
        # device shell re-parses, so shell metacharacters (`;`, `|`, `$()`,
        # backticks, spaces, globs) must be rejected outright — the explicit
        # control-character check below is subsumed by this allow-list.
        or _SAFE_EXPORT_PATH_RE.match(value) is None
    ):
        raise ValueError("device export path is not an allow-listed APK/JAR path")
    return value


__all__ = [
    "EXPORT_PREFIXES",
    "validate_export_path",
]
