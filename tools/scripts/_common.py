"""Shared helpers for tools/scripts/* maintenance utilities.

Every script under ``tools/scripts/`` needs the repository root, but the
scripts sit at different depths than the old flat ``tools/*.py`` layout and
hard-coding ``parents[3]`` everywhere would just move the brittleness.
Import this module from a sibling script with:

    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from _common import find_repo_root

    REPO_ROOT = find_repo_root()
"""
from __future__ import annotations

import sys
from pathlib import Path
from urllib.request import Request


def find_repo_root(start: Path | None = None) -> Path:
    """Walk upwards from *start* until the GMS_Remote_Test_Web root is found.

    The root is identified by its structural markers (``pyproject.toml`` plus
    the ``features``/``worker`` source trees), never by a fixed number
    of parent hops, so moving a script between ``tools/scripts/<category>/``
    directories cannot break it.

    Raises RuntimeError when no ancestor matches — e.g. when the script is
    copied out of the checkout.
    """
    current = (start or Path(__file__)).resolve()
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        if (
            (candidate / "pyproject.toml").is_file()
            and (candidate / "features").is_dir()
            and (candidate / "worker").is_dir()
        ):
            return candidate
    raise RuntimeError("GMS_Remote_Test_Web repository root not found")


def local_health_status(url: str, *, timeout: float = 1.0) -> int | None:
    """Read the health status of a just-started loopback server.

    Scripts that spawn a throwaway Controller probe ``127.0.0.1`` while it
    boots. The request still crosses the audited outbound path so the port and
    address policy are the same as production, and a transient connection
    failure returns ``None`` instead of raising (the caller keeps polling).
    """
    from foundation.net.outbound import UnsafeOutboundURL, open_outbound, resolve_outbound_target

    try:
        target = resolve_outbound_target(url, allowed_private_hosts={"127.0.0.1", "localhost"})
        with open_outbound(Request(url), target, timeout=timeout) as response:
            return int(response.status)
    except (UnsafeOutboundURL, OSError, ValueError):
        return None


def import_repository_modules() -> Path:
    """Put the checkout first on ``sys.path`` so ``foundation``/``features`` import."""
    root = find_repo_root()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    return root
