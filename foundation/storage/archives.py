from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tarfile
import urllib.parse
import zipfile
from typing import BinaryIO

from foundation.proc.processes import run_checked_command, run_local_command


ARCHIVE_EXTENSIONS = (
    '.zip',
    '.tar.gz',
    '.tgz',
    '.tar.bz2',
    '.tar',
)
# Accept RAR/7z uploads with preflight and post-scan; dispatch by content, not extension.
UPLOAD_ARCHIVE_EXTENSIONS = (*ARCHIVE_EXTENSIONS, '.rar', '.7z')
_SANITIZE_FILENAME_RE = re.compile(r'[^\w\-_.\[\]]')
_SANITIZE_DIRNAME_RE = re.compile(r'[^A-Za-z0-9._-]+')
# 7z prints POSIX symlink entries either with a "Symbolic Link = <target>"
# field (7-Zip >= 21) or with a mode string like "lrwxrwxrwx" inside the
# Attributes column ("A_ lrwxrwxrwx").
_POSIX_SYMLINK_MODE_RE = re.compile(r'\bl[-rwxstST]{9}(?=\s|$)')
MAX_ARCHIVE_FILES = 10_000
MAX_ARCHIVE_EXPANDED_BYTES = 2 * 1024 * 1024 * 1024


def extract_system_archive(archive_path: str, target_dir: str, *, timeout: int = 120) -> None:
    """Extract RAR/7z with shared preflight and post-scan through audited argv."""
    archive_path = os.path.abspath(archive_path)
    target_dir = os.path.abspath(target_dir)
    archive_format = sniff_archive_format(archive_path)
    if archive_format not in {'rar', '7z'}:
        raise ValueError('不支持的系统压缩格式')
    # 7z's listing includes expanded member sizes, checked before extraction.
    if not shutil.which('7z'):
        raise ValueError('7z 解包工具不可用')
    try:
        preflight_system_archive(archive_path, target_dir, '7z', timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        raise ValueError('压缩附件预检失败') from None
    # Some 7z distributions list RAR entries but lack the RAR decoder.
    argv = (['rar', 'x', '-y', archive_path, target_dir + os.sep]
            if archive_format == 'rar' and shutil.which('rar') else
            ['7z', 'x', '-y', f'-o{target_dir}', archive_path])
    result = run_local_command(argv, timeout=timeout)
    if not result.ok:
        raise ValueError('压缩附件解包失败')
    enforce_post_extraction_safety(target_dir)


def sanitize_suite_filename_from_url(url: str) -> str:
    parsed_url = urllib.parse.urlparse(url)
    filename = os.path.basename(parsed_url.path) or 'test-suite.zip'
    return _SANITIZE_FILENAME_RE.sub('_', filename)


def derive_suite_dir_name_from_archive(archive_path: str) -> str:
    name = os.path.basename(archive_path or '').strip()
    for extension in ('.tar.bz2', '.tar.gz', '.tgz', '.zip', '.tar'):
        if name.endswith(extension):
            return name[: -len(extension)]
    return os.path.splitext(name)[0] or 'test-suite'


def sanitize_suite_dir_name(name: str | None, fallback: str) -> str:
    raw = (name or fallback or 'test-suite').strip().strip('/\\')
    safe = _SANITIZE_DIRNAME_RE.sub('_', raw).strip('._-')
    return safe or 'test-suite'


def is_complete_archive_file(path: str) -> bool:
    try:
        if path.endswith('.zip'):
            return zipfile.is_zipfile(path)
        if path.endswith(('.tar', '.tar.gz', '.tgz', '.tar.bz2')):
            return tarfile.is_tarfile(path)
        return os.path.getsize(path) > 0
    except OSError:
        return False


def sniff_archive_format(path: str) -> str:
    """Identify the REAL archive format from file content, not filename.

    Extension-based dispatch let a tarball renamed ``payload.rar`` reach a
    raw ``tar -xf`` fallback and bypass every member/budget/symlink check
    . Dispatch order: zip → tar (any compression, via content
    probe) → 7z/rar (magic bytes). Returns '' when the content matches no
    known archive format.
    """
    try:
        with open(path, 'rb') as handle:
            magic = handle.read(8)
    except OSError:
        return ''
    if not magic:
        return ''
    if magic.startswith(b'PK\x03\x04') or magic.startswith(b'PK\x05\x06'):
        return 'zip'
    if magic[:2] == b'\x1f\x8b' or magic[:3] == b'BZh':
        # gzip/bzip2 stream: accept as tar only when tarfile can open it.
        try:
            with tarfile.open(path, 'r:*'):
                return 'tar'
        except (tarfile.TarError, OSError):
            return ''
    try:
        with tarfile.open(path, 'r:') as _probe:
            _probe.next()
        return 'tar'
    except (tarfile.TarError, OSError, EOFError):
        pass
    if magic.startswith(b'7z\xbc\xaf\x27\x1c'):
        return '7z'
    if magic.startswith(b'Rar!\x1a\x07'):
        return 'rar'
    return ''


def safe_extract_member_path(base_dir: str, member_name: str) -> str:
    if '\x00' in member_name or os.path.isabs(member_name) or member_name.startswith('\\') or re.match(r'^[A-Za-z]:', member_name):
        raise ValueError(f'压缩包包含不安全路径: {member_name}')
    target = os.path.abspath(os.path.join(base_dir, member_name))
    base = os.path.abspath(base_dir)
    if os.path.commonpath((base, target)) != base:
        raise ValueError(f'压缩包包含不安全路径: {member_name}')
    # A pre-existing symlink inside an extraction directory must not cause
    # an archive member to overwrite files outside that directory.
    base_real = os.path.realpath(base)
    target_real = os.path.realpath(target)
    if os.path.commonpath((base_real, target_real)) != base_real:
        raise ValueError(f'压缩包包含不安全路径: {member_name}')
    return target


def copy_archive_member(
    source: BinaryIO,
    destination: BinaryIO,
    budget: dict[str, int],
    *,
    max_files: int = MAX_ARCHIVE_FILES,
    max_bytes: int = MAX_ARCHIVE_EXPANDED_BYTES,
    chunk_size: int = 1024 * 1024,
) -> None:
    """Copy one archive member while enforcing a shared expansion budget."""
    if chunk_size <= 0:
        raise ValueError('archive copy chunk_size must be positive')
    budget['files'] = budget.get('files', 0) + 1
    if budget['files'] > max_files:
        raise ValueError(f'压缩包文件数量超过限制: {max_files}')
    while chunk := source.read(chunk_size):
        budget['bytes'] = budget.get('bytes', 0) + len(chunk)
        if budget['bytes'] > max_bytes:
            raise ValueError(f'压缩包展开大小超过限制: {max_bytes} bytes')
        destination.write(chunk)


def strip_common_archive_root(
    names: list[str],
) -> tuple[str, list[tuple[str, str]]]:
    files = [name for name in names if name and not name.endswith('/')]
    top_levels = {name.split('/', 1)[0] for name in files if '/' in name}
    if len(top_levels) == 1:
        root = top_levels.pop()
        prefix = root + '/'
        # Strip only a truly common root. A sibling at archive root may
        # otherwise overwrite a file of the same name inside that directory.
        if not all(name == root or name.startswith(prefix) for name in names if name):
            return '', [(name, name) for name in names]
        return root, [
            (name, name[len(prefix):] if name.startswith(prefix) else name)
            for name in names
            if name not in {root, prefix}
        ]
    return '', [(name, name) for name in names]


def enforce_post_extraction_safety(base_dir: str) -> None:
    """Scan a directory extracted by a system tool (rar/7z) and enforce the
    same constraints applied to zip/tar extraction: reject symlinks, path
    traversal, file-count bombs, and decompression bombs.

    Without this, ``rar``/``7z`` bypass every safety check that
    :func:`safe_extract_member_path` and :func:`copy_archive_member`
    enforce for zip/tar. Lives in foundation so every feature shares ONE
    archive security policy.
    """
    base = os.path.abspath(base_dir)
    base_real = os.path.realpath(base)
    file_count = 0
    total_bytes = 0
    for root, dirs, files in os.walk(base, followlinks=False):
        for name in [*dirs, *files]:
            full = os.path.join(root, name)
            try:
                member_stat = os.lstat(full)
                mode = member_stat.st_mode
            except OSError as exc:
                raise ValueError(f'无法检查压缩包成员: {name}') from exc
            if stat.S_ISLNK(mode):
                raise ValueError(f'压缩包包含不安全符号链接: {os.path.relpath(full, base)}')
            if not stat.S_ISDIR(mode) and not stat.S_ISREG(mode):
                raise ValueError(f'压缩包包含不安全特殊文件: {os.path.relpath(full, base)}')
            resolved = os.path.realpath(full)
            try:
                confined = os.path.commonpath((base_real, resolved)) == base_real
            except ValueError:
                confined = False
            if not confined:
                raise ValueError(f'压缩包包含不安全路径: {os.path.relpath(full, base)}')
            if stat.S_ISDIR(mode):
                continue
            file_count += 1
            if file_count > MAX_ARCHIVE_FILES:
                raise ValueError(f'压缩包文件数量超过限制: {MAX_ARCHIVE_FILES}')
            total_bytes += member_stat.st_size
            if total_bytes > MAX_ARCHIVE_EXPANDED_BYTES:
                raise ValueError(
                    f'压缩包展开大小超过限制: {MAX_ARCHIVE_EXPANDED_BYTES} bytes'
                )


def _list_7z_members(archive_path: str, timeout: int) -> list[tuple[str, int, bool]]:
    """Parse ``7z l -slt`` output into (path, size, is_symlink) triples."""
    completed = run_checked_command(
        ['7z', 'l', '-slt', archive_path],
        timeout=timeout,
        check=True,
        max_output_chars=4 * 1024 * 1024,
    )
    if completed.truncated:
        raise ValueError('压缩包成员清单过大，无法完成安全预检')
    # The header before the separator describes the container, not members.
    # An unrecognized listing cannot prove that extraction is safe.
    lines = completed.stdout.splitlines()
    try:
        separator = lines.index('----------')
    except ValueError as exc:
        raise ValueError('压缩包成员清单格式无效') from exc
    details = lines[separator + 1:]
    members: list[tuple[str, int, bool]] = []
    member_name = ''
    member_size: int | None = None
    member_is_directory = False
    member_is_symlink = False
    for line in [*details, 'Path = ']:
        if line.startswith('Path = '):
            if member_name:
                if member_size is None and not member_is_directory:
                    raise ValueError('压缩包成员缺少展开大小')
                members.append((member_name, member_size or 0, member_is_symlink))
            member_name = line.removeprefix('Path = ')
            member_size = None
            member_is_directory = False
            member_is_symlink = False
        elif line.startswith('Size = '):
            try:
                member_size = int(line.removeprefix('Size = ').strip())
            except ValueError as exc:
                raise ValueError('压缩包成员展开大小无效') from exc
            if member_size < 0:
                raise ValueError('压缩包成员展开大小无效')
        elif line == 'Folder = +':
            member_is_directory = True
        elif line.startswith(('Symbolic Link = ', 'Hard Link = ')):
            if line.split(' = ', 1)[1].strip():
                member_is_symlink = True
        elif line.startswith('Attributes = '):
            attributes = line.removeprefix('Attributes = ')
            if attributes.startswith('D') or re.search(r'\bd[-rwxstST]{9}(?=\s|$)', attributes):
                member_is_directory = True
            if _POSIX_SYMLINK_MODE_RE.search(attributes):
                member_is_symlink = True
    return members


def preflight_system_archive(
    archive_path: str,
    target_dir: str,
    command: str,
    *,
    timeout: int = 120,
) -> None:
    """Reject unsafe paths and links before the external tool writes files."""
    if command == 'rar' and not shutil.which('7z'):
        raise ValueError('RAR 安全预检需要 7z 工具')
    members = _list_7z_members(archive_path, timeout)

    file_count = 0
    total_bytes = 0
    for member_name, member_size, member_is_symlink in members:
        if not member_name:
            continue
        normalized = member_name.replace('\\', '/')
        safe_extract_member_path(target_dir, normalized)
        if member_is_symlink:
            raise ValueError(f'压缩包包含不安全符号链接: {normalized}')
        file_count += 1
        total_bytes += member_size
        if file_count > MAX_ARCHIVE_FILES:
            raise ValueError(f'压缩包文件数量超过限制: {MAX_ARCHIVE_FILES}')
        if total_bytes > MAX_ARCHIVE_EXPANDED_BYTES:
            raise ValueError(
                f'压缩包展开大小超过限制: {MAX_ARCHIVE_EXPANDED_BYTES} bytes'
            )
