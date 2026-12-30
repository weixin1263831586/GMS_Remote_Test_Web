"""APK router - APK upload, analysis, decompilation, and source browsing APIs."""

import asyncio
import contextlib
import logging
import os
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from features.apk.service import (
    ANDROID_NS,
    JAVA_IDENTIFIER_RE,
    _build_apk_symbol_index,
    _get_apk_upload_lock,
    _read_manifest_xml,
    _score_apk_symbol_candidate,
    can_start_apk_analysis,
    claim_apk_analysis_locked,
    cleanup_files,
    create_apk_task,
    get_apk_task,
    normalize_apk_filename,
    normalize_apk_task_id,
    safe_join,
    schedule_jadx_analysis,
)
from features.auth import require_agent_scope, require_authenticated_user, transfer_owner_id
from features.users import owner_id_from_request
from foundation.storage.cache import TTLCache
from foundation.storage.files import (
    EvidenceDigestMismatchError,
    EvidenceFileChangedError,
    evidence_file_version,
    verified_evidence_file_page,
)
from foundation.transfer import get_active_transfer_store
from foundation.web.error_model import ApiError
from foundation.web.errors import TaskCapacityError, handle_api_errors
from foundation.web.responses import ApiResponse, error_response

from . import runtime


logger = logging.getLogger(__name__)

router = APIRouter()
SOURCE_SEARCH_MAX_QUERY = 256
SOURCE_SEARCH_MAX_FILES = 20000
SOURCE_SEARCH_MAX_SCAN_BYTES = 512 * 1024 * 1024
SOURCE_SEARCH_DEFAULT_LIMIT = 50
SOURCE_SEARCH_MAX_LIMIT = 200
SOURCE_READ_MAX_LINES = 4000
SOURCE_READ_DEFAULT_LINES = 400
SOURCE_READ_DEFAULT_BYTES = 65536
SOURCE_READ_MAX_BYTES = 262144
SOURCE_SHA256_PATTERN = re.compile(r'[0-9a-f]{64}')


def _owner_id(request: Request) -> str:
    return require_authenticated_user(request).resource_owner_id  # ADR 0010: APK 工件按账号分区


def _require_apk_scope(request: Request) -> None:
    """APK 全链路统一 scope：上传/分析/读取结果
    都要求 ``apk.analyze_own``；人类角色默认已持有，Agent Token 需显式授权。
    """
    require_agent_scope('apk.analyze_own')(request)


def _task_id_in_use(task_id: str) -> bool:
    with runtime.global_state.apk_analysis_tasks_lock:
        return task_id in runtime.global_state.apk_analysis_tasks


@router.post('/api/apk/upload')
@handle_api_errors
async def upload_apk(
    request: Request,
    transfer_id: str = Form(...),
    upload_id: str | None = Form(None),
    file_name: str | None = Form(None),
):
    """Register an APK/JAR analysis task from a completed `/api/transfers` blob."""
    _require_apk_scope(request)
    tid = str(transfer_id or '').strip()
    if not tid:
        return ApiResponse.error('transfer_id is required', status_code=400)
    principal = require_authenticated_user(request)
    owner_id = principal.resource_owner_id
    actor_id = principal.actor_id

    store = get_active_transfer_store()
    try:
        session = store.get_session(tid)
    except ValueError:
        return ApiResponse.error('Invalid transfer_id', status_code=400)
    transfer_owner = transfer_owner_id(request)
    if (
        session is None
        or not transfer_owner
        or not session.can_read(transfer_owner)
        or session.status != 'completed'
    ):
        return ApiResponse.error('Transfer session not found or incomplete', status_code=409)
    if session.size_bytes > runtime.apk_max_file_size:
        return ApiResponse.error(
            f'File too large, max {runtime.apk_max_file_size // (1024 * 1024)}MB',
            status_code=413,
        )
    owner_quota = _apk_owner_quota_bytes()
    if owner_quota > 0:
        used_bytes = await asyncio.to_thread(_owner_apk_disk_usage_bytes, owner_id)
        incoming_bytes = int(getattr(session, 'size_bytes', 0) or 0)
        if used_bytes + incoming_bytes > owner_quota:
            return ApiResponse.error(
                f'当前账号 APK 存储空间已达配额上限（{owner_quota // (1024 * 1024)}MB），请先清理旧分析任务',
                status_code=413,
            )
    raw_name = file_name or session.filename

    try:
        filename = normalize_apk_filename(raw_name)
        task_id = normalize_apk_task_id(upload_id)
        task_dir = safe_join(runtime.apk_upload_dir, task_id)
        apk_path = safe_join(task_dir, filename)
    except ValueError as e:
        return ApiResponse.error(str(e), status_code=400)

    if _task_id_in_use(task_id):
        return ApiResponse.error('Task ID already exists', status_code=409)

    def _prepare_task_dir() -> bool:
        os.makedirs(task_dir, exist_ok=True)
        with os.scandir(task_dir) as entries:
            return any(entries)

    upload_lock = _get_apk_upload_lock(task_id)
    async with upload_lock:
        if _task_id_in_use(task_id):
            return ApiResponse.error('Task ID already exists', status_code=409)
        session_has_files = await asyncio.to_thread(_prepare_task_dir)
        if session_has_files:
            return ApiResponse.error('Upload session directory is not empty', status_code=409)
        try:
            await asyncio.to_thread(store.materialize_to, tid, Path(apk_path))
            file_size = await asyncio.to_thread(os.path.getsize, apk_path)
        except FileNotFoundError:
            return ApiResponse.error('Transfer blob is missing', status_code=409)
        try:
            create_apk_task(task_id, apk_path, filename, owner_id, actor_id=actor_id)
        except TaskCapacityError as exc:
            cleanup_files([apk_path])
            return ApiResponse.error(str(exc), status_code=429)
        except ValueError as exc:
            cleanup_files([apk_path])
            status = 409 if 'already exists' in str(exc) else 400
            return ApiResponse.error(str(exc), status_code=status)
    return ApiResponse.success({'task_id': task_id, 'filename': filename, 'size': file_size, 'uploaded': True})


