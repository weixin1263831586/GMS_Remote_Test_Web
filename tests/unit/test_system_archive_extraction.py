"""System archive extraction retains preflight and post-extraction protections."""

from unittest.mock import patch

import pytest

from foundation.proc.command_result import CommandResult
from foundation.storage.archives import (
    extract_system_archive,
    preflight_system_archive,
    sniff_archive_format,
)


def _listing_run(stdout: str):
    """Command stub that records argv and returns canned 7z listing output."""
    calls: list[list[str]] = []

    def run(argv, **_kwargs):
        calls.append(list(argv))
        return CommandResult(code=0, stdout=stdout)

    run.calls = calls
    return run


def _seven_zip_listing(*entries: str) -> str:
    return '----------\n' + '\n'.join(entries) + '\n'


def test_unsafe_listing_prevents_any_extraction_command(tmp_path):
    source = tmp_path / 'attachment.rar'
    source.write_bytes(b'Rar!\x1a\x07\x01')
    with patch('foundation.storage.archives.shutil.which', return_value='/usr/bin/7z'), patch(
        'foundation.storage.archives.preflight_system_archive', side_effect=ValueError('unsafe path'),
    ), patch('foundation.storage.archives.run_checked_command') as command, pytest.raises(ValueError):
        extract_system_archive(str(source), str(tmp_path / 'members'))
    command.assert_not_called()


def test_extracted_symlink_is_rejected_before_archive_is_consumed(tmp_path):
    source = tmp_path / 'attachment.rar'
    source.write_bytes(b'Rar!\x1a\x07\x01')
    target = tmp_path / 'members'
    target.mkdir()
    (target / 'escape').symlink_to(tmp_path / 'outside')
    with patch('foundation.storage.archives.shutil.which', return_value='/usr/bin/7z'), patch(
        'foundation.storage.archives.preflight_system_archive', return_value=None,
    ), patch('foundation.storage.archives.run_local_command',
             return_value=CommandResult(code=0)), pytest.raises(ValueError, match='符号链接'):
        extract_system_archive(str(source), str(target))


@pytest.mark.parametrize('magic', [b'Rar!\x1a\x07\x00', b'Rar!\x1a\x07\x01\x00'])
def test_rar_four_and_five_are_identified_by_content_even_with_other_extensions(tmp_path, magic):
    source = tmp_path / 'attachment.bin'
    source.write_bytes(magic)
    assert sniff_archive_format(str(source)) == 'rar'


@pytest.mark.parametrize('mode', ['lrwxrwxrwx', 'l---------', 'lrwsrwsrwt'])
def test_preflight_7z_rejects_posix_symlink_attribute_member(tmp_path, mode):
    source = tmp_path / 'attachment.7z'
    source.write_bytes(b'7z\xbc\xaf\x27\x1c')
    listing = _seven_zip_listing(
        'Path = link',
        'Size = 13',
        f'Attributes = A_ {mode}',
        'Path = normal.txt',
        'Size = 2',
        'Attributes = A_ -rw-r--r--',
    )
    with patch(
        'foundation.storage.archives.run_checked_command', side_effect=_listing_run(listing)
    ), pytest.raises(ValueError, match='符号链接'):
        preflight_system_archive(str(source), str(tmp_path / 'out'), '7z')


def test_preflight_7z_rejects_symbolic_link_field_member(tmp_path):
    source = tmp_path / 'attachment.7z'
    source.write_bytes(b'7z\xbc\xaf\x27\x1c')
    listing = _seven_zip_listing(
        'Path = escape',
        'Size = 0',
        'Symbolic Link = /etc/passwd',
        'Attributes = A_',
    )
    with patch(
        'foundation.storage.archives.run_checked_command', side_effect=_listing_run(listing)
    ), pytest.raises(ValueError, match='符号链接'):
        preflight_system_archive(str(source), str(tmp_path / 'out'), '7z')


def test_preflight_7z_accepts_regular_and_directory_members(tmp_path):
    source = tmp_path / 'attachment.7z'
    source.write_bytes(b'7z\xbc\xaf\x27\x1c')
    listing = _seven_zip_listing(
        'Path = dir/',
        'Folder = +',
        'Attributes = D_ drwxr-xr-x',
        'Path = dir/normal.txt',
        'Size = 2',
        'Attributes = A_ -rw-r--r--',
    )
    with patch(
        'foundation.storage.archives.run_checked_command', side_effect=_listing_run(listing)
    ):
        preflight_system_archive(str(source), str(tmp_path / 'out'), '7z')


