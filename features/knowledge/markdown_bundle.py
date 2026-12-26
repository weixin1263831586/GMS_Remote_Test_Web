"""Bounded, read-only Markdown packages. No archive members are extracted."""

from __future__ import annotations

import stat
import zlib
from pathlib import PurePosixPath
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from foundation.documents.parser import CorruptDocumentError, DocumentTooLargeError


MAX_MEMBERS = 512
MAX_EXPANDED_BYTES = 100 * 1024 * 1024
MAX_RESOURCE_BYTES = 16 * 1024 * 1024
MAX_MARKDOWN_BYTES = 20 * 1024 * 1024
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


def _valid_name(name: str) -> bool:
    return bool(name and len(name) <= 512 and not name.startswith("/")
                and not any(ord(ch) < 32 or ord(ch) == 127 or ch in "\\:?#" for ch in name)
                and all(part not in {"", ".", ".."} for part in name.split("/")))


def _inventory(archive: ZipFile):
    entries = {}
    expanded = 0
    members = archive.infolist()
    if len(members) > MAX_MEMBERS:
        raise CorruptDocumentError("too many Markdown package members")
    for member in members:
        name = member.filename.rstrip("/") if member.is_dir() else member.filename
        if not _valid_name(name) or member.flag_bits & 1:
            raise CorruptDocumentError("unsafe Markdown package member")
        mode = stat.S_IFMT(member.external_attr >> 16)
        if mode not in {0, stat.S_IFREG, stat.S_IFDIR}:
            raise CorruptDocumentError("non-regular Markdown package member")
        if member.is_dir():
            continue
        if name in entries or member.compress_type not in {ZIP_STORED, ZIP_DEFLATED}:
            raise CorruptDocumentError("duplicate or unsupported Markdown package member")
        expanded += member.file_size
        if expanded > MAX_EXPANDED_BYTES:
            raise DocumentTooLargeError("Markdown package exceeds expanded size limit")
        entries[name] = member
    candidates = [name for name in entries
                  if "/" not in name and PurePosixPath(name).suffix.lower() in {".md", ".markdown"}]
    if len(candidates) != 1:
        raise CorruptDocumentError("Markdown package must contain exactly one root Markdown document")
    main = candidates[0]
    if entries[main].file_size > MAX_MARKDOWN_BYTES:
        raise DocumentTooLargeError("Markdown document exceeds size limit")
    if any(member.file_size > MAX_RESOURCE_BYTES for name, member in entries.items() if name != main):
        raise DocumentTooLargeError("Markdown package resource exceeds size limit")
    return main, entries


def _read_bounded(archive: ZipFile, member, limit: int, label: str) -> bytes:
    try:
        with archive.open(member) as stream:
            data = stream.read(limit + 1)
    except (RuntimeError, zlib.error) as exc:
        raise CorruptDocumentError(f"invalid {label} payload") from exc
    if len(data) > limit:
        raise DocumentTooLargeError(f"{label} exceeds size limit")
    return data


def read_bundle_document(path) -> str:
    with ZipFile(path) as archive:
        main, entries = _inventory(archive)
        raw = _read_bounded(archive, entries[main], MAX_MARKDOWN_BYTES, "Markdown document")
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise CorruptDocumentError("Markdown document is not valid UTF-8") from exc


def bundle_assets(path) -> list[dict]:
    with ZipFile(path) as archive:
        main, entries = _inventory(archive)
        return [{"path": name, "image": PurePosixPath(name).suffix.lower() in _IMAGE_SUFFIXES}
                for name in entries if name != main]


def read_bundle_asset(path, name: str) -> bytes:
    with ZipFile(path) as archive:
        main, entries = _inventory(archive)
        if not _valid_name(name) or name == main or name not in entries:
            raise KeyError(name)
        return _read_bounded(archive, entries[name], MAX_RESOURCE_BYTES, "Markdown package resource")