@router.post('/api/apk/analyze/{task_id}')
@handle_api_errors
async def analyze_apk(task_id: str, request: Request):
    """Start jadx decompilation analysis."""
    _require_apk_scope(request)
    task, err = get_apk_task(task_id, require_completed=False, owner_id=_owner_id(request))
    if err:
        return err
    task_id = normalize_apk_task_id(task_id)

    apk_path = task['apk_path']
    if not await asyncio.to_thread(os.path.exists, apk_path):
        return ApiResponse.error('APK file not found, please re-upload', status_code=404)

    output_dir = safe_join(runtime.apk_upload_dir, task_id, 'jadx_output')

    with runtime.global_state.apk_analysis_tasks_lock:
        current = runtime.global_state.apk_analysis_tasks.get(task_id)
        if current is None or current.get('owner_id') != task.get('owner_id') or current.get('apk_path') != apk_path:
            return ApiResponse.error('任务不存在', status_code=404)
        status = current.get('status')
        if status == 'analyzing':
            return ApiResponse.error('Analysis in progress', status_code=400)
        if status == 'completed':
            return ApiResponse.success(
                {
                    'task_id': task_id,
                    'status': 'completed',
                    'progress': current.get('progress', 100),
                    'already_completed': True,
                }
            )
        if not can_start_apk_analysis(status):
            return ApiResponse.error(
                f'Current status {status} does not allow starting analysis',
                status_code=400,
            )
        execution = claim_apk_analysis_locked(task_id, output_dir)
        if execution is None:
            return ApiResponse.error('Analysis execution could not be claimed', status_code=409)

    schedule_jadx_analysis(task_id, apk_path, output_dir, execution=execution)
    return ApiResponse.success({'task_id': task_id, 'status': 'analyzing'})


@router.get('/api/apk/status/{task_id}')
@handle_api_errors
async def get_apk_status(task_id: str, request: Request):
    """Get APK analysis status."""
    _require_apk_scope(request)
    task, err = get_apk_task(task_id, require_completed=False, owner_id=_owner_id(request))
    if err:
        return err

    return ApiResponse.success(
        {
            'task_id': task_id,
            'status': task['status'],
            'progress': task['progress'],
            'filename': task.get('filename', ''),
            'error': task.get('error'),
            'partial': bool(task.get('partial', False)),
            'jadx_exit_code': task.get('jadx_exit_code'),
            'jadx_error_count': task.get('jadx_error_count'),
        }
    )


