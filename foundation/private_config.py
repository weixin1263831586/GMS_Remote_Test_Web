"""Private, atomic text and binary storage; no application initialization or secret logging."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, BinaryIO, TextIO


def read_json_object(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise ValueError(f"Invalid configuration JSON: {path.name}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"Configuration must be an object: {path.name}")
    return value


@contextmanager
def _atomic_output(
    path: Path, *, sync_directory: bool = False, binary: bool = False, sync_file: bool = True,
) -> Iterator[TextIO | BinaryIO]:
    """Publish a complete private file through a uniquely created 0600 temporary file."""
    path = Path(path)
    descriptor, name = tempfile.mkstemp(prefix='.gms-', suffix='.tmp', dir=path.parent)
    temporary = Path(name)
    try:
        try:
            handle = (os.fdopen(descriptor, "wb") if binary
                      else os.fdopen(descriptor, "w", encoding="utf-8"))
        except BaseException:
            with suppress(OSError):
                os.close(descriptor)
            raise
        with handle:
            yield handle
            if sync_file:
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(temporary, path)
        if sync_directory:
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def write_atomic_text(path: Path, payload: str, *, sync_directory: bool = False) -> None:
    with _atomic_output(path, sync_directory=sync_directory) as handle:
        handle.write(payload)


@contextmanager
def atomic_binary_output(
    path: Path, *, sync_file: bool = True, sync_directory: bool = False,
) -> Iterator[BinaryIO]:
    """Stage a complete binary stream in the destination directory and publish it atomically."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _atomic_output(path, binary=True, sync_file=sync_file or sync_directory,
                        sync_directory=sync_directory) as handle:
        yield handle


def write_atomic_bytes(path: Path, payload: bytes, *, sync_directory: bool = False) -> None:
    """Publish binary evidence without decoding it or leaving partial files."""
    with atomic_binary_output(path, sync_directory=sync_directory) as handle:
        handle.write(payload)


def atomic_write_json(path: Path, value: Any) -> None:
    """Write user preference JSON, retaining the existing two-space format."""
    with _atomic_output(path) as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)


def write_private_json(path: Path, value: dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    with _atomic_output(path, sync_directory=True) as handle:
        json.dump(value, handle, ensure_ascii=False, indent=4)
        handle.write("\n")


def config_file_stamp(path: Path | str) -> tuple[int, int, int, int, int] | None:
    """Identify an atomic replacement even if the new file has the same mtime."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size