def test_preflight_rar_routes_listing_through_7z_and_rejects_symlink(tmp_path):
    """command='rar' 时若 7z 可用，列表必须改走 7z 明细输出——rar lb 只有
    裸文件名，无法在解压前识别符号链接成员。"""
    source = tmp_path / 'attachment.rar'
    source.write_bytes(b'Rar!\x1a\x07\x01')
    listing = _seven_zip_listing(
        'Path = link',
        'Size = 13',
        'Attributes = A_ lrwxrwxrwx',
    )
    runner = _listing_run(listing)
    with patch('foundation.storage.archives.shutil.which', return_value='/usr/bin/7z'), patch(
        'foundation.storage.archives.run_checked_command', side_effect=runner
    ), pytest.raises(ValueError, match='符号链接'):
        preflight_system_archive(str(source), str(tmp_path / 'out'), 'rar')
    assert runner.calls and runner.calls[0][0] == '7z'


def test_preflight_rar_without_7z_fails_closed(tmp_path):
    source = tmp_path / 'attachment.rar'
    source.write_bytes(b'Rar!\x1a\x07\x01')
    runner = _listing_run('ok.txt\n../escape.txt\n')
    with patch('foundation.storage.archives.shutil.which', return_value=None), patch(
        'foundation.storage.archives.run_checked_command', side_effect=runner
    ), pytest.raises(ValueError, match='需要 7z'):
        preflight_system_archive(str(source), str(tmp_path / 'out'), 'rar')
    assert runner.calls == []


@pytest.mark.parametrize('listing', [
    'unrecognized listing format',
    '----------\nPath = file.txt\nSize = unknown\n',
    '----------\nPath = file.txt\nSize = -1\n',
    '----------\nPath = file.txt\nAttributes = A_\n',
])
def test_preflight_refuses_unknown_member_size_or_listing(tmp_path, listing):
    with patch('foundation.storage.archives.run_checked_command', side_effect=_listing_run(listing)), pytest.raises(ValueError):
        preflight_system_archive(str(tmp_path / 'file.7z'), str(tmp_path / 'out'), '7z')


def test_common_root_does_not_flatten_mixed_root_members():
    from foundation.storage.archives import strip_common_archive_root

    names = ['readme.txt', 'suite/readme.txt', 'suite/bin/file']
    assert strip_common_archive_root(names) == ('', [(name, name) for name in names])
    assert strip_common_archive_root(['suite', 'suite/bin/file']) == (
        'suite', [('suite/bin/file', 'bin/file')],
    )


def test_reject_absolute_member_even_inside_target(tmp_path):
    from foundation.storage.archives import safe_extract_member_path

    with pytest.raises(ValueError):
        safe_extract_member_path(str(tmp_path), str(tmp_path / 'file'))


def test_cluster_safe_extract_zip_rejects_symlink(tmp_path):
    import zipfile

    from features.cluster.transfers.ingest import _safe_extract_zip

    archive = tmp_path / "symlink.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        info = zipfile.ZipInfo("link.txt")
        info.create_system = 3  # Unix
        info.external_attr = (0o120777 << 16)
        zf.writestr(info, "/etc/passwd")

    with pytest.raises(ValueError, match="unsafe link"):
        _safe_extract_zip(archive, tmp_path / "out", max_bytes=1024 * 1024)


def test_cluster_safe_extract_zip_rejects_traversal(tmp_path):
    import zipfile

    from features.cluster.transfers.ingest import _safe_extract_zip

    archive = tmp_path / "traversal.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../escape.txt", "boom")

    with pytest.raises(ValueError, match="unsafe path"):
        _safe_extract_zip(archive, tmp_path / "out", max_bytes=1024 * 1024)


def test_cluster_safe_extract_zip_enforces_streaming_byte_limit(tmp_path):
    import zipfile

    from features.cluster.transfers.ingest import _safe_extract_zip

    archive = tmp_path / "oversized.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("big.log", b"A" * 4096)

    with pytest.raises(ValueError, match="too large"):
        _safe_extract_zip(archive, tmp_path / "out", max_bytes=1024)

    # Under the limit succeeds cleanly
    dest = tmp_path / "ok"
    _safe_extract_zip(archive, dest, max_bytes=8192)
    assert (dest / "big.log").read_bytes() == b"A" * 4096