@router.get('/api/apk/manifest/{task_id}')
@handle_api_errors
async def get_apk_manifest(task_id: str, request: Request):
    """Get parsed AndroidManifest.xml."""
    _require_apk_scope(request)
    task, err = get_apk_task(task_id, owner_id=_owner_id(request))
    if err:
        return err

    raw_xml, err = _read_manifest_xml(task)
    if err:
        return ApiResponse.error(err, status_code=404)

    manifest_info = {}
    try:
        root = ET.fromstring(raw_xml)
        manifest_info['package'] = root.get('package', '')
        manifest_info['versionName'] = root.get(f'{{{ANDROID_NS}}}versionName', '')
        manifest_info['versionCode'] = root.get(f'{{{ANDROID_NS}}}versionCode', '')

        uses_sdk = root.find('uses-sdk')
        if uses_sdk is not None:
            manifest_info['minSdkVersion'] = uses_sdk.get(f'{{{ANDROID_NS}}}minSdkVersion', '')
            manifest_info['targetSdkVersion'] = uses_sdk.get(f'{{{ANDROID_NS}}}targetSdkVersion', '')

        application = root.find('application')
        if application is not None:
            for activity in application.findall('activity'):
                for intent_filter in activity.findall('intent-filter'):
                    for action in intent_filter.findall('action'):
                        if action.get(f'{{{ANDROID_NS}}}name') == 'android.intent.action.MAIN':
                            manifest_info['launchActivity'] = activity.get(f'{{{ANDROID_NS}}}name', '')
                            break
    except ET.ParseError as e:
        logger.warning(f'APK manifest XML parse error for task {task_id}: {e}')

    return ApiResponse.success({'manifest': manifest_info, 'raw_xml': raw_xml})


@router.get('/api/apk/permissions/{task_id}')
@handle_api_errors
async def get_apk_permissions(task_id: str, request: Request):
    """Get APK permission list."""
    _require_apk_scope(request)
    task, err = get_apk_task(task_id, owner_id=_owner_id(request))
    if err:
        return err

    raw_xml, err = _read_manifest_xml(task)
    if err:
        return ApiResponse.error(err, status_code=404)

    permissions = []
    try:
        root = ET.fromstring(raw_xml)
        for perm in root.findall('uses-permission'):
            perm_name = perm.get(f'{{{ANDROID_NS}}}name', '')
            if perm_name:
                short_name = perm_name.split('.')[-1] if '.' in perm_name else perm_name
                permissions.append({'name': perm_name, 'short_name': short_name})
    except ET.ParseError as e:
        logger.warning(f'APK permissions XML parse error for task {task_id}: {e}')

    return ApiResponse.success({'permissions': permissions, 'total': len(permissions)})


@router.get('/api/apk/source/{task_id}')
@handle_api_errors
async def get_apk_source(
    task_id: str,
    request: Request,
    path: str = '',
    view: bool = False,
):
    """Browse decompiled source tree or view file content."""
    _require_apk_scope(request)
    task, err = get_apk_task(task_id, owner_id=_owner_id(request))
    if err:
        return err

    sources_dir = safe_join(task.get('output_dir', ''), 'sources')
    if not await asyncio.to_thread(os.path.exists, sources_dir):
        return ApiResponse.error('Source directory not found', status_code=404)

    if view:
        try:
            file_path = safe_join(sources_dir, path)
        except ValueError:
            return ApiResponse.error('Illegal path', status_code=400)
        if not await asyncio.to_thread(os.path.isfile, file_path):
            return ApiResponse.error('File not found', status_code=404)
        file_size = await asyncio.to_thread(os.path.getsize, file_path)
        if file_size > runtime.apk_max_source_file_size:
            return ApiResponse.error(
                f'File too large ({file_size // 1024}KB), exceeds {runtime.apk_max_source_file_size // (1024 * 1024)}MB limit',
                status_code=400,
            )

        try:
            def _read_source_file() -> str:
                with open(file_path, encoding='utf-8', errors='replace') as f:
                    return f.read()

            content = await asyncio.to_thread(_read_source_file)
            return ApiResponse.success({'path': path, 'content': content, 'size': file_size})
        except OSError:
            logger.warning('Failed to read decompiled source file %s', file_path, exc_info=True)
            return ApiResponse.error('Failed to read file', status_code=503)
    else:
        try:
            target_dir = safe_join(sources_dir, path) if path else sources_dir
        except ValueError:
            return ApiResponse.error('Illegal path', status_code=400)
        if not await asyncio.to_thread(os.path.isdir, target_dir):
            return ApiResponse.error('Directory not found', status_code=404)

        def _list_source_dir() -> list[dict[str, Any]]:
            result: list[dict[str, Any]] = []
            for entry in sorted(os.scandir(target_dir), key=lambda e: (not e.is_dir(), e.name.lower())):
                result.append(
                    {
                        'name': entry.name,
                        'type': 'dir' if entry.is_dir() else 'file',
                        'path': os.path.relpath(entry.path, sources_dir),
                        'size': entry.stat().st_size if entry.is_file() else 0,
                    }
                )
            return result

        try:
            items = await asyncio.to_thread(_list_source_dir)
        except PermissionError:
            return ApiResponse.error('Permission denied', status_code=403)
        except OSError:
            logger.warning('Failed to list decompiled source directory %s', target_dir, exc_info=True)
            return ApiResponse.error('Failed to list directory', status_code=503)

        return ApiResponse.success({'items': items, 'path': path, 'total': len(items)})


