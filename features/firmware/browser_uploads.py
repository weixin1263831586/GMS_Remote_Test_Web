"""Publish uploaded firmware for durable Controller workflows, not device execution."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

from foundation.config import settings
from foundation.config.paths import ensure_owner_dir, legacy_owner_sha256, require_owner_id
from foundation.storage.files import sha256_file


def _owner_key(owner_id: str) -> str:
    if not owner_id:
        raise ValueError("Firmware upload requires an authenticated owner")
    return require_owner_id(owner_id)


def browser_firmware_upload_root() -> Path:
    return settings.data_root / "automation" / "artifact-stage" / "browser-uploads"


BROWSER_IMAGE_NAMES = {"firmware": "update.img", "system": "system.img", "vendor": "vendor_boot-debug.img"}


def assert_uploaded_firmware_owner(path: Path, owner_id: str, kind: str = "firmware") -> None:
    root = browser_firmware_upload_root().resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        return
    relative = resolved.relative_to(root)
    allowed_keys = {_owner_key(owner_id), legacy_owner_sha256(owner_id)}
    if len(relative.parts) != 3 or relative.parts[0] not in allowed_keys:
        raise ValueError("Uploaded firmware belongs to another account")
    digest = relative.parts[1]
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest) or relative.name != BROWSER_IMAGE_NAMES.get(kind):
        raise ValueError("Invalid published firmware path")


def publish_browser_firmware(staged: dict, owner_id: str, kind: str = "firmware") -> dict:
    """Copy a verified staged image into immutable, account-scoped storage.

    The caller holds the staging lock. Never return a temporary upload path,
    because queued and scheduled ATS runs can outlive the staging TTL.
    """
    if kind not in BROWSER_IMAGE_NAMES:
        raise ValueError("Invalid browser firmware image kind")
    source = Path(staged["path"])
    staged_name = str(staged.get("name") or source.name)
    if Path(staged_name).suffix.lower() != ".img" or source.stat().st_size <= 0:
        raise ValueError("ATS requires a complete .img firmware image")
    digest = str(staged.get("sha256") or "").strip().lower() or sha256_file(source)
    directory = ensure_owner_dir(browser_firmware_upload_root() / _owner_key(owner_id) / digest)
    destination = directory / BROWSER_IMAGE_NAMES[kind]
    if destination.is_symlink():
        raise ValueError("Invalid published firmware path")
    if not destination.exists():
        linked = False
        try:
            os.link(source, destination)
            linked = True
        except FileExistsError:
            linked = True
        except OSError:
            linked = False
        if not linked:
            if shutil.disk_usage(directory).free < source.stat().st_size:
                raise ValueError("Controller disk space is insufficient for firmware publication")
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=directory, suffix=".part", delete=False) as output:
                    temporary = Path(output.name)
                    with source.open("rb") as image:
                        shutil.copyfileobj(image, output, length=1024 * 1024)
                    output.flush()
                    os.fsync(output.fileno())
                if sha256_file(temporary) != digest:
                    raise ValueError("Firmware publication checksum mismatch")
                try:
                    os.link(temporary, destination)
                except FileExistsError:
                    pass
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
    if destination.is_symlink() or sha256_file(destination) != digest:
        raise ValueError("Published firmware checksum mismatch")
    return {"artifact_path": str(destination.resolve()), "sha256": digest,
            "file_name": staged_name, "size": destination.stat().st_size}
