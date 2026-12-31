#!/usr/bin/env python3
"""
测试日志管理模块
处理日志文件列表、下载、保存等功能
"""

import logging
import re
import zipfile
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from foundation.config.runtime_env import env_get
from foundation.observability.timestamps import local_clock


logger = logging.getLogger(__name__)


class TestLogsManager:
    """测试日志管理器"""

    def __init__(self):
        from foundation.config.paths import runtime_tmp_root

        runtime_tmp = runtime_tmp_root()
        # 运行期日志与下载统一落在 data 树内，便于按目录整体清理。
        test_log_root = Path(
            env_get('GMS_TEST_LOG_ROOT', str(runtime_tmp / 'test-logs'))
        )
        user_logs_dir = Path(
            env_get('GMS_LOG_DIR', str(runtime_tmp / 'logs'))
        )
        self.saved_logs_dir = test_log_root / 'saved'
        self.downloads_dir = test_log_root / 'downloads'

        self.log_dirs = [
            test_log_root,
            self.saved_logs_dir,
            user_logs_dir,
        ]

    @staticmethod
    def _safe_log_token(value: str) -> str:
        token = re.sub(r'[^A-Za-z0-9_-]+', '_', str(value or '').strip()).strip('_-')[:80]
        return token or 'unknown'

    def _allowed_log_roots(self) -> list[Path]:
        return [path.resolve() for path in self.log_dirs if path.exists()]

    def _owner_log_dir(self, owner_id: str) -> Path:
        return self.saved_logs_dir / self._safe_log_token(owner_id)

    def log_id_for_path(self, file_path: str | Path) -> str:
        """Return a storage-relative opaque identifier, never a server path."""

        resolved = Path(file_path).resolve()
        root = self.saved_logs_dir.resolve()
        if not resolved.is_relative_to(root) or resolved.suffix != '.log':
            raise ValueError('日志文件不属于受管日志存储')
        return resolved.relative_to(root).as_posix()

    def _resolve_log_id(
        self,
        log_id: str,
        *,
        owner_id: str,
        is_admin: bool,
    ) -> Path:
        token = str(log_id or '').strip().replace('\\', '/')
        if not token or token.startswith('/') or '..' in Path(token).parts:
            raise ValueError('无效的日志标识')
        candidate = (self.saved_logs_dir / token).resolve()
        root = self.saved_logs_dir.resolve()
        if not candidate.is_relative_to(root) or candidate.suffix != '.log':
            raise ValueError('无效的日志标识')
        if not is_admin and not candidate.is_relative_to(
            self._owner_log_dir(owner_id).resolve()
        ):
            raise ValueError('日志文件不属于当前用户')
        return candidate

    def _resolve_allowed_log_path(
        self,
        file_path: str,
        *,
        owner_id: str | None = None,
        is_admin: bool = False,
    ) -> Path:
        candidate = Path(file_path).expanduser().resolve()
        if candidate.suffix != '.log':
            raise ValueError('仅允许访问 .log 文件')
        if not any(candidate == root or root in candidate.parents for root in self._allowed_log_roots()):
            raise ValueError(f'日志路径不在允许目录内: {file_path}')

        if owner_id and not is_admin:
            owner_root = self._owner_log_dir(owner_id).resolve()
            if owner_root not in candidate.parents:
                raise ValueError('日志文件不属于当前用户')
        return candidate

    def resolve_log_path(
        self,
        file_path: str,
        *,
        owner_id: str,
        is_admin: bool = False,
    ) -> Path:
        """Resolve a log path after applying the caller's ownership boundary."""
        return self._resolve_allowed_log_path(
            file_path,
            owner_id=owner_id,
            is_admin=is_admin,
        )

    def list_log_files(
        self,
        *,
        owner_id: str | None = None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        """列出所有日志文件"""
        log_files = []
        seen_paths: set[Path] = set()

        # Browser-visible logs are always records from managed per-owner
        # storage. Administrators may enumerate every owner below that root,
        # but never arbitrary .log files from host-wide allowlisted folders.
        base_dirs = (
            [self.saved_logs_dir]
            if is_admin
            else [self._owner_log_dir(owner_id or '')]
        )
        for base_dir in base_dirs:
            base_path = Path(base_dir)
            if not base_path.exists():
                continue

            for log_file in base_path.rglob('*.log'):
                try:
                    resolved = self._resolve_allowed_log_path(
                        str(log_file),
                        owner_id=owner_id,
                        is_admin=is_admin,
                    )
                    if resolved in seen_paths or not resolved.is_file():
                        continue
                    seen_paths.add(resolved)
                    stat = resolved.stat()
                except (OSError, ValueError):
                    continue
                log_files.append({
                    'id': self.log_id_for_path(resolved),
                    'name': resolved.name,
                    'size': stat.st_size,
                    'modified': datetime.fromtimestamp(stat.st_mtime).isoformat(),
                    'base_dir': str(base_path)
                })

        log_files.sort(key=lambda x: x['modified'], reverse=True)

        return {
            'success': True,
            'total': len(log_files),
            'files': log_files[:100]
        }

    def get_log_file(
        self,
        file_path: str,
        max_lines: int = 1000,
        *,
        owner_id: str | None = None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        """读取日志文件内容"""
        try:
            log_path = self._resolve_allowed_log_path(
                file_path,
                owner_id=owner_id,
                is_admin=is_admin,
            )
        except ValueError as e:
            return {
                'success': False,
                'error': str(e),
            }

        if not log_path.exists():
            return {
                'success': False,
                'error': f'文件不存在: {file_path}'
            }

        try:
            content = log_path.read_text(encoding='utf-8', errors='ignore')
            lines = content.splitlines()

            if len(lines) > max_lines:
                content = '\n'.join(lines[-max_lines:])
                returned_lines = max_lines
            else:
                returned_lines = len(lines)

            return {
                'success': True,
                'file': file_path,
                'total_lines': len(lines),
                'returned_lines': returned_lines,
                'content': content
            }
        except Exception as e:
            return {
                'success': False,
                'error': str(e)
            }

    def slice_log_file(
        self,
        *,
        log_id: str = '',
        fallback_file_path: str = '',
        offset: int = 0,
        limit: int = 120,
        query: str = '',
        tail: bool = False,
        owner_id: str | None = None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        """Stream a bounded paginated or keyword-filtered slice from a managed test log."""
        if log_id:
            target_path = self._resolve_log_id(
                log_id, owner_id=owner_id or '', is_admin=is_admin,
            )
            resolved_id = log_id
        elif fallback_file_path:
            target_path = self._resolve_allowed_log_path(
                fallback_file_path, owner_id=owner_id, is_admin=is_admin,
            )
            resolved_id = self.log_id_for_path(target_path) if str(target_path).endswith('.log') else target_path.name
        else:
            raise ValueError('No log file available')

        if not target_path.is_file():
            raise FileNotFoundError('Log file not found')

        safe_limit = max(1, min(int(limit), 200))
        safe_offset = max(0, int(offset))
        needle = str(query or '').strip().lower()
        from collections import deque

        total_lines = 0
        matched_lines = 0
        collected: list[dict[str, Any]] = []
        tail_buf: deque[dict[str, Any]] | None = deque(maxlen=safe_limit) if tail else None

        with target_path.open('r', encoding='utf-8', errors='replace') as stream:
            for line_no, raw_line in enumerate(stream, start=1):
                total_lines = line_no
                clean = raw_line.rstrip('\r\n')
                if needle and needle not in clean.lower():
                    continue
                if tail_buf is not None:
                    tail_buf.append({'line': line_no, 'text': clean})
                    matched_lines += 1
                    continue
                idx = matched_lines
                matched_lines += 1
                if idx >= safe_offset and len(collected) < safe_limit:
                    collected.append({'line': line_no, 'text': clean})

        if tail_buf is not None:
            entries = list(tail_buf)
            returned_offset = max(0, matched_lines - len(entries))
            has_more = returned_offset > 0
        else:
            entries = collected
            returned_offset = safe_offset
            has_more = (safe_offset + len(entries)) < matched_lines

        return {
            'success': True,
            'log_id': resolved_id,
            'filename': target_path.name,
            'query': query.strip(),
            'tail': bool(tail),
            'offset': returned_offset,
            'limit': safe_limit,
            'total_lines': total_lines,
            'matched_lines': matched_lines,
            'returned_lines': len(entries),
            'has_more': has_more,
            'next_offset': (returned_offset + len(entries)) if (not tail and has_more) else None,
            'entries': entries,
        }

    def save_current_log(
        self,
        log_content: str,
        client_id: str,
        test_type: str = '',
    ) -> dict[str, Any]:
        """保存当前日志（文件名用测试类型命名，按 client_id 归属目录隔离）"""
        try:
            save_dir = self._owner_log_dir(client_id)
            save_dir.mkdir(parents=True, exist_ok=True)

            timestamp = local_clock().strftime('%Y%m%d_%H%M%S')
            label = self._safe_log_token(test_type) if test_type else 'MANUAL'
            stem = f'test_log_{label}_{timestamp}'
            suffix = 0
            while True:
                filename = f'{stem}_{suffix}.log' if suffix else f'{stem}.log'
                file_path = save_dir / filename
                try:
                    file = file_path.open('x', encoding='utf-8')
                except FileExistsError:
                    suffix += 1
                    continue
                try:
                    with file:
                        file.write(log_content)
                except (OSError, UnicodeError):
                    file_path.unlink(missing_ok=True)
                    raise
                break

            return {
                'success': True,
                'file_path': str(file_path),
                'filename': filename,
                'size': len(log_content)
            }
        except Exception as e:
            return {
                'success': False,
                'error': str(e)
            }

    def download_logs(
        self,
        log_ids: list[str],
        output_path: str | None = None,
        *,
        owner_id: str | None = None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        """打包下载日志文件"""
        if not log_ids:
            return {
                'success': False,
                'error': '未选择任何文件'
            }

        temporary_path: Path | None = None
        try:
            files = {}
            for log_id in log_ids:
                path = self._resolve_log_id(log_id, owner_id=owner_id, is_admin=is_admin)
                if path.is_file():
                    files[path] = self.log_id_for_path(path) if is_admin else path.name
            if not files:
                return {'success': False, 'error': '没有可下载的日志文件'}

            if output_path is None:
                zip_dir = (
                    self.downloads_dir / self._safe_log_token(owner_id)
                    if owner_id
                    else self.downloads_dir
                )
                zip_dir.mkdir(parents=True, exist_ok=True)
            else:
                zip_dir = Path(output_path).parent

            with NamedTemporaryFile(dir=zip_dir, prefix='logs_', suffix='.zip', delete=False) as tmp:
                temporary_path = Path(tmp.name)
            with zipfile.ZipFile(temporary_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
                for file_path, name in files.items():
                    zipf.write(file_path, name)
            if output_path is not None:
                temporary_path.replace(output_path)
            else:
                output_path = str(temporary_path)
            temporary_path = None

            return {
                'success': True,
                'zip_path': output_path,
                'file_count': len(files)
            }
        except Exception as e:
            return {
                'success': False,
                'error': str(e)
            }
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    logger.warning('Unable to remove incomplete logs archive', exc_info=True)


test_logs_manager = TestLogsManager()