@router.get('/api/apk/search/{task_id}')
@handle_api_errors
async def search_apk_source_files(
    task_id: str,
    request: Request,
    q: str,
    limit: int = 20,
):
    """Search decompiled source files by filename without loading the full tree in the browser."""
    _require_apk_scope(request)
    task, err = get_apk_task(task_id, owner_id=_owner_id(request))
    if err:
        return err

    query = (q or '').strip().lower()
    if len(query) < 2:
        return ApiResponse.success({'items': [], 'total': 0})

    limit = max(1, min(limit, 50))
    sources_dir = safe_join(task.get('output_dir', ''), 'sources')
    if not await asyncio.to_thread(os.path.exists, sources_dir):
        return ApiResponse.error('Source directory not found', status_code=404)

    # 大型反编译源码树上的 os.walk 在事件循环内可达数百 ms~秒级，放线程池。
    def _scan() -> list[dict]:
        found: list[dict] = []
        for root, _dirnames, filenames in os.walk(sources_dir):
            for name in filenames:
                if query not in name.lower():
                    continue
                path = os.path.relpath(os.path.join(root, name), sources_dir)
                found.append({'path': path, 'name': name})
                if len(found) >= limit:
                    return found
        return found

    matches = await asyncio.to_thread(_scan)

    return ApiResponse.success({'items': matches, 'total': len(matches), 'limited': len(matches) >= limit})


@router.get('/api/apk/definition/{task_id}')
@handle_api_errors
async def find_apk_symbol_definition(
    task_id: str,
    request: Request,
    symbol: str,
    path: str = '',
    line: int = 0,
):
    """Find a best-effort Java symbol definition in decompiled APK sources."""
    _require_apk_scope(request)
    task, err = get_apk_task(task_id, owner_id=_owner_id(request))
    if err:
        return err

    symbol = (symbol or '').strip()
    if not re.fullmatch(JAVA_IDENTIFIER_RE, symbol):
        return ApiResponse.error('Invalid symbol name', status_code=400)

    symbols = await asyncio.to_thread(_build_apk_symbol_index, task_id, task)
    candidates = symbols.get(symbol, [])
    if not candidates:
        return ApiResponse.error(f'Definition not found: {symbol}', status_code=404)

    best = sorted(
        candidates,
        key=lambda item: _score_apk_symbol_candidate(item, path, line),
        reverse=True,
    )[0]
    return ApiResponse.success({'definition': best, 'candidates': candidates[:20]})


@router.get('/api/apk/download/{task_id}')
@handle_api_errors
async def download_apk_source(task_id: str, request: Request):
    """Download decompiled source ZIP."""
    _require_apk_scope(request)
    task, err = get_apk_task(task_id, owner_id=_owner_id(request))
    if err:
        return err

    output_dir = task.get('output_dir', '')
    if not await asyncio.to_thread(os.path.exists, output_dir):
        return ApiResponse.error('Output directory not found', status_code=404)

    filename = (
        normalize_apk_filename(task.get('filename', 'app.apk'))
        .replace('.apk', '_decompiled')
        .replace('.jar', '_decompiled')
    )
    # 压缩可能很大,放线程池避免阻塞事件循环。
    zip_path = await asyncio.to_thread(
        shutil.make_archive, safe_join(runtime.apk_upload_dir, task_id, filename), 'zip', output_dir
    )

    def iterfile():
        # 客户端中断时 StreamingResponse 会关闭生成器（yield 处抛出
        # GeneratorExit），原实现的 os.remove 在 with 之后永远执行不到；
        # try/finally 保证临时 ZIP 在任何退出路径都被清理。
        try:
            with open(zip_path, 'rb') as f:
                yield from f
        finally:
            with contextlib.suppress(Exception):
                os.remove(zip_path)

    return StreamingResponse(
        iterfile(),
        media_type='application/zip',
        headers={'Content-Disposition': f'attachment; filename="{filename}.zip"'},
    )


