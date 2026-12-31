"""Locate the bundled tesseract OCR engine shipped with the project.

The project bundles tesseract binaries + shared libraries + chi_sim/eng traineddata
so that image OCR works in environments where apt/sudo is unavailable.
"""

from __future__ import annotations

import functools
import os
import shutil
import subprocess
from pathlib import Path

from foundation.proc.processes import run_checked_command


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _tesseract_dir() -> Path:
    return _project_root() / "tools" / "tesseract"


@functools.lru_cache(maxsize=1)
def bundled_tesseract_cmd() -> str | None:
    """Return the path to the bundled tesseract binary, or None if missing."""
    cmd = _tesseract_dir() / "tesseract"
    return str(cmd) if cmd.exists() else None


def bundled_tesseract_env() -> dict[str, str]:
    """Return env vars needed for the bundled tesseract to run."""
    root = _tesseract_dir()
    env = dict(os.environ)
    lib_path = str(root)
    for key in ("LD_LIBRARY_PATH", "PATH"):
        paths = env[key].split(os.pathsep) if env.get(key) else []
        env[key] = os.pathsep.join([lib_path, *(path for path in paths if path != lib_path)])
    env["TESSDATA_PREFIX"] = str(root / "tessdata")
    return env


# Cache only binary availability; repair environment variables on every call.
_configured: bool | None = None


def configure_bundled_tesseract() -> bool:
    """If a bundled tesseract exists, update process env so subprocess can find it."""
    global _configured
    if _configured is None:
        _configured = bundled_tesseract_cmd() is not None
    if not _configured:
        return False
    env = bundled_tesseract_env()
    for key in ("LD_LIBRARY_PATH", "PATH", "TESSDATA_PREFIX"):
        os.environ[key] = env[key]
    return True


@functools.lru_cache(maxsize=1)
def usable_tesseract_cmd() -> str | None:
    """Use a runnable bundled engine; fall back to distro Tesseract."""
    bundled = bundled_tesseract_cmd()
    if bundled:
        try:
            result = run_checked_command(
                [bundled, "--version"], timeout=5, env=bundled_tesseract_env(),
            )
            if result.code == 0:
                return bundled
        except (OSError, subprocess.TimeoutExpired):
            pass
    return shutil.which("tesseract")


def configure_usable_tesseract() -> str | None:
    """Select a functional OCR binary and avoid mixing shared library stacks."""
    cmd = usable_tesseract_cmd()
    if not cmd:
        return None
    if cmd == bundled_tesseract_cmd():
        configure_bundled_tesseract()
    else:
        root = str(_tesseract_dir())
        for key in ("LD_LIBRARY_PATH", "PATH"):
            if key in os.environ:
                values = [path for path in os.environ[key].split(os.pathsep) if path != root]
                if values:
                    os.environ[key] = os.pathsep.join(values)
                else:
                    os.environ.pop(key, None)
        if os.environ.get("TESSDATA_PREFIX", "").startswith(root):
            os.environ.pop("TESSDATA_PREFIX", None)
    return cmd


__all__ = [
    "bundled_tesseract_cmd",
    "bundled_tesseract_env",
    "configure_bundled_tesseract",
    "configure_usable_tesseract",
    "usable_tesseract_cmd",
]