@router.get('/api/apk/tasks')
@handle_api_errors
async def list_apk_tasks(request: Request):
    """List all APK analysis tasks."""
    _require_apk_scope(request)
    with runtime.global_state.apk_analysis_tasks_lock:
        tasks = [
            {
                'task_id': tid,
                'filename': task.get('filename', ''),
                'status': task['status'],
                'progress': task['progress'],
                'timestamp': task.get('timestamp', 0),
                'error': task.get('error'),
                'partial': bool(task.get('partial', False)),
            }
            for tid, task in runtime.global_state.apk_analysis_tasks.items()
            if task.get('owner_id') == _owner_id(request)
        ]

    tasks.sort(key=lambda t: t['timestamp'], reverse=True)
    return ApiResponse.success({'tasks': tasks, 'total': len(tasks)})


@router.delete('/api/apk/task/{task_id}')
@handle_api_errors
async def delete_apk_task(task_id: str, request: Request):
    """Delete APK analysis task and its files."""
    _require_apk_scope(request)
    try:
        safe_task_id = normalize_apk_task_id(task_id)
    except ValueError as e:
        return ApiResponse.error(str(e), status_code=400)

    with runtime.global_state.apk_analysis_tasks_lock:
        task = runtime.global_state.apk_analysis_tasks.get(safe_task_id)
        if not task or task.get('owner_id') != _owner_id(request):
            return ApiResponse.error('Task not found', status_code=404)
        if task.get('status') == 'analyzing':
            return ApiResponse.error(
                'Cannot delete a task while analysis is running',
                status_code=409,
            )
        runtime.global_state.apk_analysis_tasks.pop(safe_task_id)
        if runtime.apk_task_store is not None:
            runtime.apk_task_store.delete(safe_task_id)

    task_dir = safe_join(runtime.apk_upload_dir, safe_task_id)
    await asyncio.to_thread(shutil.rmtree, task_dir, ignore_errors=True)
    with runtime.apk_upload_locks_lock:
        runtime.apk_upload_locks.pop(safe_task_id, None)

    return ApiResponse.success(message='Task deleted')


def _source_error(message: str, status_code: int) -> JSONResponse:
    return error_response(message, status_code=status_code)


def _apk_task_for_read(task_id: str, owner_id: str) -> dict[str, Any]:
    task, err = get_apk_task(task_id, require_completed=True, owner_id=owner_id)
    if err is not None:
        raise ValueError('APK 任务不存在或未完成')
    return task


# Keep only sparse seek positions, never decoded source contents. Reuse the
# shared bounded cache and file-version contract for repeated page reads.
_source_line_indexes = TTLCache(ttl_seconds=300, max_entries=64)


def _read_source_lines(target: str, normalized: str, offset: int, limit: int) -> dict[str, Any]:
    """Read a bounded page using a versioned sparse text-mode line index."""
    with open(target, encoding='utf-8', errors='replace') as handle:
        version = evidence_file_version(handle)
        # A line occupies at least one byte. Bound the index even when the
        # configured source-size limit is disabled.
        stride = max(256, (version[2] + 2047) // 2048)

        def build_index():
            positions = [handle.tell()]
            count = 0
            while handle.readline():
                count += 1
                if count % stride == 0:
                    positions.append(handle.tell())
            if evidence_file_version(handle) != version:
                raise EvidenceFileChangedError('APK source changed while indexing')
            return count, positions

        total, positions = _source_line_indexes.get_or_load(version, build_index)
        window = []
        if offset < total:
            block = offset // stride
            handle.seek(positions[block])
            for _ in range(offset - block * stride):
                handle.readline()
            for _ in range(min(limit, total - offset)):
                window.append(handle.readline())
        if evidence_file_version(handle) != version:
            raise EvidenceFileChangedError('APK source changed while reading')
    return {
        'path': normalized,
        'total_lines': total,
        'offset': offset,
        'returned_lines': len(window),
        'next_offset': offset + limit if offset + limit < total else None,
        'truncated': offset + limit < total,
        'lines': [{'line': offset + index + 1, 'text': line.rstrip('\n')} for index, line in enumerate(window)],
    }


def _read_source_bytes(
    target: str, *, owner_id: str, offset: int, limit: int, expected_sha256: str | None
) -> dict[str, Any]:
    """Digest and page one source file through the same descriptor."""
    with open(target, 'rb') as handle:
        return verified_evidence_file_page(
            handle, owner_id=owner_id, offset=offset, limit=limit,
            expected_sha256=expected_sha256,
        )


async def _apk_source_read_bytes(
    task_id: str,
    normalized: str,
    target: str,
    *,
    owner_id: str,
    offset: int,
    limit: int,
    expected_sha256: str | None,
) -> dict[str, Any]:
    try:
        page = await asyncio.to_thread(
            _read_source_bytes,
            target,
            owner_id=owner_id,
            offset=offset,
            limit=limit,
            expected_sha256=expected_sha256,
        )
    except ApiError as exc:
        return exc.to_response()
    except EvidenceDigestMismatchError as exc:
        return ApiError.conflict(
            '源码文件 SHA-256 与 expected_sha256 不一致', details=exc.details,
        ).to_response()
    except EvidenceFileChangedError:
        return ApiError.conflict('源码文件在读取期间被修改，请重新读取').to_response()
    except OSError:
        logger.warning('Failed to read decompiled source file %s', target, exc_info=True)
        return ApiError.dependency_unavailable('源码文件暂不可读').to_response()
    return {'success': True, 'data': {'task_id': task_id, 'path': normalized, **page}}


@router.get('/api/apk/source-search/{task_id}')
async def apk_source_content_search(
    task_id: str,
    request: Request,
    q: str = Query(..., min_length=1, max_length=SOURCE_SEARCH_MAX_QUERY),
    limit: int = Query(SOURCE_SEARCH_DEFAULT_LIMIT, ge=1, le=SOURCE_SEARCH_MAX_LIMIT),
    path_filter: str = Query('', max_length=256),
):
    owner_id = owner_id_from_request(request)
    _require_apk_scope(request)
    try:
        task = _apk_task_for_read(normalize_apk_task_id(task_id), owner_id)
    except ValueError as exc:
        return _source_error(str(exc), status_code=404)
    sources_dir = safe_join(str(task.get('output_dir') or ''), 'sources')
    if not await asyncio.to_thread(os.path.isdir, sources_dir):
        return _source_error('源码目录不存在', status_code=404)

    needle = q
    lowered = needle.lower()
    filter_value = (path_filter or '').strip().lower()
    matches: list[dict[str, Any]] = []
    scanned_files = 0
    scanned_bytes = 0
    limited = False

    def scan() -> None:
        nonlocal scanned_files, scanned_bytes, limited
        for root, _dirs, files in os.walk(sources_dir):
            for name in files:
                if scanned_files >= SOURCE_SEARCH_MAX_FILES or scanned_bytes >= SOURCE_SEARCH_MAX_SCAN_BYTES:
                    limited = True
                    return
                if not name.endswith(('.java', '.xml', '.json', '.smali')):
                    continue
                rel = os.path.relpath(os.path.join(root, name), sources_dir)
                if filter_value and filter_value not in rel.lower():
                    continue
                full = os.path.join(root, name)
                try:
                    size = os.path.getsize(full)
                except OSError:
                    continue
                scanned_files += 1
                scanned_bytes += size
                try:
                    with open(full, encoding='utf-8', errors='replace') as handle:
                        for line_no, line in enumerate(handle, start=1):
                            if needle in line or lowered in line.lower():
                                matches.append(
                                    {
                                        'path': rel,
                                        'line': line_no,
                                        'column': _find_column(line, needle, lowered),
                                        'snippet': line.rstrip('\n')[:400],
                                    }
                                )
                                if len(matches) >= limit:
                                    return
                except OSError:
                    continue

    from foundation.task_runtime.tasks import run_in_bulkhead

    await run_in_bulkhead("apk_search", scan, limit=4)
    return {
        'success': True,
        'data': {
            'task_id': task_id,
            'query': needle,
            'total': len(matches),
            'limited': limited or len(matches) >= limit,
            'scanned_files': scanned_files,
            'matches': matches,
        },
    }


def _apk_owner_quota_bytes() -> int:
    from foundation.config.runtime_env import env_get

    default_bytes = 5 * 1024 * 1024 * 1024
    raw = str(env_get('GMS_APK_OWNER_QUOTA_BYTES', str(default_bytes)) or str(default_bytes)).strip()
    try:
        value = int(raw)
    except ValueError:
        return default_bytes
    return max(0, value)


def _owner_apk_disk_usage_bytes(owner_id: str) -> int:
    if not owner_id:
        return 0
    with runtime.global_state.apk_analysis_tasks_lock:
        apk_paths = [
            str(task.get('apk_path') or '')
            for task in runtime.global_state.apk_analysis_tasks.values()
            if str(task.get('owner_id') or '') == owner_id and task.get('apk_path')
        ]
    total = 0
    for path in apk_paths:
        try:
            total += os.path.getsize(path)
        except OSError:
            continue
    return total


def _find_column(line: str, needle: str, lowered: str) -> int:
    index = line.find(needle)
    if index < 0:
        index = line.lower().find(lowered)
    return index + 1 if index >= 0 else 1


@router.get('/api/apk/source-read/{task_id}')
async def apk_source_read(
    task_id: str,
    request: Request,
    path: str = Query(..., min_length=1, max_length=512),
    offset: int = Query(0, ge=0),
    limit: int | None = Query(None, ge=1, le=SOURCE_READ_MAX_BYTES),
    unit: str = Query('lines', max_length=16),
    expected_sha256: str | None = Query(None, max_length=64),
):
    owner_id = owner_id_from_request(request)
    _require_apk_scope(request)
    if unit not in ('lines', 'bytes'):
        return ApiError.invalid_semantics('unit 仅支持 lines 或 bytes').to_response()
    if expected_sha256 is not None and unit != 'bytes':
        return ApiError.invalid_semantics('expected_sha256 仅适用于 unit=bytes').to_response()
    if unit == 'bytes':
        page_limit = SOURCE_READ_DEFAULT_BYTES if limit is None else limit
    else:
        page_limit = SOURCE_READ_DEFAULT_LINES if limit is None else limit
        if page_limit > SOURCE_READ_MAX_LINES:
            return ApiError.invalid_semantics(
                f'limit 超过行读取上限 {SOURCE_READ_MAX_LINES}；读取原始字节请使用 unit=bytes'
            ).to_response()
    digest_expected = None
    if expected_sha256 is not None:
        digest_expected = expected_sha256.strip().lower()
        if not SOURCE_SHA256_PATTERN.fullmatch(digest_expected):
            return ApiError.invalid_semantics('expected_sha256 必须是 64 位十六进制 SHA-256').to_response()

    try:
        task = _apk_task_for_read(normalize_apk_task_id(task_id), owner_id)
    except ValueError as exc:
        return _source_error(str(exc), status_code=404)
    sources_dir = safe_join(str(task.get('output_dir') or ''), 'sources')
    if not await asyncio.to_thread(os.path.isdir, sources_dir):
        return _source_error('源码目录不存在', status_code=404)
    normalized = (path or '').replace('\\', '/').lstrip('/')
    if normalized.startswith('..') or '/../' in normalized or '\x00' in normalized:
        return _source_error('非法路径', status_code=422)
    try:
        target = safe_join(sources_dir, normalized)
    except ValueError:
        return _source_error('非法路径', status_code=422)
    if not await asyncio.to_thread(os.path.isfile, target):
        return _source_error('文件不存在', status_code=404)

    if unit == 'bytes':
        return await _apk_source_read_bytes(
            task_id,
            normalized,
            target,
            owner_id=owner_id,
            offset=offset,
            limit=page_limit,
            expected_sha256=digest_expected,
        )

    max_file = int(runtime.apk_max_source_file_size or 0)
    try:
        if max_file and await asyncio.to_thread(os.path.getsize, target) > max_file:
            return _source_error(
                f'文件超过读取上限 {max_file // (1024 * 1024)}MB；请用搜索定位后缩小范围',
                status_code=413,
            )
        data = await asyncio.to_thread(_read_source_lines, target, normalized, offset, page_limit)
    except EvidenceFileChangedError:
        return ApiError.conflict('源码文件在读取期间被修改，请重新读取').to_response()
    except OSError:
        logger.warning('Failed to read decompiled source file %s', target, exc_info=True)
        return ApiError.dependency_unavailable('源码文件暂不可读').to_response()
    return {'success': True, 'data': {'task_id': task_id, **data}}
